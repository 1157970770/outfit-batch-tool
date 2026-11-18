#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按批次整批下载：多轮收集 / 非试跑资格 / 权限 / 路径穿越 / probe 的离线测试。

不联网、不起 HTTP 服务、不产生任何云端费用。直接构造 job 与批次文件，
在临时目录里放假 mp4，验证打包清单与 zip 内容。
"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from app.web.auth import make_password  # noqa: E402
from app.web.batches import BatchError  # noqa: E402
from app.web.server import WebApplication, make_handler  # noqa: E402
from app.web.settings import load_settings  # noqa: E402


def make_settings(tmp: Path):
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    web_file = tmp / "web.json"
    web_file.write_text(json.dumps({
        "session_secret": secret, "session_hours": 2,
        "data_root": str(tmp / "web-data"),
        "max_active_jobs": 4, "max_active_per_user": 2, "max_job_items": 20,
        "users": {
            "alice": {**make_password("alice-pass-123"), "role": "user", "enabled": True, "version": 1},
            "bob": {**make_password("bob-pass-12345"), "role": "user", "enabled": True, "version": 1},
            "admin": {**make_password("admin-pass-123"), "role": "admin", "enabled": True, "version": 1},
        },
    }), encoding="utf-8")
    api_file = tmp / "config.json"
    api_file.write_text(json.dumps({
        "wan": {"provider": "dashscope", "api_key": "mock-api-key-123456789",
                "model": "wan3.0-video", "base_url": "http://127.0.0.1:9/api/v1",
                "default_mode": "edit", "poll_interval": 0.2, "poll_timeout": 30,
                "max_concurrency": 4, "query_qps": 50,
                "price_per_second": {"480P": None, "720P": None, "1080P": None}},
        "manifest_url": "", "cos": {"enabled": False},
    }), encoding="utf-8")
    return load_settings(base_dir=tmp, web_file=web_file, api_file=api_file, load_templates=False)


def write_job(settings, manager, job_id, owner, records, *, out_root: Path,
              lane="big", batch_ref="", created_at=None):
    """注册一个已完成的 job，并为每条成功记录写一个假 mp4。"""
    out = out_root / job_id
    out.mkdir(parents=True, exist_ok=True)
    for rec in records:
        if rec["status"] == "success":
            target = out / f"{rec['id']}.mp4"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f"fake-mp4:{job_id}:{rec['id']}".encode("utf-8"))
    job = {
        "id": job_id, "owner": owner, "status": "succeeded",
        "created_at": time.time() if created_at is None else created_at,
        "out_dir": str(out), "batch_ref": batch_ref, "lane": lane,
        "records": [{"id": rec["id"], "status": rec["status"]} for rec in records],
        "template_ids": [rec["id"] for rec in records],
    }
    path = Path(settings.data_dir) / "jobs" / f"{job_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    manager.jobs[job_id] = job
    return job


def make_batch(batches, batch_id, owner, *, runs=(), items=(), batch_no="AW26-001",
               state="locked"):
    batch = {
        "id": batch_id, "batch_no": batch_no, "owner": owner, "state": state,
        "items": list(items), "runs": list(runs), "active_job_id": "",
        "created_at": time.time(), "updated_at": time.time(),
    }
    batches.batches[batch_id] = batch
    return batch


def call(opener, base, path, method="GET", payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def expect_error(fn, status, what):
    try:
        fn()
    except BatchError as exc:
        assert exc.status == status, (what, exc.status, exc)
    else:
        raise AssertionError(f"{what}：应当抛出 {status}")


def main() -> int:
    tmp = tempdir("batchzip-")
    settings = make_settings(tmp)
    out_root = Path(settings.data_dir) / "output"
    # 用真实的 WebApplication：离线断言和后面的 HTTP 断言共用同一套内存数据。
    app = WebApplication(settings)
    manager, batches = app.jobs, app.batches
    server = None
    try:
        alice = {"username": "alice", "role": "user"}
        bob = {"username": "bob", "role": "user"}
        admin = {"username": "admin", "role": "admin"}

        # 两轮生产：第一轮 001 成功 / 002 失败，第二轮重试 002 并新增 003。
        # items 只留最后一轮 job_id —— 只扫 items 会漏掉第一轮的 001。
        write_job(settings, manager, "job1", "alice",
                  [{"id": "001", "status": "success"}, {"id": "002", "status": "failed"}],
                  out_root=out_root, batch_ref="B1", created_at=time.time() - 200)
        write_job(settings, manager, "job2", "alice",
                  [{"id": "002", "status": "success"}, {"id": "003", "status": "success"}],
                  out_root=out_root, batch_ref="B1", created_at=time.time() - 100)
        # 批次最后一轮只剩 1 条：调度上会被判成 small，但它仍是这个批次的产物。
        write_job(settings, manager, "jobSmall", "alice",
                  [{"id": "004", "status": "success"}],
                  out_root=out_root, batch_ref="B1", lane="small")
        # 路径穿越：文件真实存在，但场景 id 含斜杠，必须被挡在 zip 之外。
        write_job(settings, manager, "jobTrap", "alice",
                  [{"id": "sub/evil", "status": "success"}],
                  out_root=out_root, batch_ref="B1")
        make_batch(batches, "B1", "alice",
                   runs=[{"job_id": "job1"}, {"job_id": "job2"},
                         {"job_id": "jobSmall"}, {"job_id": "jobTrap"}],
                   items=[{"template_id": "001", "state": "done", "job_id": "job1"},
                          {"template_id": "002", "state": "done", "job_id": "job2"},
                          {"template_id": "003", "state": "done", "job_id": "job2"}])

        info = batches.batch_videos("B1", alice)
        names = [name for name, _ in info["files"]]
        assert names == ["001.mp4", "002.mp4", "003.mp4", "004.mp4"], names
        assert info["batch_no"] == "AW26-001" and info["id"] == "B1", info
        by_name = dict(info["files"])
        assert by_name["001.mp4"].parent.name == "job1", "第一轮成功的视频不能漏"
        assert by_name["002.mp4"].parent.name == "job2", "002 只在第二轮成功，照原样进包"
        assert by_name["004.mp4"].parent.name == "jobSmall", "批次零头（lane=small）也要进包"
        assert not any("/" in name or ".." in name for name in names), names
        print("  ✓ 完整收集：多轮成功视频与批次零头都进包，路径穿越记录被排除")

        # 单轮下载：run_no 与历史页轮次条同口径，只收这一轮的成功成片。
        run1 = batches.batch_videos("B1", alice, 1)
        assert [n for n, _ in run1["files"]] == ["001.mp4"], run1
        run2 = batches.batch_videos("B1", alice, 2)
        assert [n for n, _ in run2["files"]] == ["002.mp4", "003.mp4"], run2
        assert run2["run_no"] == 2 and run2["batch_no"] == "AW26-001", run2
        assert all(path.parent.name == "job2" for _, path in run2["files"]), run2
        assert [n for n, _ in batches.batch_videos("B1", alice, 3)["files"]] == ["004.mp4"], "零头轮"
        assert batches.batch_videos("B1", alice, 4)["files"] == [], "路径穿越轮没有可下的文件"
        expect_error(lambda: batches.batch_videos("B1", alice, 9), 404, "越界轮次")
        expect_error(lambda: batches.batch_videos("B1", alice, -1), 404, "负数轮次")
        print("  ✓ 单轮收集：按轮次号只取该轮成片，越界 / 负数轮次 404")

        # probe 只读不写盘：前端先拿 count，再触发真正的下载。
        tmp_dir = Path(settings.data_dir) / "tmp"
        before = sorted(p.name for p in tmp_dir.glob("*.zip")) if tmp_dir.is_dir() else []
        again = batches.batch_videos("B1", admin)
        assert len(again["files"]) == 4, again
        after = sorted(p.name for p in tmp_dir.glob("*.zip")) if tmp_dir.is_dir() else []
        assert before == after, "probe 不能生成 zip 文件"
        print("  ✓ probe：重复查询返回同样数量且不落盘，管理员可读")

        # 真正打包：zip 内四个文件、内容与各自 job 对应。
        zip_path = batches.zip_path("B1", alice, info["files"])
        try:
            with zipfile.ZipFile(zip_path) as zf:
                assert sorted(zf.namelist()) == names, zf.namelist()
                assert zf.read("001.mp4") == b"fake-mp4:job1:001"
                assert zf.read("002.mp4") == b"fake-mp4:job2:002"
                assert zf.read("004.mp4") == b"fake-mp4:jobSmall:004"
        finally:
            zip_path.unlink(missing_ok=True)
        print("  ✓ 打包：zip 内文件名与内容逐条对得上")

        # 只挂一条零头 run 的批次：同样能整批下载，不能再报「试跑不支持」。
        write_job(settings, manager, "jobOnlySmall", "alice",
                  [{"id": "005", "status": "success"}],
                  out_root=out_root, batch_ref="B2", lane="small")
        make_batch(batches, "B2", "alice", runs=[{"job_id": "jobOnlySmall"}],
                   items=[{"template_id": "005", "state": "done", "job_id": "jobOnlySmall"}])
        assert [n for n, _ in batches.batch_videos("B2", alice)["files"]] == ["005.mp4"]
        assert [n for n, _ in batches.batch_videos("B2", admin)["files"]] == ["005.mp4"]
        print("  ✓ 资格：只剩零头的批次照常能整批下载")

        # 草稿/空批次：没有视频，不生成空 zip。
        make_batch(batches, "B3", "alice", state="draft")
        assert batches.batch_videos("B3", alice)["files"] == []
        expect_error(lambda: batches.zip_path("B3", alice), 404, "空批次打包")
        print("  ✓ 空批次：返回 0 个文件，打包报 404 而非空 zip")

        # 权限：非 owner 不能打包别人的批次；不存在的批次 404。
        expect_error(lambda: batches.batch_videos("B1", bob), 403, "跨账户")
        expect_error(lambda: batches.batch_videos("nope", alice), 404, "不存在的批次")
        print("  ✓ 权限：跨账户 403 / 不存在 404")

        # 老批次没有 runs，只靠 items 里的 job_id 也要能收齐。
        write_job(settings, manager, "jobOld", "alice",
                  [{"id": "006", "status": "success"}],
                  out_root=out_root, batch_ref="B4")
        make_batch(batches, "B4", "alice", runs=[],
                   items=[{"template_id": "006", "state": "done", "job_id": "jobOld"}])
        assert [n for n, _ in batches.batch_videos("B4", alice)["files"]] == ["006.mp4"]
        # 没有 runs 就没有轮次可拆：单轮下载 404，整批下载照常可用。
        expect_error(lambda: batches.batch_videos("B4", alice, 1), 404, "无 runs 的单轮下载")
        print("  ✓ 兼容：老批次无 runs 时按 items / batch_ref 兜底")

        # 勾选重跑：同一模板出过两版，两版都要下载；只有「已有原片」的那版加 CP。
        write_job(settings, manager, "jobRerun", "alice",
                  [{"id": "006", "status": "success"}],
                  out_root=out_root, batch_ref="B5", created_at=time.time())
        write_job(settings, manager, "jobRerun2", "alice",
                  [{"id": "006", "status": "success"}],
                  out_root=out_root, batch_ref="B5", created_at=time.time() + 1)
        # 重跑里第一次补生产的条目（007 从没出过片）：不加 CP，照常用原名。
        write_job(settings, manager, "jobRerun3", "alice",
                  [{"id": "007", "status": "success"}],
                  out_root=out_root, batch_ref="B5", created_at=time.time() + 2)
        make_batch(batches, "B5", "alice",
                   runs=[{"job_id": "jobOld", "kind": "produce"},
                         {"job_id": "jobRerun", "kind": "rerun"},
                         {"job_id": "jobRerun2", "kind": "rerun"},
                         {"job_id": "jobRerun3", "kind": "rerun"}],
                   items=[{"template_id": "006", "state": "done", "job_id": "jobRerun2"},
                          {"template_id": "007", "state": "done", "job_id": "jobRerun3"}])
        rerun_names = [n for n, _ in batches.batch_videos("B5", alice)["files"]]
        assert rerun_names == ["006.mp4", "CP-006.mp4", "CP-006-2.mp4", "007.mp4"], rerun_names
        assert batches.is_rerun_job("jobRerun") and batches.is_rerun_job("jobRerun2"), "重跑轮要认得出"
        assert not batches.is_rerun_job("jobOld"), "正常生产的轮次不能被当成重跑"
        assert batches.rerun_duplicates("jobRerun") == {"006"}, "第一版重跑：006 已有原片"
        assert batches.rerun_duplicates("jobRerun3") == set(), "第一次补生产的不算重复"
        # CP 前缀的必须指向重跑那一轮的文件，不能把原片又打一遍。
        rerun_files = dict(batches.batch_videos("B5", alice)["files"])
        assert rerun_files["CP-006.mp4"].parent.name == "jobRerun", rerun_files
        assert rerun_files["CP-006-2.mp4"].parent.name == "jobRerun2", rerun_files
        assert rerun_files["007.mp4"].parent.name == "jobRerun3", rerun_files
        print("  ✓ 重跑：原片与重跑版都下载，只有已有原片的版本加 CP，首次补生产用原名")

        # 单轮下载沿用整批的命名：重跑版单独下也带 CP，与整包里的名字一致。
        assert [n for n, _ in batches.batch_videos("B5", alice, 2)["files"]] == ["CP-006.mp4"]
        assert [n for n, _ in batches.batch_videos("B5", alice, 3)["files"]] == ["CP-006-2.mp4"]
        assert [n for n, _ in batches.batch_videos("B5", alice, 4)["files"]] == ["007.mp4"]
        print("  ✓ 单轮命名：与整批口径一致（重跑版带 CP，首次补生产用原名）")

        # ---------- HTTP：probe / 真实 zip / 权限 / 试跑拒绝
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        alice_op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        bob_op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        assert call(alice_op, base, "/api/login", "POST",
                    {"username": "alice", "password": "alice-pass-123"})[0] == 200
        assert call(bob_op, base, "/api/login", "POST",
                    {"username": "bob", "password": "bob-pass-12345"})[0] == 200

        code, probe_headers, raw = call(alice_op, base, "/api/batches/B1/files.zip?probe=1")
        probe = json.loads(raw.decode("utf-8"))
        assert code == 200 and probe["count"] == 4, (code, probe)
        assert probe["download_url"] == "/api/batches/B1/files.zip", probe
        assert probe["batch_no"] == "AW26-001", probe
        assert "json" in probe_headers.get("Content-Type", ""), probe_headers

        code, zip_headers, raw = call(alice_op, base, "/api/batches/B1/files.zip")
        assert code == 200 and raw[:2] == b"PK", (code, raw[:80])
        assert "zip" in zip_headers.get("Content-Type", ""), zip_headers
        assert ".zip" in zip_headers.get("Content-Disposition", ""), zip_headers
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert sorted(zf.namelist()) == ["001.mp4", "002.mp4", "003.mp4", "004.mp4"], zf.namelist()

        assert call(bob_op, base, "/api/batches/B1/files.zip?probe=1")[0] == 403, "跨账户"
        code, _, only = call(alice_op, base, "/api/batches/B2/files.zip?probe=1")
        assert code == 200 and json.loads(only.decode("utf-8"))["count"] == 1, (code, only)
        assert call(alice_op, base, "/api/batches/B3/files.zip")[0] == 404, "空批次"
        print("  ✓ HTTP：probe 返回数量 / zip 可下载 / 跨账户 403 / 零头批次可打包 / 空批次 404")

        # 单条下载：只有「已有原片」的重跑版带 CP，正常轮次与首次补生产都不带。
        code, headers, _ = call(alice_op, base, "/api/jobs/jobRerun/download/006")
        disp = urllib.parse.unquote(headers.get("Content-Disposition") or "")
        assert code == 200 and "CP-006" in disp, (code, disp)
        code, headers, _ = call(alice_op, base, "/api/jobs/jobOld/download/006")
        disp = urllib.parse.unquote(headers.get("Content-Disposition") or "")
        assert code == 200 and "CP-" not in disp, (code, disp)
        code, headers, _ = call(alice_op, base, "/api/jobs/jobRerun3/download/007")
        disp = urllib.parse.unquote(headers.get("Content-Disposition") or "")
        assert code == 200 and "CP-" not in disp, "首次补生产不该加 CP：" + disp
        # 大批量生产页的「成片预览」用 <video src>，带不了 X-Playback 头，改走 ?play=1 内联。
        code, headers, _ = call(alice_op, base, "/api/jobs/jobOld/download/006?play=1")
        assert code == 200 and "inline" in (headers.get("Content-Disposition") or ""), headers
        code, headers, _ = call(alice_op, base, "/api/jobs/jobOld/download/006")
        assert code == 200 and "attachment" in (headers.get("Content-Disposition") or ""), headers
        print("  ✓ 单条下载：已有原片的重跑版带 CP，正常轮次与首次补生产不带；?play=1 内联预览")

        # ---------- 异步打包：POST 建任务 → 轮询状态 → 下载成品
        code, _, raw = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {})
        task = json.loads(raw.decode("utf-8"))
        assert code == 200 and task["total"] == 4, (code, task)
        assert task["state"] in ("building", "ready"), task
        token = task["token"]

        # 连点两下：同一批次复用正在跑的任务，不把几个 GB 再写一遍。
        code2, _, raw2 = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {})
        assert code2 == 200 and json.loads(raw2.decode("utf-8"))["token"] == token

        status = task
        deadline = time.time() + 20
        while time.time() < deadline and status["state"] == "building":
            code, _, raw = call(alice_op, base,
                                f"/api/batches/B1/files.zip/jobs/{token}/status")
            assert code == 200, (code, raw[:200])
            status = json.loads(raw.decode("utf-8"))
            if status["state"] == "building":
                time.sleep(0.05)
        assert status["state"] == "ready", status
        assert status["done"] == 4 and status["bytes"] > 0, status
        assert status["bytes"] == status["total_bytes"], status
        assert status["download_url"].endswith(f"/{token}"), status

        code, headers, raw = call(alice_op, base, f"/api/batches/B1/files.zip/jobs/{token}")
        assert code == 200 and raw[:2] == b"PK", (code, raw[:80])
        assert ".zip" in headers.get("Content-Disposition", ""), headers
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert sorted(zf.namelist()) == ["001.mp4", "002.mp4", "003.mp4", "004.mp4"], zf.namelist()
            assert zf.read("001.mp4") == b"fake-mp4:job1:001"
        # 成品 zip 在 TTL 内可重下（同事换个浏览器也能再拿一次）。
        assert call(alice_op, base, f"/api/batches/B1/files.zip/jobs/{token}")[0] == 200

        # 归属：别人的 token 拿不到状态，也下不到包；坏 token 一律 404。
        assert call(bob_op, base, f"/api/batches/B1/files.zip/jobs/{token}/status")[0] == 404
        assert call(bob_op, base, f"/api/batches/B1/files.zip/jobs/{token}")[0] == 404
        assert call(alice_op, base, "/api/batches/B1/files.zip/jobs/deadbeef/status")[0] == 404
        assert call(alice_op, base, "/api/batches/B1/files.zip/jobs/deadbeef")[0] == 404
        # 空批次建任务：404 而不是空 zip。
        assert call(alice_op, base, "/api/batches/B3/files.zip/jobs", "POST", {})[0] == 404
        print("  ✓ 异步打包：建任务 / 连点复用 / 轮询到 ready / 下载 / 重下 / 跨账户 404 / 坏 token 404")

        # ---------- 复用边界：清单变了必须重打，不能拿旧包顶新包
        # 2026-11-18 用户反馈：只生产了 20 条时点过一次整批下载，等 70 条都好了再点，
        # 拿到的还是那个 20 条的旧包（服务端只比批次/账户/范围，没比清单，成品包留 6 小时）。
        write_job(settings, manager, "jobLate", "alice",
                  [{"id": "008", "status": "success"}], out_root=out_root, batch_ref="B1")
        with batches.mutex:
            batches.batches["B1"]["runs"].append({"job_id": "jobLate"})
        code, _, raw = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {})
        grown = json.loads(raw.decode("utf-8"))
        assert code == 200 and grown["total"] == 5, (code, grown)
        assert grown["token"] != token, "清单变了还复用旧包：后出的片会整片漏掉"
        # 旧 token 立即失效（已从登记表摘掉），不会再有人下到只有 4 条的那版
        assert call(alice_op, base, f"/api/batches/B1/files.zip/jobs/{token}/status")[0] == 404
        # 同一清单再点一次照旧复用：正常连点两下不该重复打包
        code, _, raw = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {})
        assert code == 200 and json.loads(raw.decode("utf-8"))["token"] == grown["token"]
        deadline = time.time() + 20
        state = grown
        while time.time() < deadline and state["state"] == "building":
            state = json.loads(call(alice_op, base,
                                    f"/api/batches/B1/files.zip/jobs/{grown['token']}/status"
                                    )[2].decode("utf-8"))
            time.sleep(0.05)
        assert state["state"] == "ready" and state["done"] == 5, state
        code, _, raw = call(alice_op, base, f"/api/batches/B1/files.zip/jobs/{grown['token']}")
        assert code == 200 and raw[:2] == b"PK", (code, raw[:80])
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert "008.mp4" in zf.namelist(), zf.namelist()
        print("  ✓ 清单变了重打包：后出的片会进新包（旧 token 作废），清单没变仍复用")

        # ---------- 单轮下载：POST body.run=N 只打这一轮，与整批任务各自独立
        code, _, raw = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {"run": 2})
        run_task = json.loads(raw.decode("utf-8"))
        assert code == 200 and run_task["total"] == 2, (code, run_task)
        assert run_task["token"] != grown["token"], "单轮任务不能复用整批任务的包"
        assert "第2批" in run_task["label"], run_task
        # 同一轮连点复用（不重新写一遍），整批任务也不被单轮任务顶掉。
        code, _, raw_again = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {"run": 2})
        assert json.loads(raw_again.decode("utf-8"))["token"] == run_task["token"]
        code, _, raw_whole = call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {})
        assert (json.loads(raw_whole.decode("utf-8"))["token"] == grown["token"]), \
            "整批任务仍是原来那个（清单没再变，不重打）"

        run_status = run_task
        deadline = time.time() + 20
        while time.time() < deadline and run_status["state"] == "building":
            code, _, raw = call(alice_op, base,
                                f"/api/batches/B1/files.zip/jobs/{run_task['token']}/status")
            assert code == 200, (code, raw[:200])
            run_status = json.loads(raw.decode("utf-8"))
            if run_status["state"] == "building":
                time.sleep(0.05)
        assert run_status["state"] == "ready" and run_status["done"] == 2, run_status

        code, headers, raw = call(alice_op, base,
                                  f"/api/batches/B1/files.zip/jobs/{run_task['token']}")
        assert code == 200 and raw[:2] == b"PK", (code, raw[:80])
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert sorted(zf.namelist()) == ["002.mp4", "003.mp4"], zf.namelist()
            assert zf.read("003.mp4") == b"fake-mp4:job2:003"
        disp = urllib.parse.unquote(headers.get("Content-Disposition") or "")
        assert "第2批" in disp and ".zip" in disp, disp
        # 越界轮次 404；别人的批次 403。
        assert call(alice_op, base, "/api/batches/B1/files.zip/jobs", "POST", {"run": 99})[0] == 404
        assert call(bob_op, base, "/api/batches/B1/files.zip/jobs", "POST", {"run": 1})[0] == 403
        print("  ✓ 单轮下载：只打本轮 / 不复用整批任务 / 文件名带第N批 / 越界 404 / 跨账户 403")

        # 单条成片被删：其余照常进包，失败只记进 failed，不让整包变成 500。
        gone = out_root / "job1" / "001.mp4"
        saved = gone.read_bytes()
        gone.unlink()
        try:
            broken = app.batch_zip.start("B9", "AW26-001",
                                         [("001.mp4", gone), ("002.mp4", out_root / "job2" / "002.mp4")],
                                         owner="alice")
            deadline = time.time() + 20
            broken_state = broken
            while time.time() < deadline and broken_state["state"] == "building":
                broken_state = app.batch_zip.status(broken["token"], alice)
                time.sleep(0.05)
            assert broken_state["state"] == "ready", broken_state
            assert broken_state["done"] == 1 and len(broken_state["failed"]) == 1, broken_state
        finally:
            gone.write_bytes(saved)
        print("  ✓ 容错：单条文件缺失只记 failed，其余照常打包")

    finally:
        if server:
            server.shutdown()
            server.server_close()
        app.jobs.shutdown()
    print("  OK 按批次整批下载：完整收集 / 非试跑 / 权限 / 路径穿越 / probe / HTTP 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

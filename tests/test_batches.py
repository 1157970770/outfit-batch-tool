#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务批次端到端测试：本地 mock 百炼，不产生真实费用。

覆盖（对应 batch-spec.md v1 + v2 修订）：
1. 创建批次 → 绑定定妆图 → 拉候选 → 锁定清单 → 分两批生产（20 + 30），
   同一批次内不出现重复模板。
2. 并发点两次 /produce：后到者被 active_job_id 拒绝（409）。
3. 未打标的模板不进候选；锁定里含未上云模板 → 400。
4. 历史按批次号分组：有 batch_ref 的按批次聚合，老/试跑 job 落 __ungrouped__。
5. 服务重启后批次状态能正确加载，并在首次读取时对账（producing 收敛）。
6. 删除批次：owner/admin 权限、404、运行中 409、locked 可删、只删批次 JSON
   （output/jobs 一个文件不动）、删除后 job 落回 __ungrouped__。
7. 锁定后修改提示词：空/超长 400、非 owner 403、owner 200；第二批生产
   的 job 带新文案；关闭后 409。
另附：并发配置不再被钳到 3、进程级限流为单例、单价 null 时预估价走兜底。
"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# 测试里 50 条任务要快速跑完：放开限速（限速本身的算法在下面单独断言）。
os.environ.setdefault("WAN_QUERY_RPM", "6000")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from http.server import ThreadingHTTPServer  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from PIL import Image  # noqa: E402

from app.core import (ADAPTIVE_CAP_SECONDS, ADAPTIVE_FLOOR_SECONDS, DURATION_MODE_ADAPTIVE,  # noqa: E402
                      DURATION_MODE_FIXED, resolve_output_duration)
from app.wan_api import (WanClient, WanConfig, _RateLimiter, global_inflight, global_limiter,  # noqa: E402
                         global_query_limiter, global_small_inflight)
from app.web.auth import make_password  # noqa: E402
from app.web.jobs import JobManager  # noqa: E402
from app.web.server import WebApplication, make_handler  # noqa: E402
from app.web.settings import load_settings  # noqa: E402

MOCK = ROOT / "tests" / "mock_dashscope.py"
TAG_DICT = [("近景", "景别"), ("中远景", "景别"), ("适合秋冬", "适合季节"), ("适合春夏", "适合季节")]
READY_COUNT = 50           # 已上传云端、可生产的模板数
TEMPLATE_SECONDS = 1.5     # 工作簿里的模板时长（秒）→ 单条计费 = 1.5 + 7
UNIT_PRICE = 0.6           # config 里 price_per_second 为 null 时的 720P 兜底单价


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(opener, base, path, method="GET", payload=None, headers=None):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=raw, method=method, headers=headers or {})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def body(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def wait_batch(opener, base, batch_id, predicate, timeout=120.0, label=""):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        code, _, raw = call(opener, base, f"/api/batches/{batch_id}")
        assert code == 200, (code, raw)
        last = body(raw)["batch"]
        if predicate(last):
            return last
        time.sleep(0.2)
    raise AssertionError(f"等待批次状态超时：{label} {last}")


def wait_job(opener, base, job_id, timeout=120.0):
    deadline = time.time() + timeout
    job = {}
    while time.time() < deadline:
        code, _, raw = call(opener, base, f"/api/jobs/{job_id}")
        assert code == 200, (code, raw)
        job = body(raw)["job"]
        if job.get("status") in {"succeeded", "partial", "failed", "canceled"}:
            return job
        time.sleep(0.2)
    raise AssertionError(f"等待任务结束超时：{job}")


# ---------------------------------------------------------------- 测试夹具
def write_workbook(path: Path, rows) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "视频标签清单"
    ws.append(["模板ID", "相对路径", "文件名", "时长(秒)", "大小(MB)", "文件指纹", "标签", "状态"])
    for row in rows:
        ws.append(row)
    tags = wb.create_sheet("标签字典")
    tags.append(["标签值", "分类"])
    for tag, category in TAG_DICT:
        tags.append([tag, category])
    wb.save(path)
    wb.close()


def build_rows() -> list[list]:
    rows = []
    for index in range(1, READY_COUNT + 2):          # 001–051，其中 051 未上传云端
        template_id = f"{index:03d}"
        name = f"{index:04d}.mp4"
        # 051 单独给一组标签，用来验证「排除标签」能真的把某条候选剔掉。
        tags = "近景;适合秋冬" if index <= READY_COUNT else "中远景;适合春夏"
        rows.append([template_id, f"input/tpl/{name}", name, TEMPLATE_SECONDS, 12.0,
                     f"fp{template_id}", tags, "已上传" if index <= READY_COUNT else "待上传"])
    # 没打标签 = 废弃素材：不进候选集
    rows.append(["052", "input/tpl/0052.mp4", "0052.mp4", 1.5, 12.0, "fp052", "", "待上传"])
    rows.append(["053", "input/tpl/0053.mp4", "0053.mp4", 1.5, 12.0, "fp053", "", "待上传"])
    return rows


def build_manifest(tmp: Path, manifest_base: str) -> Path:
    entries = []
    for index in range(1, READY_COUNT + 1):
        name = f"{index:04d}.mp4"
        entries.append({"id": f"{index:03d}", "filename": name, "relative_path": f"input/tpl/{name}",
                        "size_mb": 12.0, "duration": TEMPLATE_SECONDS,
                        "url": f"{manifest_base}/file.mp4"})
    path = tmp / "manifest.json"
    path.write_text(json.dumps({"version": 1, "count": len(entries), "templates": entries}), encoding="utf-8")
    return path


def build_settings(tmp: Path, manifest: Path, workbook: Path, mock_base: str):
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    web_file = tmp / "web.json"
    web_file.write_text(json.dumps({
        "session_secret": secret, "session_hours": 2, "data_root": str(tmp / "web-data"),
        "max_active_jobs": 2, "max_active_per_user": 1, "max_job_items": 20,
        "max_batch_items": 500, "max_batch_run_items": 100, "confirm_over_items": 5,
        "tag_workbook": str(workbook),
        "users": {
            "alice": {**make_password("alice-pass-123"), "role": "user", "enabled": True, "version": 1},
            "bob": {**make_password("bob-pass-12345"), "role": "user", "enabled": True, "version": 1},
            "admin": {**make_password("admin-pass-123"), "role": "admin", "enabled": True, "version": 1},
        },
    }), encoding="utf-8")
    api_file = tmp / "config.json"
    api_file.write_text(json.dumps({
        "wan": {"provider": "dashscope", "api_key": "mock-api-key-123456789", "model": "wan3.0-video",
                "base_url": f"{mock_base}/api/v1", "default_mode": "edit",
                "poll_interval": 1, "poll_timeout": 60, "max_concurrency": 20, "query_qps": 10,
                # 单价留 null：验证代码里的兜底，而不是硬编码在请求处理里
                "price_per_second": {"480P": None, "720P": None, "1080P": None}},
        "manifest_url": str(manifest), "cos": {"enabled": False},
    }), encoding="utf-8")
    return load_settings(base_dir=tmp, web_file=web_file, api_file=api_file, load_templates=True)


def reload_settings(tmp: Path):
    """模拟重启：重新从磁盘读配置与清单。"""
    return load_settings(base_dir=tmp, web_file=tmp / "web.json",
                         api_file=tmp / "config.json", load_templates=True)


def start_server(app):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> int:
    # ---------------- 0. 限流/在飞单例（并发改造的核心事实）
    limiter = _RateLimiter(rpm=250)
    assert abs(limiter.interval - 60.0 / 250) < 1e-9, limiter.interval
    assert global_limiter() is global_limiter(), "请求速率桶必须是进程级单例"
    assert global_inflight() is global_inflight(), "在飞额度必须是进程级单例"
    cfg = WanConfig(api_key="mock-key-123456", base_url="http://127.0.0.1:1/api/v1", model="wan3.0-video")
    assert WanClient(cfg).limiter is WanClient(cfg).limiter, "所有 job 共用同一个提交桶"
    assert WanClient(cfg).query_limiter is WanClient(cfg).query_limiter, "所有 job 共用同一个轮询桶"
    assert WanClient(cfg).query_limiter is not WanClient(cfg).limiter, "提交与轮询不得共桶"
    assert WanClient(cfg).inflight is WanClient(cfg).inflight, "所有 job 共用同一份在飞额度"
    assert global_small_inflight() is global_small_inflight(), "快速通道在飞池必须稳定复用"
    assert global_small_inflight() is not global_inflight(), "快速通道必须与大批量池隔离"
    # 创建任务与轮询是两个额度：RPM 桶只管提交，RPS 桶只管查询
    assert global_query_limiter() is global_query_limiter(), "轮询桶必须稳定复用"
    assert global_query_limiter() is not global_limiter(), "轮询桶不得与创建任务共桶"
    assert abs(global_query_limiter().interval - 1 / 15.0) < 1e-9, global_query_limiter().interval
    print("  ✓ 创建任务与轮询分桶；快速通道另有独立在飞池")

    # 快速通道的两个独立计数：小批量不占大批量的 job 槽位，也不占每用户大批量额度
    assert JobManager._lane_allowed("small", "alice", {"alice": 1}, {}, 1, 0, 4, 4, 1) is True
    assert JobManager._lane_allowed("small", "alice", {}, {"alice": 1}, 0, 1, 4, 4, 1) is False
    assert JobManager._lane_allowed("small", "bob", {}, {}, 4, 4, 4, 4, 1) is False
    assert JobManager._lane_allowed("big", "bob", {}, {}, 4, 0, 4, 4, 1) is False
    assert JobManager._lane_allowed("big", "bob", {}, {}, 0, 4, 4, 4, 1) is True
    print("  ✓ 快速通道计数独立：小批量可与本人/他人的大批量并行")

    tmp = tempdir("batchtest-")
    mock_port = free_port()
    mock_base = f"http://127.0.0.1:{mock_port}"
    env = os.environ.copy()
    env["MOCK_RUNNING_POLLS"] = "5"      # 留出「在跑」窗口，用于并发点两次 produce
    mock = subprocess.Popen([sys.executable, str(MOCK), str(mock_port)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    # 第二个 mock 永远返回 FAILED：用于验证 retry-failed 的真实失败路径
    failed_base = f"http://127.0.0.1:{free_port()}"
    env_fail = os.environ.copy()
    env_fail["MOCK_TASK_MODE"] = "failed"
    env_fail["MOCK_RUNNING_POLLS"] = "0"
    mock_fail = subprocess.Popen([sys.executable, str(MOCK), failed_base.rsplit(":", 1)[1]],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env_fail)
    server = app = None
    server2 = app2 = None
    try:
        for base_url in (mock_base, failed_base):
            port = int(base_url.rsplit(":", 1)[1])
            for _ in range(100):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError(f"本地 mock 百炼服务未启动：{base_url}")

        workbook = tmp / "标签清单.xlsx"
        write_workbook(workbook, build_rows())
        manifest = build_manifest(tmp, mock_base)
        settings = build_settings(tmp, manifest, workbook, mock_base)
        assert not settings.templates_error, settings.templates_error
        info = settings.tag_workbook_info
        assert info["workbook_rows"] == READY_COUNT + 1, info        # 052/053 未打标被排除
        assert info["source_ready_templates"] == READY_COUNT, info
        assert info["untagged_skipped"] == 2, info
        # 并发配置不再被钳到 3
        assert settings.max_concurrency == 20, settings.max_concurrency
        assert settings.small_lane_items == 3, settings.small_lane_items
        assert settings.max_active_small_jobs == 4 and settings.small_lane_inflight == 12
        assert settings.max_batch_items == 500 and settings.max_batch_run_items == 100
        # 单价兜底三档齐全（config 全 null 时用公开价目表兜底）
        assert settings.unit_price("480P") == (0.3, "default"), settings.unit_price("480P")
        assert settings.unit_price("720P") == (UNIT_PRICE, "default"), settings.unit_price("720P")
        assert settings.unit_price("1080P") == (1.2, "default"), settings.unit_price("1080P")
        print("  ✓ 单 job 并发读配置到 20（不再 min(3, …)），废弃行排除、上云 50 条")

        app = WebApplication(settings)
        server, base = start_server(app)
        alice = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        bob = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        admin = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        for opener, name, password in ((alice, "alice", "alice-pass-123"),
                                       (bob, "bob", "bob-pass-12345"),
                                       (admin, "admin", "admin-pass-123")):
            code, _, _ = call(opener, base, "/api/login", "POST", {"username": name, "password": password})
            assert code == 200, (name, code)
        code, _, boot = call(alice, base, "/api/bootstrap")
        assert code == 200, code
        prompt = body(boot)["prompts"][0]
        prompt_id, prompt_text = prompt["id"], prompt["body"]
        service = body(boot)["service"]
        assert service["produce_choices"] == [5, 10, 20, 50, 100], service
        assert service["produce_min"] == 5, service
        assert service["task_categories"] == ["服装换装", "项链手串"], service

        image = io.BytesIO()
        Image.new("RGB", (256, 320), (230, 220, 210)).save(image, format="PNG")
        code, _, upload = call(alice, base, "/api/uploads", "POST", {
            "filename": "look.png",
            "data": "data:image/png;base64," + base64.b64encode(image.getvalue()).decode("ascii")})
        assert code == 201, (code, upload)
        upload_id = body(upload)["upload_id"]

        # ---------------- 1. 创建 / 绑定图 / 候选 / 锁定
        code, _, created = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-001", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "title": "秋冬打底",
            "tags": {"top": "AW26-001", "pants": "PZ-77"}})
        assert code == 201, (code, created)
        batch = body(created)["batch"]
        assert batch["tags"] == {"top": "AW26-001", "pants": "PZ-77"}, batch
        # 不传任务分类时按默认业务线记账（老调用方不用改）
        assert batch["category"] == "服装换装", batch
        # 上衣缺了必须 400
        code, _, no_tag = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-100", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "tags": {"pants": "PZ-77"}})
        assert code == 400 and "上衣" in body(no_tag)["error"], (code, no_tag)
        batch_id = batch["id"]
        assert re.fullmatch(r"[a-f0-9]{12}", batch_id), batch_id
        assert batch["state"] == "draft" and batch["total_items"] == 0, batch
        assert batch["duration"] == 7 and batch["duration_mode"] == "fixed", batch   # 默认固定 7 秒
        # 声音默认关（老行为）：批次没传 audio 时公开字段必须是 False。
        assert batch["audio"] is False, batch
        # 视频模型：批次级选择，空 = 跟随服务端默认（老调用方零改动）；认不出的模型立刻 400。
        # 版本别名（happywan-pro）归一到主模型是有意为之，见 wan_api.resolve_video_model。
        assert batch["model"] == "", batch
        for bad_model in ("sora-video", "wan3.1"):
            code, _, bad = call(alice, base, "/api/batches", "POST", {
                "batch_no": "AW26-BADMODEL", "prompt_id": prompt_id, "prompt": prompt_text,
                "resolution": "720P", "duration": 7, "model": bad_model,
                "tags": {"top": "AW26-BADMODEL"}})
            assert code == 400 and "视频模型" in body(bad)["error"], (code, bad)
        # 大小写不敏感，落盘统一小写（前端/接口传 "HappyWan" 也能收）
        code, _, hw = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-HAPPYWAN", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "model": "HappyWan",
            "tags": {"top": "AW26-HAPPYWAN"}})
        assert code == 201, (code, hw)
        hw_batch = body(hw)["batch"]
        assert hw_batch["model"] == "happywan", hw_batch
        code, _, _ = call(alice, base, f"/api/batches/{hw_batch['id']}", "DELETE")
        assert code == 200, "清理用于校验模型的草稿批次"
        code, _, dup = call(alice, base, "/api/batches", "POST", {
            "batch_no": "aw26-001", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "tags": {"top": "AW26-001"}})
        assert code == 409, (code, dup)                       # 批次号忽略大小写唯一
        code, _, _ = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-002", "prompt_id": "nope", "prompt": prompt_text,
            "resolution": "720P", "duration": 7})
        assert code == 400, "无效提示词模板必须 400"
        for bad_duration in (1, 31, 0):
            code, _, _ = call(alice, base, "/api/batches", "POST", {
                "batch_no": f"AW26-BAD{bad_duration}", "prompt_id": prompt_id,
                "prompt": prompt_text, "resolution": "720P", "duration": bad_duration})
            assert code == 400, f"duration={bad_duration} 必须拒绝（只接受 -1 或 2–30）"
        code, _, listed = call(alice, base, "/api/batches")
        assert code == 200 and len(body(listed)["batches"]) == 1, listed
        assert "items" not in body(listed)["batches"][0], "列表不返回全量条目"

        # 任务分类：显式选「项链手串」要原样存下并回显；非法分类立刻 400，不静默归类
        code, _, necklace = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-900", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "category": "项链手串",
            "tags": {"top": "AW26-900"}})
        assert code == 201, (code, necklace)
        necklace_id = body(necklace)["batch"]["id"]
        assert body(necklace)["batch"]["category"] == "项链手串", body(necklace)
        code, _, bad_cat = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-901", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "category": "珠宝首饰",
            "tags": {"top": "AW26-901"}})
        assert code == 400 and "任务分类" in body(bad_cat)["error"], (code, bad_cat)
        code, _, gone = call(alice, base, f"/api/batches/{necklace_id}", "DELETE")
        assert code == 200, (code, gone)

        # 生成声音：批次级开关，建批次时传 audio=true 要原样冻结并回显（true/"true"/1 都认）。
        code, _, voiced = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-VOICE", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "audio": True,
            "tags": {"top": "AW26-VOICE"}})
        assert code == 201, (code, voiced)
        voiced_batch = body(voiced)["batch"]
        assert voiced_batch["audio"] is True, voiced_batch
        code, _, voiced_str = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-VOICE2", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "audio": "true",
            "tags": {"top": "AW26-VOICE2"}})
        assert code == 201, (code, voiced_str)
        assert body(voiced_str)["batch"]["audio"] is True, body(voiced_str)
        for bid in (voiced_batch["id"], body(voiced_str)["batch"]["id"]):
            code, _, _ = call(alice, base, f"/api/batches/{bid}", "DELETE")
            assert code == 200, (code, bid)

        code, _, bound = call(alice, base, f"/api/batches/{batch_id}/image", "POST", {"upload_id": upload_id})
        assert code == 200 and body(bound)["image_name"] == "look.png", (code, bound)
        assert body(bound)["batch"]["image_url"] == f"/api/uploads/{upload_id}"
        code, _, img = call(alice, base, f"/api/uploads/{upload_id}")
        assert code == 200 and img[:4] == b"\x89PNG", "批次定妆图需要能取回缩略图"

        code, _, cands = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                              {"tag_filters": {}, "limit": 1000})
        assert code == 200, (code, cands)
        payload = body(cands)
        ids = [item["id"] for item in payload["items"]]
        assert "052" not in ids and "053" not in ids, "未打标的废弃模板不能进候选"
        assert "051" in ids, ids
        assert payload["filtered_total"] == READY_COUNT + 1, payload["filtered_total"]
        assert payload["ready_count"] == READY_COUNT, payload["ready_count"]
        assert not next(item for item in payload["items"] if item["id"] == "051")["ready"]
        # 默认候选顺序 = 新上传的排最前：先上传时间倒序，同时间按编号倒序（limit 截断前就排好）
        assert all("uploaded_at" in item for item in payload["items"]), payload["items"][:2]
        order_keys = [(-float(item["uploaded_at"]), -float(item["id"])) for item in payload["items"]]
        assert order_keys == sorted(order_keys), order_keys[:10]
        estimate = payload["cost_estimate"]
        # P1-5：普通用户的估算不带单价与金额；档位 count 保留（前端生产按钮靠它）
        assert "unit_price" not in estimate and "amount" not in estimate and "price_source" not in estimate, estimate
        assert [option["count"] for option in estimate["options"]] == [5, 10, 20, 50, 100], estimate
        assert all("amount" not in option for option in estimate["options"]), estimate
        code, _, admin_cands = call(admin, base, f"/api/batches/{batch_id}/candidates", "POST",
                                    {"tag_filters": {}, "limit": 1000})
        assert code == 200, admin_cands
        admin_estimate = body(admin_cands)["cost_estimate"]
        assert admin_estimate["unit_price"] == UNIT_PRICE and admin_estimate["price_source"] == "default", admin_estimate
        assert abs(admin_estimate["amount"] - 51 * (TEMPLATE_SECONDS + 7) * UNIT_PRICE) < 0.05, admin_estimate

        # 排除标签（黑名单）：命中任一排除标签即剔除，优先于包含条件
        code, _, excl = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                             {"tag_filters": {}, "tag_excludes": {"景别": ["中远景"]}, "limit": 1000})
        assert code == 200, (code, excl)
        excl_payload = body(excl)
        excl_ids = [item["id"] for item in excl_payload["items"]]
        assert "051" not in excl_ids, "排除中远景应剔掉 051"
        assert len(excl_ids) == READY_COUNT, len(excl_ids)
        assert excl_payload["exclude_skipped"] == 1, excl_payload["exclude_skipped"]
        assert excl_payload["filtered_total"] == READY_COUNT, excl_payload["filtered_total"]
        code, _, excl2 = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                              {"tag_filters": {}, "tag_excludes": {"景别": ["近景"]}, "limit": 1000})
        assert code == 200, (code, excl2)
        assert [item["id"] for item in body(excl2)["items"]] == ["051"], body(excl2)["items"]
        assert body(excl2)["exclude_skipped"] == READY_COUNT, body(excl2)["exclude_skipped"]
        # 包含与排除叠加：秋冬全中，但排除近景后只剩 051（051 是 适合春夏，不在秋冬里）
        code, _, excl3 = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                              {"tag_filters": {"景别": ["近景"]},
                               "tag_excludes": {"景别": ["近景"]}, "limit": 1000})
        assert code == 200 and body(excl3)["items"] == [], "同一标签同时包含与排除：排除优先"
        code, _, bad_excl = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                                 {"tag_filters": {}, "tag_excludes": {"景别": ["不存在的标签"]}})
        assert code == 400, (code, bad_excl)
        code, _, bad_excl2 = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                                  {"tag_filters": {}, "tag_excludes": {"不存在的分类": ["近景"]}})
        assert code == 400, (code, bad_excl2)
        print("  ✓ 排除标签：命中即剔除、计数 exclude_skipped、包含与排除叠加时排除优先、未知标签 400")
        code, _, bad = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                            {"tag_filters": {"景别": ["不存在的标签"]}})
        assert code == 400, (code, bad)
        print("  ✓ 候选只含已打标模板，响应带预估金额（单价 null 走兜底 0.6 元/秒）")

        ready_ids = [item["id"] for item in payload["items"] if item["ready"]]
        assert len(ready_ids) == READY_COUNT

        # 草稿生产清单：加入/重复/未上云/权限/移除/清空；筛选（candidates）不碰清单
        code, _, sel_detail = call(alice, base, f"/api/batches/{batch_id}")
        assert code == 200, (code, sel_detail)
        sel_batch = body(sel_detail)["batch"]
        assert sel_batch["selection_count"] == 0 and sel_batch["draft_selection"] == [], sel_batch
        code, _, sel_list = call(alice, base, "/api/batches")
        sel_row = next(row for row in body(sel_list)["batches"] if row["id"] == batch_id)
        assert sel_row["selection_count"] == 0 and "draft_selection" not in sel_row, sel_row
        code, _, added = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                               {"op": "add", "template_ids": ready_ids[:2],
                                "tag_filters": {"景别": ["近景"]}})
        assert code == 200, (code, added)
        added_batch = body(added)["batch"]
        assert added_batch["selection_count"] == 2, added_batch
        assert [row["id"] for row in added_batch["draft_selection"]] == ready_ids[:2], added_batch
        assert all(row["name"] for row in added_batch["draft_selection"]), added_batch
        assert added_batch["tag_filters"] == {"景别": ["近景"]}, added_batch
        code, _, added = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                               {"op": "add", "template_ids": [ready_ids[0], ready_ids[2]]})
        assert code == 200 and body(added)["batch"]["selection_count"] == 3, (code, added)
        code, _, bad_sel = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                                 {"op": "add", "template_ids": ["051"]})
        assert code == 400 and "云端" in body(bad_sel)["error"], (code, bad_sel)
        assert body(call(alice, base, f"/api/batches/{batch_id}")[2])["batch"]["selection_count"] == 3
        code, _, forbidden_sel = call(bob, base, f"/api/batches/{batch_id}/selection", "POST",
                                       {"op": "add", "template_ids": [ready_ids[0]]})
        assert code == 403, (code, forbidden_sel)
        code, _, removed = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                                 {"op": "remove", "template_ids": [ready_ids[0]]})
        assert code == 200 and body(removed)["batch"]["selection_count"] == 2, (code, removed)
        code, _, cleared = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                                 {"op": "clear"})
        assert code == 200 and body(cleared)["batch"]["selection_count"] == 0, (code, cleared)
        code, _, _ = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                           {"op": "add", "template_ids": ready_ids[:2]})
        assert code == 200
        print("  ✓ 草稿清单：加入/去重/未上云拦截/非 owner 403/移除/清空，筛选不写清单")

        code, _, locked = call(alice, base, f"/api/batches/{batch_id}/lock", "POST",
                               {"template_ids": ready_ids + ["051"], "confirmed": True})
        assert code == 400, (code, locked)                    # 含未上云模板必须拦下
        assert "云端" in body(locked)["error"], locked
        code, _, locked = call(alice, base, f"/api/batches/{batch_id}/lock", "POST",
                               {"template_ids": ready_ids + ready_ids[:3],
                                "tag_excludes": {"景别": ["中远景"]}, "confirmed": True})
        assert code == 200, (code, locked)
        batch = body(locked)["batch"]
        assert batch["state"] == "locked" and batch["total_items"] == READY_COUNT, batch
        assert batch["pending"] == READY_COUNT, batch
        assert batch["tag_excludes"] == {"景别": ["中远景"]}, batch["tag_excludes"]
        code, _, again = call(alice, base, f"/api/batches/{batch_id}/lock", "POST",
                              {"template_ids": ready_ids, "confirmed": True})
        assert code == 409, (code, again)
        code, _, locked_detail = call(alice, base, f"/api/batches/{batch_id}")
        locked_batch = body(locked_detail)["batch"]
        assert locked_batch["selection_count"] == 0 and locked_batch["draft_selection"] == [], locked_batch
        code, _, sel_locked = call(alice, base, f"/api/batches/{batch_id}/selection", "POST",
                                   {"op": "add", "template_ids": [ready_ids[0]]})
        assert code == 409, (code, sel_locked)
        locked_estimate = locked_batch["cost_estimate"]
        assert locked_batch["tag_excludes"] == {"景别": ["中远景"]}, locked_batch["tag_excludes"]
        assert locked_estimate["count"] == READY_COUNT, locked_estimate
        assert "amount" not in locked_estimate, locked_estimate   # P1-5：alice 非 admin 不回金额
        code, _, swap = call(alice, base, f"/api/batches/{batch_id}/image", "POST", {"upload_id": upload_id})
        assert code == 409 and "新开批次" in body(swap)["error"], swap
        code, _, noconfirm = call(alice, base, f"/api/batches/{batch_id}/lock", "POST",
                                  {"template_ids": ready_ids})
        assert code in (400, 409), "缺 confirmed 不能锁定"
        print("  ✓ 锁定校验：未上云 400、重复锁定 409、锁定后换图 409、去重后 50 条")

        # 锁定后仍可改提示词（#14）：生产时才读 batch["prompt"]，改完只影响之后的分批生产
        new_prompt = prompt_text + " 画面里人物的圆领服装换成黑色高领毛衣，其余保持不变。"
        code, _, empty = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST", {"prompt": "   "})
        assert code == 400, (code, empty)
        code, _, long = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST", {"prompt": "长" * 4001})
        assert code == 400, (code, long)
        code, _, forbidden = call(bob, base, f"/api/batches/{batch_id}/prompt", "POST", {"prompt": new_prompt})
        assert code == 403, (code, forbidden)
        code, _, edited = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST", {"prompt": new_prompt})
        assert code == 200 and body(edited)["batch"]["prompt"] == new_prompt, (code, edited)
        print("  ✓ 锁定后改提示词：空/超长 400、非 owner 403、owner 200 且详情返回新文案")

        # 热重载模板不应打断已锁定的批次（#13 / #14）
        code, _, reloaded = call(admin, base, "/api/admin/reload-templates", "POST", {})
        assert code == 200, (code, reloaded)
        reloaded_body = body(reloaded)
        assert reloaded_body["count"] == READY_COUNT + 1, reloaded_body
        assert reloaded_body["source_ready_templates"] == READY_COUNT, reloaded_body
        assert reloaded_body["untagged_skipped"] == 2, reloaded_body
        assert "manifest_unmatched" in reloaded_body and "manifest_warning" in reloaded_body
        code, _, health = call(admin, base, "/api/admin/template-health")
        assert code == 200, (code, health)
        health_body = body(health)
        assert health_body["workbook_rows"] == READY_COUNT + 1, health_body
        assert health_body["source_ready"] == READY_COUNT and health_body["untagged"] == 2, health_body
        assert abs(health_body["ready_ratio"] - READY_COUNT / (READY_COUNT + 1)) < 1e-4, health_body
        print("  ✓ reload-templates/template-health 返回上云条数与未打标数")

        # ---------------- 2. 并发点两次生产：后到者 409
        results: dict[str, tuple] = {}

        def click(tag):
            results[tag] = call(alice, base, f"/api/batches/{batch_id}/produce", "POST", {"count": 20})

        threads = [threading.Thread(target=click, args=(tag,)) for tag in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        codes = sorted(result[0] for result in results.values())
        assert codes == [201, 409], {tag: value[0] for tag, value in results.items()}
        winner = next(value for value in results.values() if value[0] == 201)
        produced = body(winner[2])
        assert produced["taken"] == 20, produced["taken"]
        assert produced["batch"]["active_job_id"] == produced["job"]["id"]
        assert produced["job"]["batch_ref"] == batch_id, produced["job"]
        assert produced["job"]["duration"] == 7 and produced["job"]["duration_mode"] == "fixed", \
            produced["job"]   # 默认固定 7 秒（自适应要显式选）
        # 不传 model 时任务落服务端默认模型（具体键，供历史/审计直接显示）
        assert produced["job"]["model"] == "wan3.0-video", produced["job"]
        # 分类随生产快照进 job：批次后来被删，管理端仍能按分类统计这笔消耗
        assert produced["job"]["category"] == "服装换装", produced["job"]
        cost = produced["cost_estimate"]
        assert "amount" not in cost and "unit_price" not in cost, cost   # P1-5：普通用户不回金额
        job_ids = [produced["job"]["id"]]
        print(f"  ✓ 并发两次 /produce：一次 201（取 20 条，duration=7），一次 409；普通用户响应无金额")

        run1_job = wait_job(alice, base, job_ids[0])
        assert run1_job["status"] == "succeeded", run1_job
        with urllib.request.urlopen(f"{mock_base}/stats", timeout=5) as response:
            mock_state = json.loads(response.read().decode("utf-8"))
        assert mock_state["last_body"]["parameters"]["duration"] == 7, mock_state["last_body"]["parameters"]
        assert mock_state["last_body"]["model"] == "wan3.0-video", mock_state["last_body"]
        # 批次没勾「生成声音」→ 组包 parameters.audio 必须仍是 false（换装默认不出声）。
        assert mock_state["last_body"]["parameters"]["audio"] is False, \
            mock_state["last_body"]["parameters"]
        batch = wait_batch(alice, base, batch_id,
                           lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                           label="第一批对账")
        assert batch["done"] == 20 and batch["pending"] == 30 and batch["failed"] == 0, batch
        print("  ✓ 第一批 20 条全部 done，active_job_id 由对账清空")

        # 锁定后改的提示词要真的被后续生产用上：第二批的 job 应带新文案
        # 这里再改一版（与第一批不同），历史页要能标出「第二批换过提示词」。
        second_prompt = new_prompt + " 第二批追加：袖口收紧，其余不变。"
        code, _, edited2 = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST",
                                {"prompt": second_prompt})
        assert code == 200, (code, edited2)
        code, _, segundo = call(alice, base, f"/api/batches/{batch_id}/produce", "POST", {"count": 50})
        assert code == 201, (code, segundo)
        produced = body(segundo)
        assert produced["taken"] == 30, produced["taken"]     # 剩余不足 50 取全部
        # job 的 public 字段不含 prompt（防止列表泄漏长文案），直接看内部记录
        assert app.jobs.jobs[produced["job"]["id"]]["prompt"] == second_prompt, \
            "第二批生产必须使用改过之后的提示词"
        job_ids.append(produced["job"]["id"])

        # 运行中也能改提示词：提交那一刻 prompt 已快照进 job（同一把锁），
        # 所以本轮 job 的文案不变，批次上的 prompt 立刻变成新值，下一轮才用它。
        mid_prompt = second_prompt + " 运行中改：只影响下一轮。"
        code, _, mid = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST",
                            {"prompt": mid_prompt})
        assert code == 200, (code, mid)
        assert body(mid)["batch"]["prompt"] == mid_prompt, mid
        assert body(mid)["batch"]["active_job_id"], "此时第二批还在跑"
        assert app.jobs.jobs[produced["job"]["id"]]["prompt"] == second_prompt, \
            "已提交那一轮的提示词快照不能被动到"
        # 改回第二批的文案，后面的轮次/历史断言仍按 second_prompt 等
        code, _, restored = call(alice, base, f"/api/batches/{batch_id}/prompt", "POST",
                                 {"prompt": second_prompt})
        assert code == 200, (code, restored)
        print("  ✓ 运行中改提示词：200 且本轮快照不变（只影响下一轮）")

        # 分批轮次的断言放在第二批跑完之后（未完成的 job 只会在明细里留空记录）

        # ---------------- 款号-模板防重账本：提交时记账 + 查询接口
        used = app.batches.usage.used("AW26-001")
        assert set(used) == set(ready_ids), (len(used), len(ready_ids))
        first = used[ready_ids[0]]
        assert first["batch_id"] == batch_id and first["batch_no"], first
        code, _, usage_raw = call(bob, base, "/api/style-usage?top=AW26-001")
        assert code == 200, (code, usage_raw)
        assert set(body(usage_raw)["used"]) == set(ready_ids), usage_raw
        code, _, nobody = call(urllib.request.build_opener(), base, "/api/style-usage?top=AW26-001")
        assert code in (401, 403), code
        code, _, blank = call(bob, base, "/api/style-usage?top=")
        assert code == 200 and body(blank)["used"] == {}, blank
        print("  ✓ 款号-模板账本：生产提交即记账，/api/style-usage 可查、未登录拒绝")

        # ---------------- 候选「隐藏已用」：把本款号生产过的模板筛掉（第 2 步筛选模板用）
        code, _, all_cands = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                                  {"tag_filters": {}, "limit": 1000})
        assert code == 200, (code, all_cands)
        all_payload = body(all_cands)
        assert all_payload["hide_used"] is False and all_payload["used_skipped"] == 0, all_payload
        assert all_payload["filtered_total"] == READY_COUNT + 1, all_payload["filtered_total"]
        code, _, hid = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                            {"tag_filters": {}, "limit": 1000, "hide_used": True})
        assert code == 200, (code, hid)
        hid_payload = body(hid)
        hid_ids = [item["id"] for item in hid_payload["items"]]
        assert hid_payload["hide_used"] is True, hid_payload
        assert hid_payload["used_skipped"] == READY_COUNT, hid_payload["used_skipped"]
        assert not set(hid_ids) & set(ready_ids), hid_ids
        assert hid_ids == ["051"], hid_ids                     # 只剩未上云的那条，ready_count=0
        assert hid_payload["filtered_total"] == 1, hid_payload["filtered_total"]
        assert hid_payload["ready_count"] == 0, hid_payload["ready_count"]
        # hide_used 只能是布尔 true：字符串 "true" 不算，避免前端传错类型静默生效
        code, _, loose = call(alice, base, f"/api/batches/{batch_id}/candidates", "POST",
                              {"tag_filters": {}, "limit": 1000, "hide_used": "true"})
        assert code == 200 and body(loose)["hide_used"] is False, loose
        print("  ✓ 候选「隐藏已用」：hide_used=true 筛掉本款号生产过的 50 条，其余筛选不受影响")
        run2_job = wait_job(alice, base, job_ids[1])
        assert run2_job["status"] == "succeeded", run2_job
        batch = wait_batch(alice, base, batch_id,
                           lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                           label="第二批对账")
        assert batch["done"] == READY_COUNT and batch["pending"] == 0, batch

        # 分批轮次：历史明细要能看出每条属于第几批，以及哪一批换了提示词
        code, _, hist_raw = call(alice, base, f"/api/history/groups/{batch_id}")
        assert code == 200, (code, hist_raw)
        hist = body(hist_raw)
        runs = hist["runs"]
        assert [run["no"] for run in runs] == [1, 2], runs
        assert runs[0]["count"] == 20 and runs[1]["count"] == 30, runs
        assert runs[1]["prompt"] == second_prompt, runs[1]
        assert runs[0]["prompt"] and runs[0]["prompt"] != runs[1]["prompt"], runs
        assert runs[0]["prompt_changed"] is False and runs[1]["prompt_changed"] is True, runs
        assert all(row["run_total"] == 2 for row in hist["items"]), hist["items"][:2]
        # 每条生产出来的视频一个稳定唯一 ID；50 条明细里不能出现重复。
        hist_uids = [row.get("record_id") for row in hist["items"]]
        assert all(hist_uids) and len(hist_uids) == len(set(hist_uids)) == READY_COUNT, hist_uids[:5]
        first_rows = [row for row in hist["items"] if row["run_no"] == 1]
        second_rows = [row for row in hist["items"] if row["run_no"] == 2]
        assert len(first_rows) == 20 and len(second_rows) == 30, (len(first_rows), len(second_rows))
        assert all(row["run_nos"] == [1] for row in first_rows), first_rows[:2]
        assert all(row["run_nos"] == [2] for row in second_rows), second_rows[:2]
        # 任务详情带「这条任务用的提示词」与「第几批」；列表接口仍然不带 prompt
        code, _, detail_raw = call(alice, base, f"/api/jobs/{job_ids[0]}")
        assert code == 200, (code, detail_raw)
        detail = body(detail_raw)["job"]
        assert detail["prompt"] == runs[0]["prompt"], detail
        assert detail["batch_run"]["no"] == 1 and detail["batch_run"]["total"] == 2, detail
        # 任务详情与历史明细必须给同一个视频 ID，否则两处对不上。
        detail_uids = {str(rec["id"]): rec.get("record_id") for rec in detail["records"]}
        first_hist = {row["template_id"]: row["record_id"] for row in first_rows}
        assert detail_uids == first_hist, (detail_uids, first_hist)
        assert all(detail_uids.values()), detail_uids
        assert "prompt" not in body(call(alice, base, "/api/jobs")[2])["jobs"][0], \
            "列表每 3.5 秒轮询，不能带最多 4000 字的提示词正文"
        print("  ✓ 分批轮次：第 1/2 批可分辨、第二批标「提示词已改」、任务详情带快照提示词")
        code, _, detail = call(alice, base, f"/api/batches/{batch_id}")
        items = body(detail)["items"]
        template_ids = [item["template_id"] for item in items]
        assert len(template_ids) == len(set(template_ids)) == READY_COUNT, "同批次内不能出现重复模板"
        assert all(item["state"] == "done" for item in items), items
        assigned = [item["job_id"] for item in items]
        assert len([value for value in assigned if value == job_ids[0]]) == 20, assigned
        assert len([value for value in assigned if value == job_ids[1]]) == 30, assigned
        code, _, filtered = call(alice, base, f"/api/batches/{batch_id}?item_state=done")
        assert code == 200 and len(body(filtered)["items"]) == READY_COUNT
        assert all(item["download_url"] for item in body(filtered)["items"]), "done 条目要带 download_url"
        assert all(isinstance(item["verify_warn"], str) for item in body(filtered)["items"]), \
            "每条 done 条目都要有 verify_warn（可能为空串）"
        # 注入一条质量提示，证明 verify.warn 的取数链路真的通（mock 产不出时长异常）
        warn_tid = items[0]["template_id"]
        for rec in app.jobs.jobs[items[0]["job_id"]]["records"]:
            if str(rec.get("id")) == warn_tid:
                rec["verify"] = {"size_kb": 120, "warn": "时长 9.0s 与预期 7s 不符"}
        code, _, patched = call(alice, base, f"/api/batches/{batch_id}")
        patched_items = {row["template_id"]: row for row in body(patched)["items"]}
        assert patched_items[warn_tid]["verify_warn"] == "时长 9.0s 与预期 7s 不符", patched_items[warn_tid]
        assert patched_items[warn_tid]["state"] == "done", "质量提示不能改变条目状态"
        # 详情要能直接给「重开已锁定批次」的金额，不必再拉候选
        detail_estimate = body(filtered)["batch"]["cost_estimate"]
        assert "unit_price" not in detail_estimate, detail_estimate     # P1-5：alice 非 admin
        assert detail_estimate["count"] == 0, detail_estimate          # 已无待生产
        assert [option["count"] for option in detail_estimate["options"]] == [5, 10, 20, 50, 100]
        assert all(option.get("amount") is None for option in detail_estimate["options"]), detail_estimate
        code, _, admin_detail = call(admin, base, f"/api/batches/{batch_id}")
        admin_estimate = body(admin_detail)["batch"]["cost_estimate"]
        assert admin_estimate["unit_price"] == UNIT_PRICE, admin_estimate
        assert admin_estimate["options"][0]["amount"] is not None, admin_estimate
        code, _, filtered = call(alice, base, f"/api/batches/{batch_id}?item_state=pending")
        assert code == 200 and body(filtered)["items"] == []
        # v3：30 这类非档位整数已合法，能拦住的是越过单次上限
        code, _, invalid = call(alice, base, f"/api/batches/{batch_id}/produce", "POST", {"count": 1000})
        assert code == 400, (code, invalid)
        print("  ✓ 两批 20+30 全部 done，50 条模板 ID 无重复")

        # 打包下载
        code, headers, zipped = call(alice, base, f"/api/batches/{batch_id}/files.zip")
        assert code == 200 and headers.get("Content-Type", "").startswith("application/zip"), code
        names = zipfile.ZipFile(io.BytesIO(zipped)).namelist()
        assert len(names) == READY_COUNT, len(names)
        print(f"  ✓ 批次产物打包 {len(names)} 个 mp4")

        # ---------------- 3. 越权
        code, _, _ = call(bob, base, f"/api/batches/{batch_id}")
        assert code == 403, code
        code, _, _ = call(bob, base, f"/api/batches/{batch_id}/produce", "POST", {"count": 20})
        assert code == 403, code
        code, _, _ = call(bob, base, "/api/batches?scope=all")
        assert code == 403, code
        code, _, admin_list = call(admin, base, "/api/batches?scope=all")
        assert code == 200 and len(body(admin_list)["batches"]) == 1
        print("  ✓ 非 owner 403，admin scope=all 可看")

        # ---------------- 4. 历史分组
        code, _, trial = call(alice, base, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": "001", "count": 1,
            "prompt_id": prompt_id, "prompt": prompt_text, "resolution": "720P", "duration": 5,
            "tags": {"top": "AW26-TRIAL"}})
        assert code == 201, (code, trial)
        trial_job = body(trial)["job"]
        assert trial_job["batch_ref"] == "", trial_job           # 试跑页没有批次归属
        wait_job(alice, base, trial_job["id"])

        code, _, groups = call(alice, base, "/api/history/groups")
        assert code == 200, (code, groups)
        rows = body(groups)["groups"]
        keyed = {row["key"]: row for row in rows}
        assert batch_id in keyed, rows
        assert keyed[batch_id]["batch_no"] == "AW26-001", keyed[batch_id]
        assert keyed[batch_id]["job_count"] == 2 and keyed[batch_id]["total"] == READY_COUNT, keyed
        assert keyed[batch_id]["success"] == READY_COUNT and keyed[batch_id]["failed"] == 0, keyed
        for row in rows:
            assert row["success"] + row["failed"] + row["unfinished"] == row["total"], row
            assert row["state_sig"], row
        assert "__ungrouped__" in keyed, rows
        assert keyed["__ungrouped__"]["is_ungrouped"] is True, keyed["__ungrouped__"]
        assert keyed["__ungrouped__"]["job_count"] == 1, keyed["__ungrouped__"]
        # 通道计数：小批量试跑落 small，批次生产落 big，历史页据此分离
        assert keyed["__ungrouped__"]["small_jobs"] == 1 and keyed["__ungrouped__"]["big_jobs"] == 0, keyed
        assert keyed[batch_id]["big_jobs"] == 2 and keyed[batch_id]["small_jobs"] == 0, keyed
        code, _, small_only = call(alice, base, "/api/jobs?lane=small&limit=50")
        assert code == 200 and body(small_only)["total"] == 1, small_only
        stamps = [r["last_at"] for r in rows]
        assert stamps == sorted(stamps, reverse=True), "分组按最近更新倒序，未分组不再钉在最后"
        # 管理员按账户分组：账户卡收该账户的全部任务（批次多轮 + 试跑），批次号在行上。
        code, _, admin_groups = call(admin, base, "/api/history/groups?scope=all&group_by=owner")
        assert code == 200, (code, admin_groups)
        admin_rows = body(admin_groups)["groups"]
        assert "empty_batches" in body(admin_groups), admin_groups
        owner_row = next((r for r in admin_rows if r["key"] == "__owner__:alice"), None)
        assert owner_row and owner_row["group_kind"] == "owner" and owner_row["owner"] == "alice", admin_rows
        assert owner_row["total"] == READY_COUNT + 1, owner_row
        code, _, owner_items = call(admin, base, "/api/history/groups/__owner__:alice?offset=0&limit=200")
        assert code == 200 and body(owner_items)["total"] == READY_COUNT + 1, owner_items
        owner_batch_nos = {item["batch_no"] for item in body(owner_items)["items"]}
        assert owner_batch_nos == {"AW26-001", ""}, owner_batch_nos
        code, _, denied = call(alice, base, "/api/history/groups/__owner__:alice")
        assert code == 403, (code, denied)
        # 按批次分组仍是原来的单一大组
        code, _, plain = call(admin, base, "/api/history/groups?scope=all")
        assert code == 200 and any(r["key"] == "__ungrouped__" for r in body(plain)["groups"]), plain
        print("  ✓ 管理员按账户分组、空批次计数、虚拟组权限与明细")
        code, _, hist = call(alice, base, f"/api/history/groups/{batch_id}?offset=0&limit=200")
        assert code == 200, (code, hist)
        hist_body = body(hist)
        assert hist_body["total"] == READY_COUNT, hist_body["total"]
        first = hist_body["items"][0]
        assert first["template_name"].endswith(".mp4") and first["download_url"], first
        assert first["owner"] == "alice" and first["created_at"] > 0, first
        assert first["batch_no"] == "AW26-001" and first["job_status"], first
        # 对比层要「对应的定妆图」：每条记录都带 job 自己的素材图（uploads/<id>）
        assert first["image_url"] == f"/api/uploads/{upload_id}", first
        hist_warn = {row["template_id"]: row["verify_warn"] for row in hist_body["items"]}
        assert hist_warn[warn_tid] == "时长 9.0s 与预期 7s 不符", "历史分组行也要带同口径的 verify_warn"
        code, _, hist = call(alice, base, "/api/history/groups/__ungrouped__")
        assert code == 200 and body(hist)["total"] == 1, hist
        # 试跑（未分组）没有批次级定妆图，只能靠 job 自己的素材图 —— 这里必须非空
        assert body(hist)["items"][0]["image_url"] == f"/api/uploads/{upload_id}", body(hist)["items"][0]

        # ---------------- 4.1 历史行「重跑」：取回这条当时的原始配置
        ung_item = body(hist)["items"][0]
        rerun_path = (f"/api/jobs/{ung_item['job_id']}/rerun-config"
                      f"?template_id={ung_item['template_id']}")
        code, _, raw_rerun = call(alice, base, rerun_path)
        assert code == 200, (code, raw_rerun)
        cfg = body(raw_rerun)["config"]
        assert cfg["template_id"] == ung_item["template_id"] and cfg["template_name"], cfg
        assert cfg["prompt"] == prompt_text and cfg["prompt_id"] == prompt_id, cfg
        assert cfg["resolution"] == "720P" and int(cfg["duration"]) == 5, cfg
        assert cfg["tags"] == {"top": "AW26-TRIAL"}, cfg
        assert len(cfg["images"]) == 1, cfg
        assert cfg["images"][0]["upload_id"] == upload_id, cfg
        assert cfg["images"][0]["url"] == f"/api/uploads/{upload_id}", cfg
        assert cfg["images"][0]["available"] is True, cfg
        assert cfg["owner"] == "alice" and cfg["cross_account"] is False, cfg
        # 管理员跨账户重跑：图片要按**原任务**的 owner 校验，不能按 admin 自己，
        # 否则一律判失效、提交按钮被禁用。新任务记在谁名下要说清楚。
        code, _, admin_rr = call(admin, base, rerun_path)
        assert code == 200, (code, admin_rr)
        admin_cfg = body(admin_rr)["config"]
        assert admin_cfg["owner"] == "alice" and admin_cfg["cross_account"] is True, admin_cfg
        assert admin_cfg["images"][0]["available"] is True, admin_cfg
        # 服务器磁盘路径绝不能下发到浏览器
        assert "path" not in cfg["images"][0] and "image_path" not in cfg, cfg
        code, _, rr = call(bob, base, rerun_path)
        assert code == 403, (code, rr)
        code, _, rr = call(alice, base, f"/api/jobs/{ung_item['job_id']}/rerun-config?template_id=nope")
        assert code == 404, (code, rr)
        code, _, rr = call(alice, base, "/api/jobs/ffffffffffff/rerun-config")
        assert code == 404, (code, rr)
        print("  ✓ 重跑配置：回带原图 upload_id / 提示词 / 模板 / 标签，越权与错模板被拦住")

        code, _, missing = call(alice, base, "/api/history/groups/ffffffffffff")
        assert code == 404, (code, missing)
        print("  ✓ 历史分组：批次聚 2 个 job/50 条，试跑落 __ungrouped__")

        # ---------------- 4.5 retry-failed：真失败 → 条目落 failed → 重跑成功
        code, _, created2 = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-002", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": -1, "upload_id": upload_id,
            "tags": {"top": "AW26-002"}})
        assert code == 201, (code, created2)
        batch2 = body(created2)["batch"]
        assert batch2["image_name"] == "look.png", batch2      # 创建时可直接带图
        code, _, locked2 = call(alice, base, f"/api/batches/{batch2['id']}/lock", "POST",
                                {"template_ids": ready_ids[:5], "confirmed": True})
        assert code == 200, (code, locked2)
        settings.config["WAN_BASE_URL"] = f"{failed_base}/api/v1"     # 让云端任务必然失败
        try:
            code, _, broken = call(alice, base, f"/api/batches/{batch2['id']}/produce", "POST", {"count": 20})
            assert code == 201, (code, broken)
            assert body(broken)["taken"] == 5, body(broken)
            assert body(broken)["job"]["duration"] == -1, body(broken)["job"]   # 老口径 -1 仍可用
            wait_job(alice, base, body(broken)["job"]["id"])
            batch2 = wait_batch(alice, base, batch2["id"],
                                lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                                label="失败批次对账")
            assert batch2["failed"] == 5 and batch2["done"] == 0, batch2
            code, _, detail2 = call(alice, base, f"/api/batches/{batch2['id']}?item_state=failed")
            assert code == 200 and len(body(detail2)["items"]) == 5, detail2
            assert all(item["error"] for item in body(detail2)["items"]), "失败条目必须带原因"
        finally:
            settings.config["WAN_BASE_URL"] = f"{mock_base}/api/v1"
        code, _, retried = call(alice, base, f"/api/batches/{batch2['id']}/retry-failed", "POST", {"count": 10})
        assert code == 201, (code, retried)
        assert body(retried)["taken"] == 5, body(retried)
        wait_job(alice, base, body(retried)["job"]["id"])
        batch2 = wait_batch(alice, base, batch2["id"],
                            lambda b: b["active_job_id"] == "" and b["done"] == 5,
                            label="重试完成")
        assert batch2["failed"] == 0 and batch2["done"] == 5, batch2
        print("  ✓ retry-failed：5 条失败带原因，重跑后全部 done")

        # ---------------- 4.55 rerun：按模板号勾选重跑（不看原状态，done 也能再跑）
        rerun_path = f"/api/batches/{batch2['id']}/rerun"
        done_items = [item for item in app.batches.batches[batch2["id"]]["items"]
                      if item["state"] == "done"]
        assert len(done_items) == 5, done_items
        pick = [done_items[0]["template_id"], done_items[1]["template_id"]]
        code, _, rerun = call(alice, base, rerun_path, "POST", {"template_ids": pick})
        assert code == 201, (code, rerun)
        assert body(rerun)["taken"] == 2, body(rerun)
        # 重跑轮要能和正常生产分开：runs 里 kind=rerun，数量是勾选条数
        last_run = body(rerun)["batch"]["runs"][-1]
        assert last_run["kind"] == "rerun" and last_run["count"] == 2, last_run
        # 单轮单 active_job：正在跑时再点必须 409
        code, _, busy = call(alice, base, rerun_path, "POST", {"template_ids": pick})
        assert code == 409, (code, busy)
        wait_job(alice, base, body(rerun)["job"]["id"])
        batch2 = wait_batch(alice, base, batch2["id"],
                            lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                            label="重跑完成")
        assert batch2["done"] == 5 and batch2["failed"] == 0, batch2
        code, _, view2 = call(alice, base, f"/api/batches/{batch2['id']}")
        assert body(view2)["batch"]["runs"][-1]["kind"] == "rerun", body(view2)["batch"]["runs"][-1]
        # 历史明细：重跑行必须自带「重跑」标记，并指回这条模板最早出现在第几批；
        # 原批那一行反过来要知道自己后来被重跑过（rerun_nos）。
        code, _, hist2_raw = call(alice, base,
                                  f"/api/history/groups/{batch2['id']}?offset=0&limit=200")
        assert code == 200, (code, hist2_raw)
        hist2 = body(hist2_raw)
        # 这个批次前面还跑过 retry-failed（第 2 轮），所以重跑落在第 3 轮：
        # 断言一律按 runs 里的实际轮次推，别把「第一批之后就是重跑」写死。
        rerun_no = max(run["no"] for run in hist2["runs"])
        assert hist2["runs"][-1]["kind"] == "rerun", hist2["runs"]
        rerun_rows = [row for row in hist2["items"] if row.get("run_kind") == "rerun"]
        assert len(rerun_rows) == 2, hist2["items"]
        assert {row["template_id"] for row in rerun_rows} == set(pick), rerun_rows
        assert all(row["run_no"] == rerun_no and row["rerun_of"] == 1
                   for row in rerun_rows), rerun_rows
        origin_rows = [row for row in hist2["items"]
                       if row["template_id"] in pick and row.get("run_kind") == "produce"]
        assert origin_rows, hist2["items"]
        assert all(row["rerun_nos"] == [rerun_no] for row in origin_rows), origin_rows
        assert len(hist2["items"]) == sum(num for num in
                                          (5, 5, 2)), len(hist2["items"])   # 原批 + 重试 + 重跑
        code, _, groups2 = call(alice, base, "/api/history/groups?lane=big")
        card = next(row for row in body(groups2)["groups"] if row["key"] == batch2["id"])
        assert card["rerun_runs"] == 1, card
        print("  ✓ rerun：勾选 2 条已完成条目重跑 → 成功、轮次标 kind=rerun、跑时再点 409")
        print("  ✓ 历史明细：重跑行标 run_kind=rerun 并指回首次轮次，原批行标「已被重跑」，卡片含重跑轮数")

        # 参数与权限边界：空选 / 超上限 / 不在清单 / 非 owner
        code, _, empty_pick = call(alice, base, rerun_path, "POST", {"template_ids": []})
        assert code == 400, (code, empty_pick)
        too_many = [f"x{i}" for i in range(settings.max_batch_run_items + 1)]
        code, _, over = call(alice, base, rerun_path, "POST", {"template_ids": too_many})
        assert code == 400, (code, over)
        code, _, missing_pick = call(alice, base, rerun_path, "POST",
                                    {"template_ids": ["no-such-template"]})
        assert code == 404, (code, missing_pick)
        code, _, forbidden = call(bob, base, rerun_path, "POST", {"template_ids": pick})
        assert code == 403, (code, forbidden)
        print("  ✓ rerun 边界：空选 400、超上限 400、不在清单 404、非 owner 403")

        # 云端已出片只是下载失败的条目：拒绝重跑（二次计费），只能「复查补下载」
        with app.batches.mutex:
            flagged = next(item for item in app.batches.batches[batch2["id"]]["items"]
                           if item["template_id"] == pick[0])
            flagged["download_failed"] = True
        try:
            code, _, dl_failed = call(alice, base, rerun_path, "POST", {"template_ids": [pick[0]]})
            assert code == 409, (code, dl_failed)
            assert "复查补下载" in body(dl_failed)["error"], body(dl_failed)
        finally:
            with app.batches.mutex:
                flagged.pop("download_failed", None)
        print("  ✓ rerun 拒绝「云端已出片、只是下载失败」的条目（提示复查补下载）")

        # ---------------- 4.6 草稿清单持久化：重启前建一个带 2 条的草稿
        code, _, created_sel = call(alice, base, "/api/batches", "POST", {
            "batch_no": "AW26-SEL", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "upload_id": upload_id,
            "tags": {"top": "AW26-SEL"}})
        assert code == 201, (code, created_sel)
        sel_id = body(created_sel)["batch"]["id"]
        code, _, added = call(alice, base, f"/api/batches/{sel_id}/selection", "POST",
                               {"op": "add", "template_ids": ready_ids[:2]})
        assert code == 200 and body(added)["batch"]["selection_count"] == 2, (code, added)

        # ---------------- 5. 重启后加载 + 读时对账
        state_path = Path(settings.data_dir) / "batches" / f"{batch_id}.json"
        snapshot = json.loads(state_path.read_text(encoding="utf-8"))
        assert snapshot["active_job_id"] == "" and snapshot["done"] == READY_COUNT

        # 先停服务，再把清单改成「重启时崩溃」的样子
        server.shutdown()
        server.server_close()
        server = None
        app.jobs.shutdown()
        app = None
        time.sleep(0.2)

        killed = snapshot["items"][0]                       # 属于第一个 job 的成功条目
        killed.update({"state": "producing", "job_id": job_ids[0]})
        orphan = snapshot["items"][-1]                      # job 里查不到 → 必须回 pending
        orphan.update({"state": "producing", "job_id": job_ids[0]})
        snapshot["active_job_id"] = job_ids[0]
        snapshot["done"] = READY_COUNT - 2
        snapshot["pending"] = 0
        snapshot["producing"] = 2
        state_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

        settings2 = reload_settings(tmp)
        app2 = WebApplication(settings2)
        sel_loaded = app2.batches.batches[sel_id]
        assert [entry["template_id"] for entry in sel_loaded["draft_selection"]] == ready_ids[:2], sel_loaded
        reloaded = app2.batches.batches[batch_id]
        assert reloaded["active_job_id"] == "", reloaded["active_job_id"]
        assert reloaded["producing"] == 0, reloaded
        assert reloaded["items"][0]["state"] == "done", reloaded["items"][0]
        assert reloaded["items"][-1]["state"] == "pending", reloaded["items"][-1]
        assert reloaded["done"] == READY_COUNT - 1 and reloaded["pending"] == 1, reloaded
        server2, base2 = start_server(app2)
        code, _, sel_detail2 = call(alice, base2, f"/api/batches/{sel_id}")
        assert code == 200, (code, sel_detail2)
        sel_batch2 = body(sel_detail2)["batch"]
        assert [row["id"] for row in sel_batch2["draft_selection"]] == ready_ids[:2], sel_batch2
        assert sel_batch2["selection_count"] == 2, sel_batch2
        code, _, sel_locked = call(alice, base2, f"/api/batches/{sel_id}/lock", "POST",
                                   {"confirmed": True})
        assert code == 200 and body(sel_locked)["batch"]["total_items"] == 2, (code, sel_locked)
        code, _, listed = call(alice, base2, "/api/batches")
        assert code == 200 and batch_id in {row["id"] for row in body(listed)["batches"]}, listed
        print("  ✓ 重启后批次状态正确加载：成功条目收敛 done、查不到的 producing 回 pending")

        code, _, resumed = call(alice, base2, f"/api/batches/{batch_id}/produce", "POST", {"count": 20})
        assert code == 201, (code, resumed)
        assert body(resumed)["taken"] == 1, body(resumed)      # 只剩 1 条可生产
        wait_job(alice, base2, body(resumed)["job"]["id"])
        batch = wait_batch(alice, base2, batch_id,
                           lambda b: b["active_job_id"] == "" and b["done"] == READY_COUNT,
                           label="重启后补生产")
        print("  ✓ 重启后剩余 1 条可继续生产")

        code, _, closed = call(alice, base2, f"/api/batches/{batch_id}/close", "POST", {})
        assert code == 200 and body(closed)["batch"]["state"] == "closed", closed
        code, _, denied = call(alice, base2, f"/api/batches/{batch_id}/produce", "POST", {"count": 20})
        assert code == 409, (code, denied)
        code, _, retry = call(alice, base2, f"/api/batches/{batch_id}/retry-failed", "POST", {"count": 10})
        assert code == 409, (code, retry)                     # 没有失败项
        code, _, frozen = call(alice, base2, f"/api/batches/{batch_id}/prompt", "POST", {"prompt": "关闭后不能再改"})
        assert code == 409, (code, frozen)                    # 批次已关闭，提示词一并冻结
        closed_item = next(item for item in app2.batches.batches[batch_id]["items"]
                           if item["state"] == "done")
        code, _, no_rerun = call(alice, base2, f"/api/batches/{batch_id}/rerun", "POST",
                                 {"template_ids": [closed_item["template_id"]]})
        assert code == 409, (code, no_rerun)                  # 关闭后也不能再重跑
        print("  ✓ 关闭后 409（produce / retry-failed / prompt / rerun），retry-failed 无失败项也 409")

        # ---------------- 6. 删除批次：DELETE /api/batches/{id}
        state_dir = Path(settings2.data_dir)
        batches_dir = state_dir / "batches"
        jobs_dir = state_dir / "jobs"
        output_dir = state_dir / "output"

        def snapshot_products() -> tuple:
            """jobs/ 与 output/ 下已落盘文件的名字+大小；删批次绝不能动它们。

            原子写留下的 *.tmp（jobs.py/_save、jobs.py:download 的临时文件）是瞬时文件，
            不纳入快照，否则生产中被误判成「删了文件」。
            """
            rows = []
            for folder in (jobs_dir, output_dir):
                for path in sorted(folder.rglob("*")):
                    if not path.is_file() or path.suffix in {".tmp", ".part", ".download"}:
                        continue
                    rows.append((str(path.relative_to(state_dir)).replace("\\", "/"),
                                 path.stat().st_size))
            return tuple(rows)

        def make_batch(batch_no, **extra):
            code, _, raw = call(alice, base2, "/api/batches", "POST", {
                "batch_no": batch_no, "prompt_id": prompt_id, "prompt": prompt_text,
                "resolution": "720P", "duration": 7,
                "tags": {"top": batch_no}, **extra})
            assert code == 201, (batch_no, code, raw)
            return body(raw)["batch"]["id"]

        assert snapshot_products(), "产物快照不能为空，否则『没动文件』的断言无意义"

        # 6.1 owner 删 draft → 200 + {ok,id}，文件消失、列表消失、详情与重复删 404
        draft_id = make_batch("AW26-DEL1")
        draft_path = batches_dir / f"{draft_id}.json"
        assert draft_path.is_file(), draft_path
        code, _, raw = call(alice, base2, f"/api/batches/{draft_id}", "DELETE")
        assert code == 200, (code, raw)
        assert body(raw) == {"ok": True, "id": draft_id}, body(raw)
        assert not draft_path.exists(), "批次 JSON 必须被删掉"
        assert draft_id not in {row["id"] for row in body(call(alice, base2, "/api/batches")[2])["batches"]}
        assert draft_id not in app2.batches.batches, "内存索引也要清掉"
        code, _, raw = call(alice, base2, f"/api/batches/{draft_id}", "DELETE")
        assert code == 404 and body(raw)["ok"] is False, (code, raw)
        code, _, raw = call(alice, base2, f"/api/batches/{draft_id}")
        assert code == 404, (code, raw)                    # 删除后详情 404
        print("  ✓ owner 删 draft：200＋{ok,id}，文件/列表条目消失，详情与重复删 404")

        # 6.2 非 owner → 403（文件仍在）；admin scope=all 删他人批次 → 200
        other_id = make_batch("AW26-DEL2")
        other_path = batches_dir / f"{other_id}.json"
        code, _, raw = call(bob, base2, f"/api/batches/{other_id}", "DELETE")
        assert code == 403 and body(raw)["ok"] is False, (code, raw)
        assert other_path.is_file(), "403 不能把文件删掉"
        assert other_id in app2.batches.batches
        assert other_id in {row["id"] for row in body(call(admin, base2, "/api/batches?scope=all")[2])["batches"]}
        code, _, raw = call(admin, base2, f"/api/batches/{other_id}", "DELETE")
        assert code == 200 and body(raw)["id"] == other_id, (code, raw)
        assert not other_path.exists()
        print("  ✓ 非 owner 删 403（文件仍在、批次还在）；admin scope=all 可删他人批次 200")

        # 6.3 不存在的 id → 404
        code, _, raw = call(alice, base2, "/api/batches/ffffffffffff", "DELETE")
        assert code == 404 and body(raw)["ok"] is False, (code, raw)
        print("  ✓ 不存在的 id 删除 404（未登录另行 401，见 server 的 _user）")

        # 6.4 生产中的批次 → 409；停稳后 locked 批次 → 200，且产物文件一个没少
        live_id = make_batch("AW26-DEL3", upload_id=upload_id)
        live_path = batches_dir / f"{live_id}.json"
        code, _, raw = call(alice, base2, f"/api/batches/{live_id}/lock", "POST",
                            {"template_ids": ready_ids[:3], "confirmed": True})
        assert code == 200, (code, raw)
        code, _, raw = call(alice, base2, f"/api/batches/{live_id}/produce", "POST", {"count": 20})
        assert code == 201, (code, raw)
        running_job = body(raw)["job"]["id"]
        assert body(raw)["taken"] == 3 and body(raw)["batch"]["active_job_id"] == running_job, body(raw)
        assert app2.jobs.jobs[running_job]["status"] not in {
            "succeeded", "partial", "failed", "canceled"}, "这条断言要求 job 此刻真的在跑"
        stop_check = {name for name, _size in snapshot_products()}
        code, _, raw = call(alice, base2, f"/api/batches/{live_id}", "DELETE")
        assert code == 409, (code, raw)
        assert body(raw)["error"] == "批次正在生产中，请等待生产结束或取消任务后再删除", body(raw)
        assert live_path.is_file(), "409 不能删掉文件"
        assert live_id in app2.batches.batches, "409 后批次必须还在"
        # job 在跑会新增产物，所以这里只断言「没有被删掉的文件」，不比整个快照
        assert stop_check - {name for name, _size in snapshot_products()} == set(), \
            "409 不能删掉 jobs/output 下任何已有文件"
        wait_job(alice, base2, running_job)
        stopped = wait_batch(alice, base2, live_id, lambda b: b["active_job_id"] == "", label="删除前排空")
        assert stopped["state"] == "locked", stopped        # 生产不改批次状态，仍是 locked
        products_before = snapshot_products()               # job 已终态，此刻不再有人写产物
        code, _, raw = call(alice, base2, f"/api/batches/{live_id}", "DELETE")
        assert code == 200 and body(raw)["id"] == live_id, (code, raw)
        assert not live_path.exists(), "locked 批次也要允许删除"
        assert snapshot_products() == products_before, "删除批次绝不能动 jobs/output 下的产物"
        print("  ✓ 生产中 409（文案与契约一致、文件仍在）；停稳后 locked 批次删 200，产物文件一个没少")

        # 6.5 删掉已关闭批次 → 200；历史分组：批次分组消失、job 落回 __ungrouped__
        closed_path = batches_dir / f"{batch_id}.json"
        assert closed_path.is_file()
        # 该批次名下的 job（含重启后补生产的那次，共 3 个）——删批次后它们都要落回未分组
        moved_ids = {str(job.get("id")) for job in app2.jobs.jobs.values()
                     if str(job.get("batch_ref") or "") == batch_id}
        moved_records = sum(len(app2.jobs.jobs[job_id].get("records") or []) for job_id in moved_ids)
        assert len(moved_ids) == 3 and moved_records == READY_COUNT + 1, (len(moved_ids), moved_records)
        groups_before = {row["key"]: row for row in body(call(alice, base2, "/api/history/groups")[2])["groups"]}
        assert batch_id in groups_before, groups_before
        ungrouped_before = groups_before["__ungrouped__"]
        products_before = snapshot_products()
        code, _, raw = call(alice, base2, f"/api/batches/{batch_id}", "DELETE")
        assert code == 200 and body(raw)["id"] == batch_id, (code, raw)
        assert not closed_path.exists()
        assert snapshot_products() == products_before, "删除批次不能碰 web-data/output/ 与 web-data/jobs/"
        for job_id in sorted(moved_ids):
            assert (jobs_dir / f"{job_id}.json").is_file(), f"job 文件不该被删：{job_id}"
            assert app2.jobs.jobs[job_id]["batch_ref"] == batch_id, "batch_ref 必须保持原值（历史不回写）"
        rows_after = body(call(alice, base2, "/api/history/groups")[2])["groups"]
        keyed_after = {row["key"]: row for row in rows_after}
        assert batch_id not in keyed_after, "删除后历史分组不能再出现该批次"
        assert "__ungrouped__" in keyed_after, rows_after
        assert [r["last_at"] for r in rows_after] == sorted(
            [r["last_at"] for r in rows_after], reverse=True), "分组按最近更新倒序"
        ungrouped_after = keyed_after["__ungrouped__"]
        assert ungrouped_after["job_count"] == ungrouped_before["job_count"] + len(moved_ids), ungrouped_after
        assert ungrouped_after["total"] == ungrouped_before["total"] + moved_records, ungrouped_after
        code, _, raw = call(alice, base2, "/api/history/groups/__ungrouped__?offset=0&limit=500")
        assert code == 200, (code, raw)
        moved = [row for row in body(raw)["items"] if row["job_id"] in moved_ids]
        assert len(moved) == moved_records, len(moved)
        assert all(row["download_url"] for row in moved), "落回未分组的成功记录仍要能下载"
        code, _, raw = call(alice, base2, f"/api/history/groups/{batch_id}")
        assert code == 404, (code, raw)                    # 旧 key 已失效，不留点不开的空分组
        print(f"  ✓ 删除后历史分组：批次分组消失、{len(moved_ids)} 个 job/{moved_records} 条落回 __ungrouped__，"
              "batch_ref 不回写、产物没少")

        # 6.6 批次号索引一并释放：同号可重新创建
        again_id = make_batch("AW26-001")
        assert again_id != batch_id and again_id in app2.batches.batches
        print("  ✓ 删除批次同时释放批次号索引，同号可重新创建")

        # 6.7 单次生产条数：档位 5/10/20/50/100，档位之外任意整数放行，最小单位 5（零头例外）
        step_id = make_batch("AW26-STEP5", upload_id=upload_id)
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/lock", "POST",
                            {"template_ids": ready_ids[:10], "confirmed": True})
        assert code == 200, (code, raw)
        # 清单还有 10 条时，4 条低于最小生成单位 → 400
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/produce", "POST", {"count": 4})
        assert code == 400 and "5" in body(raw)["error"], (code, raw)
        assert body(call(alice, base2, f"/api/batches/{step_id}")[2])["batch"]["pending"] == 10, \
            "400 不能把条目状态改掉"
        # 7 条不是 5 的倍数，但属于「任意整数」→ 201
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/produce", "POST", {"count": 7})
        assert code == 201 and body(raw)["taken"] == 7, (code, raw)
        wait_job(alice, base2, body(raw)["job"]["id"])
        state = wait_batch(alice, base2, step_id,
                           lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                           label="7 条对账")
        assert state["done"] == 7 and state["pending"] == 3, state
        # 只剩 3 条：切 2 条不允许（零头会永远跑不掉），一次提交全部剩余允许
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/produce", "POST", {"count": 2})
        assert code == 400, (code, raw)
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/produce", "POST", {"count": 3})
        assert code == 201 and body(raw)["taken"] == 3, (code, raw)
        wait_job(alice, base2, body(raw)["job"]["id"])
        state = wait_batch(alice, base2, step_id,
                           lambda b: b["active_job_id"] == "" and b["producing"] == 0,
                           label="3 条对账")
        assert state["done"] == 10 and state["pending"] == 0, state
        # 清单空了：再点 5 条 → 409（空清单），不是 500
        code, _, raw = call(alice, base2, f"/api/batches/{step_id}/produce", "POST", {"count": 5})
        assert code == 409, (code, raw)
        print("  ✓ 单次条数：4 条 400、7 条（非 5 倍数）201 取 7、剩 3 条只许全提、跑完再点 409")

        # 6.8 输出时长「自适应」：≥7 秒按 7、4–7 秒跟随模板（下发 -1）、<4 秒抬到 4 秒地板
        # 纯函数是引擎与预估共用的唯一入口，口径必须逐条钉死（现网实测 -1 = 精确等于源时长）。
        cases = [
            (DURATION_MODE_ADAPTIVE, 9.58, (7, 7.0)),      # 长模板 → 7 秒封顶
            (DURATION_MODE_ADAPTIVE, 7.0, (7, 7.0)),       # 正好 7 秒 → 7
            (DURATION_MODE_ADAPTIVE, 6.52, (-1, 6.52)),    # 4–7 秒 → -1 精确跟随源时长
            (DURATION_MODE_ADAPTIVE, 4.0, (-1, 4.0)),      # 地板线上仍跟随
            (DURATION_MODE_ADAPTIVE, 3.65, (4, 4.0)),      # 低于地板 → 抬到 4 秒
            (DURATION_MODE_ADAPTIVE, 1.27, (4, 4.0)),
            (DURATION_MODE_ADAPTIVE, None, (7, 7.0)),      # 时长未知 → 老实按 7 秒
            (DURATION_MODE_FIXED, 3.65, (7, 7.0)),         # 固定档不看模板，恒 7
            (DURATION_MODE_FIXED, None, (7, 7.0)),
        ]
        for mode, seconds, expected in cases:
            got = resolve_output_duration(mode, seconds, 7)
            assert got == expected, (mode, seconds, got, expected)
        assert ADAPTIVE_CAP_SECONDS == 7 and ADAPTIVE_FLOOR_SECONDS == 4
        assert resolve_output_duration(DURATION_MODE_FIXED, 5.0, None) == (None, None), \
            "duration 为 None 时不下发 duration（交给 wan_api 的 mode 默认值）"
        assert resolve_output_duration(DURATION_MODE_FIXED, 3.65, -1) == (-1, None), \
            "老口径 duration=-1 原样下发，预期由调用方用模板时长兜底"
        assert resolve_output_duration(DURATION_MODE_FIXED, 3.65, "-1") == (-1, None), \
            "配置里把 duration 写成字符串 -1 也要能跑（test_core 就是这么造的）"
        print("  ✓ 自适应解析：≥7→7、4–7→-1 跟随、<4→4 地板、未知→7；固定档恒 7 不受模板影响")

        # 预估与引擎同源：3.65→4、5.0→5、9.0→7 ⇒ (3.65+4)+(5+5)+(9+7)
        est_items = [{"duration": 3.65}, {"duration": 5.0}, {"duration": 9.0}]
        est = app2.batches.estimate(est_items, "720P", 7, DURATION_MODE_ADAPTIVE)
        assert abs(est["seconds"] - 33.65) < 1e-6, est
        assert "自适应" in est["note"], est["note"]
        # 固定档回归：output_seconds 传进来的是 float（5.0），老代码 int("5.0") 会静默变成 7
        fixed_est = app2.batches.estimate(est_items, "720P", 5.0, DURATION_MODE_FIXED)
        assert abs(fixed_est["seconds"] - (3.65 + 5 + 9 + 5 * 3)) < 1e-6, fixed_est
        assert "自适应" not in fixed_est["note"], fixed_est["note"]
        print("  ✓ 预估同源：自适应 33.65 计费秒；固定 5 秒批次不再被 float 坑成 7 秒口径")

        code, _, raw = call(alice, base2, "/api/batches", "POST", {
            "batch_no": "AW26-ADAPT-BAD", "prompt_id": prompt_id, "prompt": prompt_text,
            "resolution": "720P", "duration": 7, "duration_mode": "auto", "tags": {"top": "AW26-ADAPT-BAD"}})
        assert code == 400 and "自适应" in body(raw)["error"], (code, raw)
        adaptive_id = make_batch("AW26-ADAPT", duration_mode="adaptive", upload_id=upload_id)
        detail = body(call(alice, base2, f"/api/batches/{adaptive_id}")[2])["batch"]
        # duration 仍是 7（老字段/镜像/历史页零迁移），策略单独存在 duration_mode 上
        assert detail["duration"] == 7 and detail["duration_mode"] == "adaptive", detail
        fixed_id = make_batch("AW26-FIXED")
        assert body(call(alice, base2, f"/api/batches/{fixed_id}")[2])["batch"]["duration_mode"] == "fixed", \
            "不传 duration_mode 的老调用方必须默认固定 7 秒"

        code, _, raw = call(alice, base2, f"/api/batches/{adaptive_id}/lock", "POST",
                            {"template_ids": ready_ids[:5], "confirmed": True})
        assert code == 200, (code, raw)
        with urllib.request.urlopen(f"{mock_base}/stats", timeout=5) as response:
            before_sent = len(json.loads(response.read().decode("utf-8"))["durations"])
        code, _, raw = call(alice, base2, f"/api/batches/{adaptive_id}/produce", "POST", {"count": 5})
        assert code == 201, (code, raw)
        adaptive_job_id = body(raw)["job"]["id"]
        assert body(raw)["job"]["duration_mode"] == "adaptive", body(raw)["job"]
        wait_job(alice, base2, adaptive_job_id)
        with urllib.request.urlopen(f"{mock_base}/stats", timeout=5) as response:
            sent = json.loads(response.read().decode("utf-8"))["durations"]
        # 测试清单里的模板都是 1.5 秒 → 全部抬到 4 秒地板
        assert sent[before_sent:before_sent + 5] == [4] * 5, sent[before_sent:]
        inner = app2.jobs.jobs[adaptive_job_id]
        assert all(rec.get("requested_duration") == 4 for rec in inner["records"]), inner["records"]
        spec = app2.jobs._build_spec(inner, Path(inner["out_dir"]))
        assert spec.duration_mode == "adaptive" and spec.duration == 7, (spec.duration_mode, spec.duration)
        # 失败重试必须带着策略走，否则自适应会悄悄退回固定 7 秒（二次计费口径也一起变了）
        inner["status"] = "partial"
        inner["records"][0]["status"] = "failed"
        retried = app2.jobs.retry_failed(adaptive_job_id, "alice")
        assert retried["duration_mode"] == "adaptive", retried
        app2.jobs.cancel(retried["id"])
        print("  ✓ 自适应批次：创建/锁定/生产全程带 duration_mode，5 条全发 4 秒，失败重试仍为自适应")

        # 6.9 视频模型：批次级选 HappyWan → 批次 / 生产任务 / 下发请求体三处都必须是 happywan
        # 故意选「固定 7 秒」档：HappyWan 走视频编辑，模型侧强制 duration=-1，7 秒不该被下发。
        hw_id = make_batch("AW26-HAPPYWAN", model="happywan", upload_id=upload_id,
                           duration=7, duration_mode="fixed")
        hw_detail = body(call(alice, base2, f"/api/batches/{hw_id}")[2])["batch"]
        assert hw_detail["model"] == "happywan", hw_detail
        code, _, raw = call(alice, base2, f"/api/batches/{hw_id}/lock", "POST",
                            {"template_ids": ready_ids[5:10], "confirmed": True})
        assert code == 200, (code, raw)
        with urllib.request.urlopen(f"{mock_base}/stats", timeout=5) as response:
            hw_before = len(json.loads(response.read().decode("utf-8"))["durations"])
        code, _, raw = call(alice, base2, f"/api/batches/{hw_id}/produce", "POST", {"count": 5})
        assert code == 201, (code, raw)
        hw_job = body(raw)["job"]
        assert hw_job["model"] == "happywan", hw_job
        wait_job(alice, base2, hw_job["id"])
        with urllib.request.urlopen(f"{mock_base}/stats", timeout=5) as response:
            hw_stats = json.loads(response.read().decode("utf-8"))
        # HappyWan 的换装走「视频编辑」，模型侧强制 duration=-1（跟随参考视频），
        # 批次上的 7 秒档对它不生效——这里锁住「不会被 7 秒覆盖」，也锁住提示语口径。
        assert hw_stats["durations"][hw_before:hw_before + 5] == [-1] * 5, hw_stats["durations"][hw_before:]
        assert hw_stats["last_body"]["model"] == "happywan", hw_stats["last_body"]
        hw_inner = app2.jobs.jobs[hw_job["id"]]
        assert hw_inner["model"] == "happywan", hw_inner
        assert app2.jobs._build_spec(hw_inner, Path(hw_inner["out_dir"])).model == "happywan"
        print("  ✓ 视频模型：批次选 HappyWan → 批次/任务/下发请求体全程 happywan，"
              "编辑链路 duration=-1 跟随模板（不被批次 7 秒档覆盖）")

        # ---------------- 6.10 启动阶段失败（records 为空）的任务：历史里必须看得见、能重跑
        # 复现 2026-12-12 的 05298cfe7724：第 1 张图上传 COS 时 TLS 被对端掐断，
        # 一条 records 都没建，历史明细逐条只剩 0 行——卡片写着「1 个任务」，点开什么都没有，
        # 使用者看到的就是「任务不见了」。这里锁三件事：占位行 + 失败计数 + 整单重跑。
        phantom_tpl = ready_ids[10]
        code, _, created = call(alice, base2, "/api/jobs", "POST", {
            "upload_id": upload_id, "selection": "selected", "template_id": phantom_tpl, "count": 1,
            "prompt_id": prompt_id, "prompt": prompt_text, "resolution": "720P", "duration": -1,
            "model": "wan3.0-video", "confirmed": True, "tags": {"top": "AW26-PHANTOM"}})
        assert code == 201, (code, created)
        phantom_id = body(created)["job"]["id"]
        wait_job(alice, base2, phantom_id)
        # 改造成「启动阶段就失败」：清空 records、置 failed、写上任务级错误（与 jobs.py 同口径）。
        inner = app2.jobs.jobs[phantom_id]
        with app2.jobs.lock:
            inner["records"] = []
            inner["status"] = "failed"
            inner["message"] = ("任务启动失败：<urlopen error [SSL: UNEXPECTED_EOF_WHILE_READING] "
                                "EOF occurred in violation of protocol>")
            app2.jobs._save(inner)
        # 1) 明细：0 条记录也要有占位行，带模板号、失败态、可读原因
        code, _, detail = call(alice, base2, "/api/history/groups/__ungrouped__?offset=0&limit=50&lane=small")
        assert code == 200, (code, detail)
        items = body(detail)["items"]
        row = next((it for it in items if it["job_id"] == phantom_id), None)
        assert row is not None, items
        assert row["template_id"] == phantom_tpl, row
        assert row["startup_failed"] is True and row["status"] == "failed", row
        assert "UNEXPECTED_EOF" in (row.get("error") or ""), row
        assert not row["record_id"] and not row["download_url"], row
        # 2) 卡片计数：不再「0 条记录」，失败 +1，并且不能被当成「等待中」
        code, _, groups = call(alice, base2, "/api/history/groups?lane=small")
        cards = body(groups)["groups"]
        card = next((r for r in cards if r["key"] == "__ungrouped__"), None)
        assert card is not None, cards
        assert card["failed"] == 1 and card["waiting"] == 0, card
        assert card["total"] == card["success"] + card["failed"] + card["unfinished"], card
        # 3) 重跑：0 记录任务 = 按原模板清单整单重新提交
        code, _, retried = call(alice, base2, f"/api/jobs/{phantom_id}/retry", "POST", {})
        assert code == 201, (code, retried)
        new_job = body(retried)["job"]
        assert new_job["id"] != phantom_id and new_job["total"] == 1, new_job
        assert [t["id"] for t in (new_job.get("templates") or [])] == [phantom_tpl], new_job.get("templates")
        wait_job(alice, base2, new_job["id"])
        assert app2.jobs.jobs[new_job["id"]]["status"] == "succeeded", \
            app2.jobs.jobs[new_job["id"]]["status"]
        print("  ✓ 启动失败(0 记录)：明细有占位行+原因、卡片算失败、重跑=整单重新提交")

        print("OK 批次创建 → 候选 → 锁定 → 分批生产 → 历史分组 → 重启恢复 → 删除批次 全部通过")
        return 0
    finally:
        for item in (server, server2):
            if item is not None:
                item.shutdown()
                item.server_close()
        for instance in (app, app2):
            if instance is not None:
                instance.jobs.shutdown()
        if mock.poll() is None:
            mock.terminate()
            try:
                mock.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mock.kill()
        if mock_fail.poll() is None:
            mock_fail.terminate()
            try:
                mock_fail.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mock_fail.kill()


if __name__ == "__main__":
    raise SystemExit(main())

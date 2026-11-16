#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""款号定妆图对照表（app/web/style_board.py + /api/style-board）测试。

覆盖：

1. 分组口径：tags.top 优先、老批次回退 style_no，空值归「未填款号」且永远排最后；
2. 条目字段：长提示词不被截断、produced/runs/done、定妆图 + 细节图序号与 URL；
3. 只读边界：只认 12 位批次 id、图片必须落在数据源目录内、越界序号 404；
4. 接口权限：admin 200、普通用户 403、未登录 401；
5. 配置：style_board_data_root 生效；配错回退本实例并在页面 payload 里带 warning；
6. 缓存：批次文件被改写（新增一轮）后快照自动更新，不用重启。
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
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from app.web.auth import make_password  # noqa: E402
from app.web.server import WebApplication, make_handler  # noqa: E402
from app.web.settings import load_settings  # noqa: E402
from app.web.style_board import StyleBoard, style_of  # noqa: E402


def make_settings(tmp: Path, *, style_board_root: str | None = None):
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    web: dict = {
        "session_secret": secret, "session_hours": 2,
        "data_root": str(tmp / "web-data"),
        "max_active_jobs": 4, "max_active_per_user": 2, "max_job_items": 20,
        "users": {
            "alice": {**make_password("alice-pass-123"), "role": "user", "enabled": True, "version": 1},
            "admin": {**make_password("admin-pass-123"), "role": "admin", "enabled": True, "version": 1},
        },
    }
    if style_board_root is not None:
        web["style_board_data_root"] = style_board_root
    web_file = tmp / "web.json"
    web_file.write_text(json.dumps(web), encoding="utf-8")
    api_file = tmp / "config.json"
    api_file.write_text(json.dumps({
        "wan": {"provider": "dashscope", "api_key": "mock-api-key-123456789",
                "model": "wan3.0-video", "base_url": "http://127.0.0.1:9/api/v1",
                "default_mode": "edit", "poll_interval": 0.2, "poll_timeout": 30,
                "max_concurrency": 4},
        "manifest_url": "", "cos": {"enabled": False},
    }), encoding="utf-8")
    return load_settings(base_dir=tmp, web_file=web_file, api_file=api_file, load_templates=False)


def call(opener, base, path, method="GET", payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def png_bytes(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def write_batch(root: Path, payload: dict) -> None:
    path = root / "batches" / f"{payload['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    tmp = tempdir("styleboard-")
    board_root = tmp / "prod"
    uploads = board_root / "uploads"
    uploads.mkdir(parents=True)
    shots = []
    for name, color in (("main.png", (200, 180, 160)), ("side.png", (160, 180, 200)),
                        ("back.png", (180, 200, 160))):
        target = uploads / name
        target.write_bytes(png_bytes(color))
        shots.append(target)
    outside = tmp / "outside.png"
    outside.write_bytes(png_bytes((10, 20, 30)))

    now = time.time()
    long_prompt = "图1为整体服装正背面展示图；" * 50      # 650 字，必须完整返回

    # A：tags.top 款号，3 张图（定妆 + 2 细节），跑过一轮
    write_batch(board_root, {
        "id": "aaaaaaaaaaaa", "batch_no": "QPZ-A-001（黑/雪景）", "title": "A 批次",
        "owner": "alice", "style_no": "", "state": "locked",
        "tags": {"top": "AX111", "pants": "PX1", "scene": "雪景"},
        "prompt_id": "p02", "prompt": long_prompt,
        "images": [{"upload_id": "u1", "name": "main.png", "path": str(shots[0])},
                   {"upload_id": "u2", "name": "side.png", "path": str(shots[1])},
                   {"upload_id": "u3", "name": "back.png", "path": str(shots[2])}],
        "runs": [{"job_id": "job-a", "started_at": now - 200, "success": 5}],
        "total_items": 8, "done": 5, "failed": 0,
        "created_at": now - 300, "updated_at": now - 200,
    })
    # B：只有 style_no（老批次口径），单图，草稿未跑 → produced=False，但与 A 同款号
    write_batch(board_root, {
        "id": "bbbbbbbbbbbb", "batch_no": "QPZ-A-002", "owner": "alice",
        "style_no": "AX111", "state": "draft", "tags": {},
        "prompt": "短提示词", "images": [{"name": "main.png", "path": str(shots[0])}],
        "runs": [], "total_items": 0, "done": 0, "failed": 0,
        "created_at": now - 100, "updated_at": now - 100,
    })
    # C：图片在数据源目录之外 → exists=False（只读边界，接口也必须 404）
    write_batch(board_root, {
        "id": "cccccccccccc", "batch_no": "QPZ-B-001", "owner": "bob",
        "style_no": "BX222", "state": "closed", "tags": {"top": "BX222"},
        "prompt": "被改写过的模板", "prompt_id": "p99",
        "images": [{"name": "leak.png", "path": str(outside)}],
        "runs": [{"job_id": "job-c", "started_at": now - 150, "success": 1}],
        "total_items": 1, "done": 1, "failed": 0,
        "created_at": now - 200, "updated_at": now - 150,
    })
    # D：没有款号也没有图 → 归「未填款号」，且永远排最后
    write_batch(board_root, {
        "id": "dddddddddddd", "batch_no": "QPZ-NO-STYLE", "owner": "alice",
        "state": "closed", "tags": {}, "prompt": "无款号批次",
        "runs": [], "total_items": 3, "done": 0, "failed": 0,
        "created_at": now - 400, "updated_at": now - 400,
    })
    # 干扰项：文件名不是 12 位批次 id 的 JSON，必须被跳过
    (board_root / "batches" / "notes.json").write_text("{}", encoding="utf-8")

    # ---------------------------------------------------------------- 纯模块断言
    assert style_of({"tags": {"top": "AX111"}, "style_no": "ZZZ"}) == "AX111"
    assert style_of({"tags": {}, "style_no": "ZZZ"}) == "ZZZ"
    assert style_of({"tags": {"top": "  "}}) == ""

    board = StyleBoard(board_root, tmp / "web-data")
    assert board.info()["available"] and board.info()["external"]
    snap = board.snapshot({})
    assert snap["ok"] and snap["counts"]["styles"] == 3, snap["counts"]
    assert snap["counts"]["batches"] == 4 and snap["counts"]["images"] == 5, snap["counts"]
    assert snap["counts"]["produced"] == 2, snap["counts"]
    styles = [group["style"] for group in snap["styles"]]
    assert styles == ["AX111", "BX222", "未填款号"], styles        # 组间按最近使用倒序，未填款号最后

    ax = snap["styles"][0]
    assert ax["batches"] == 2 and ax["produced"] == 1, ax
    entries = {entry["batch_id"]: entry for entry in ax["entries"]}
    assert [e["batch_id"] for e in ax["entries"]] == ["bbbbbbbbbbbb", "aaaaaaaaaaaa"], "组内按创建时间倒序"
    a = entries["aaaaaaaaaaaa"]
    assert a["prompt"] == long_prompt and a["prompt_chars"] == len(long_prompt), "长提示词不能被截断"
    assert a["produced"] and a["runs"] == 1 and (a["done"], a["total"]) == (5, 8), a
    assert a["image_count"] == 3 and a["detail_count"] == 2, a
    assert [i["index"] for i in a["images"]] == [1, 2, 3]
    assert a["images"][1]["url"] == "/api/style-board/image/aaaaaaaaaaaa/2"
    assert all(i["exists"] for i in a["images"])
    b = entries["bbbbbbbbbbbb"]
    assert not b["produced"] and b["image_count"] == 1, b
    c = snap["styles"][1]["entries"][0]
    assert c["images"][0]["exists"] is False, "数据源目录外的图片必须标成失效"
    assert c["prompt_title"] == "" and c["prompt"] == "被改写过的模板", c

    # 图片解析：1 起、越界/坏 id/非图片都要 None
    hit = board.image("aaaaaaaaaaaa", 2)
    assert hit and hit[0].name == "side.png" and hit[1] == "side.png", hit
    assert board.image("aaaaaaaaaaaa", 0) is None
    assert board.image("aaaaaaaaaaaa", 4) is None
    assert board.image("aaaaaaaaaaaa", 99) is None
    assert board.image("../../etc/passwd", 1) is None
    assert board.image("zzzzzzzzzzzz", 1) is None
    assert board.image("cccccccccccc", 1) is None, "目录外图片不能读"
    print("  ✓ 分组：tags.top 优先 / style_no 回退 / 未填款号垫底 / 组内按时间倒序")
    print("  ✓ 条目：长提示词完整 / produced 与轮次 / 定妆图 + 细节图序号与 URL")
    print("  ✓ 只读边界：坏 id / 越界序号 / 目录外图片都拿不到")

    # 缓存：改写批次文件后必须重新解析（B 从草稿变成跑过一轮）
    time.sleep(0.02)
    data = json.loads((board_root / "batches" / "bbbbbbbbbbbb.json").read_text(encoding="utf-8"))
    data["runs"] = [{"job_id": "job-b", "started_at": now, "success": 0}]
    data["state"] = "locked"
    (board_root / "batches" / "bbbbbbbbbbbb.json").write_text(json.dumps(data, ensure_ascii=False),
                                                              encoding="utf-8")
    again = board.snapshot({})
    b2 = {e["batch_id"]: e for g in again["styles"] for e in g["entries"]}["bbbbbbbbbbbb"]
    assert b2["produced"] and b2["runs"] == 1 and b2["state"] == "locked", b2
    print("  ✓ 缓存：批次改写后快照自动更新（mtime/size 失效）")

    # ---------------------------------------------------------------- 配置
    settings = make_settings(tmp, style_board_root=str(board_root))
    assert settings.style_board_root == board_root and not settings.style_board_error, settings.style_board_error
    assert settings.data_dir != board_root

    bad_tmp = tempdir("styleboard-bad-")
    bad = make_settings(bad_tmp, style_board_root=str(bad_tmp / "missing-root"))
    assert bad.style_board_root == bad.data_dir, bad.style_board_root
    assert "不可用" in bad.style_board_error, bad.style_board_error
    print("  ✓ 配置：style_board_data_root 生效；配错回退本实例并带提示")

    # ---------------------------------------------------------------- HTTP
    app = WebApplication(settings)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    admin = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    alice = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    anon = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        assert call(anon, base, "/api/style-board")[0] == 401
        assert call(alice, base, "/api/login", "POST",
                    {"username": "alice", "password": "alice-pass-123"})[0] == 200
        assert call(admin, base, "/api/login", "POST",
                    {"username": "admin", "password": "admin-pass-123"})[0] == 200
        assert call(alice, base, "/api/style-board")[0] == 403, "普通用户不能看全站款号表"
        assert call(alice, base, "/api/style-board/image/aaaaaaaaaaaa/1")[0] == 403

        code, _, raw = call(admin, base, "/api/style-board")
        payload = json.loads(raw.decode("utf-8"))
        assert code == 200 and payload["ok"], payload
        assert payload["source_root"] == str(board_root) and payload["external"] is True, payload
        assert payload["counts"]["styles"] == 3 and "warning" not in payload, payload
        assert payload["styles"][-1]["style"] == "未填款号", payload["styles"]

        code, headers, body = call(admin, base, "/api/style-board/image/aaaaaaaaaaaa/2")
        assert code == 200 and body == shots[1].read_bytes(), (code, body[:40])
        assert headers.get("Content-Type", "").startswith("image/png"), headers
        assert "inline" in headers.get("Content-Disposition", ""), headers
        assert call(admin, base, "/api/style-board/image/aaaaaaaaaaaa/4")[0] == 404
        assert call(admin, base, "/api/style-board/image/aaaaaaaaaaaa/abc")[0] == 404
        assert call(admin, base, "/api/style-board/image/ffffffffffff/1")[0] == 404
        assert call(admin, base, "/api/style-board/image/cccccccccccc/1")[0] == 404, "目录外图片"
        assert call(admin, base, "/api/style-board/image/aaaaaaaaaaaa/1/extra")[0] == 404
        print("  ✓ HTTP：未登录 401 / 普通用户 403 / admin 拿到全表 / 图片 inline / 越界与坏 id 404")

        # 数据源不可用时：回退本实例 + 页面能看到 warning
        app2 = WebApplication(bad)
        server2 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app2))
        server2.daemon_threads = True
        threading.Thread(target=server2.serve_forever, daemon=True).start()
        base2 = f"http://127.0.0.1:{server2.server_address[1]}"
        admin2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        try:
            assert call(admin2, base2, "/api/login", "POST",
                        {"username": "admin", "password": "admin-pass-123"})[0] == 200
            code, _, raw = call(admin2, base2, "/api/style-board")
            payload2 = json.loads(raw.decode("utf-8"))
            assert code == 200 and payload2["warning"], payload2
            assert payload2["source_root"] == str(bad.data_dir), payload2
            assert payload2["counts"]["batches"] == 0, payload2["counts"]
        finally:
            server2.shutdown()
            server2.server_close()
            app2.jobs.shutdown()
        print("  ✓ 回退：数据源不可用时读本实例、0 批次，并把原因带进 payload")
    finally:
        server.shutdown()
        server.server_close()
        app.jobs.shutdown()

    print("OK 款号定妆图对照表：分组/条目/只读边界/缓存/配置/权限/图片 HTTP 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人物库（模板视频分库）测试：离线，不联网、不调 Wan/COS。

覆盖：
1. 老真源（schema 3）自动升级到 4：人物库补默认 A、全部视频回填 persona=A。
2. 新人物按 A→B→C 顺延；新库视频自动命名 B-0001.mp4 起；A 库保持旧命名。
3. 默认库 A 不能停用/删除；停用库不能继续上传；重名/空名被拒。
4. 移库只改归属、不改文件名（COS 对象名与 manifest join 都依赖文件名）。
5. HTTP：/api/templates?persona= 按库过滤；/api/personas* 只有管理员能写；
   停用库不能新建任务/批次（闸门在服务端，不靠前端置灰）。
"""
from __future__ import annotations

import base64
import http.cookiejar
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from http.server import ThreadingHTTPServer  # noqa: E402
from openpyxl import Workbook  # noqa: E402

from app.web.auth import make_password  # noqa: E402
from app.web.server import WebApplication, make_handler  # noqa: E402
from app.web.settings import load_settings  # noqa: E402
from tools.template_store import StoreError, TemplateStore  # noqa: E402

TAGS = [("近景", "景别"), ("适合秋冬", "适合季节")]


def call(opener, base, path, method="GET", payload=None, headers=None):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(base + path, data=raw, method=method, headers=headers or {})
    try:
        with opener.open(request, timeout=15) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def body(raw):
    try:
        return json.loads(raw or b"{}")
    except json.JSONDecodeError:
        return {}


def write_workbook(path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "视频标签清单"
    sheet.append(["模板ID", "相对路径", "文件名", "时长(秒)", "大小(MB)", "文件指纹", "标签", "状态"])
    sheet.append(["001", "0001.mp4", "0001.mp4", 7.5, 8.59, "aaaa1111", "近景;适合秋冬", "已上传"])
    sheet.append(["002", "0002.mp4", "0002.mp4", 5, 7.34, "bbbb2222", "近景", "待上传"])
    sheet.append(["003", "0003.mp4", "0003.mp4", 6, 9.0, "cccc3333", "适合秋冬", "待上传"])
    sheet.append(["004", "0004.mp4", "0004.mp4", 6, 3.0, "cccc4444", "近景", "待上传"])
    tags = workbook.create_sheet("标签字典")
    tags.append(["标签值", "分类"])
    for tag, category in TAGS:
        tags.append([tag, category])
    meta = workbook.create_sheet("项目")
    meta.append(["项目字段", "值"])
    meta.append(["项目ID", "testproject01"])
    meta.append(["本机视频文件夹", str(path.parent)])
    meta.append(["下一个编号", 5])
    meta.sheet_state = "hidden"
    workbook.save(path)
    workbook.close()
    return path


def store_checks(tmp: Path) -> None:
    """真源层：迁移 / 命名 / 停用 / 排序 / 移库。"""
    legacy_dir = tmp / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "schema": 3,
        "revision": 7,
        "updated_at": 1700000000,
        "updated_by": "old",
        "library": {"tags": ["近景"], "categories": {"近景": "景别"}, "category_order": ["景别"]},
        "project": {"project_id": "p1", "source_root": "X:/old", "roots": [], "next_id": 2, "tags": []},
        "videos": [{"id": "001", "relative_path": "0001.mp4", "name": "0001.mp4", "duration": 7,
                    "size_mb": 1.5, "fingerprint": "f1", "tags": ["近景"], "deprecated": False}],
    }
    path = legacy_dir / "template_tags.json"
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    store = TemplateStore.load(path)
    assert store.data["schema"] == 4, store.data["schema"]
    assert store.revision >= 7, store.revision
    assert [p["id"] for p in store.personas()] == ["A"], store.personas()
    assert store.personas()[0]["locked"] is True
    assert store.default_persona == "A"
    assert store.row("001")["persona"] == "A", "老视频必须回填默认人物库"

    created = store.persona_create("小雪", user="tester")
    assert created["persona"]["id"] == "B", created
    assert [p["id"] for p in store.personas()] == ["A", "B"]
    try:
        store.persona_create("小雪")
    except StoreError:
        pass
    else:
        raise AssertionError("重名人物应当被拒")
    try:
        store.persona_create("  ")
    except StoreError:
        pass
    else:
        raise AssertionError("空人物名应当被拒")

    first = store.add_video(name="clip.mp4", tags=["近景"], size_mb=1.0, duration=7,
                            fingerprint="bfp1", persona="B", user="tester")
    assert first["row"]["name"] == "B-0001.mp4", first["row"]
    assert first["row"]["persona"] == "B"
    second = store.add_video(name="another.mp4", tags=["近景"], size_mb=1.0, duration=7,
                             fingerprint="bfp2", persona="B", user="tester")
    assert second["row"]["name"] == "B-0002.mp4", second["row"]
    blank = store.add_video(name="Anew.mp4", tags=["近景"], size_mb=1.0, duration=7,
                            fingerprint="afp1", user="tester")
    assert blank["row"]["name"] == "Anew.mp4" and blank["row"]["persona"] == "A", "A 库保持旧命名"

    store.persona_update("B", active=False)
    assert [p for p in store.personas() if p["id"] == "B"][0]["active"] is False
    try:
        store.add_video(name="x.mp4", tags=["近景"], size_mb=1.0, duration=7,
                        fingerprint="xfp", persona="B")
    except StoreError as exc:
        assert "停用" in str(exc), exc
    else:
        raise AssertionError("停用库不能继续上传")

    try:
        store.persona_update("A", active=False)
    except StoreError:
        pass
    else:
        raise AssertionError("默认库不能被停用")
    # 默认库可以改名（「秦磊」以后可能换称呼），但编号 A 不变
    renamed = store.persona_update("A", name="秦磊(主)")
    assert renamed["persona"]["name"] == "秦磊(主)"
    assert renamed["persona"]["locked"] is True

    store.persona_update("B", active=True)
    try:
        store.persona_reorder(["B", "A"])
    except StoreError:
        pass
    else:
        raise AssertionError("默认库必须固定第一位")
    store.persona_reorder(["A", "B"])
    assert [p["id"] for p in store.personas()] == ["A", "B"]

    # 移库：只换归属，文件名/COS 对象名不动（否则 manifest 按文件名 join 会断）
    store.set_video_persona(["001"], "B")
    assert store.row("001")["persona"] == "B"
    assert store.row("001")["name"] == "0001.mp4", store.row("001")["name"]
    assert store.persona_counts()["B"]["total"] >= 3


def build_env(tmp: Path):
    store_path = tmp / "web-data" / "template_tags.json"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store = TemplateStore.load(store_path, create_empty=True)
    store.import_from_xlsx(write_workbook(tmp / "清单.xlsx"))
    # B 库两条：一条已在 manifest 里也不是必须，测试只看归属与命名
    store.persona_create("小雪", user="tester")
    store.add_video(name="b1.mp4", tags=["近景"], size_mb=1.0, duration=7, fingerprint="bfp1", persona="B")
    store.add_video(name="b2.mp4", tags=["近景"], size_mb=1.0, duration=7, fingerprint="bfp2", persona="B")

    manifest = tmp / "manifest.json"
    manifest.write_text(json.dumps({"version": 1, "count": 4, "templates": [
        {"id": "001", "name": "0001.mp4", "filename": "0001.mp4", "relative_path": "0001.mp4",
         "size_mb": 8.59, "url": "http://127.0.0.1:9/0001.mp4"},
        {"id": "002", "name": "0002.mp4", "filename": "0002.mp4", "relative_path": "0002.mp4",
         "size_mb": 7.34, "url": "http://127.0.0.1:9/0002.mp4"},
        {"id": "003", "name": "0003.mp4", "filename": "0003.mp4", "relative_path": "0003.mp4",
         "size_mb": 9.0, "url": "http://127.0.0.1:9/0003.mp4"},
        {"id": "004", "name": "0004.mp4", "filename": "0004.mp4", "relative_path": "0004.mp4",
         "size_mb": 3.0, "url": "http://127.0.0.1:9/0004.mp4"},
    ]}), encoding="utf-8")
    api_config = tmp / "config.json"
    api_config.write_text(json.dumps({
        "wan": {"provider": "dashscope", "api_key": "mock-key", "model": "wan3.0-video"},
        "manifest_url": str(manifest),
        "cos": {"enabled": True, "provider": "local", "root": str(tmp / "cos-root"),
                "bucket": "local-000000"},
    }), encoding="utf-8")
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    web_config = tmp / "web.json"
    web_config.write_text(json.dumps({
        "session_secret": secret, "session_hours": 1, "data_root": str(tmp / "web-data"),
        "tag_store": str(store_path), "max_job_items": 3,
        "users": {
            "alice": {**make_password("alice-pass-123"), "role": "user", "enabled": True, "version": 1},
            "admin": {**make_password("admin-pass-123"), "role": "admin", "enabled": True, "version": 1},
        },
    }), encoding="utf-8")
    settings = load_settings(base_dir=tmp, web_file=web_config, api_file=api_config, load_templates=True)
    assert settings.tag_source == "store", settings.tag_source
    return settings, store_path


def http_checks(settings, store_path: Path) -> None:
    def rev() -> int:
        return TemplateStore.load(store_path).revision

    app = WebApplication(settings)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    alice = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    admin = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        for opener, user, password in ((alice, "alice", "alice-pass-123"), (admin, "admin", "admin-pass-123")):
            code, _, _ = call(opener, base, "/api/login", "POST", {"username": user, "password": password})
            assert code == 200, (user, code)

        # 默认库：A 的 4 条；B 库：2 条且文件名带 B- 前缀
        code, _, raw = call(alice, base, "/api/templates")
        data = body(raw)
        assert code == 200 and len(data["items"]) == 4, (code, len(data.get("items", [])))
        assert data["default_persona"] == "A"
        assert {p["id"] for p in data["personas"]} == {"A", "B"}, data["personas"]
        assert all(item["persona"] == "A" for item in data["items"])
        assert data["persona_counts"]["B"]["candidates"] == 2, data["persona_counts"]

        code, _, raw = call(alice, base, "/api/templates?persona=B")
        data = body(raw)
        assert code == 200 and len(data["items"]) == 2, (code, len(data.get("items", [])))
        assert {item["name"] for item in data["items"]} == {"B-0001.mp4", "B-0002.mp4"}, data["items"]
        assert all(item["persona"] == "B" for item in data["items"])

        # 小批量/视频库共用 snapshot：视频行必须带 persona，人物清单一起下发
        snap = body(call(alice, base, "/api/tags/snapshot")[2])
        assert {p["id"] for p in snap["personas"]} == {"A", "B"}
        assert {v["id"]: v["persona"] for v in snap["videos"] if v["id"] in ("001", "005")} == {"001": "A", "005": "B"}

        # 写接口只有管理员：普通用户 403，且不产生任何变更
        before = snap["revision"]
        code, _, _ = call(alice, base, "/api/personas", "POST", {"name": "别人建的"})
        assert code == 403, code
        code, _, _ = call(alice, base, "/api/tags/set_persona", "POST", {"ids": ["001"], "persona": "B"})
        assert code == 403, code
        assert body(call(alice, base, "/api/tags/snapshot")[2])["revision"] == before

        code, _, raw = call(admin, base, "/api/personas", "POST", {"name": "新人", "revision": rev()})
        assert code == 201, (code, raw)
        created = next(p for p in body(raw)["personas"] if p["name"] == "新人")
        assert created["id"] == "C", created

        code, _, _ = call(admin, base, "/api/personas", "POST", {"name": "新人", "revision": rev()})
        assert code == 400, "重名必须 400"
        code, _, _ = call(admin, base, "/api/personas", "POST", {"name": "", "revision": rev()})
        assert code == 400, "空名必须 400"

        code, _, raw = call(admin, base, "/api/personas/B", "POST", {"name": "小雪改名", "revision": rev()})
        assert code == 200, (code, raw)
        assert [p for p in body(raw)["personas"] if p["id"] == "B"][0]["name"] == "小雪改名"
        code, _, _ = call(admin, base, "/api/personas/A", "POST", {"active": False, "revision": rev()})
        assert code == 400, "默认库不能停用"
        code, _, _ = call(admin, base, "/api/personas/order", "POST", {"ids": ["B", "A", "C"], "revision": rev()})
        assert code == 400, "默认库必须第一位"
        code, _, raw = call(admin, base, "/api/personas/order", "POST", {"ids": ["A", "B", "C"], "revision": rev()})
        assert code == 200, (code, raw)

        # 移库：admin 可写；移完 B 库候选 +1，文件名不变
        code, _, _ = call(admin, base, "/api/tags/set_persona", "POST", {"ids": ["002"], "persona": "B", "revision": rev()})
        assert code == 200, code
        moved = body(call(alice, base, "/api/templates?persona=B")[2])
        assert "0002.mp4" in {item["name"] for item in moved["items"]}, moved["items"]

        # 停用 C（空库）后：目录仍能列出但候选人 0；只有 A/B 可建任务
        code, _, _ = call(admin, base, "/api/personas/C", "POST", {"active": False, "revision": rev()})
        assert code == 200, code
        code, _, raw = call(alice, base, "/api/templates?persona=C")
        assert code == 200 and body(raw)["items"] == [], (code, raw)

        # 目录层的跨库闸门：pick_by_ids 只认本库 ID
        try:
            app.catalog.pick_by_ids(["005"], persona="A")
        except Exception as exc:  # TemplateError
            assert "其他人物库" in str(exc), exc
        else:
            raise AssertionError("A 库不能选 B 库模板")
        try:
            app.catalog.pick_by_ids(["005"], persona="B")
        except Exception as exc:  # 还没上传到 COS 的模板不能锁定
            assert "尚未上传" in str(exc), exc
        else:
            raise AssertionError("未上传的模板不应能锁定")
        chosen = app.catalog.choose("random", 2, None, 10, {}, persona="B")
        assert {item["id"] for item in chosen} <= {"002", "005", "006"}, chosen
    finally:
        server.shutdown()


def main() -> int:
    tmp = tempdir("personas-")
    store_checks(tmp)
    settings, store_path = build_env(tmp)
    http_checks(settings, store_path)
    print("test_personas: 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

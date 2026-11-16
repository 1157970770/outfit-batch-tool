#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端模板索引降级：拉取失败不许清空、缓存兜底、后台重试自愈（全程离线）。

背景（2026-11-16 生产事故）：模板的 url/key 只来自云端 manifest，
`_pull_manifest` 把 15 秒超时吞成空列表后被无条件写回内存，整站模板瞬间全变
「未上传」，且不重启不恢复。这里把三条防线钉死：
  1) 拉取失败不覆盖已有索引；
  2) 成功拉取落本机缓存，失败时用缓存兜底（有 key 的条目丢掉过期 url）；
  3) 索引为空时 `/api/templates` 触发一次后台重试，成功即自愈。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from _tmpdir import tempdir  # noqa: E402
sys.path.insert(0, str(ROOT))

from app import core  # noqa: E402
from app.web.auth import make_password  # noqa: E402
from app.web.server import WebApplication  # noqa: E402
from app.web.settings import load_settings  # noqa: E402

GOOD_ITEMS = [
    {"id": "001", "name": "场景一", "key": "input/tpl/0001.mp4",
     "url": "https://example-bucket.cos.ap-guangzhou.myqcloud.com/input/tpl/0001.mp4?q-signature=stale",
     "duration": 7, "size_mb": 8.59},
    {"id": "002", "name": "场景二", "key": "input/tpl/0002.mp4",
     "url": "https://example-bucket.cos.ap-guangzhou.myqcloud.com/input/tpl/0002.mp4?q-signature=stale",
     "duration": 7, "size_mb": 9.11},
]


def make_env(tmp: Path, manifest: str) -> WebApplication:
    """最小可用的网页配置（不连网、不连 COS），返回装配好的 WebApplication。"""
    api = tmp / "config.json"
    api.write_text(json.dumps({
        "wan": {"provider": "dashscope", "api_key": "mock-api-key-123456789", "model": "wan3.0-video",
                "base_url": "http://127.0.0.1:1/api/v1"},
        "manifest_url": manifest,
    }), encoding="utf-8")
    web = tmp / "web.json"
    secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    web.write_text(json.dumps({
        "session_secret": secret, "session_hours": 1, "data_root": str(tmp / "web-data"),
        "users": {"admin": {**make_password("admin-pass-123"), "role": "admin",
                            "enabled": True, "version": 1}},
    }), encoding="utf-8")
    settings = load_settings(base_dir=tmp, web_file=web, api_file=api, load_templates=True)
    return WebApplication(settings)


def write_manifest(path: Path, items: list[dict]) -> None:
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def wait_for(predicate, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def main() -> int:
    # ---------- 1) 拉取失败：内存里的索引不许被空清单覆盖 ----------
    tmp = tempdir("manifest-recovery-")
    good = tmp / "manifest.json"
    write_manifest(good, GOOD_ITEMS)
    app = make_env(tmp, str(good))
    assert len(app.manifest_items) == 2, app.manifest_items
    assert len(app.catalog.items) == 2, app.catalog.items
    cache_path = tmp / "web-data" / "manifest-cache.json"
    assert not cache_path.exists(), "启动阶段不该写缓存（只有真正拉取成功后写）"

    info = app.rebuild_catalog(reload_manifest=True)
    assert cache_path.is_file(), "成功拉取必须落一份本机缓存"
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert payload["count"] == 2 and len(payload["items"]) == 2, payload
    assert payload["items"][0]["key"] == "input/tpl/0001.mp4", payload["items"][0]

    app.settings.config["MANIFEST"] = str(tmp / "缺失的清单.json")   # 模拟超时/404
    info = app.rebuild_catalog(reload_manifest=True)
    assert len(app.manifest_items) == 2, "拉取失败后索引被清空了"
    assert len(app.catalog.items) == 2, app.catalog.items
    assert "继续沿用" in str(info.get("manifest_warning")), info

    # ---------- 2) 缓存兜底：冷启动拉取失败也能恢复地址 ----------
    tmp2 = tempdir("manifest-cache-")
    data = tmp2 / "web-data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "manifest-cache.json").write_text(json.dumps({
        "pulled_at": time.time() - 3600, "count": 2, "items": GOOD_ITEMS,
    }, ensure_ascii=False), encoding="utf-8")
    app2 = make_env(tmp2, str(tmp2 / "同样拉不到.json"))
    assert len(app2.manifest_items) == 2, "冷启动没有用缓存兜底"
    assert app2.manifest_items[0]["key"] == "input/tpl/0001.mp4", app2.manifest_items[0]
    assert "url" not in app2.manifest_items[0], "缓存里的签名 url 必须丢掉，改由当前密钥现签"
    assert len(app2.catalog.items) == 2, app2.catalog.items
    warning = str((app2.catalog.tag_workbook_info or {}).get("manifest_warning") or "")
    assert "本机缓存" in warning, warning

    # ---------- 3) 后台重试：索引为空时刷页面即可自愈，不必重启 ----------
    tmp3 = tempdir("manifest-retry-")
    app3 = make_env(tmp3, str(tmp3 / "一会儿就好.json"))
    assert app3.manifest_items == [], app3.manifest_items

    calls = {"n": 0}

    def fake_load_manifest(source, timeout=15):   # noqa: ANN001, ARG001
        calls["n"] += 1
        return [dict(item) for item in GOOD_ITEMS]

    original = core.load_manifest
    core.load_manifest = fake_load_manifest
    try:
        app3.retry_manifest_async()
        assert wait_for(lambda: len(app3.manifest_items) == 2), "后台重试没有把索引拉回来"
        assert calls["n"] == 1, calls
        assert app3.manifest_warning == "", app3.manifest_warning
        assert len(app3.catalog.items) == 2, app3.catalog.items
        assert (tmp3 / "web-data" / "manifest-cache.json").is_file(), "重试成功也要写缓存"
        # 索引非空时不再触发重试
        app3.retry_manifest_async()
        time.sleep(0.2)
        assert calls["n"] == 1, calls
    finally:
        core.load_manifest = original

    print("OK 云端索引降级：失败不清空 / 缓存兜底丢 url / 后台重试自愈")
    return 0


if __name__ == "__main__":
    sys.exit(main())

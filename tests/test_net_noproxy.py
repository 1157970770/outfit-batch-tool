#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云 API 出口必须直连（不联网、不依赖代理是否可用）。

锁的是 2026-12-12 那次全站事故：本机开着 Clash 的系统代理，Python 的
urllib 会读注册表把国内云 API 也塞给 127.0.0.1:7897，代理掐断隧道时
任务拿到裸 TLS EOF（`UNEXPECTED_EOF_WHILE_READING`），整条任务判死。
"""

from __future__ import annotations

import http.server
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _tmpdir import tempdir  # noqa: E402

from app import net  # noqa: E402
from app.cos_rest import CosRestStorage  # noqa: E402
import app.cos_rest as cos_rest_mod  # noqa: E402
import app.storage as storage_mod  # noqa: E402
from app.storage import StorageConfig, StorageError  # noqa: E402

DEAD_PROXY = "http://127.0.0.1:1"          # 一定连不上：用来区分「走没走代理」


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  ✓ {message}")


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - 标准库要求这个名字
        body = b"local-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静音
        return


def serve():
    """起一个本地 HTTP 服务，返回 (url, shutdown)。"""
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    return f"http://127.0.0.1:{port}/ping", httpd.shutdown


class FakeResp:
    """假装 Range GET 0-0 的响应。"""

    def __init__(self, size: int = 1234):
        self.headers = {
            "content-range": f"bytes 0-0/{size}",
            "etag": '"deadbeef"',
            "content-type": "image/png",
        }

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def main() -> int:
    print("opener 本身不带代理：")
    check(net.proxies() == {}, f"直连 opener 的代理表为空（实际 {net.proxies()}）")
    same = net.opener() is net.opener()
    check(same, "opener 进程内复用（不每次重建）")

    url, shutdown = serve()
    saved = {k: os.environ.get(k) for k in
             ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")}
    try:
        # 把代理指向死端口、并且清掉 NO_PROXY（否则 localhost 本来就会绕过）
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
            os.environ[key] = DEAD_PROXY
        for key in ("NO_PROXY", "no_proxy"):
            os.environ.pop(key, None)

        # 对照：默认 opener 会照着环境变量走代理 → 连不上，请求失败
        control_failed = False
        try:
            with urllib.request.build_opener().open(url, timeout=3) as resp:
                resp.read()
        except Exception:  # noqa: BLE001 - 走死代理必然失败
            control_failed = True
        check(control_failed, "对照：默认 opener 会走 HTTP_PROXY（证明这条测试有判别力）")

        with net.urlopen(url, timeout=5) as resp:
            body = resp.read()
        check(body == b"local-ok", "net.urlopen 无视 HTTP_PROXY，直连本地服务成功")
    finally:
        shutdown()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    print("检查对象（exists）遇到 TLS 抖动要重试，不能一抖就判死：")
    cfg = StorageConfig(
        provider="cos", bucket="demo-1250000000", region="ap-guangzhou",
        secret_id="AKIDtest", secret_key="secret", prefix="prod",
    )
    store = CosRestStorage(cfg)

    eof = urllib.error.URLError(OSError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"))

    class FlakyOpen:
        def __init__(self, fails: int, exc: Exception, size: int = 1234):
            self.fails = fails
            self.exc = exc
            self.size = size
            self.calls = 0

        def __call__(self, req, timeout=None, **kwargs):
            self.calls += 1
            if self.fails:
                self.fails -= 1
                raise self.exc
            return FakeResp(self.size)

    real_open = net.urlopen
    real_sleep = storage_mod.time.sleep
    slept: list[float] = []
    try:
        storage_mod.time.sleep = lambda sec: slept.append(sec)

        flaky = FlakyOpen(2, eof)
        net.urlopen = flaky
        check(store.exists("prod/output/source/a.png"), "两次 TLS EOF 后第 3 次成功 → 对象存在")
        check(flaky.calls == 3, f"共尝试 3 次（实际 {flaky.calls}）")
        check(slept == [0.5, 1.0], f"指数退避 0.5/1.0（实际 {slept}）")

        slept.clear()
        net.urlopen = FlakyOpen(9, eof)
        try:
            store.exists("prod/output/source/b.png")
            check(False, "连续失败应当抛出 StorageError")
        except StorageError as exc:
            text = str(exc)
            check("检查对象" in text and "EOF" in text, f"报错带上下文与原因：{text[:60]}…")
        check(net.urlopen.calls == 3, f"只重试到 3 次就放弃（实际 {net.urlopen.calls}）")

        # 404 不是抖动：立刻返回 False，不浪费退避
        slept.clear()

        def not_found(req, timeout=None, **kwargs):
            raise urllib.error.HTTPError("https://x/", 404, "Not Found", {}, None)

        net.urlopen = not_found
        check(store.exists("prod/output/source/c.png") is False, "404 → 判为不存在，不重试")
        check(slept == [], "404 不做退避")
    finally:
        net.urlopen = real_open
        storage_mod.time.sleep = real_sleep

    print("OK 直连出口与重试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

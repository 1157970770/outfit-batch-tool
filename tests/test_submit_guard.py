#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提交闸门 + 「明确未送达」安全重试（2026-11-16 事故回归）。

背景：一个批次 20 条模板在同一秒里各建一个 TLS 连接去 POST，后 10 条被对端用
EOF / 握手超时掐断，全部落成「提交结果未知」，要人工去控制台核对。

本测试锁三件事：
  1. 错误分类：只有建连阶段的失败（握手超时 / 连接被拒 / DNS）才算「明确没送达」，
     UNEXPECTED_EOF 必须保持「结果未知」——它可能发生在服务端已建任务之后。
  2. 提交闸门：并发上限生效，相邻两次提交有最小间隔。
  3. 引擎行为：握手超时自动重试后继续跑；EOF 一次都不重试，直接落 unknown。
"""

from __future__ import annotations

import sys
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core import (  # noqa: E402
    BatchRunner, BatchSpec, SubmitThrottle, SubmitUnknown,
    submit_definitely_not_sent, submit_outcome_unknown,
)
from app.wan_api import SubmitResult, TaskResult, WanError  # noqa: E402

HANDBOOK_TIMEOUT = WanError("network", "网络错误：_ssl.c:993: The handshake operation timed out")
EOF_ERROR = WanError(
    "network",
    "网络错误：[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1010)",
)


def expect(cond, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_classification() -> None:
    refused = WanError("network", "网络错误：[Errno 111] Connection refused")
    dns = WanError("network", "网络错误：[Errno -2] Name or service not known")
    server_5xx = WanError("server", "内部错误", http_status=500)
    throttle = WanError("throttle", "限流", http_status=429)

    expect(submit_definitely_not_sent(HANDBOOK_TIMEOUT), "握手超时应判为未送达")
    expect(submit_definitely_not_sent(refused), "连接被拒应判为未送达")
    expect(submit_definitely_not_sent(dns), "DNS 失败应判为未送达")
    expect(not submit_definitely_not_sent(EOF_ERROR), "EOF 不能判为未送达（可能已建任务）")
    expect(not submit_definitely_not_sent(server_5xx), "5xx 不能判为未送达")
    expect(not submit_definitely_not_sent(throttle), "限流不能判为未送达")

    expect(not submit_outcome_unknown(HANDBOOK_TIMEOUT), "握手超时可安全重试，不该算 unknown")
    expect(submit_outcome_unknown(EOF_ERROR), "EOF 必须算 unknown")
    expect(submit_outcome_unknown(server_5xx), "5xx 必须算 unknown")
    print("ok: 错误分类（握手超时/连接被拒/DNS 可重试；EOF/5xx 仍 unknown）")


def test_throttle() -> None:
    throttle = SubmitThrottle(max_parallel=4, min_interval=0.02)
    active = 0
    peak = 0
    lock = threading.Lock()

    def worker() -> None:
        nonlocal active, peak
        with throttle.slot():
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1

    threads = [threading.Thread(target=worker) for _ in range(12)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.monotonic() - started

    expect(peak <= 4, f"并发提交超过上限：峰值 {peak}")
    # 12 条、每条 0.05s：没有闸门时全部同时跑只要 ~0.05s；有 20ms 间隔时
    # 总耗时会被拉到 0.2s 以上（实测 ~0.27s），取 0.18s 作保守下限。
    expect(elapsed >= 0.18, f"提交最小间隔没生效：{elapsed:.2f}s")
    print(f"ok: 提交闸门（12 条，峰值 {peak}，耗时 {elapsed:.2f}s）")


class StubClient:
    """只替掉 submit / wait_task，其余按成功路径返回。"""

    def __init__(self, errors: list[WanError]):
        self.errors = list(errors)
        self.calls = 0

    def submit(self, wire: dict) -> SubmitResult:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return SubmitResult(task_id="task-1", status="pending", request_id="req-1")

    def wait_task(self, task_id: str, **kwargs) -> TaskResult:
        return TaskResult(task_id=task_id, status="succeeded", video_url="http://127.0.0.1/x.mp4")


def make_runner(tmp: Path) -> BatchRunner:
    out_dir = tmp / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    spec = BatchSpec(
        batch_id="GUARD01",
        image_path=str(tmp / "a.png"),
        prompt="p",
        out_dir=out_dir,
        templates=[{"id": "001", "url": "http://127.0.0.1/1.mp4"}],
        api_key="demo-key-0123456789abcdef",
        concurrency=2,
    )
    return BatchRunner(spec)


def test_retry_after_handshake(tmp: Path) -> None:
    runner = make_runner(tmp)
    stub = StubClient([HANDBOOK_TIMEOUT, HANDBOOK_TIMEOUT])
    runner._client = stub          # noqa: SLF001 - 测试替身
    rec = {"id": "001"}
    with mock.patch("app.core.time.sleep", lambda _s: None):
        final = runner._submit_and_wait({"model": "x"}, rec)   # noqa: SLF001
    expect(stub.calls == 3, f"应重试 2 次后成功，实际提交 {stub.calls} 次")
    expect(rec.get("status") == "running", rec)
    expect(final is not None and final.status == "succeeded", final)
    print("ok: 握手超时自动重试 2 次后继续跑")


def test_eof_not_retried(tmp: Path) -> None:
    runner = make_runner(tmp)
    stub = StubClient([EOF_ERROR])
    runner._client = stub          # noqa: SLF001
    rec = {"id": "001"}
    try:
        with mock.patch("app.core.time.sleep", lambda _s: None):
            runner._submit_and_wait({"model": "x"}, rec)       # noqa: SLF001
    except SubmitUnknown as exc:
        expect("提交结果未知" in str(exc), str(exc))
    else:
        raise AssertionError("EOF 必须抛 SubmitUnknown，不能被当普通失败")
    expect(stub.calls == 1, f"EOF 不许自动重试，实际提交 {stub.calls} 次")
    print("ok: EOF 不重试、直接落 unknown")


def main() -> int:
    tmp = ROOT / ".tmp" / f"submit-guard-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        test_classification()
        test_throttle()
        test_retry_after_handshake(tmp)
        test_eof_not_retried(tmp)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print("test_submit_guard: 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

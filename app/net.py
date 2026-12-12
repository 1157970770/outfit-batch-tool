#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云 API 的 HTTP 出口：**一律直连，不走系统代理**。

为什么需要它（2026-12-12 全站事故）：
  · 网页服务跑在计划任务（S4U）里，进程环境没有任何 proxy 变量；
  · 但 CPython 的 `urllib` 会读 Windows 注册表
    `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings`，
    只要那台机器开着 Clash / mihomo 的「系统代理」，进程内所有
    `urlopen` 都会先发给 `127.0.0.1:7897`，再由它转发；
  · 阿里云百炼（dashscope.aliyuncs.com）与腾讯云 COS
    （*.myqcloud.com）都在国内，本来就不需要梯子。多这一跳的代价是：
    mihomo 收下 `CONNECT` 后如果自己解析 / 拨号失败，会直接掐断隧道、
    不回任何 TLS 记录，客户端看到的就是
    `[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol`；
  · 实测该故障吃掉全站约 5% 的任务（19 条启动失败 + 21 条提交未知），
    时间点扎堆（2026-12-12 15:45 Clash 配置改动后 15:52–15:56 连挂 6 次）。

用法：
    from app import net
    with net.urlopen(req, timeout=60) as resp: ...

不要用它请求境外服务（老张 API / Gemini 等）：那些在这台机器上确实
需要代理，继续用默认的 `urllib.request.urlopen`。本模块只服务
国内云厂商的 API 与素材下载。
"""

from __future__ import annotations

import threading
import urllib.request

__all__ = ["opener", "urlopen", "proxies"]

_OPENER: urllib.request.OpenerDirector | None = None
_LOCK = threading.Lock()


def _build() -> urllib.request.OpenerDirector:
    """显式空的 ProxyHandler：既不读注册表，也不读 HTTP(S)_PROXY。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def opener() -> urllib.request.OpenerDirector:
    """进程内复用一个直连 opener（构建一次，多线程共用）。"""
    global _OPENER
    if _OPENER is None:
        with _LOCK:
            if _OPENER is None:
                _OPENER = _build()
    return _OPENER


def proxies() -> dict:
    """当前 opener 实际会用的代理表；正常应为空字典（给自检 / 测试用）。"""
    for handler in opener().handlers:
        if isinstance(handler, urllib.request.ProxyHandler):
            return dict(handler.proxies or {})
    return {}


def urlopen(fullurl, timeout: float | None = None, **kwargs):
    """同 `urllib.request.urlopen`，但强制直连。接受 URL 字符串或 Request。"""
    if timeout is not None:
        kwargs["timeout"] = timeout
    return opener().open(fullurl, **kwargs)

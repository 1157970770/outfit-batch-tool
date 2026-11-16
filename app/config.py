#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行配置：由服务端下发，本地不保存任何用户可编辑的配置。

  · 服务地址、百炼 Key、模板清单、COS 参数：随 server/config.json 下发
  · 输出目录：由网页端按 web-data 目录自行决定

桌面 exe 版已移出本仓库（底档见 D:\\批量视频任务设计区-桌面版底档），
这里只保留网页端与引擎共用的映射逻辑。
"""

from __future__ import annotations

import sys
from pathlib import Path


def app_dir() -> Path:
    """项目根目录（源码运行）或打包后的程序目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def truthy(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def _positive_number(value) -> float | None:
    """可选的正数配置：空值/非法/非正数一律视为"未配置"，交给上层兜底。"""
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _price_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out: dict[str, float | None] = {}
    for key, raw in value.items():
        key = str(key).strip().upper()
        if not key:
            continue
        if raw in (None, ""):
            out[key] = None
            continue
        try:
            out[key] = float(raw)
        except (TypeError, ValueError):
            continue
    return out


def from_remote(remote: dict, output_root: str | Path) -> dict:
    """把服务端嵌套配置映射为引擎使用的扁平字典。"""
    cos = remote.get("cos") or {}
    wan = remote.get("wan") or {}
    if not isinstance(cos, dict):
        cos = {}
    if not isinstance(wan, dict):
        wan = {}

    rh_key = str(remote.get("rh_api_key") or "").strip()
    wan_key = str(wan.get("api_key") or "").strip()
    provider = str(wan.get("provider") or "").strip().lower()
    if provider not in ("dashscope", "runninghub"):
        provider = "runninghub" if (rh_key and not wan_key) else "dashscope"

    return {
        "RH_API_KEY": rh_key,
        "MANIFEST": str(remote.get("manifest_url") or "").strip(),
        "OUTPUT_ROOT": str(output_root),
        "COS_ENABLED": "true" if truthy(cos.get("enabled")) else "false",
        "COS_PROVIDER": str(cos.get("provider") or "cos").strip(),
        "COS_LOCAL_ROOT": str(cos.get("root") or "").strip(),
        "COS_BUCKET": str(cos.get("bucket") or "").strip(),
        "COS_TEMPLATE_BUCKET": str(cos.get("template_bucket") or cos.get("bucket") or "").strip(),
        "COS_OUTPUT_BUCKET": str(cos.get("output_bucket") or cos.get("bucket") or "").strip(),
        "COS_REGION": str(cos.get("region") or "ap-guangzhou").strip(),
        "COS_PREFIX": str(cos.get("prefix") or "").strip(),
        "COS_DOMAIN": str(cos.get("domain") or "").strip(),
        "COS_SOURCE_PREFIX": str(cos.get("source_prefix") or "").strip(),
        "COS_SECRET_ID": str(cos.get("secret_id") or "").strip(),
        "COS_SECRET_KEY": str(cos.get("secret_key") or "").strip(),
        "WAN_PROVIDER": provider,
        "WAN_API_KEY": wan_key,
        "WAN_MODEL": str(wan.get("model") or "wan3.0-video").strip(),
        "WAN_BASE_URL": str(wan.get("base_url") or "").strip(),
        "WAN_REGION": str(wan.get("region") or "").strip(),
        "WAN_DEFAULT_MODE": str(wan.get("default_mode") or "edit").strip().lower(),
        "WAN_DEFAULT_DURATION": wan.get("default_duration"),
        "WAN_DEFAULT_RATIO": wan.get("default_ratio"),
        "WAN_POLL_INTERVAL": float(wan.get("poll_interval") or 15),
        "WAN_POLL_TIMEOUT": int(wan.get("poll_timeout") or 1800),
        # 等待超时后自动复查一次云端 taskId 的延迟（秒）；0 或 null = 关闭自动复查，
        # 只保留任务页的「复查超时任务」手动按钮。
        "WAN_TIMEOUT_RECHECK_DELAY": int(wan.get("timeout_recheck_delay") or 0),
        "WAN_MAX_CONCURRENCY": int(wan.get("max_concurrency") or 3),
        # 限流口径（2026-11-02 起）：创建任务与轮询是**两个独立额度**，
        # query_rpm 管 submit、query_rps 管 get_task；max_inflight 是同时在飞上限。
        # 为 null 时用 wan_api.py 的兜底值（250 RPM / 15 RPS / 50 在飞）。
        # query_qps 是历史字段，仅保留兼容，不再驱动限流。
        "WAN_QUERY_RPM": _positive_number(wan.get("query_rpm")),
        "WAN_QUERY_RPS": _positive_number(wan.get("query_rps")),
        "WAN_MAX_INFLIGHT": _positive_number(wan.get("max_inflight")),
        "WAN_QUERY_QPS": float(wan.get("query_qps") or 10),
        # 提交闸门（2026-11-16 起）：同时最多几条在提交、相邻两次最少隔多少毫秒。
        # 给 0 / null 时用默认值（6 条 / 200ms）。只影响提交节奏，不影响生成与轮询。
        "WAN_SUBMIT_MAX_PARALLEL": int(wan.get("submit_max_parallel") or 6),
        "WAN_SUBMIT_MIN_INTERVAL_MS": int(wan.get("submit_min_interval_ms") or 200),
        "WAN_PRICE_PER_SECOND": _price_map(wan.get("price_per_second")),
        "NOTICE": str(remote.get("notice") or "").strip(),
    }


def active_api_key(cfg: dict) -> str:
    """当前 provider 对应的 Key；新客户端优先 wan，旧配置回退 rh。"""
    provider = str(cfg.get("WAN_PROVIDER") or "dashscope").strip().lower()
    if provider == "runninghub":
        return str(cfg.get("RH_API_KEY") or cfg.get("WAN_API_KEY") or "").strip()
    return str(cfg.get("WAN_API_KEY") or "").strip()


def wan_configured(cfg: dict) -> bool:
    return bool(active_api_key(cfg) and str(cfg.get("WAN_MODEL") or "").strip())

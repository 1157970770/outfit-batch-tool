#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自由视频 tab：选项下发与请求校验。

这一层不碰文件系统、不碰网络，只把「前端提交的 JSON」规整成引擎能吃的字段，
顺便把官方硬约束（时长 / 素材数量 / 比例 / 时长叠加）挡在建任务之前。
真正的二次校验仍由 `app/wan_api.validate_task()` 做——两边口径故意保持同源：
这里的常量全部从 wan_api 导入，避免以后官方改了参数、这里悄悄过期。
"""
from __future__ import annotations

from datetime import datetime

from app.wan_api import (MAX_AUDIOS, MAX_IMAGES, MAX_INPUT_PLUS_OUTPUT,
                         MAX_SEED, MAX_VIDEOS, MAX_VIDEO_TOTAL, MODES,
                         RATIOS, RESOLUTIONS, model_limits,
                         resolve_video_model)

#: 一次最多生成几个分镜（每个分镜都是独立计费的云端任务）
MAX_COUNT = 4
#: 自由视频的参考图上传上限（不分模型）：取两个模型里最大的 50 张。
#: wan3.0 官方只吃 10 张，超了由 API 报错；本 tab 不再在本地拦 10 张，
#: 否则用户选 HappyWan 前想先堆素材会被挡住（2026-12-08 用户要求放开）。
UPLOAD_IMAGE_CAP = 50
#: 提示词上限（wan3.0 的默认值；happywan 用模型规格里的 25000）
PROMPT_LIMIT = 20000
#: 反向提示词上限（官方没有明确数值，按经验给；happywan 不支持反向提示词）
NEGATIVE_LIMIT = 2000

#: 自由视频可选模型：同一个 DashScope 接口，请求体字段不同（见 wan_api.to_wire_body）
MODEL_CHOICES = (
    ("wan3.0-video", "Wan 3.0",
     "通用万相 3.0：单条最长 30 秒、参考图可传 50 张（官方通常 ≤10 张，超出可能失败）；"
     "支持种子 / 反向提示词 / 提示词扩写。"),
    ("happywan", "HappyWan",
     "阿里旗舰 HappyWan：单条最长 45 秒、参考图最多 50 张、视频/音频各 10 段；"
     "不支持种子 / 反向提示词，视频编辑固定智能时长 + 跟随参考视频比例。"),
)

#: 可选模型 key 的顺序（首个是缺省值）
VIDEO_MODELS = tuple(key for key, _, _ in MODEL_CHOICES)

MODES_UI = (
    ("auto", "自动判断", "有参考视频就按视频编辑，没有就按参考生视频"),
    ("reference", "参考生视频", "参考图 / 参考视频 / 参考音频 → 新视频；无素材即文生视频"),
    ("edit", "视频编辑", "在原视频上改风格 / 换主体，必须至少一段参考视频"),
)

RESOLUTION_LABELS = {
    "1080P": "1080P（最清晰）",
    "720P": "720P（均衡）",
    "480P": "480P（最快）",
}

RATIO_LABELS = {
    "16:9": "16:9 横屏",
    "9:16": "9:16 竖屏",
    "4:3": "4:3 横屏",
    "3:4": "3:4 竖屏",
    "1:1": "1:1 方形",
    "21:9": "21:9 宽银幕",
    "adaptive": "跟随参考视频（仅视频编辑）",
}

DURATION_CHOICES = (
    (5, "5 秒"),
    (7, "7 秒"),
    (10, "10 秒"),
    (15, "15 秒"),
    (-1, "自动（视频编辑智能时长）"),
)


class VideoGenError(ValueError):
    """可直接展示给用户的生产错误；status 决定 HTTP 码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = int(status)


def now_text() -> str:
    """本机时间（与网页端其它列表一致的展示格式）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _duration_items(model_key: str) -> list[dict]:
    """按时长能力给下拉选项；-1 的文案按模型区分。"""
    if model_key == "happywan":
        values = (5, 10, 15, 30, 45, -1)
        auto_label = "自动（模型决定时长）"
    else:
        values = (5, 7, 10, 15, -1)
        auto_label = "自动（视频编辑智能时长）"
    return [{"value": value, "label": auto_label if value == -1 else f"{value} 秒"}
            for value in values]


def _model_payload(model_key: str) -> dict:
    """单个模型的能力 + 上限：前端切模型时只换这一份，不复制规则。"""
    spec = model_limits(model_key)
    label, hint = next(((label, hint) for key, label, hint in MODEL_CHOICES
                        if key == model_key), (model_key, ""))
    return {
        "value": model_key,
        "label": label,
        "hint": hint,
        "durations": _duration_items(model_key),
        # 时长输入框（2026-12-11）：前端改用数字输入，这里下发范围 / 默认值；
        # -1 仍保留「自动时长」语义（视频编辑智能时长 / HappyWan 模型决定）。
        "duration": {
            "min": spec["min_duration"],
            "max": spec["max_duration"],
            "default": 5,
            "auto_value": -1,
        },
        "limits": {
            "max_count": MAX_COUNT,
            # 上传/选择按 50 放行（两个模型都能选到这个数）；官方真实上限见 max_images_official。
            "max_images": UPLOAD_IMAGE_CAP,
            "max_images_official": spec["max_images"],
            "max_videos": spec["max_videos"],
            "max_audios": spec["max_audios"],
            "prompt_limit": spec["max_prompt"],
            "negative_limit": NEGATIVE_LIMIT if spec["supports_negative_prompt"] else 0,
            "video_max_seconds": spec["max_video_total"],
            "video_input_plus_output": spec["max_input_plus_output"],
            "video_max_mb": 100,
            "audio_max_mb": 15,
            "image_max_mb": 20,
        },
        "supports": {
            "seed": bool(spec["supports_seed"]),
            "negative_prompt": bool(spec["supports_negative_prompt"]),
            "prompt_extend": bool(spec["supports_prompt_extend"]),
        },
    }


def default_model(model: str | None) -> str:
    """配置里的模型能识别就用它，否则回落到 wan3.0-video。"""
    return resolve_video_model(model) or VIDEO_MODELS[0]


def options(*, configured: bool, reason: str, model: str, provider: str,
            cos_enabled: bool) -> dict:
    """下发给前端的全部选项与限制（含每个模型各自的能力）。"""
    chosen = default_model(model)
    chosen_payload = _model_payload(chosen)
    return {
        "configured": bool(configured),
        "reason": reason,
        "model": chosen,
        "provider": provider,
        "cos_enabled": bool(cos_enabled),
        # 模型选择：value / label / hint / durations / limits / supports
        "models": [_model_payload(key) for key in VIDEO_MODELS],
        "modes": [{"value": value, "label": label, "hint": hint}
                  for value, label, hint in MODES_UI],
        "resolutions": [{"value": key, "label": RESOLUTION_LABELS.get(key, key)}
                        for key in RESOLUTIONS],
        "ratios": [{"value": key, "label": RATIO_LABELS.get(key, key)} for key in RATIOS],
        # 顶层 durations / limits 是当前默认模型的一份副本，老前端也能直接用。
        "durations": chosen_payload["durations"],
        # 首页默认值（2026-11-24 用户指定）：视频编辑 / 9:16 竖屏 / 720P / 勾选生成配音。
        # 前端只读这里的 defaults，不在 JS 里写死，改默认值只改这一处。
        "defaults": {
            "model": chosen,
            "mode": "edit",
            "resolution": "720P",
            "ratio": "9:16",
            "duration": 5,
            "count": 1,
            "prompt_extend": True,
            "watermark": False,
            "audio": True,
        },
        "limits": dict(chosen_payload["limits"]),
        "modes_engine": list(MODES),
    }


def _as_int(value, field: str, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise VideoGenError(f"{field}需要填写整数。")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise VideoGenError(f"{field}需要填写整数。") from None


def as_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def validate_request(payload: dict, *, model: str | None = None,
                     image_count: int,
                     video_metas: list[dict], audio_count: int) -> dict:
    """把前端请求规整成任务字段；不合法直接抛 VideoGenError。

    `video_metas` 是已校验过的上传记录（含 duration），用来挡「输入+输出」总时长。
    `model` 决定硬约束：wan3.0 是 30 秒、happywan 是 45 秒；
    参考图数量本层统一按 UPLOAD_IMAGE_CAP（50）挡，官方真实上限交给 API。
    """
    if not isinstance(payload, dict):
        raise VideoGenError("请求格式不正确。")

    raw_model = model if model is not None else payload.get("model")
    model_key = resolve_video_model(raw_model)
    if model_key is None:
        if str(raw_model or "").strip():
            raise VideoGenError(f"视频模型无效，只支持 {' / '.join(VIDEO_MODELS)}。")
        model_key = VIDEO_MODELS[0]
    spec = model_limits(model_key)
    prompt_limit = spec["max_prompt"]

    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise VideoGenError("请填写提示词，描述你要生成的视频。")
    if len(prompt) > prompt_limit:
        raise VideoGenError(f"提示词最多 {prompt_limit} 字（当前 {len(prompt)} 字）。")

    negative = str(payload.get("negative_prompt") or "").strip()
    if not spec["supports_negative_prompt"]:
        # HappyWan 没有 negative_prompt；旧页面带上来了也不发、不报错。
        negative = ""
    elif len(negative) > NEGATIVE_LIMIT:
        raise VideoGenError(f"反向提示词最多 {NEGATIVE_LIMIT} 字。")

    mode_choice = str(payload.get("mode") or "auto").strip().lower()
    if mode_choice not in {"auto", "reference", "edit"}:
        raise VideoGenError("生成方式无效。")
    has_videos = bool(video_metas)
    mode = "edit" if mode_choice in {"edit", "auto"} and has_videos else "reference"
    if mode_choice == "edit" and not has_videos:
        raise VideoGenError("「视频编辑」至少需要一段参考视频；只给图片请用「参考生视频」。")

    resolution = str(payload.get("resolution") or "1080P").strip().upper()
    if resolution not in RESOLUTIONS:
        raise VideoGenError(f"分辨率只能是 {' / '.join(RESOLUTIONS)}。")

    ratio = str(payload.get("ratio") or "").strip().lower()
    ratio = ratio or ("adaptive" if mode == "edit" else "16:9")
    if model_key == "happywan" and mode == "edit":
        # HappyWan 编辑固定跟随参考视频比例。
        ratio = "adaptive"
    if ratio not in RATIOS:
        raise VideoGenError(f"画面比例只能是 {' / '.join(RATIOS)}。")
    if mode != "edit" and ratio == "adaptive":
        raise VideoGenError("参考生视频需要具体画面比例（如 16:9 / 9:16 / 1:1）。")

    duration = _as_int(payload.get("duration"), "时长", 5)
    if duration != -1 and not spec["min_duration"] <= duration <= spec["max_duration"]:
        raise VideoGenError(
            f"时长只能是 -1（自动）或 {spec['min_duration']}–{spec['max_duration']} 的整数。")
    if model_key == "happywan" and mode == "edit":
        # HappyWan 编辑固定智能时长（官方要求 duration=-1）。
        duration = -1
    elif mode != "edit" and duration == -1 and model_key != "happywan":
        # wan3.0 的 -1 是视频编辑的「智能时长」；参考生视频没有原片可参照，按 5 秒走。
        duration = 5

    count = _as_int(payload.get("count"), "生成数量", 1)
    if not 1 <= count <= MAX_COUNT:
        raise VideoGenError(f"生成数量需在 1–{MAX_COUNT} 之间。")

    raw_seed = payload.get("seed")
    if not spec["supports_seed"] or raw_seed is None or str(raw_seed).strip() == "":
        seed = None
    else:
        seed = _as_int(raw_seed, "随机种子", -1)
        if seed != -1 and not 0 <= seed <= MAX_SEED:
            raise VideoGenError(f"随机种子需在 -1（随机）或 0–{MAX_SEED} 之间。")

    if image_count > UPLOAD_IMAGE_CAP:
        raise VideoGenError(f"参考图最多 {UPLOAD_IMAGE_CAP} 张。")
    if len(video_metas) > spec["max_videos"]:
        raise VideoGenError(f"参考视频最多 {spec['max_videos']} 段。")
    if audio_count > spec["max_audios"]:
        raise VideoGenError(f"参考音频最多 {spec['max_audios']} 段。")

    known = [meta.get("duration") for meta in video_metas if meta.get("duration")]
    total_seconds = round(sum(known), 2) if len(known) == len(video_metas) else None
    if total_seconds is not None:
        if total_seconds > spec["max_video_total"]:
            raise VideoGenError(
                f"参考视频总时长 {total_seconds:g}s，超过 {spec['max_video_total']:g} 秒上限。")
        max_io = spec["max_input_plus_output"]
        if max_io is not None and duration != -1 and total_seconds + duration > max_io:
            raise VideoGenError(
                f"参考视频 {total_seconds:g}s + 输出 {duration}s = "
                f"{total_seconds + duration:g}s，超过 {max_io:g} 秒上限；"
                "请缩短参考视频或输出时长。"
            )

    return {
        "model": model_key,
        "prompt": prompt,
        "negative_prompt": negative,
        "mode_choice": mode_choice,
        "mode": mode,
        "resolution": resolution,
        "ratio": ratio,
        "duration": duration,
        "count": count,
        "seed": seed,
        "audio": as_bool(payload.get("audio"), False),
        "prompt_extend": (as_bool(payload.get("prompt_extend"), True)
                          if spec["supports_prompt_extend"] else False),
        "watermark": as_bool(payload.get("watermark"), False),
        "video_seconds": total_seconds,
    }

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参考音源库：管理页上传、小批量选择。

文件本体进对象存储（COS 成品桶，Key = ``audio-refs/<指纹16><扩展名>``，同一文件重复上传
命中同一个对象，不重复占空间）；清单落 ``<data_dir>/audio_refs.json``，只存元数据
（名称 / Key / 大小 / 上传人 / 时间）。

音频不进 ``web-data/uploads``：那里是定妆图专用（按 upload_id 分目录、有图片校验），
音源是跨账户共享的公共素材，生命周期也和任务无关。

官方口径（``docs/wan-3.0-reference-to-video.md``）：``reference_audio`` ≤5 段，
单段 1–15 秒、≤15MB、WAV/MP3 —— 这里按「单段、≤15MB、WAV/MP3」收，
时长只在能可靠解析（WAV）时校验，MP3 交给云端判。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
import wave
from pathlib import Path

from app.storage import StorageError

AUDIO_EXTS = {".mp3": "audio/mpeg", ".wav": "audio/wav"}
MAX_AUDIO_BYTES = 15 * 1024 * 1024
MAX_AUDIO_REFS = 30
MAX_NAME_LEN = 60
MIN_SECONDS = 1.0
MAX_SECONDS = 15.5          # 官方 15 秒；留 0.5 秒容差给编码器尾部补齐
SIGN_EXPIRES = 6 * 3600     # 试听/提交共用：6 小时内有效，够一次生产排队


class AudioRefError(ValueError):
    """音源库的可读错误：调用方直接把它当 400/413/503 的文案。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _default_name(filename: str) -> str:
    stem = Path(str(filename or "")).stem.strip()
    return (stem or "参考音源")[:MAX_NAME_LEN]


def wav_seconds(raw: bytes) -> float | None:
    """读 WAV 头算时长；不是 WAV 或头坏了返回 None（不因此拒绝上传）。"""
    import io

    try:
        with wave.open(io.BytesIO(raw), "rb") as handle:
            rate = handle.getframerate()
            frames = handle.getnframes()
            return frames / float(rate) if rate else None
    except (wave.Error, EOFError, OSError):
        return None


class AudioRefStore:
    """参考音源清单 + 对象存储读写。

    ``store_provider`` 是「当前可用的对象存储」回调（COS 关掉时返回 None），
    每次用时现取：管理端换桶/开关 COS 后不必重启服务。
    """

    def __init__(self, root: Path, store_provider):
        self.root = Path(root)
        self.file = self.root / "audio_refs.json"
        self._store_provider = store_provider
        self.lock = threading.RLock()

    # ------------------------------------------------------------ 清单读写
    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict) and item.get("id") and item.get("key")]

    def _save(self, items: list[dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_name(f"{self.file.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.file)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def store(self):
        try:
            return self._store_provider()
        except StorageError:
            return None

    # ------------------------------------------------------------ 查询
    def items(self) -> list[dict]:
        with self.lock:
            return self._load()

    def get(self, ref_id: str) -> dict | None:
        ref_id = str(ref_id or "").strip()
        if not re.fullmatch(r"[a-f0-9]{12}", ref_id):
            return None
        with self.lock:
            return next((item for item in self._load() if item.get("id") == ref_id), None)

    def url_for(self, item: dict, expires: int = SIGN_EXPIRES) -> str:
        store = self.store()
        if not store or not item.get("key"):
            return ""
        try:
            return str(store.sign_url(str(item["key"]), expires))
        except Exception:  # noqa: BLE001 - 签名失败只影响「播不了」，不该炸列表
            return ""

    def public(self) -> list[dict]:
        """给前端/任务用的列表：附一份现签 URL，按上传时间倒序。"""
        items = sorted(self.items(), key=lambda row: float(row.get("created_at") or 0), reverse=True)
        out = []
        for item in items:
            out.append({
                "id": item["id"],
                "name": str(item.get("name") or ""),
                "filename": str(item.get("filename") or ""),
                "size": int(item.get("size") or 0),
                "created_at": float(item.get("created_at") or 0),
                "owner": str(item.get("owner") or ""),
                "url": self.url_for(item),
            })
        return out

    # ------------------------------------------------------------ 增删
    def add(self, raw: bytes, filename: str, name: str = "", owner: str = "") -> dict:
        filename = Path(str(filename or "audio.mp3")).name
        ext = Path(filename).suffix.lower()
        if ext not in AUDIO_EXTS:
            raise AudioRefError("参考音源只支持 MP3 或 WAV 文件。")
        if not raw:
            raise AudioRefError("音频文件是空的，请重新选择。", 400)
        if len(raw) > MAX_AUDIO_BYTES:
            raise AudioRefError(f"音频超过 {MAX_AUDIO_BYTES // (1024 * 1024)}MB 上限，请先压缩。", 413)
        if ext == ".wav":
            seconds = wav_seconds(raw)
            if seconds is not None and not (MIN_SECONDS <= seconds <= MAX_SECONDS):
                raise AudioRefError(
                    f"这段 WAV 约 {seconds:.1f} 秒，参考音源需要 {MIN_SECONDS:g}–15 秒（单段）。")
        store = self.store()
        if store is None:
            raise AudioRefError("参考音源需要启用 COS（server/config.json → cos.enabled）。", 503)
        digest = hashlib.sha256(raw).hexdigest()
        key = f"audio-refs/{digest[:16]}{ext}"
        with self.lock:
            items = self._load()
            for item in items:
                if item.get("key") == key:
                    # 同一个文件已经传过：复用清单条目，不再占一份空间。
                    item["name"] = (str(name or "").strip() or item.get("name") or _default_name(filename))[:MAX_NAME_LEN]
                    self._save(items)
                    return item
            if len(items) >= MAX_AUDIO_REFS:
                raise AudioRefError(f"参考音源最多保存 {MAX_AUDIO_REFS} 条，请先删除不用的。", 409)
            try:
                store.put_bytes(raw, key, content_type=AUDIO_EXTS[ext])
            except Exception as exc:  # noqa: BLE001 - 统一转成可读错误
                raise AudioRefError(f"音频上传到 COS 失败：{exc}", 502) from exc
            item = {
                "id": uuid.uuid4().hex[:12],
                "name": (str(name or "").strip() or _default_name(filename))[:MAX_NAME_LEN],
                "filename": filename[:120],
                "key": key,
                "size": len(raw),
                "digest": digest,
                "created_at": time.time(),
                "owner": str(owner or ""),
            }
            items.append(item)
            self._save(items)
            return item

    def delete(self, ref_id: str) -> bool:
        with self.lock:
            items = self._load()
            target = next((item for item in items if item.get("id") == str(ref_id or "").strip()), None)
            if target is None:
                return False
            store = self.store()
            if store is not None and target.get("key"):
                try:
                    store.delete(str(target["key"]))
                except Exception:  # noqa: BLE001 - 对象删不掉也要把清单条目摘掉
                    pass
            self._save([item for item in items if item.get("id") != target.get("id")])
            return True

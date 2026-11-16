#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""款号定妆图对照表：把批次按款号汇总成一张「款号 / 提示词 / 定妆图 / 细节图」的只读表。

数据源默认是本实例自己的 `web-data/batches`；设计区（dev 实例）在 `server/web.json`
里把 `style_board_data_root` 指向运行区的生产 `web-data`，就能在开发页面里看生产批次，
而不用把生产数据再抄一份到 dev。

三条硬边界：

1. **只读**：不写批次文件、不建目录、不改 uploads；解析结果只在内存里，重启即丢。
2. **图片不经过 uploads**：批次 JSON 里的 `image_path` 是生成那一刻的绝对路径，这里
   直接按它出图（`/api/style-board/image/<batch_id>/<n>`）。路径必须落在数据源目录内，
   且后缀是图片，别的（含 `..`、别的盘）一律 404。
3. **缓存按 (mtime_ns, size)**：批次换图 / 新增一轮后文件被改写，缓存自动失效，
   不用重启服务。

批次结构见 `docs/architecture.md`：`images[]` 是参考图唯一真源，`image_path/image_name`
只是主图别名（老批次回退用，与 `app.web.jobs.image_slots` 同口径）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

# 款号正常是英文数字 -_；万一有中文/空格的历史值也照实展示，只做长度截断。
STYLE_MAX = 60
# 提示词正文上限与 app.prompts.MAX_PROMPT_CHARS 对齐（4000），别把长提示词截成摘要。
PROMPT_MAX = 4000
# 一张批次最多 1 张定妆图 + 9 张细节图（与 MAX_IMAGE_SLOTS 对齐）；多出来的历史脏数据忽略。
MAX_IMAGES = 10
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".avif"})
# 批次 id 是 uuid4().hex[:12]（app/web/batches.py:816）；只认这个形状，杜绝拼路径。
BATCH_ID_RE = re.compile(r"[a-f0-9]{12}")
UNSTYLED = "未填款号"
STATE_LABELS = {"draft": "草稿", "locked": "生产中", "closed": "已关闭"}


def style_of(batch: dict) -> str:
    """款号口径：优先 tags.top，老批次回退 style_no（与批次列表的分组口径一致）。"""
    tags = batch.get("tags")
    top = ""
    if isinstance(tags, dict):
        top = str(tags.get("top") or "").strip()
    value = top or str(batch.get("style_no") or "").strip()
    return value[:STYLE_MAX]


def _text(value, limit: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip().replace("\r\n", "\n")[:limit]


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class StyleBoard:
    """只读的款号 × 定妆图汇总器；线程安全（HTTP 处理是多线程的）。"""

    def __init__(self, source_root, own_root=None):
        self.source_root = Path(source_root)
        self.own_root = Path(own_root) if own_root is not None else self.source_root
        self.batches_dir = self.source_root / "batches"
        self._cache: dict[str, tuple[tuple[int, int], dict]] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 基础信息

    def info(self) -> dict:
        return {
            "source_root": str(self.source_root),
            "available": self.batches_dir.is_dir(),
            "external": Path(os.path.abspath(self.source_root)) != Path(os.path.abspath(self.own_root)),
        }

    def available(self) -> bool:
        return self.batches_dir.is_dir()

    # ---------------------------------------------------------------- 读盘（带缓存）

    def _load(self, path: Path) -> dict | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        name = path.name
        with self._lock:
            cached = self._cache.get(name)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        with self._lock:
            self._cache[name] = (key, data)
            # 批次文件被删/改名后缓存会一直留着，偶尔清一次（几十个文件，代价可忽略）。
            if len(self._cache) > 512:
                alive = {p.name for p in self.batches_dir.glob("*.json")}
                for stale in [k for k in self._cache if k not in alive]:
                    self._cache.pop(stale, None)
        return data

    def batch(self, batch_id: str) -> dict | None:
        """按 id 取一份批次（只认 12 位十六进制，不拼任意路径）。"""
        text = str(batch_id or "").strip().lower()
        if not BATCH_ID_RE.fullmatch(text):
            return None
        return self._load(self.batches_dir / f"{text}.json")

    def _all_batches(self) -> list[tuple[Path, dict]]:
        if not self.available():
            return []
        out: list[tuple[Path, dict]] = []
        try:
            paths = sorted(self.batches_dir.glob("*.json"))
        except OSError:
            return []
        for path in paths:
            if not BATCH_ID_RE.fullmatch(path.stem):
                continue
            data = self._load(path)
            if data is not None:
                out.append((path, data))
        return out

    # ---------------------------------------------------------------- 图片

    def _inside(self, path: Path) -> bool:
        """必须是数据源目录内的文件（Windows 上大小写不敏感，用 normcase 比）。"""
        try:
            root = os.path.normcase(os.path.realpath(self.source_root))
            target = os.path.normcase(os.path.realpath(path))
        except (OSError, ValueError):
            return False
        return target == root or target.startswith(root + os.sep)

    def _image_path(self, raw) -> Path | None:
        """批次里存的绝对路径 → 可读的图片文件；不合规/不存在返回 None。"""
        text = str(raw or "").strip()
        if not text:
            return None
        path = Path(text)
        if not path.is_absolute():
            # 极老的批次可能存相对路径：相对数据源根解析。
            path = self.source_root / path
        if path.suffix.lower() not in IMAGE_EXTS:
            return None
        if not self._inside(path):
            return None
        try:
            if not path.is_file():
                return None
        except OSError:
            return None
        return path

    def image(self, batch_id: str, index: int) -> tuple[Path, str] | None:
        """第 n 张参考图（1 起，1 = 定妆图）；返回 (文件路径, 展示用文件名)。"""
        batch = self.batch(batch_id)
        if not batch:
            return None
        slots = self._slots(batch)
        if not 1 <= index <= len(slots):
            return None
        slot = slots[index - 1]
        path = self._image_path(slot.get("path"))
        if path is None:
            return None
        return path, str(slot.get("name") or path.name)

    @staticmethod
    def _slots(batch: dict) -> list[dict]:
        """参考图槽位：images[] 为准；老批次回退 image_path 单图（与 jobs.image_slots 同口径）。"""
        raw = batch.get("images")
        slots: list[dict] = []
        if isinstance(raw, list):
            for item in raw[:MAX_IMAGES]:
                if isinstance(item, dict):
                    slots.append({"upload_id": _text(item.get("upload_id"), 40),
                                  "name": _text(item.get("name"), 200),
                                  "path": str(item.get("path") or "")})
        if not slots and batch.get("image_path"):
            slots.append({"upload_id": _text(batch.get("image_upload_id"), 40),
                          "name": _text(batch.get("image_name"), 200),
                          "path": str(batch.get("image_path") or "")})
        return slots

    # ---------------------------------------------------------------- 汇总

    def snapshot(self, prompts: dict | None = None) -> dict:
        """整表快照。`prompts` 用来给「只存了 prompt_id」的批次补提示词正文。"""
        prompts = prompts or {}
        groups: dict[str, list[dict]] = {}
        skipped = 0
        total_images = 0
        produced = 0
        for _path, batch in self._all_batches():
            entry = self._entry(batch, prompts)
            if entry is None:
                skipped += 1
                continue
            groups.setdefault(entry["style"], []).append(entry)
            total_images += entry["image_count"]
            if entry["produced"]:
                produced += 1
        styles = []
        for style, entries in groups.items():
            entries.sort(key=lambda e: e["created_at"], reverse=True)
            styles.append({
                "style": style,
                "batches": len(entries),
                "produced": sum(1 for e in entries if e["produced"]),
                "image_count": sum(e["image_count"] for e in entries),
                "detail_count": sum(e["detail_count"] for e in entries),
                "last_at": max(e["created_at"] for e in entries),
                "entries": entries,
            })
        # 「未填款号」永远排最后，其余按最近使用倒序（和批次列表的观感一致）。
        styles.sort(key=lambda g: (g["style"] == UNSTYLED, -g["last_at"], g["style"].lower()))
        info = self.info()
        return {
            "ok": True,
            "available": info["available"],
            "source_root": info["source_root"],
            "external": info["external"],
            "generated_at": time.time(),
            "counts": {
                "styles": len(styles),
                "batches": sum(g["batches"] for g in styles),
                "produced": produced,
                "images": total_images,
                "skipped": skipped,
            },
            "styles": styles,
        }

    def _entry(self, batch: dict, prompts: dict) -> dict | None:
        batch_id = _text(batch.get("id"), 40).lower()
        if not BATCH_ID_RE.fullmatch(batch_id):
            return None
        style = style_of(batch) or UNSTYLED
        tags = batch.get("tags") if isinstance(batch.get("tags"), dict) else {}
        slots = self._slots(batch)
        images = []
        for order, slot in enumerate(slots, start=1):
            raw_path = self._image_path(slot.get("path"))
            item = {
                "index": order,
                "name": _text(slot.get("name"), 200) or (raw_path.name if raw_path else f"图{order}"),
                "url": f"/api/style-board/image/{batch_id}/{order}",
                "exists": raw_path is not None,
            }
            if raw_path is not None:
                try:
                    item["v"] = int(raw_path.stat().st_mtime)
                except OSError:
                    pass
            images.append(item)
        runs = batch.get("runs") if isinstance(batch.get("runs"), list) else []
        done = _int(batch.get("done"))
        failed = _int(batch.get("failed"))
        prompt = _text(batch.get("prompt"), PROMPT_MAX)
        prompt_id = _text(batch.get("prompt_id"), 20)
        prompt_title = ""
        if prompt_id and isinstance(prompts.get(prompt_id), dict):
            prompt_title = _text(prompts[prompt_id].get("title"), 120)
            if not prompt:
                prompt = _text(prompts[prompt_id].get("body"), PROMPT_MAX)
        created = _num(batch.get("created_at"))
        return {
            "batch_id": batch_id,
            "batch_no": _text(batch.get("batch_no"), 120),
            "title": _text(batch.get("title"), 200),
            "owner": _text(batch.get("owner"), 60),
            "style": style,
            "state": _text(batch.get("state"), 20) or "draft",
            "state_label": STATE_LABELS.get(_text(batch.get("state"), 20), _text(batch.get("state"), 20)),
            "category": _text(batch.get("category"), 20),
            "scene": _text(tags.get("scene"), 80),
            "tags": {key: _text(tags.get(key), 60) for key in ("top", "lining", "pants", "shoes", "scene", "note")},
            "prompt_id": prompt_id,
            "prompt_title": prompt_title,
            "prompt": prompt,
            "prompt_chars": len(prompt),
            "resolution": _text(batch.get("resolution"), 20),
            "duration": _text(batch.get("duration"), 20),
            "total": _int(batch.get("total_items")),
            "done": done,
            "failed": failed,
            "pending": _int(batch.get("pending")),
            "runs": len(runs),
            "last_run_at": max((_num(r.get("started_at")) for r in runs if isinstance(r, dict)), default=0.0),
            "produced": bool(runs) or done > 0 or failed > 0,
            "created_at": created,
            "updated_at": _num(batch.get("updated_at")),
            "image_count": len(images),
            "detail_count": max(0, len(images) - 1),
            "images": images,
        }

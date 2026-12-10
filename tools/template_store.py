#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频标签唯一真源（JSON）：网页服务与桌面打标器共用本模块。

设计约定：
- 只依赖标准库 + `tools.template_catalog`（xlsx 读写与标签校验），不 import `app.*`、不碰 PySide6。
- 写入一律走 `_mutate()`：进程内 RLock → 跨进程文件锁 → **锁内重读** → 比对 revision → 改内存
  → revision+1 → 审计 → 原子写（tmp + os.replace）。后写者拿旧 revision 会被拒（409）。
- 「标签为空」与「deprecated」是两件事：前者是未打标素材（历史口径：不进候选集），
  后者是网页/桌面显式弃用（可恢复原标签）。两者都不进候选集，但语义与可恢复性不同。
- 不存 url/key：云端地址永远由 TemplateCatalog 按「文件名 / 相对路径 / 指纹 + 大小一致」现场 join，
  保持 templates.py 文件头那条硬约定（绝不按模板 ID 匹配）。
"""

from __future__ import annotations

import copy
import gzip
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from tools.template_catalog import (
    TAG_CATEGORIES,
    CatalogError,
    load_xlsx,
    normalize_tag_categories,
    save_xlsx,
    validate_tag_name,
)

SCHEMA_VERSION = 4
LEGACY_SCHEMA_VERSIONS = (3,)
# 人物库编号只用 A-Z 单个大写字母：A 是历史库（秦磊），新建依次 B、C、D…
PERSONA_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
AUDIT_LIMIT = 500
MAX_BULK_IDS = 2000
MODES = ("replace", "add", "remove")
LIBRARY_ACTIONS = ("create", "rename", "set_category", "merge", "delete")

# 版本快照：整份真源（视频库 + 标签 + 弃用态）压成 gzip，单版约 50–80KB。
VERSION_DIRNAME = "tag_versions"
VERSION_SCHEMA = 1
AUTO_KEEP = 50          # 自动版本只留最近 50 份
PINNED_KEEP = 50        # 手动/回滚前备份最多留 50 份
VERSION_NAME = re.compile(r"^v(\d{6})-(\d+)-(auto|manual)-([0-9a-f]{4})\.json\.gz$")

_DIGITS = re.compile(r"^\d+$")


class StoreError(ValueError):
    """参数/语义错误，映射 HTTP 400。"""

    status = 400


class NotFound(StoreError):
    status = 404


class RevisionConflict(StoreError):
    """乐观锁失败：调用方基于旧 revision 写入，映射 HTTP 409。"""

    status = 409

    def __init__(self, message: str, revision: int):
        super().__init__(message)
        self.revision = revision


class StoreUnavailable(StoreError):
    """文件损坏、写入失败或锁超时，映射 HTTP 503。"""

    status = 503


def default_store_path() -> Path:
    """OUTFIT_TAG_STORE 优先；否则仓库下的 web-data/template_tags.json。"""
    override = (os.getenv("OUTFIT_TAG_STORE") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "web-data" / "template_tags.json"


def normalize_id(value) -> str:
    """模板 ID 规范化：纯数字补零到 3 位，其余原样（与 templates._normalize_id 一致）。"""
    text = str(value or "").strip()
    return text.zfill(3) if text.isdigit() else text


def _stat_of(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (int(info.st_mtime_ns), int(info.st_size))


class _FileLock:
    """跨进程互斥：网页服务（多线程）与桌面打标器（另一进程）共写一个 JSON。

    Windows 用 msvcrt 锁首字节，POSIX 用 flock；锁文件与真源同目录，随进程退出自动释放。
    """

    def __init__(self, target: Path, timeout: float = 5.0):
        self.path = Path(str(target) + ".lock")
        self.timeout = timeout
        self._fd = -1

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o666)
        deadline = time.time() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    os.close(self._fd)
                    self._fd = -1
                    raise StoreUnavailable("标签真源正在被其他程序写入，请稍后重试") from None
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self._fd < 0:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = -1
        return False


def _clean_tags(values) -> list[str]:
    if isinstance(values, str):
        values = values.split(";")
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for value in values:
        label = str(value).strip()
        if label and label not in out:
            out.append(label)
    return out


def _clean_ids(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        raise StoreError("请提供要操作的视频编号列表")
    out: list[str] = []
    for value in values:
        template_id = normalize_id(value)
        if template_id and template_id not in out:
            out.append(template_id)
    if not out:
        raise StoreError("请提供要操作的视频编号列表")
    if len(out) > MAX_BULK_IDS:
        raise StoreError(f"单次最多操作 {MAX_BULK_IDS} 条视频")
    return out


def _empty_data() -> dict:
    return {
        "schema": SCHEMA_VERSION,
        "revision": 0,
        "updated_at": 0.0,
        "updated_by": "",
        "library": {"version": 2, "tags": [], "categories": {}, "category_order": list(TAG_CATEGORIES)},
        "project": {"project_id": "", "source_root": "", "roots": [], "next_id": 1,
                    "default_persona": "A"},
        "personas": [_default_persona("A")],
        "videos": [],
        "audit": [],
        "audit_dropped": 0,
    }


def _clamp_rating(value) -> int:
    """评分钳到 0-5：非法/缺失一律 0（未打分）。"""
    try:
        rating = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(5, rating))


def _normalize_video(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise StoreUnavailable("标签真源里的视频条目格式错误")
    template_id = normalize_id(raw.get("id"))
    if not template_id:
        raise StoreUnavailable("标签真源里存在没有模板ID的视频条目")
    return {
        "id": template_id,
        "relative_path": str(raw.get("relative_path") or "").replace("\\", "/"),
        "name": str(raw.get("name") or ""),
        "duration": raw.get("duration"),
        "size_mb": raw.get("size_mb"),
        "size_bytes": raw.get("size_bytes"),
        "fingerprint": str(raw.get("fingerprint") or "").strip().lower(),
        "tags": _clean_tags(raw.get("tags")),
        "deprecated": bool(raw.get("deprecated")),
        "deprecated_at": float(raw.get("deprecated_at") or 0),
        "deprecated_by": str(raw.get("deprecated_by") or ""),
        "deprecated_reason": str(raw.get("deprecated_reason") or ""),
        "missing": bool(raw.get("missing")),
        "changed": bool(raw.get("changed")),
        "previous_fingerprint": str(raw.get("previous_fingerprint") or ""),
        "uploaded": bool(raw.get("uploaded")),
        "uploaded_at": float(raw.get("uploaded_at") or 0),
        "source_dir": str(raw.get("source_dir") or ""),
        "original_name": str(raw.get("original_name") or ""),
        "touched_at": float(raw.get("touched_at") or 0),
        "touched_by": str(raw.get("touched_by") or ""),
        # 评分三件套必须进白名单，否则每次重载/回滚都会把评分剥掉（踩过坑：只剩最后一次打分）
        "rating": _clamp_rating(raw.get("rating")),
        "rating_at": float(raw.get("rating_at") or 0),
        "rating_by": str(raw.get("rating_by") or ""),
        # 人物库编号（A/B/C…）：schema 3 的存量行没有这个键，读入时归到 A（秦磊）
        "persona": _clean_persona_id(raw.get("persona")) or "A",
    }


def _normalize_data(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise StoreUnavailable("标签真源格式错误：顶层应为 JSON 对象")
    try:
        schema = int(raw.get("schema") or SCHEMA_VERSION)
    except (TypeError, ValueError):
        raise StoreUnavailable("标签真源格式错误：schema 不是整数") from None
    if schema > SCHEMA_VERSION:
        raise StoreUnavailable(f"标签真源版本过新（schema {schema}），请升级程序后再打开")

    library_raw = raw.get("library") if isinstance(raw.get("library"), dict) else {}
    tags: list[str] = []
    for value in library_raw.get("tags") or []:
        try:
            name = validate_tag_name(value)
        except CatalogError:
            continue
        if name.casefold() not in {tag.casefold() for tag in tags}:
            tags.append(name)

    # 大类（分类）是可增删的列表；老文件没有 category_order 时以默认四类为起点
    order: list[str] = []
    for value in library_raw.get("category_order") or []:
        name = str(value or "").strip()
        if name and name not in order:
            order.append(name)
    saved_categories = library_raw.get("categories") or {}
    for value in saved_categories.values():
        name = str(value or "").strip()
        if name and name not in order:
            order.append(name)
    if not order:
        order = list(TAG_CATEGORIES)
    categories = normalize_tag_categories(tags, saved_categories, allowed=order)

    videos: list[dict] = []
    seen: set[str] = set()
    for item in raw.get("videos") or []:
        video = _normalize_video(item)
        if video["id"] in seen:
            raise StoreUnavailable(f"标签真源里模板ID重复：{video['id']}")
        seen.add(video["id"])
        # 字典里没有的标签不丢（可能是别人刚加的），但补齐分类，避免前端拿不到分类
        for tag in video["tags"]:
            if tag not in categories:
                tags.append(tag)
                categories[tag] = normalize_tag_categories([tag], allowed=order).get(tag, order[0])
        videos.append(video)
    videos.sort(key=lambda row: (not row["id"].isdigit(), int(row["id"]) if row["id"].isdigit() else 0, row["id"]))

    personas = _normalize_personas(raw.get("personas"))
    known_personas = {item["id"] for item in personas}
    active_personas = [item["id"] for item in personas if item["active"]] or [personas[0]["id"]]
    project_raw = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    default_persona = _clean_persona_id(project_raw.get("default_persona")) or "A"
    if default_persona not in known_personas:
        default_persona = personas[0]["id"]
    if default_persona not in active_personas:
        default_persona = active_personas[0]
    # 人物被删/改号的视频退回默认库；schema 3 的老行已在 _normalize_video 里归到 A
    for row in videos:
        if row["persona"] not in known_personas:
            row["persona"] = default_persona
    project = {
        "project_id": str(project_raw.get("project_id") or ""),
        "source_root": str(project_raw.get("source_root") or ""),
        "roots": [str(value) for value in (project_raw.get("roots") or []) if str(value)],
        "next_id": int(project_raw.get("next_id") or (max((int(v["id"]) for v in videos if v["id"].isdigit()), default=0) + 1)),
        "default_persona": default_persona,
    }
    audit = [entry for entry in (raw.get("audit") or []) if isinstance(entry, dict)][-AUDIT_LIMIT:]
    return {
        "schema": SCHEMA_VERSION,
        "revision": int(raw.get("revision") or 0),
        "updated_at": float(raw.get("updated_at") or 0),
        "updated_by": str(raw.get("updated_by") or ""),
        "library": {"version": 2, "tags": tags, "categories": categories, "category_order": order},
        "project": project,
        "personas": personas,
        "videos": videos,
        "audit": audit,
        "audit_dropped": int(raw.get("audit_dropped") or 0),
        "migrated_from": raw.get("migrated_from") if isinstance(raw.get("migrated_from"), dict) else None,
    }


def _default_persona(pid: str, name: str = "") -> dict:
    """内置人物（A=秦磊）。schema 3 的存量库没有 personas，读入时用这条兜底。

    A 是历史库（1691 条老模板 + 老批次都指着它），所以 locked=True：
    可以改名（秦磊→实际人名），但不能停用、不能被挤出第一位，避免误操作把生产候选清空。
    """
    return {"id": pid,
            "name": name or ("秦磊" if pid == "A" else f"人物{pid}"),
            "order": PERSONA_LETTERS.index(pid) + 1 if pid in PERSONA_LETTERS else 1,
            "active": True, "locked": pid == "A",
            "created_at": 0.0, "created_by": ""}


def _clean_persona_id(value) -> str:
    """人物编号只认单个大写字母 A-Z；认不出返回空串，由调用方回落到默认库。"""
    text = str(value or "").strip().upper()
    return text if len(text) == 1 and text in PERSONA_LETTERS else ""


def _normalize_persona(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    pid = _clean_persona_id(raw.get("id"))
    if not pid:
        return None
    name = " ".join(str(raw.get("name") or "").split())[:20] or f"人物{pid}"
    try:
        order = int(raw.get("order"))
    except (TypeError, ValueError):
        order = PERSONA_LETTERS.index(pid) + 1
    try:
        created_at = float(raw.get("created_at") or 0.0)
    except (TypeError, ValueError):
        created_at = 0.0
    return {"id": pid, "name": name, "order": order, "active": bool(raw.get("active", True)),
            # locked 只按编号算，不从数据里读：A 永远受保护，改数据文件也不能解锁
            "locked": pid == "A",
            "created_at": created_at, "created_by": str(raw.get("created_by") or "")}


def _normalize_personas(raw_list) -> list[dict]:
    """人物表归一：去重、永远保留 A、按 order 重排（order 统一重算成 1..N）。"""
    found: dict[str, dict] = {}
    for raw in raw_list or []:
        item = _normalize_persona(raw)
        if item and item["id"] not in found:
            found[item["id"]] = item
    if "A" not in found:
        found["A"] = _default_persona("A")
    items = sorted(found.values(), key=lambda row: (0 if row.get("locked") else 1, row["order"], row["id"]))
    for index, item in enumerate(items):
        item["order"] = index + 1
    return items


class TemplateStore:
    """标签真源的读写门面。所有写操作都带 revision 乐观锁。"""

    def __init__(self, path: str | Path, data: dict, stat: tuple[int, int] | None = None):
        self.path = Path(path)
        self.data = data
        self._stat = stat
        self._lock = threading.RLock()
        self.recovered_from_bak = False
        self._index_locked()

    # ------------------------------------------------------------------ 装载
    @classmethod
    def load(cls, path: str | Path | None = None, *, create_empty: bool = False) -> "TemplateStore":
        target = Path(path) if path else default_store_path()
        if not target.exists():
            if not create_empty:
                raise FileNotFoundError(str(target))
            return cls(target, _empty_data(), None)
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            # 真源坏了先用上一版顶住，别让全站直接 503；下次写入会覆盖回正本
            backup = target.with_name(target.name + ".bak")
            if backup.exists():
                try:
                    recovered = json.loads(backup.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError):
                    recovered = None
                if isinstance(recovered, dict):
                    store = cls(target, _normalize_data(recovered), None)
                    store.recovered_from_bak = True
                    return store
            raise StoreUnavailable(
                f"标签真源文件损坏：{target.name}（{exc}）。可把 {target.name}.bak 改回原名后重试") from None
        return cls(target, _normalize_data(raw), _stat_of(target))

    @classmethod
    def empty(cls, path: str | Path | None = None) -> "TemplateStore":
        return cls(Path(path) if path else default_store_path(), _empty_data(), None)

    def _index_locked(self) -> None:
        self._by_id = {row["id"]: row for row in self.data["videos"]}

    def refresh_if_changed(self) -> bool:
        """别的进程写过就重读；返回是否真的重载了。"""
        with self._lock:
            if _stat_of(self.path) == self._stat:
                return False
            if not self.path.exists():
                return False
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
                data = _normalize_data(raw)
            except (OSError, json.JSONDecodeError, StoreUnavailable):
                return False
            self.data = data
            self._stat = _stat_of(self.path)
            self._index_locked()
            return True

    def _reload_locked(self) -> None:
        """锁内重读：保证看到别的进程最后一次写入。文件不存在时保留内存现状。"""
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            data = _normalize_data(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreUnavailable(f"标签真源读取失败：{exc}") from None
        self.data = data
        self._stat = _stat_of(self.path)
        self._index_locked()

    # ------------------------------------------------------------------ 属性
    @property
    def revision(self) -> int:
        return int(self.data.get("revision") or 0)

    @property
    def updated_at(self) -> float:
        return float(self.data.get("updated_at") or 0)

    @property
    def updated_by(self) -> str:
        return str(self.data.get("updated_by") or "")

    def library(self) -> dict:
        library = self.data["library"]
        return {"version": 2, "tags": list(library["tags"]),
                "categories": dict(library["categories"]),
                "category_order": list(library.get("category_order") or TAG_CATEGORIES)}

    def category_list(self) -> list[str]:
        """可增删的大类顺序表；标签编辑器、筛选器都按它渲染。"""
        with self._lock:
            order = list(self.data["library"].get("category_order") or [])
        return order or list(TAG_CATEGORIES)

    def _allowed_categories(self) -> list[str]:
        return self.category_list()

    def categories(self) -> dict[str, str]:
        return dict(self.data["library"]["categories"])

    def rows(self, *, include_deprecated: bool = True) -> list[dict]:
        with self._lock:
            rows = [copy.deepcopy(row) for row in self.data["videos"]
                    if include_deprecated or not row["deprecated"]]
        return rows

    def row(self, template_id: str) -> dict | None:
        with self._lock:
            row = self._by_id.get(normalize_id(template_id))
            return copy.deepcopy(row) if row else None

    def usage(self) -> dict[str, int]:
        counts: dict[str, int] = {tag: 0 for tag in self.data["library"]["tags"]}
        for row in self.data["videos"]:
            for tag in row["tags"]:
                counts[tag] = counts.get(tag, 0) + 1
        return counts

    def stats(self) -> dict:
        videos = self.data["videos"]
        deprecated = sum(1 for row in videos if row["deprecated"])
        untagged = sum(1 for row in videos if not row["tags"] and not row["deprecated"])
        return {
            "total": len(videos),
            "active": len(videos) - deprecated - untagged,
            "deprecated": deprecated,
            "untagged": untagged,
            "missing": sum(1 for row in videos if row["missing"]),
            "changed": sum(1 for row in videos if row["changed"]),
            "uploaded": sum(1 for row in videos if row["uploaded"]),
        }

    # ------------------------------------------------------------------ 人物库
    def personas(self) -> list[dict]:
        """人物库（按 order 排序，含停用项）；前端只读这份渲染切换器。"""
        with self._lock:
            return [copy.deepcopy(item) for item in self.data.get("personas") or []]

    @property
    def default_persona(self) -> str:
        with self._lock:
            return str((self.data.get("project") or {}).get("default_persona") or "A")

    def persona_counts(self) -> dict[str, dict]:
        """每个库的库存快照，给切换器上的计数徽标用（ready 由 catalog 叠加）。"""
        with self._lock:
            counts = {item["id"]: {"total": 0, "tagged": 0, "untagged": 0,
                                   "deprecated": 0, "missing": 0, "uploaded": 0, "rated": 0}
                      for item in self.data.get("personas") or []}
            for row in self.data["videos"]:
                bucket = counts.get(row.get("persona") or "")
                if bucket is None:
                    continue
                bucket["total"] += 1
                if row["deprecated"]:
                    bucket["deprecated"] += 1
                elif not row["tags"]:
                    bucket["untagged"] += 1
                else:
                    bucket["tagged"] += 1
                if row["missing"]:
                    bucket["missing"] += 1
                if row["uploaded"]:
                    bucket["uploaded"] += 1
                if int(row.get("rating") or 0) > 0:
                    bucket["rated"] += 1
            return counts

    # ------------------------------------------------------------------ 写入骨架
    def _fsync_dir(self) -> None:
        """把 rename 的结果也刷到目录项上；Windows 不能 open 目录，跳过即可。"""
        if os.name == "nt":
            return
        try:
            handle = os.open(str(self.path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(handle)
        except OSError:
            pass
        finally:
            os.close(handle)

    def _atomic_save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            if self.path.exists() and self.path.stat().st_size:
                shutil.copyfile(self.path, self.path.with_name(self.path.name + ".bak"))
            with open(tmp, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            self._fsync_dir()
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise StoreUnavailable(f"标签真源写入失败：{exc}") from None
        self._stat = _stat_of(self.path)

    def _audit_append(self, action: str, user: str, detail: dict) -> None:
        entry = {"ts": time.time(), "user": str(user or ""), "revision": self.revision,
                 "action": str(action or ""), "detail": detail or {}}
        audit = self.data.setdefault("audit", [])
        audit.append(entry)
        overflow = len(audit) - AUDIT_LIMIT
        if overflow > 0:
            del audit[:overflow]
            self.data["audit_dropped"] = int(self.data.get("audit_dropped") or 0) + overflow

    def _mutate(self, fn, *, user: str, revision: int | None, action: str) -> dict:
        """统一写路径：锁 → 重读 → 校验 revision → 改内存 → revision+1 → 审计 → 原子写。

        写盘失败时把内存整体退回调用前，避免「接口 503、内存却已改」的幻影数据。
        """
        with self._lock, _FileLock(self.path):
            self._reload_locked()
            if revision is not None:
                try:
                    expected = int(revision)
                except (TypeError, ValueError):
                    raise StoreError("revision 必须是整数") from None
                if expected != self.revision:
                    raise RevisionConflict("标签数据已被其他人更新，请刷新后重试", self.revision)
            snapshot = (copy.deepcopy(self.data), self._stat)
            result = fn() or {}
            changed = int(result.get("changed") or 0)
            detail = result.pop("detail", None) or {}
            if not changed:
                # 没有实质变化就整份退回：这一步顺手抹掉 op() 里可能写进内存的旁支字段，
                # 免得内存与磁盘分叉（之前 import 会留下只有内存才有的 migrated_from）。
                restored, stat = snapshot
                self.data = restored
                self._stat = stat
                self._index_locked()
                return {**result, "changed": 0, "revision": self.revision}
            self.data["revision"] = self.revision + 1
            self.data["updated_at"] = time.time()
            self.data["updated_by"] = str(user or "")
            try:
                self._audit_append(action, user, detail)
                self._atomic_save()
            except BaseException:
                restored, stat = snapshot
                self.data = restored
                self._stat = stat
                self._index_locked()
                raise
            self._index_locked()
            # 每次成功写入都留一份整库快照；快照失败不影响已经落盘的数据
            try:
                self._write_version_locked("auto", action, user, detail)
            except Exception:  # noqa: BLE001 - 版本是旁路能力，不能反过来阻断保存
                pass
            return {**result, "changed": changed, "revision": self.revision}

    # ------------------------------------------------------------------ 视频写
    def set_tags(self, ids, tags, *, mode: str = "replace", user: str = "",
                 revision: int | None = None) -> dict:
        mode = str(mode or "replace").strip().lower()
        if mode not in MODES:
            raise StoreError("打标方式只能是 replace / add / remove")
        wanted = _clean_ids(ids)
        labels = _clean_tags(tags)

        def op() -> dict:
            # 锁内重读后再校验：别人刚删掉的标签不能写进来
            known = set(self.data["library"]["tags"])
            unknown = [label for label in labels if label not in known]
            if unknown:
                raise StoreError(f"标签不存在：{unknown[0]}")
            updated: list[dict] = []
            skipped: list[str] = []
            now = time.time()
            for template_id in wanted:
                row = self._by_id.get(template_id)
                if row is None:
                    skipped.append(template_id)
                    continue
                before = list(row["tags"])
                if mode == "replace":
                    after = list(labels)
                elif mode == "add":
                    after = before + [label for label in labels if label not in before]
                else:
                    after = [label for label in before if label not in labels]
                if after == before:
                    continue
                row["tags"] = after
                row["touched_at"] = now
                row["touched_by"] = str(user or "")
                updated.append(copy.deepcopy(row))
            if not updated and skipped and len(skipped) == len(wanted):
                raise NotFound(f"视频不存在：{skipped[0]}")
            return {"changed": len(updated), "updated": updated, "skipped": skipped,
                    "detail": {"ids": wanted, "mode": mode, "tags": labels, "affected": len(updated)}}

        return self._mutate(op, user=user, revision=revision, action="set_tags")

    def deprecate(self, ids, deprecated: bool, *, user: str = "", revision: int | None = None,
                  reason: str = "") -> dict:
        wanted = _clean_ids(ids)
        flag = bool(deprecated)

        def op() -> dict:
            updated: list[dict] = []
            skipped: list[str] = []
            now = time.time()
            for template_id in wanted:
                row = self._by_id.get(template_id)
                if row is None:
                    skipped.append(template_id)
                    continue
                if bool(row["deprecated"]) == flag:
                    continue
                row["deprecated"] = flag
                row["deprecated_at"] = now if flag else 0.0
                row["deprecated_by"] = str(user or "") if flag else ""
                row["deprecated_reason"] = str(reason or "") if flag else ""
                row["touched_at"] = now
                row["touched_by"] = str(user or "")
                updated.append(copy.deepcopy(row))
            if not updated and skipped and len(skipped) == len(wanted):
                raise NotFound(f"视频不存在：{skipped[0]}")
            return {"changed": len(updated), "updated": updated, "skipped": skipped,
                    "detail": {"ids": wanted, "deprecated": flag, "reason": str(reason or "")}}

        return self._mutate(op, user=user, revision=revision, action="deprecate")

    def set_rating(self, ids, rating, *, user: str = "", revision: int | None = None) -> dict:
        """给视频打星：1-5 星，0 表示清除评分。打分也算一次修改，记 touched_at/审计。"""
        wanted = _clean_ids(ids)
        try:
            value = int(rating)
        except (TypeError, ValueError):
            raise StoreError("评分必须是 0-5 的整数") from None
        if not 0 <= value <= 5:
            raise StoreError("评分必须是 0-5 的整数（0 为清除）")

        def op() -> dict:
            updated: list[dict] = []
            skipped: list[str] = []
            now = time.time()
            for template_id in wanted:
                row = self._by_id.get(template_id)
                if row is None:
                    skipped.append(template_id)
                    continue
                current = int(row.get("rating") or 0)
                if current == value:
                    continue
                row["rating"] = value
                row["rating_at"] = now if value else 0.0
                row["rating_by"] = str(user or "") if value else ""
                row["touched_at"] = now
                row["touched_by"] = str(user or "")
                updated.append(copy.deepcopy(row))
            if not updated and skipped and len(skipped) == len(wanted):
                raise NotFound(f"视频不存在：{skipped[0]}")
            return {"changed": len(updated), "updated": updated, "skipped": skipped,
                    "detail": {"ids": wanted, "rating": value, "affected": len(updated)}}

        return self._mutate(op, user=user, revision=revision, action="set_rating")

    # ------------------------------------------------------------------ 人物库写
    def _persona_locked(self, pid: str) -> dict | None:
        return next((item for item in self.data.get("personas") or [] if item["id"] == pid), None)

    def persona_create(self, name: str, *, user: str = "", revision: int | None = None) -> dict:
        """新建人物：编号自动顺延（A 已占用 → B、C…），初始启用、排在最后。"""
        label = " ".join(str(name or "").split())
        if not label:
            raise StoreError("请填写人物名称")
        if len(label) > 20:
            raise StoreError("人物名称最多 20 个字")

        def op() -> dict:
            personas = self.data.setdefault("personas", [])
            if any(item["name"].casefold() == label.casefold() for item in personas):
                raise StoreError("这个人物名称已经存在")
            used = {item["id"] for item in personas}
            free = next((letter for letter in PERSONA_LETTERS if letter not in used), "")
            if not free:
                raise StoreError("人物数量已达上限（26 个）")
            item = {"id": free, "name": label, "order": len(personas) + 1, "active": True,
                    "created_at": time.time(), "created_by": str(user or "")}
            personas.append(item)
            return {"changed": 1, "persona": copy.deepcopy(item),
                    "detail": {"id": free, "name": label}}

        return self._mutate(op, user=user, revision=revision, action="persona_create")

    def persona_update(self, pid: str, *, name: str | None = None, active: bool | None = None,
                       user: str = "", revision: int | None = None) -> dict:
        """改名 / 停用；停用默认库时自动把默认库切到另一个启用的人物。"""
        target = _clean_persona_id(pid)
        if not target:
            raise StoreError("人物编号不正确")
        label = None if name is None else " ".join(str(name).split())
        if label is not None and not label:
            raise StoreError("请填写人物名称")
        if label is not None and len(label) > 20:
            raise StoreError("人物名称最多 20 个字")

        def op() -> dict:
            item = self._persona_locked(target)
            if item is None:
                raise NotFound(f"人物不存在：{pid}")
            changed: dict = {}
            if label is not None and label != item["name"]:
                if any(other["id"] != target and other["name"].casefold() == label.casefold()
                       for other in self.data.get("personas") or []):
                    raise StoreError("这个人物名称已经存在")
                item["name"] = label
                changed["name"] = label
            if active is not None and bool(active) != bool(item["active"]):
                if not active and item.get("locked"):
                    raise StoreError("默认人物库不能停用（可以改名为实际人物名）")
                if not active:
                    others = [row for row in self.data.get("personas") or []
                              if row["id"] != target and row["active"]]
                    if not others:
                        raise StoreError("至少要保留一个启用的人物")
                    if str(self.data["project"].get("default_persona")) == target:
                        self.data["project"]["default_persona"] = others[0]["id"]
                item["active"] = bool(active)
                changed["active"] = bool(active)
            result = {"changed": 1 if changed else 0, "persona": copy.deepcopy(item),
                      "detail": {"id": target, **changed} if changed else {}}
            if not changed:
                result["detail"] = {}
            return result

        return self._mutate(op, user=user, revision=revision, action="persona_update")

    def persona_reorder(self, ids, *, user: str = "", revision: int | None = None) -> dict:
        """按传入顺序重排；没传的保持原相对顺序追加在后面（不会因此丢人物）。"""
        order = [value for value in (_clean_persona_id(item) for item in ids or []) if value]
        if len(order) != len(set(order)):
            raise StoreError("人物排序里有重复编号")

        def op() -> dict:
            personas = self.data.get("personas") or []
            known = {item["id"]: item for item in personas}
            unknown = [pid for pid in order if pid not in known]
            if unknown:
                raise StoreError(f"人物不存在：{unknown[0]}")
            head = [known[pid] for pid in order]
            tail = [item for item in personas if item["id"] not in set(order)]
            merged = head + tail
            locked = next((item for item in merged if item.get("locked")), None)
            if locked is not None and merged[0] is not locked:
                raise StoreError("默认人物库必须排在第一位")
            if [item["id"] for item in merged] == [item["id"] for item in personas]:
                return {"changed": 0, "detail": {}}
            self.data["personas"] = merged
            for index, item in enumerate(merged):
                item["order"] = index + 1
            return {"changed": 1, "personas": [copy.deepcopy(item) for item in merged],
                    "detail": {"ids": [item["id"] for item in merged]}}

        return self._mutate(op, user=user, revision=revision, action="persona_reorder")

    def set_video_persona(self, ids, persona: str, *, user: str = "",
                          revision: int | None = None) -> dict:
        """把一批视频挪到指定人物库（上传时选错人、或后期归库用）。"""
        wanted = _clean_ids(ids)
        if not _clean_persona_id(persona):
            raise StoreError("目标人物不存在")

        def op() -> dict:
            target = _clean_persona_id(persona)
            if self._persona_locked(target) is None:
                raise StoreError(f"人物不存在：{persona}")
            updated: list[dict] = []
            skipped: list[str] = []
            now = time.time()
            for template_id in wanted:
                row = self._by_id.get(template_id)
                if row is None:
                    skipped.append(template_id)
                    continue
                if row.get("persona") == target:
                    continue
                row["persona"] = target
                row["touched_at"] = now
                row["touched_by"] = str(user or "")
                updated.append(copy.deepcopy(row))
            if not updated and skipped and len(skipped) == len(wanted):
                raise NotFound(f"视频不存在：{skipped[0]}")
            return {"changed": len(updated), "updated": updated, "skipped": skipped,
                    "detail": {"ids": wanted, "persona": target, "affected": len(updated)}}

        return self._mutate(op, user=user, revision=revision, action="set_persona")

    def _unique_name_locked(self, name: str) -> str:
        """同一份清单里文件名必须唯一：重名自动加 -2、-3（COS 对象名另带随机后缀）。"""
        taken = {str(row.get("name") or "").casefold() for row in self.data["videos"]}
        base = str(name or "").strip() or "video.mp4"
        if base.casefold() not in taken:
            return base
        stem, suffix = Path(base).stem, Path(base).suffix
        index = 2
        while f"{stem}-{index}{suffix}".casefold() in taken:
            index += 1
        return f"{stem}-{index}{suffix}"

    def _next_movie_number_locked(self) -> int:
        """按清单里现有文件名的数字部分顺延，例如最后是 1411.mp4 → 1412。"""
        numbers = []
        for row in self.data["videos"]:
            for raw in (row.get("name"), row.get("relative_path"), row.get("original_name")):
                stem = Path(str(raw or "")).stem
                if stem.isdigit():
                    numbers.append(int(stem))
        return max(numbers, default=0) + 1

    def _next_persona_number_locked(self, persona: str) -> int:
        """按 B-0001 / B-0002 里的序号顺延；兼容 B-0012-2 这种重名后缀。"""
        pattern = re.compile(rf"^{re.escape(persona)}-(\d+)(?:-\d+)?$", re.IGNORECASE)
        numbers: list[int] = []
        for row in self.data["videos"]:
            if row.get("persona") != persona:
                continue
            for raw in (row.get("name"), row.get("relative_path"), row.get("original_name")):
                match = pattern.match(Path(str(raw or "")).stem)
                if match:
                    numbers.append(int(match.group(1)))
        return max(numbers, default=0) + 1

    def add_video(self, *, name: str, tags, size_mb=0.0, size_bytes=0, duration=None,
                  fingerprint: str = "", uploaded: bool = True,
                  source_dir: str = "网页上传", auto_number: bool = False,
                  persona: str | None = None, original_name: str = "",
                  user: str = "", revision: int | None = None) -> dict:
        """网页上传成功后登记一条新视频（编号自动顺延，重名自动改名）。

        `auto_number=True` 时忽略原文件名，按清单里最后一个数字文件顺延成 0001 形式。
        COS 对象已经先传好了再调这里；本方法只写清单，不碰对象存储。
        """
        labels = _clean_tags(tags)
        if not labels:
            raise StoreError("新视频至少要有一个标签")
        raw_name = str(name or "").strip() or "video.mp4"

        def op() -> dict:
            known = set(self.data["library"]["tags"])
            unknown = [label for label in labels if label not in known]
            if unknown:
                raise StoreError(f"标签不存在：{unknown[0]}")
            persona_id = _clean_persona_id(persona) or str(
                self.data["project"].get("default_persona") or "A")
            entry = self._persona_locked(persona_id)
            if entry is None:
                raise StoreError(f"人物不存在：{persona}")
            if not entry["active"]:
                raise StoreError(f"人物「{entry['name']}」已停用，不能往里上传")
            suffix = Path(raw_name).suffix.lower() or ".mp4"
            if persona_id != "A":
                # 新人物库一律按「人物-序号」自动编号（B-0001 起），上传时的 auto_number 不生效
                sequence = self._next_persona_number_locked(persona_id)
                filename = self._unique_name_locked(f"{persona_id}-{sequence:04d}{suffix}")
            elif auto_number:
                filename = self._unique_name_locked(f"{self._next_movie_number_locked():04d}{suffix}")
            else:
                filename = self._unique_name_locked(raw_name)
            videos = self.data["videos"]
            maximum = max((int(row["id"]) for row in videos if row["id"].isdigit()), default=0)
            try:
                next_id = int(self.data["project"].get("next_id") or 0)
            except (TypeError, ValueError):
                next_id = 0
            next_id = max(next_id, maximum + 1)
            template_id = f"{next_id:03d}"
            now = time.time()
            row = _normalize_video({
                "id": template_id, "relative_path": filename, "name": filename,
                "duration": duration, "size_mb": size_mb, "size_bytes": size_bytes,
                "fingerprint": fingerprint, "tags": labels, "uploaded": uploaded,
                "deprecated": False, "missing": False, "changed": False,
                "source_dir": source_dir, "uploaded_at": now, "touched_at": now,
                "touched_by": str(user or ""), "persona": persona_id,
                "original_name": str(original_name or "") or raw_name,
            })
            videos.append(row)
            videos.sort(key=lambda item: (not item["id"].isdigit(),
                                          int(item["id"]) if item["id"].isdigit() else 0,
                                          item["id"]))
            self.data["project"]["next_id"] = next_id + 1
            return {
                "changed": 1,
                "updated": [copy.deepcopy(row)],
                "row": copy.deepcopy(row),
                "renamed": filename != raw_name,
                "detail": {"id": template_id, "name": filename, "tags": labels, "persona": persona_id,
                           "renamed_from": raw_name if filename != raw_name else ""},
            }

        return self._mutate(op, user=user, revision=revision, action="upload_video")

    def apply_project_diff(self, base: dict, current: dict, *, user: str = "",
                           revision: int | None = None) -> dict:
        """桌面打标器唯一写入口：只写两边的差异，绝不整份覆盖（避免冲掉网页刚改的标签）。

        - current 有、base 没有 → 追加（主机扫描新增的视频）。
        - 两边都有且字段不同 → 按 current 更新。
        - base 有、current 没有 → 标记弃用（不删行；新版桌面端的「移除」已改为弃用）。
        """
        base_rows = {normalize_id(row.get("id")): row for row in (base or {}).get("videos") or []}
        current_rows = {normalize_id(row.get("id")): row for row in (current or {}).get("videos") or []}
        fields = ("relative_path", "name", "duration", "size_mb", "fingerprint", "tags",
                  "deprecated", "missing", "changed", "uploaded", "source_dir", "original_name")
        library_tags = _clean_tags((current or {}).get("tags"))
        library_categories = (current or {}).get("tag_categories") or {}

        def op() -> dict:
            updated: list[dict] = []
            added = 0
            retired = 0
            now = time.time()
            for template_id, source in current_rows.items():
                target = self._by_id.get(template_id)
                if target is None:
                    row = _normalize_video(source)
                    row["touched_at"] = now
                    row["touched_by"] = str(user or "")
                    self.data["videos"].append(row)
                    added += 1
                    updated.append(copy.deepcopy(row))
                    continue
                before = {key: target.get(key) for key in fields}
                after = {key: source.get(key) for key in fields}
                after["tags"] = _clean_tags(after.get("tags"))
                after["deprecated"] = bool(after.get("deprecated"))
                if before == after:
                    continue
                target.update(after)
                target["touched_at"] = now
                target["touched_by"] = str(user or "")
                updated.append(copy.deepcopy(target))
            for template_id, row in base_rows.items():
                if template_id in current_rows:
                    continue
                target = self._by_id.get(template_id)
                if target is None or target["deprecated"]:
                    continue
                target["deprecated"] = True
                target["deprecated_at"] = now
                target["deprecated_by"] = str(user or "")
                target["deprecated_reason"] = "桌面端移除"
                retired += 1
                updated.append(copy.deepcopy(target))
            library_changed = 0
            known = {tag.casefold() for tag in self.data["library"]["tags"]}
            order = list(self.data["library"].get("category_order") or TAG_CATEGORIES)
            for tag in library_tags:
                if tag.casefold() in known:
                    continue
                category = str(library_categories.get(tag) or "").strip()
                if category and category not in order:
                    order.append(category)   # 桌面端带进来的新大类，一并登记
                self.data["library"]["tags"].append(tag)
                self.data["library"]["categories"][tag] = category if category in order else order[0]
                known.add(tag.casefold())
                library_changed += 1
            self.data["library"]["category_order"] = order
            if updated or library_changed:
                self.data["videos"].sort(key=lambda item: (not item["id"].isdigit(),
                                                           int(item["id"]) if item["id"].isdigit() else 0,
                                                           item["id"]))
            return {"changed": len(updated) + library_changed, "updated": updated,
                    "added": added, "retired": retired, "library_added": library_changed,
                    "detail": {"updated": len(updated), "added": added, "retired": retired}}

        return self._mutate(op, user=user, revision=revision, action="project_sync")

    # ------------------------------------------------------------------ 标签库写
    def _require_tag(self, name: str) -> str:
        label = str(name or "").strip()
        if not label:
            raise StoreError("请提供标签名称")
        if label not in self.data["library"]["tags"]:
            raise StoreError(f"标签不存在：{label}")
        return label

    def library_create(self, name: str, category: str = "", *, user: str = "",
                       revision: int | None = None) -> dict:
        label = validate_tag_name(name)
        category = str(category or "").strip()

        def op() -> dict:
            allowed = self._allowed_categories()
            target = category or (allowed[0] if allowed else "场景")
            if target not in allowed:
                raise StoreError(f"分类不存在：{target}（请先在标签库里新增大类）")
            if label.casefold() in {tag.casefold() for tag in self.data["library"]["tags"]}:
                raise StoreError("这个标签已经存在")
            self.data["library"]["tags"].append(label)
            self.data["library"]["categories"][label] = target
            return {"changed": 1, "library": self.library(), "affected": 0,
                    "detail": {"name": label, "category": target}}

        return self._mutate(op, user=user, revision=revision, action="library_create")

    def library_rename(self, name: str, new_name: str, *, user: str = "",
                       revision: int | None = None) -> dict:
        source = self._require_tag(name)
        target = validate_tag_name(new_name)
        if target == source:
            raise StoreError("新名称与原名相同")

        def op() -> dict:
            tags = self.data["library"]["tags"]
            if source not in tags:
                raise StoreError(f"标签不存在：{source}")
            if target.casefold() in {tag.casefold() for tag in tags}:
                raise StoreError("新名称已存在，请改用合并")
            tags[tags.index(source)] = target
            categories = self.data["library"]["categories"]
            categories[target] = categories.pop(source, "场景")
            updated = []
            for row in self.data["videos"]:
                if source not in row["tags"]:
                    continue
                row["tags"] = [target if tag == source else tag for tag in row["tags"]]
                updated.append(copy.deepcopy(row))
            return {"changed": 1, "library": self.library(), "affected": len(updated),
                    "updated": updated,
                    "detail": {"from": source, "to": target, "affected": len(updated)}}

        return self._mutate(op, user=user, revision=revision, action="library_rename")

    def library_set_category(self, name: str, category: str, *, user: str = "",
                             revision: int | None = None) -> dict:
        label = self._require_tag(name)
        category = str(category or "").strip()

        def op() -> dict:
            if category not in self._allowed_categories():
                raise StoreError(f"分类不存在：{category}（请先在标签库里新增大类）")
            if self.data["library"]["categories"].get(label) == category:
                return {"changed": 0, "library": self.library(), "affected": 0}
            self.data["library"]["categories"][label] = category
            return {"changed": 1, "library": self.library(), "affected": 0,
                    "detail": {"name": label, "category": category}}

        return self._mutate(op, user=user, revision=revision, action="library_set_category")

    def library_merge(self, source: str, target: str, *, user: str = "",
                      revision: int | None = None) -> dict:
        source_label = self._require_tag(source)
        target_label = self._require_tag(target)
        if source_label == target_label:
            raise StoreError("不能把标签合并到自己")

        def op() -> dict:
            tags = self.data["library"]["tags"]
            if source_label not in tags or target_label not in tags:
                raise StoreError("标签已被其他人删除，请刷新后重试")
            updated = []
            for row in self.data["videos"]:
                if source_label not in row["tags"]:
                    continue
                merged: list[str] = []
                for tag in row["tags"]:
                    label = target_label if tag == source_label else tag
                    if label not in merged:
                        merged.append(label)
                row["tags"] = merged
                updated.append(copy.deepcopy(row))
            tags = self.data["library"]["tags"]
            if source_label in tags:
                tags.remove(source_label)
            self.data["library"]["categories"].pop(source_label, None)
            return {"changed": max(1, len(updated)), "library": self.library(),
                    "affected": len(updated), "updated": updated,
                    "becomes_untagged": 0,
                    "detail": {"source": source_label, "target": target_label, "affected": len(updated)}}

        return self._mutate(op, user=user, revision=revision, action="library_merge")

    def library_delete(self, name: str, *, user: str = "", revision: int | None = None) -> dict:
        label = self._require_tag(name)

        def op() -> dict:
            tags = self.data["library"]["tags"]
            if label not in tags:
                raise StoreError(f"标签不存在：{label}")
            updated = []
            becomes_untagged = 0
            for row in self.data["videos"]:
                if label not in row["tags"]:
                    continue
                row["tags"] = [tag for tag in row["tags"] if tag != label]
                if not row["tags"]:
                    becomes_untagged += 1
                updated.append(copy.deepcopy(row))
            tags.remove(label)
            self.data["library"]["categories"].pop(label, None)
            return {"changed": max(1, len(updated)), "library": self.library(),
                    "affected": len(updated), "becomes_untagged": becomes_untagged,
                    "updated": updated,
                    "detail": {"name": label, "affected": len(updated),
                               "becomes_untagged": becomes_untagged}}

        return self._mutate(op, user=user, revision=revision, action="library_delete")

    # ------------------------------------------------------------------ 大类（分类）
    def category_create(self, name: str, *, user: str = "", revision: int | None = None) -> dict:
        """新增大类，例如「天气」「面料」。标签编辑器与筛选会立刻多出一栏。"""
        category = validate_tag_name(name)
        if len(category) > 20:
            raise StoreError("大类名称最多 20 个字")

        def op() -> dict:
            order = list(self.data["library"].get("category_order") or [])
            if category.casefold() in {item.casefold() for item in order}:
                raise StoreError("这个大类已经存在")
            order.append(category)
            self.data["library"]["category_order"] = order
            return {"changed": 1, "library": self.library(), "affected": 0,
                    "detail": {"category": category}}

        return self._mutate(op, user=user, revision=revision, action="category_create")

    def category_rename(self, name: str, new_name: str, *, user: str = "",
                        revision: int | None = None) -> dict:
        source = str(name or "").strip()
        target = validate_tag_name(new_name)
        if len(target) > 20:
            raise StoreError("大类名称最多 20 个字")

        def op() -> dict:
            order = list(self.data["library"].get("category_order") or [])
            if source not in order:
                raise StoreError(f"大类不存在：{source}")
            if target.casefold() in {item.casefold() for item in order}:
                raise StoreError("这个大类已经存在")
            order[order.index(source)] = target
            self.data["library"]["category_order"] = order
            categories = self.data["library"]["categories"]
            moved = 0
            for tag, category in list(categories.items()):
                if category == source:
                    categories[tag] = target
                    moved += 1
            return {"changed": 1, "library": self.library(), "affected": moved,
                    "detail": {"from": source, "to": target, "tags": moved}}

        return self._mutate(op, user=user, revision=revision, action="category_rename")

    def category_delete(self, name: str, *, user: str = "", revision: int | None = None) -> dict:
        """只允许删空大类；下面还有标签时要求先把标签移走或删掉。"""
        source = str(name or "").strip()

        def op() -> dict:
            order = list(self.data["library"].get("category_order") or [])
            if source not in order:
                raise StoreError(f"大类不存在：{source}")
            if len(order) <= 1:
                raise StoreError("至少要保留一个大类")
            used = [tag for tag, category in self.data["library"]["categories"].items()
                    if category == source]
            if used:
                raise StoreError(f"「{source}」下还有 {len(used)} 个标签（{used[0]}…），请先改分类或删除标签")
            order.remove(source)
            self.data["library"]["category_order"] = order
            return {"changed": 1, "library": self.library(), "affected": 0,
                    "detail": {"category": source}}

        return self._mutate(op, user=user, revision=revision, action="category_delete")

    # ------------------------------------------------------------------ 只读推演
    def impact_preview(self, action: str, params: dict | None = None) -> dict:
        """不写盘、不动 revision。给前端二次确认用。"""
        params = params or {}
        action = str(action or "").strip()
        with self._lock:
            rows = self.data["videos"]
            affected = 0
            becomes_untagged = 0
            samples: list[dict] = []
            if action in ("delete", "merge", "rename", "set_category"):
                label = str(params.get("name") or params.get("source") or "").strip()
                if label and label not in self.data["library"]["tags"]:
                    raise StoreError(f"标签不存在：{label}")
                if action in ("delete", "merge", "rename") and label:
                    for row in rows:
                        if label not in row["tags"]:
                            continue
                        affected += 1
                        if action == "delete" and len(row["tags"]) == 1:
                            becomes_untagged += 1
                        if len(samples) < 5:
                            samples.append({"id": row["id"], "name": row["name"]})
            elif action == "deprecate":
                for template_id in _clean_ids(params.get("ids")):
                    row = self._by_id.get(template_id)
                    if row is None or row["deprecated"]:
                        continue
                    affected += 1
                    if len(samples) < 5:
                        samples.append({"id": row["id"], "name": row["name"]})
            elif action in ("set_tags", "library_create"):
                affected = len(_clean_ids(params.get("ids"))) if params.get("ids") else 0
                samples = []
            else:
                raise StoreError("不支持的影响预览动作")
            return {"action": action, "affected": affected, "becomes_untagged": becomes_untagged,
                    "samples": samples, "revision": self.revision}

    def audit_tail(self, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit or 30), AUDIT_LIMIT))
        with self._lock:
            return [dict(entry) for entry in self.data.get("audit", [])[-limit:]]

    # ------------------------------------------------------------------ 版本快照
    def versions_dir(self) -> Path:
        return self.path.parent / VERSION_DIRNAME

    def _snapshot_payload(self, kind: str, action: str, user: str, detail: dict,
                          note: str = "") -> dict:
        """整份真源快照：视频库（含每条的标签与弃用态）+ 标签定义 + 项目信息。"""
        return {
            "schema": VERSION_SCHEMA,
            "kind": kind,
            "action": str(action or ""),
            "note": str(note or "")[:120],
            "revision": self.revision,
            "at": time.time(),
            "user": str(user or ""),
            "detail": detail or {},
            "library": self.library(),
            "project": copy.deepcopy(self.data.get("project") or {}),
            "personas": copy.deepcopy(self.data.get("personas") or []),
            "videos": copy.deepcopy(self.data.get("videos") or []),
        }

    def _write_version_locked(self, kind: str, action: str, user: str, detail: dict,
                              note: str = "") -> dict:
        payload = self._snapshot_payload(kind, action, user, detail, note)
        folder = self.versions_dir()
        folder.mkdir(parents=True, exist_ok=True)
        name = (f"v{payload['revision']:06d}-{int(payload['at'])}-{kind}-"
                f"{uuid.uuid4().hex[:4]}.json.gz")
        target = folder / name
        tmp = folder / (name + ".tmp")
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with gzip.open(tmp, "wb", compresslevel=6) as handle:
            handle.write(raw)
        os.replace(tmp, target)

        # 视频行是整行快照，评分（rating/rating_at/rating_by）随之入库；
        # 这里额外把“该版本带多少条评分”写进 meta，版本列表不必解压快照就能看出评分覆盖度
        rated = sum(1 for row in payload["videos"] if int(row.get("rating") or 0) > 0)
        meta = {
            "name": name, "kind": kind, "action": payload["action"], "note": payload["note"],
            "revision": payload["revision"], "at": payload["at"], "user": payload["user"],
            "count": len(payload["videos"]), "rated": rated, "bytes": target.stat().st_size,
        }
        meta_path = folder / (name + ".meta.json")
        meta_tmp = folder / (name + ".meta.json.tmp")
        meta_tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(meta_tmp, meta_path)
        self._prune_versions_locked()
        return meta

    def _prune_versions_locked(self) -> None:
        folder = self.versions_dir()
        if not folder.is_dir():
            return
        entries: list[tuple[float, dict, Path]] = []
        for meta_path in folder.glob("*.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            entries.append((float(meta.get("at") or 0), meta, meta_path))
        for kind, keep in (("auto", AUTO_KEEP), ("manual", PINNED_KEEP)):
            group = sorted((item for item in entries if item[1].get("kind") == kind),
                           key=lambda item: item[0])
            for _at, meta, meta_path in group[:-keep]:
                name = str(meta.get("name") or "")
                if name:
                    (folder / name).unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)

    def list_versions(self, limit: int = 100) -> list[dict]:
        """只读 meta，不解析快照正文（快照是 gzip 的整库数据）。"""
        limit = max(1, min(int(limit or 100), 500))
        with self._lock:
            folder = self.versions_dir()
            if not folder.is_dir():
                return []
            items: list[dict] = []
            for meta_path in folder.glob("*.meta.json"):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(meta, dict) and meta.get("name"):
                    items.append(meta)
        items.sort(key=lambda item: float(item.get("at") or 0), reverse=True)
        return items[:limit]

    def read_version(self, name: str) -> dict:
        raw_name = str(name or "").strip()
        if not VERSION_NAME.match(raw_name):
            raise StoreError("版本文件名无效")
        path = self.versions_dir() / raw_name
        if not path.is_file():
            raise NotFound("找不到该版本")
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreUnavailable(f"版本文件损坏：{raw_name}（{exc}）") from None
        if not isinstance(payload, dict):
            raise StoreUnavailable(f"版本文件格式错误：{raw_name}")
        return payload

    def create_version(self, note: str = "", *, user: str = "") -> dict:
        """手动打一个版本（长期保留，不参与自动版本的 50 份淘汰）。"""
        with self._lock, _FileLock(self.path):
            self._reload_locked()
            return self._write_version_locked(
                "manual", "manual", user or self.updated_by,
                {"note": str(note or "")[:120]}, note=str(note or ""))

    def restore_version(self, name: str, *, user: str = "",
                        revision: int | None = None) -> dict:
        """把整份真源回滚到某个版本：视频库条目、每条标签、弃用态、标签定义一起还原。

        回滚前会自动留一份 manual 备份（note=回滚前备份），所以这次回滚本身也能撤回。
        整库回滚不可增量合并，必须带 revision：否则两个人同时回滚会互相覆盖而不报错。
        """
        if revision is None:
            raise StoreError("回滚整库必须带 revision：请先刷新拿到最新版本号再回滚")
        snapshot = self.read_version(name)
        raw_videos = snapshot.get("videos")
        if not isinstance(raw_videos, list) or not raw_videos:
            raise StoreError("该版本里没有视频数据，无法回滚")
        videos: list[dict] = []
        seen: set[str] = set()
        for item in raw_videos:
            row = _normalize_video(item)
            if row["id"] in seen:
                raise StoreError(f"版本数据里模板ID重复：{row['id']}")
            seen.add(row["id"])
            videos.append(row)
        library_raw = snapshot.get("library") if isinstance(snapshot.get("library"), dict) else {}
        target_tags = _clean_tags(library_raw.get("tags"))
        target_order: list[str] = []
        for value in library_raw.get("category_order") or []:
            name = str(value or "").strip()
            if name and name not in target_order:
                target_order.append(name)
        raw_categories = library_raw.get("categories") or {}
        for value in raw_categories.values():
            name = str(value or "").strip()
            if name and name not in target_order:
                target_order.append(name)
        if not target_order:
            target_order = list(TAG_CATEGORIES)
        target_categories = normalize_tag_categories(target_tags, raw_categories, allowed=target_order)
        snapshot_personas = snapshot.get("personas")
        # schema 3 的老版本没有人物表：保留当前人物，只回滚视频/标签（别把 B/C 库弄丢）
        target_personas = (_normalize_personas(snapshot_personas)
                           if isinstance(snapshot_personas, list) and snapshot_personas else None)

        def op() -> dict:
            # 先备份当前状态（与回滚同一次持锁，避免中间被别的进程插队）
            backup = self._write_version_locked(
                "manual", "before_restore", user or self.updated_by,
                {"restore_to": name}, note=f"回滚前备份（{name}）")
            current_ids = {row["id"] for row in self.data.get("videos") or []}
            target_ids = {row["id"] for row in videos}
            self.data["library"] = {"version": 2, "tags": target_tags,
                                    "categories": target_categories,
                                    "category_order": target_order}
            self.data["videos"] = videos
            if target_personas is not None:
                self.data["personas"] = copy.deepcopy(target_personas)
                known_personas = {item["id"] for item in target_personas}
                fallback = next((item["id"] for item in target_personas if item["active"]),
                                target_personas[0]["id"])
                for row in self.data["videos"]:
                    if row.get("persona") not in known_personas:
                        row["persona"] = fallback
            if isinstance(snapshot.get("project"), dict) and snapshot["project"]:
                self.data["project"] = copy.deepcopy(snapshot["project"])
            # 人物表与默认库对齐：默认库必须存在且启用，否则回落到第一个启用的人物
            project = self.data.setdefault("project", {})
            personas_now = self.data.get("personas") or []
            known_now = {item["id"] for item in personas_now}
            if _clean_persona_id(project.get("default_persona")) not in known_now:
                active = [item["id"] for item in personas_now if item["active"]]
                project["default_persona"] = (active or list(known_now) or ["A"])[0]
            return {
                "changed": max(1, len(videos)),
                "updated": [],
                "restored": len(videos),
                # 当前有、目标版本没有 → 回滚后会从清单消失（数据仍在备份版里）
                "added_since": len(current_ids - target_ids),
                # 目标版本有、当前没有 → 回滚后重新出现
                "removed_since": len(target_ids - current_ids),
                "backup": backup.get("name", ""),
                "detail": {"restore_to": name, "restored": len(videos)},
            }

        result = self._mutate(op, user=user, revision=revision, action="restore_version")
        return {**result, "version": name}

    # ------------------------------------------------------------------ 迁移 / 交接
    def import_from_xlsx(self, source: str | Path, *, dry_run: bool = False,
                         user: str = "import", allow_empty: bool = False) -> dict:
        """把标签 xlsx 合并进真源：清单里有的按模板ID 更新，清单里没有的原样保留。

        以前是整份替换：CLI 导入期间网页上传的视频、别人刚打的标会被静默覆盖，
        传一份空清单就能清库。现在只做并集，想真清空必须显式删行/走弃用。
        """
        try:
            project = load_xlsx(source)
        except CatalogError as exc:
            raise StoreError(str(exc)) from None
        videos: list[dict] = []
        seen: set[str] = set()
        duplicate_ids = 0
        deprecated = 0
        untagged = 0
        no_fingerprint = 0
        no_size = 0
        for video in project.get("videos") or []:
            row = _normalize_video(video)
            if row["id"] in seen:
                duplicate_ids += 1
                continue
            seen.add(row["id"])
            if row["deprecated"]:
                deprecated += 1
            if not row["tags"]:
                untagged += 1
            if not row["fingerprint"]:
                no_fingerprint += 1
            if not row["size_mb"]:
                no_size += 1
            videos.append(row)
        videos.sort(key=lambda item: (not item["id"].isdigit(),
                                      int(item["id"]) if item["id"].isdigit() else 0, item["id"]))
        report = {
            "source": str(source), "rows": len(videos), "deprecated": deprecated,
            "untagged": untagged, "no_fingerprint": no_fingerprint, "no_size": no_size,
            "tags": len(project.get("tags") or []),
            "duplicate_ids": duplicate_ids,
        }
        self._check_import(report, allow_empty=allow_empty)
        if dry_run:
            return {**report, "dry_run": True, "written": False, "revision": self.revision}

        def op() -> dict:
            existing = {row["id"]: row for row in self.data["videos"]}
            merged: list[dict] = []
            added = updated = unchanged = 0
            for row in videos:
                old = existing.get(row["id"])
                if old is None:
                    added += 1
                    merged.append(row)
                    continue
                keep = copy.deepcopy(old)
                for key, value in row.items():
                    if key == "persona":
                        continue  # 人物归属只在网页管：xlsx 没有这一列，导入不许把 B/C 库挪回 A
                    if key in ("uploaded_at", "touched_at"):
                        continue  # 时间戳只在清单明确给出时覆盖，避免导入把上传时间抹成 0
                    if value in ("", None, 0, 0.0) and keep.get(key) not in ("", None, 0, 0.0):
                        continue  # 清单里空着的列不覆盖已有信息
                    keep[key] = value
                for key in ("uploaded_at", "touched_at"):
                    if row.get(key):
                        keep[key] = row[key]
                if keep == old:
                    unchanged += 1
                    merged.append(old)
                else:
                    updated += 1
                    merged.append(keep)
            listed = {row["id"] for row in videos}
            kept_rows = [row for tid, row in existing.items() if tid not in listed]
            merged.extend(kept_rows)
            merged.sort(key=lambda item: (not item["id"].isdigit(),
                                          int(item["id"]) if item["id"].isdigit() else 0, item["id"]))

            old_library = self.data["library"]
            old_tags = [str(tag) for tag in (old_library.get("tags") or [])]
            project_tags = _clean_tags(project.get("tags"))
            tags = list(old_tags)
            for tag in project_tags:
                if tag not in tags:
                    tags.append(tag)
            order = [str(name) for name in (old_library.get("category_order") or []) if str(name)]
            for name in list(TAG_CATEGORIES) + [str(value).strip() for value in
                                                (project.get("tag_categories") or {}).values()]:
                if name and name not in order:
                    order.append(name)
            project_categories = {str(key): str(value).strip()
                                  for key, value in (project.get("tag_categories") or {}).items()
                                  if str(value or "").strip()}
            categories = dict(old_library.get("categories") or {})
            categories.update(normalize_tag_categories(tags, project_categories, allowed=order))
            self.data["library"] = {"version": 2, "tags": tags, "categories": categories,
                                    "category_order": order}

            old_project = self.data["project"]
            new_project = dict(old_project)
            for key in ("project_id", "source_root"):
                value = str(project.get(key) or "")
                if value:
                    new_project[key] = value
            roots = [str(value) for value in (project.get("roots") or []) if str(value)]
            if roots:
                new_project["roots"] = roots
            try:
                imported_next = int(project.get("next_id") or 0)
            except (TypeError, ValueError):
                imported_next = 0
            highest = max((int(item["id"]) for item in merged if item["id"].isdigit()), default=0) + 1
            new_project["next_id"] = max(int(old_project.get("next_id") or 1), imported_next, highest)
            self.data["project"] = new_project
            self.data["videos"] = merged
            self.data["migrated_from"] = {
                "kind": "xlsx", "path": str(source), "imported_at": time.time(),
                "rows": len(videos), "deprecated": deprecated, "untagged": untagged,
            }
            library_changed = (
                tags != old_tags
                or categories != dict(old_library.get("categories") or {})
                or order != [str(name) for name in (old_library.get("category_order") or [])]
                or new_project != old_project)
            changed = 1 if (added or updated or library_changed) else 0
            return {"changed": changed,
                    "detail": {"source": str(source), "rows": len(videos), "added": added,
                               "updated": updated, "kept": len(kept_rows)},
                    "affected": added + updated, "added": added, "updated": updated,
                    "kept": len(kept_rows), "unchanged": unchanged}

        result = self._mutate(op, user=user, revision=None, action="import_xlsx")
        return {**report, "dry_run": False, "written": bool(result.get("changed")), **result}

    @staticmethod
    def _check_import(report: dict, *, allow_empty: bool = False) -> None:
        if report["rows"] <= 0 and not allow_empty:
            raise StoreError("标签清单里没有任何视频行；确认要导入空清单请显式传 allow_empty=True")
        if report["duplicate_ids"]:
            raise StoreError(f"清单中有 {report['duplicate_ids']} 个重复模板ID，请先修正清单")

    def export_to_xlsx(self, destination: str | Path) -> Path:
        return save_xlsx(self.to_project(), destination)

    def to_project(self) -> dict:
        """转成打标器现有的 project 结构（桌面端直接复用，不用改 UI 数据结构）。"""
        with self._lock:
            library = self.library()
            project = copy.deepcopy(self.data["project"])
            videos = copy.deepcopy(self.data["videos"])
        project["tags"] = library["tags"]
        project["tag_categories"] = library["categories"]
        project["category_order"] = library.get("category_order") or list(TAG_CATEGORIES)
        project["videos"] = videos
        project["personas"] = copy.deepcopy(self.data.get("personas") or [])
        project.setdefault("roots", sorted({row["source_dir"] for row in videos if row["source_dir"]}))
        return project

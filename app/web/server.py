#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机局域网 Web 服务：浏览器仅访问本机，生成与 COS 由主机发起。"""
from __future__ import annotations

import base64
import csv
import html
import io
import json
import mimetypes
import os
import sys
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from http.cookies import SimpleCookie

from app import config as appconfig
from app import depurple
from app import traffic
from app.imggen import ImageGenError, ImageGenManager
from app.videogen import UPLOAD_IMAGE_CAP, VideoGenError, VideoGenManager
from app.videogen.models import MODEL_CHOICES as VIDEO_MODEL_CHOICES
from app.media import MediaError, validate_image
from app.mirror import start_mirror
from app.prompts import (MAX_PROMPT_CHARS, MAX_PROMPT_TITLE, MAX_PROMPTS, Prompt,
                         PromptLibrary, PromptLibraryError, clean_prompt_fields,
                         next_prompt_id, save_library)
from app.runtime import build_storages
from app.wan_api import MAX_IMAGES, configure_globals, global_limits, resolve_video_model
from app.web.auth import LoginLimiter, SessionSigner, make_password, verify_password
from app.web.archive_zip import ArchiveZipError, ArchiveZipManager
from app.web.audio_refs import AudioRefError, AudioRefStore
from app.web.batch_zip import BatchZipError, BatchZipManager
from app.web.batches import (PRODUCE_CHOICES, PRODUCE_MIN, TASK_CATEGORIES,
                             BatchError, BatchManager)
from app.web.jobs import (MAX_IMAGE_SLOTS, UNCATEGORIZED, JobManager, _redact, image_slots,
                          retry_blocked_download_failed)
from app.web.paths import relocate
from app.web.settings import WebSettings, load_settings
from app.web.style_board import StyleBoard
from app.web.templates import TemplateCatalog, TemplateError
from app.web import WEB_VERSION

MAX_BODY = 32 * 1024 * 1024
USERNAME_RE = re.compile(r"^[\w.-]{2,32}$", re.UNICODE)
# 单 IP 的登录失败上限（账号桶更严，这里只防「换用户名」绕开）。
# 给到 30 是因为办公室/家庭通常是同一个出口 IP，别让几个人打错密码就锁死全屋。
LOGIN_IP_LIMIT = 30
# 同时在跑的登录校验数：未知账号每次要走 310,000 轮 PBKDF2（约 0.1s CPU）。
_LOGIN_SLOTS = threading.BoundedSemaphore(4)
# PS 助手去紫：4MP 约 2–3 秒；峰值内存约「像素数 × 100 字节」（24MP ≈ 2.4GB）。不设像素上限，
# 内存不够时返回 500 并提示缩图。numpy 重运算期间基本占着 GIL，串行比并发更安全
# （并发只会把内存翻几倍），等待的请求在线程里排队即可。
_PS_LOCK = threading.Lock()
# 单进程的连接上限：每个连接一条线程，超出直接拒绝，避免几十条半开连接把线程吃光。
MAX_CONNECTIONS = 64


class LengthRequired(ValueError):
    """请求体长度未知（chunked 等）：回 411 而不是猜一个长度去读。"""


def _remove_quiet(path: Path) -> None:
    """删临时文件；失败只当没删（tmp 目录不是权威数据）。"""
    try:
        path.unlink()
    except OSError:
        pass


def _ps_path(data_dir: Path, upload_id: str, strength: int) -> Path:
    """去紫结果落盘位置：每个 (upload_id, strength) 一份 PNG，旁边是同名 .json 侧车。

    路径完全由「原图 id + 强度」派生，不需要结果登记表；侧车让重复点同一强度秒回。
    """
    return data_dir / "ps" / f"{upload_id}_s{strength}.png"


def _ps_out_name(original: str, strength: int) -> str:
    """下载文件名：原图名（去扩展名）+ 去紫 + 强度。"""
    stem = Path(str(original or "image")).stem or "image"
    return f"{stem}_去紫_s{strength}.png"


def temp_zip_path(data_dir: Path, tag: str) -> Path:
    """每次请求一个唯一的 zip 路径。

    以前用固定的 `<job_id>.zip`：同一任务并发下载会在同一路径上互相 truncate，
    客户端拿到 CRC 错误或半截包；`tmp/` 下的文件也从没人清理。
    """
    folder = Path(data_dir) / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{tag}-{uuid.uuid4().hex[:10]}.zip"


def _local_hosts() -> set[str]:
    hosts = {"localhost", "127.0.0.1", "::1", socket.gethostname().lower()}
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None):
            hosts.add(str(item[4][0]).split("%", 1)[0].lower())
    except OSError:
        pass
    try:
        import subprocess
        out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=3,
                             errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # 只取「IPv4 地址」那一行：直接把整段 ipconfig 里的四段数字都抓进来，
        # 会把子网掩码（255.255.240.0）、0.0.0.0、广播地址一起当成“可访问地址”打印出去。
        hosts.update(re.findall(r"IPv4[^:]*:\s*((?:\d{1,3}\.){3}\d{1,3})", out.stdout))
    except Exception:
        pass
    hosts.update(("0.0.0.0", "::"))
    return {h.lower() for h in hosts}


def _prompts_from_library(lib: PromptLibrary) -> dict[str, dict]:
    """把库里的模板整理成网页可用映射；p01（服装定妆）不是视频提示词，不展示。"""
    return {p.id: {"title": p.title, "body": p.body} for p in lib.prompts
            if p.id != "p01" and p.title.strip() != "服装定妆"}


def _load_prompts() -> dict[str, dict]:
    """网页可用的提示词模板：只取提示词库里沉淀好的那几份。

    不再内置「标准换装」兜底项（2026-10-31 按要求下线）：它和库里的
    「换装无字幕」内容重叠，却因为排在最前被默认选中，容易误用。
    库读不到时返回空字典，由调用方提示「提示词库未加载」，不再塞占位文案。
    """
    try:
        return _prompts_from_library(PromptLibrary.load())
    except Exception:
        return {}


class PromptAdminError(Exception):
    """管理页维护提示词库时的业务错误（带 HTTP 状态码）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _persona_state(app) -> dict:
    """人物库切换器的服务端口径。

    - personas：启用 + 停用都下发，前端置灰停用项（管理员要能看到并恢复）；
    - persona_counts：**候选集**口径（candidates/ready），跟 /api/templates 的 items 对齐；
    - 真源没接（store 不可用）时回落成「只有 A 的旧行为」，前端不必特判。
    """
    store = getattr(app, "tag_store", None)
    try:
        counts = app.catalog.counts_by_persona()
    except Exception:  # noqa: BLE001 - 索引没建好时也别让 bootstrap 500
        counts = {}
    if store is None:
        personas = [{"id": "A", "name": "秦磊", "order": 1, "active": True}]
        default = "A"
    else:
        personas = store.personas()
        default = store.default_persona
    for persona in personas:
        bucket = counts.setdefault(str(persona["id"]), {"candidates": 0, "ready": 0})
        persona["candidates"] = int(bucket.get("candidates") or 0)
        persona["ready"] = int(bucket.get("ready") or 0)
    return {"personas": personas, "default_persona": default,
            "persona_counts": counts, "persona_enabled": store is not None}


def _persona_id(value) -> str:
    """请求里的人物 ID：只接受单个大写字母（A/B/…），空 = 跟随默认库。"""
    text = str(value or "").strip().upper()
    return text if len(text) == 1 and "A" <= text <= "Z" else ""


def _default_persona(app) -> str:
    """没带人物时落到真源里的默认库（老前端 / 老脚本零改动，默认 A）。"""
    store = getattr(app, "store", None)
    return str(getattr(store, "default_persona", "") or "A")


class WebApplication:
    def __init__(self, settings: WebSettings):
        self.settings = settings
        # 单 Key，单份额度：进程级单例只在这里定一次，多个 job 并行不叠加。
        configure_globals(query_rpm=settings.config.get("WAN_QUERY_RPM"),
                          query_rps=settings.config.get("WAN_QUERY_RPS"),
                          max_inflight=settings.config.get("WAN_MAX_INFLIGHT"),
                          small_inflight=settings.small_lane_inflight)
        # 说明：两项都来自 config.json 的 wan.query_rpm / wan.max_inflight；
        # 留空则退回代码兜底（250 RPM / 50 在飞）。
        self.prompts = _load_prompts()
        # 标签真源（web-data/template_tags.json）与候选集：
        # `_template_store` 是 COS 存储对象，这里的是 `tag_store`，两者别混。
        self.tag_store = getattr(settings, "tag_store", None)
        self.manifest_items = list(getattr(settings, "manifest_items", []) or [])
        self.manifest_overlay = [dict(item) for item in (getattr(settings, "manifest_overlay", []) or [])]
        self.overlay_lock = threading.Lock()
        self.manifest_warning = str(getattr(settings, "manifest_warning", "") or "")
        self.manifest_pulled_at = float(getattr(settings, "manifest_pulled_at", 0) or time.time())
        # 云端索引的本机副本：拉取成功落一份，拉取失败时用它兜底。
        # 没有它，启动时一次 15 秒超时就会让内存里的清单变空，而模板的 url/key 只来自清单，
        # 于是整站 1113 条模板全部变成「未上传」，且不重启永远不恢复（2026-11-16 事故）。
        self.manifest_cache_path = settings.data_dir / "manifest-cache.json"
        self.manifest_cache_at = 0.0
        self._manifest_retry_lock = threading.Lock()
        self._manifest_retry_at = 0.0
        manifest_from_cache = False
        if not self.manifest_items:
            cached, cached_at = self._read_manifest_cache()
            if cached:
                self.manifest_items = cached
                self.manifest_cache_at = cached_at
                self.manifest_warning = self._cache_note(self.manifest_warning, cached_at)
                manifest_from_cache = True
        self.catalog_lock = threading.RLock()
        if self.tag_store is not None:
            # 真源模式：必须重新 attach 一次，才能拿到被排除在候选集之外的
            # 弃用行（retired_by_id）与未打标行（untagged_by_id）——标签页要展示它们。
            self.catalog = TemplateCatalog(self._merged_manifest(self.manifest_items))
            self.catalog.attach_tag_store(self.tag_store)
        else:
            # 缓存兜底时 settings.templates 是「拉取失败」那一版的空结果，必须用缓存重建；
            # 若它非空（xlsx 回滚通道），说明标签另有来源，仍按 settings.templates 走。
            self.catalog = TemplateCatalog(self._merged_manifest(self.manifest_items)
                                           if manifest_from_cache and not settings.templates
                                           else settings.templates)
        self.catalog.tag_workbook_info = (settings.tag_workbook_info
                                          or self.catalog.tag_workbook_info or {})
        if self.manifest_warning:
            self.catalog.tag_workbook_info = {**self.catalog.tag_workbook_info,
                                              "manifest_warning": self.manifest_warning}
        self.signer = SessionSigner(settings.web["session_secret"], settings.web.get("session_hours", 12))
        self.limiter = LoginLimiter()
        self.jobs = JobManager(settings, {key: value["body"] for key, value in self.prompts.items()})
        # 管理页维护提示词库：读改写整段串行；jobs.prompts 与 self.prompts 必须一起换。
        self._prompt_lock = threading.RLock()
        self.started_at = time.time()
        self.uploads_dir = settings.data_dir / "uploads"
        self.upload_meta = self.uploads_dir / "meta"
        self.upload_meta.mkdir(parents=True, exist_ok=True)
        # COS 流量观测（只记账，不改变任何行为）：先把一周的真实去向量出来，
        # 再决定要不要做预览缓存。账本落在 <data_dir>/traffic/YYYY-MM-DD.jsonl。
        traffic.configure(settings.data_dir / "traffic")
        self._template_store = None
        self._template_store_lock = threading.Lock()
        self._output_store = None
        self._output_store_lock = threading.Lock()
        # web.json 只有一个文件：并发写要串行，否则 tmp 会被互相截断；
        # 用 RLock 是因为「改内存 → 落盘」整段持锁时，persist_web 内部还会再进一次。
        self._web_lock = threading.RLock()
        # 批次管理器复用 JobManager.lock；catalog 用回调取，热重载后无需重建。
        self.batches = BatchManager(settings, self.jobs, lambda: self.catalog, self.resolve_upload)
        # 款号定妆图对照表：只读汇总批次（款号 / 提示词 / 定妆图 + 细节图）。默认读本实例
        # 数据根；设计区用 web.json 的 style_board_data_root 指向运行区生产 web-data。
        self.style_board = StyleBoard(settings.style_board_root or settings.data_dir,
                                      settings.data_dir)
        self.style_board_warning = settings.style_board_error
        # 生图 tab（老张 API）：任务落 web-data/imagegen/，与视频任务队列完全独立，
        # 互不抢在飞名额；配置来自 server/imagegen.json（缺失时该 tab 显示「未配置」）。
        self.imagegen = ImageGenManager(settings)
        # 「云端归档 → 打包下载 ZIP」：后台线程逐条从成品桶拉流写 zip，前端轮询进度。
        self.archive_zip = ArchiveZipManager(settings.data_dir)
        # 「批次整批下载 ZIP」：同一套「建任务 + 后台打包 + 轮询进度」，但读的是本机成片。
        self.batch_zip = BatchZipManager(settings.data_dir)
        # 参考音源库（管理页上传、小批量 / 自由视频选择）：音频本体进 COS 成品桶，
        # 清单落 <data_dir>/audio_refs.json；COS 关掉时上传/选择直接不可用。
        self.audio_refs = AudioRefStore(settings.data_dir, self.output_store)
        # 自由视频 tab（通用 wan3.0 生产）：独立的落盘目录与队列，不读模板清单、
        # 不占 job 槽位；参考素材（视频/音频）需要 COS，图片可走 Base64。
        # 参考音频从音源库挑（2026-12-11），所以先把 audio_refs 建好再注入。
        self.videogen = VideoGenManager(settings, audio_refs=self.audio_refs)

    def resolve_upload(self, upload_id: str, owner: str) -> dict | None:
        """按 upload_id 取上传元数据；归属不符或文件已丢失返回 None。"""
        if not re.fullmatch(r"[a-f0-9]{32}", str(upload_id or "")):
            return None
        try:
            meta = json.loads((self.upload_meta / f"{upload_id}.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(meta, dict) or meta.get("owner") != owner:
            return None
        # 历史 meta 存的是上传那一刻的绝对路径；换代码文件夹后按当前数据根重锚。
        # 回写修正后的 path，让下游拿 meta["path"] 的地方（建任务 / 建批次）自动用新路径。
        path = relocate(meta.get("path"), self.settings.data_dir)
        if not path.is_file():
            return None
        meta = dict(meta)
        meta["path"] = str(path)
        return meta

    # ---------------------------------------------------------- 提示词模板库（管理页）
    def _apply_prompts(self, lib: PromptLibrary) -> None:
        """把库内容同时灌进 self.prompts 与 jobs.prompts（建任务校验读后者）。"""
        prompts = _prompts_from_library(lib)
        with self._prompt_lock:
            self.prompts = prompts
            self.jobs.set_prompts({key: value["body"] for key, value in prompts.items()})

    def admin_prompts(self) -> dict:
        lib = PromptLibrary.load()
        rows = [{"id": p.id, "title": p.title, "body": p.body, "chars": p.chars,
                 "selectable": p.id != "p01" and p.title.strip() != "服装定妆"}
                for p in lib.prompts]
        return {"prompts": rows, "issues": list(lib.issues), "path": str(lib.path or ""),
                "max_chars": MAX_PROMPT_CHARS, "max_title": MAX_PROMPT_TITLE}

    def save_admin_prompt(self, prompt_id: str | None, data: dict) -> dict:
        """新增（prompt_id 为空）或修改一条模板，落盘后热更新到建任务链路。"""
        title, body = clean_prompt_fields(data.get("title"), data.get("body"))
        with self._prompt_lock:
            lib = PromptLibrary.load()
            prompts = list(lib.prompts)
            if prompt_id:
                index = next((i for i, p in enumerate(prompts) if p.id == prompt_id), -1)
                if index < 0:
                    raise PromptAdminError("找不到这个提示词模板，请刷新后重试。", 404)
                prompt = Prompt(id=prompt_id, title=title, body=body)
            else:
                if len(prompts) >= MAX_PROMPTS:
                    raise PromptAdminError(f"模板最多 {MAX_PROMPTS} 个，请先整理旧模板。", 409)
                prompt = Prompt(id=next_prompt_id(prompts), title=title, body=body)
            # 同名模板会让下拉框无法区分，直接拒绝（自己改自己不算重复）。
            if any(p.id != prompt.id and p.title == title for p in prompts):
                raise PromptAdminError("已有同名模板，请换一个名称。", 409)
            if prompt_id:
                prompts[index] = prompt
            else:
                prompts.append(prompt)
            try:
                save_library(prompts, lib.path)
            except OSError as exc:
                raise PromptAdminError(f"提示词库写入失败：{exc}", 503) from None
            self._apply_prompts(PromptLibrary.load(lib.path))
        return {"prompt": prompt.to_dict()}

    def user_for_token(self, token: str) -> dict | None:
        return self.signer.verify(token, self.settings.users)

    def quota_of(self, user: dict) -> int:
        """账户生成数量上限（条）：0 或缺省 = 不限。管理端可按账户修改。"""
        info = self.settings.users.get(str((user or {}).get("username") or "")) or {}
        try:
            return max(0, int(info.get("quota") or 0))
        except (TypeError, ValueError):
            return 0

    def quota_check(self, user: dict, count: int) -> str:
        """提交 count 条是否会超出账户额度。返回错误文案，空串 = 通过。"""
        quota = self.quota_of(user)
        if quota <= 0:
            return ""
        used = self.jobs.videos_used(str((user or {}).get("username") or ""))
        if used + count > quota:
            return (f"生成数量已达上限：该账户已用 {used} 条 / 上限 {quota} 条，"
                    f"本次 {count} 条会超出额度；请联系管理员调整。")
        return ""

    def persist_web(self) -> None:
        """落盘 web.json。

        临时文件名必须唯一：以前所有线程共用一个 `web.json.tmp`，两个管理员同时改
        账号时会互相截断——A 刚 replace 走 tmp，B 的 replace 就抛 FileNotFoundError；
        更糟的是交错内容被发布出去，下次启动 load_settings() 失败，
        全部账号与会话密钥一起丢。
        """
        path = self.settings.web_file
        with self._web_lock:
            tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(json.dumps(self.settings.web, ensure_ascii=False, indent=2),
                               encoding="utf-8")
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

    def template_store(self):
        with self._template_store_lock:
            if self._template_store is None:
                template_store, _ = build_storages(self.settings.config)
                self._template_store = template_store
            return self._template_store

    def output_store(self):
        """成品桶（管理端云端检索/签名用）；COS 关闭时返回 None。"""
        with self._output_store_lock:
            if self._output_store is None:
                _, output_store = build_storages(self.settings.config)
                self._output_store = output_store
            return self._output_store

    def _pull_manifest(self) -> tuple[list[dict], str]:
        """拉云端模板索引；成功顺手落本机缓存，失败只降级不抛（标签筛选不依赖它）。"""
        from app.core import load_manifest
        manifest = str(self.settings.config.get("MANIFEST") or "")
        if not manifest:
            return [], ""
        try:
            items = load_manifest(manifest)
        except Exception as exc:  # noqa: BLE001 - 云端不可用时降级为"只按本地清单筛选"
            return [], f"云端模板索引不可用（{exc}），本次仅按本地生产清单筛选"
        if items:
            self._write_manifest_cache(items)
        return items, ""

    # ------------------------------------------------------------ 云端索引缓存 / 重试
    def _read_manifest_cache(self) -> tuple[list[dict], float]:
        """读本机索引副本，返回 (items, 落盘时间)。只读不写，坏了就当没有。

        缓存的 `url` 是当时签发的临时地址，过期后会 403；有 `key` 的条目一律丢掉 url，
        由预览/生产链路用当前密钥现签，避免"缓存兜底成功、预览却全 403"。
        """
        try:
            raw = json.loads(self.manifest_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [], 0.0
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return [], 0.0
        cleaned: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            if entry.get("key"):
                entry.pop("url", None)
            if entry.get("key") or entry.get("url"):
                cleaned.append(entry)
        return cleaned, float(raw.get("pulled_at") or 0.0)

    def _write_manifest_cache(self, items: list[dict]) -> None:
        """原子落一份索引副本；写失败不影响主流程（缓存只是兜底）。"""
        payload = {"pulled_at": time.time(), "count": len(items), "items": items}
        tmp = self.manifest_cache_path.with_name(self.manifest_cache_path.name + ".tmp")
        try:
            self.manifest_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.manifest_cache_path)
        except (OSError, TypeError, ValueError):
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        self.manifest_cache_at = payload["pulled_at"]

    @staticmethod
    def _cache_note(warning: str, cached_at: float) -> str:
        """把"正在用本机缓存"写进提示，前端横幅能如实告诉用户发生了什么。"""
        stamp = time.strftime("%m-%d %H:%M", time.localtime(cached_at)) if cached_at else "未知时间"
        note = f"云端模板索引拉取失败，正在使用本机缓存（{stamp} 的快照）"
        return f"{warning}；{note}" if warning else note

    def retry_manifest_async(self) -> None:
        """索引为空时的一次性后台重试：不阻塞请求，也不跟其它请求抢着拉。

        60 秒内只试一次；抢不到锁说明已有线程在拉。
        """
        if self.manifest_items or not str(self.settings.config.get("MANIFEST") or ""):
            return
        now = time.time()
        if now - self._manifest_retry_at < 60.0:
            return
        if not self._manifest_retry_lock.acquire(blocking=False):
            return
        self._manifest_retry_at = now
        threading.Thread(target=self._retry_manifest, name="manifest-retry", daemon=True).start()

    def _retry_manifest(self) -> None:
        try:
            items, warning = self._pull_manifest()
            if not items:
                self.manifest_warning = warning or self.manifest_warning
                return
            with self.catalog_lock:
                self.manifest_items, self.manifest_warning = items, ""
                self.manifest_pulled_at = time.time()
                self.rebuild_catalog()
            self._manifest_log(f"云端模板索引重试成功：{len(items)} 条，模板已恢复可生成")
        except Exception as exc:  # noqa: BLE001 - 后台线程不许把异常抛给解释器
            self._manifest_log(f"云端模板索引重试失败：{exc}")
        finally:
            self._manifest_retry_lock.release()

    def _manifest_log(self, message: str) -> None:
        """写一行运维日志（与访问日志同一个文件，便于事后对时间线）。"""
        try:
            log_dir = self.settings.data_dir / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with (log_dir / f"server-{time.strftime('%Y%m%d')}.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        except OSError:
            pass

    def _merged_manifest(self, items: list[dict]) -> list[dict]:
        """云端 manifest + 本地上传 overlay：网页上传的视频凭 overlay 才能 join 出地址。"""
        if not self.manifest_overlay:
            return items
        seen = {str(item.get("key") or "") or str(item.get("url") or "") for item in items}
        merged = list(items)
        for entry in self.manifest_overlay:
            marker = str(entry.get("key") or "") or str(entry.get("url") or "")
            if marker and marker in seen:
                continue
            merged.append(dict(entry))
            if marker:
                seen.add(marker)
        return merged

    def rebuild_catalog(self, *, reload_manifest: bool = False) -> dict:
        """重建内存候选集；默认复用缓存的 manifest（改标签不必去拉 COS，<50 ms）。"""
        with self.catalog_lock:
            items, warning = self.manifest_items, self.manifest_warning
            if reload_manifest:
                pulled, pulled_warning = self._pull_manifest()
                if pulled:
                    items, warning = pulled, ""
                    self.manifest_items, self.manifest_warning = pulled, ""
                    self.manifest_pulled_at = time.time()
                else:
                    # 拉取失败**绝不**用空清单覆盖已有索引：模板的 url/key 只来自清单，
                    # 覆盖一次就等于整站模板全变「未上传」，还得靠重启才能恢复。
                    items = self.manifest_items or self._read_manifest_cache()[0]
                    if items:
                        warning = (f"{pulled_warning}，继续沿用上次可用的索引"
                                   if pulled_warning else "继续沿用上次可用的索引")
                    else:
                        warning = pulled_warning
                    self.manifest_items, self.manifest_warning = items, warning
            items = self._merged_manifest(items)
            catalog = TemplateCatalog(items)
            info: dict = {}
            if self.tag_store is not None:
                info = catalog.attach_tag_store(self.tag_store)
            else:
                workbook = self.settings.tag_workbook_path
                if workbook is not None and Path(workbook).is_file():
                    info = catalog.attach_tag_workbook(workbook)
                elif not items:
                    raise RuntimeError("既没有标签真源，也没有云端模板索引")
            if warning:
                info["manifest_warning"] = warning
            catalog.tag_workbook_info = info    # 先设 info，再原子换指针：读侧永远看到完整对象
            self.catalog = catalog
            self.settings.templates = catalog.items
            self.settings.tag_workbook_info = info
            self.settings.templates_error = ""
            return info

    def reload_templates(self) -> None:
        """管理页「重新加载视频场景」：仍会重拉云端 manifest。"""
        self.rebuild_catalog(reload_manifest=True)


def _read_image_format(path: Path) -> str:
    from PIL import Image
    with Image.open(path) as image:
        fmt = (image.format or "").upper()
    return {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "BMP": ".bmp"}.get(fmt, "")


def _safe_user_name(username: str) -> bool:
    return bool(USERNAME_RE.fullmatch(username))


def make_handler(app: WebApplication):
    static_root = Path(__file__).resolve().parent / "static"
    # 本机地址 + web.json → allowed_hosts（HTTPS 入口/隧道域名，默认空）。
    allowed_hosts = _local_hosts() | set(getattr(app.settings, "extra_hosts", ()) or ())
    # 跨域套壳白名单（web.json → cors_origins）：空元组表示关闭，行为与历史一致。
    cors_origins = tuple(getattr(app.settings, "cors_origins", ()) or ())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "OutfitLocal/1"
        sys_version = ""
        # 读不到请求头就断开：否则「连上就发一个 Content-Length: 32MB 的头，然后不发数据」
        # 能让一条连接永久占着一个线程，几十条就把线程池吃干净。
        # StreamRequestHandler.setup() 会用这个值给 socket 设超时。
        timeout = 30

        def log_message(self, fmt, *args):
            # 不记录请求体、Cookie、密码或签名 URL。
            try:
                line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {self.client_address[0]} {fmt % args}"
                log_dir = app.settings.data_dir / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                with (log_dir / f"server-{time.strftime('%Y%m%d')}.log").open("a", encoding="utf-8") as fh:
                    fh.write(line[:1500] + "\n")
            except OSError:
                pass

        def handle_one_request(self):
            # 浏览器关标签页/切页会掐断正在传输的响应（视频预览尤其常见），
            # 这种客户端断连属于正常现象：安静地放弃这一次请求即可，
            # 不能让 traceback 刷屏，更不能让它有机会波及服务进程。
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                self.close_connection = True

        def handle_error(self, request, client_address):
            # 线程内未接住的异常兜底：客户端断连静默，其余记一行日志而非整屏 traceback。
            exc = sys.exc_info()[1]
            if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
                self.close_connection = True
                return
            super().handle_error(request, client_address)

        def _headers(self, content_type="application/json; charset=utf-8", length=0, status=200,
                     extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            # frame-src 只放「素材检索」这一个站外工具（index.html 的 material-view 内嵌它）。
            # 别放宽成 * 或 http:，否则任意页面都能被嵌进工作台。
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data: blob:; media-src 'self'; "
                             "connect-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self'; frame-src http://192.168.10.179:8700; "
                             "frame-ancestors 'none'")
            if extra:
                for key, value in extra.items():
                    self.send_header(key, value)
            origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
            if origin and origin in cors_origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Vary", "Origin")
            self.end_headers()

        def _json(self, obj, status=200, extra=None):
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._headers(length=len(raw), status=status, extra=extra)
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _error(self, message, status=400):
            self._json({"ok": False, "error": str(message)[:600]}, status)

        def _body(self, limit=MAX_BODY):
            # 只支持 Content-Length：分块传输要边读边拼边界，本服务用不到，
            # 当成 {} 处理反而会让请求体残留在连接里被当成下一个请求。
            encoding = str(self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in encoding:
                self.close_connection = True
                raise LengthRequired("不支持分块传输（Transfer-Encoding: chunked），请带 Content-Length。")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ValueError("请求长度无效") from None
            if length < 0 or length > limit:
                raise OverflowError("请求过大，请缩小图片后重试")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("请求未完整接收，请重试")
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("请求格式不正确") from None
            if not isinstance(data, dict):
                raise ValueError("请求格式不正确")
            return data

        def _host_ok(self):
            # [::1]:8765 经 split(":",1) 会得到 "["，IPv6 字面量与 mDNS 名全站 421；
            # urlsplit 的 hostname 才是可靠的取法。
            host = (urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname or "").lower()
            return host in allowed_hosts

        def _origin_ok(self):
            origin = self.headers.get("Origin")
            if not origin:
                return True
            # 跨域套壳：白名单里的来源与 Host 不同源，属于预期情况。
            if origin.strip().rstrip("/").lower() in cors_origins:
                return True
            try:
                parsed = urllib.parse.urlsplit(origin)
                origin_host = (parsed.hostname or "").lower()
                host_header = self.headers.get("Host", "").lower()
                return parsed.scheme in ("http", "https") and origin_host in allowed_hosts and parsed.netloc.lower() == host_header
            except ValueError:
                return False

        def _token(self):
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
                value = cookie.get("outfit_sid").value if cookie.get("outfit_sid") else ""
            except Exception:
                value = ""
            if value:
                return value
            # 跨域套壳模式下浏览器不一定带得上 Cookie，退回到 Authorization。
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            # <img>/<video>/<a download> 发不了请求头：允许把令牌放查询串（仅套壳模式会生成）。
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                value = (query.get("access_token") or [""])[0].strip()
                if value:
                    return value
            except (ValueError, UnicodeDecodeError):
                pass
            return ""

        def _user(self, admin=False):
            user = app.user_for_token(self._token())
            if not user:
                self._error("登录已过期，请重新登录。", 401)
                return None
            if admin and user.get("role") != "admin":
                self._error("此操作需要管理员权限。", 403)
                return None
            return user

        def _tags(self, fn, status: int = 200):
            """标签页接口统一出口：业务异常 → HTTP 码，响应体保持 {ok,error,...} 结构。"""
            from app.web.tag_api import ApiError
            try:
                return self._json(fn(), status)
            except ApiError as exc:
                if exc.status >= 400:
                    self.log_message("%s -> %s: %s", self.path, exc.status, exc)
                return self._json({"ok": False, "error": str(exc), **exc.payload()}, exc.status)
            except ValueError as exc:
                self.log_message("%s -> 400: %s", self.path, exc)
                return self._error(str(exc), 400)

        def do_HEAD(self):
            return self.do_GET()

        def do_OPTIONS(self):
            """CORS 预检：只对白名单来源回 204，其它一律 403（默认关闭时全部拒绝）。"""
            if not self._host_ok():
                return self._error("访问地址无效。", 421)
            origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
            if not origin or origin not in cors_origins:
                return self._error("请求来源无效，请刷新页面后重试。", 403)
            return self._headers(status=204, extra={
                "Access-Control-Allow-Methods": "GET, HEAD, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": (
                    "Authorization, Content-Type, X-File-Name, X-Tags, X-Auto-Number, X-Kind"
                ),
                "Access-Control-Max-Age": "600",
            })

        def do_GET(self):
            if not self._host_ok():
                return self._error("访问地址无效。", 421)
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)
            if path == "/healthz":
                return self._json({"ok": True, "version": WEB_VERSION,
                                   "dev": bool(app.settings.dev_mode)})
            if path == "/":
                return self._index()
            if path.startswith("/static/"):
                return self._static(path.removeprefix("/static/"))
            if path == "/api/me":
                user = self._user()
                return self._json({"ok": True, "user": user}) if user else None
            if path == "/api/bootstrap":
                user = self._user()
                if not user:
                    return
                cfg = app.settings.config
                return self._json({"ok": True, "user": user,
                                   "service": {"provider": cfg.get("WAN_PROVIDER"), "model": cfg.get("WAN_MODEL"),
                                               # 视频模型选择器：标签/说明与自由视频共用一份清单，
                                               # 说明按「换装批量」口径改写（时长策略归批次，模型只切换请求体口径）。
                                               "video_models": [
                                                   {"value": key, "label": label, "hint": (
                                                       "视频编辑固定跟随模板时长，批次的时长选项对它不生效；"
                                                       "分辨率/配音照常生效。" if key == "happywan" else
                                                       "换装默认模型：支持固定 7 秒与自适应两档时长。")}
                                                   for key, label, _hint in VIDEO_MODEL_CHOICES],
                                               # 服务端默认（server/config.json → wan.model），
                                               # 空值时选择器落到清单第一项。
                                               "default_video_model": (resolve_video_model(cfg.get("WAN_MODEL"))
                                                                       or VIDEO_MODEL_CHOICES[0][0]),
                                               "dev_mode": bool(app.settings.dev_mode),
                                               "cos_enabled": appconfig.truthy(cfg.get("COS_ENABLED")),
                                               "templates_count": len(app.catalog.items),
                                               **_persona_state(app),
                                               "templates_error": app.settings.templates_error,
                                               "max_items": app.settings.max_items,
                                               "small_lane_items": app.settings.small_lane_items,
                                               "max_batch_items": app.settings.max_batch_items,
                                               "max_batch_run_items": app.settings.max_batch_run_items,
                                               "produce_choices": [choice for choice in PRODUCE_CHOICES
                                                                   if choice <= app.settings.max_batch_run_items],
                                               "produce_min": PRODUCE_MIN,
                                               "task_categories": list(TASK_CATEGORIES),
                                               "max_images": MAX_IMAGES,
                                               "max_concurrency": app.settings.max_concurrency,
                                                "tag_filter_enabled": any(app.catalog.tag_values.values()),
                                                "tagged_templates_count": len(app.catalog.items) if app.catalog.tag_workbook_info else 0,
                                                "source_ready_templates": int((app.catalog.tag_workbook_info or {}).get("source_ready_templates", 0)),
                                                "untagged_skipped": int((app.catalog.tag_workbook_info or {}).get("untagged_skipped", 0)),
                                                "unlisted_files": (app.catalog.tag_workbook_info or {}).get("unlisted_files"),
                                                "manifest_warning": (app.manifest_warning
                                                                     or (app.catalog.tag_workbook_info or {}).get("manifest_warning", "")),
                                               "notice": cfg.get("NOTICE") or "",
                                               "imagegen": app.imagegen.options(),
                                               "videogen": app.videogen.options(),
                                               # 参考音源库列表：试跑页下拉与管理页共用，
                                               # 每次 bootstrap 现签 URL（6 小时），不必另开请求。
                                               "audio_refs": app.audio_refs.public()},
                                   "prompts": [{"id": k, "title": v["title"], "body": v["body"]} for k, v in app.prompts.items()]})
            if path == "/api/templates":
                if not self._user():
                    return
                # 索引为空（拉取失败且无缓存）时顺手排一次后台重试：刷页面就能自愈，不必重启。
                app.retry_manifest_async()
                if app.settings.templates_error:
                    return self._error("视频场景暂不可用，请联系管理员。", 503)
                query = urllib.parse.parse_qs(parsed.query)
                # persona 只做「看哪个库」的过滤；真正不许混库的闸门在提交任务/批次时。
                persona = _persona_id(query.get("persona", [""])[0]) or _default_persona(app)
                return self._json({"ok": True, "items": app.catalog.public(persona=persona),
                                   "persona": persona,
                                   "categories": app.catalog.tag_categories,
                                   "tag_values": app.catalog.tag_values,
                                   **_persona_state(app),
                                   "tag_filter_enabled": any(app.catalog.tag_values.values())})
            if path.startswith("/api/templates/") and path.endswith("/preview"):
                if not self._user():
                    return
                template_id = path.split("/")[-2]
                query = urllib.parse.parse_qs(parsed.query)
                return self._preview(template_id, allow_deprecated=query.get("allow_deprecated", ["0"])[0] == "1")
            if path.startswith("/api/templates/") and path.endswith("/download"):
                if not self._user():
                    return
                template_id = path.split("/")[-2]
                return self._download_video(template_id)
            if path == "/api/tags/snapshot":
                if not self._user():
                    return
                from app.web import tag_api
                query = urllib.parse.parse_qs(parsed.query)
                rev = str(query.get("rev", [""])[0] or "").strip()
                return self._tags(lambda: tag_api.snapshot(app, rev or None))
            if path == "/api/tags/versions":
                if not self._user():
                    return
                from app.web import tag_api
                query = urllib.parse.parse_qs(parsed.query)
                raw_limit = str(query.get("limit", ["100"])[0] or "")
                # isdigit 对 "²" 等上标也为真，int() 会炸；统一 try 解析
                try:
                    limit = int(raw_limit)
                except ValueError:
                    limit = 100
                return self._tags(lambda: tag_api.versions(app, limit))
            if path == "/api/audio-refs":
                user = self._user()
                if not user:
                    return
                # 音源库是公共素材：任何登录用户都能看/选，上传与删除在 POST/DELETE 里限管理员。
                return self._json({"ok": True, "items": app.audio_refs.public(),
                                   "cos_enabled": app.audio_refs.store() is not None})
            if path.startswith("/api/audio-refs/"):
                user = self._user()
                if not user:
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[3] == "file":
                    return self._audio_ref_file(parts[2])
            if path.startswith("/api/uploads/"):
                user = self._user()
                if not user:
                    return
                return self._upload_file(path.strip("/").split("/")[2], user)
            if path.startswith("/api/ps/result/"):
                user = self._user()
                if not user:
                    return
                query = urllib.parse.parse_qs(parsed.query)
                return self._ps_result(path.strip("/").split("/")[3], query, user)
            if path == "/api/imagegen/tasks":
                user = self._user()
                if not user:
                    return
                return self._imagegen_list(urllib.parse.parse_qs(parsed.query), user)
            if path.startswith("/api/imagegen/tasks/"):
                user = self._user()
                if not user:
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 6 and parts[4] in ("images", "references"):
                    return self._imagegen_file(parts[3], parts[5], urllib.parse.parse_qs(parsed.query),
                                               user, reference=parts[4] == "references")
                if len(parts) == 4:
                    return self._imagegen_detail(parts[3], user)
            if path == "/api/videogen/tasks":
                user = self._user()
                if not user:
                    return
                return self._videogen_list(urllib.parse.parse_qs(parsed.query), user)
            if path.startswith("/api/videogen/tasks/"):
                user = self._user()
                if not user:
                    return
                parts = path.strip("/").split("/")
                query = urllib.parse.parse_qs(parsed.query)
                if len(parts) == 6 and parts[4] == "videos":
                    return self._videogen_file(parts[3], parts[5], query, user)
                if len(parts) == 7 and parts[4] == "refs":
                    return self._videogen_ref(parts[3], parts[5], parts[6], query, user)
                if len(parts) == 4:
                    return self._videogen_detail(parts[3], user)
            if path == "/api/style-board":
                if not self._user(admin=True):
                    return
                return self._style_board()
            if path.startswith("/api/style-board/image/"):
                # 图片直读批次里存的绝对路径，不依赖 uploads 目录联接；仍要求管理员。
                if not self._user(admin=True):
                    return
                parts = path.strip("/").split("/")
                if len(parts) != 5:
                    return self._error("找不到这张图片。", 404)
                return self._style_board_image(parts[3], parts[4])
            if path == "/api/style-usage":
                user = self._user()
                if not user:
                    return
                query = urllib.parse.parse_qs(parsed.query)
                top = str(query.get("top", [""])[0] or "").strip()
                used = app.batches.usage.used(top)
                if user.get("role") != "admin":
                    # 硬约束边界（P2）：batch_no/batch_id 是他人批次的内部编号；
                    # 普通用户只需知道「该模板对这个款号用过没有、什么时候用的」。
                    used = {tid: {"at": (info or {}).get("at")}
                            for tid, info in used.items() if isinstance(info, dict)}
                return self._json({"ok": True, "top": top, "used": used})
            if path == "/api/batches":
                user = self._user()
                if not user:
                    return
                return self._batch_list(urllib.parse.parse_qs(parsed.query), user)
            if path.startswith("/api/batches/"):
                user = self._user()
                if not user:
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[3] == "files.zip":
                    return self._batch_zip(parts[2], urllib.parse.parse_qs(parsed.query), user)
                # 批次永久档案：款号 / 提示词 / 全部参考图的本机副本，删批次后仍保留。
                if len(parts) == 4 and parts[3] == "archive.zip":
                    return self._batch_archive_zip(
                        parts[2], urllib.parse.parse_qs(parsed.query), user)
                # 整批下载的异步版：POST 建任务 → 轮询 .../<token>/status → 完成后 GET 下载。
                # 同步的 /files.zip 保留不动（老链接、直接点开仍可用）。
                if len(parts) >= 5 and parts[3] == "files.zip" and parts[4] == "jobs":
                    if len(parts) == 5:
                        return self._batch_zip_start(parts[2], user)
                    if len(parts) == 6:
                        return self._batch_zip_file(parts[5], user)
                    if len(parts) == 7 and parts[6] == "status":
                        return self._batch_zip_status(parts[5], user)
                    return self._error("页面或接口不存在。", 404)
                if len(parts) == 3:
                    return self._batch_detail(parts[2], urllib.parse.parse_qs(parsed.query), user)
            if path == "/api/history/groups":
                user = self._user()
                if not user:
                    return
                return self._history_groups(urllib.parse.parse_qs(parsed.query), user)
            if path.startswith("/api/history/groups/"):
                user = self._user()
                if not user:
                    return
                key = urllib.parse.unquote(path.strip("/").split("/")[3])
                return self._history_items(key, urllib.parse.parse_qs(parsed.query), user)
            if path.startswith("/api/jobs/"):
                user = self._user()
                if not user:
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[3] == "rerun-config":
                    return self._rerun_config(parts[2], urllib.parse.parse_qs(parsed.query), user)
                if len(parts) == 4 and parts[3] == "log":
                    return self._job_log(parts[2], user)
                if len(parts) == 4 and parts[3] == "report.csv":
                    return self._job_report(parts[2], user)
                if len(parts) == 5 and parts[3] == "download":
                    return self._job_download(parts[2], parts[4], user,
                                              urllib.parse.parse_qs(parsed.query))
                if len(parts) == 4 and parts[3] == "files.zip":
                    return self._job_zip(parts[2], user)
                if len(parts) == 3:
                    return self._job_detail(parts[2], user)
            if path == "/api/jobs":
                user = self._user()
                if not user:
                    return
                query = urllib.parse.parse_qs(parsed.query)
                all_jobs = query.get("scope", ["mine"])[0] == "all"
                if all_jobs and user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                owner = query.get("owner", [""])[0].strip()
                jobs = app.jobs.list_for(user["username"], all_jobs, owner)
                # lane：small / big。试跑页的历史入口只要小批量，不必在浏览器里过滤全量。
                lane = query.get("lane", [""])[0].strip().lower()
                if lane in ("small", "big"):
                    jobs = [job for job in jobs if str(job.get("lane") or "big") == lane]
                total = len(jobs)
                # limit：只在显式传时切片，老调用（不传）仍返回全量，行为不变。
                try:
                    limit = int(query.get("limit", ["0"])[0] or 0)
                except ValueError:
                    limit = 0
                try:
                    offset = max(0, int(query.get("offset", ["0"])[0] or 0))
                except ValueError:
                    offset = 0
                if limit > 0:
                    jobs = jobs[offset:offset + limit]
                return self._json({"ok": True, "jobs": jobs, "total": total})
            if path == "/api/admin/status":
                if not self._user(admin=True):
                    return
                usage = shutil.disk_usage(app.settings.data_dir)
                with app.jobs.lock:
                    queued_count = sum(j["status"] == "queued" for j in app.jobs.jobs.values())
                    active_count = len(app.jobs.active)
                    small_active = sum(1 for slot in app.jobs.active.values()
                                       if str(slot.get("lane") or "") == "small")
                    big_active = active_count - small_active
                return self._json({"ok": True, "version": WEB_VERSION,
                                   "templates": len(app.catalog.items), "queued": queued_count,
                                   "active": active_count, "big_active": big_active,
                                   "small_active": small_active,
                                   "free_gb": round(usage.free / (1024**3), 1),
                                   "max_concurrency": app.settings.max_concurrency,
                                   "max_active_per_user": app.settings.max_active_per_user,
                                   "small_lane": {"items": app.settings.small_lane_items,
                                                  "max_jobs": app.settings.max_active_small_jobs,
                                                  "inflight": app.settings.small_lane_inflight},
                                   "limits": global_limits(),
                                   "users": [{"username": n, "role": u.get("role", "user"),
                                              "enabled": u.get("enabled", True)}
                                             for n, u in app.settings.users.items()]})
            if path == "/api/admin/prompts":
                if not self._user(admin=True):
                    return
                try:
                    return self._json({"ok": True, **app.admin_prompts()})
                except PromptLibraryError as exc:
                    return self._error(str(exc), 503)
            if path == "/api/admin/template-health":
                if not self._user(admin=True):
                    return
                info = app.catalog.tag_workbook_info or {}
                workbook_rows = int(info.get("workbook_rows") or 0)
                source_ready = int(info.get("source_ready_templates") or 0)
                return self._json({
                    "ok": True,
                    "workbook_rows": workbook_rows,
                    "tagged_rows": int(info.get("matched_templates") or 0),
                    "source_ready": source_ready,
                    "unmatched": int(info.get("manifest_unmatched") or 0),
                    "untagged": int(info.get("untagged_skipped") or 0),
                    "ready_ratio": round(source_ready / workbook_rows, 4) if workbook_rows else 0,
                    "manifest_warning": str(info.get("manifest_warning") or ""),
                })
            if path == "/api/admin/usage":
                if not self._user(admin=True):
                    return
                query = urllib.parse.parse_qs(parsed.query)
                return self._admin_usage(query)
            if path == "/api/admin/archive-search":
                if not self._user(admin=True):
                    return
                query = urllib.parse.parse_qs(parsed.query)
                return self._admin_archive_search(query)
            if path.startswith("/api/admin/archive-zip/"):
                if not self._user(admin=True):
                    return
                parts = path.strip("/").split("/")
                # /api/admin/archive-zip/<token>[/status]
                if len(parts) not in (4, 5) or (len(parts) == 5 and parts[4] != "status"):
                    return self._error("页面或接口不存在。", 404)
                return self._admin_archive_zip_get(parts[3], status_only=len(parts) == 5)
            if path.startswith("/api/admin/accounts/"):
                if not self._user(admin=True):
                    return
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[4] in ("work", "work.csv"):
                    owner = urllib.parse.unquote(parts[3])
                    query = urllib.parse.parse_qs(parsed.query)
                    return self._account_work(owner, query, csv_mode=parts[4].endswith(".csv"))
            if path == "/api/admin/users":
                if not self._user(admin=True):
                    return
                return self._json({"ok": True, "users": [{"username": n, "role": u.get("role", "user"),
                                   "enabled": u.get("enabled", True),
                                   "quota": max(0, int(u.get("quota") or 0) if str(u.get("quota") or "").strip().lstrip("-").isdigit() else 0),
                                   "used": app.jobs.videos_used(n)}
                                  for n, u in app.settings.users.items()]})
            return self._error("页面或接口不存在。", 404)

        def do_POST(self):
            if not self._host_ok() or not self._origin_ok():
                return self._error("请求来源无效，请刷新页面后重试。", 403)
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/logout":
                extra = {"Set-Cookie": "outfit_sid=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"}
                return self._json({"ok": True}, extra=extra)
            if path == "/api/login":
                try:
                    data = self._body(16 * 1024)
                except LengthRequired as exc:
                    return self._error(exc, 411)
                except (OverflowError, ValueError) as exc:
                    return self._error(exc, 413 if isinstance(exc, OverflowError) else 400)
                return self._login(data)
            user = self._user()
            if not user:
                # 鉴权失败时请求体一个字节没读：不关连接的话，残留字节会被
                # handle_one_request 当成下一个请求解析（keep-alive 串包）。
                self.close_connection = True
                return
            # 视频上传是原始字节流（不用 JSON：50MB 走 base64 会白白多占 1/3 内存）
            if path == "/api/tags/videos/upload":
                return self._upload_template(user)
            # 自由视频的参考视频/音频同样走原始字节流（最大 100MB，不能先读成 JSON）。
            if path == "/api/videogen/upload":
                return self._videogen_upload(user)
            # 取消不需要请求体：别走 _body()，否则空 body 会被当成格式错误。
            if path.startswith("/api/videogen/tasks/") and path.endswith("/cancel"):
                parts = path.strip("/").split("/")
                if len(parts) == 5:
                    try:
                        leftover = int(self.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        leftover = 0
                    if leftover > 0:
                        self.rfile.read(leftover)
                    return self._videogen_cancel(parts[3], user)
            try:
                data = self._body()
            except LengthRequired as exc:
                return self._error(exc, 411)
            except OverflowError as exc:
                return self._error(exc, 413)
            except ValueError as exc:
                return self._error(exc, 400)
            if path == "/api/uploads":
                return self._upload(data, user)
            if path == "/api/audio-refs":
                return self._audio_ref_upload(data, user)
            if path == "/api/ps/depurple":
                return self._ps_depurple(data, user)
            if path == "/api/imagegen/tasks":
                return self._imagegen_create(data, user)
            if path == "/api/videogen/tasks":
                return self._videogen_create(data, user)
            if path == "/api/jobs":
                return self._create_job(data, user)
            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                job_id = path.strip("/").split("/")[2]
                return self._cancel(job_id, user)
            if path.startswith("/api/jobs/") and path.endswith("/retry"):
                job_id = path.strip("/").split("/")[2]
                source = self._authorized_job(job_id, user)
                if not source:
                    return self._error("找不到该任务。", 404)
                try:
                    # 下载失败（云端已出片）的条目不算可重试：计入并回传，前端好提示「已跳过」。
                    skipped = len(retry_blocked_download_failed(source))
                    retry = app.jobs.retry_failed(job_id, user["username"],
                                                  user.get("role") == "admin")
                    return self._json({"ok": True, "job": retry,
                                       "skipped_download_failed": skipped}, 201)
                except ValueError as exc:
                    return self._error(exc, 409)
            # 复查超时任务：按原 taskId 问云端（只查询、不提交），出片就补下载。
            # 后台线程跑，立即返回 job；前端轮询 job.recheck 看进度。
            if path.startswith("/api/jobs/") and path.endswith("/recheck"):
                job_id = path.strip("/").split("/")[2]
                source = self._authorized_job(job_id, user)
                if not source:
                    return self._error("找不到该任务。", 404)
                try:
                    snapshot = app.jobs.recheck_timeouts(job_id)
                    return self._json({"ok": True, "job": snapshot}, 202)
                except ValueError as exc:
                    return self._error(exc, 409)
            if path == "/api/batches":
                return self._batch_create(data, user)
            if path.startswith("/api/batches/"):
                parts = path.strip("/").split("/")
                # 整批下载的异步打包：建任务后由后台线程写 zip，前端轮询 .../<token>/status。
                if len(parts) == 5 and parts[3] == "files.zip" and parts[4] == "jobs":
                    # body 里的 run 决定打包范围：不带 = 整批，带 N = 只打第 N 轮。
                    return self._batch_zip_start(parts[2], user, data)
                if len(parts) == 4:
                    action = parts[3]
                    if action == "image":
                        return self._batch_image(parts[2], data, user)
                    if action == "images":
                        return self._batch_images(parts[2], data, user)
                    if action == "candidates":
                        return self._batch_candidates(parts[2], data, user)
                    if action == "selection":
                        return self._batch_selection(parts[2], data, user)
                    if action == "lock":
                        return self._batch_lock(parts[2], data, user)
                    if action == "produce":
                        return self._batch_produce(parts[2], data, user)
                    if action == "close":
                        return self._batch_close(parts[2], user)
                    if action == "prompt":
                        return self._batch_prompt(parts[2], data, user)
                    if action == "retry-failed":
                        return self._batch_retry(parts[2], data, user)
                    if action == "rerun":
                        return self._batch_rerun(parts[2], data, user)
                    if action == "recheck":
                        return self._batch_recheck(parts[2], user)
            if path == "/api/personas" or path.startswith("/api/personas/"):
                # 人物库是全局配置（所有人共用一套库），只有管理员能建/改名/排序/停用；
                # 普通用户只读（bootstrap / snapshot 都会下发 personas）。
                if user.get("role") != "admin":
                    return self._error("人物库管理需要管理员权限。", 403)
                from app.web import tag_api
                if path == "/api/personas":
                    return self._tags(lambda: tag_api.persona_create(app, data, user), 201)
                if path == "/api/personas/order":
                    return self._tags(lambda: tag_api.persona_reorder(app, data, user))
                persona_id = _persona_id(urllib.parse.unquote(path.strip("/").split("/")[-1]))
                if not persona_id:
                    return self._error("人物 ID 无效。", 400)
                payload = {**data, "id": persona_id}
                return self._tags(lambda: tag_api.persona_update(app, payload, user))
            if path == "/api/tags" or path.startswith("/api/tags/"):
                from app.web import tag_api
                parts = path.strip("/").split("/")
                action = parts[-1] if len(parts) >= 3 else ""
                if action == "set_persona" and user.get("role") != "admin":
                    return self._error("调整视频所属人物库需要管理员权限。", 403)
                handler = {"tags": tag_api.set_tags, "deprecate": tag_api.deprecate,
                           "rating": tag_api.set_rating, "set_persona": tag_api.set_persona,
                           "library": tag_api.library, "impact": tag_api.impact,
                           "versions": tag_api.create_version,
                           "restore": tag_api.restore_version}.get(action)
                if handler is None:
                    return self._error("页面或接口不存在。", 404)
                return self._tags(lambda: handler(app, data, user))
            if path == "/api/admin/reload-templates":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                try:
                    app.reload_templates()
                except Exception as exc:
                    return self._error(f"重载失败：{exc}", 503)
                info = app.catalog.tag_workbook_info or {}
                return self._json({
                    "ok": True,
                    "count": len(app.catalog.items),
                    "source_ready_templates": int(info.get("source_ready_templates") or 0),
                    "manifest_unmatched": int(info.get("manifest_unmatched") or 0),
                    "untagged_skipped": int(info.get("untagged_skipped") or 0),
                    "manifest_warning": str(info.get("manifest_warning") or ""),
                })
            if path == "/api/admin/prompts":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                try:
                    result = app.save_admin_prompt(None, data)
                except PromptAdminError as exc:
                    return self._error(str(exc), exc.status)
                except PromptLibraryError as exc:
                    return self._error(str(exc), 400)
                return self._json({"ok": True, **result, **app.admin_prompts()}, 201)
            if path.startswith("/api/admin/prompts/"):
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                parts = path.strip("/").split("/")
                if len(parts) != 4:
                    return self._error("页面或接口不存在。", 404)
                prompt_id = urllib.parse.unquote(parts[3])
                try:
                    result = app.save_admin_prompt(prompt_id, data)
                except PromptAdminError as exc:
                    return self._error(str(exc), exc.status)
                except PromptLibraryError as exc:
                    return self._error(str(exc), 400)
                return self._json({"ok": True, **result, **app.admin_prompts()})
            if path == "/api/admin/users":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                return self._admin_add_user(data)
            if path == "/api/admin/archive-sign":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                return self._admin_archive_sign(data)
            if path == "/api/admin/archive-zip":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                return self._admin_archive_zip_start(data)
            if path.startswith("/api/admin/users/"):
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                parts = path.strip("/").split("/")
                username = urllib.parse.unquote(parts[3]) if len(parts) >= 4 else ""
                if len(parts) == 5 and parts[4] == "reset":
                    return self._admin_reset_user(username, data)
                if len(parts) == 5 and parts[4] == "quota":
                    return self._admin_set_quota(username, data)
                if len(parts) == 5 and parts[4] == "disable":
                    return self._admin_disable_user(username, user)
                if len(parts) == 5 and parts[4] == "enable":
                    return self._admin_enable_user(username)
            return self._error("页面或接口不存在。", 404)

        def do_DELETE(self):
            """删除类接口：动作全在路径上，不接受请求体。"""
            if not self._host_ok() or not self._origin_ok():
                return self._error("请求来源无效，请刷新页面后重试。", 403)
            path = urllib.parse.urlsplit(self.path).path
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return self._error("请求长度无效。", 400)
            if length:
                # 不读走请求体，keep-alive 连接会串包：要么读掉，要么明确拒绝。
                if length < 0 or length > 4096:
                    return self._error("该接口不接受请求体。", 413)
                self.rfile.read(length)
            user = self._user()
            if not user:
                return
            if path.startswith("/api/batches/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    return self._batch_delete(parts[2], user)
            if path.startswith("/api/audio-refs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    return self._audio_ref_delete(parts[2], user)
            if path.startswith("/api/admin/users/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    if user.get("role") != "admin":
                        return self._error("此操作需要管理员权限。", 403)
                    return self._admin_delete_user(urllib.parse.unquote(parts[3]), user)
            if path.startswith("/api/imagegen/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    return self._imagegen_delete(parts[3], user)
            if path.startswith("/api/videogen/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    return self._videogen_delete(parts[3], user)
            return self._error("页面或接口不存在。", 404)

        def _login(self, data):
            username = str(data.get("username") or "").strip()
            password = str(data.get("password") or "")
            # 两个桶：IP 桶挡「换用户名继续试」，账号桶挡「换 IP 打同一账号」。
            # 以前只有「IP|用户名」一个 key，换用户名就是新桶，等于没限流。
            ip_key = f"ip|{self.client_address[0]}"
            user_key = f"user|{username}"
            if (not app.limiter.allowed(ip_key, LOGIN_IP_LIMIT)
                    or not app.limiter.allowed(user_key)):
                return self._error("尝试次数过多，请 10 分钟后再试。", 429)
            # 未知账号要跑一次 PBKDF2 抹平时序，CPU 单价很高：限并发，
            # 否则几个客户端并发猜用户名就能把进程卡在哈希上，正常请求全排队。
            if not _LOGIN_SLOTS.acquire(blocking=False):
                return self._error("登录请求过多，请稍后再试。", 429)
            try:
                record = app.settings.users.get(username)
                ok = bool(record and record.get("enabled", True) and verify_password(password, record))
                if record and record.get("expires") and str(record["expires"]) < time.strftime("%Y-%m-%d"):
                    ok = False
                if not ok:
                    app.limiter.failed(ip_key)
                    app.limiter.failed(user_key)
                    # 未知账号也执行一次 PBKDF2，降低账号枚举时序差异。
                    if not record:
                        import hashlib
                        from app.web.auth import PBKDF2_ROUNDS
                        hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"unknown-user-salt", PBKDF2_ROUNDS)
                    return self._error("账号或密码不正确。", 401)
            finally:
                _LOGIN_SLOTS.release()
            # 只清账号桶：IP 桶留给窗口自然衰减。否则拿自己的合法账号登一次，
            # 就能把这个 IP 的失败计数清零，继续猜别人的密码。
            app.limiter.succeeded(user_key)
            token = app.signer.issue(username, record)
            extra = {"Set-Cookie": f"outfit_sid={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={app.signer.hours * 3600}"}
            body = {"ok": True, "user": {"username": username, "role": record.get("role", "user")}}
            origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
            if origin and origin in cors_origins:
                # 跨站 Cookie 基本带不上，套壳前端改用 Bearer 令牌维持会话。
                body["token"] = token
            return self._json(body, extra=extra)

        def _upload_template(self, user):
            """接收单个视频（原始字节流）：暂存 → 校验 → 传 COS → 登记清单。"""
            from app.web import tag_api

            def reject(message, status=400):
                # 上传失败的真正原因（扩展名/时长/容器/标签）只写在响应体里，
                # 日志只留一行 400 的话事后完全查不出原因，这里补一条带原因的。
                self.log_message("upload rejected [%s]: %s", status, message)
                return self._error(message, status)

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            if length <= 0:
                return reject("请选择要上传的视频文件。", 400)
            if length > tag_api.MAX_UPLOAD_MB * 1024 * 1024:
                return reject(f"单个视频不能超过 {tag_api.MAX_UPLOAD_MB}MB。", 413)
            filename = Path(urllib.parse.unquote(self.headers.get("X-File-Name", ""))).name or "video.mp4"
            suffix = Path(filename).suffix.lower()
            if suffix not in {".mp4", ".mov", ".m4v"}:
                return reject(f"只支持 mp4 / mov / m4v 视频（收到 {suffix or '无扩展名'}）。", 400)
            try:
                tags = json.loads(urllib.parse.unquote(self.headers.get("X-Tags", "[]")) or "[]")
            except json.JSONDecodeError:
                return reject("标签参数无效。", 400)
            if not isinstance(tags, list):
                return reject("标签参数无效。", 400)

            auto_number = str(self.headers.get("X-Auto-Number", "") or "").strip() == "1"
            # 传进哪个库：请求头 X-Persona（A/B/…），空 = 真源里的默认库。
            persona = _persona_id(self.headers.get("X-Persona", ""))
            folder = app.settings.data_dir / "uploads" / "tpl"
            folder.mkdir(parents=True, exist_ok=True)
            temp = folder / f"{uuid.uuid4().hex}{suffix}"
            remaining = length
            try:
                with temp.open("wb") as handle:
                    while remaining > 0:
                        chunk = self.rfile.read(min(256 * 1024, remaining))
                        if not chunk:
                            raise ConnectionError("连接中断，文件未传完")
                        handle.write(chunk)
                        remaining -= len(chunk)
                return self._tags(
                    lambda: tag_api.upload_video(app, temp, filename, tags, user,
                                                 auto_number=auto_number,
                                                 persona=persona or None), 201)
            except (ConnectionError, OSError) as exc:
                return reject(f"接收文件失败：{exc}", 400)
            finally:
                temp.unlink(missing_ok=True)

        def _upload(self, data, user):
            filename = Path(str(data.get("filename") or "outfit.jpg")).name
            ext = Path(filename).suffix.lower()
            if ext not in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
                return self._error("请上传 JPG、PNG 或 WebP 图片；iPhone HEIC 请先另存为 JPG。")
            encoded = str(data.get("data") or "")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            try:
                raw = base64.b64decode(encoded, validate=True)
            except Exception:
                return self._error("图片上传失败，请重新选择图片。")
            max_bytes = int(float(app.settings.web.get("max_upload_mb", 20)) * 1024 * 1024)
            if not raw or len(raw) > max_bytes:
                return self._error(f"图片为空或超过 {max_bytes // (1024 * 1024)}MB。", 413)
            upload_id = uuid.uuid4().hex
            folder = app.uploads_dir / upload_id[:2]
            path = folder / f"{upload_id}{ext}"
            # 写盘失败（磁盘满、目录没权限、uploads 是个断掉的联接）以前会抛出去把连接掐掉，
            # 浏览器只能看到「网络中断」；这里回一条能看懂的原因。
            try:
                folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
            except OSError as exc:
                return self._error(f"图片存不进 uploads 目录：{exc}（检查磁盘空间与目录权限后重试）", 500)
            try:
                info = validate_image(path)
                actual_ext = _read_image_format(path)
                if not actual_ext:
                    raise MediaError("图片格式无法识别")
                if actual_ext != ext:
                    corrected = path.with_suffix(actual_ext)
                    os.replace(path, corrected)
                    path = corrected
            except Exception as exc:
                path.unlink(missing_ok=True)
                return self._error(str(exc))
            meta = {"id": upload_id, "owner": user["username"], "path": str(path),
                    "name": filename[:120], "created_at": time.time(), "info": info}
            (app.upload_meta / f"{upload_id}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            return self._json({"ok": True, "upload_id": upload_id, "name": filename,
                               "width": info.get("width"), "height": info.get("height"),
                               "size_mb": info.get("size_mb")}, 201)

        # ---------------------------------------------------------- 参考音源库
        def _audio_ref_upload(self, data, user):
            """管理页上传参考音源：base64 → COS（audio-refs/<指纹>），清单落 audio_refs.json。"""
            if user.get("role") != "admin":
                return self._error("只有管理员可以上传参考音源。", 403)
            encoded = str(data.get("data") or "")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            try:
                raw = base64.b64decode(encoded, validate=True)
            except Exception:
                return self._error("音频上传失败，请重新选择文件。")
            try:
                app.audio_refs.add(raw, str(data.get("filename") or ""),
                                   name=str(data.get("name") or ""),
                                   owner=user["username"])
            except AudioRefError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "items": app.audio_refs.public()}, 201)

        def _audio_ref_delete(self, ref_id, user):
            if user.get("role") != "admin":
                return self._error("只有管理员可以删除参考音源。", 403)
            if not app.audio_refs.delete(ref_id):
                return self._error("找不到这段参考音源。", 404)
            return self._json({"ok": True, "items": app.audio_refs.public()})

        def _audio_ref_file(self, ref_id):
            """试听代理：COS 私有桶，浏览器直接拿签名 URL 会被 CSP（media-src 'self'）挡，
            所以由本服务转流；音频只有几百 KB～15MB，不值得为它放宽 CSP。"""
            item = app.audio_refs.get(ref_id)
            if not item:
                return self._error("找不到这段参考音源。", 404)
            store = app.audio_refs.store()
            if store is None:
                return self._error("参考音源需要启用 COS。", 503)
            try:
                stream = store.read_stream(str(item["key"]))
            except Exception as exc:  # noqa: BLE001
                return self._error(f"读取参考音源失败：{exc}", 502)
            mime = "audio/wav" if str(item.get("key") or "").lower().endswith(".wav") else "audio/mpeg"
            try:
                self._headers(mime, int(item.get("size") or 0), 200,
                              {"Cache-Control": "private, max-age=3600"})
                if self.command != "HEAD":
                    shutil.copyfileobj(stream, self.wfile, length=64 * 1024)
            except OSError:
                # 拖动进度条 / 切换选择会中途断开连接，属正常，不要写成 500。
                pass
            finally:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

        def _resolve_image_slots(self, data, user, *, allow_empty=False,
                                 max_slots: int = MAX_IMAGE_SLOTS):
            """upload_ids（新，1–max_slots）优先，回退老的单个 upload_id；顺序即槽位顺序。

            返回 (slots, error_response)：slots 为 None 时第二项是可直接 return 的错误响应。
            `max_slots` 默认是批量链路的 10 张（1 定妆 + 9 细节）；自由视频 tab 传
            `UPLOAD_IMAGE_CAP`（50），官方各自的真实上限交给 API 判定（2026-12-08 用户要求）。
            """
            raw = data.get("upload_ids")
            if raw is None:
                single = str(data.get("upload_id") or "").strip()
                raw = [single] if single else []
            if not isinstance(raw, list):
                return None, self._error("图片参数无效，请重新上传。")
            ids = [str(item or "").strip() for item in raw]
            ids = [item for item in ids if item]
            if not ids:
                if allow_empty:
                    return [], None
                return None, self._error("请先上传服装图片。")
            if len(ids) > max_slots:
                if max_slots == MAX_IMAGE_SLOTS:
                    return None, self._error(
                        f"一次最多 {MAX_IMAGE_SLOTS} 张图片（1 张定妆图 + 9 张细节图），当前 {len(ids)} 张。")
                # 自由视频没有「定妆图 / 细节图」之分，别把批量的说法套上去。
                return None, self._error(f"参考图最多 {max_slots} 张，当前 {len(ids)} 张。")
            if len(set(ids)) != len(ids):
                return None, self._error("同一张图片不能重复提交。")
            slots = []
            for index, upload_id in enumerate(ids, 1):
                if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
                    return None, self._error(f"第 {index} 张图片已失效，请重新上传。", 404)
                meta = app.resolve_upload(upload_id, user["username"])
                if not meta:
                    return None, self._error(f"第 {index} 张图片已失效，请重新上传。", 404)
                slots.append({"upload_id": upload_id,
                              "name": str(meta.get("name") or ""),
                              "path": str(meta.get("path") or "")})
            return slots, None

        def _persona_problem(self, raw):
            """校验请求里的人物库：不存在/已停用返回 (message, status)，正常返回 None。

            空值不校验（老前端/老脚本零改动，按 A 库走）。
            """
            persona = _persona_id(raw)
            if not persona:
                return None
            state = _persona_state(app)
            picked = next((p for p in state["personas"] if p["id"] == persona), None)
            if picked is None:
                return (f"人物库 {persona} 不存在，请刷新页面后重选。", 404)
            if not picked.get("active"):
                return (f"人物库「{picked.get('name') or persona}」已停用，不能新建任务或批次。", 409)
            return None

        def _create_job(self, data, user):
            slots, error = self._resolve_image_slots(data, user)
            if slots is None:
                return error
            if app.settings.templates_error:
                return self._error("视频场景暂不可用，请联系管理员。", 503)
            problem = self._persona_problem(data.get("persona"))
            if problem:
                return self._error(*problem)
            try:
                mode = str(data.get("selection") or "random")
                count = int(data.get("count") or 1)
                persona = _persona_id(data.get("persona")) or _default_persona(app)
                templates = app.catalog.choose(mode, count, str(data.get("template_id") or ""),
                                               app.settings.max_items, data.get("tag_filters"),
                                               persona=persona)
                pending = [str(t.get("id")) for t in templates if not (t.get("url") or t.get("key"))]
                if pending:
                    raise TemplateError(
                        f"所选视频尚未上传到云端模板库（例如 {pending[0]}），当前只支持标签筛选与预览；"
                        "完成批量上传后即可生成。")
                prompt_id = str(data.get("prompt_id") or (next(iter(app.prompts)) if app.prompts else ""))
                if not prompt_id:
                    return self._error("提示词库没有可用模板，请联系管理员检查 prompts/prompt-library.json。", 503)
                if count > int(app.settings.web.get("confirm_over_items", 5)) and not data.get("confirmed"):
                    return self._error("批量数量较多，请确认后再提交。", 409)
                quota_error = app.quota_check(user, count)
                if quota_error:
                    return self._error(quota_error, 403)
                # 参考音源：前端只传 id，Key/名称从音源库现查，避免客户端伪造 COS 路径。
                audio_ref = None
                ref_id = str(data.get("audio_ref_id") or "").strip()
                if ref_id:
                    audio_ref = app.audio_refs.get(ref_id)
                    if audio_ref is None:
                        return self._error("所选参考音源已不存在，请刷新页面后重选。", 404)
                job = app.jobs.create(user["username"], Path(slots[0]["path"]), slots[0]["name"], templates,
                                      prompt_id, str(data.get("resolution") or "480P"),
                                      int(data.get("duration") or 5), str(data.get("prompt") or ""),
                                      tags=data.get("tags") if isinstance(data.get("tags"), dict) else None,
                                      style_no=str(data.get("style_no") or ""),
                                      # 视频模型：前端选择器传值；空 = 跟随服务端默认（老前端零改动）。
                                      model=str(data.get("model") or ""),
                                      # 人物库：随任务落盘，混库在 choose/pick_by_ids 已拦。
                                      persona=persona,
                                      # 声音开关：默认 False（换装不出声），前端勾选后才传 true。
                                      audio=bool(data.get("audio")),
                                      audio_ref=audio_ref,
                                      admin=(user.get("role") == "admin"),
                                      images=slots)
                return self._json({"ok": True, "job": job}, 201)
            except (ValueError, TemplateError) as exc:
                return self._error(exc)

        def _cancel(self, job_id, user):
            job = app.jobs.get(job_id)
            if not job:
                return self._error("找不到该任务。", 404)
            if user.get("role") != "admin" and job.get("owner") != user.get("username"):
                return self._error("无权操作该任务。", 403)
            if not app.jobs.cancel(job_id):
                return self._error("该任务目前不能取消。", 409)
            return self._json({"ok": True})

        def _upload_file(self, upload_id, user):
            if not re.fullmatch(r"[a-f0-9]{32}", str(upload_id or "")):
                return self._error("找不到这张图片。", 404)
            try:
                meta = json.loads((app.upload_meta / f"{upload_id}.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return self._error("找不到这张图片。", 404)
            if user.get("role") != "admin" and meta.get("owner") != user.get("username"):
                return self._error("无权查看这张图片。", 403)
            path = relocate(meta.get("path"), app.settings.data_dir)
            if not path.is_file():
                return self._error("图片已失效，请重新上传。", 404)
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return self._send_file(path, mime, str(meta.get("name") or path.name))

        # ---------------------------------------------------------- PS 助手（去紫）
        def _ps_upload_meta(self, upload_id):
            """读 uploads/meta（不校验权限，调用方自己判 owner）。"""
            try:
                return json.loads((app.upload_meta / f"{upload_id}.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None

        def _ps_admin_upload(self, upload_id):
            """admin 兜底：读任意 owner 的 meta，并确认原图还在（普通用户走 resolve_upload）。"""
            meta = self._ps_upload_meta(upload_id)
            if not meta:
                return None
            path = relocate(meta.get("path"), app.settings.data_dir)
            if not path.is_file():
                return None
            meta = dict(meta)
            meta["path"] = str(path)
            return meta

        def _ps_depurple(self, data, user):
            """去紫：原图 + 强度 → 落盘 PNG，返回前后色偏统计。同参数重复调用直接命中侧车。"""
            upload_id = str(data.get("upload_id") or "").strip()
            if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
                return self._error("请先上传一张图片。", 400)
            try:
                strength = depurple.parse_strength(data.get("strength"))
            except ValueError as exc:
                return self._error(str(exc), 400)
            if not depurple.available():
                return self._error("PS 助手暂不可用：缺少 numpy，装好依赖后重启服务。", 503)
            # resolve_upload 严格按 owner 匹配：别人的图一律当不存在，不泄露 id 是否有效。
            meta = app.resolve_upload(upload_id, user["username"])
            if not meta and user.get("role") == "admin":
                meta = self._ps_admin_upload(upload_id)
            if not meta:
                return self._error("找不到这张图片。", 404)
            source = Path(meta["path"])
            if not source.is_file():
                return self._error("原图已失效，请重新上传。", 404)
            out = _ps_path(app.settings.data_dir, upload_id, strength)

            cached = depurple.read_cached(out, source)
            hit = cached is not None
            stats = cached
            if stats is None:
                with _PS_LOCK:
                    # 等锁期间可能已有人跑完同一张图，进锁后再查一次，别重复算
                    stats = depurple.read_cached(out, source)
                    hit = stats is not None
                    if stats is None:
                        try:
                            stats = depurple.process_file(source, out, strength)
                        except depurple.DepurpleError as exc:
                            self.log_message("%s -> %s: %s", self.path, exc.status, exc)
                            return self._error(str(exc), exc.status)
                        except MemoryError:
                            self.log_message("%s -> 500: MemoryError", self.path)
                            return self._error(
                                "内存不足：这张图太大，服务端算不下去。请先把长边缩到 3000 像素左右再试。",
                                500,
                            )
                        except (OSError, ValueError) as exc:
                            self.log_message("%s -> 500: %s", self.path, exc)
                            return self._error(f"处理失败：{exc}", 500)
            response = {
                "ok": True,
                "upload_id": upload_id,
                "strength": stats.get("strength", strength),
                "width": stats.get("width"),
                "height": stats.get("height"),
                "name": str(meta.get("name") or ""),
                "url": f"/api/ps/result/{upload_id}?strength={strength}&v={int(time.time() * 1000)}",
                "download_url": f"/api/ps/result/{upload_id}?strength={strength}&download=1",
                "cast_before": stats.get("cast_before"),
                "cast_after": stats.get("cast_after"),
                "anchors": stats.get("anchors"),
                "elapsed_ms": stats.get("elapsed_ms"),
                "cached": hit,
            }
            return self._json(response)

        def _ps_result(self, upload_id, query, user):
            """取去紫结果 PNG：inline 给 <img>，download=1 给附件下载。"""
            if not re.fullmatch(r"[a-f0-9]{32}", str(upload_id or "")):
                return self._error("找不到这张图片。", 404)
            try:
                strength = depurple.parse_strength(query.get("strength", [""])[0])
            except ValueError as exc:
                return self._error(str(exc), 400)
            meta = self._ps_upload_meta(upload_id)
            if not meta:
                return self._error("找不到这张图片。", 404)
            if user.get("role") != "admin" and meta.get("owner") != user.get("username"):
                return self._error("找不到这张图片。", 404)
            path = _ps_path(app.settings.data_dir, upload_id, strength)
            if not path.is_file():
                return self._error("这张图还没有生成去紫版本。", 404)
            download = str(query.get("download", ["0"])[0]).lower() in ("1", "true", "yes")
            name = _ps_out_name(str(meta.get("name") or ""), strength)
            return self._send_file(path, "image/png", name,
                                   inline=not download, attachment=download)

        # ---------------------------------------------------------- 生图（老张 API）
        def _imagegen_list(self, query, user):
            try:
                limit = int(str(query.get("limit", ["40"])[0] or ""))
            except (TypeError, ValueError):
                limit = 40
            return self._json({
                "ok": True,
                "items": app.imagegen.list_tasks(user, limit=limit),
                "configured": app.imagegen.configured,
                "reason": app.imagegen.unconfigured_reason(),
            })

        def _imagegen_detail(self, task_id, user):
            try:
                task = app.imagegen.get_record(task_id, user)
            except ImageGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "task": task})

        def _imagegen_create(self, data, user):
            # 参考图复用 /api/uploads 的 upload_id：先让前端逐张上传拿到 id，再建任务。
            # 顺序即模型看到的「图1、图2…」，所以这里不做任何重排。
            slots, error = self._resolve_image_slots(data, user, allow_empty=True)
            if slots is None:
                return error
            try:
                task = app.imagegen.create_task(user, data, slots)
            except ImageGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "task": task}, 201)

        def _imagegen_file(self, task_id, raw_index, query, user, *, reference=False):
            if not re.fullmatch(r"[a-f0-9]{32}", str(task_id or "")):
                return self._error("找不到这张图片。", 404)
            try:
                index = int(str(raw_index or ""))
            except (TypeError, ValueError):
                return self._error("找不到这张图片。", 404)
            try:
                path, name = app.imagegen.image_file(task_id, index, user, reference=reference)
            except ImageGenError as exc:
                return self._error(str(exc), exc.status)
            download = str(query.get("download", ["0"])[0]).lower() in ("1", "true", "yes")
            mime = mimetypes.guess_type(path.name)[0] or "image/png"
            return self._send_file(path, mime, name, inline=not download, attachment=download)

        def _imagegen_delete(self, task_id, user):
            try:
                app.imagegen.delete_task(task_id, user)
            except ImageGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True})

        # ---------------------------------------------------------- 自由视频（通用 wan3.0）
        def _videogen_list(self, query, user):
            try:
                limit = int(str(query.get("limit", ["40"])[0] or ""))
            except (TypeError, ValueError):
                limit = 40
            return self._json({
                "ok": True,
                "items": app.videogen.list_tasks(user, limit=limit),
                "configured": app.videogen.configured,
                "reason": app.videogen.unconfigured_reason(),
            })

        def _videogen_detail(self, task_id, user):
            try:
                task = app.videogen.get_record(task_id, user)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "task": task})

        def _videogen_create(self, data, user):
            # 参考图复用 /api/uploads 的 upload_id（顺序即「图1、图2…」）；
            # 参考视频/音频先走 /api/videogen/upload 拿 upload_id，这里只做引用。
            # 上限按 UPLOAD_IMAGE_CAP（50）放行：批量链路的 10 张限制不适用于本 tab。
            slots, error = self._resolve_image_slots(data, user, allow_empty=True,
                                                     max_slots=UPLOAD_IMAGE_CAP)
            if slots is None:
                return error
            try:
                task = app.videogen.create_task(user, data, slots)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "task": task}, 201)

        def _videogen_upload(self, user):
            """接收一段参考视频/音频（原始字节流）：边收边写临时文件，再交管理器校验登记。"""
            def reject(message, status=400):
                self.log_message("videogen upload rejected [%s]: %s", status, message)
                return self._error(message, status)

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            if length <= 0:
                return reject("请选择要上传的素材。", 400)
            kind = str(self.headers.get("X-Kind") or "").strip().lower()
            if kind not in ("video", "audio"):
                return reject("素材类型无效。", 400)
            limit_mb = 100 if kind == "video" else 15
            if length > limit_mb * 1024 * 1024:
                return reject(f"单个{'视频' if kind == 'video' else '音频'}不能超过 {limit_mb}MB。", 413)
            raw_name = urllib.parse.unquote(self.headers.get("X-File-Name", ""))
            filename = Path(raw_name).name or ("reference.mp4" if kind == "video" else "reference.mp3")
            suffix = Path(filename).suffix.lower()
            allowed = {".mp4", ".mov", ".m4v"} if kind == "video" else {".wav", ".mp3"}
            if suffix not in allowed:
                return reject("视频只收 mp4/mov/m4v，音频只收 wav/mp3。", 400)
            folder = app.settings.data_dir / "videogen" / "tmp"
            folder.mkdir(parents=True, exist_ok=True)
            temp = folder / f"{uuid.uuid4().hex}{suffix}"
            remaining = length
            try:
                with temp.open("wb") as handle:
                    while remaining > 0:
                        chunk = self.rfile.read(min(256 * 1024, remaining))
                        if not chunk:
                            raise ConnectionError("连接中断，文件未传完")
                        handle.write(chunk)
                        remaining -= len(chunk)
                item = app.videogen.add_upload(user, temp, filename, kind)
            except ConnectionError as exc:
                return reject(f"接收文件失败：{exc}", 400)
            except OSError as exc:
                return reject(f"保存文件失败：{exc}", 400)
            except VideoGenError as exc:
                return reject(str(exc), exc.status)
            finally:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
            return self._json({"ok": True, "upload": item}, 201)

        def _videogen_file(self, task_id, raw_index, query, user):
            if not re.fullmatch(r"[a-f0-9]{32}", str(task_id or "")):
                return self._error("找不到这条视频。", 404)
            try:
                index = int(str(raw_index or ""))
            except (TypeError, ValueError):
                return self._error("找不到这条视频。", 404)
            try:
                path, name = app.videogen.video_file(task_id, index, user)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            download = str(query.get("download", ["0"])[0]).lower() in ("1", "true", "yes")
            return self._send_file(path, "video/mp4", name, inline=not download, attachment=download)

        def _videogen_ref(self, task_id, kind, raw_index, query, user):
            if not re.fullmatch(r"[a-f0-9]{32}", str(task_id or "")):
                return self._error("找不到这个素材。", 404)
            try:
                index = int(str(raw_index or ""))
            except (TypeError, ValueError):
                return self._error("找不到这个素材。", 404)
            try:
                path, name = app.videogen.reference_file(task_id, kind, index, user)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            download = str(query.get("download", ["0"])[0]).lower() in ("1", "true", "yes")
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return self._send_file(path, mime, name, inline=not download, attachment=download)

        def _videogen_cancel(self, task_id, user):
            try:
                task = app.videogen.cancel_task(task_id, user)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, "task": task})

        def _videogen_delete(self, task_id, user):
            try:
                app.videogen.delete_task(task_id, user)
            except VideoGenError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True})

        # ---------------------------------------------------------- 批次
        def _batch_create(self, data, user):
            problem = self._persona_problem(data.get("persona"))
            if problem:
                return self._error(*problem)
            if not _persona_id(data.get("persona")):
                # 老前端不传 persona：落到默认库，别让一个批次混两个人
                data = {**data, "persona": _default_persona(app)}
            try:
                batch = app.batches.create(user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, "batch": batch}, 201)

        def _batch_image(self, batch_id, data, user):
            try:
                result = app.batches.set_image(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result})

        def _batch_images(self, batch_id, data, user):
            """锁定后唯一可写图的入口：op=add 追加细节图 / remove 删除细节图 /
            replace 更换定妆图（留 image_changes 记录）。"""
            op = str(data.get("op") or "").strip()
            try:
                if op == "add":
                    result = app.batches.add_images(batch_id, user, data)
                elif op == "remove":
                    result = app.batches.remove_images(batch_id, user, data)
                elif op == "replace":
                    result = app.batches.replace_primary_image(batch_id, user, data)
                else:
                    return self._error("op 只能是 add / remove / replace。", 400)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result})

        def _batch_candidates(self, batch_id, data, user):
            try:
                result = app.batches.candidates(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result})

        def _batch_selection(self, batch_id, data, user):
            try:
                result = app.batches.selection(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result})

        def _batch_lock(self, batch_id, data, user):
            try:
                batch = app.batches.lock(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, "batch": batch})

        def _batch_produce(self, batch_id, data, user):
            try:
                result = app.batches.produce(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result}, 201)

        def _batch_retry(self, batch_id, data, user):
            try:
                result = app.batches.retry_failed(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result}, 201)

        def _batch_rerun(self, batch_id, data, user):
            """POST /api/batches/{id}/rerun {template_ids:[...]}：批次内快捷重跑勾选的模板。

            与 produce / retry-failed 同一套提交路径，唯一区别是条目按模板号选、不看原状态，
            所以已完成的条目也能再跑一次（二次计费，前端负责确认）。
            """
            try:
                result = app.batches.rerun(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result}, 201)

        def _batch_recheck(self, batch_id, user):
            """POST /api/batches/{id}/recheck：把该批次里所有超时 job 按原 taskId 查一遍。

            只查询不提交，立即返回 202；前端轮询批次详情，成功条目由 _heal_items 转 done。
            """
            try:
                result = app.batches.recheck_timeouts(batch_id, user)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result}, 202)

        def _batch_close(self, batch_id, user):
            try:
                batch = app.batches.close(batch_id, user)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, "batch": batch})

        def _batch_prompt(self, batch_id, data, user):
            """POST /api/batches/{id}/prompt：锁定后仍可改提示词（见 batches.update_prompt）。"""
            try:
                batch = app.batches.update_prompt(batch_id, user, data)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, "batch": batch})

        def _batch_delete(self, batch_id, user):
            """DELETE /api/batches/{id}：只删批次 JSON，不动 output/jobs 里的视频。"""
            try:
                result = app.batches.delete(batch_id, user)
            except BatchError as exc:
                return self._error(_redact(str(exc)), exc.status)
            return self._json({"ok": True, **result})

        # ---------------------------------------------------------- 款号定妆图对照表
        def _style_board(self):
            try:
                payload = app.style_board.snapshot(app.prompts)
            except Exception as exc:            # 目录权限/编码异常等，别把栈丢给浏览器
                self.log_message("style board failed: %s", exc)
                return self._error("对照表读取失败，请确认数据源目录可读。", 500)
            if app.style_board_warning:
                payload["warning"] = app.style_board_warning
            return self._json(payload)

        def _style_board_image(self, batch_id, raw_index):
            try:
                index = int(str(raw_index or ""))
            except ValueError:
                return self._error("找不到这张图片。", 404)
            hit = app.style_board.image(batch_id, index)
            if not hit:
                return self._error("找不到这张图片。", 404)
            path, name = hit
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return self._send_file(path, mime, name, inline=True)

        def _batch_list(self, query, user):
            scope = query.get("scope", ["mine"])[0]
            all_users = scope == "all"
            if all_users and user.get("role") != "admin":
                return self._error("此操作需要管理员权限。", 403)
            owner = str((query.get("owner", [""])[0] or "")).strip()
            return self._json({"ok": True, "batches": app.batches.list_for(user, all_users, owner)})

        def _batch_detail(self, batch_id, query, user):
            item_state = query.get("item_state", [""])[0]
            try:
                batch, items = app.batches.detail(batch_id, user, item_state)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, "batch": batch, "items": items})

        def _batch_zip(self, batch_id, query, user):
            """整批下载。?probe=1 只回可下载数量，让前端先确认再触发原生下载，
            免得后端报错时浏览器把一段 JSON 当成 zip 存下来。
            """
            try:
                info = app.batches.batch_videos(batch_id, user)
            except BatchError as exc:
                return self._error(exc, exc.status)
            if str((query.get("probe", [""])[0] or "")).strip() == "1":
                return self._json({
                    "ok": True, "count": len(info["files"]),
                    "batch_no": info["batch_no"],
                    "download_url": (f"/api/batches/"
                                     f"{urllib.parse.quote(info['id'])}/files.zip"),
                })
            if not info["files"]:
                return self._error("暂时没有可下载的视频。", 404)
            label = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", info["batch_no"]).strip("-")[:60]
            try:
                path = app.batches.zip_path(batch_id, user, info["files"])
            except BatchError as exc:
                return self._error(exc, exc.status)
            try:
                return self._send_file(path, "application/zip",
                                       f"{label or info['id']}.zip")
            finally:
                _remove_quiet(path)

        def _batch_archive_zip(self, batch_id, query, user):
            """批次档案 ZIP。?probe=1 只回图片数量，避免浏览器把错误 JSON 存成 zip。"""
            probe = str((query.get("probe", [""])[0] or "")).strip() == "1"
            try:
                if probe:
                    info = app.batches.archive_info(batch_id, user)
                    return self._json({
                        "ok": True,
                        "count": int(info.get("image_count") or 0),
                        "batch_no": info.get("batch_no") or "",
                        "ready": bool(info.get("ready")),
                        "size_bytes": int(info.get("size_bytes") or 0),
                        "download_url": (f"/api/batches/"
                                         f"{urllib.parse.quote(str(info.get('id') or batch_id))}"
                                         f"/archive.zip"),
                    })
                result = app.batches.archive_zip(batch_id, user)
            except BatchError as exc:
                return self._error(exc, exc.status)
            label = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-",
                           str(result.get("batch_no") or "")).strip("-")[:60]
            try:
                return self._send_file(result["path"], "application/zip",
                                       f"{label or batch_id}_档案.zip")
            finally:
                _remove_quiet(result["path"])

        def _batch_zip_start(self, batch_id, user, data=None):
            """建一个整批打包任务：后台线程逐条写 zip，前端轮询进度。

            不在请求里同步打包的原因见 app/web/batch_zip.py 顶部：几十条视频就是
            几个 GB，同步响应期间浏览器只有一个转圈，用户会以为「点了没反应」。

            data.run = N 时只打这一轮（历史页轮次条上的「下载本批」）；不带则打整批。
            两种范围各自登记一个任务，互不复用（见 BatchZipManager.start 的 scope）。
            """
            run_no = 0
            if isinstance(data, dict):
                try:
                    run_no = max(0, int(data.get("run") or 0))
                except (TypeError, ValueError):
                    run_no = 0
            try:
                info = app.batches.batch_videos(batch_id, user, run_no)
            except BatchError as exc:
                return self._error(exc, exc.status)
            if not info["files"]:
                return self._error("这一批暂时没有可下载的视频。" if run_no
                                   else "暂时没有可下载的视频。", 404)
            label = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", info["batch_no"]).strip("-")[:60]
            if run_no:
                # 打包出的文件名要能一眼看出是第几批：<款号>-<批次号>-第3批-N条-时间.zip
                label = f"{label}-第{run_no}批" if label else f"第{run_no}批"
            try:
                task = app.batch_zip.start(info["id"], label or info["id"], info["files"],
                                           owner=str(user.get("username") or ""),
                                           admin=user.get("role") == "admin",
                                           scope=f"run:{run_no}" if run_no else "batch")
            except BatchZipError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **task})

        def _batch_zip_status(self, token, user):
            task = app.batch_zip.status(token, user)
            if task is None:
                return self._error("打包任务不存在或已过期，请重新下载。", 404)
            return self._json({"ok": True, **task})

        def _batch_zip_file(self, token, user):
            """下载打完的 zip；还没打完给 409，前端据此继续轮询（不会把 JSON 存成 zip）。"""
            path = app.batch_zip.path_of(token, user)
            if path is None:
                task = app.batch_zip.status(token, user)
                if task is None:
                    return self._error("打包任务不存在或已过期，请重新下载。", 404)
                return self._error("还在打包中，请稍候。", 409)
            return self._send_file(path, "application/zip",
                                   app.batch_zip.zip_name(token))

        # ---------------------------------------------------------- 历史分组
        def _history_groups(self, query, user):
            scope = query.get("scope", ["mine"])[0]
            all_users = scope == "all"
            if all_users and user.get("role") != "admin":
                return self._error("此操作需要管理员权限。", 403)
            owner = str((query.get("owner", [""])[0] or "")).strip()
            group_by = str((query.get("group_by", [""])[0] or "")).strip()
            lane = str((query.get("lane", [""])[0] or "")).strip().lower()
            if lane not in ("small", "big"):
                lane = ""
            groups = app.batches.history_groups(user, all_users, owner, group_by, lane)
            # 空批次（还没有任何生产记录）不生成一个点不开的分组，只给个计数：
            # 否则「大批量生产」里 4 个批次、历史里只看到 1 个，会以为数据丢了。
            # 只按「有没有 job 的 batch_ref 指向它」算，与分组方式/lane 无关：
            # 按账户或日期分组时根本没有批次卡片，不能把有生产的批次也谎报成空。
            with app.batches.mutex:
                visible = app.batches.batches
                if not all_users:
                    visible = {k: v for k, v in visible.items()
                               if v.get("owner") == user.get("username")}
                elif owner:
                    visible = {k: v for k, v in visible.items() if v.get("owner") == owner}
                used = {str(job.get("batch_ref") or "")
                        for job in (app.jobs.jobs.values() if app.jobs else ())}
                empty_batches = sum(1 for key in visible if key not in used)
            return self._json({"ok": True, "groups": groups,
                               "empty_batches": empty_batches})

        def _history_items(self, key, query, user):
            try:
                offset = int(query.get("offset", ["0"])[0] or 0)
                limit = int(query.get("limit", ["200"])[0] or 200)
            except (TypeError, ValueError):
                return self._error("分页参数无效。", 400)
            owner = str((query.get("owner", [""])[0] or "")).strip()
            # 明细必须跟着列表的「只看我的 / 全部用户」走：管理员看自己时，
            # 分组卡片只统计自己的 job，明细也要只列自己的，否则点开数字对不上。
            scope = str((query.get("scope", [""])[0] or "")).strip()
            all_users = None
            if scope == "all":
                if user.get("role") != "admin":
                    return self._error("此操作需要管理员权限。", 403)
                all_users = True
            elif scope == "mine":
                all_users = False
            lane = str((query.get("lane", [""])[0] or "")).strip().lower()
            if lane not in ("small", "big"):
                lane = ""
            try:
                result = app.batches.history_items(key, user, offset, limit, owner,
                                                   all_users, lane)
            except BatchError as exc:
                return self._error(exc, exc.status)
            return self._json({"ok": True, **result})

        @staticmethod
        def _day(value):
            """YYYY-MM-DD → 当天 0 点时间戳；非法输入按"不限"处理。"""
            text = str(value or "").strip()
            if not text:
                return None
            try:
                return time.mktime(time.strptime(text, "%Y-%m-%d"))
            except ValueError:
                return None

        def _admin_usage(self, query):
            owner = str((query.get("owner", [""])[0] or "")).strip()
            start = self._day(query.get("from", [""])[0])
            end = self._day(query.get("to", [""])[0])
            if end is not None:
                end += 86400          # 含结束当天
            data = app.jobs.usage_for(start, end, owner)
            data.update({"ok": True, "owner": owner,
                         "from": query.get("from", [""])[0],
                         "to": query.get("to", [""])[0]})
            return self._json(data)

        def _admin_archive_search(self, query):
            """按款号搜云端归档：先查本机任务账本（cos_key），空了再按路径前缀列举兜底。"""
            style = str((query.get("style", [""])[0] or "")).strip()
            if not style:
                return self._error("请输入要搜索的款号。")
            if len(style) > 60:
                return self._error("款号过长。")
            needle = style.lower()
            entries: list[dict] = []
            seen: set[str] = set()
            for job in app.jobs.jobs.values():
                tags = job.get("tags") if isinstance(job.get("tags"), dict) else {}
                values = {str(v).strip().lower() for v in tags.values() if str(v).strip()}
                legacy = str(job.get("style_no") or "").strip().lower()
                if legacy:
                    values.add(legacy)
                if needle not in values:
                    continue
                for rec in job.get("records") or []:
                    key = str(rec.get("cos_key") or "").strip()
                    if not key or key in seen or str(rec.get("status")) != "success":
                        continue
                    seen.add(key)
                    entries.append({
                        "key": key,
                        "job_id": job.get("id"),
                        "record_id": rec.get("id"),
                        "template_id": rec.get("id"),
                        "owner": job.get("owner"),
                        "batch_ref": job.get("batch_ref"),
                        "created_at": rec.get("finished_at") or job.get("finished_at") or job.get("created_at"),
                    })
            source = "ledger"
            if not entries:
                # 兜底：账本没记上（老数据/归档异常）就按路径规则列举，款号是路径中的一段。
                try:
                    store = app.output_store()
                except Exception as exc:  # noqa: BLE001
                    return self._error(f"云端归档不可用：{exc}", 503)
                if store is not None:
                    try:
                        listed = store.list_prefix(f"{store.cfg.clean_prefix()}/output/", limit=5000)
                    except Exception as exc:  # noqa: BLE001
                        return self._error(f"云端列举失败：{exc}", 502)
                    for row in listed:
                        key = str(row.get("key") or "")
                        segments = key.split("/")
                        if needle in (segment.lower() for segment in segments[:-1]):
                            entries.append({
                                "key": key, "size": int(row.get("size") or 0),
                                "job_id": "", "record_id": "", "template_id": "",
                                "owner": "", "batch_ref": "",
                                "created_at": None,
                            })
                    source = "cos"
            with app.batches.mutex:
                for entry in entries:
                    ref = str(entry.get("batch_ref") or "")
                    batch = app.batches.batches.get(ref) if ref else None
                    entry["batch_no"] = str((batch or {}).get("batch_no") or "")
            entries.sort(key=lambda row: (row.get("created_at") or 0), reverse=True)
            return self._json({"ok": True, "style": style, "source": source,
                               "entries": entries, "total": len(entries)})

        def _admin_archive_sign(self, data):
            """给选中的云端对象批量签 7 天下载链接（COS 永久密钥签名上限）。"""
            raw_keys = data.get("keys")
            if not isinstance(raw_keys, list) or not raw_keys:
                return self._error("请先勾选要生成链接的视频。")
            keys = []
            for item in raw_keys[:500]:
                key = str(item or "").strip().lstrip("/")
                if key and ".." not in key.split("/") and key not in keys:
                    keys.append(key)
            if not keys:
                return self._error("没有可用的对象路径。")
            try:
                store = app.output_store()
            except Exception as exc:  # noqa: BLE001 - 凭证/配置问题都归到这里
                return self._error(f"云端归档不可用：{exc}", 503)
            if store is None:
                return self._error("云端归档未启用，无法生成下载链接。", 503)
            expires = 7 * 24 * 3600
            links: list[dict] = []
            failed: list[dict] = []
            deadline = time.time() + expires
            for key in keys:
                try:
                    links.append({"key": key, "url": store.sign_url(key, expires),
                                  "expires_at": deadline})
                except Exception as exc:  # noqa: BLE001
                    failed.append({"key": key, "error": str(exc)[:200]})
            # 直链交给同事后才会产生外网下行；字节数在本机看不到，只记「签了多少条」，
            # 让报表至少知道这条渠道有没有在用，不至于凭空漏掉一笔。
            traffic.record("archive", 0, n=len(links), m="link")
            return self._json({"ok": True, "links": links, "failed": failed,
                               "expires_at": deadline})

        def _admin_archive_zip_start(self, data):
            """建一个「打包下载 ZIP」任务：后台线程逐条从成品桶拉流写包，前端轮询进度。

            不在这里同步打包的原因见 app/web/archive_zip.py 顶部：几十秒到几分钟的
            同步响应只会让浏览器一直转圈，和「点了没反应」没区别。
            """
            try:
                store = app.output_store()
            except Exception as exc:  # noqa: BLE001 - 凭证/配置问题都归到这里
                return self._error(f"云端归档不可用：{exc}", 503)
            try:
                task = app.archive_zip.start(store, data.get("keys"), str(data.get("style") or ""))
            except ArchiveZipError as exc:
                return self._error(str(exc), exc.status)
            return self._json({"ok": True, **task})

        def _admin_archive_zip_get(self, token, status_only=False):
            """轮询进度（/status）或下载成品 zip；还没打完时给 409，前端据此继续轮询。"""
            task = app.archive_zip.status(token)
            if task is None:
                return self._error("打包任务不存在或已过期，请重新打包。", 404)
            if status_only:
                return self._json({"ok": True, **task})
            if task["state"] != "ready":
                message = task.get("error") or ("正在打包，请稍候。" if task["state"] == "building"
                                                else "打包失败。")
                return self._json({"ok": False, "error": message, **task}, 409)
            path = app.archive_zip.path_of(token)
            if path is None:
                return self._error("打包文件已被清理，请重新打包。", 404)
            return self._send_file(path, "application/zip", app.archive_zip.zip_name(token))

        def _account_work(self, owner, query, csv_mode=False):
            """某账户的逐条工作明细：哪个视频、什么时候、多少计费秒、多少钱。"""
            start = self._day(query.get("from", [""])[0])
            end = self._day(query.get("to", [""])[0])
            if end is not None:
                end += 86400          # 含结束当天
            status = str((query.get("status", [""])[0] or "")).strip()
            if status not in {"", "success", "failed", "invalid", "expired", "canceled", "running"}:
                status = ""
            try:
                offset = int(query.get("offset", ["0"])[0] or 0)
                limit = int(query.get("limit", ["100"])[0] or 100)
            except (TypeError, ValueError):
                return self._error("分页参数无效。", 400)
            data = app.jobs.work_for(owner, start, end, status, offset, limit, page=not csv_mode)
            with app.batches.mutex:
                for item in data["items"]:
                    ref = str(item.get("batch_ref") or "")
                    batch = app.batches.batches.get(ref) if ref else None
                    item["batch_no"] = str((batch or {}).get("batch_no") or "")
                    # 老 job 没落 category：按所属批次兜底（批次已删就真的不知道了），
                    # 仍为空则归「未分类」——与 usage_for 的分类口径完全一致。
                    item["category"] = (str(item.get("category") or "").strip()
                                        or str((batch or {}).get("category") or "").strip()
                                        or UNCATEGORIZED)
            if not csv_mode:
                data.update({"ok": True, "status": status,
                             "from": query.get("from", [""])[0],
                             "to": query.get("to", [""])[0]})
                return self._json(data)
            return self._send_account_csv(owner, data)

        def _send_account_csv(self, owner, data):
            def _csv_safe(value):
                # 模板名可来自普通用户上传的文件名：= + - @ 开头的单元格会被 Excel
                # 当公式执行（DDE 下载、命令注入）。前置 ' 使其按文本处理。
                text = str(value)
                if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
                    return "'" + text
                return text

            labels = {"success": "成功", "failed": "失败", "invalid": "无效",
                      "expired": "过期", "canceled": "已取消", "running": "进行中"}
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            cost_labels = {"record": "实测", "derived": "按当前单价回算", "missing": ""}
            writer.writerow(["时间", "批次号", "任务分类", "模板ID", "模板名称", "状态",
                             "计费秒", "预估金额(元)", "金额来源", "分辨率", "输出时长(秒)", "任务ID"])
            for item in data["items"]:
                created = float(item.get("created_at") or 0)
                writer.writerow([
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created)) if created else "",
                    _csv_safe(item.get("batch_no") or ""),
                    _csv_safe(item.get("category") or UNCATEGORIZED),
                    _csv_safe(item.get("template_id") or ""),
                    _csv_safe(item.get("template_name") or ""),
                    _csv_safe(labels.get(str(item.get("status")), str(item.get("status") or ""))),
                    item.get("billable_seconds") if item.get("billable_seconds") is not None else "",
                    item.get("estimated_cost") if item.get("estimated_cost") is not None else "",
                    _csv_safe(cost_labels.get(str(item.get("cost_source")), "")),
                    _csv_safe(item.get("resolution") or ""),
                    item.get("duration") if item.get("duration") is not None else "",
                    _csv_safe(item.get("job_id") or ""),
                ])
            # BOM 让 Excel 直接认出 UTF-8，避免中文乱码
            raw = ("\ufeff" + buffer.getvalue()).encode("utf-8")
            return self._send_bytes(raw, "text/csv; charset=utf-8",
                                    f"account-{owner}-work.csv")

        def _admin_add_user(self, data):
            username = str(data.get("username") or "").strip()
            password = str(data.get("password") or "")
            role = str(data.get("role") or "user")
            if not _safe_user_name(username):
                return self._error("账号请使用 2–32 位字母、数字、下划线、点或短横线。")
            if username in app.settings.users:
                return self._error("账号已存在。", 409)
            if len(password) < 8:
                return self._error("密码至少需要 8 位。")
            if role not in ("user", "admin"):
                return self._error("用户角色无效。")
            with app._web_lock:
                app.settings.users[username] = {**make_password(password), "role": role,
                                                "enabled": True, "version": 1, "expires": ""}
                app.persist_web()
            return self._json({"ok": True, "username": username}, 201)

        def _admin_reset_user(self, username, data):
            user = app.settings.users.get(username)
            password = str(data.get("password") or "")
            if not user:
                return self._error("账号不存在。", 404)
            if len(password) < 8:
                return self._error("新密码至少需要 8 位。")
            with app._web_lock:
                user.update(make_password(password))
                user["version"] = int(user.get("version", 1)) + 1
                app.persist_web()
            return self._json({"ok": True})

        def _admin_set_quota(self, username, data):
            """POST /api/admin/users/{name}/quota {quota: 条数}。
            0 = 不限。只改 quota 字段，不 bump version（不能把人踢下线）。"""
            user = app.settings.users.get(username)
            if not user:
                return self._error("账号不存在。", 404)
            raw = data.get("quota")
            try:
                quota = int(raw)
            except (TypeError, ValueError):
                return self._error("上限必须是 0 以上的整数（0 表示不限）。")
            if not 0 <= quota <= 1_000_000:
                return self._error("上限必须是 0–1000000 的整数（0 表示不限）。")
            with app._web_lock:
                user["quota"] = quota
                app.persist_web()
            used = app.jobs.videos_used(username)
            note = (f"该账户已用 {used} 条，新上限即时生效。" if quota
                    else f"该账户已用 {used} 条，已改为不限。")
            return self._json({"ok": True, "username": username, "quota": quota,
                               "used": used, "note": note})

        def _admin_disable_user(self, username, actor):
            user = app.settings.users.get(username)
            if not user:
                return self._error("账号不存在。", 404)
            if username == actor.get("username"):
                return self._error("不能停用当前登录的管理员账号。", 409)
            if user.get("role") == "admin" and user.get("enabled", True):
                admins = [u for u in app.settings.users.values() if u.get("role") == "admin" and u.get("enabled", True)]
                if len(admins) <= 1:
                    return self._error("至少保留一个可用管理员。", 409)
            with app._web_lock:
                user["enabled"] = False
                user["version"] = int(user.get("version", 1)) + 1
                app.persist_web()
            return self._json({"ok": True})

        def _admin_enable_user(self, username):
            user = app.settings.users.get(username)
            if not user:
                return self._error("账号不存在。", 404)
            with app._web_lock:
                user["enabled"] = True
                user["version"] = int(user.get("version", 1)) + 1
                app.persist_web()
            return self._json({"ok": True})

        def _admin_delete_user(self, username, actor):
            """DELETE /api/admin/users/{name}：彻底移除账号（区别于停用）。

            用户记录删掉后，SessionSigner.verify 在 users 里查不到人，该账号的
            所有会话立即失效，无需另建黑名单。
            """
            if username not in app.settings.users:
                return self._error("账号不存在。", 404)
            if username == actor.get("username"):
                return self._error("不能删除当前登录的账号。", 409)
            with app._web_lock:
                del app.settings.users[username]
                app.persist_web()
            return self._json({"ok": True, "username": username})

        def _rerun_config(self, job_id, query, user):
            """历史行「重跑」取原始配置：只回浏览器填表要用的字段，不暴露磁盘路径。

            一条历史记录 = 一个 job 里的一个模板。图片给的是 upload_id + 可访问标记，
            前端用它们直接填小批量页的槽位（提交时走原有 /api/jobs，不必重新上传）。
            available=False 表示元数据/文件已丢失、或图片属于别的账号，前端会留空让用户重传。
            """
            # jobs.get()/public() 是给列表用的脱敏白名单，不含 prompt/images/templates，
            # 这里必须读内部原始记录（只读拷贝，下面仍然只挑必要字段下发）。
            with app.jobs.lock:
                raw_job = app.jobs.jobs.get(job_id)
                job = dict(raw_job) if raw_job else None
            if not job:
                return self._error("找不到该任务。", 404)
            if user.get("role") != "admin" and job.get("owner") != user.get("username"):
                return self._error("无权操作该任务。", 403)
            job_owner = str(job.get("owner") or "")
            wanted = str((query or {}).get("template_id", [""])[0] or "").strip()
            ids = [str(item) for item in job.get("template_ids") or []]
            if wanted and wanted not in ids:
                return self._error("该场景不在这个任务里。", 404)
            template_id = wanted or (ids[0] if len(ids) == 1 else "")
            hit = next((tpl for tpl in job.get("templates") or []
                        if isinstance(tpl, dict) and str(tpl.get("id")) == template_id), {})
            images = []
            for slot in image_slots(job, app.settings.data_dir)[:MAX_IMAGE_SLOTS]:
                upload_id = str(slot.get("upload_id") or "")
                # 图片归属看的是**原任务**的 owner，不是当前登录名。管理员点别人
                # 账户的历史行重跑时，按 admin 去查会全部判失效（误报「图片已失效」
                # 且提交按钮被禁用），但 /api/uploads 本来就允许 admin 读任意账户的图。
                meta = app.resolve_upload(upload_id, job_owner) if upload_id else None
                images.append({
                    "upload_id": upload_id,
                    "name": str(slot.get("name") or ""),
                    "url": f"/api/uploads/{upload_id}" if meta else "",
                    "available": bool(meta),
                })
            tags = job.get("tags") if isinstance(job.get("tags"), dict) else {}
            return self._json({"ok": True, "config": {
                "job_id": job_id,
                "template_id": template_id,
                "template_name": str(hit.get("name") or ""),
                "images": images,
                "prompt": str(job.get("prompt") or ""),
                "prompt_id": str(job.get("prompt_id") or ""),
                "resolution": str(job.get("resolution") or "480P"),
                "duration": job.get("duration", 5),
                "tags": tags,
                # 老 v0.9.0 任务只有 style_no，没有 6 栏位 tags，前端兜底成「上衣」。
                "style_no": str(job.get("style_no") or ""),
                "owner": job_owner,
                # 管理员跨账户重跑：前端要提示「新任务算在你自己的账号下」。
                "cross_account": job_owner != str(user.get("username") or ""),
            }})

        def _job_detail(self, job_id, user):
            job = app.jobs.get(job_id, user.get("role") == "admin")
            if not job:
                return self._error("找不到该任务。", 404)
            if user.get("role") != "admin" and job.get("owner") != user.get("username"):
                return self._error("无权查看该任务。", 403)
            # 详情里要能看「这条任务用的提示词」与「属于第几批」：列表接口故意不带 prompt
            # （前端每 3.5 秒轮询列表，最多 4000 字的正文会把每次响应撑大），只在这里补。
            raw = (app.jobs.jobs.get(str(job_id)) or {}) if getattr(app.jobs, "jobs", None) else {}
            job["prompt"] = str(raw.get("prompt") or "")
            ref = str(job.get("batch_ref") or "")
            batch = (app.batches.batches.get(ref) if ref and getattr(app, "batches", None) else None)
            if isinstance(batch, dict):
                runs = app.batches.run_views(batch)
                for view in runs:
                    if str(view.get("job_id") or "") == str(job_id):
                        job["batch_run"] = {"no": view["no"], "total": len(runs),
                                            "prompt_changed": bool(view.get("prompt_changed"))}
                        break
                # 详情面板直接显示人可读的批次号（FXSC...），不是内部 batch_id（WEB-...）。
                job["batch_no"] = str(batch.get("batch_no") or "")
                job["batch_owner"] = str(batch.get("owner") or "")
                job["batch_state"] = str(batch.get("state") or "")
                job["image_changes"] = [dict(change) for change in
                                        (batch.get("image_changes") or []) if isinstance(change, dict)]
            # 记录行补模板名：模板后来下架/改名时，仍能看出这条视频对应哪个场景。
            names = {str(tpl.get("id")): str(tpl.get("name") or "")
                     for tpl in (job.get("templates") or []) if isinstance(tpl, dict)}
            for rec in job.get("records") or []:
                if not isinstance(rec, dict) or rec.get("template_name"):
                    continue
                rec["template_name"] = names.get(str(rec.get("id")), "")
            return self._json({"ok": True, "job": job})

        def _authorized_job(self, job_id, user):
            job = app.jobs.get(job_id, user.get("role") == "admin")
            if not job:
                return None
            if user.get("role") != "admin" and job.get("owner") != user.get("username"):
                return None
            return job

        def _job_log(self, job_id, user):
            job = self._authorized_job(job_id, user)
            if not job:
                return self._error("找不到该任务。", 404)
            return self._json({"ok": True, "lines": job.get("log_tail", [])})

        def _job_report(self, job_id, user):
            job = self._authorized_job(job_id, user)
            out = app.jobs.output_path(job_id)
            path = out / "report.csv" if out else None
            if not job or not path or not path.is_file():
                return self._error("报告暂不可下载。", 404)
            return self._send_file(path, "text/csv; charset=utf-8", f"{job_id}-report.csv")

        def _job_download(self, job_id, template_id, user, query=None):
            job = self._authorized_job(job_id, user)
            if not job:
                return self._error("找不到该任务。", 404)
            if template_id not in job.get("template_ids", []):
                return self._error("找不到该视频。", 404)
            rec = next((r for r in job.get("records", []) if str(r.get("id")) == template_id), None)
            out = app.jobs.output_path(job_id)
            path = out / f"{template_id}.mp4" if out else None
            if not rec or rec.get("status") != "success" or not path or not path.is_file():
                return self._error("视频还没有生成完成。", 404)
            # 只有「已有原片」的重跑版才加 CP 前缀：第一次补生产的条目照常用原名。
            cp = "CP-" if template_id in app.batches.rerun_duplicates(job_id) else ""
            # ?play=1 给 <video src> 用：媒体元素没法带 X-Playback 头，靠查询参数切成内联。
            inline = (self.headers.get("X-Playback") == "1"
                      or (query or {}).get("play") == ["1"])
            return self._send_file(path, "video/mp4", f"{job_id}-{cp}{template_id}.mp4",
                                   inline=inline)

        def _job_zip(self, job_id, user):
            job = self._authorized_job(job_id, user)
            out = app.jobs.output_path(job_id)
            if not job or not out or not out.is_dir():
                return self._error("暂时没有可下载的视频。", 404)
            zip_path = temp_zip_path(app.settings.data_dir, f"job-{job_id}")
            added = 0
            dups = app.batches.rerun_duplicates(job_id)
            try:
                with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    for tid in job.get("template_ids", []):
                        video = out / f"{tid}.mp4"
                        if video.is_file():
                            zf.write(video, f"{'CP-' if tid in dups else ''}{tid}.mp4")
                            added += 1
                    report = out / "report.csv"
                    if report.is_file():
                        zf.write(report, "report.csv")
            except OSError as exc:
                _remove_quiet(zip_path)
                return self._error(f"打包失败：{exc}", 500)
            # 空 zip 也有 22 字节 EOCD，用文件大小判空永远是假：要看真正写进去几个视频。
            if not added:
                _remove_quiet(zip_path)
                return self._error("暂时没有可下载的视频。", 404)
            try:
                return self._send_file(zip_path, "application/zip", f"{job_id}.zip")
            finally:
                _remove_quiet(zip_path)

        def _preview(self, template_id, allow_deprecated=False):
            response_started = False
            try:
                # 已弃用的视频仍允许预览，否则用户没法在恢复前确认是哪一条
                item = app.catalog.resolve(template_id, include_retired=allow_deprecated)
                url = str(item.get("url") or "")
                if not url and not item.get("key"):
                    return self._error("该视频尚未上传到云端，暂无预览。", 404)
                if not url and item.get("key"):
                    store = app.template_store()
                    if store is None:
                        return self._error("模板预览暂不可用。", 503)
                    url = store.sign_url(item["key"], 3600)
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    return self._error("模板预览地址无效。", 502)

                def fetch(target):
                    headers = {"User-Agent": "OutfitLocal/1"}
                    if self.headers.get("Range"):
                        headers["Range"] = self.headers["Range"]
                    req = urllib.request.Request(target, headers=headers)
                    try:
                        return urllib.request.urlopen(req, timeout=30)
                    except urllib.error.HTTPError as exc:
                        return exc

                response = fetch(url)
                status = getattr(response, "status", 200)
                # 上游偶发 5xx（签名刚过期 / COS 抖动）：有 key 就重签一次再试。
                # 日志里「206 / 502 / 206 / 206」正是同一条视频被多次 Range 拉取时
                # 其中一次失败，重试能消掉大部分这种黑帧。
                if status >= 500 and item.get("key"):
                    try:
                        store = app.template_store()
                        fresh = store.sign_url(item["key"], 3600) if store else ""
                    except Exception:
                        fresh = ""
                    if fresh and fresh != url:
                        try:
                            response.close()
                        except Exception:
                            pass
                        response = fetch(fresh)
                        status = getattr(response, "status", 200)
                self.send_response(status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "video/mp4"))
                for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
                    value = response.headers.get(header)
                    if value:
                        self.send_header(header, value)
                self.send_header("Cache-Control", "private, max-age=300")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                response_started = True
                # 数出真正转发出去的字节：浏览器播一次可能发多条 Range 请求，
                # 每条都记一笔（含连接中断时已送出的半截），这才是 COS 的计费字节。
                counter = traffic.CountingReader(response)
                try:
                    if self.command != "HEAD" and status < 400:
                        shutil.copyfileobj(counter, self.wfile, length=64 * 1024)
                finally:
                    traffic.record("preview", counter.count, tid=template_id, st=status,
                                   rng=1 if self.headers.get("Range") else 0,
                                   m=self.command)
                    response.close()
            except (TemplateError, OSError, urllib.error.URLError, RuntimeError) as exc:
                if response_started:
                    # 响应头已经发出去了，再写一次 HTTP 错误会把 JSON 混进视频流。
                    try:
                        self.log_message("preview stream aborted: %s", exc)
                    except Exception:
                        pass
                    return
                return self._error(f"模板预览失败：{exc}", 502)

        def _download_video(self, template_id):
            """把候选视频原样代理给浏览器下载（Content-Disposition: attachment）。"""
            try:
                # 已弃用的视频同样允许下载（与预览一致，恢复前也要能拿到文件）
                item = app.catalog.resolve(template_id, include_retired=True)
                url = str(item.get("url") or "")
                if not url and not item.get("key"):
                    return self._error("该视频尚未上传到云端，无法下载。", 404)
                if not url and item.get("key"):
                    store = app.template_store()
                    if store is None:
                        return self._error("下载暂不可用。", 503)
                    url = store.sign_url(item["key"], 3600)
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    return self._error("下载地址无效。", 502)
                req = urllib.request.Request(url, headers={"User-Agent": "OutfitLocal/1"})
                try:
                    response = urllib.request.urlopen(req, timeout=60)
                except urllib.error.HTTPError as exc:
                    response = exc
                status = getattr(response, "status", 200)
                filename = (str(item.get("name") or "").strip()
                            or str(item.get("relative_path") or "").strip()
                            or f"{template_id}.mp4")
                quoted = urllib.parse.quote(filename)
                self.send_response(status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "video/mp4"))
                for header in ("Content-Length", "Content-Range"):
                    value = response.headers.get(header)
                    if value:
                        self.send_header(header, value)
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                counter = traffic.CountingReader(response)
                try:
                    if self.command != "HEAD":
                        shutil.copyfileobj(counter, self.wfile, length=64 * 1024)
                finally:
                    traffic.record("download", counter.count, tid=template_id,
                                   st=status, m=self.command)
                    response.close()
            except (TemplateError, OSError, urllib.error.URLError, RuntimeError) as exc:
                return self._error(f"下载失败：{exc}", 502)

        def _index(self):
            """首页：注入界面默认模式。新版（Studio 单屏）只在开发版出现，生产强制经典版。

            为什么由服务端注入而不是前端猜：静态文件同一份发布到两区，前端拿不到
            「这是开发版还是生产版」；`index.html` 里留 `__UI_MODE__` 占位，
            这里按 `web.json → dev_mode` 替换成 studio / classic，首屏前就确定，
            不会闪屏，也不用把区名/端口写死进前端。生产同时不注入切换入口（见 modern.js）。
            """
            try:
                text = (static_root / "index.html").read_text(encoding="utf-8")
            except OSError:
                return self._error("页面不存在。", 404)
            mode = "studio" if app.settings.dev_mode else "classic"
            raw = text.replace("__UI_MODE__", mode).encode("utf-8")
            self._headers("text/html; charset=utf-8", len(raw), 200)
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _static(self, relative):
            target = (static_root / relative).resolve()
            try:
                target.relative_to(static_root.resolve())
            except ValueError:
                return self._error("页面不存在。", 404)
            if not target.is_file():
                return self._error("页面不存在。", 404)
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if mime.startswith("text/") or mime in ("application/javascript", "image/svg+xml"):
                mime += "; charset=utf-8"
            return self._send_file(target, mime, target.name, attachment=False)

        def _send_bytes(self, raw: bytes, mime: str, filename: str):
            quoted = urllib.parse.quote(filename)
            self._headers(mime, len(raw), 200,
                          {"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"})
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _send_file(self, path: Path, mime: str, filename: str, inline=False, attachment=True):
            size = path.stat().st_size
            start, end, status = 0, max(0, size - 1), 200
            range_header = self.headers.get("Range")
            if range_header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
                if not match or size == 0:
                    self._headers("text/plain", 0, 416, {"Content-Range": f"bytes */{size}"})
                    return
                first, last = match.groups()
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                else:
                    suffix = int(last or 0)
                    start = max(0, size - suffix)
                    end = size - 1
                if start >= size or end < start:
                    self._headers("text/plain", 0, 416, {"Content-Range": f"bytes */{size}"})
                    return
                end = min(end, size - 1)
                status = 206
            length = max(0, end - start + 1)
            disposition = "inline" if inline else "attachment" if attachment else "inline"
            quoted = urllib.parse.quote(filename)
            extra = {"Accept-Ranges": "bytes", "Content-Disposition": f"{disposition}; filename*=UTF-8''{quoted}"}
            if status == 206:
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            self._headers(mime, length, status, extra)
            if self.command == "HEAD":
                return
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    return Handler


class LocalHTTPServer(ThreadingHTTPServer):
    """每连接一线程，但线程数量有上限。

    `daemon_threads` / `allow_reuse_address` 必须是**类属性**：写在构造之后再赋值，
    绑定早就做完了，那两行是死代码。allow_reuse_address 保留为 True——
    Windows 下关闭它会让 TIME_WAIT 状态的旧连接把端口占死，重启直接失败；
    「两个进程同时监听同一端口」改用 server.lock 单实例锁解决。
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    def __init__(self, *args, max_connections: int = MAX_CONNECTIONS, **kwargs):
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # 超出上限就当场关掉，而不是再开一条线程陪着阻塞：几十条「连上不发数据」
        # 的连接足以耗尽线程，正常用户就连不上了。
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _acquire_instance_lock(path: Path):
    """数据目录级的单实例锁；拿不到返回 None。

    端口层面挡不住第二个进程（SO_REUSEADDR 在 Windows 上允许同时 bind，
    后起的进程可能抢到带 Cookie 的请求），所以在数据目录上加一把进程级文件锁。
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
    except OSError:
        return None
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(" ")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def serve(host: str | None = None, port: int | None = None) -> int:
    try:
        settings = load_settings()
    except Exception as exc:
        print(f"启动失败：{exc}")
        return 2
    app = WebApplication(settings)
    bind_host = host or str(settings.web.get("host") or "0.0.0.0")
    bind_port = int(port or settings.web.get("port") or 8765)
    lock = _acquire_instance_lock(settings.data_dir / "server.lock")
    if lock is None:
        print("已有一个网页服务在运行（同一数据目录），请先关闭它再启动。")
        app.jobs.shutdown()
        return 2
    try:
        server = LocalHTTPServer((bind_host, bind_port), make_handler(app))
    except OSError as exc:
        print(f"无法监听 {bind_host}:{bind_port}：{exc}")
        print("端口可能被其它程序占用：netstat -ano | findstr :%d" % bind_port)
        lock.close()
        app.jobs.shutdown()
        return 2
    def _rank(ip: str) -> tuple[int, str]:
        """把最可能是「办公/家庭局域网」的地址排前面，虚拟网卡靠后。

        192.168.x 与 10.x 通常是真实局域网；172.16/12 常被 WSL/Hyper-V 占用，
        100.64/10 是 Tailscale 之类的 CGNAT；这些仍打印，只是排在后面。
        """
        if ip.startswith("192.168."):
            return (0, ip)
        if ip.startswith("10."):
            return (1, ip)
        if re.match(r"100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.", ip):
            return (3, ip)
        if re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip):
            return (4, ip)
        return (2, ip)

    addresses = sorted((a for a in _local_hosts() if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", a)
                        and not a.startswith(("127.", "169.254.", "0.", "255."))),
                       key=_rank)
    print(f"换装批量生产器 网页版 v{WEB_VERSION}")
    print(f"本机访问：http://127.0.0.1:{bind_port}")
    for address in addresses:
        print(f"局域网访问：http://{address}:{bind_port}")
    print("客户端只需浏览器；按 Ctrl+C 停止服务。")
    # 生产数据镜像：把 jobs/batches/uploads 的 JSON 增量同步成一份只读 SQLite，
    # 给外部程序（报表、Excel/Power BI、LLM agent）查，别让它们各自解析 JSON。
    # 失败不影响服务本身，只打印提示——镜像永远是可选的派生品。
    mirror = None
    try:
        mirror = start_mirror(settings)
        if mirror is not None:
            print(f"生产数据镜像：{mirror.db_path}（只读，外部程序可连）")
    except Exception as exc:
        print(f"（数据镜像启动失败，不影响服务运行：{exc}）")
    address_file = settings.data_dir / "访问地址.txt"
    try:
        address_file.write_text(
            "\n".join([f"http://127.0.0.1:{bind_port}"]
                      + [f"http://{a}:{bind_port}" for a in addresses]),
            encoding="utf-8")
    except OSError:
        # 只是给用户看的便利文件；写不了（只读目录/被占用）不该让已经绑好端口的服务退出。
        print("（访问地址文件写入失败，不影响服务运行）")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n正在停止网页服务…")
    finally:
        server.shutdown()
        server.server_close()
        if mirror is not None:
            try:
                mirror.stop()
            except Exception:
                pass
        app.jobs.shutdown()
        lock.close()
    return 0

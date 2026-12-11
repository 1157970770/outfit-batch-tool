"""把一个本地文件夹里的视频批量登记进模板库（走 COS，与网页上传同一条链路）。

为什么不复用网页接口：网页上传是「浏览器 → 服务进程 → COS → 清单 → overlay」，
这里没有浏览器，只能在命令行里把同样四步重放一遍，保证产物口径一致：

    1. app.media.validate_video()   时长/分辨率校验（与网页同样的上限）
    2. storage.put_path()           传到 COS 的 input/tpl/ 前缀
    3. TemplateStore.add_video()    往 template_tags.json 真源里登记（编号自动顺延）
    4. manifest_overlay.json        登记 key，重启后仍能把清单 join 成「已上传」

用法（在设计区跑，写的是运行区真源）：

    python3 scripts/upload_video_folder.py --folder "Z:\\...\\12.4号" --tags 适合秋冬 --dry-run
    python3 scripts/upload_video_folder.py --folder "Z:\\...\\12.4号" --tags 适合秋冬

注意：
- 只收 mp4/mov，单文件 ≤50MB（与网页上传一致）。
- 同一 fingerprint 已在库里的会跳过，可以放心重跑。
- 写完运行区 8765 **必须重启**一次，overlay 才生效（manifest_overlay.json 只在进程启动时读）。
- 之后想让开发版跟上：python3 scripts/sync_tags_to_dev.py --prune --restart
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

VIDEO_EXT = {".mp4", ".mov"}
TEMPLATE_PREFIX = "input/tpl"
MAX_UPLOAD_MB = 50


def _iter_videos(folder: Path) -> list[Path]:
    files = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    return sorted(files, key=lambda p: (str(p.parent).lower(), p.name.lower()))


def _overlay_path(data_dir: Path) -> Path:
    return data_dir / "manifest_overlay.json"


def _read_overlay(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = raw.get("entries") if isinstance(raw, dict) else raw
    return [dict(item) for item in (entries or []) if isinstance(item, dict)]


def _write_overlay(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "entries": entries}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量上传视频到模板库（写运行区真源）")
    parser.add_argument("--folder", required=True, help="视频所在文件夹（含子目录）")
    parser.add_argument("--tags", default="适合秋冬", help="默认标签，多个用逗号分隔")
    parser.add_argument("--base", default=r"D:\批量视频任务运行区", help="目标实例根目录（默认生产运行区）")
    parser.add_argument("--source-dir", default="", help="清单里的 source_dir，默认取子目录名")
    parser.add_argument("--persona", default="", help="人物库 ID（A/B/C…），默认按真源 default_persona")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个（调试用）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不传不写")
    parser.add_argument("--user", default="batch-upload", help="清单里记录的 touched_by")
    args = parser.parse_args(argv)

    folder = Path(args.folder)
    if not folder.is_dir():
        print(f"文件夹不存在：{folder}")
        return 2
    tags = [tag.strip() for tag in str(args.tags).replace("；", ",").split(",") if tag.strip()]
    if not tags:
        print("至少要一个标签")
        return 2

    files = _iter_videos(folder)
    if args.limit:
        files = files[: args.limit]
    if not files:
        print(f"{folder} 下没有 mp4/mov")
        return 2
    total_mb = sum(p.stat().st_size for p in files) / 1024 / 1024
    print(f"待上传 {len(files)} 个视频，合计 {total_mb:.1f} MB；标签 {tags}；人物 {args.persona or '(默认)'}")

    from app.media import validate_video
    from app.storage import file_fingerprint
    from app.runtime import build_storages
    from app.web.settings import load_settings
    from tools.template_store import StoreError, TemplateStore

    settings = load_settings(base_dir=args.base, load_templates=False)
    data_dir = Path(settings.data_dir)
    store_path = data_dir / "template_tags.json"
    store = TemplateStore.load(store_path)
    known_tags = set(store.library().get("tags") or [])
    missing = [tag for tag in tags if tag not in known_tags]
    if missing:
        print(f"标签不存在：{missing[0]}（当前标签库有 {len(known_tags)} 个）")
        return 2

    storage, _ = build_storages(settings.config)
    if storage is None:
        print("COS 未启用（config.json 里 cos.enabled 为假），无法上传")
        return 2

    existing = {str(row.get("fingerprint") or "") for row in store.data.get("videos") or []}
    overlay = _read_overlay(_overlay_path(data_dir))

    if args.dry_run:
        next_id = max((int(r["id"]) for r in store.data["videos"] if str(r["id"]).isdigit()), default=0) + 1
        for index, path in enumerate(files, start=1):
            parent = path.parent.name if path.parent != folder else (args.source_dir or folder.name)
            print(f"[{index}/{len(files)}] {parent}/{path.name}  {path.stat().st_size / 1024 / 1024:.1f}MB  → id {next_id:03d}")
            next_id += 1
        print("dry-run：没有上传、没有写入")
        return 0

    ok = skipped = 0
    failed: list[tuple[str, str]] = []
    started = time.time()
    for index, path in enumerate(files, start=1):
        label = f"[{index}/{len(files)}] {path.parent.name}/{path.name}"
        try:
            size_bytes = path.stat().st_size
            if size_bytes > MAX_UPLOAD_MB * 1024 * 1024:
                raise ValueError(f"{size_bytes / 1024 / 1024:.1f}MB 超过 {MAX_UPLOAD_MB}MB 上限")
            fingerprint = file_fingerprint(path)[:16]
            if fingerprint in existing:
                skipped += 1
                print(f"{label}  已存在（fingerprint {fingerprint}），跳过")
                continue
            info = validate_video(path)
            duration = info.get("duration")
            size_mb = round(size_bytes / 1024 / 1024, 3)
            suffix = path.suffix.lower()
            key = f"{TEMPLATE_PREFIX}/{fingerprint}-{uuid.uuid4().hex[:8]}{suffix}"
            storage.put_path(path, key, content_type="video/mp4")
            source_dir = (args.source_dir or path.parent.name or folder.name)[:40]
            try:
                result = store.add_video(name=path.name, tags=tags, size_mb=size_mb,
                                         size_bytes=size_bytes, duration=duration,
                                         fingerprint=fingerprint, uploaded=True,
                                         source_dir=source_dir, auto_number=True,
                                         persona=(args.persona or None),
                                         user=args.user)
            except Exception:
                try:
                    storage.delete(key)
                except Exception:  # noqa: BLE001 - 回滚失败不掩盖原始错误
                    pass
                raise
            row = result.get("row") or {}
            existing.add(fingerprint)
            overlay.append({
                "id": str(row.get("id") or ""), "name": str(row.get("name") or path.name),
                "filename": str(row.get("name") or path.name),
                "relative_path": str(row.get("name") or path.name),
                "size_mb": size_mb, "fingerprint": fingerprint, "duration": duration,
                "key": key, "url": "", "source": "script-upload",
                "persona": str(row.get("persona") or "A"),
            })
            _write_overlay(_overlay_path(data_dir), overlay)
            ok += 1
            print(f"{label}  → id {row.get('id')} name {row.get('name')}  key {key}")
        except Exception as exc:  # noqa: BLE001 - 单条失败不打断整批
            failed.append((str(path), str(exc)))
            print(f"{label}  失败：{exc}")

    elapsed = time.time() - started
    print(f"\n完成：成功 {ok}，跳过 {skipped}，失败 {len(failed)}，用时 {elapsed:.1f}s")
    print(f"真源：{store_path}（现 {len(store.data['videos'])} 条，revision {store.revision}）")
    print(f"overlay：{_overlay_path(data_dir)}（现 {len(overlay)} 条）")
    if failed:
        for path, error in failed:
            print(f"  ✗ {path}：{error}")
        return 1
    print("下一步：重启运行区 8765（右键 启动器\\重启网页服务-管理员.bat），再跑 "
          "python3 scripts/sync_tags_to_dev.py --prune --restart 让开发版跟上")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

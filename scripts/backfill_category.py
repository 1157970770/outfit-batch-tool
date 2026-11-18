#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性数据迁移：给「任务分类」上线前的老批次补上 category 快照。

为什么需要它
------------
``category``（服装换装 / 项链手串）是 2026-11-11 才上线的字段。之前建的批次没有它，
生产出来的 job 也就没有，统计时全部折进「未分类」——把真实业务线的消耗混进兜底桶。
``app/web/batches.py`` 有意**不自动**回填（不臆造历史归属），所以回填只能由人确认后
用这个脚本一次性做。

安全边界（脚本自己就守着，不靠调用方自觉）
------------------------------------------
1. 只填空值：目标 ``category`` 非空的一律跳过，绝不覆盖已有分类；
2. 只认时间闸：``created_local`` 必须早于 ``--cutoff``（默认第一个带分类批次的建批次
   时间），以后误建的空分类批次不会被顺手改掉；
3. 批次与任务一起改：``usage_for()`` 只读 **job 自己的** category（jobs.py:1126），
   改批次不改 job 等于页面不动；本脚本按 ``job.batch_ref`` 找齐；
4. 先备份再落盘：原文件按目录结构拷进 ``--backup-dir``，写 ``manifest.json`` 审计，
   原子写（``.tmp`` + ``os.replace``），格式与 ``BatchManager._save`` / ``JobManager._save``
   一致（UTF-8、indent=2、无尾换行）。

用法
----
    # 预览（默认，不改任何文件）
    python scripts/backfill_category.py --data-dir "D:\\批量视频任务运行区\\web-data" --category 服装换装

    # 落盘
    python scripts/backfill_category.py --data-dir "..." --category 服装换装 --apply

跑完生产需要重启一次网页服务：``JobManager`` 启动时把 job 读进内存（jobs.py:283/320），
改盘不会热更新；数据镜像 production.sqlite 会在 5 秒内自己跟上。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_CUTOFF = "2026-11-11 17:25:21"   # 第一个带 category 的批次建批次时间


def _blank(value) -> bool:
    return not str(value or "").strip()


def _earlier(record: dict, cutoff: float) -> bool:
    """批次/任务建立时间早于闸门？

    落盘真源是 ``created_at``（epoch 浮点），``created_local`` 只是镜像里的派生列，
    批次的 JSON 里根本没有这个键——两种都认，坏值一律返回 False（宁可不改）。
    """
    try:
        created = float(record.get("created_at") or 0)
    except (TypeError, ValueError):
        created = 0.0
    if created > 0:
        return created < cutoff
    local = str(record.get("created_local") or "")[:19]
    try:
        return bool(local) and datetime.fromisoformat(local).timestamp() < cutoff
    except (TypeError, ValueError):
        return False


def _readable(record: dict) -> str:
    """把 created_at 显示成本地时间，给日志看。"""
    try:
        return datetime.fromtimestamp(float(record.get("created_at") or 0)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return str(record.get("created_at") or "?")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def collect(data_dir: Path, cutoff: float, *,
            try_run: bool = False) -> tuple[list[Path], list[Path], list[str]]:
    """返回 (可回填的批次文件, 可回填的任务文件, 提示信息)。

    try_run=True 用于「试跑」这种只属于任务、不属于批次的分类：一个批次都不碰，
    只挑 batch_ref 为空、category 还是空值的试跑任务（老批次的任务已由上一轮回填带走）。
    """
    warnings: list[str] = []
    batch_files: list[Path] = []
    batch_ids: set[str] = set()
    if not try_run:
        for path in sorted((data_dir / "batches").glob("*.json")):
            try:
                batch = _load(path)
            except (OSError, ValueError) as exc:
                warnings.append(f"跳过坏批次文件 {path.name}：{exc}")
                continue
            if not _blank(batch.get("category")):
                continue                                    # 已有分类，不动
            if not _earlier(batch, cutoff):
                warnings.append(
                    f"批次 {batch.get('id') or path.stem} 建批次时间 "
                    f"{_readable(batch)} 不早于闸门，跳过（避免误伤新批次）")
                continue
            batch_files.append(path)
            batch_ids.add(str(batch.get("id") or path.stem))

    job_files: list[Path] = []
    for path in sorted((data_dir / "jobs").glob("*.json")):
        try:
            job = _load(path)
        except (OSError, ValueError) as exc:
            warnings.append(f"跳过坏任务文件 {path.name}：{exc}")
            continue
        if not _blank(job.get("category")):
            continue
        # 在飞任务跳过：JobManager 把 job 缓存在内存里，跑完会用内存版本覆写文件，
        # 现在改盘等于白改（重启后自动接回的任务同理）。等它落终态再跑一次。
        if str(job.get("status") or "") in ("running", "queued"):
            warnings.append(f"任务 {job.get('id') or path.stem} 还在跑（{job.get('status')}），跳过")
            continue
        ref = str(job.get("batch_ref") or "").strip()
        if try_run:
            if not ref:                                     # 纯试跑：没有批次归属
                job_files.append(path)
        elif ref in batch_ids:
            job_files.append(path)
    return batch_files, job_files, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="给分类上线前的老批次/老任务补 category 快照")
    parser.add_argument("--data-dir", required=True, help="数据目录（含 batches/ 与 jobs/）")
    parser.add_argument("--category", required=True, help="要写入的分类名，如 服装换装")
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF,
                        help=f"只回填建批次时间早于此值的批次（默认 {DEFAULT_CUTOFF}）")
    parser.add_argument("--backup-dir", default="", help="备份目录，默认 <data-dir>/../运维/backfill-category-<日期>")
    parser.add_argument("--try-run", action="store_true",
                        help="只回填「试跑」任务（batch_ref 为空的任务分类），不碰任何批次")
    parser.add_argument("--extra-job-ids", default="",
                        help="逗号分隔的任务 id：批次已被删、只能按任务正文（提示词/参考图）人工确认归属的孤儿任务")
    parser.add_argument("--apply", action="store_true", help="真的写盘；不带这个参数只预览")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).resolve()
    if not (data_dir / "batches").is_dir() or not (data_dir / "jobs").is_dir():
        print(f"错误：{data_dir} 下没有 batches/ 或 jobs/，不像数据目录", file=sys.stderr)
        return 2
    category = args.category.strip()
    if not category:
        print("错误：--category 不能为空", file=sys.stderr)
        return 2
    if category not in ("服装换装", "项链手串", "试跑"):
        print(f"警告：{category!r} 不在已知分类里（服装换装 / 项链手串 / 试跑），确认无误再继续。")

    cutoff_epoch = datetime.fromisoformat(args.cutoff[:19]).timestamp()
    batch_files, job_files, warnings = collect(data_dir, cutoff_epoch, try_run=args.try_run)

    # 孤儿任务：批次被删了，batch_ref 找不到批次记录，只能人工（看提示词/参考图）确认归属。
    # 这里仍然守着「只填空值」，并且必须显式点名，绝不按时间自动猜。
    orphans: list[str] = []
    for raw in str(args.extra_job_ids or "").split(","):
        job_id = raw.strip()
        if not job_id:
            continue
        path = data_dir / "jobs" / f"{job_id}.json"
        if not path.is_file():
            warnings.append(f"孤儿任务 {job_id} 不存在，跳过")
            continue
        job = _load(path)
        if not _blank(job.get("category")):
            warnings.append(f"孤儿任务 {job_id} 已有分类 {job.get('category')!r}，跳过")
            continue
        job_files.append(path)
        orphans.append(job_id)

    for line in warnings:
        print(f"  提示：{line}")

    if not batch_files and not job_files:
        print("没有需要回填的文件。")
        return 0

    print(f"待回填：{len(batch_files)} 个批次、{len(job_files)} 个任务 → 「{category}」"
          f"（闸门 {args.cutoff}{'，试跑模式：不碰批次' if args.try_run else ''}）")
    for path in batch_files:
        batch = _load(path)
        print(f"  批次 {batch.get('id')}  {batch.get('batch_no')!r:38} "
              f"{batch.get('owner', ''):12} {batch.get('state', ''):8} {_readable(batch)}")
    if orphans:
        print(f"  孤儿任务 {len(orphans)} 个（批次已删）：{', '.join(orphans)}")
    if not args.apply:
        print("\n（预览模式，未写盘。确认后加 --apply 执行。）")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = Path(args.backup_dir) if args.backup_dir else \
        data_dir.parent / "运维" / f"backfill-category-{datetime.now():%Y%m%d}"
    manifest = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "data_dir": str(data_dir),
        "category": category,
        "cutoff": args.cutoff,
        "orphan_jobs": orphans,        # 批次已删、按提示词正文明认归属的任务
        "batches": [], "jobs": [],
    }

    for path in batch_files + job_files:
        rel = path.relative_to(data_dir)
        dest = backup / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():                     # 重复跑不覆盖原始备份
            shutil.copy2(path, dest)

    for path in batch_files:
        batch = _load(path)
        if not _blank(batch.get("category")):
            continue
        batch["category"] = category
        _write(path, batch)
        manifest["batches"].append(str(batch.get("id")))

    for path in job_files:
        job = _load(path)
        if not _blank(job.get("category")):
            continue
        job["category"] = category
        _write(path, job)
        manifest["jobs"].append(str(job.get("id")))

    backup.mkdir(parents=True, exist_ok=True)
    # 每次运行单独一份审计清单：同一天跑多次（先批次、再试跑）不许互相覆盖
    audit = backup / f"manifest-{manifest['category']}-{stamp}.json"
    audit.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入：{len(manifest['batches'])} 个批次、{len(manifest['jobs'])} 个任务。")
    print(f"审计清单：{audit}")
    print(f"备份目录：{backup}")
    print("记得重启网页服务（JobManager 把 job 缓存在内存里），镜像 5 秒后自动跟上。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

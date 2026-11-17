#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补传「出片成功但 COS 归档失败」的成片。

背景：`COS 归档失败` 只写 `archive_error`，不重跑任务就不再有上传动作；
本地成片是好的，把文件传上去、回写 `cos_key`/`cos_url` 即可，不重新提交、不二次计费。

Key 不靠猜：从 `archive_error` 原文里取出当时真正尝试的 Key，再用本地代码按
`object_key()` 重算一遍，**两边一致才上传**（不一致说明代码/款号已变，拒绝动手）。

用法：
    python3 scripts/repair_cos_archive.py --dry-run          # 只看清单
    python3 scripts/repair_cos_archive.py --apply            # 真传 + 回写 job JSON
    python3 scripts/repair_cos_archive.py --apply --job 1f59d3e2441b

默认数据目录取运行区生产数据；只跑设计区请显式 --data-dir。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.storage import (  # noqa: E402
    StorageConfig, file_fingerprint, object_key, open_storage,
)

RUNTIME_DATA = Path(r"D:\批量视频任务运行区\web-data")
RUNTIME_CONFIG = Path(r"D:\批量视频任务运行区\server\config.json")

# archive_error 形如：StorageError: 上传 <key>失败：COS 上传 <key> 网络错误：...
KEY_RE = re.compile(r"上传 (\S+?)失败")
# Key 里的日期分区：{prefix}/output/{YYYY-MM-DD}/{款号}/{批次}/{文件}-{指纹}.mp4
DATE_RE = re.compile(r"/output/(\d{4}-\d{2}-\d{2})/")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="补传归档失败的成片到 COS")
    p.add_argument("--data-dir", default=str(RUNTIME_DATA), help="web-data 目录")
    p.add_argument("--config", default=str(RUNTIME_CONFIG), help="server/config.json")
    p.add_argument("--job", default="", help="只处理某个 job id")
    p.add_argument("--apply", action="store_true", help="真正上传并回写（默认只打印）")
    p.add_argument("--dry-run", action="store_true", help="只打印计划（默认行为）")
    p.add_argument("--expires", type=int, default=7 * 24 * 3600, help="签名链接有效期")
    return p.parse_args(argv)


def load_cos(cfg_path: Path) -> tuple[object, str]:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cos = cfg["cos"]
    store = open_storage(StorageConfig(
        provider=str(cos.get("provider") or "cos"),
        bucket=cos["bucket"], region=cos["region"],
        secret_id=cos["secret_id"], secret_key=cos["secret_key"],
        token=str(cos.get("token") or ""), prefix=str(cos.get("prefix") or ""),
        domain=str(cos.get("domain") or ""), scheme=str(cos.get("scheme") or "https"),
        enabled=bool(cos.get("enabled", True)),
    ))
    if store is None:
        raise SystemExit("COS 未启用（config.json → cos.enabled）")
    return store, store.cfg.clean_prefix()


def plan_job(job: dict, prefix: str) -> list[dict]:
    """算出一条记录该传去哪、和当时尝试的 Key 是否一致。"""
    out: list[dict] = []
    tags = job.get("tags") or {}
    style = str(tags.get("top") or "").strip() or str(job.get("style_no") or "").strip()
    batch = str(job.get("batch_id") or "")
    for rec in job.get("records") or []:
        err = rec.get("archive_error")
        if not err:
            continue
        file = Path(str(rec.get("file") or ""))
        match = KEY_RE.search(err)
        attempted = match.group(1) if match else ""
        row = {"job": job.get("id"), "rec": rec.get("id"), "file": file,
               "attempted": attempted, "status": "", "key": "", "size": 0}
        if not attempted:
            row["status"] = "无法解析原 Key"
        elif not file.is_file():
            row["status"] = f"本地文件缺失：{file}"
        else:
            row["size"] = file.stat().st_size
            # 日期分区必须取「当时那次归档」的日期，不能取今天：
            # 优先用原 Key 里的日期段，退回顾 reg 记录里 job 的创建时间。
            when = None
            match_date = DATE_RE.search(attempted)
            if match_date:
                when = datetime.strptime(match_date.group(1), "%Y-%m-%d")
            elif job.get("created_at"):
                when = datetime.fromtimestamp(float(job["created_at"]))
            key = object_key("output", file.name, batch=batch, prefix=prefix,
                             when=when, digest=file_fingerprint(file), style=style)
            row["key"] = key
            row["status"] = "OK" if key == attempted else "Key 不一致（拒绝上传）"
        out.append(row)
    return out


def save_job(path: Path, job: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    apply = args.apply and not args.dry_run
    data_dir = Path(args.data_dir)
    jobs_dir = data_dir / "jobs"
    if not jobs_dir.is_dir():
        raise SystemExit(f"找不到任务目录：{jobs_dir}")

    store, prefix = load_cos(Path(args.config))
    print(f"存储={store.cfg.describe()}  prefix={prefix}")
    print(f"数据目录={data_dir}  模式={'APPLY 真传' if apply else 'DRY-RUN 只看'}")

    rows: list[dict] = []
    for path in sorted(jobs_dir.glob("*.json")):
        if args.job and path.stem != args.job:
            continue
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"[跳过] {path.name} 读取失败：{exc}")
            continue
        rows.extend([{**r, "path": path} for r in plan_job(job, prefix)])

    if not rows:
        print("没有需要补传的记录。")
        return 0

    ok = fail = skipped = 0
    for row in rows:
        label = f"{row['job']}/{row['rec']}  {row['file'].name}  {round(row['size']/1024/1024, 2)}MB"
        if row["status"] != "OK":
            skipped += 1
            print(f"⏭  {label}\n     {row['status']}")
            if row.get("attempted"):
                print(f"     原 Key：{row['attempted']}")
            if row.get("key"):
                print(f"     现算： {row['key']}")
            continue
        key = row["key"]
        if not apply:
            print(f"·  {label}\n     → {key}")
            ok += 1
            continue
        t0 = time.time()
        try:
            # 幂等：上次已传成功（大小一致）就跳过上传，只做回写
            remote = None
            try:
                remote = int((store.stat(key) or {}).get("size") or 0)
            except Exception:  # noqa: BLE001 - 查不到就当没传
                remote = None
            if remote == row["size"]:
                cost = 0.0
                print(f"↩  {label} 云端已存在（{remote} 字节），跳过上传")
            else:
                store.put_path(row["file"], key, content_type="video/mp4")
                cost = round(time.time() - t0, 2)
                info = store.stat(key) or {}
                if int(info.get("size") or 0) != row["size"]:
                    raise RuntimeError(f"上传后大小校验不符：云端 {info.get('size')} vs 本地 {row['size']}")
            url = store.sign_url(key, args.expires)
            # 回写：补 cos_key / cos_url，清 archive_error
            job = json.loads(row["path"].read_text(encoding="utf-8"))
            for rec in job.get("records") or []:
                if str(rec.get("id")) == str(row["rec"]):
                    rec["cos_key"] = key
                    rec["cos_url"] = url
                    rec["archive_repaired_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    rec.pop("archive_error", None)
            save_job(row["path"], job)
            ok += 1
            print(f"✅ {label}\n     → {key}  ({cost}s，已回写 job JSON)")
        except Exception as exc:  # noqa: BLE001 - 逐条报错，不中断其余
            fail += 1
            print(f"❌ {label}\n     {type(exc).__name__}: {exc}")

    print(f"\n合计 {len(rows)} 条：成功/可传 {ok}，失败 {fail}，跳过 {skipped}")
    if not apply:
        print("（DRY-RUN 未上传；确认无误后加 --apply 执行）")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

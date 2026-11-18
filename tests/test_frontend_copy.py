#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""前端剪贴板回归测试（纯静态检查，离线、不联网、不启服务）。

锁住 2026-11-18 的复发：页面上的复制按钮各写各的，新加的那个（历史任务 → 任务详情
→ 复制提示词）直接调 navigator.clipboard，而局域网 http 不是安全上下文，该 API 根本
不存在，点一次就抛 "Cannot read properties of undefined (reading 'writeText')"，
用户看到「复制失败」。

约定（改前端时必须遵守）：
1. 只有 app.js 的 copyText() 允许出现 navigator.clipboard，且必须带 execCommand 兜底；
2. copyText 通过 window.OutfitApp 暴露给其它脚本（styleboard.js 等）复用；
3. 任务详情的复制按钮必须走 copyText，不能复制占位文案；
4. 复制失败要如实提示，不许「无论成败都提示已复制」。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "web" / "static"
APP_JS = STATIC / "app.js"
STYLEBOARD_JS = STATIC / "styleboard.js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _js_files() -> list[Path]:
    return sorted(p for p in STATIC.rglob("*.js") if p.is_file())


def _code_hits(text: str, needle: str) -> list[int]:
    """返回 needle 在「非注释代码」里出现的行号（注释里提到 navigator.clipboard 不算）。"""
    hits: list[int] = []
    for index, line in enumerate(text.splitlines(), 1):
        code = line.split("//", 1)[0].strip()
        if code and needle in code:
            hits.append(index)
    return hits


def main() -> int:
    problems: list[str] = []
    app_src = _read(APP_JS)

    # 1. navigator.clipboard 只允许出现在 app.js，且写剪贴板只允许一次（copyText 内部）
    for path in _js_files():
        rel = path.relative_to(ROOT).as_posix()
        hits = _code_hits(_read(path), "navigator.clipboard")
        if not hits:
            continue
        if path != APP_JS:
            problems.append(f"{rel}:{hits[0]} 直接用了 navigator.clipboard，请改用 OutfitApp.copyText")
            continue
        writes = _code_hits(_read(path), "navigator.clipboard.writeText")
        if len(writes) != 1:
            problems.append(f"{rel}: navigator.clipboard.writeText 应只有 copyText 里的 1 处，实际 {len(writes)} 处（行 {writes}）")

    # 2. copyText 必须有 execCommand 兜底，并且失败时抛错（调用方才能如实提示）
    if "document.execCommand('copy')" not in app_src:
        problems.append("app.js: copyText 缺少 document.execCommand('copy') 兜底")
    if "if (!copied) throw new Error" not in app_src:
        problems.append("app.js: copyText 在 execCommand 返回 false 时没有抛错")

    # 3. copyText 必须暴露给其它脚本（styleboard.js 依赖它）
    if "copyText," not in app_src or "window.OutfitApp = {" not in app_src:
        problems.append("app.js: window.OutfitApp 未暴露 copyText")

    # 4. 任务详情的复制按钮必须走 copyText，且用 job.prompt 而不是 <pre> 里的占位文案
    if "await copyText(text)" not in app_src:
        problems.append("app.js: 任务详情的「复制提示词」没有走 copyText")
    if "const text = String(job.prompt || '').trim();" not in app_src:
        problems.append("app.js: 任务详情复制没有先取 job.prompt（会复制走占位文案）")

    # 5. 款号对照表复用同一个实现，且失败时如实提示
    board = _read(STYLEBOARD_JS)
    if "OutfitApp.copyText" not in board:
        problems.append("styleboard.js: 复制提示词没有复用 OutfitApp.copyText")
    if "复制失败" not in board:
        problems.append("styleboard.js: 复制失败没有提示（会出现「提示已复制、粘贴是空的」）")

    if problems:
        for line in problems:
            print(f"[FAIL] {line}")
        return 1
    print(f"OK 前端剪贴板：{len(_js_files())} 个脚本，复制逻辑只走 copyText（兜底 + 失败提示齐全）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

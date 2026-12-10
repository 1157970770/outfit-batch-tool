# 人物库（模板视频按人分开）

> 2026-12-10 上线。此前模板库只有「人物A = 秦磊」一套；现在一个真源里可以放多个人物，
> 小批量 / 大批量 / 视频库三处都能切换，**一个任务、一个批次只能选一个人**。

## 1. 数据模型（唯一真源不变）

真源仍是 `web-data/template_tags.json`，只是 schema 3 → 4：

```jsonc
{
  "schema": 4,
  "revision": 2725,
  "project": {"default_persona": "A", ...},
  "personas": [
    {"id": "A", "name": "秦磊", "order": 1, "active": true, "locked": true, ...},
    {"id": "B", "name": "小雪", "order": 2, "active": true, "locked": false, ...}
  ],
  "videos": [
    {"id": "001", "name": "0001.mp4", "persona": "A", ...},   // 存量 1691 条全部回填 A
    {"id": "1742", "name": "B-0001.mp4", "persona": "B", ...}
  ]
}
```

要点：

- **编号 A/B/C… 是稳定标识**，决定文件名前缀；改名、排序都不改编号。
- **A 是默认库且 `locked`**：可以改名（秦磊 → 实际人名），但不能停用、不能被挤出第一位。
  存量 1691 条视频、所有老批次都指着它，误停用等于把生产候选清空。
- 新人物按创建顺序拿下一个字母（B、C、D…）；停用的人物仍占编号，**不会复用**。
- 标签库（tags/categories）**全局共享**，不按人物隔离：同一个「近景」在 A/B/C 都能用。
- 没打标签的视频照旧不进候选集（老口径不变）。

## 2. 文件名与前缀（用户 2026-12-10 的口径）

- 新建人物库时，该库上传的视频自动命名 `<字母>-<4位序号>.mp4`，**每个库各自从 0001 开始**
  （B-0001、B-0002、C-0001…）；A 库保持历史命名 `0001.mp4` 不变。
- 序号取「本库现有视频最大数值 + 1」，与原始文件名无关：上传 `IMG_1234.MP4` 也会被改成 `B-0007.mp4`
  （原始名记在 `original_name`，导入清单时按它回填）。
- 上传接口：`POST /api/tags/videos/upload`（请求体是原始视频字节 `application/octet-stream`），
  元信息走请求头：`X-File-Name`（encodeURIComponent）、`X-Tags`（标签 JSON）、`X-Auto-Number`、
  `X-Persona`（A/B/C…，缺省 = 默认库）。CSV/xlsx 导入仍走原管理脚本，不需要人物参数。

## 3. 接口

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/templates?persona=B` | 登录 | 模板候选；不传 = 默认库。返回带 `personas` / `persona_counts` |
| GET | `/api/bootstrap` | 登录 | `service.personas`、`service.persona_counts`、`service.default_persona` |
| GET | `/api/tags/snapshot` | 登录 | 视频行带 `persona`；人物清单 + 计数一起下发 |
| POST | `/api/personas` | 管理员 | 新建 `{name, revision}` |
| POST | `/api/personas/<id>` | 管理员 | 改名/停用/启用 `{name?, active?, revision}`；A 不能停用 |
| POST | `/api/personas/order` | 管理员 | `{ids: [...], revision}`；A 必须在第一位 |
| POST | `/api/tags/set_persona` | 管理员 | `{ids, persona, revision}` 批量移库（不改文件名） |
| POST | `/api/jobs` | 登录 | 新增 `persona`；空 = 默认库；停用库 409，认不出 404 |
| POST | `/api/batches` | 登录 | 新增 `persona`；建批次时**冻结**，之后不可改 |

写接口一律要 `revision`（乐观锁）；A 的 `locked` 由后端按编号强制，改数据文件也解不开。

## 4. UI

- **小批量试跑**：「场景与参数」顶部人物胶囊（`#create-persona`），切换即重拉候选并清空已选模板。
- **大批量生产**：建批次表单里有同款胶囊（`#batch-persona`），建好批次后在「筛选候选」顶部
  显示冻结的库（`#batch-persona-note`），要换人只能新建批次。
- **视频库**：工具栏「人物」下拉（`#tag-persona`，含「全部人物」）+ 管理员「人物库管理」抽屉
  （新建 / 改名 / 上下移 / 停用）；勾选多条可「移到人物库」。抽屉支持 Esc 与点击外部关闭。
- 选择记忆在 `localStorage.outfit_persona`；停用库在胶囊里置灰，选了会提示。

## 5. 迁移与回滚

- 读入 schema 3 自动补 `personas: [A]`、`project.default_persona: "A"`，每条视频补 `persona: "A"`；
  **首次写操作才落盘**（schema 变 4），之前磁盘文件保持原样。
- 老批次（无 `persona`）加载时补成 `"A"`；老任务 `job.persona` 为空按 A 展示。
- 回滚代码：旧代码不认 `personas` / `persona`，但会原样保留未知字段吗？——`_normalize_video`
  是白名单，旧代码重写会丢 `persona`，因此**回滚前先备份真源**（`.bak` 或 `web-data/tag_versions/`）。

## 6. 测试

`python tests/test_personas.py`（已进 `tests/run_all.py`）覆盖：schema 迁移、A 锁定、新建/改名/
停用/排序、自动前缀、移库、停用库不能建任务、目录层跨库闸门、HTTP 权限与四类接口。

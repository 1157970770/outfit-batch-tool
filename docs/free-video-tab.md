# 自由视频 tab · wan3.0 / HappyWan 双模型生产（v0.21.0）

> 目标：不选模板、不填款号、不限定换装，直接拿阿里视频模型生产任意视频。
> 左栏顶部可选 **Wan 3.0**（`wan3.0-video`）或 **HappyWan**（`happywan`）——两者同一个
> DashScope Key、同一个 `WanClient`，只是请求体字段与硬约束不同（见 §2.5）。
> 与「小批量试跑 / 大批量生产」是**两条互不相干的链路**：那边是「定妆图 + 模板 → 换装」，
> 这边是「提示词 + 任意参考素材 → 视频」，任务不落 `web-data/jobs`，不进 `BatchRunner`，
> 也不参与模板/COS 归档。

## 1. 界面在哪

| | 说明 |
| --- | --- |
| tab | `自由视频`（`index.html`，`data-view="videogen-view"`，排在「生图」后、`画布` 前；所有登录用户可见） |
| 前端 | `app/web/static/videogen.js`（`window.VideoGenUI = { enter, refresh, leave }`）+ `videogen.css` |
| 入口 | 首次点 tab 时由 `app.js::switchView` 调 `VideoGenUI.enter()`；`restoreView` 白名单含 `videogen-view` |
| 左栏 | 模型（Wan 3.0 / HappyWan）/ 提示词 / 反向提示词 / 参考图（两级上限，页面上传 ≤50）/ 参考视频（≤5 或 ≤10）/ 参考音频（**从音源库选**，≤5 或 ≤10）/ 模式·分辨率·比例 / 时长（数字输入）·条数·种子 / 配音·扩写·水印 |
| 右栏 | 生成记录分**「生产中」与「历史」两组**（生产中带绿点、置顶；历史默认铺最近 8 条，可「展开更早」）：状态徽标、进度、参考素材缩略、分镜视频网格（可直接播放/下载）、取消与删除 |
| 轮询 | 4 秒一次，仅在本页可见且存在进行中任务时轮询，切走即停 |

三种典型用法：

1. **文生视频**：只写提示词 → 模式留「自动」→ 引擎按 `mode=reference` 提交。
2. **参考图生视频**：拖入 1–50 张图（wan3.0 官方上限 10 张），提示词里写「图1 的人物…」。
3. **视频编辑 / 改风格**：拖入 1–5 段参考视频（可再配音频），提示词写「视频1 …」→ 模式「自动」会推断成 `edit`。

## 2. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/videogen/tasks?limit=40` | 任务列表（普通账号只看自己，admin 可看全部）；`{ ok, items[], configured, reason }` |
| GET | `/api/videogen/tasks/<id>` | 单个任务详情 |
| POST | `/api/videogen/tasks` | 建任务，JSON：`model, prompt, negative_prompt, mode, resolution, ratio, duration, count, seed, audio, prompt_extend, watermark, upload_ids[], video_ids[], audio_ref_ids[], audio_ids[]` → 201 |
| POST | `/api/videogen/upload` | **原始字节流**上传参考视频/音频：`X-Kind: video\|audio`、`X-File-Name`（URL 编码）、body 为文件本身 → `{ ok, upload_id, kind, name, size_mb, duration? }` |
| GET | `/api/videogen/tasks/<id>/videos/<n>` | 第 n 条成品（支持 Range；`?download=1` 变附件） |
| GET | `/api/videogen/tasks/<id>/refs/<kind>/<n>` | 参考素材回看（kind ∈ image/video/audio） |
| POST | `/api/videogen/tasks/<id>/cancel` | 取消；排队中直接置「已取消」，生成中打断轮询 |
| DELETE | `/api/videogen/tasks/<id>` | 删除任务（生成中 409） |

参考图不走上表的上传接口，直接复用 `POST /api/uploads`（JSON + base64，格式/20MB 校验在那边）；
建任务时只传 `upload_ids`。任务创建后图片会**复制**进 `web-data/videogen/files/<id>/image<n>.<ext>`，
uploads 目录后续被删也不影响复现。

### 2.7 记录分区与「参考音频从音源库选」（2026-12-11）

- **记录页分区**：`renderTasks()` 把任务按 `active` 拆成两组——`生产中`（排队中/生成中，绿点、置顶）
  与 `历史`（已完成/失败/已取消）。历史默认只铺最近 8 条，剩余给一个
  「展开更早的 N 条」按钮（每次 +20），避免记录多了整页刷屏。状态文案改成「N 个进行中 · 共 M 条」。
- **参考音频不再现场上传**：左栏的音频区从 `<input type=file>` 换成
  「从音源库下拉选 → 加入」，与「管理 → 参考音源库」共用同一份素材（上游 `app/web/audio_refs.py`）。
  前端 `GET /api/audio-refs` 拿列表（含现签试听 URL），加入后只记 `id`；提交时传 `audio_ref_ids`。
- 服务端 `VideoGenManager._resolve_audio_ref()` 现查清单拿到 COS Key，`_copy_audio_ref()`
  把对象读出来写进任务目录 `audio<n>.<ext>`，再走原来的「本地文件 → COS → `audioUrls`」链路——
  **客户端不能自己拼 COS 路径**。旧字段 `audio_ids`（直传 upload_id）保留兼容，两者可混用，
  序号按「直传在前、音源库在后」连续编号；总数仍受每个模型的参考音频上限约束。
- 音源不存在 → 404「所选参考音源已不存在，请刷新页面后重选。」；音源库未启用（无 COS）→ 503。
- 任务详情里音源库来源的音频 ref 多带一个 `ref_id`，其余字段与直传一致。

### 2.5 双模型（wan3.0 / HappyWan）

两个模型**共用同一个端点、同一把 Key**，`POST /api/videogen/tasks` 里用 `model` 选择；
不传则回落到 `server/config.json` 的 `wan.model`（认不出时用 `wan3.0-video`）。每个模型的时长范围
（`duration.min/max/default`，2026-12-11 起前端改为数字输入，可直接填任意整数秒）、上限与
「支持哪些开关」都由 `GET /api/bootstrap` 的 `service.videogen.models[]` 下发，
前端不复制规则。

| | `wan3.0-video`（Wan 3.0） | `happywan`（HappyWan） |
| --- | --- | --- |
| 参考图 | 官方 ≤10 张（本页可上传 **50** 张，超出由 API 拒绝） | 官方 ≤50 张（本页同样按 50 放行） |
| 参考视频 | ≤5 段，单段 1–15 秒、总 ≤15 秒 | ≤10 段，单段 1–45 秒、总 ≤45 秒 |
| 参考音频 | ≤5 段 | ≤10 段 |
| 输出时长 | 2–30 秒的任意整数或 `-1` | 2–45 秒的任意整数或 `-1`（编辑固定 `-1`） |
| 输入+输出总时长 | ≤30 秒 | 不叠加校验 |
| 提示词上限 | 20000 | 25000 |
| `seed` | 支持 | **不支持**（请求里会被忽略，前端置灰） |
| `negative_prompt` | 支持 | **不支持**（忽略并置灰） |
| `prompt_extend` | 支持 | **不支持**（忽略并置灰） |
| 编辑比例 | 可选（`adaptive` 以外的也行） | 固定 `adaptive`（跟随参考视频） |
| 请求体差异 | `parameters.seed` / `prompt_extend` / `input.negative_prompt` | `parameters.reference_task_type`（`edit`/`reference`/`auto`），不带上面三项 |

映射在 `app/wan_api.py`：`resolve_video_model()` → `model_limits()` / `MODEL_LIMITS`，
`to_wire_body(body, provider, model)` 里 HappyWan 走 `_happywan_wire_body()`（其余走原来的
`_dashscope_wire_body()`）。`validate_task()` 按模型做二次校验；`WanClient.build_body()` 用
`cfg.model`，自由视频每条任务按 `record["model"]` 临时构造 client（`manager._make_client`）。

### 2.6 小批量 / 大批量也放开模型选择

小批量（试跑）与大批量（建批次）页面各有一个「视频模型」下拉，选项与说明来自同一份
`GET /api/bootstrap` → `service.video_models[]`（`app/videogen/models.py::MODEL_CHOICES`），
页面不写死模型名；`service.default_video_model` 是当前服务端默认（`resolve(config.wan.model)`）。

| 页面 | 参数落点 | 冻结粒度 | 说明 |
| --- | --- | --- | --- |
| 小批量 | `POST /api/jobs` 的 `model` | 单任务 | 提交时把所选模型**解析成具体键**存进 `jobs/<id>.json` 的 `model`（不存空），历史/详情/重跑都显示与沿用；重跑老任务（无 `model`）按服务端默认 |
| 大批量 | `POST /api/batches` 的 `model` | 批次 | 与画质/时长/定妆图同级冻结，建好不可改（换模型只能新建批次）；每轮生产原样写进 job，`runs[]` 留快照 |

口径：

- **不传 = 跟随默认**。空字符串/缺省都回落到 `config.json → wan.model`，老调用方与老数据零迁移。
- **认不出立刻 400**，绝不静默回落成另一个模型（请求体与计费口径完全不同）；版本别名
  （如 `happywan-pro`）按 `resolve_video_model()` 归到主模型。
- HappyWan 在换装批量里 `mode` 恒为 `edit`（模板视频就是参考视频），因此命中「编辑固定
  `duration=-1`」的硬约束：**输出时长跟随模板**，批次上的「固定 7 秒 / 自适应」对它不生效
  （引擎 `_run_one` 把 `request_duration` 钉成 `-1`，预期时长改用模板时长，避免把正常成片
  误判成「时长不符」）；wan3.0 仍按批次口径。页面提示已写明，计费按实际模板长度算。
- 音色/配音、画质、在飞名额、计费口径与原来一致；模型只影响请求体字段（`model` 与
  `parameters.reference_task_type` 等）。

## 3. 参数口径（`app/videogen/models.py`）

| 字段 | 取值 | 备注 |
| --- | --- | --- |
| `model` | `wan3.0-video` / `happywan` | 下拉切换；默认取 `config.json.wan.model`，认不出用 wan3.0-video |
| `mode` | `auto` / `reference` / `edit` | `auto`：有参考视频→`edit`，否则→`reference`；`edit` 必须至少 1 段参考视频。**页面默认 `edit`** |
| `resolution` | `480P` / `720P` / `1080P` | **页面默认 720P** |
| `ratio` | `adaptive` / `21:9` / `16:9` / `4:3` / `1:1` / `3:4` / `9:16` | **页面默认 9:16**；`reference` 模式不允许 `adaptive`（引擎会拒），选了会自动回落；HappyWan 编辑固定 `adaptive` |
| `duration` | 2–30（wan3.0）/ 2–45（happywan）或 `-1` | `-1` = 自动（仅 `edit` 有意义）；`reference` 下 `-1` 归 5 |
| `count` | 1–4 | 每次提交都重新提交一次引擎（不是一条任务多段） |
| `seed` | 空 / `-1` / 0–2147483647 | 空表示不传；**HappyWan 不支持，填了也忽略** |
| `audio` | bool | 生成配音；**页面默认勾选** |
| `prompt_extend` | bool | 提示词扩写；传 `fileUrl`/`linkUrl` 时引擎要求必开；**HappyWan 不支持** |
| `watermark` | bool | 加水印 |

硬约束（超了直接 400，文案中文，按模型取值）：提示词 ≤20000（HappyWan 25000）、反向提示词 ≤2000、
参考图 ≤50（wan3.0 官方上限 10 张，页面放行到 50 由 API 判定，单张 ≤20MB；HappyWan 官方 50）、
参考视频 ≤5（HappyWan 10，单段 1–15 / 1–45 秒、总 ≤15 / ≤45 秒、
单段 ≤100MB、mp4/mov/m4v）、参考音频 ≤5（HappyWan 10，wav/mp3、≤15MB）、
输入总时长 + 输出时长 ≤30 秒（HappyWan 不叠加校验）。

**参考视频 / 音频必须有公网 URL**：官方不接受 Base64，所以 COS 关闭时这两类素材会报
「参考视频/音频需要开启 COS…」——纯文生视频和图生视频不受影响（图片走 Base64）。
参考素材上传到 `{COS clean_prefix}/output/free/`，沿用现有 `output/*` 的 CAM 授权，不用改桶策略。

## 4. 数据落在哪

| 路径 | 内容 |
| --- | --- |
| `web-data/videogen/tasks/<id>.json` | 任务记录（32 位 hex id、owner、`model`、参数、`refs`、`shots[]`、状态、消息） |
| `web-data/videogen/files/<id>/` | `image<n>.<ext>` / `video<n>.<ext>` / `audio<n>.<ext>` 参考副本 + `shot-<n>.mp4` 成品 |
| `web-data/videogen/uploads/<id>.json` | 参考视频/音频的元数据（`file` 指向上传的真实文件） |

没有 GC：删任务会连 `files/<id>/` 一起删，但 `uploads/` 里的原文件不回收（与 `web-data/uploads` 同债）。

## 5. 并发与计费

- 独立 `queue.Queue` + 守护线程，线程数取 `server/web.json` 的 `videogen_max_inflight`（默认 2，钳 1–8）；
- 提交与轮询复用进程级的**同一套**限流桶（250 RPM / 15 RPS）和**同一个在飞池**（走 `global_small_inflight()`，
  与快速通道共享 12 个名额）——所以它不会绕过全站额度，也不会挤占大批量主池；
- 计费秒与预估金额用 `estimate_cost(usage, resolution, settings.price_map())` 记在每条 `shots[]` 上，
  但只在 admin 的返回里出现（`public(..., admin=True)`）；
- 先记账再下载，下载失败也算「云端已出片」。

## 6. 已知限制

- **重启不续传**：进程重启时还处于「排队中/生成中」的任务会被标成「生成失败」，不会自动重新提交（与生图 tab 一致）。
- 取消是协作式的：`wait_task` 每 0.5 秒检查一次 `cancel_requested`，但已经提交的引擎任务不会撤回（照常计费）。
- 一条任务里 `count>1` 是**串行**跑的，第 2 条要等第 1 条出片。
- 任务 id 是 32 位 hex，与 job/batch 的 12 位 hex 不同，别混用路径。

## 7. 测试

```bash
python tests/test_videogen.py     # 离线、不花钱：13 组用例，桩掉 WanClient / uploader / 下载
python tests/run_all.py           # 全套（含本 tab）
```

覆盖：bootstrap 选项（含双模型能力）、文生视频、图生视频、参考视频编辑（含音频）、
参考音频从音源库选（现取关键值拷入 + 音源不存在 404）、
HappyWan（45 秒 / wire 字段映射 / 忽略种子与反向提示词）、Range/下载/素材回看、
参数校验 400、owner 隔离与 admin 全量、401、取消、删除。

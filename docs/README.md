# 文档索引

> 项目只有一条产品线：**局域网网页版**。先读 [AGENTS.md](../AGENTS.md)（入口地图），
> 再看 [architecture.md](architecture.md)（代码架构）。

## 一、网页版

| 文档 | 内容 | 时效 |
| --- | --- | --- |
| [core-code-and-migration.md](core-code-and-migration.md) | **核心代码导读 + 迁移手册**：搬什么/不搬什么、配置与数据清单、八步迁移、必改的硬编码地址、验收清单、已知坑 | 2026-11-10 |
| [core-code-and-migration.docx](core-code-and-migration.docx) | 同上手册的**排版版（Word，16 页）**，给不看仓库的人传阅用；由 [scripts/build_migration_docx.py](../scripts/build_migration_docx.py) 从 md 生成，改内容先改 md 再重跑脚本 | 2026-11-10 |
| [architecture.md](architecture.md) | **代码架构**：分层、线程模型、请求/批次生命周期、额度闸门、数据模型、接口表、前端结构、排障 | 2026-11-02 |
| [batch-archive.md](batch-archive.md) | **批次永久档案**：款号/提示词/参考图落盘、触发时机、下载与补档、备份恢复、已知边界 | 2026-11-14 |
| [persona-libraries.md](persona-libraries.md) | **人物库**：模板视频按人分库（A/B/C…）、schema 4 数据模型、接口与权限、前缀命名、迁移回滚、UI 三处入口 | 2026-12-10 |
| [project-summary-20261102.md](project-summary-20261102.md) | 现状：参数表、能力清单、运维手册、风险 | 2026-11-02 |
| [account-usage-and-quota.md](account-usage-and-quota.md) | 单 Key 共用、创建/轮询双额度、账户用量与金额口径 | 2026-11-02 |
| [web-lan.md](web-lan.md) | 局域网部署、访问地址、常见网络问题 | 2026-10 |
| [dev-runtime-split.md](dev-runtime-split.md) | **运行区/开发区分区**：布局、发布流程、切换与回滚、打标器归属 | 2026-11-06 |
| [ui-rollback.md](ui-rollback.md) | 界面改版的基线、回滚步骤与改版约定 | 2026-11-02 |
| [refactor-requirements.md](refactor-requirements.md) | **前后端重构准备**：功能全景盘点、9:16 大预览与标签筛选编辑排版需求、重构硬约束与待决策清单 | 2026-11-17 |
| [new-project-plan.md](new-project-plan.md) | **新项目重构计划**：独立项目换装 Studio（Vue3 + FastAPI），不动现役网页；新老区别、目标架构、里程碑、迁移与回滚 | 2026-11-17 |
| [ps-assistant.md](ps-assistant.md) | **PS 助手 tab（去紫）**：算法口径、接口与错误码、结果缓存、像素上限与排障 | 2026-11-09 |
| [free-video-tab.md](free-video-tab.md) | **自由视频 tab（通用 wan3.0）**：文生/图生/视频编辑、接口、参数口径、数据落盘、并发与计费、已知限制 | 2026-11-10 |
| [production-data.md](production-data.md) | **生产数据镜像（SQLite 只读副本）**：表/视图字段、金额口径、Python/LLM·Excel·Power BI 接法、新鲜度与排障 | 2026-11-12 |
| [llm-data-access.md](llm-data-access.md) | **给 LLM / Agent 的数据获取指南**：连接方式、schema 速查、自然语言→SQL、字段口径与坑 | 2026-11-12 |
| [feishu-daily-report.md](feishu-daily-report.md) | **每日生产数据自动同步飞书**：三张表结构、统计口径、18:00 计划任务、幂等/自愈、配置与排障 | 2026-11-12 |
| [web-tag-filter-handover.md](web-tag-filter-handover.md) | 标签筛选改造交接（含清单适配细节） | 2026-10-30 |

## 二、引擎 / 协议 / 存储

| 文档 | 内容 |
| --- | --- |
| [wan-3.0-reference-to-video.md](wan-3.0-reference-to-video.md) | 官方 `wan3.0-video` 接口规格：字段、约束、状态机、计费、存储 |
| [adr-002-aliyun-wan3-official-api.md](adr-002-aliyun-wan3-official-api.md) | 从 RunningHub 切到官方 API 的决策、风险与回滚 |
| [adr-001-cos-client-credential.md](adr-001-cos-client-credential.md) | 客户端持有 COS 密钥的已接受风险与收口方式 |
| [cos-setup.md](cos-setup.md) | 建桶、CAM 最小权限、报错对照、费用 |
| [backup-tag-store.md](backup-tag-store.md) | **标签库真源备份**：每日导出到 COS、保留策略、恢复步骤 |
| [template-tagging.md](template-tagging.md) | 视频打标工具：标签、导入导出、与网页共用真源 |
| [templates-500.md](templates-500.md) | 模板从本地视频到「程序能用的清单」 |
| [prompt-library.md](prompt-library.md) | 提示词模板库（网页「提示词」下拉的数据来源） |

## 三、评审记录

| 文档 | 内容 | 基线 |
| --- | --- | --- |
| [code-review-20261103.md](code-review-20261103.md) | 全仓代码评审：2 个 P0 / 24 个 P1 / P2 清单，含触发条件、修法、已核实无问题项与修复顺序 | `0abf5f5` |
| [code-review-20261107.md](code-review-20261107.md) | 计费链路专项复审：4 个 P1（配额绕过/竞态、复查与重试竞争）、2 个 P2，含离线复现与回归用例 | `d1c0990` |
| [fix-20261103-p0.md](fix-20261103-p0.md) | 第一批修复记录（P0）：调度线程兜底、非成功终态不再报「全部完成」，含行为变化与测试 | `0abf5f5` |
| [fix-20261103-billing.md](fix-20261103-billing.md) | 第二批修复记录（计费）：先记账后下载、提交结果未知、限流惩罚封顶、批次生产原子性 | `40330f6` |
| [fix-20261103-tags.md](fix-20261103-tags.md) | 第三批修复记录（标签真源）：强制 revision、导入合并、fsync 与写盘回滚、xlsx 往返、上传时间语义 | `a58646d` |
| [fix-20261103-http.md](fix-20261103-http.md) | 第四批修复记录（协议面与并发）：登录限流分桶、chunked/411、socket 超时与连接上限、`web.json` 并发写、zip 临时名、取消能打断轮询 | `90585dc` |
| [fix-20261104-batch5.md](fix-20261104-batch5.md) | 第五批修复记录（金额下发、状态机与前端）：金额按角色裁剪、等待超时终态化、重试归属、EXIF 方向、COS STS token、前端 pending 同步与上传超时、P2 安全项 | `7d980dc` |

## 维护约定

- **新增文档**：放进对应分组，并在 [README.md](../README.md) 文档索引里同步一行；
- **过期文档**：不删，文件头加一段 `⏸ 已过期` 并注明替代文档；
- **命名**：文件名描述内容而不是当时的实现，例如 `account-usage-and-quota.md` 而不是 `per-account-api-key.md`
  （后者容易让人以为现在仍是“每账户一把 Key”）。

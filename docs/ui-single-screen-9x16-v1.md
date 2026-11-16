# 单屏 9:16 UI 方案存档 · V1

存档日期：2026-11-14  
状态：已按本方案在开发版实施独立 Studio 层；生产运行区未修改。实施与验证边界见 `docs/ui-rollback.md` 第九节。

## 1. 已确认的设计约束

1. 保留现有业务功能、接口、数据结构、生产流程与旧版回退。
2. 页面以 1366×768 为单屏设计基准，页面本身不滚动；长模板、历史等列表只在固定区域内滚动。
3. 全局采用 48px 顶栏与 56px 工具轨道，取消大标题、说明段和层层堆叠的大卡片。
4. 小批量的核心不是大提示词编辑器，而是：大定妆图、大模板视频预览、便捷模板筛选。
5. 定妆图是左侧视觉主体；细节图缩为约 32–40px 的缩略图带。
6. 全项目视频以 9:16 竖屏为主。模板、历史、视频库、自由视频等主预览必须使用 9:16，不再以 16:9 横屏框承载。
7. 生图、PS、素材检索和节点画布按各自素材类型设计，不强行改成视频比例。
8. 参数、提示词与提交操作集中在检查器或固定底部操作条，不让用户滚动寻找提交按钮。

## 2. 当前有效草图

| 功能 | 当前采用的结构 | 草图 |
| --- | --- | --- |
| 小批量试跑 | 大定妆图 + 大 9:16 模板 + 纵向候选列表 + 紧凑参数 | https://aka.doubaocdn.com/s/XuDs9SQR95 |
| 大批量生产 | 批次抽屉 + 模板表 + 9:16 选择检查器 | https://aka.doubaocdn.com/s/VnIid2MAUP |
| 历史任务 | 高密度任务表 + 9:16 生成视频详情 | https://aka.doubaocdn.com/s/o4gvN8IhEl |
| 管理 | 账户表 + 用量 + 提示词库的单屏控制台 | https://aka.doubaocdn.com/s/BOhOQ7acar |
| 视频库 | 筛选树 + 视频表 + 9:16 预览/打标检查器 | https://aka.doubaocdn.com/s/O8WTtgifY6 |
| 素材检索 | 素材网格占满工作区 + 可收起选中素材检查器 | https://aka.doubaocdn.com/s/brOrOLmpKE |
| PS 助手 | 中央前后对比画布 + 右侧处理参数 | https://aka.doubaocdn.com/s/HpVUkdWFqd |
| 生图 | 结果画布 + 底部提示词 Dock + 右侧设置 | https://aka.doubaocdn.com/s/vE3SU8hwfl |
| 自由视频 | 9:16 播放器 + 竖向镜头结果 + 底部提示词 Dock | https://aka.doubaocdn.com/s/2Ti26mlQ1E |
| 画布 | 节点占满工作区 + 悬浮工具与素材库 | https://aka.doubaocdn.com/s/zxhsphglPP |

## 3. 被后续修订替代的过程草图

这些图片保留用于追溯，不作为实施依据。

| 版本 | 草图 | 替代原因 |
| --- | --- | --- |
| 小批量：素材带 + 大提示词区 | https://aka.doubaocdn.com/s/VHB83WFVh1 | 用户明确定妆图、模板预览和筛选才是核心 |
| 小批量：横屏双预览 | https://aka.doubaocdn.com/s/VQrscCqWlM | 项目改为明确 9:16 竖屏优先 |
| 大批量：横屏选择检查器 | https://aka.doubaocdn.com/s/9GCK8gyV2A | 竖屏修订 |
| 历史：横屏详情 | https://aka.doubaocdn.com/s/AlinN9QEvz | 竖屏修订 |
| 视频库：横屏预览 | https://aka.doubaocdn.com/s/6np9hBEUQs | 竖屏修订 |
| 自由视频：横屏播放器 | https://aka.doubaocdn.com/s/DlxCmVxbu2 | 竖屏修订 |

## 4. 实施边界

- 新业务层不得修改业务 DOM id、既有事件绑定、接口字段、权限、调度、数据目录和计费口径。
- 初始化脚本继续使用同源外部文件，不能改回内联 `<script>`，以免被服务端 CSP 拦截。
- 原始业务 CSS/JS 继续保留；旧版入口与 `Alt+M` 回退机制不得被新视觉层移除。
- 后续新风格应另建 V2 设计与实现版本，不覆盖本文件及上述草图链接。
- 本存档记录设计方案与草图；代码实现位于 `studio.css` / `studio.js`，不代表已创建新的 Git 标签、已发布或已通过全部测试。

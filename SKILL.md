---
name: sansheng-distribute
description: 将已有文章、图文和视频分发到社交平台，或整理小红书离线取稿包，处理发布、核验与续跑；按需检查评论、整理互动和回复。文章创作、排版及视频制作仍由各自内容 Skill 负责。
metadata:
  version: "0.15.2"
---

# 叁笙分发

当前为实验版。接收生产端定稿和媒体位置，按指定平台、账号、终点执行；平台能力逐项验收，不因安装 Skill 就开启发送。

作者要手动取稿或本机启用小红书纯本地偏好时，直接读[离线取稿](references/xhs-offline.md)。跳过账号与浏览器设置，只用本地交接、取稿和可选的人工回执，不接入平台或任务。

## 先确认目标与账号

- 预览只做本地检查和打包。各平台可分别改编标题、长度与素材，保留原意和素材权利。
- 草稿与公开发布分开授权，核对平台、账号、内容摘要与终点。执行前读[平台选择、评论与批量预检](references/dispatch-platforms.md)及[执行与恢复命令](references/dispatch-commands.md)。
- 只查状态用 `status` 或 `resume`。续跑前核对原账本、授权范围、账号锁和已完成步骤。`continue-youtube` 可能写入，不能拿来查询。
- 评论发现、回复或特殊平台操作先查[平台选择、评论与批量预检](references/dispatch-platforms.md)。评论读取权限不包含发送。
先运行 `python3 setup.py --show-profile` 核对实际配置与账本；新安装使用 `sansheng-distribute` 目录，既有 `sandy-publish` 默认路径和变量继续识别。新旧账本并存时明确选定，不自动迁移。`python3 setup.py --doctor` 只做本地检查。所选浏览器模块使用 `--prepare-runtime` 准备固定依赖，`--runtime-status` 检查版本，`--browser-status` 只读核对专用 Chrome；详见配置指南。秘密不进交接包、Git 或输出。

## 不可丢失的边界

1. Write 决定排版和媒体位置，Video 提供成片；按 `media_slots` 插入，不猜位置、不重排文章。零个或多个匹配先修交接。
2. 区分上传素材、插入播放器、发表、群发。普通素材 ID 不冒充原生播放器 ID；API 按账号和媒体类型实测，不支持时操作编辑器可见功能补齐。
3. 草稿不自动升级公开发布。先准备具体可审阅内容，一次明确授权内连续执行；登录/平台验证确需本人时才接手。
4. 小红书最后点击由作者完成，受限账号只准备本地包；腾讯视频 `tencent_video`、视频号 `wechat_channels`、公众号 `wechat` 分别建目标，不能互相替代。
5. 结果未知先查询，不能重复上传/点击。成功要有账号、远端 ID 和内容读回；上传完成、受理、审核中均不叫发布完成。
6. 每次按目标核对回执，异常和续跑点记在本次任务。重复出现或已明确决定长期采用时，才按[分发复盘](references/retrospective.md)更新对应规则。
7. 浏览器遵循当前 Agent 的电脑工具约束，核对专用 profile；默认后台执行，不主动激活 Chrome 或切换前台标签。本人扫码、验证等确需交互时再提示；通道失败不切作者日常浏览器，不换技术绕过限制。CDP 驱动、点击遮挡核对与可选拟人输入见 [浏览器执行](references/browser-execution.md#cdp-驱动与拟人输入cdp_driver)（`SANSHENG_CDP_DRIVER`，默认原 Playwright）。

支付宝生活号按[生活号工作流程](references/alipay.md)使用；其真实自动投稿与稳定作品身份读回尚未完成验收。

新增适配器先锁上游版本与许可，再实现执行、独立查询；只填表的脚本不能登记为完整发布能力。未验收能力保持 disabled；已有授权的首次草稿/预填试验使用精确 `acceptance_runs`；首次公开投稿使用验收方法中的独立 `first_publication_runs`，绑定单次内容、账号、终点及有效期，不临时开放整个平台。

## 名称与兼容

正式名称为「叁笙分发」`sansheng-distribute`，作为通用能力公开；实验阶段按平台能力表使用。旧 `sandy-publish/scripts/` 只保留脚本转发入口，不再有独立 Skill 入口。

更名保留既有默认配置、状态目录以及 `SANDY_PUBLISH_PROFILE` / `SANDY_PUBLISH_STATE` 环境变量；新旧脚本读取同一账本，不迁移或复制任务。指定了 `--state-dir` / `--profile` 的工程继续使用原值。不要因改名新建空账本或重复建稿。

职责：Write / Video 等生产端负责内容成品和媒体位置；本 Skill 负责平台分发，不负责 Skill 开源或网站部署。

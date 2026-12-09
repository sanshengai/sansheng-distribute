# Agent 浏览器执行接力

X 官方[自动化规则](https://help.x.com/en/rules-and-policies/x-automation)禁止通过网站脚本等非 API 方式自动化。对 X 默认准备本地发布包交作者手动操作，或使用已授权的官方 API；过去的浏览器实测并不证明符合现行平台规则。其他平台按实际规则和宿主约束判断。

本接口把运行时的账号锁与当前 Agent 的执行工具连接起来，不启动独立发布 APP。优先使用宿主允许的专用平台工具或已有发布脚本；通用电脑操作按当前会话的工具规则执行。某一电脑通道失败，只能说明该通道不可用，不能据此判定所有既有发布入口都失效。若工具规则要求切换 CDP/Playwright 前由用户明确指定，就先说明具体限制并取得该选择；不能借切换技术绕过限制。始终核对专用 Chrome profile，不切作者日常浏览器。

浏览器导航超时后，先核对当前 URL 与标题，确认已到目标站点再读取正文。聊天、凭据或授权页面的正文与侧栏预览可能含秘密；不直接输出整份页面摘要，也不能只按“消息”等关键词筛行。输出前整行遮蔽 `AppId`、`AppSecret`、token、密钥及授权码等内容；若凭据误入输出，先停止自动续跑并向作者说明已知范围，建议撤销或重置，不改写会话历史。作者了解后明确选择保留原凭据时，记录决定并按既有授权继续，不把预防建议变成未经用户要求的强制门。

## 配置与调用

普通浏览器平台的 execute 和 verify 都指向 `scripts/agent_adapter.py`，分别传 `execute`、`verify`；`timeout_seconds` 设为 2100，接力器默认最多等待 1800 秒。路径按本机实际安装位置配置；能力在真实账号验收前保持关闭。

1. 完成 `check / prepare / authorize`，使用实际授权，不额外要求作者逐平台点击。以宿主可续查的后台命令运行 `publish.py run ...`，保留命令 session ID；不要让一个工具调用阻塞半小时。浏览器也默认在后台操作，不主动激活应用或切换前台标签；需要本人扫码或验证时再提示。
2. 运行时产生 `<state-dir>/requests/<key>.json`。执行 `agent_adapter.py inspect --request <该文件>` 取得当前阶段、nonce、目标、快照和媒体清单。
3. 核对专用浏览器 profile 与实际账号。按当前页面观察操作，不使用文档中的旧索引或猜测按钮。每次远端写入前重新 inspect，确保接力仍存活；超时/退出后只查已有结果，不继续点击提交。
4. execute 阶段填稿/上传/按授权提交，取得真实可恢复草稿身份或内容 ID；立即以本阶段观察记录回应 pending。不能把本地 job key 或普通首页 URL 冒充远端身份。
5. 运行时随后启动新的 verify 阶段。重新打开草稿/管理列表/内容页独立读回账号、文案、媒体、封面和终点。回执 nonce 与 execute 不同，不复用旧页面观察作成功证据。
6. 保存脱敏的实际观察记录，计算文件 SHA-256；生成响应 JSON，调用 `agent_adapter.py reply --request ... --response ...`。脚本核对当前阶段、身份、证据存在与哈希。等待原发布命令返回最终状态。

响应合同：

```json
{
  "nonce":"inspect 返回的本阶段 nonce",
  "observed_phase":"同一个本阶段 nonce",
  "evidence":[{"path":"/absolute/path/本阶段观察记录.txt","sha256":"实际文件哈希"}],
  "observation":{
    "manifest_digest":"请求中的版本指纹","target_id":"实际 target id",
    "platform":"目标平台","account":"目标账号别名",
    "state":"pending","remote_id":"平台实际身份","content_verified":false
  }
}
```

verify 按终点返回 draft_ready / prefill_ready / published；正式发布附 HTTPS 永久链接。审核中返回 pending。只有独立查询确认从未提交才可返回 not_submitted + absence_verified；网络失败、看不到列表项不等于未提交。证据校验不能证明 Agent 陈述为真，必须保留实际观察，不能把离线样例填成验收。

小红书只能预填或留草稿，最终按钮由作者操作；账号受限时不启动浏览器执行。登录成功、编辑页可用或能够选片都不证明限制解除；用户确认仍封禁时保留私有受限标记，暂停本轮上传。恢复前核对当前账号的限制提示或明确解除结果，不按估算天数自动解禁。普通平台无需为了该接力让作者手动操作。

## 各平台的操作差异

以下是待真实账号验证的工作指引，不是已经测试过的选择器或发布能力。

| 平台 | 操作重点 | 独立读回 |
|---|---|---|
| X | 普通帖与长文章使用不同入口；先看实际账号的长度/视频权限。普通文本、图片、视频使用当前 compose；长文不自动改成线程 | 打开真实状态链接或保存的文章草稿，核对正文、媒体数量、视频可播放、链接；上传进度完成不代表发出 |
| 微博 | 宝玉上游只预填，不将其退出成功视为发布；按当前界面区分普通微博、视频、文章，保留话题及链接 | 从自己内容列表重新打开对应条目，绑定真实 ID、账号、文本与媒体；审核中保留 pending |
| 抖音 | 创作者后台上传视频，等待处理；核对封面、标题/说明、话题和页面要求的声明，声明依据真实来源 | 内容管理列表独立读取对应作品与审核状态；不能把“投稿成功”直接当公开可看 |
| 微信视频号 | 使用微信视频号助手，核对视频号ID、当前短标题与描述字段、封面比例、AI/原创声明和合集 | 从内容管理重新读取实际作品ID、描述、封面、合集与审核/可见状态；分享入口提供链接才登记永久链接，不拼接猜测 |
| 腾讯视频 | 使用腾讯视频创作平台，核对登录身份、入驻权限、内容类型及分类；不是视频号 | 平台内容列表与实际 v.qq.com 内容页相互核对；视频号的 ID、链接或 SAU tencent 不能代用 |
| B 站 | 确认分区、自制/转载、标题、简介、标签、封面；字幕按平台实际支持单独上传，不能静默丢弃 | 记录实际稿件身份与审核状态；正式可见后获取永久链接并播放核对 |
| 小红书 | 账号可用才预填；检查图序、封面、标题、正文和话题，最终按钮留给作者 | 预填只能报告 prefill_ready；没有可恢复编辑身份则明确仅本地包/当前页面，不伪造 draft ID |

入口来源：X/微博见锁定的 [上游来源](sources.json)；[腾讯视频创作平台](https://cc.v.qq.com/)（2026-10-24 官方搜索结果确认入口，登录内上传链未验证）。其他平台从其官方页面当前入口进入，不在未观察页面上猜 URL/DOM。

## 公众号补媒体

公众号仍由 API execute/verify；配置 `continue` 为 `agent_adapter.py execute`。API 首次建稿读回后返回 native_media_insertion_required。调用 `publish.py advance ...` 会再次只读核验，然后在同一账号锁和已有授权内交给 Agent，结束后再走官方 API 核验。操作细节及媒体回执见 [公众号](wechat.md)。继续阶段不得新建稿、整篇重贴或更换远端 ID。

请求中的 `continuation` 带本次待办。`external_link_repair_required` 仅补 `link_work` 指定的完整网址；完成、保存、读回后再进入媒体阶段。不要把修复阶段当作任意修改正文的授权。

本机 Chrome CDP 的文件上传：Playwright `set_input_files` 可能把 CDP 连接当作远端，拒绝超过 50 MB 的文件。仅在已核实 Chrome 和文件均在本机且 profile 正确时，可用 CDP `DOM.setFileInputFiles` 向当前已观察到的文件输入节点传本机绝对路径。它不需要压缩或重新制作成片；真正远端浏览器不能使用本机路径冒充可达文件。文件选中和进度到达 100% 均不代替保存、转码、插入与读回。

视频号编辑器中，插入井号文字或空格不一定完成话题转换；逐项回读原生话题实体，尤其检查最后一个话题。发布后只读证据按阶段独立保存，原生返回的媒体校验值可与源文件比较；剪裁后的封面需另查，不能用原片哈希替代封面验收。

## 视频号上传后的处理顺序

2026-10-27 视频号助手实测：封面“编辑”入口可能早于视频裁剪处理完成出现，此时上传封面会被稍后的原生处理结果重置或关闭。等待视频处理时可先填写文案、话题、合集和声明；封面编辑须等同一原稿的原生处理成功，再确认编辑弹窗、保存按钮及保存后状态。此次观察到页面自身的 `post_clip_video` 成功响应含草稿身份；它仅作当前页面处理完成的证据，不作为独立发布 API 调用，也不硬编码为永久接口。换入口时重新核对当前完成信号。

列表读回采用有界等待，以真实作品 ID 合并重复响应；同一 ID 多次返回不算重复投稿，同一封存标题对应不同 ID 则停止自动绑定并调查。提交后列表暂未返回只保留待核验状态，继续查询原任务；不能因固定等待时间结束或一次列表缺项而再次发表。每个执行/核验阶段仍独立读取，不复用上一阶段的响应作新证据。

## 视频号后台标签实测（2026-11-02 S4）

- 后台标签 `visibilityState=hidden` 时，位置下拉的进入动画（`zoom-in-top-enter`）停在高度 0，选项点击判为不可见。先对该页持有焦点模拟（`Emulation.setFocusEmulationEnabled` + `Page.setWebLifecycleState active`，同 `douyin_focus.hold`，不前置窗口），再点「位置」→可见的「不显示位置」；选中后位置区变为 `.post-position-wrap .not-display`，以此回读。
- 原生上传回执：编辑器上传组件的 `fileList[0]`（name、size、extInfo 宽高时长、status=done、percent=100、httpsUrl）逐项与本地文件/ffprobe 比对；发表前页面不给 MD5，发表后用作品 `media[0].md5sum` 与原片核对。原生事件文件须在续接时先载入旧事件再追加，不能被新进程覆盖。
- 原生分享链接：列表行分享图标在后台标签 hover 不触发浮层；打开该行组件自身的 `showFeedShareActionPopover` 并调用其 `handleShowFeedShareActionPopoverChange`，由页面自己的 getShortLink 生成 `https://weixin.qq.com/sph/...`（每次可能不同，均指向同一作品）。不读剪贴板。
- 执行中途停在点击前（未点发表）时：执行接力仍存活就在同一任务、同一标签续接（核对编辑器全文/短标题与封存一致、无 post_create 痕迹），不重传、不新建任务。


## CDP 驱动与拟人输入（cdp_driver）

2026-11 评估 chrome-use 后只吸收三项能力，统一在 `scripts/cdp_driver.py`，全部默认关闭：

| 开关 | 取值 | 作用 |
|---|---|---|
| `SANSHENG_CDP_DRIVER` | `playwright`（默认）/ `patchright` | patchright 是不发 `Runtime.enable` 的 Playwright 补丁版，API 相同；`browser_runtime.connect` 与独立脚本 `from cdp_driver import sync_playwright` 即可切换。 |
| `SANSHENG_PATCHRIGHT_LIB` | 目录 | 默认 `~/.local/share/sansheng-distribute/runtime/patchright-1.62.3`（`python3 scripts/cdp_driver.py --install`，`pip --no-deps --target`，不进锁定运行时）。 |
| `SANSHENG_CDP_ISOLATED` | `1` | patchright 默认在隔离世界执行 evaluate，看不到页面全局；本模块默认改回主世界以保持原脚本语义，设 1 则保留隔离。 |
| `SANSHENG_HUMAN_INPUT` | `1` | 点击前贝塞尔曲线移动鼠标（缓动+抖动），`human_type` 逐字输入带随机间隔；关闭时直接原生点击 / `insert_text`。 |

- 遮挡核对：`CLICK_TARGET`（elementFromPoint，穿透 shadowRoot）要求中心点命中目标自身或后代，且可见、可用、在视口内；`checked_point` 连续两次观测位置一致才点，`safe_click` 不通过抛 `ClickRefused`，不发送任何点击。`browser_runtime.click_background` 早已使用同一规则。
- 后台标签里 Playwright `locator.click()` 会因 rAF 暂停超时，继续用 `click_background`（`mouse.click`）。
- 隔离世界下页面全局不可见；脚本若依赖页面全局，保持默认主世界即可。主世界执行本身只在页面专门诱导时可被识别（rebrowser mainWorldExecution），平时不触发。
- 2026-11-10 专用 Chrome 实测（后台标签）：playwright runtimeEnableLeak 🔴；patchright 🟢，其余项两者均绿。
- 切换顺序：先在 lane 空档验证（微博停在发布前；抖音预填核对双封面位并清理暂存），再在一集正式发布上试用并记录，最后才改为常设。回退：去掉环境变量即可。

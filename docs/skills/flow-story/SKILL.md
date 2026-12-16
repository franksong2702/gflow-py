---
name: flow-story
description: Read local gflow storyboard progress, verify file ownership and hand off one approved shot safely between agents.
---

# 分镜交接 · gflow.story/1

使用 gflow-py 的 `gflow web` 命令和 Flow Quote 扩展。旧命令 `gflow-web` 是同一入口的兼容别名。任何 Agent 都使用同一受信执行环境、同一档案、同一份计划和原始素材、同一 KEY、同一 GFLOW_HOME 和输出目录。一次只允许一个操作者。不同机器或容器只有计划文件时无法判断上一镜是否已提交。停止并请原环境的操作者核对，不创建新 KEY。不要复制登录信息。

## 有选片和审片停点的新计划

仅当计划声明 `gflow.production/1` 时，先运行 `gflow web production status PLAN --key KEY`，按随包的 PRODUCTION.md（仓库 docs/PRODUCTION.md）操作。下文的 story 命令只适用于旧计划。不可换 KEY 或切换执行路径续跑。

每次只做当前获准的一步。图片原件需独立核实并归档，只有选中且审核通过的版本才能用于视频。审片时检查动作因果，例如手接触球后球才能移动。制作人停点必须等本人决定，不得代签。退回后列出保留的镜头、已花和待花积分，重新取得累计预算批准。遇到验证、风控、结果或费用不明立即停止，不自动重交。

## 从本地状态开始

先确认项目已绑定且授权范围明确。缺少所需命令就停止，不切换到普通 CLI 或 MCP 生成。先执行以下只读检查。

```sh
gflow web story-status "$PLAN" --key "$KEY"
```

此操作读本地文件和互斥锁，无需浏览器。任何非零退出、缺字段、无法读档或未知版本均停止。绝不把退出码 0 当作授权。

- `schema=gflow.story/1`。按顺序核对 `shots` 的 step、seconds、frames 和原计划。不要把输出文件名或最近一条结果当作归属证明。
- `state=stop`、`project_pending=true`、`paused` 有值或任一镜为 `reconcile` 时只汇报，禁止新报价、上传、生成、切号、换工具和自动重试。不修改暂停标志。
- `review_plan` 表示未取得整单报价。仅整理计划。准备操作可能上传图片，须单独授权。
- `review_budget` 表示有保存的报价。按顺序给出单镜价格、总额、已预留和上限。已验证的镜头跳过，尚未验证的先停下核对。旧报价没有当前报价效力。
- `files_verified` 表示已核对各镜头文件哈希和本地记录。仍需核对内容、镜头顺序及账单。交付记录包含镜头编号、计划中的相对输出路径、秒数、SHA-256 与审核结论。
- `submitted=false` 只描述本次查询。`billing=unknown` 表示没有完整的流水匹配证据。`observations_matched` 只表示记录一致。`quoted_total` 和 `reserved_total` 都不能当成实际扣点。禁止复制报价冒充实扣。

## 整单中断后的人工核账

仅当 `story-status` 返回明确的 `recovery_shot` 时，才允许在人工独立核实该镜流水并授权后执行本地 `gflow web story-check PLAN --key KEY --activity FILE`。文件使用 `gflow.activity-recovery/1`，包含从 1 开始的镜号 `shot`、该镜原件的 `sha256` 和单条 `observation`。具体格式见仓库 docs/CHROME_STORYBOARD.md。不得从报价反推流水。无法明确归属、金额冲突或存在验证提示时保持停止。

补账不会生成。再次检查本地状态和 `manual_debit` 标记。续作需要明确授权，重新核对活动页、原项目和预算，沿用原计划、KEY 和输出位置。禁止自动重跑。

## 操作边界

仅使用平台明确允许的方式。能登录、能读网页或能操作按钮不证明获准自动提交。未经确认只允许离线整理。遇到验证、限制、账户异常、断线、归属或扣点不明确时立刻停止，等待人工核对。不得绕过验证或尝试替代入口。不要外发项目地址、报价编号、提示词、素材或账号信息。

使用已获准的渠道确认原项目、精确帧顺序、模型、参数、提示词、各镜报价和总预算。批准摘要用于绑定计划，不能代替用户授权。即使零积分也需要生成授权。默认 storyboard 每次最多推进一镜。返回 `verify_billing` 后停下，独立核对流水。仅带有整单授权的 story-produce 可以在每镜核对成功后推进。金额不符立即停止。命令不得放入重试循环。人工认领需要独立确认原项目、尝试编号、媒体编号、原件与内容，未确认时保留占位。

## 完整成片 · Flow Quote 0.2.3

先在同一 Chrome 窗口由操作者选定正确项目，从 Flow 账号菜单的点数链接打开同一账号的 Google One 活动记录首页。在该页点击一次扩展选择只读点数页，再回到项目。两个标签页保持打开，项目保持前台。禁止切换账号。两个页面账号序号必须一致，序号本身不能证明身份。只在拥有同一项目、工具、账单只读权限和有效授权的本机执行。

1. 用 `gflow web doctor`、`gflow web story-ready` 和 `gflow web inspect` 核对环境。要求连接、项目匹配、生成开关均正常，无暂停或待核实记录，活动页返回 readable。只读检查不进入生成流程。
2. `gflow web storyboard PLAN --key KEY` 校验本地计划。核对所有首帧与尾帧的来源、顺序、内容、输出目录和可用空间。先取得上传和添加可见跟踪编号的许可，再加 `--prepare --tag-prompts` 获取网页报价。编号可能影响生成内容。旧计划的保存报价不会自动刷新。
3. 让用户审核整单镜头、提示词和编号模式、帧、时长、输出位置、逐镜报价、合计和上限。必须先确认平台允许执行。所有准备条件满足并明确批准整单生成后，才可以调用一次以下付费命令。不要用它测试连通性。

```sh
gflow web story-produce "${PLAN:?}" --key "${KEY:?}" --output "${NEW_MP4:?}" --confirm "${APPROVAL:?}" --max-credits "${EXACT_TOTAL:?}" --approve-all
```

每镜先读基线，再核当前报价和素材。回执唯一才跟踪结果，核实新增编辑页、完整提示和原件后刷新一次积分页。必须是唯一新增的相符扣点，且余额一致。仅支持当前验证格式和正数报价。额外交易、跨日、记录延迟、余额不符、账户提示等都应停下。未知提交不能重跑。接手时先运行 `gflow web story-status PLAN --key KEY`，不得将未知状态改写为已完成。仅允许在全部既有步骤已核实且续作获准时使用同一计划、KEY 和输出位置。
4. 成片按计划顺序直切，保留原声，缺音轨的镜头填静音，输出 H.264/AAC 竖屏 MP4，720×1280、24 fps。交付前再看画面、动作、衔接和声音。仅重做本地剪辑可用 `gflow web story-export PLAN --key KEY --output NEW.mp4`，必须使用新文件名。技术核验不代表达到了创作标准。
5. 不需要保存余额或截图。只报告镜头、预估和已匹配点数、异常位置、成片路径和核验状态。核账使用时间和余额变化，Google One 的表格没有提供媒体 ID。

## 无账号验收

在仓库中使用已安装的测试环境和 FFmpeg 运行以下命令。前者用合成图片和本地色块视频模拟两个进程交接，后者验证原生通信和第五镜中断。它们都不使用真实 Google 账号。

```sh
python -m pytest -q tests/test_story_handoff.py tests/test_extension_bridge.py::test_storyboard_six_shot_resume
node --test tests/extension*.mjs
```

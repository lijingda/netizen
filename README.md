<p align="center">
  <img src="docs/assets/netizen.svg" width="76" height="76" alt="Netizen">
</p>

<a id="netizen"></a>
<h1 align="center">Netizen</h1>

<p align="center"><strong>在飞书里使用你的编程 Agent。</strong></p>

<p align="center">
  在单聊、群聊和话题中发起任务、补充要求，接收结果与文件。<br>
  在自己的 Linux 或 macOS 主机上运行，复用所选后端的登录、原生会话、Skills 与 MCP。支持 Codex（默认）和 Antigravity。
</p>

<p align="center">
  <a href="https://github.com/lijingda/netizen/releases"><img src="https://img.shields.io/github/v/release/lijingda/netizen" alt="Latest release"></a>
  <a href="https://github.com/lijingda/netizen/actions/workflows/ci.yml"><img src="https://github.com/lijingda/netizen/actions/workflows/ci.yml/badge.svg" alt="Main quality gate"></a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="skills/netizen-user-guide/references/user-guide.md">使用指南</a> ·
  <a href="docs/cli.md">CLI 安装与维护</a> ·
  <a href="docs/CONTRIBUTING.md">参与贡献</a>
</p>

<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/workflow-mobile.svg">
  <img src="docs/assets/workflow.svg" alt="交互示意：在飞书描述任务，执行中补充要求，完成后接收回答并按需发送文件。">
</picture>

<a id="pilot-形态"></a>

## 你可以用它做什么

每个实例在部署时选定一个后端。后端特有的操作由该实例的 `/help` 列出。

- **把任务交给 Agent。** 在飞书中阅读代码、修改项目、整理资料。任务在原生会话中执行，沿用运行主机上的工具和工作目录。
- **边做边沟通。** 普通任务执行时继续发消息，可以补充条件或调整方向；也可以开启
  [过程卡](skills/netizen-user-guide/references/feedback-and-files.md#飞书中的运行反馈)查看进展。
- **带上文件、图片与讨论背景。** 支持图片、逐条引用和[按需读取群聊历史](#按需读取飞书历史)；
  [文件附件](skills/netizen-user-guide/references/messages.md#图片与其他附件)先保存原件到本地，供 Agent 按需读取。
- **取回本轮文件（仅 Codex）。** 默认关闭。管理员可在 [Admin → 默认配置 → 本轮文件](skills/netizen-user-guide/references/admin.md#本轮文件) 开启。
  在回复卡片上点击“发送”取回文件或生成的图片，发送的是点击时的内容，详见[文件说明](skills/netizen-user-guide/references/feedback-and-files.md#查看和发送本轮文件)。
- **保留上下文，另开一条讨论。** 用
  [持久分支](skills/netizen-user-guide/references/fork-side-goal.md#fork-持久分支)在当前聊天或其他群
  创建新话题或切到目标聊天主线，之后独立继续。
- **展开临时讨论，推进持续目标（仅 Codex）。** 用
  [Side](skills/netizen-user-guide/references/fork-side-goal.md#side-临时话题)另开临时话题，或用
  [Goal](skills/netizen-user-guide/references/fork-side-goal.md#goal)让 Codex 围绕目标持续推进。
- **让任务按时开始。** 用自然语言或 `/cron` 创建
  [定时任务](skills/netizen-user-guide/references/scheduled-tasks.md#定时任务)，可每次在独立话题执行，也可在原会话定时继续。
- **记录和跟踪跨会话的工作。** 用[事项](skills/netizen-user-guide/references/work-items.md)记录待办、依赖和参与的会话，
  并在 Admin 中查看看板或列表。事项默认关闭，需要时由实例管理员在 Admin 开启并重启实例。

普通会话的历史由所选后端保存。Codex 会话也可在 Codex App/CLI 中继续使用，App/CLI 中新增的消息不会
自动回填飞书。多个会话可以并行，同一项目的文件目录共享，修改会相互可见。

<a id="安装升级与启停"></a>

## 快速开始

### 1. 准备运行主机

| 需要 | 说明 |
| --- | --- |
| Linux 或 macOS | Linux 使用 systemd user；macOS 14+ 仅支持 Apple Silicon，需已登录桌面 |
| Python 3.11–3.15 | 使用用户选定的环境，不捆绑 Python；生产运行不依赖 Node.js |
| Codex 实例 | 先在运行服务的同一账号下通过 Codex CLI 或 App 登录；不要求全局安装 CLI |
| Antigravity 实例 | 服务账号已安装并登录 agy 1.6.4 或更高版本，登录 shell 的 PATH 可找到 `agy`；登录问题见[登录态说明](docs/deployment.md#antigravity-登录态) |
| 飞书应用 | setup 引导创建或选择机器人应用；按租户要求完成授权、审批、发布和可用范围设置 |

Netizen 使用服务账号的原生登录与工具权限。Codex 实例仅向受信用户开放。Antigravity 实例只供所有者本人使用，飞书应用可用范围只设本人，不在有其他成员的群里启用。
Linux 注销后常驻需要 linger；macOS 服务随桌面登录启动、注销停止。
[完整前置条件](docs/deployment.md#前置门禁)

### 2. 安装 CLI 并创建实例

在选定 Python 环境从 PyPI 安装 `netizen-cli`。源码开发安装见
[贡献指南](docs/CONTRIBUTING.md)。

```sh
python -m pip install netizen-cli
# 也可使用 uv tool install netizen-cli
netizen setup
netizen start
netizen status
```

上例创建默认的 Codex 实例。选择 Antigravity 时运行 `netizen setup --backend agy`，详见[使用 Antigravity](skills/netizen-user-guide/references/user-guide.md#使用-antigravity)。

setup 准备配置、飞书应用、首位管理员和实例数据并注册服务，不默认启动。缺应用凭据或
管理员时会输出浏览器验证链接；Agent 可运行 `netizen setup </dev/null`，逐次转交链接并
保留同一进程，确认后自动保存。已有应用也可用 `netizen setup --admin-open-id ou_...`
指定该应用下的首位管理员；已有名单不会被覆盖。不要把 App Secret 发到聊天里。
start 等待服务真正就绪，每次实际启动均检查管理员配置、数据格式并按需迁移；后台启动
缺配置会明确失败，不等待扫码。

默认实例数据集中在 `~/.netizen`；程序位于选定 Python 环境。用 `--root` 或 NETIZEN_ROOT
选择其他实例，例如 `netizen setup --root "$HOME/work/.netizen" --admin-port 8890`。
同一系统账号下使用同一后端的实例共享该后端的用户状态；服务固定注册时的 Python，终端换 venv 不改变已有绑定。

日常维护用 `netizen update` 更新当前环境并恢复原来运行的实例；它不接受 --root。
Agent／脚本使用 `netizen update --json`：stdout 只输出最终 JSON，进度和包管理器输出
写入 stderr。以 JSON 和退出码判断结果，包验证成功与实例恢复 ready 分别报告。
`netizen remove --root ...` 默认保留数据，--purge 才清理精确范围，-y 只省略确认。
完整流程、失败边界、跨环境切换和卸载见 [CLI 安装与维护](docs/cli.md)。

### 3. 在飞书开始第一次对话

1. 打开机器人单聊；如需在群里使用，先将机器人加入目标群。
2. 发送 `/projects`，创建或登记一个项目并启用。项目登记一个默认工作目录。
3. 发送 `/new`，在卡片中选择项目、模型和思考强度。过程卡默认开启，可按需关闭。
   Codex 和 Antigravity 都可用 `/config` 修改当前会话的模型和思考强度，用 `/defaults` 设置聊天默认值，也可为新话题定时任务单独选择。速度仅 Codex 提供。
4. 直接发送任务，例如：**“梳理这个项目的结构，并生成一份入门说明。”**
5. 收到回复后可以继续交流。若管理员已开启“本轮文件”，可在文件列表中点击“发送”取回文件。

不确定下一步时发送 `/help` 查看快速开始。通过 `/defaults` 或 Admin 配好
[会话默认配置](skills/netizen-user-guide/references/sessions.md#默认会话配置与自动创建)后，
没有当前会话时也可直接发送任务：机器人会在消息所在主线或话题创建会话并执行。
没有可用默认配置时，机器人仍会提示准备步骤；被拦下的任务需在准备好后重新发送。

群聊和群话题中的每条请求都需要重新 **@机器人**，包括命令。`/new` 只通过卡片创建会话，
不接受参数。普通任务执行中发来的新消息用于调整当前任务，不会排队成下一个任务。

Git 项目可在 `/new` 中加载 worktree 选项，选择已有受管 worktree 或新建 worktree；默认
仍使用项目目录。新建只检出提交内容，不复制本地改动或执行环境初始化。
配置、状态查询与删除在 [Admin worktree](skills/netizen-user-guide/references/admin.md#worktree-配置与管理)
中完成；不同会话可以共享同一 worktree。`/fork` 不提供新建或选择 worktree 的入口。

安装遇到问题可从[部署文档](docs/deployment.md)继续；已能对话时，常见疑问见
[使用 FAQ](skills/netizen-user-guide/references/faq.md#常见问题)。

## 命令

日常使用可以从这些入口开始：

| 想做什么 | 入口 |
| --- | --- |
| 创建或登记项目工作目录 | `/projects` |
| 新建会话，选择项目及受管 worktree | `/new` |
| 查看、保存或删除当前聊天的会话默认配置 | `/defaults` |
| 查看并切换已有会话 | `/sessions` |
| 从当前空闲会话创建持久分支，落到新话题或聊天主线 | `/fork` |
| 调整模型、思考强度和过程卡 | `/config`，当前会话空闲时使用 |
| 查看当前任务和上下文用量 | `/status` |
| 查看账号额度和重置时间 | `/usage` |
| 中断当前任务 | `/stop`；不保证前台工具进程退出，见[停止说明](skills/netizen-user-guide/references/status-and-control.md#stop) |
| 查找当前机器人的管理入口 | `/admin`；返回实际管理 URL 和实例根目录，不返回登录凭据 |
| 管理定时任务 | `/cron`，也可以直接用自然语言描述计划 |
| 查看当前实例提供的命令 | `/help` |

重命名、归档、恢复、删除等完整用法见[命令索引](skills/netizen-user-guide/references/commands.md#完整命令索引)。
当前实例的命令开放情况以 `/help` 为准，任务状态以 `/status` 和卡片提示为准。

### 两个常见场景

**另开一个临时讨论（仅 Codex）。** 当前会话已有对话后，发送：

```text
/side 这个方案还有哪些边界情况需要考虑？
```

Side 会在同一聊天中新建话题，可继续多轮讨论。它与原会话共享实际工作目录，空闲两小时或
服务重启后过期；`/side close` 主动结束话题会话。Side 中不支持 Goal。

**每天回顾项目进展。** 在已经选择项目的普通会话中发送：

```text
每天北京时间九点，在当前群总结这个项目的进展。
```

计划每次创建独立执行话题；暂停计划不会停止已经触发的任务。
[定时任务用法](skills/netizen-user-guide/references/scheduled-tasks.md#定时任务)

<a id="admin-web"></a>

## 管理与维护

实例管理员可以通过 **Admin Web** 集中管理项目、会话、Side 话题、会话默认配置和定时任务，
会话列表支持本页按项目分组和查看对话记录（每轮输入与回答），Codex 还支持关键词搜索；
“默认配置 → 提问通知”可配置提问时 @
发起人（默认关闭），“资源 → 文件附件”可查看、逐个删除输入附件。“服务与诊断”提供安装信息和服务重启。
发送 `/admin` 可获取当前实例的管理 URL
和根目录，无需创建会话。未指定端口时首次从 `8787` 起分配并保存，各实例独立监听；
管理页使用飞书登录，并核对当前应用的管理员名单，命令不会返回凭据或免登录链接。
Admin 是实例必备能力；管理员可在“访问控制 → 管理员”中维护名单。
服务重启后需要重新登录。
[访问方式](docs/deployment.md#配置与管理页访问)见部署文档。飞书登录与管理员维护描述
当前源码行为，真人和平台验收尚未完成，见[验收状态](docs/deployment.md#admin-飞书登录与管理员维护验收)。

升级与重启都会影响正在执行的任务，重启后不会自动续跑。
[正式升级、启停与卸载](docs/deployment.md#升级启停和卸载) ·
[管理页升级](docs/deployment.md#从-admin-升级) · [管理页重启](docs/deployment.md#从-admin-重启)

## 使用前了解

- **共享环境。** 飞书应用的可用范围和群成员关系控制谁能访问；同一实例复用服务账号，
  不提供按用户或项目隔离的权限体系。Admin Web 面向受信内网，名单中的管理员权限相同。
- **输入与输出。** 支持文本、普通图片和富文本图片，也可提供飞书卡片、合并转发与转发话题作为
  [背景材料](skills/netizen-user-guide/references/messages.md#卡片合并转发与转发话题)。当前消息和准确逐条引用中的普通文件、
  语音和视频可下载为输入原件；任一文件准备失败则整条输入不提交。卡片和合并转发内部的
  普通文件只提供附件描述。1.0 卡片尽力提取文字，并明确提示内容可能不完整；卡片未读部分会有说明。
  文件夹不作为直接输入读取；语音和视频不转写、不抽帧，由 Agent 用主机上的工具处理。
  输入原件可在 Admin 清理，删除可能影响正在执行或后续任务读取。
  Codex 的“本轮文件”默认关闭。开启后按执行记录列出文件，不扫描工作区补齐。开关不影响回答正文中的图片预览。
- **Codex 能力有宿主差异。** 飞书复用原生会话和工具，但并非每个 App/CLI 控件都可用；
  全新会话采用 `auto_review`，持久分支沿用原生继承权限；不提供 App 的 Ask/Custom 选择器。
  [完整差异与当前限制](skills/netizen-user-guide/references/native-capabilities.md#与-codex-appcli-的差异)

<a id="用户指南-skill"></a>

也可以直接在飞书问 **“Netizen 怎么切换会话？”**。Python 安装包随版本提供
[用户指南 Skill](skills/netizen-user-guide/SKILL.md)，支持自然语言咨询；
在 Codex 中需要显式调用时，发送 `$netizen-user-guide 你的问题`。内置 Skills 属于实例所绑定的
Python 安装，只为该实例的后端进程加载，不覆盖用户的全局 Skills。

### 按需读取飞书历史

Python 安装包同时提供 [netizen-lark Skill](skills/netizen-lark/SKILL.md)。Agent 可以从当前消息的
`message_id` 定位聊天／话题，再以 **本机 Netizen 的机器人身份**按需读取相关历史。
例如：“看看这个话题之前的讨论，再回答我的问题。”已有逐条引用不依赖此能力。

要使用这项能力，推荐在运行 Netizen 的同一主机、同一账号下，按
[飞书 CLI 与 Skills 的官方安装说明](https://github.com/larksuite/cli)安装
`lark-cli` 及 `lark-im` / `lark-shared` Skills；已有安装可以复用。

`netizen-lark` 说明如何选择当前 `NETIZEN_ROOT/lark-app/config.json` 中的 `netizen` profile，
由可选的 CLI 直接复用 Netizen 的应用凭据；查询与结果处理由 lark Skills 指导。
Skill 不带脚本，不需将凭据读入模型上下文，也不修改用户默认的 CLI 配置。
运行上下文缺少 `NETIZEN_ROOT` 时明确报错，不猜测默认实例的机器人身份。
机器人仍受已有权限和聊天可见性约束；历史只在任务需要时读取。
其他场景（包括读取消息中的文档、妙记链接）沿用原有 lark Skills 与用户的 CLI 配置；
失败后由 Agent 酌情判断是否尝试 Netizen 机器人凭证，具体见 Skill 的身份使用范围。

<a id="本地开发"></a>
<a id="开发与兼容性验证"></a>

## 文档与贡献

| 你的任务 | 从这里开始 |
| --- | --- |
| 查命令、理解操作后果或排查使用问题 | [用户手册](skills/netizen-user-guide/references/user-guide.md) |
| 安装、配置应用权限、升级或恢复服务 | [部署文档](docs/deployment.md) |
| 准备开发环境、运行测试、提交改动 | [贡献指南](docs/CONTRIBUTING.md) |
| 理解系统与修改实现 | [工程设计](docs/design.md) · [领域词汇](CONTEXT.md) · [架构决策](docs/adr/) |

欢迎通过 [Issues](https://github.com/lijingda/netizen/issues)反馈问题或提出建议，也欢迎
提交代码与文档改进。开发当前工作区请按贡献指南安装 editable Python 包；
正式发行使用上面的 CLI 安装流程。旧 shell 安装入口已退役，不会自动转换现有实例。

# 兼容性历史记录

本文件保存从[部署与验收](deployment.md)迁出的公共历史证据，按日期/版本分组。
记录正文原样保留，仅修正迁移后的相对链接；当时的“当前”“本轮”“待验收”指该次记录，
不代表现役版本或后来候选。临时路径仅供追溯，不保证产物仍可用。
当前行为以[工程设计](design.md)为准；命令、触发条件、验收矩阵与通过判据仍在部署文档。
旧版本、mock provider、API ACK、浏览器 fixture 和真实客户端证据不可互相替代。
不在这里记录私有主机坐标；原始私有证据继续留在忽略文件或运维系统。

<a id="sdk-01800-20261223"></a>

## 2026-12-23：SDK 0.180.0 升级

`0.178.0` → `0.180.0` 跨两个次版本，完成精确 Python 包与 bundled App Server 源码复核，并经独立盲审交叉检查。
两个 tag 在发布分支上分叉；0.179.0 的内容都包含在 0.180.0 中，不单独升级。按两个 tag 的树比较，共 1,971 个文件。

Python SDK 的手写层、公开 API、通知注册表和错误类型不变，只有生成模型变化，整包源码指纹由
`ac9b018e9a1e8cfe6b851794a2a5f8b42a9c6b0b014cb3f8b14e5ff32039f3a7` 变为
`f6bcbfc8dfa21399ef1ef57be3e58634e419f5d9ace0da9db7cfaf80e4fde7dc`；cleanup 与 Activity 读取的私有结构逐文件相同。
只改 pin 时 `make check` 通过，隔离回归 24 项中 `admin-sessions` 失败。原因是自 0.179.0 起，`thread/turns/list` 的 Summary 返回
开启本轮的会话来信，不再返回后来的人工 steer（openai/codex#67995）：

- Admin 原先只在 Summary 中查找 userMessage。legacy 历史不能逐轮读取首项，只改 pin 时，由来信开启的轮次会显示
  “〔未能读取本轮首条输入〕”。现在按同一识别规则投影 Summary 首项，开轮前压缩排在来信之前时也适用。
- 0.180.0 不回填旧版写入的分页历史，未识别的外部输入也不进入 Summary，所以保留逐轮首项读取（ADR 0101 修订）。

其他行为变化无须适配：

- 开轮前的自动压缩把本次输入长度计入判断（#68618），长输入可能更早触发压缩，压缩仍在同一 Turn 内。
- 生成图片可由用户配置改存工作区（#68998），默认位置不变；Netizen 仍只使用原生给出的准确路径。
- 沙箱重试改为单独审批（#67933），新增 MCP 任务进度通知（#68972）；Activity 不使用该通知。

随附 `models.json` 与 0.178.0 逐字节相同，卸载延迟仍为 60 秒。没有新的执行前“未投递”证明，ADR 0093 的分类不扩大；没有可移除的
adapter，各延期项的重新评估条件均未触发。App Server 丢失后迟到的请求仍会挂起（独立复核实测），ADR 0124 的退出处理保留。

用两版随附 App Server 和回环 mock provider 对照：`gpt-5.4` 与仅 code mode 的 `gpt-6.3-astra` 的模型请求、冷恢复后增删 MCP 服务器的
工具宣告，以及 Linux 沙箱结果都相同。0.178.0 写入的会话可由 0.180.0 读取并继续，再由 0.178.0 读取并继续。

升级 PR 的 CI 通过，包括 Linux 3.11–3.14、wheel/sdist、Native isolated 与 Admin browser smoke。在 `f4aad1a` 上手动触发的
完整 workflow 也通过，包括 macOS arm64。本机 `make check` 通过，执行 5,113 项测试（18 项条件跳过）。

live 全集在干净提交 `f4aad1a` 上经 `run_upgrade_regression.py --live` 执行，环境为 Linux x86_64 源码 checkout、
CPython 3.11，使用默认模型 `gpt-6.3-astra`。共 53 项（17 个原生 phase、12 个账号专项、24 个隔离探针），首轮全部
通过，用时约 20 分钟，无残留告警，运行前后源码未变。

- 账号目录默认为 `gpt-6.3-astra`（默认 Effort `medium`，提供 `persistent`），Netizen 投影 9 个可见模型。
- `skill-execution` 七个阶段均通过；真实账号额度读取成功。
- `turn-diff-root` 3 例、定时话题挂载 6 例、事项工具挂载 47 例通过。

以下项目未验证：

- 真实生成图片在默认位置、工作区和写入被拒时的路径；真实 MCP 服务器返回任务并持续上报进度。
- 长输入提前压缩的真实时机；沙箱重试在真实自动审批下的表现。
- 真实飞书投递、客户端显示，以及 Linux/macOS 服务部署/ready 验收。

本次没有发布、更新或重启已有实例。

<a id="sdk-01780-20261217"></a>

## 2026-12-17：SDK 0.178.0 升级

`0.177.3` → `0.178.0` 是次版本升级，完成精确 Python 包与 bundled App Server 源码复核，并经独立盲审交叉检查。
`rust-v0.178.0` 与 `rust-v0.177.3` 在发布分支上分叉，0.177.x 的 7 个补丁都是 main 上 PR 的 cherry-pick，均已包含在 0.178.0 中；
0.177.4 只含其中的 #67501，不必经它过渡。按两个 tag 的树比较，共 1,619 个文件。

Python SDK 的手写层、公开 API、通知注册表和错误类型不变，只有生成模型变化（新增 46 个、修改 7 个），整包源码指纹由
`a287d9ba08c6db725db5146a847cdf390ccb8bd98ff7edde9eff3d15ad4d8601` 变为
`ac9b018e9a1e8cfe6b851794a2a5f8b42a9c6b0b014cb3f8b14e5ff32039f3a7`；cleanup 与 Activity 读取的私有结构逐文件相同。
`ThreadTurnsListResponse` 新增可选 `itemsRevision`，历史分页 adapter 的精确字段集校验在启动装配时失败，只改 pin 时
`make check` 有 19 个同源错误，Codex 实例无法启动。adapter 改为在 Turn 页接受该字段但不使用，Item 页不变。

稳定协议的请求参数不变。与 Netizen 相关的四项行为变化都无须适配：

- 进程级 `--config` 覆盖逐键校验，未知字段让 App Server 启动失败（openai/codex#67348）。Netizen 实际格式的 MCP 条目
  在两版均能启动，含未知字段的条目只在 0.178.0 被拒。
- resume 运行中的 Thread 时，向该连接补发未完成条目的 `item/started`（#67320）。Netizen 切回或恢复归档一个 Turn 仍在
  运行的会话时都会 resume，观测读取失败后的恢复也会；补发会落到正在观测的 Turn。Activity 按最后更新排序，补发的条目
  移到过程卡窗口末尾，窗口已满时会挤出较早的条目；不影响问题、阶段性答案、Result 与 Files。
- 只剩自动进度观察者的空闲子 Thread 可按卸载延迟卸载（#67290），默认延迟仍为 60 秒。
- 成功的 `turn/steer` 更新 Thread 的最近活动时间（#67261），响应不变。

随附 `models.json` 与 0.177.3 逐字节相同；新增 FeatureSpec 全部默认关闭，两个转为默认开启的只影响 TUI。没有新的执行前
结构化拒绝，ADR 0093 的分类不扩大；各延期项的重新评估条件均未触发。新错误码 `gatewaySpendLimitExceeded` 与限流重试提示
经通用错误展示（独立复核回环实测）。独立复核另发现一个与升级无关的既有问题：普通 `turn/start` 收到原生
`input_too_large` 拒绝时按未知处理并关闭实例准入；飞书入口的文本界限远低于原生上限，另案处理。

升级 PR 的 CI 通过，包括 Linux 3.11–3.14、wheel/sdist、Native isolated 与 Admin browser smoke。在 `05bd3f5` 上手动触发的
完整 workflow 也通过，包括 macOS arm64。本机最后一次 `make check` 通过，执行 5,016 项测试（18 项条件跳过）。

live 全集在干净提交 `05bd3f5` 上经 `run_upgrade_regression.py --live` 执行，环境为 Linux x86_64 源码 checkout、
CPython 3.11，使用默认模型 `gpt-6.3-astra`。共 52 项（17 个原生 phase、12 个账号专项、23 个隔离探针），首轮全部
通过，用时约 21 分钟，无残留告警，运行前后源码未变。

- 账号目录默认为 `gpt-6.3-astra`（默认 Effort `medium`，提供 `persistent`，速度 `default`/`priority`），Netizen 投影 9 个可见模型。
- `skill-execution` 七个阶段均通过；真实账号额度读取成功。
- idle 场景 unsubscribe ACK 约 1 ms 返回，10.002 秒出现慢关闭告警。
- `turn-diff-root` 3 例、定时话题挂载 6 例、事项工具挂载 47 例通过。

以下项目未验证：

- 真实 `persistent` 长时间 Turn 在飞书过程卡、过程消息与 Result 上的表现。
- 自定义网关的消费上限真实触发；Vertex/Bedrock 真实部署。
- 真实飞书投递、客户端显示，以及 Linux/macOS 服务部署/ready 验收。

本次没有发布、更新或重启已有实例。

<a id="sdk-01773-20261212"></a>

## 2026-12-12：SDK 0.177.3 升级

`0.177.1` → `0.177.3` 是补丁升级，完成精确 Python 包与 bundled App Server 源码复核，并经独立盲审交叉检查。
`rust-v0.177.2` 只有 tag，没有 Release，PyPI 也没有该版本；它与 0.177.3 只差 Windows CI 脚本与版本号。
按 `rust-v0.177.1` 与 `rust-v0.177.3` 两个 tag 的树比较，共 32 个文件。Python SDK 整包逐文件相同，源码指纹仍为
`a287d9ba08c6db725db5146a847cdf390ccb8bd98ff7edde9eff3d15ad4d8601`，cleanup 与 Activity 门禁只更新精确版本。两版随附二进制
生成的 stable 与 experimental 协议 schema 逐字节相同。core、App Server 与 TUI 没有生产源码改动，没有新的结构化错误，
ADR 0093 的分类不扩大，各延期项的重新评估条件均未触发。

改动集中在随附模型目录与 provider 目录过滤（openai/codex#67276）。`gpt-6.3-astra` 加入随附目录并排在首位，成为随附
目录的默认模型，提供 `persistent` 推理强度与 Fast 档位。Bedrock 与 Vertex 去掉不支持的 `persistent`，Vertex 另去掉
Fast。Netizen 按实时目录读取模型、Effort 与 Speed，并回传原生 Effort 值。`persistent` 不在 SDK 生成枚举中，经开放枚举
原值透传；回环实测这样的 Turn 在同一 Turn 内完成，请求映射为 `disabled`。真实账号的远端目录在 0.177.1 时已以
`gpt-6.3-astra` 为默认并提供 `persistent`，所以变化只影响读取随附目录的部署。对这些部署：

- 新默认的可用上下文更小，长会话会更早自动压缩（独立复核回环实测）。
- 没有显式配置模型的持久分支和 Side 改用新默认；冷恢复仍保留原模型。
- Vertex 上已保存的 Fast 选择在新 Turn 前按选项下线在本地拒绝。
- Vertex/Bedrock 自定义目录若以 `persistent` 为默认或唯一档，过滤后原生返回不在列表中的默认，Netizen 整表明确拒绝。
  这一项记为接受的残留风险。

升级 PR 的 CI 通过，包括 Linux 3.11–3.14、wheel/sdist、Native isolated 与 Admin browser smoke。在 `10c2b95` 上手动触发的
完整 workflow 也通过，包括 macOS arm64。只改 pin 与门禁版本号时，本机 `make check` 首次即通过，执行 4,918 项测试
（18 项条件跳过）。

live 全集在干净提交 `10c2b95` 上经 `run_upgrade_regression.py --live` 执行，环境为 Linux x86_64 源码 checkout、
CPython 3.11，使用默认模型 `gpt-6.3-astra`。共 52 项（17 个原生 phase、12 个账号专项、23 个隔离探针），首轮全部
通过，用时约 20 分钟，无残留告警，运行前后源码未变。

- 账号目录默认为 `gpt-6.3-astra`（默认 Effort `medium`，提供 `persistent`），Netizen 投影 9 个可见模型。
- `sdk-goal` 完成 Goal 的启动、steer、恢复与完成后清除。
- `skill-execution` 七个阶段均通过。
- 真实账号额度读取成功。
- idle 场景 unsubscribe ACK 约 1 ms 返回，10.002 秒出现慢关闭告警。
- `turn-diff-root` 3 例、定时话题挂载 6 例、事项工具挂载 35 例通过。

以下项目未验证：

- 真实 `persistent` 长时间 Turn 在飞书过程卡、过程消息与 Result 上的表现。
- Vertex/Bedrock 真实部署。
- 真实飞书投递、客户端显示，以及 Linux/macOS 服务部署/ready 验收。

本次没有发布、更新或重启已有实例。

<a id="sdk-01771-20261212"></a>

## 2026-12-12：SDK 0.177.1 升级

`0.173.0` → `0.177.1` 跨越 0.174.0–0.177.0，完成精确 Python 包与 bundled App Server 源码复核，并经独立盲审交叉
检查。`rust-v0.177.0` 早于 `rust-v0.176.1` 发布，PyPI 两包都没有 0.176.0，因此按 `rust-v0.173.0` 与
`rust-v0.177.1` 两个 tag 的树比较。SDK 手写层逐字节相同，只有生成模型变化：1149 → 1164（新增 15、删除 0、
变化 23），通知注册 87 → 88。stable 客户端请求 110、服务端请求 10 不变，Netizen 使用的请求与通知定义逐项相同，
随附模型目录不变。`CodexErrorInfo` 与 `ModelProviderError` 未变，ADR 0093 的分类不扩大；六项既有延期的重新评估
条件均未触发，另新增按 Thread provider 读取额度（`threadId`）的延期项。cleanup 与 Activity 保留原门禁，使用新版
源码指纹 `a287d9ba08c6db725db5146a847cdf390ccb8bd98ff7edde9eff3d15ad4d8601`。

门禁与探针前提按设计触发三处。额度读取参数新增 `threadId`，月度额度新增 `unit`（`credit`/`usd`，上限可为
`"unlimited"`）：适配器门禁补齐字段且不发送空值，月度额度改按原生单位与十进制精度显示，无上限时只显示已用与重置
时间，只有月度数据时卡片仍可用。审核元数据新增 `promptWellbeingResults`，契约测试补键。原生 Goal 工具移入
`goals` 命名空间，两个 mock 探针的脚本化调用补命名空间。

原生默认值中，`omit_skill_descriptions` 转为稳定并默认开启，模型可见的 Skill 目录只列名称与路径，
`netizen-runtime-guidance` 写在 description 中的两条运行约定因此不再可见。按
[ADR 0118](adr/0118-carry-runtime-guidance-in-each-input-wrapper.md) 改为在每条带来源包装的输入中附加运行环境
提示块，并删除该 Skill（单独 PR 先合入）。真实模型评测中，Codex 0.177.1 只靠 Skill 名称时 `gpt-6.2-sol` low
为 26/33、`gpt-6.2-astra` xhigh 为 32/33，新方案下两者均为 33/33；agy 改动前后均为 33/33。Goal 工具延迟加载、
推理摘要并发交付等其余默认变化由原生生效。

独立复核另发现三个与升级无关的既有缺陷，按维护者决定在单独 PR 修复：网址形式的 `codex-file-citation` 在飞书与
Admin 中改为显示链接；用户手册的卸载等待时间改为原生默认约 1 分钟；托管 provider 定义或路由变化导致同名 provider
冲突时，提示改为说明定义或路由已变更。升级 PR 的 CI 还暴露了一个 agy 关停展示测试的时序竞争，也在这个单独 PR 中修正。

升级 PR 的 CI 通过，包括 Linux 3.11–3.14、wheel/sdist、Native isolated 与 Admin browser smoke。在 `9580e10` 上
手动触发的完整 workflow 也通过，包括 macOS arm64，执行 4,915 项测试（Linux 跳过 18 项，macOS 跳过 19 项）。

live 全集在干净提交 `9580e10` 上经 `run_upgrade_regression.py --live` 执行，环境为 Linux x86_64 源码 checkout、
CPython 3.11，使用默认模型 `gpt-6.3-astra`。共 52 项（17 个原生 phase、12 个账号专项、23 个隔离探针），首轮全部
通过，用时约 21 分钟，无残留告警，运行前后源码未变。

- `sdk-goal` 在真实模型下完成 Goal 的启动、steer、恢复与完成后清除。
- 显式 Skill 调用不受描述省略影响：`sdk-skills` 的 typed 输入与 steer 通过，`skill-execution` 七个阶段都读到
  正文与资源。
- 真实账号额度读取成功，返回 1 个额度桶、1 个窗口。
- idle 场景 unsubscribe ACK 约 1 ms 返回，10.003 秒出现慢关闭告警。
- `turn-diff-root` 3 例、定时话题挂载 6 例、事项工具挂载 35 例通过。

以下项目未验证：

- 网关 provider 的美元月度额度只经 mock 与单元测试覆盖，没有真实网关账号。
- 远端模型目录声明 `deferred_message_user_tools` 后原生提问卡的出现频率。
- 托管 provider 白名单。
- 真实飞书投递、客户端显示，以及 Linux/macOS 服务部署/ready 验收。

本次没有发布、更新或重启已有实例。

<a id="sdk-0173-20261203"></a>

## 2026-12-03：SDK 0.173.0 升级

`0.172.0` → `0.173.0` 升级完成精确 Python 包与 bundled App Server 源码复核，并经独立复核交叉检查；
`rust-v0.172.0` 的两项回移也在目标树中，按两个 tag 的树比较。SDK 手写层逐字节相同，只有生成模型变化：
hooks `onFailure`、`fs/getMetadata` 的 `sizeBytes`、启动 OAuth 目标，删除 `WebSearchProvider` 与
`Config.client_search_provider`；通知注册不变。stable 协议的方法、通知与服务端请求集合不变，随附模型目录
不变。App Server 默认跨会话共享本地 stdio MCP 连接，运行中 Turn 释放已持久化的 MCP 结果并在 resume 时
按 ID 补回，resume 后的待处理请求改为后台重放，Guardian 策略刷新作用于运行中会话，旧搜索配置键被告警
忽略。Netizen 无须适配，ADR 0093 的分类不扩大，六项既有延期的重新评估条件均未触发。cleanup 与 Activity
保留原门禁，使用新版源码指纹 `b409001f137b43895bff89fa3042904869d9c4bba622a9e69ded56fbf9b84dcd`；
没有字段门禁触发。

独立复核另发现一个与升级无关的既有 Files 缺陷：原生聚合 diff 的路径相对 cwd 起最近的含 `.git` 的词法
祖先（0.172.0 相同），Netizen 却按 cwd 解析。cwd 是仓库子目录时总计变为未知，只出现在聚合 diff 中的
改动丢失，还可能把 cwd 下未改动的同名文件列为本轮文件。按维护者决定在同一 PR 单独修复（`415d243`），
并新增 isolated 探针 `turn-diff-root`。审查主机的系统临时目录祖先恰有一个空 `.git` 目录，单测夹具因此
改为自建仓库根，不依赖宿主。

本机 `make check` 在升级提交上通过，执行 4,687 项测试（18 项条件跳过）；Files 修复后为 4,691 项，同样
通过。PR CI 的 Linux 3.11–3.14、wheel/sdist、Native isolated 与 Admin browser smoke 通过，手动触发的
完整 workflow 在 `415d243` 上通过，包括 macOS arm64。

live 全集在干净提交 `415d243` 上经 `run_upgrade_regression.py --live` 执行，Linux x86_64 源码 checkout、
CPython 3.11，共 52 项（17 个原生 phase、12 个账号专项、23 个隔离探针）。首轮 46 项通过，用时约 45 分钟。
失败的 6 项（`sdk-skills`、`sdk-release`、`sdk-config`、`child-files`、`skill-execution`、`project-delete`）
都停在等待模型响应，Codex 日志在同一时段对各自 Thread 记录了 `429 Too Many Requests` 或容量不足，
服务端退避 90–476 秒；同期另有两项被限流但在时限内完成。同一提交上以新输出目录重跑：默认模型通过
2 项；其余 4 项改用 `gpt-6.1-sol`（仅验证用的 `CodexConfig` 模型覆盖，不改用户配置和仓库）再次重跑，
2 项通过、2 项仍因 429 超时；冷却约 25 分钟后这 2 项通过。合计 52 项均有一次通过，各轮均无残留进程、
清理失败或超时，facade inventory 无候选迁移。idle 场景 unsubscribe ACK 约 1 ms 返回，10.002 秒出现
慢关闭告警，慢关闭注入的读取前提在 0.173 未变；`turn-diff-root` 在三种 cwd 下的原生 diff 头路径与
生产清单、总计均符合预期，定时话题挂载 6 例与事项工具挂载 35 例通过。

运行中 Turn 累计 100 次成功 MCP 调用后的结果释放与补回、resume 后请求重放的背压与替换、托管 Guardian
策略与启动 OAuth 均未验证。以上不包含真实飞书投递、客户端显示或 Linux/macOS 服务部署/ready 验收；
本次没有发布、更新或重启已有实例。

<a id="sdk-0172-20261128"></a>

## 2026-11-28：SDK 0.172.0 升级

`0.170.0` → `0.172.0` 升级完成精确 Python 包与 bundled App Server 源码复核，并经独立复核交叉检查；
中间版本 `0.171.0` 同在范围，两段 tag 都位于分叉的发布分支，按两个 tag 的树比较。SDK 手写层三版
逐字节相同，只有生成模型与通知注册变化：新增 `bioPolicy` 与三种 API 额度错误码、`thread/list` 的
`includedThreadIds`、`thread/search/partial` 通知与 `modelProvider/default/set` 请求，experimental
`Project` 删除 `position`。随附模型目录不变。App Server 改为按目标 Turn 回复中断，按 Turn ID 隔离
Turn 元数据，迟到终态不再取消下一 Turn 的服务端请求，steer 后保留整轮 diff 并在 TurnComplete 前
发出最终聚合 diff，canonical ID 的恢复可以并行。Netizen 无须适配，ADR 0093 的分类不扩大；新增两项
延期见 [design](design.md#暂缓接入的原生能力)；`modelProvider/default/set` 只刷新调用它的 App Server
进程的目录，Netizen 不调用，外部切换默认 provider 后仍须重启实例，见
[会话配置](design.md#scopebinding-与会话配置)。cleanup 与 Activity 保留原门禁，使用新版源码指纹
`f9122674d9a7da58a253a5663e62d2c12d6c408a7f6d5bfd654ba2d2599dd2c6`；没有字段门禁触发。

本机 `make check` 通过，执行 4,600 项测试（18 项条件跳过），包括 ruff、mypy、编译、依赖一致性
与 SDK synthetic 门禁。live 全集在干净提交 `582ca0d` 上经 `run_upgrade_regression.py --live`
执行，Linux x86_64 源码 checkout、CPython 3.11，用时约 22 分钟；源码运行中未变，无残留进程、
清理失败或超时，disposable cwd 已删除，未遇到账号限流。其后的提交只改文档、注释、测试与探针。

首轮 50 项中 49 项通过。`scheduled-dispatch` 失败于探针本身：Runtime 自 2026-11-20 起拒绝只带
Turn ID 的停止目标，这个不在 CI 中运行的账号组探针未随之更新，停止请求在发往 Codex 之前被本地
拒绝，探针却报告为 RPC 拒绝，与本次升级无关。探针改为按捕获的启动目标精确停止并修正失败分类
（`bae9ee2`）后单独重跑通过，包括 exact interrupted 终态与随后的归档、删除。

全部 17 个真实账号原生 phase 通过，facade inventory 无候选迁移。同一账号的只读额度、持久 fork、
后台命名、child Files、只读 Skill roots 与 Skills 七阶段、调度五阶段及 Project 删除专项通过。
真实 bundled App Server 加 loopback mock provider 的隔离探针 21 项通过，其中定时话题挂载完整
6 例矩阵通过；idle 场景 unsubscribe ACK 约 1 ms 返回，10.003 秒出现慢关闭告警，慢关闭注入的
读取前提在 0.172 未变；取消探针记录的 Goal 续流观测缺口仍在。审查期间的一次性 mock 探针确认，
同一 Turn 两次补丁后最后一个聚合 diff 晚于最终答案、早于 `turn/completed`，且包含两个文件
（0.170 发出 5 次 diff 通知，0.172 发出 3 次）。独立复核另以 mock 确认新错误码都是已受理 Turn
的失败，活动 Goal 遇项目额度变为 `usageLimited`、遇 `bioPolicy` 变为 `blocked`，0.170 创建的
会话在 0.172 冷恢复后保留 ID、cwd 与上下文。

steer 恰落在最终 flush 窗口时的 Files 竞态、非 UTF-8 cwd、真实额度耗尽时的错误码、托管策略与
Bedrock/Vertex 均未验证。以上不包含真实飞书投递、客户端显示或 Linux/macOS 服务部署/ready 验收；
本次没有发布、更新或重启已有实例。

<a id="sdk-0170-20261118"></a>

## 2026-11-18：SDK 0.170.0 升级

`0.169.0` → `0.170.0` 升级完成精确 Python 包与 bundled App Server 源码复核，并经独立复核
交叉检查；中间版本 `0.169.1` 的 SDK 与 `0.169.0` 逐字节相同。SDK 手写层未变，只有生成模型
中最终答案的审核展示指令改为版本化的 `show`/`hide`/`block`（openai/codex #60904），无法识别的
指令收敛为已审核且无展示指令；Netizen 维持照常展示原生最终答案，决定见
[design](design.md#暂缓接入的原生能力)。两版 App Server 的 stable 与 experimental 协议方法集合
相同，resume 的两处改动只作用于带配置覆盖的 resume，Netizen 不传覆盖。cleanup 与 Activity
保留原门禁，使用新版源码指纹
`3ffb6a62903902887c952f04c6d0556223f22093a6693faf17ffae8458fb94b7`；没有字段门禁触发。

本机 `make check` 通过，执行 4,344 项测试（15 项条件跳过），包括 ruff、mypy、编译、依赖一致性
与 SDK synthetic 门禁。以下运行均在干净提交 `5b21bf9` 上经 `run_upgrade_regression.py --live`
执行，Linux x86_64 源码 checkout、CPython 3.11；源码运行中未变，无残留进程、清理失败或超时，
disposable cwd 已删除。本次升级其后的提交只改文档、注释与测试；合入前从 main 带入的
Session Agent Input 改动（PR #292）只经 `make check` 与 CI 在 `0.170.0` 下验证，未纳入该次 live。

首轮全集 49 项中 36 项通过。13 项失败与账号请求限流同时发生：Codex 日志记录到模型请求反复收到
`429 Too Many Requests` 与 `Selected model is at capacity`，服务端指示等待 100 秒以上，超过探针
时限，Turn 停在进行中或要求的命令未执行。原生 phase 使用当时 Codex 配置的默认模型
`gpt-6.2-astra`。失败项随后用 SDK 公开的进程级 `config_overrides` 指定模型重跑（只作用于本次
验证进程，不写用户配置）：`gpt-6.2-sol` 下 5 项通过，其余 8 项仍遇 429；`gpt-6.1-sol` 下剩余 8 项
全部通过。合计 49 项均有一次通过，无跳过；其中 3 项在 `gpt-6.2-sol` 重跑的失败时段没有直接的
429 日志，只表现为相同的无采样进展，限流归因为推断。

全部 17 个真实账号原生 phase 通过，facade inventory 无候选迁移。同一账号的只读额度、持久 fork、
后台命名、child Files、只读 Skill roots 与 Skills 七阶段、调度五阶段及 Project 删除专项通过；
调度 binding 阶段的 exact-Turn steer 在重跑中按回执交付并进入最终答案。

真实 bundled App Server 加 loopback mock provider 的隔离探针 20 项通过：provider 保留与冷恢复
拒绝；原生边界 7 项，其中 idle 场景 unsubscribe ACK 约 1 ms 返回，10.002 秒出现慢关闭告警，
closing 期间得到精确 closing 文案，释放后关闭并按 exact ID 恢复，慢关闭注入的读取前提在 0.170
未变；归档恢复、删除拒绝、阶段性答案、会话协作、取消、响应恢复 7 项（含 `cold_permissions`）、
Admin 会话、历史分页、输入附件、定时 Worktree、定时自动归档与 cwd 探针。取消探针记录的 Goal
续流观测缺口仍在。

审核展示指令的真实出现形态只有协议、回落规则与合成检查证据；rollout 新增的模型 ID 序号在降级或
与旧版客户端共享 `$CODEX_HOME` 时的兼容性、Bedrock/Vertex 增量工具声明的真实工具续轮、真实组织
provider 策略均未验证。以上不包含真实飞书投递、客户端显示或 Linux/macOS 服务部署/ready 验收；
本次没有发布、更新或重启已有实例。

<a id="sdk-0169-20261115"></a>

## 2026-11-14 至 2026-11-15：SDK 0.169.0 升级

2026-11-14 的 `0.167.0` → `0.169.0` 升级完成精确 Python 包与 bundled App Server
源码复核，并经独立复核交叉检查。高层 API 没有新方法，现有窄适配没有公开等价替代；
生成模型新增的 `contentTokenCount`、`deferOutput` 等字段只接纳形状，Netizen 不读取也不发送。
cleanup 与 Activity 保留原门禁，使用新版源码指纹
`73e7a6238c7074dc8447a2a3890c62eda40cba4c1419347bbec8b06394d1166d`。

新版 App Server 让会话保留自己保存的模型提供方：改默认提供方后旧会话继续使用原提供方，
新会话使用新默认，`0.167.0` 的提供方不一致拒绝已无产生者。结构化拒绝只剩冷恢复时原提供方
定义已删除和组织策略冲突两种，仍按
[ADR 0093](adr/0093-reject-only-the-operation-on-native-provider-mismatch.md) 只拒绝本次操作；
客户端 resume 显式更换提供方的无类型错误 Netizen 不会触发，也不纳入分类。持有 writer
协调锁不再拖慢关闭（openai/codex #59969），原生边界探针改为阻塞探针自有临时 rollout 的
元数据读取来注入慢关闭；该注入依赖当前关闭路径先读元数据，下次升级须复核。

本机 `make check` 通过，执行 4,235 项测试（15 项条件跳过），包括 ruff、mypy、编译、依赖
一致性与 SDK synthetic 门禁；该门禁运行于提交前内容相同的工作树。以下运行均在干净提交
`f3d1cda` 上经 `run_upgrade_regression.py --live` 一次执行，49 项全部通过，无跳过，
无残留进程告警，运行前后源码未变。

Linux x86_64 源码 checkout（CPython 3.11、默认模型 `gpt-6.1-sol`）全部 17 个真实账号原生
phase 通过，facade inventory 无候选迁移。同一账号的只读额度、持久 fork、后台命名、
child Files、只读 Skill roots 与 Skills 七阶段、调度五阶段及 Project 删除两场景专项均通过；
用户配置不变断言和自有资源清理按各探针执行。

真实 bundled App Server 加 loopback mock provider：重写后的 provider 准入探针用两个分别计数的
mock provider 确认，切换默认后旧会话仍在原提供方完成、`thread/read` 保留原提供方、新 Binding
使用新默认；删除原定义后冷恢复被拒且零模型请求，全局准入与 Binding 保持；恢复定义后同一
Thread 继续；用户配置不变。原生边界 7 项通过，其中 idle 场景 unsubscribe ACK 约 1 ms 返回，
10.002 秒出现慢关闭告警，释放后关闭并按 exact ID 恢复。另有归档恢复 6 项、删除拒绝 4 项、
阶段性答案 6 项、会话协作 8 项、取消 3 项、响应恢复 7 项、Admin 会话 2 项，以及历史分页、
输入附件、定时 Worktree、定时自动归档与 cwd 探针通过。响应恢复的 `cold_permissions` 本次在
本机通过：跨 3 个独立 App Server 的冷恢复保留只读权限并以 EROFS 拒绝写入，显式覆盖后可写。
取消探针记录的 Goal 续流观测缺口仍在。

两种结构化拒绝在各入口的处理只由行为测试覆盖，真实组织 provider 策略未验证；旧会话从全局
模型目录选到原提供方不支持的模型属于已知限制，未实测。网络 grants、managed policy 与
Responses WebSocket 未独立验证。以上不包含真实飞书投递、客户端显示或 Linux/macOS 服务
部署/ready 验收；本次没有发布、更新或重启已有实例。

## 2026-11-11：补齐明确删除拒绝后的空闲回收排期

对 `3532fe7` 的独立审查发现：任务在删除在途时完成，或已有 idle timer 在删除占用
期间到期，都会因 busy 跳过排期；明确拒绝后保留订阅却没有重新安排回收。修复在同一
Binding 锁内释放 exact 删除 intent 后，仅对该会话调用既有排期检查，仍忙则跳过。
未调整并发机制、成功或 unknown 分支，也不扫描其他会话。

启用生产对应订阅 ports 的两项回归在旧代码上失败，修复后 Runtime 402 项全部通过；
用 Event 控制计时器到期，确认拒绝后重新排期并实际 unsubscribe，运行中和删除结果未知
时均不误释放。原生删除拒绝探针补齐 subscription control / terminal inspector，四场景
通过并确认终态后正常排期；真实账号持久分支专项再次通过，自有 Thread 均清理、用户
配置未变。这些专项运行于 `3532fe7` 上的 dirty 修复树；全量门禁及 exact PR head 的
CI 结果另行记录，不能复用下节首版通过作为本次最终资格。

<a id="delete-rejection-20261110"></a>

## 2026-11-10：删除明确拒绝保留执行观测（SDK 0.167.0）

补充升级审查复现：attached Thread 的前置删除拒绝不会停止来源任务，旧拒绝处理却
撤掉本地观察者，导致后续结果丢失和停止入口失效。
[ADR 0094](adr/0094-preserve-execution-observation-on-delete-rejection.md) 改为只释放
删除 intent、保留原执行观测；Admin 同时复用飞书已有的安全原生错误解释器。

本机 Linux x86_64 / CPython 3.11 的 Runtime 401 项测试通过，包含普通 Turn 的
steer/stop、删除在途完成竞态、shutdown 后确认中断并再次对话、Goal 收尾和压缩观察。
Admin HTTP 回归确认原生原因可见、敏感字段和 RPC data 不展示，未知结果仍返回原有 503。
完整 `make check` 通过，含 ruff、mypy、编译、依赖与 SDK synthetic 门禁；Node.js 22
下的全仓库 unittest 共 4,151 项通过（15 项条件跳过），用时 504.432 秒。

新增 `probe_thread_delete_rejection.py`，登记到唯一升级回归清单；通过正式入口执行的
四项隔离原生场景全部通过：attached 前置拒绝后普通完成、停止、Goal 完成并清理，
以及持久分支历史引用在 shutdown 后拒绝，原观察者交付 interrupted 后同 Thread 新一轮
completed。使用真实 bundled App Server 与 loopback mock provider，不使用真实模型账号。
本次仅选择这一登记项，其余 48 项未选择，不算作本次通过。

按受影响边界另运行真实账号 `probe_persistent_fork.py`：完整分支、零自身 Turn 冷恢复、
历史引用拒绝及先分支后来源删除通过；两个自有 Thread 均已删除，用户配置字节未变。
上述检查运行于基于 `ca7ba70` 的修复工作树，隔离探针如实标记 dirty，不作为 exact commit
或正式发布资格。尚未验证 shutdown 后拒绝的真实 Goal 路径、所有原生拒绝原因、真实
飞书客户端显示或服务部署；既有 Goal 终态证明与未知状态保护没有放宽。

<a id="sdk-0167-20261109"></a>

## 2026-11-08 至 2026-11-09：SDK 0.167.0 升级

2026-11-08 的 `0.163.0` → `0.167.0` 升级完成精确 Python 包与 bundled App Server
源码复核。高层 API 和私有消费代码未变；生成模型新增 `FileIdThreadItem`、
`ModelProviderError`、item 时间戳和全局 `thread/section/changed` 通知，
`ImageGenerationThreadItem` 成为 `ResultThreadItem` 的别名。现有窄适配没有公开等价替代。
cleanup 与 Activity 保留原门禁，使用新版源码指纹
`dbb5c2f9b2ec7c27f761ca787ea53f4427d59d25d33bc3fb43d842c27defee02`。

审查探针发现新版在 resume、`turn/start`、steer、手动压缩与结果为 active 的 Goal set
之前核对会话保存的模型提供方，不一致时返回结构化 `ModelProviderError` 且零模型请求；
fork 不做此校验。旧 Runtime 会因此关闭整个实例准入，重启后再次触发。
[ADR 0093](adr/0093-reject-only-the-operation-on-native-provider-mismatch.md) 将该结构化
形态改为只拒绝本次操作；经 SDK helper 的 Goal set 和无结构化数据的配置读取失败仍按
结果未知处理。附件形态的生成图片同时补上 Activity 与本轮文件投影。

本机最终 `make check` 通过，执行 4,100 项测试（15 项条件跳过），包括编译、依赖一致性与
SDK synthetic 门禁；PR CI 的 Linux CPython 3.11-3.14 与 macOS arm64 CPython 3.14 五个 job
通过。以下运行均在干净提交 `7768700` 上执行。

Linux x86_64 临时候选环境（CPython 3.11、默认模型 `gpt-6.1-sol`）全部 17 个真实账号原生
phase 通过，facade inventory 无候选迁移。同一账号的只读额度、持久 fork、后台命名、
child Files、只读 Skill roots 与 Skills 七阶段、调度五阶段（`gpt-6.1-sol`）及 Project
删除两场景专项均通过；用户配置不变断言和自有资源清理按各探针执行。

真实 bundled App Server 加 loopback mock provider：新增 provider 准入探针确认旧会话被拒且
零模型请求、全局准入保持、新 Binding 完成、切回原 provider 后 exact Thread 继续以及用户
配置不变；另有归档恢复 6 项、原生边界 7 项、阶段性答案 6 项、会话协作 8 项、取消 3 项、
响应恢复 6 项、Admin 会话 2 项，以及历史分页、输入附件、定时 Worktree 与 cwd 探针通过。
响应恢复的 `cold_permissions` 在本机 `0.163.0` 与 `0.167.0` 都因只读文件系统错误文案与
期望不符而失败，与本次升级无关；该版本的冷恢复实际权限因此未验证。

三种 provider 拒绝变体及 Side、Goal、压缩、恢复归档、改名、定时首轮等入口只由行为测试
覆盖；真实组织 provider 策略、真实图片生成的附件形态、60 秒卸载后的跨 App Server 接管、
解除归档时后代一并恢复、网络 grants、managed policy 与 Responses WebSocket 未独立验证。
以上不包含真实飞书投递、客户端显示或 Linux/macOS 服务部署/ready 验收；本次没有发布、
更新或重启已有实例。

<a id="attachments-admin-20261103"></a>

## 2026-11-03：附件与 Admin（Codex SDK 0.163.0 / Channel SDK 1.4.0）

Admin 原生探针验证 paginated/legacy 最新完整轮、最新空回答不回溯、已归档和冷进程
归档读取、零输入精确拒绝与缺失 Thread 区分、搜索大小写；105 个原生临时会话中仅一个
属于本实例时，确实跨两个原生页才命中，生产管理查询约 0.038 秒。这是本机合成目录
结果，不是生产长历史、任意规模或最坏延迟承诺。
附件读取验证 read-only/workspace-write 两种预设下新线程、冷恢复及持久分支，六种
场景均从真实 exec_command 结果确认项目外合成原件可读，没有权限覆盖；用户自定义
拒读策略仍按原生权限处理。固定 SDK 归一化样本验证独立 file、普通群/话题中的
`post.files + @`、准确引用及无 @ 拒绝，不能据此声称所有人工客户端均可构造这些事件。

固定 SDK 下载在完整缓冲后才返回 bytes，没有流式/下载前可信大小/字节硬上限。
loopback 16 MiB 合成响应的 Python 分配峰值约 32.3 MiB，两并发约 48.2 MiB；这不代表
RSS 或保证倍数。附件以本条数量、后验大小和有限批次/真实下载额度控制资源，
超时/取消不提前释放仍工作的下载额度。按后续确认的简化方案，不设置累计容量配额，
不在新输入时扫描旧附件；实际写盘失败按整条输入失败处理。输入限制、取消收尾、
历史残留不阻塞新输入和写盘失败时只清理本次文件均有行为测试。

隔离 Chromium 使用实际 Admin 认证、HTTP 和静态资源、合成项目/附件/会话，验证：

- 1440/390/320 像素下共用文件浏览，Project/worktree 仍只读，附件按层展开、文本预览，
  PDF 不支持预览仍可删除，最后原件删除后批次消失，认证失效清空内容；删除结果未知可刷新恢复。
- 1440/320 像素下 Enter 单次搜索、失败保持成功查询/行、共享 Project 默认导航、普通/Side
  本页分组不增加目录请求、异步补名不串位；普通/归档最近回答、无回答、失败和关闭后的迟到响应。
- 上述浏览器路径未发现 JS/CSP 错误或外部请求。保存开关、提及序列化、既有结束提醒资格、
  新问题逐卡提醒与重绘去重由 SDK/运行时/UI 行为测试覆盖。

真实飞书桌面/手机客户端的附件 + @ 发送入口、问题卡实际提醒效果、飞书 WebView 和
macOS 平台效果尚未验收；不得用 API 成功、浏览器窄屏或 mock provider 代替。
按操作隔离简化附件目录后的工作区 `make check` 通过：3,963 项测试，15 项按平台或显式开关跳过；编译、依赖、
SDK 兼容性检查均通过。隔离 wheel/sdist 构建及新 Admin 静态资源验证通过。后续候选版本
仍按改动运行相应门禁；发布和部署由维护者单独安排。

独立 review 发现 Admin 探针曾移除临时 HOME 覆盖，SDK 合并环境后会继承真实 HOME。
已保留临时 HOME/CODEX_HOME 并完整重跑该探针，原生搜索和最近回答断言全部通过；
上面的查询耗时取修正后的结果。未使用真实模型或读取生产会话目录。
review 另补齐无正文自身 @ + 文件、仅顶层 `post.files` 的完整提交回归，以及最后原件
删除后批次清理失败/中断的恢复覆盖；修复未新增原生接收确认或执行期删除锁。
用户随后要求按操作隔离失败，独立设计 review 通过：取消全局附件标记、初始化回滚、
进程级根身份缓存和启动恢复；按每次操作创建所需目录，本批记录保留准确文件证据。
删除只确认目标文件，直接尽力收掉内部记录与空目录，不再搬回 staging 或以清理失败
覆盖删除成功。专项覆盖目录创建半成品、写入与清理同时失败、损坏旧批次、空目录
清理失败后浏览响应，以及附件路径不可用时普通服务正常启动。旧残留不会成为新操作前提。

<a id="suppress-reply-20261031"></a>

## 2026-10-31：静默撤销与交接（SDK 0.163.0）

2026-10-31 静默使用原则与展示调整：收到并确认属于当前任务的新输入后，在原生提交
前立即撤销旧静默；失败、取消或结果未知不恢复旧选择。输入提交期间仍可重新静默，
迟到回执不再次撤销；非空 final 沿正常路径交付。确定性行为测试覆盖 ordinary、Side、
Goal、ExternalMessage 四条输入路径、失败结果和 Goal 换轮隔离。
固定 SDK/bundled App Server `0.163.0` 的生产 MCP → SessionService → ChannelApplication
→ Runtime 隔离探针通过普通 steer 与 ExternalMessage join：原生调用前旧标记已清，
延迟真实接纳回执期间再次静默成功，回执返回后新选择仍保留；空 final 正常 completed、
Thread idle、无结果投递。证据 `/tmp/netizen-suppression-simple-native.json` 对应当时
未提交工作区，使用临时 Codex 目录、loopback mock provider 与 FakeChannel。
本次原生探针未覆盖 Goal/Side 和失败路径；这些由本地行为测试覆盖。以上不代表真实
模型的静默决策改善或飞书客户端已验收，也未部署运行实例。
简化后的 `make check` 通过：3,785 项测试完成（15 项平台或可选环境条件跳过），编译、
依赖一致性及全部 SDK synthetic probes 通过；日志
`/tmp/netizen-suppression-simple-make-check.log`。

<a id="suppress-reply-20261028"></a>

## 2026-10-28：结果静默与来源登记（SDK 0.163.0）

`suppress_reply` 的工具 metadata 或结束交接调整时，运行对应 case（外部 70 秒 deadline）：
它验证生产 MCP 收到准确 Thread/物理 Turn，工具成功后 Turn 仍在运行，以及后续空模型
响应使原生正常 completed、Thread idle、SDK final 为空。2026-10-28 在固定 SDK/bundled
App Server `0.163.0` 上通过；证据保存在忽略目录
`docs/research/compatibility/suppress-reply-native-20261028.json`。该 case 使用回调 fixture 和
本地模拟模型，不代表真实模型决策或飞书客户端展示验收。完成表情、原卡折叠、无卡 @
及结果未投递的真实客户端验收仍须在明确授权的测试会话单独执行。

同日另以生产 MCP → SessionService → ChannelApplication → Runtime 验证普通任务与
Goal 的准确来源登记及工具成功，证据为忽略目录中的
`docs/research/compatibility/suppress-reply-readiness-20261028.json`。人工延迟真实启动响应
交接时，尚未登记的来源被明确拒绝，不误报静默成功；沿用既有归属边界，不新增等待或
准入机制。该证据同样使用本地模拟模型，不包含真实飞书投递。

<a id="side-source-20261026"></a>

## 2026-10-26：Side 协作来源（SDK 0.163.0）

2026-10-26 Side 来源扩展通过 `make check`：3,674 项测试、15 项条件跳过，编译、依赖及
SDK synthetic probes 通过。另用真实 bundled App Server `0.163.0`、临时
HOME/CODEX_HOME/数据库和 loopback mock provider 验证：实际 Runtime Side 经 MCP
`read_thread` 读取 Parent 时，per-call 来源为 Side 自身；既有边界消息中的 Parent/Side
完整 ID 均进入模型输入。实际 SessionService 发送经隔离原生 callback 及生产
Channel envelope 构造后，普通目标的模型输入和持久历史保留工具权限、真实 Side ID
与不可回信说明；外部未登记 ephemeral 和关闭后的 Side 来源被拒绝。
本地证据为 `docs/research/compatibility/netizen-side-session-source-2026-10-26.py`
及同名 `.json`，记录最终生产源码 hash。该探针未覆盖真实模型的发送审批交互或真实
飞书投递；这些不视为已验收，也未执行服务部署。当前执行沙箱的最小 `asyncio.to_thread`
程序会挂起，沙箱外同一程序正常，因此完整代码门禁在沙箱外完成，没有为环境阻塞修改业务代码。

<a id="scheduled-archive-20261022"></a>

## 2026-10-22：定时自动归档（SDK 0.163.0）

2026-10-22 原生隔离验证：`scripts/probe_scheduled_auto_archive.py` 在
`openai-codex` / bundled CLI `0.163.0` 下，通过生产 Scheduler、Channel、Runtime 和
管理服务执行 5 组场景：自动触发开启、立即运行开启、关闭选项、认领后修改选项，
以及首轮结果确认前已开始后续原生 Turn。开启场景均先确认结果送达，再准确归档一次；
后续 Turn 已运行时仍归档。原生归档目录与既有管理恢复路径验证通过，Run 保持
`sent` / `released`，来源当前会话和结果正文保持不变。

探针使用临时 SQLite、HOME/CODEX_HOME、原生 App Server、本地 mock Responses
provider 和内存飞书替身，未调用真实模型账号或飞书，也未改动用户 Codex 配置。
JSON 证据为 `/tmp/netizen-scheduled-auto-archive.json`。真实 MCP 模型参数生成、
飞书客户端布局/回调及目标平台服务启动迁移仍未验收；此证据不代表部署或发布。

同日最终 `make check` 通过：3,634 项测试、15 项条件跳过，Python 编译、依赖检查与
SDK synthetic probes 全部通过，包括 20 次 handle 快速完成、20 次公开 read 恢复、
40 次终态元数据 drain 和进程内 Skill roots 发现。本地 Admin DOM harness 使用
Node.js 24.18.1；wheel/sdist 隔离构建与资源加载包含在门禁中。相关回归覆盖冻结迁移、
三个配置入口、认领后策略保持、投递确认/失败/取消、Run 裁剪及归档异常。
新增控件触发的群聊分页容量回归已修复，保留原 200 元素上限和完整草稿；最终差异复核
未发现遗留问题。门禁日志为 `/tmp/netizen-auto-archive-make-check-final.log`。

<a id="scheduled-worktree-20261020"></a>

## 2026-10-20：定时工作区（SDK 0.163.0）

2026-10-20 隔离原生探针通过：在 SDK/bundled App Server `0.163.0`、临时 Git 仓库与
临时 HOME/CODEX_HOME 下，生产 Channel dispatch 和 Runtime 分别执行 `new`、`existing`
策略，再向各自 Thread 提交一条普通后续消息。共创建 2 个持久原生 Thread、1 个受管
detached Worktree，消耗 4 次 loopback mock Responses 请求。两种策略均确认首轮
native cwd、Binding/Run 的 exact 工作区引用和 completion cwd 一致；后续消息不传 cwd
override，仍复用原 Thread/目录且不新增工作区。初轮 barrier 已释放，结果在内存飞书
替身中确认投递；来源 active Binding 不变，未提交/未跟踪文件未复制，源目录改动保留。
原生 rollout 初建时有两次短暂空记录读取失败，既有有界观测恢复后全部断言通过。

以上为当时一次性临时探针的历史结果，外部进程超时 120 秒，实际耗时 1.637 秒。
该场景现已纳入 `scripts/probe_scheduled_tasks.py --phase worktree`，复验命令与可保留
证据要求见[代码门禁与按需实时兼容性验证](deployment.md#代码门禁与按需实时兼容性验证)；旧临时
脚本和输出不再作为持续复验入口，也不据此宣称新版本已通过。
当时真实模型与飞书调用均为零，用户 Codex 配置未修改，临时状态已清理。
此结果只证明上述原生目录与普通后续输入交接；真实飞书客户端布局/回调、真实 MCP
参数生成、目标平台启动迁移，以及本次工作区组合下的 Skill/Files 与完整生命周期
仍未验收，不能据此声明全部实时兼容性通过或已部署。

同日收敛验证通过 `make check`：3,531 项测试、15 项按条件跳过，Python 编译与依赖检查
通过；SDK Activity、20 次 handle 快速完成、20 次公开 read 恢复、40 次终态元数据 drain
及进程内 Skill roots 探针通过。相关回归覆盖冻结迁移、Service/MCP、Admin HTTP/JS、
卡片草稿与容量，以及真实临时 Git 下的删除竞态、回执原子性、Scheduler 超时/停机和
重启不重放。门禁日志为 `/tmp/netizen-workspace-simplify-make-check.log`。
门禁期间最后调整了 `/cron` 内部错误日志的类型输出及对应断言，随后该模块 18 项回归
全部通过，日志为 `/tmp/netizen-workspace-simplify-cron-logging.log`；其余 398 个源码、
脚本与测试文件摘要一致。此记录不代表发布或目标实例部署。

<a id="defaults-20261020"></a>

## 2026-10-20：默认工作区策略（schema v16，SDK 版本未另记）

2026-10-20 默认工作区策略扩展的上述真实飞书交互、目标平台启动迁移和交错操作仍为
待验收项。本地 `make check` 已通过：3453 项测试、15 项按既有平台或显式启用条件跳过；
包括默认工作区的临时 Git、并发/取消/删除竞态、Admin HTTP/JavaScript、飞书卡片、
v14 → v15 → v16 与 v15 → v16 迁移，以及 wheel/sdist 构建与隔离资源加载。
编译、依赖与 SDK synthetic 门禁均通过，最终 diff 和独立审查完成；未部署或发布，
这些本地结果不替代真实飞书交互或目标平台启动迁移验收。

<a id="worktree-20261019"></a>

## 2026-10-19：受管 Worktree 与 cwd（SDK 0.163.0）

2026-10-19 完成 filter 补齐、Agent 分支工具移除及恢复后 cwd 复核的本地 `make check` 已通过：3391 项测试，
15 项按既有平台或显式启用条件跳过；
包括临时 Git、Worktree 应用层/卡片/Agent 工具/Admin HTTP 与 JavaScript 行为、迁移和
删除并发保护测试。编译、依赖检查与 SDK 门禁均通过，包括 Activity 非消费观测、普通完成/
公开 read 恢复竞态、终态元数据排空及进程级 Skills 注册。最终 diff 检查通过；本轮未部署，
上述真实飞书客户端、目标平台启动迁移及 native 生命周期专项仍待验收。

复审修订收紧创建失败分类：无效 ref/分支、已占用或重名分支等能够证明尚未
尝试 `worktree add` 的失败只撤销精确预留登记，不操作目录；fetch 已更新的引用不回滚。
add 后 reset 未启动、取消/超时和未知结果仍保留登记。独立复审通过；Project 默认目录
缺失继续按不可用处理，不增加已有工作区绕过该检查的兜底。

后续复审按 CLI 策略补齐 Git filter 的命令局部覆盖，新增真实临时仓库验证目标
`includeIf.onbranch`/`includeIf.gitdir` 配置、最终删除内部检查与持久配置不变；未增加
新的隔离系统。Agent `list_worktree_branches` 已移除，仅保留列表与创建工具；Admin
和飞书内部选项查询保留。cwd 交接复核已按下述边界修复；正式 `/new` 的布局调整先发送
了禁用提交的预览卡供确认，随后已在源码中落地分组、并排控件和短灰说明。模型配置、
消息上下文及任务反馈继续复用原控件生成逻辑，选项文本/值、默认值、必填属性及提交
字段不变；与改动前控件的 128 组合独立对比全部一致，340 项相关回归通过。
布局落地后的 `make check` 全部通过：3394 项测试、15 项按既有条件跳过，编译、依赖
一致性和 SDK synthetic probes 均通过；独立呈现复审未发现控件语义变化。
未部署；预览发送成功及本地控件测试不代替真实飞书嵌套表单提交和移动端布局验收。

2026-10-19 的独立原生 cwd 探针已通过。使用 `openai-codex==0.163.0` bundled App Server、
隔离临时原生状态和 loopback mock Responses，验证公开 `Thread.cwd` 的 `AbsolutePathBuf`
返回形态、`thread_start(cwd=...)`、新 App Server 的冷读取，以及不传 cwd 的 resume 保留
原目录。扩展后的同一探针还使用生产 `CodexRuntime` 验证：只读准备取得 A 后，另一
客户端 cold resume 到 B、完成 Turn 并退出；准备于 A 的原输入在恢复后直接采用 B 完成，
仅发送一次、不覆盖 B，Binding 目录同步为 B，`TurnOutcome.cwd=B`，后续准入仍开放。
统一目录所有权后的复验改为已有 Thread 提交完全省略调用方 cwd，仍满足上述断言；
先前的只读目录查询仅作为交接前的观察证据，不参与 Runtime 选择执行目录。
本次共 3 次 loopback mock 请求、0 次真实模型请求，临时状态已清理；未调用飞书或访问真实
业务 Project。该结果不证明完整 Worktree 交互、缺失目录或 native 删除链路通过。
复验用外部 deadline（macOS 对应 `gtimeout`）：

```bash
timeout 90s .venv/bin/python scripts/probe_worktree_cwd.py --output /tmp/worktree-cwd.json
```

持续复验需将输出移入可保留位置并关联提交，具体要求见
[代码门禁与按需实时兼容性验证](deployment.md#代码门禁与按需实时兼容性验证)。

同日额外原生探针确认 idle/unloaded Thread 的跨客户端 cwd 交接窗口：只读取得 A 后，
另一客户端 cold resume 到 B、完成 Turn 并退出，前者不传 cwd 恢复时实际使用 B。
已有订阅的 loaded Thread 忽略不同 cwd 的 resume override；另一 Server 同时恢复则
被 active-writer 保护拒绝。共 3 次 loopback mock 请求、0 次真实模型请求，临时状态已清理。
这不是运行中任意改目录，也不是完整飞书端到端复现。固定 0.163.0 CLI 从 resume 响应
取得 cwd，普通 `turn/start` 显式传 cwd。源码复核及用户确认后，Netizen 已移除之前
“准备目录与恢复目录不同即拒绝输入”的额外策略，改为采用本次恢复后的实际 cwd 继续。
固定 Python 高层 SDK 仅返回 Thread handle，故通过恢复后的公开 read 取得实际 cwd，
不把准备前旧 cwd 写回原生配置。未知、无效或超时只拒绝本条未发送输入，不推进
Context Boundary、不自动重试。已确认目录复用 exact-native 关联同步和 Worktree 删除
准入；成功恢复但未发送的订阅继续按 idle 策略释放。普通输入、ExternalMessage 和 Goal
初始输入均采用实际 cwd，Goal 冷恢复仍沿用该行为；活动 Turn/Goal 保留 exact-Turn steer。

飞书文本、引用和图片准备不依赖 cwd，未为此重做材料准备。已有空闲 Thread 的显式
Skill 输入先恢复并读取实际 cwd，再锁外查找 Skill，提交前复核原 admission、原生
Thread 身份与订阅对象/代次并复用同一 handle，不二次恢复；活动输入用本轮已接纳的
目录，lazy 输入仍先解析 Skill 再创建 Thread。相关行为测试覆盖目录变化、并发输入、
订阅释放、发现期间其他操作物化 Thread、发现失败/取消及读取失败边界；上述原生
探针覆盖目录交接与单次提交，不宣称验证了原生
Skill 加载或完整飞书端到端链路。

本次 cwd 修正后的 `make check` 全部通过：3402 项测试、15 项按既有条件跳过，编译、
依赖一致性及 SDK synthetic probes 均通过；其中目录行为回归为 37 项。独立复审发现的
“Skill 发现期间失败 Goal 创建物化 Thread”竞态已由局部身份校验修复并补充回归，复审
无遗留阻塞。未部署，真实飞书端到端交互与模型执行时的 Skill 加载不在本次验证范围。

随后将执行目录统一收敛到 Runtime：Channel 只提供 lazy 创建意图；已有 Thread 恢复后
读实际目录，复用活动 Thread 同时复用其已确认目录。该规则覆盖 ExternalMessage 原生
返回新 Turn 的窗口，不再把调用方旧目录记入新轮的 Skill/Files 上下文；普通、定时和
Goal 提交均移除目标目录预读，来源继承和状态查询保留。没有新增缓存、持久化字段或
扫描。调用次数回归确认：普通 lazy 创建不新增 read；已有空闲 Thread（含 Skill）为
一次 resume 和一次 cwd read；活动 steer、ExternalMessage join/next Turn 不新增
read/resume，Goal 保留既有 readiness read。这是请求次数证据，不是生产延迟压测。

本轮原生复验通过 cwd 交接及 `probe_session_collaboration.py` 的 `runtime_join`、
`runtime_terminal_race` 两场景：生产 Runtime 分别保持同轮加入和新轮交接，结果各消费
一次。使用 SDK/App Server 0.163.0、临时原生状态和 loopback mock Responses，三个专项
合计 7 次 mock 请求、0 次真实模型请求，不访问业务 Project 或发送飞书消息。

统一目录来源后的完整 `make check` 退出 0：3409 项测试、15 项按既有平台/可选环境
条件跳过；编译、依赖、Activity、20 次即时完成、20 次公开 read 恢复、40 次终态元数据
排空及进程级 Skills 发现门禁全部通过。两处旧定时探针的 Channel 预读断言已改为
验证不预读，同时保留 Runtime 原生 read/目录同步、exact steer 与清理证据。提交前目录
事实缺失复用明确未接受错误，不能误报投递未知。独立复验确认旧目录混入新 Turn 的问题
关闭，最终 diff 检查通过；本轮未部署，真实飞书端到端、真实模型 Skill 加载及生产延迟
压测未执行。

<a id="history-goal-20261017"></a>

## 2026-10-17 至 2026-10-18：历史分页与 Goal 分离（SDK 0.163.0）

2026-10-17 的规模优化与 Goal 分离（ADR 0083/0084）在 SDK/bundled App Server
`0.163.0` 上经六路独立复核后通过本机 `make check`：3,210 项测试、15 项条件跳过，编译、依赖一致性、
Activity/20/20/40 SDK synthetic 与只读 Skill roots 门禁通过。生产历史适配的隔离原生
探针覆盖 paginated/legacy 各三轮、opaque 游标续页、非法游标后复用和归档读取；legacy
items 不支持时只读最新一轮 Full。生产 Goal Runtime/Adapter 的本地 mock provider
探针验证 pause/clear 不 interrupt、同流 resume、清除后的结果交付、stop 精确中断，
以及两轮自动续跑与 complete 自动 clear。既有 interrupted continuation 观测缺口的
局部隔离和 idle 后恢复复验通过，不表示缺口已修复。飞书卡片容量与回调为本地行为测试，
不替代真实目标应用客户端验收；本轮未部署、未验证真实模型自主工具调用或十万会话压测。

2026-10-18 按产品范围移除上一轮为旧混合 Goal 测试卡增加的专用兼容处理，不承诺旧卡
交互保留；当前静态管理卡与普通回复仍按 ADR 0084 验收。删除后完整 `make check`
通过：3,209 项测试、15 项条件跳过，编译、依赖及 SDK 门禁通过。

<a id="collaboration-pagination-20261016"></a>

## 2026-10-16：协作预览与分页（SDK 0.163.0）

2026-10-16 预览适配与 Admin 分页优化：在 `openai-codex` / bundled CLI `0.163.0`
重新通过 `runtime_external_name` 与 `runtime_external_title` 隔离场景。生产出站格式为
`codex_tui` + CLI 委派 envelope，特殊字符正文成为原生 preview，历史仍为工具消息且保留
真实来源，DB-only 目录可发现。后续增强 title 场景验证生产 `thread_catalog_page` 的
创建／更新时间、升／降序、原生时间投影及空归档页；证据
`/tmp/netizen-preview-catalog-page-evidence.json`。所有这些验证只使用本地 mock provider，
未调用真实模型账号、飞书或部署生产服务。Admin 浏览器交互由 Node DOM harness 验证，
未把该测试写作真实浏览器视觉或飞书客户端验收。

本轮四路审查及修复后 `make check` 通过：3,180 项测试完成（15 项条件跳过），Python 编译、依赖
一致性、Activity、20 immediate / 20 history / 40 terminal drains 与只读 Skill roots 门禁
均通过。日志 `/tmp/netizen-native-pagination-review-make-check-final.log`。分页与前端独立复核
发现的稀疏尾部逐条请求、恢复单边日期无法确认问题均已修正；静态多页无漏项及
19 个匹配 + 10,000 个外部候选只需 101 次分页请求由行为测试覆盖，不作为生产压测数据。
后续审查修正真实 SDK／传输读取失败的错误归类，保留取消和超时语义，并清理 Admin
成功响应中已不可达的目录失败标志及提示条；Scope 降级路径保持。另有 1,000 组静态
随机分页验证通过，证据 `/tmp/netizen-review-admin-native-pagination-fuzz.out`，
不代表动态目录快照一致性或生产规模验收。

<a id="restore-20261016"></a>

## 2026-10-16：归档恢复（SDK 0.162.1 与 0.163.0）

2026-10-16，SDK/App Server `0.162.1` 的归档恢复专项通过：生产 Runtime 与临时 SQLite
连接真实 bundled App Server，验证 archived、loaded idle、cold already-unarchived、
running rejoin、missing 和第二 App Server writer 占用六个场景。每次恢复仅调用一次
unarchive 和一次 resume，没有 list/read 预检；running 保留原执行 handle，拒绝保留
Binding/current 且释放本次 lifecycle。两次本地 mock Responses 请求后，原生历史仍
严格只有两条 Turn。该证据不包含真实模型、Goal 自动续跑、飞书回调至卡片可见耗时或部署。
本轮 `make check` 通过（3141 项测试，15 项平台或可选环境条件跳过；编译、依赖及 SDK
探针通过），包含收紧为具体异常类型的恢复保护分支与旧输入准入回归。后者覆盖
idle/running × 恢复成功/明确拒绝四种情况，不启动新 Turn 或误 steer。
独立代码 review 未发现阻断问题；未部署。

同日同步已升级 SDK/App Server `0.163.0` 的 main 后，重新核对 unarchive 的移动前拒绝、
resume 的精确错误与 running Goal 通知路径，六个隔离原生恢复场景再次通过；没有增加
兼容分支，也没有改变 main 已有的 Goal 观测失败恢复规则。上述真实 Goal 与飞书验证边界仍保留。

<a id="sdk-0163-20261016"></a>

## 2026-10-16：SDK 0.163.0 升级

2026-10-16 的 `0.162.1` → `0.163.0` 升级完成精确 Python 包与 bundled App Server
源码复核。高层 API 和私有消费代码未变，生成模型/通知注册表改变；现有窄适配没有
公开等价替代。cleanup 与 Activity 保留原门禁，使用新版源码指纹
`ba6d264e10f7612772473a24a64534e286a8c2badd584675aa1daeccd6086ce9`。

Goal 局部恢复修正后的最终本机 `make check` 通过，执行 3,144 项测试（16 项条件跳过），包括 wheel/sdist
隔离验证、编译、依赖一致性、SDK Activity/20/20/40 synthetic 与只读 Skill roots。
本次本机使用 CPython 3.12、Node.js 24；不代替 Node.js 22 和完整 Python 版本的 CI 矩阵。
Linux 临时候选环境全部 17 个真实账号原生 phase 通过，包括 exact steer、压缩、并发、
Linux marker 中断/清理/续聊、生命周期、Side、订阅释放、配置、Goal 与 sandbox。
同一账号的只读额度、持久 fork、后台命名、child Files、Skills 七阶段、调度五阶段及
Project 删除两场景专项均通过；用户配置不变断言和自有资源清理按各探针执行。

本地 mock provider 加真实 App Server 的 28 个功能场景通过，覆盖普通会话协作、
阶段性答案、大输出历史、local/remote-v2 压缩及错误、卸载与慢 MCP、incomplete response
和冷恢复权限、动态工具与 Code Mode 取消；另有 1 个 Goal 观测失配防护场景通过。
incomplete 验证经生产 Runtime 保留稳定片段、失败后释放槽位并在同 Thread 继续；
context 使用 last 而非累计 token；非零重试与普通 Turn 的 interrupted 自动续请求另有
有界场景。冷恢复跨三个进程实际验证 read-only 读取成功、
写入拒绝和显式 workspace-write 覆盖。没有覆盖网络 grants、managed policy、
Responses WebSocket 和 Code Mode 前台 cell 的独立 wait。独立输出回收探针还确认，
自有子进程仍持有 stdout/stderr pipe 时，生产 non-login 路径和显式开启的 local
exec-server 路径均有界结束并保留输出尾部；远端 Environment 的最终 poll 未独立实测。

Goal 专项发现两版 SDK 都在第一次 interrupted 后收流，新版原生连续无活动保护会
继续到第三次 interrupted 后 blocked，使旧 Runtime 误认过早 final。本次只加强公开
history 身份核验：已有后继 Turn 时只保留当前 Goal unknown，不关闭实例 admission，
禁止旧 Result/Files 和 clear。下一条消息或 `/goal` 查询在原 consumer 交接结束后做
有界只读重检；确认 Goal 非 active、exact Thread idle 且无运行中 Turn 后释放本地占用，
允许同一会话继续对话。原生 mutation 结果未知不走观察恢复路径，旧 steer admission
不能被改投为新 Turn。修正后的真实 App Server 探针确认另一 Binding 在故障 Goal 仍运行
时完成，以及原生 blocked/idle 后原 Thread 新普通 Turn 完成，原生 Goal 保留且零自动
clear；Goal 行为子集 62 项通过。它不修复完整续流，不保证此路径的最终 blocked 交付。
普通 completed 自动换轮的 partial 保留、exact 最终结果和自动 clear 已用生产
Runtime 复验通过；真实账号显式暂停/恢复/steer/最终回复门禁也通过。

以上不包含真实飞书投递、客户端操作或 Linux/macOS 服务部署/ready 验收；本次没有发布、
更新或重启已有实例。

<a id="collaboration-20261015"></a>

## 2026-10-15：协作五场景与 Goal 预检（SDK 0.162.1）

2026-10-15 在 `openai-codex` / bundled CLI `0.162.1` 已通过五个场景：

- ExternalMessage 首次创建、空闲开始新轮以及运行中加入原轮；模型输入保持
  `function_call_output`，持久历史和冷读保持 `functionCallOutput`，没有转成 userMessage。
- 生产 `submit_external` 的 JOINED 只有一个结果消费者，保留原 owner/origin；原生旧轮
  已完成但本地观察延迟时，返回新 Turn，新旧两轮各交付一次且归属正确。
- 生产 SessionMcpRunner 的六工具可被真实 App Server 提供给本地模拟模型；一次
  `list_threads` 调用收到正确的原生来源 Thread metadata，结果进入后续模型请求和历史。
  生产 `approve`/`prompt`/145 秒配置可解析，另一个用户 MCP 仍可发现，配置文件字节不变。

同日最终 `make check` 通过 3,139 项测试（15 项条件跳过），含 wheel/sdist 隔离资源、
Python 编译、依赖一致性、SDK Activity/20/20/40 probes 与只读 Skill roots 检查。
Admin JavaScript 行为测试本机使用 Node.js 24.18.1；CI 规定的 Node.js 22 未在本机复跑。

同日 Goal 预检回执修正后重新执行 `make check`：3,141 项测试通过（15 项条件跳过），
编译、依赖与上述 SDK 检查全部通过。新增回归确认 Goal 只读预检失败/状态未知时零原生
投递并返回明确未接受，真正副作用未知仍保持未知回执；同时补齐配置示例中两组默认
范围的既有测试断言。此修正保留 SDK 对 active Goal 来信的限制，没有修改原生投递方式。

MCP 场景回调是记录参数的 fixture，不代表真实模型会自主正确编排六工具。该证据也不
覆盖 mutation 的实际审批交互、等待完整 145 秒、真实飞书单聊/群/话题的新建与卡片
客户端效果；这些在授权的测试聊天按创建→读取→发送→等待及人工干预路径验收。
本次工作区实现未部署到实例，不将本地检查写作线上验收通过。

<a id="collaboration-naming-20261015"></a>

## 2026-10-15：协作命名及失败回执复核（SDK 0.162.1）

2026-10-15 后续优化追加通过 `runtime_external_name` / `runtime_external_title` 两场景：
真实生产 Runtime 的 ExternalMessage 首条输入被 ephemeral 命名 fork 继承，主任务先于
命名完成、父历史无命名污染；指定标题时真实后台 set_name 被 barrier 延迟，任务接受
与完成仍先返回，零 fork、仅一个任务模型请求。两场景都经生产 SessionService 读取
真实历史，默认 `codexDelegation` 保留来源 Thread ID 与正文，原始 output 仍隐藏。
首次自动命名 probe 暴露 SDK output RootModel 与字符串匹配差异，修正并加入官方类型
回归后复验通过；未改 SDK。证据为 `/tmp/netizen-session-external-name-evidence.json`
和 `/tmp/netizen-session-external-title-evidence.json`，均未调用真实模型账号或飞书。

同轮另执行既有 `probe_thread_naming.py --runtime-only`，真实模型的普通输入命名、
首轮继承、无工具生成、订阅收尾、父会话继续对话与归档通过。该验证限生产命名路径的
局部修改，没有重跑默认模式的独立中断专项。新建协作话题的真实飞书客户端、真实模型
自主编排及 create/send 审批交互仍需按上述范围验收，不能用这两项 native probe 替代。

本轮优化最终 `make check` 退出 0：运行 3,157 项测试，15 项条件跳过，包含包构建与
隔离资源验证；编译、依赖、SDK Activity / 20 immediate / 20 history / 40 terminal
drains 和只读 Skill roots 全部通过。日志 `/tmp/netizen-session-optimization-make-check.log`。
独立正确性复核未发现新的功能缺陷或过度实现，`git diff --check` 通过；本机 Node.js
仍为 24.18.1，未替代 CI 的 Node.js 22 门禁。本轮未部署或发送真实飞书消息。

同日独立复核发现失败卡更新被工具 deadline 取消时仍会覆盖原错误回执，已在共用
失败展示路径按成功回执方式修复。确定未提交保持 false，投递未知保持 null，错误及
目标信息不丢失。新增 MCP→Service→Application 回归在卡片更新开始后确定性触发
期限，两种结果均通过；原 reviewer 复核确认问题关闭。修正后 `make check` 退出 0，
3,158 项测试通过（15 项条件跳过），编译、依赖及上述 SDK probes 全部通过；日志
`/tmp/netizen-session-failure-receipt-make-check.log`。本次仅修改失败展示保护，未重复
真实模型/飞书验收，未部署；前述客户端及 CI Node.js 22 验证边界不变。

<a id="admin-login-20261011"></a>

## 2026-10-11：Admin 登录（Python 3.11 / Selector SDK 1.2.21）

本轮本地证据：独立 Python 3.11 环境按锁定依赖运行 `make check`，全部门禁通过。
其中 review 修复后的 unittest 共 2,939 项、15 项
按平台或原生包管理器探针条件跳过，其余通过；包含 wheel/sdist 构建与隔离资源加载。
编译、依赖一致性、SDK 合成探针及一次性未认证 App Server 的只读 Skills 发现均通过，
不包含模型执行或真实飞书授权。前端行为测试使用 Node 24.18.1，不冒充 CI 的 Node 22
验收；隔离 Chromium 在 390/1365 像素宽度验证登录、取消、管理员增删、最后一人保护、
会话失效和迟到响应，使用合成后端及 Selector 数据，无横向溢出或页面异常。本人资料
仅整页初始化请求一次，切换管理 tab/刷新名单不重复查询。该浏览器环境缺中文字体，
中文内容通过 DOM 校验，截图不作为中文字体效果或真实飞书搜索证据。

本轮实现 review 后另用固定官方 Selector SDK 1.2.21 与合成鉴权响应、候选数据复验：
在 390/1365 像素宽度下，页内选人区域的 body 下拉候选可点击；鉴权请求网络失败导致
SDK Promise 挂起时显示整页重新加载入口，关闭重开不重复鉴权，整页重载后恢复。
行为测试补充 SDK 页外候选、超时和旧请求迟到，以及登录终态容量释放、明确 UAT
过期码穿透至单次刷新。此项使用真实 SDK 代码，但所有网络请求均被合成拦截，不是
真实飞书授权、用户搜索或客户端验收；前述 live 缺口不因此关闭。

<a id="sdk-01621-20261010"></a>

## 2026-10-10：SDK 0.162.1 升级与阶段性答案

2026-10-10 的 `0.161.0` → `0.162.1` 升级在本机 macOS arm64 完成新版源码指纹复核：
`7c50badc428374e91233516562fb971b1727b00157b93e5771221a672a20d215`。
两个 pinned adapter 保留精确版本/指纹与各自的所有权门禁；其他窄适配器没有新增公开
高层替代，继续保留原契约。阶段性答案按 ADR 0079 接入，归因字段不引起 Files 改造，
附件归属查询和 Goal origin 保持设计中记录的延期条件。

视觉修订及阶段性投递回执修复后的最终 `make check` 通过 2,841 项测试、16 项条件跳过，包含 wheel/sdist
隔离验证、编译、依赖一致性、SDK Activity/20/20/40 synthetic 与只读 Skill roots。
此前另测通过的 13 项探针单测（原生/Skill 8 项、飞书阶段性答案 5 项）已纳入此次全量。
定时阶段性富文本复用既有精确投递校验；单条/多分段归属、未知结果不重发及校验异常/
超时的三项新增回归通过，阶段性消息不写入完成回执。
完整命名、持久 fork、只读账号额度、子任务 Files、Scheduler 五阶段及 Project 删除
两场景专项通过；这些原生/Runtime 结果不代表飞书客户端交互已经验收。

全部 17 个真实账号原生 phase 通过，覆盖模型/速度、普通执行、steer、观察、压缩、并发、
中断、Skills、生命周期、Side、订阅释放、配置、Goal 与 sandbox。新确定性原生专项的
12 个场景通过，确认 partial 可继续工具执行或直接 completed；终态摘要不会包含全部
partial，须保留 item 观察/权威完整读取。命令与 MCP 大结果持久化截断在 64 KiB 内，
同轮 72 KiB 的 partial/final 均完整；手动压缩成功与 HTTP 错误后的上下文/工具目录、
压缩准备失败上报且不发起模型请求、slow unload closing 拒绝恢复及最终回收、慢
required MCP 断连回收均有实际证据。

新增 Goal 两轮专项使用真实 App Server、生产 Goal Tap 和 CodexRuntime：一次 start 后
自动生成两轮，每轮一条 partial，第二轮真正调用 `update_goal` complete。最终回答前的
运行快照和最终 Outcome 均保留两片段及 exact 轮次身份；final 只取第二轮，四证明完成
后 clear/get absent。没有伪造 SDK 通知或 Runtime 投影，也不包含飞书投递。

Skill 实际加载的 new、cold、side、fork、child、goal、isolation 七阶段通过，均核对
原生工具读取新随机资源、答案标记和用户配置不变；隔离阶段确认同 HOME/cwd/名称的
两个 App Server 使用各自额外根。首轮 Side 因探针误要求可选 `forked_from_id` 必须存在
而失败；对照生成模型和现有生产契约，修正为允许缺省、拒绝错误实值后，剩余五阶段
复验通过，保留首次失败。没有修改生产 Side 身份守卫。Goal 阶段仅覆盖显式暂停和手动
恢复后的新物理 Turn；自动 rollover 的阶段性答案保留由上述独立原生专项证明。

经用户授权，真实测试群已发送 6 张阶段性卡片与 5 条富文本，共 11 条消息、26 次卡片
更新，均收到成功 API ACK 并核对 exact 消息/聊天身份。原 Files 卡更新后回读的页码标题
为第 2/2 页，但正文 API 返回明确兼容占位，阶段性正文无法从该接口核验；未重发卡片。
用户确认初版能显示，但后续截图指出阶段性与最终正文视觉分界不足；已按反馈调整，
对原六张卡追加六次更新，API ACK 和 exact 身份回读全部通过，没有新增消息。新版尚无
用户视觉复核；原反馈未说明所用客户端，不能推断桌面和移动端均验收。
样例复用生产渲染器/Presenter 和真实传输，运行状态为模拟投影；
原生 Goal 两轮专项是独立证据，不合并宣称完整 native→飞书端到端通过。真实点击回调
尚未验收。

本次目录仅提供 Standard/Fast，Ultra Fast 真实执行未验收。新专项没有覆盖压缩
auto/mid-turn 和压缩与 Goal snapshot/rollover 的组合矩阵、slow unload 与 revert 替换 runtime
的独立竞态；Skill 探针也不替代 Lark Skill 实际调用、同名/禁用/歧义规则或平台启动验收。
上述证据不替代未覆盖客户端组合、真实点击与目标平台服务验收；本次没有发布、
更新或重启已有实例。

<a id="fork-ui-20261009"></a>

## 2026-10-09 至 2026-10-10：Cron/Fork 目标控件（SDK 版本未另记）

2026-10-09，用户在真实飞书话题的独立 Card 2.0 预览卡中输入“研发”，截图确认下拉
菜单将候选过滤为“研发一组”和“研发二组”。该证据仅确认该客户端的本地关键词过滤，
不证明其他客户端、编辑名称保留、真实群头像或新版 `/fork` 创建链路已完成实机验收。

2026-10-09 增加 Cron/Fork 共享目标输入、手填单聊 ID 与 Admin/卡片 ID 帮助链接。
此次实现还需真实客户端验证：单选仅决定有效输入、两个字段都有值时不串目标、群列表
失败可填 ID、校验失败保留草稿且同值可重试，以及固定 Agent 会话准确只读位置。
群到单聊 Fork 须验证后续输入为 current-only 而原生历史仍继承；不能用 Cron/Admin 的
单聊证据代替 Fork 链路。官方指南和本地合成测试不等于上述新交互已经实机通过。
本轮未部署；共享查找/分页与草稿恢复优化通过 `make check`（2754 项测试，15 项条件跳过，
编译、依赖与 SDK synthetic 门禁通过）。已在飞书话题发送使用真实群名和头像的共享组件
预览卡，发送 API 确认成功；查找、翻页按钮禁用，没有创建任务或分支。该证据仅为预览卡
投递，客户端展示确认及真实查询/分页/提交回调仍待验收。

同日进一步将群选择改为完整有界结果快照，Files/Cron/Fork 共享页码选择控件与切片。
本地 `make check` 通过（2775 项测试，15 项条件跳过；编译、依赖与 SDK synthetic 门禁通过）；
收尾头像整批准备和空白群名显示归一化后，相关单元与 Cron/Fork 集成回归、编译及 diff
检查再次通过。独立代码复审未发现阻塞问题。本轮仍未部署；此前禁用按钮的预览卡不能
证明新增页码跳转回调已实机通过，须按上表验证客户端首/末/中页与草稿保持。

2026-10-10 将 Cron/Fork 目标统一为“当前聊天、选择群聊、填写聊天 ID”三选一，
新建默认当前位置，空群/空 ID 不回退；Admin 提示复用既有目标组件，未变更执行或登录机制。
本轮 `make check` 通过（2782 项测试，15 项平台或可选环境条件跳过；包含 Admin
JavaScript 行为测试、编译、依赖与 SDK synthetic 门禁），独立代码复审未发现阻塞问题。
随后在当前飞书话题发送复用生产共享控件的三选一预览卡，含三个真实群名与头像；发送及
话题归属已确认，用户反馈接受当前效果。查找和提交按钮禁用，未创建任务或分支，未部署；
该证据仅覆盖预览展示，真实查找、分页、未触碰的可选字段及提交重试仍待验收。

<a id="sdk-0161-20261008"></a>

## 2026-10-08 至 2026-10-09：SDK 0.161.0 升级

2026-10-08 至 10-09 审查并迁移 SDK/CLI `0.160.0` → `0.161.0`。比较官方两个精确版本的完整
Python 包（22 个文件），仅 generated models 和 notification registry 两个文件变化；
公开 facade、client/router、Goal/Turn 消费与取消实现未改变，没有可直接替换现有窄适配
的新增高层 API。两个 pinned adapter 使用已复核的 Python 源码树指纹
`ab78afdc53e5cad9c812066f93a08927ac3bed3246471f5df498d9cb01f4a36e`。
SDK wheel SHA-256 为 `41823fb522572bcbd5acee7123947ba81d7eb60c69e9b237`；
版本与完整原生差异依据[官方发布](https://github.com/openai/codex/releases/tag/rust-v0.161.0)
和[固定 tag 比较](https://github.com/openai/codex/compare/rust-v0.160.0...rust-v0.161.0)。
原生差异已枚举并重点复核与 Netizen 有关边界，不代表逐行审查全部 Rust 或运行上游测试。

| 变化或能力 | 迁移决定与边界 |
| --- | --- |
| 开放式 `CodexErrorInfo` 字符串/对象 | 保留受限错误投影；回归 unknown、损坏 known 与 HTTP variant，不能展示任意对象或改变 exact Turn 归属。 |
| `thread/prediction/updated` | 允许 SDK 注册/解析；`sourceTurnId` 不视为活动 `turnId`，不生成终态、Activity 或回复模块。 |
| Goal set/clear `origin` | **本次不接入的明确缺口。** 协议支持，但现有 SDK Goal helper 不透传；保留生命周期，缺少新增用户来源记录。待原 helper 可透传或公开等价 API 可用时重新评估，不另写 Goal 编排。 |
| MCP OAuth `loginId` 与 TUI `/mcp login` | 原生处理登录关联；Netizen 仅补登录/凭证复用指南，不加 OAuth UI、凭证库或通知消费者。 |
| 账号额度 `/usage` | 已有原生能力的可选产品接入，按 ADR 0077 只读同次额度快照，飞书 Card 2.0 使用阅读者时区。 |
| 普通持久 `/fork` | 已有公开能力的可选接入，按 ADR 0078 使用普通 Binding 和共享群目录；配套直接 resume/native-response delete 不属于 SDK 必需协议迁移。 |
| 动态模型目录、API-key discovery、原生 retry/fallback、权限及存储修复 | 继续由 Codex 管理，不硬编码默认模型、复制配置或增加 Netizen 重试。API-key/Bedrock、特定 provider 和权限分支须有专属证据，普通账号 smoke 不代表已覆盖。 |
| TUI/音频/其他客户端能力 | 不自动接入飞书；标题/摘要搜索沿用现有 Admin，最近回答沿用飞书消息记录。 |

兼容债务逐项保留：Goal、Skills catalog/extra roots、Side boundary、unsubscribe、Delete
仍缺等价高层接口，沿各 ADR 的 capability/synthetic/live 和公开替代触发器迁移；新增
账号额度适配遵守相同规则。cleanup/后台 terminal inspector 与非消费 Activity/question
observer 的所有权、方法、retained events 和指纹门禁保持。原生 replay/abort 改动不能
证明客户端的普通 Turn 有界 read 恢复、interrupted 复查、终态正文补读、compaction 唯一
候选归属或命名输入可见性等待已不必要，因此保留这些措施。Lazy Binding、Goal 重挂与
clear generation CAS、完整 Plan/Apps/idle settings/models 分页等公开能力缺口未解除。
原生 cold resume 后继续 active Goal 在 `0.160.0` 已存在，本次不借升级增加修复或保护流程。

当前 `0.161.0` 本机 macOS arm64 的合并实现通过 `make check`：2,665 项测试、
16 项按条件跳过，含 wheel/sdist 隔离验证及 SDK synthetic 门禁；新协议、额度、持久分支、
直接恢复与删除结果处理的行为回归通过。额度排序修正另通过 15 项相关测试；
Admin 的 60 项 HTTP 回归通过，包含目录漏列的当前分支实际提交归档、删除确认。
跳过项为平台特定及需显式启用的包管理器探针。
全部 17 个原生 phase 已通过：models、turn-settings、smoke、usage、steer、plan、polling、
compact、concurrency、interrupt、skills、lifecycle、side、release、config、goal、sandbox。
只读账号额度 probe 已验证登录账号返回成功，临时未登录环境返回认证错误。
额外命名、Project 删除 mixed-sessions/orphan-Side、定时 Binding 输入及六项 Skill roots
实际执行专项通过。真实 Runtime/Store 持久 fork 验证了原位置不变、完整原子绑定、同
handle 订阅、零新增 Turn 的冷恢复与继承上下文、原生历史引用拒绝删除来源并保留 Binding，
以及先删除分支再删除来源。该探针使用临时本地话题身份，不代表飞书发布链路。
对应流程已沉淀为 `scripts/probe_persistent_fork.py`，通过编译和 help 检查；原生证据
来自等价临时探针及同一对资源的接续，未为脚本落盘重复请求模型。
早期并行探针因原生为临时 cwd 自动保存 trust 而未通过配置不变断言；定时输入改用
公开进程级 exact cwd trust override 串行复验通过，用户配置的字节摘要不变。没有为此
修改产品配置策略或放宽探针断言；首次失败仍保留在运行证据中。
本轮能够证明归属的三个临时 cwd trust 项已精确清理，保留其他配置，没有整文件回滚。
真实飞书 `/usage` 的客户端时间展示、跨群 `/fork` 卡片交互尚未验收；以上不代表已发布、
部署或重启服务。真实 OAuth、API-key/Bedrock 和未执行的权限专项不在上述通过范围内。
本轮 Scheduler 专项仅执行了 `binding`；`mcp`、`mcp-recovery`、`dispatch`、`manual`
以及独立 child-files 专项没有本版执行记录，不能以 17 phases 或 Skill roots 子任务验证替代。

<a id="group-picker-20261008"></a>

## 2026-10-08：Admin 群选择器（平台接口 v1/v2）

2026-10-08 在显式选定的当前实例使用同一机器人凭据完成只读验证：群列表返回 8 项，
选中群的成员关系及详情校验通过，按群名搜索返回包含该群的结果。没有发送消息、加入群、
修改应用权限或持久化群目录。实测 v2 搜索的 `chat_mode` 为 `DEFAULT`，与文档示例的
`group/topic` 不同；搜索结果保留未知子类型，选中后仍通过成员检查和 v1 详情确认群聊。

本地 Chromium 配合模拟管理接口验证了关键词分页、单聊手填提示、跨页草稿恢复、从
Sessions 创建精确 Binding 计划及保留筛选状态，并检查桌面和移动宽度下的抽屉。
这不是部署后 Admin 认证链路或真实计划创建的端到端通过记录。当前实例群数不足以触发
真实接口第二页；分页、权限失败、机器人退群和竞态仅有自动化替身覆盖，未在真实群中
制造这些状态。不得由这项只读验证推导出消息投递、计划执行或部署验收已通过。

<a id="usage-20261008"></a>

## 2026-10-08：账号额度（SDK 0.160.0 / 候选 0.161.0）

历史基线：2026-10-08 新增按需账号额度读取（ADR 0077），当时 SDK/CLI 保持 `0.160.0`。`make check`
通过 2,565 项测试（16 项按条件跳过），包括 wheel/sdist 与隔离资源、SDK synthetic 门禁。
额度适配专属的 13 项测试同时通过 `0.160.0` 和候选 `0.161.0`，含真实 SDK client
往返、legacy 严格校验及超时/取消后的连接复用。`0.160.0` bundled App Server 的
只读 live probe 已验证已登录账号成功返回额度窗口，临时未登录环境返回认证错误；
未创建 Thread 或请求模型。真实飞书 `/usage` 展示与其他部署账号尚未验收，以上不表示
已经升级到 `0.161.0` 或完成该候选的全部升级门禁。

<a id="sdk-0160-20261005"></a>

## 2026-10-04 至 2026-10-05：SDK 0.160.0 升级

2026-10-05 SDK/CLI `0.160.0` 通过当前代码的 `make check`（2,505 项测试，16 项按条件
跳过，含包构建及 SDK synthetic 门禁）。10 月 4 日同版本候选已通过全部 17 个原生
phase、完整 Thread naming、额外 Skill roots 实际执行和新增行为专项；对应 SDK
适配器、Runtime 与探针未变。上述本机证据不代表真实飞书或目标主机部署已验收。

与 `0.159.2` 相比，Python SDK 源码及指纹未变，没有新增可替代现有适配器的公开
高层 API。本次仅同步精确版本声明，保留现有适配器与恢复措施，无业务或数据迁移。
原生显式 `model_catalog_url` 失败或对应 discovery 未开启时不再回退 bundled 目录；
Netizen 沿用空目录拒绝，使用自定义目录的部署须验证其 endpoint 和 discovery 配置。

<a id="sdk-01592-20260930"></a>

## 2026-09-30：SDK 0.159.2 与零 Turn 持久性

2026-09-30 SDK/CLI `0.159.2` 已通过 `make check`（2,482 项测试、16 项按本机环境
跳过，含包构建/隔离资源验证、编译、依赖与全部 SDK synthetic probes），以及
`probe_python_sdk.py` 全部 17 个原生 phase、完整 Thread naming 与 Project delete
两种场景。两个 pinned adapter 的完整 Python
源码指纹为 `ce2e5e94cf00a499ae03b31e70ace1ca889501e5c0a64e62b6448c2516aae65f`；
源码复核确认 client/router 的所有权和 retained-event 形状未变，facade migration
inventory 为空；Project config 仍分类为 `hot-reloaded`。

同日补做零 Turn 持久性评估：`thread_start` 返回的 Thread 虽可用
`read(include_turns=False)` 读取 idle、非 ephemeral 和 path，但这些 metadata 不能证明
rollout 已落盘。独立临时 Thread 实测中，创建后等待两秒、只读摘要后等待两秒，以及
关闭首个 App Server 再用第二个恢复，`thread_resume` 均返回 `no rollout found`；
`include_turns=False` 也不能绕过。完整 history read 另返回 `list_turns is not supported yet`，
不能拿失败读取的潜在副作用当持久化接口。新版空 Thread 归档之所以可用，是
[固定版本原生源码](https://github.com/openai/codex/blob/rust-v0.159.2/codex-rs/app-server/src/request_processors/thread_processor.rs)
在归档前主动调用内部 persist；“先归档再恢复”实测可让零 Turn Thread 恢复，但属于额外
生命周期操作，不作为普通创建方案。因此继续保留 Lazy Binding；移除的前提是公开创建
流程能在没有真实 Turn、额外归档恢复或私有 RPC 的情况下，可靠支持 exact ID 的同连接
及冷恢复。既有 Goal 路径直接沿用刚创建的 handle，不能作为这一恢复能力的证明。
本次试作已撤回，SDK 升级及此前修复保留；探针仅操作自建临时 Thread，未发送模型请求。

本轮保留了 interrupt、release 和命名的首次失败记录。带诊断的独立观测确认：恢复后
新 Turn 的公开 read 可短暂返回 `interrupted`、有开始时间而无完成时间，随后同一 exact
Turn 变为 `inProgress` 并正常 completed；不能以首次状态立即结束观察。普通 Turn、
Scheduled 查询、压缩与探针对首次 `interrupted` 固定等待 2 秒再读取同一 exact Turn
一次，以第二次有效读取结果继续原流程，不再依赖 timing 字段。复查失败沿用已有
观测失败边界；首次结果不能代替确认。携带原生 error 的已确认中断
会显示过滤后的原因，仍允许同 Thread 续聊。命名复验观察到 exact 输入接近原 5 秒
期限才可见，因此局部等待扩大到 10 秒，整体 120 秒预算不变；未断言首次命名失败的
确切原因。简化为两秒复查后，受影响的 interrupt、release、usage、polling、compact
五个原生 phase、命名 Runtime 路径及定时任务 dispatch 再次通过；dispatch 覆盖
exact 初始状态读取、停止、续聊与归档删除，飞书传输使用替身，用户 MCP 和 Project
trust 配置不变。首次记录、诊断实验和复验结果分别留在验证产物中。

额外 Skill roots 还完成真实模型执行验证：普通新建和冷恢复自然匹配、ephemeral Side
显式 typed Skill 调用、Goal pause/resume 后续物理 Turn、直接读取原生 child 的 final，
以及同 HOME 两 App Server 注册同名不同根的实际隔离。该专项使用一次性自建 Skill，
不代表 Lark 真实调用、同名/禁用/歧义规则或 Goal 自动 rollover 的验收。以上原生探针
使用本机登录账号和隔离临时 cwd，不覆盖真实飞书客户端、目标主机安装或正式发布；
没有部署或重启 Netizen 服务。

<a id="installer-20260928"></a>

## 2026-09-28：旧 release 安装事务（schema v14）

2026-09-28 的隔离实机记录：`tests/support/deployment_migration_probe.py` 在 macOS
LaunchAgent 与 Linux systemd user manager 各通过 active/stopped 升级、admission 前
失败回滚、admission 后保留新数据并 exact 恢复，以及首次安装在服务定义发布前因端口
冲突失败后的完整回滚与重试，共 10 个场景。两平台使用相同冻结代码摘要
`8e20c46d652f7598fa11584b36d00c98a6dc14b32abe81b4b0b9b763e6da6494`，覆盖当前
guarded-current／`database_restored` 恢复路径及本轮轻量简化；原有业务夹具值与完整性
校验通过。首次安装由生产建库逻辑创建 v14；Linux 缺失 unit 的真实查询返回 0，状态
为 `not-found`／`inactive`，安装器随后仍确认 lifetime lock 释放。临时
服务与夹具均已清理。探针使用真实服务管理器和生产安装／迁移代码，服务本体是最小
夹具；不加载 SDK 或飞书，不证明正式 Release 下载、完整 Runtime 或消息端到端行为。
SIGKILL、WAL 半恢复及旧服务重启后新写入由真实 SQLite／子进程故障测试另行覆盖，
不记作平台探针覆盖。该探针随旧 release 部署链退出当前源码，可在 Git 历史中查阅；
不再作为新 CLI 的可执行验收入口，不能直接复用这条历史通过记录。

<a id="side-questions-20260924"></a>

## 2026-09-24：Binding/Side 问答（SDK 0.156.1）

2026-09-24 Binding/Side 共用问答交互通过 `make check`（2,211 项测试、编译、依赖与全部
SDK synthetic probes），最后补充的错误反馈分支另通过 13 项问答目标矩阵。原生 Side
问答探针及一次限定复验均未收到结构化问题；复验在中断/清理前确认 exact Side Turn
自然 completed、无执行错误，但原生 items 的 `questions` 数量为零。因此不能把这两次
执行记为原生 Side 问答通过，也不能据此断言 SDK 不支持；该实时链路与真实飞书卡片
展示/点击仍待验收。探针只使用隔离 cwd 和自建 Thread，已清理并归档自建 Parent，
没有部署或重启服务。
独立 Side Runtime smoke 已通过 SDK/CLI `0.156.1`：注册问题 handler 且关闭 Progress Card
时先自然完成普通 Side Turn，再在后续 exact 命令运行中 close，确认原生 interrupted、
cleanup/unsubscribe、closed 墓碑和 registry 清除；这证明修改后的观察/关闭链路可用，
不替代上述结构化问答与飞书验收。

<a id="naming-20260924"></a>

## 2026-09-24：后台命名 output_schema（SDK 0.156.1）

2026-09-24 SDK/CLI `0.156.1` 的后台命名改用公开 `output_schema` 后，
`probe_thread_naming.py --runtime-only` 通过：生产入口生成有效标题且无工具调用，
临时 fork 在四种目录视图中均不可见、取消订阅完成，父会话历史与后续对话不受污染。
本次局部验证未重跑独立中断场景；当时的模型介绍折叠面板未做真实飞书客户端展示验收，
该面板已于 2026-10-22 按产品决定移除。

<a id="scheduler-binding-20260923"></a>

## 2026-09-23：定时 Binding/MCP（SDK 0.155.1，gpt-5.6-sol）

2026-09-23 原会话目标以 `gpt-5.6-sol`、SDK/CLI `0.155.1` 通过
`scripts/probe_scheduled_tasks.py --phase binding`：同一持久 Thread 保留之前的随机
暗号上下文，真实 Scheduler → Channel → 普通 Runtime 输入先 start、再 steer 当前
物理 Turn，没有额外 Turn，且保留原 owner/完成消息来源。两次 Run 的输入接收回执
独立收尾。自有原生资源确认删除，用户 MCP 和 Project trust 配置均未改变。
本次飞书传输使用替身，不证明真实主线/话题锚点、catch-up 可见性、客户端反馈或
归档/恢复的完整端到端表现；这些仍须在明确测试会话中验收。

同日扩展的 `--phase mcp` 也通过：同 cwd 的两条原生 Thread 分别完成新话题和
原会话计划的自然语言 CRUD。原会话请求省略 target_binding_id、chat_id 和 project，
通过真实原生调用身份映射 exact Binding；创建及更新后均不保存独立 session_settings。
两个计划始终暂停、没有 Run，未启动 Scheduler；探针所属资源已清理，用户 MCP 与
Project trust 配置未改变，没有真实飞书调用。这不替代飞书客户端入口验收。

<a id="sdk-01561-20260923"></a>

## 2026-09-23：SDK 0.156.1 升级与原生问题

2026-09-23 SDK/CLI `0.156.1` 已通过 `make check`、固定 SDK synthetic probes、
`probe_python_sdk.py` 全部 17 个原生 phase、完整 Thread naming 与 Project delete
两种场景。两个 pinned adapter 的完整 Python 源码指纹更新为
`7d0a2267e45d39934c64d2c01bddde8b36eacb2d771dd6903a056c6abef8e94f`；源码复核确认
client/router 的所有权和 retained-event 形状未变，facade migration inventory 为空。
独立的原生问题探针还确认 `agentMessage.questions` 经非消费 observer 投影后仍保留在
公开 stream；原提问 Turn 完成后，使用 `0.156.1` 的
`send_user_message_question_reply` 格式在同一 Thread 启动后续 Turn，模型正确采用
所选答案。探针使用本机登录账号和隔离临时 Git cwd；这些证据不覆盖真实飞书卡片
投递/点击、目标主机安装或正式发布，没有部署或重启 Netizen 服务。

<a id="scheduler-phases-20260922"></a>

## 2026-09-22：定时四阶段（SDK 0.155.1；飞书基线 0.147.0）

2026-09-22 SDK/CLI `0.155.1` 已通过 MCP、冷恢复/fork、dispatch 与手动触发四个
原生 phase。四项均确认用户 MCP/Project trust 配置不变、自有原生资源已清理；
未发送真实飞书消息。真实飞书链路的已验证版本仍为 `0.147.0`，不代表 `0.155.1`
的端到端验收：

- 生产 MCP 框架的真实 CRUD、同 cwd 不同 Thread 的调用身份，以及服务端地址/凭据
  轮换后的冷恢复与 fork。`params._meta.threadId` 可用于 exact Binding 默认值映射，
  不依赖 HTTP header 一定存在。`scripts/probe_scheduled_tasks.py` 提供 mcp、mcp-recovery、
  dispatch、manual 和 binding 阶段；它使用隔离资源和显式模型，只测试原生执行，不发送飞书消息。
- 真实飞书链路的覆盖范围包括五类来源（私聊主线、普通群主线、话题群、私聊转话题、
  群聊转话题）的自然语言默认目标与 Project，以及私聊、普通群、话题群的
  Scheduler → Channel → Runtime 首轮、结果 chat/thread/root 和来源 pointer。
  这不代表任意自然语言都无歧义，也不承诺模型发现与生成能即时完成。
- dispatch 探针覆盖普通原生首轮、exact initial Turn 读取、首次屏障释放、同 Thread
  续聊、停止、归档与删除，并核验用户 MCP 与 Project trust 配置不变。
  新 Thread metadata 尚为空及 full read 内部分页列表暂不可用时，读取按 ADR 0049
  使用 5 秒/3 次 I/O 预算，失败后停止自动读取。
- manual 探针验证真实模型从自然语言定位计划并调用 `run_now`、暂停计划及游标保持
  不变、独立普通持久 Thread、exact initial Turn 完成与结果投递替身。它不代表真实
  飞书点击或客户端渲染已经通过。

<a id="sdk-01551-20260922"></a>

## 2026-09-22：SDK 0.155.1 升级与 Goal steer

2026-09-22 SDK/CLI `0.155.1` 已通过 `make check`，以及 `probe_python_sdk.py` 的完整
17 个原生 phase、Thread naming 和 Project delete probes。Goal phase 额外验证当前
物理 Turn 可追加消息、resume 后旧 expected Turn 明确拒绝、新 Turn 的追加改变最终
回复，同时保留原 Goal 文件 diff 与同 Thread 后续对话。两个 pinned adapter 的 SDK
源码 fingerprint 与前一验证版本相同，仅更新 exact version；其他能力仍按 shape 与行为门禁验收。
相关本地回归覆盖追加回执未知时保留已确认的最终回答、模型自行暂停时不误报后台终端清理，
以及 Goal 清单和分页。原生 probes 使用本机登录账号和隔离临时 Git cwd；本次证据不覆盖
飞书客户端投递、目标主机安装或正式发布，也没有部署或重启 Netizen 服务。

<a id="scheduler-manual-20260921"></a>

## 2026-09-21：定时手动运行（SDK 0.154.0，gpt-5.6-sol）

2026-09-21 以 `gpt-5.6-sol`、SDK/CLI `0.154.0` 通过 `--phase manual`：一次自然语言
请求只产生一个手动 Run，计划指令/配置、暂停意图与时间游标保持不变，独立持久 Thread
的首轮完成、屏障释放及测试传输回执均确认。探针所属原生资源已清理，用户 MCP 与
Project trust 配置不变；本次没有真实飞书投递、客户端点击或目标主机安装回滚验收。

尚未完整覆盖客户端全部点击路径、移动端布局、原生权限和网络故障组合，以及目标主机
真实失败回滚。当前证据未直接观察 deferred search；固定版本的跨会话 MCP catalog cache
仅适用于 stdio，不给本 HTTP adapter 添加相应兼容层。`0.154.0` 支持普通会话压缩后
续聊，但压缩后的 MCP 管理组合尚未覆盖，不标为通过。

<a id="sdk-0154-baseline"></a>

## 日期未单列：SDK 0.154.0 能力基线

- SDK/CLI `0.154.0` 支持公开压缩终态确认及同连接、同 Thread 后续 Turn，`/compact`
  可用。唯一候选、启动前有界 baseline 与结果未知时的失败边界见 ADR 0013。
- child/fileChange 支持新子任务 patch 归属、child→root 消息和 v2 空目标 wait；祖先
  patch 不混入本轮统计，无法定位本轮 Turn 的旧 child 使总计保持未知，见 ADR 0056。
  root 归档由 App Server 级联处理后代。fixture trust 清理的成功、失败和取消分支
  有 synthetic 覆盖；原生自动新增 trust 后再移除的 live 路径尚未验证。
- `include_turns=False` 的 resume 保持 exact Thread 和模型上下文连续性；该选项仅省略
  返回历史。普通持久 Thread 需要终态或 Files 证据时另做公开 read；ephemeral Side
  fork 同样使用此选项，但仍由唯一 `handle.run()` 确认终态。
- 原生 `update_plan` 默认关闭，plan fixture 显式开启；生产 Thread 继承用户工具配置。
  checklist 整体替换与非消费 Activity 观察必须保留同一公开 stream 的原始通知。
- Project 删除的原生兼容性覆盖 mixed-sessions 与 orphan-Side；四视图 absent、
  Side 关闭、跨重启 tombstone 和 cwd 保留是验收要求。真实飞书 topic 与浏览器传输
  不在这项原生探针的覆盖范围内。
- SDK `0.154.0` 验证时的精确源码指纹为
  `9db021b08bbcc75f18206d64ecf8a7d5ba63b380d91181718a3c9153ed4a053f`。
  该值属于 ADR 0009/0020 的版本兼容门禁，不是某台主机的环境配置。

<a id="config-0154-baseline"></a>

## 日期未单列：SDK 0.154.0 Project config 分类

- SDK/CLI `0.154.0` 的 Project config 探针分类为 `hot-reloaded`：同进程及重启后均读取
  新配置，探针不修改用户全局配置。未来版本的 `restart-required` 仍可接受，但须更新
  兼容性结论。

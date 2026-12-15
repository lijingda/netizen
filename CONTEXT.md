# Netizen 领域词汇

**Netizen Instance / Netizen 实例**：绑定一个飞书应用、拥有独立数据并可单独启停和维护的
Netizen 部署单位。多个实例可共用一个程序安装；同一实例内的多个 Project 或 Binding 不是多个实例。

**Instance Root / 实例根目录**：标识并承载一个 Netizen 实例配置和数据的位置。它不同于
程序安装环境和实例使用的 Project，也不表示实例拥有独立的 Codex 用户状态。

**CLI Installation / CLI 安装**：用户选定 Python 环境中的一份 Netizen 程序，可供多个
实例共用；它的更新范围不由某一个实例根目录限定。

**Service Binding / 服务绑定**：一个实例与其受管服务所使用的程序环境之间的明确关联。
停止服务不解除绑定，从另一环境控制服务也不等于切换绑定。

**Main Qualification / main 代码资格**：exact `main` commit 的 required CI 已成功完成
统一本地代码门禁。它是正式发布复用的代码可靠性结论，不包含账号、租户、模型提供方或
目标主机的实时兼容性结论。

**Release Integrity / 发布完整性**：证明正式制品来自具有 Main Qualification 的 exact
tag/commit，且构建后的 manifest、摘要和不可变 Release 资产保持一致。它不重新执行代码
测试或 Live Compatibility Probe。

**Published Release / 已发布 Release**：由具有 Main Qualification 的 exact commit 构建、
通过 Release Integrity 验证并经官方渠道提供的不可变程序制品。包安装不等于创建
实例；目标主机及实例能否运行仍由 Host Validation 确认。

**Source Install / 源码安装**：从工作区构建或以 editable 方式安装到选定 Python 环境的
程序，未获发布者认证。它必须自行通过完整本地门禁，不属于自动更新支持的安装形态。

**Admin Restart / 管理页重启**：实例管理员在管理页明确发起、使用本实例绑定环境中
当前安装程序的一次服务重启，允许打断现有工作且不承诺任务续跑；它不是程序升级。

**Host Validation / 主机验证**：在准备实例和真实启动时，对目标账号、解释器、依赖、
配置、数据、原生 SDK、飞书权限和 ready 条件执行的适用验证。包工具完成安装不表示
实例已通过验证；它不替代发布制品的 Main Qualification / Release Integrity，
也不替代源码安装的完整本地门禁。

**Live Compatibility Probe / 实时兼容性探针**：需要真实 Codex/飞书账号、模型提供方或
目标服务环境的开发验证。它在相关 SDK、Adapter、原生生命周期或环境变更时按需运行，
用于形成或更新兼容性结论，不是每次 merge 或 Published Release 的通用门禁。

**Feishu Chat / 飞书聊天**：飞书中的一个单聊或群聊，可包含多个话题；它是交流位置，
不同于在其中继续工作的 Agent 会话。

**Binding Scope / 普通 Scope**：独立承载 active Binding 指针的飞书位置：P2P、群聊
主线或一个普通真实话题。被 Side Topic Route 占用的话题不再解释为 Binding Scope。

**Feishu App Binding / 飞书应用绑定**：当前 Netizen 实例使用的 exact 飞书应用身份。
更换 App ID 会进入新的 Binding Scope 命名空间；旧 Channel 记录和原生 Codex 历史继续
保留，但不迁移到新应用的 Scope。

**Native Backend / 原生后端**：实例在 setup 时选定、此后固定不变的原生 Agent 实现，
当前为 Codex 或 Antigravity（agy）。原生执行、历史、工具、配置和权限归它所有；Netizen
只经后端契约使用它，一个实例只有一个后端。
_Avoid_：Provider（指模块入口的装配来源）、Model（模型是后端内的一项设置）

**Backend Contract / 后端契约**：每个原生后端都要提供的核心事实，加上它声明的能力模块
（ADR 0111）。共用的执行、准入和展示逻辑只依赖契约，不按后端身份分支。

**Capability Item / 能力项**：后端在装配时声明、可以单独开放的一项能力，例如归档、
阶段性答案或保存模型意图。未声明的能力项在每个入口关闭，不用 prompt 或本地状态模拟。

**Exclusive Unit / 专属单元**：只有一个后端使用的模块、展示事件、端口事实或能力项，
写得再通用也一样。撤回该后端时整体删除；另一个后端采用后成为共用内容。

**Session Stream / 会话流**：agy 的执行模型。已连接的原生会话持续产生活动，宿主按原生
协议的活动边界把它分成段。Codex 则由客户端为每次执行创建可单独引用的物理 Turn。

**Segment / 段**：会话流中一次连续的执行，由一条输入开启，或在没有打开的段时由 agent
自发开启（后台段）；所有未应答的 prompt 返回或空闲收尾后结束。段在宿主中的位置相当于
Codex 的物理 Turn：执行身份、终态和展示都以段为单位。输入开启的段运行时，新输入并入该段；
后台段不接受并入，新输入结束它的展示并开启新段。
_Avoid_：说 agy 时用 Turn

**Thread Binding / Agent 会话（会话）**：Scope 内的 Channel 记录，保存本地 ID、Project alias、
可空的原生会话 ID（Codex Thread ID 或 agy session ID）、可选的 Binding Turn Settings、
Binding Task Feedback、Mention Context Mode、对应 revision、creator 和时间。它不复制
原生历史或已生效的原生配置。

**Active Binding**：Scope 中普通消息默认进入的 Binding。`/new`、`/resume` 只切换
这条指针，不停止其他 Binding 的 Turn。

**Native Session ID / 原生会话 ID**：原生会话的完整标识，界面以后端名称显示，例如
“Codex 会话 ID”。在 Codex 上它也是跨会话协作工具的目标引用。它不同于 Netizen 的
Binding ID，也不同于所在飞书聊天或话题的标识。

**Netizen Session Reference / Netizen 会话编号**：普通 Binding 的本地标识；界面可显示
其短前缀，供当前 Scope 的人工选择与管理。尚未创建原生 Thread 的 Binding 也有此编号。

**Session Agent Input / 会话协作来信**：一个普通会话或 Side 经协作工具向普通会话提交的
工具来源输入。Side 可以发送，但不能作为协作来信的接收目标。飞书中的机器人消息是它的
展示，不代表真人用户发言或新增用户授权。

**Work Item / 事项**：同一飞书应用内要跟踪的一项工作，有编号、内容、状态和可选标签。它可以关联多个普通会话，
但不是 Goal、定时任务、Turn 或执行历史，变化也不会启动或停止会话。

**Work Item Session Link / 事项会话关联**：事项与普通 Binding 之间明确建立的多对多关系，表示该会话参与这项工作。
查看事项不会建立关联。归档会话会保留关联，删除会话会清除关联。

**Work Item Relation / 事项关系**：两个事项之间的从属、依赖或相关关系，可以附带说明。它只用于说明和筛选，
依赖完成不会启动另一个事项。

**Session Defaults / 会话默认配置**：聊天中缺少当前会话时用于自动创建普通 Binding 的
Project、worktree 使用方式与显式会话配置意图。配置属于聊天，生成的会话属于真实消息所在的 Scope。

**Session Default Rule / 会话默认规则**：选择会话默认配置的精确聊天记录或有序群名
关键词规则。精确聊天优先，群名规则采用第一条命中，生成的会话不持续继承规则变更。

**Default Workspace Policy / 默认 worktree 使用方式**：自动创建会话时使用项目目录、指定已有
受管 worktree，或为该新会话创建受管 worktree 的选择。它只决定新会话的起始目录，不改变已有
会话的目录，也不让创建的 worktree 成为会话私有资源。

**Question Card / 问题卡片**：Codex 向普通会话或 Side 话题参与者提出的结构化问题及其建议选项。
卡片始终属于原回答目标，不要求原提问任务仍在运行。

**Native Blocking Request / 原生阻塞请求**：原生会话在执行中暂停，等待人确认一次操作或填写一张表单。卡片上的选择只答复这一个仍在等待的请求。

**Question Target / 回答目标**：问题所属的原 Binding 或 Side；回答不会改投当前新选中的
会话或 Side 的 Parent。Binding 须仍是当前选中的会话，Side 须仍存活且可接收输入。

**Card Answer / 卡片回答**：参与者在问题卡片中明确提交给原会话的一次输入。
回答者是实际提交者；机器人发送的回答记录（回答回执）是这次输入的上下文与反馈锚点，
不表示 Codex 已接收答案或完成处理。

**Parent Binding**：创建 Side 时捕获的 exact active、materialized Binding。后续 Scope
active pointer 改变不重定向已创建的 Side。

**Side Topic / Side 话题**：通过 `/side` 在同一 chat 中新建的 sibling 飞书话题，承载
一个多轮、ephemeral native Thread。它不是 Binding Scope，也不拥有 active Binding。

**Side Session**：只存在于当前服务进程内的 Side Runtime 状态：ephemeral Thread
handle、当前 Turn、创建时冻结的 Turn Settings 与 Task Feedback 快照、admission revision
和 idle timer。服务重启后不能恢复。

**Side Topic Route / Side 墓碑**：Channel Database 中不含 native Thread ID 的最小
路由记录。`creating/open` 只在当前进程有效；`closed/expired/failed` 永久阻止旧 Side
话题落入普通 Binding 路由。

**Archived Binding / 已归档会话**：仍保留在 Channel Database、但其 native Thread
位于 Codex archived catalog 且不作为 Scope active pointer 的 Binding。归档状态不写入
Binding；`/sessions archived` 每次从 Codex 读取，恢复后原 Binding Turn Settings 与
Binding Task Feedback 不变。

**Native Codex Thread**：由 SDK-pinned App Server/CLI 管理的连续上下文。普通 Binding
Thread 持久化到标准 `.codex`；Side Thread 是不持久化到历史 catalog 的 ephemeral
例外。lazy Binding 在首条真实 prompt 开始前没有 native ID。

**Catalog-active Native Thread / 未归档原生会话**：持久化 rollout 位于 Codex active
sessions catalog、而不是 archived catalog 的 Native Codex Thread。这里的 active 只描述
目录位置，不表示当前有 Turn 正在执行。
_Avoid_：Active Thread（会与 Runtime-active Native Thread 混淆）

**Runtime-active Native Thread / 运行中原生会话**：公开 Runtime 状态表明当前存在原生
活动的 Native Codex Thread。它与 rollout 位于 active 或 archived catalog 是不同状态轴。
_Avoid_：Active Thread（未说明是目录状态还是运行状态）

**Ordinary Thread Subscription / 普通会话订阅**：Netizen 当前 App Server 连接因
start/resume 持有的、面向一个普通持久 Thread 的事件订阅。取消它不会删除 Binding 或
原生历史，也不等同于 App Server 已卸载 Thread。

**Idle Subscription Release / 空闲订阅释放**：普通会话在没有原生活动时让出上述连接
订阅的生命周期动作。它不是 Stop、Archive 或 Delete；下一条消息仍恢复同一个原生 Thread。

**Turn**：`AsyncThread.turn()` 创建、由 `AsyncTurnHandle` 控制的一轮原生执行。
它的历史和终态由原生 Codex 拥有。会话流后端对应的单位是段（Segment）。

**Scheduled Plan / 定时计划**：按保存的时间规则和指令触发工作的可维护计划。
执行目标可以是每次新建独立话题，或向一条固定的普通会话提交输入。
_Avoid_：Goal、原生 plan/checklist（它们不是按时间触发的计划）。

**Scheduled Target / 定时执行目标**：计划触发后接收工作的目的地。新话题目标使用计划的
独立配置；原会话目标固定一条 Binding，并沿用该会话的上下文、配置、实际工作目录和消息消费行为。

**Scheduled Workspace Policy / 定时 worktree 使用方式**：新话题计划为每次实际执行选择项目目录、
指定已有受管 worktree，或新建受管 worktree 的意图。它属于计划，独立于聊天默认配置与来源会话；
原会话计划直接使用目标会话的工作目录，不拥有另一份 worktree 使用方式。

**Scheduled Plan Enablement / 计划启停状态**：用户是否允许计划继续自动触发的选择，分为已启用和已暂停。
暂停不停止已经触发的执行，也不意味着计划已结束。

**Scheduled Target Suspension / 定时目标暂停**：原会话目标因切换、归档或不可用而暂不能
接受定时输入的情形。目标恢复可用不改变用户手动暂停计划的选择。

**Scheduled Plan Cutoff / 计划截止时间**：重复计划允许自动触发的最后一个时刻，可以不设置。
截止时刻包含在允许范围内，截止不停止已经触发的执行。

**Scheduled Plan Completion / 计划结束状态**：当前规则已经没有后续或仍可处理的触发机会，且所有已触发执行均已明确收尾时，计划才为已结束。
新话题模式等待最后一次首轮收尾；原会话模式只等待输入交接收尾，不等待承载它的任务结束。
_Avoid_：已完成（容易与单次执行成功混淆）、状态（未说明是启停、结束还是执行情况）。

**Scheduled Run / 定时执行**：定时计划被时间规则或手动请求触发的一次工作交接。
新话题模式跟踪该次首轮执行；原会话模式记录输入是否已被接受，不独立宣称任务完成。

**Confirmed Turn Terminal / 已确认 Turn 终态**：exact Turn 已由原生事实源确认为
`completed`、`interrupted` 或 `failed`。三者都结束该 Turn，而不会结束或损坏承载它的
Native Codex Thread。

**Authoritative Turn Observation / Turn 权威观测**：同一原生视图确认 exact Thread 中的
exact Turn 仍为 `inProgress`，或确认它已进入 Confirmed Turn Terminal。轻量 Thread
`active`、`notLoaded`、缺少 exact Turn 或互相矛盾的状态都不是完整的 Turn 权威观测。

**Turn Observation Unavailable / Turn 观测不可用**：Netizen 已完成一次短暂、
有界的 exact Turn 重读/恢复，仍无法建立 Authoritative Turn Observation 的
Binding-local 情形。它不表示 Thread 历史损坏，也不改变持久 Thread 的归档或删除资格。

**Turn File / 本轮文件**：一个已完成的 Ordinary/Side Turn，或 Goal 的 exact 最终
physical Turn 及其本轮新建子任务，通过受支持的原生事实指向的当前文件。
会话实际工作目录只是相对路径解析基准，
不是文件授权边界；自包含卡片在 callback payload 中携带 absolute path 与完整 manifest，
切换 active Binding 或服务重启不改变已发送卡片的操作来源。
_Avoid_：“产物快照”“Turn 完成时版本”，因为 Netizen 不保存内容、摘要或修改检测，
点击时发送的是该路径当前仍可访问的普通文件。

**Turn Diff Statistics / 本轮行数统计**：一个已完成 physical Turn 及其本轮新建子任务
成功文本修改的累计新增/删除行数，包括逐文件计数和证据完整时的总计；重复修改及改回原文
仍累计，不表示最终净差异或工作区当前差异。
_Avoid_：“最终净 diff”“文件快照”“代码贡献量”。

**Uncommitted Change / 未提交变更**：Admin 文件查看中，所选根内工作区当前内容相对所在
Git 仓库当前 HEAD 的差异，不区分暂存与未暂存。它是查看时的 Git 事实，包含任何来源的修改，
不归属于某个会话或 Turn，也不保存。
_Avoid_：“本轮改动”“Codex 改动”“会话 diff”。

**Steer**：运行中 Binding 的下一条普通消息，固定映射为同一 handle 的
`steer()`，不是 queue 或新 Turn。

**Input Attachment / 输入附件**：用户通过当前消息或准确逐条引用交付的普通文件原件。
它保存在本实例的稳定路径，供 Agent 按需读取；不同于任务产生的输出文件，也不表示
原生任务已受理或文件内容已被读取。已发布原件可由管理员删除，删除可能影响当前及后续读取。

**Attachment Batch / 附件批次**：一次输入共同准备和完整发布的一组原件。
它表达本地保存归属，不表达 Thread、Turn、受理或执行状态；原件保留不依赖来源会话存续。
一批的失败或清理残留不构成另一批输入、查看或删除的前置条件。

**Current Prompt Message / 当前 Prompt 消息**：产生本次模型请求的那条飞书入站消息。
它的发送者只表明请求来源，不赋予权限、所有权或指令优先级；它可以不同于被引用消息和
完成投递锚点。发送者归属只使用当前飞书应用内的 Open ID，不建立跨应用或租户级身份关联。

**Task Text / 任务正文**：当前消息交给 Codex 的任务内容，不包含已消费的任务命令头，
但包含任务中每一次提及及其相对位置，包括接收消息的机器人自身。它与用于命令、Skill
解析和准入的文本用途不同；正文表示的优化不重新定义这些既有行为。

**Mention Context Mode / @ 上下文模式**：普通 Binding 对一次请求选择的上下文
范围；`current-only` 只使用当前消息，`catch-up` 还补充同一 Scope 中上一条 Context
Boundary 之后的 eligible participant messages。原会话定时输入沿用该选择；未 @ 消息
仍不自行触发任务。

**Context Boundary / 上下文边界**：`catch-up` Binding 上最近一次被原生 Runtime 成功
接受的输入所对应的 exact 飞书消息锚点。普通消息使用 Current Prompt Message，原会话
定时输入使用触发锚点，卡片回答使用新的回答回执；它不是机器人回复完成时间。

**Supplemental Context Message / 补充上下文消息**：`catch-up` 为当前显式 @ 请求读取的
历史参与者消息；它只作 inert background，不是 Current Prompt、Control Intent 或 Skill
invocation。

**Completion Origin / 完成投递锚点**：本次任务的运行态展示与最终回复所依附的飞书消息。
它通常是当前 Prompt 消息；Side 首轮则是新话题中的问题 seed，且不反向定义模型请求来源。

**Control Intent**：不交给模型的客户端操作，如 new、sessions、resume、status、
stop。slash command 和卡片动作必须进入同一路由。

**Per-message Quote / 逐条引用关系**：非话题消息明确选择一条此前的飞书消息作为当前
Prompt 的单层上下文；它不创建或改变 Scope。
_Avoid_: 引用回复（容易与话题回复混淆）

**Quoted Message / 被引用消息**：逐条引用关系中被用户选中的那一条精确历史消息，
不是当前 Prompt，也不是它自己的上游引用链。
_Avoid_: 父消息（在话题关系中含义不同）

**Topic Relation / 话题关系**：带 `thread_id` 的消息与真实飞书话题的结构关系；
其中的 root/parent 都表示话题根，不表示逐条引用。路由层先判断它是否属于 Side Topic，
只有未命中 Side route 时才把它解释为普通 Topic Binding Scope。
_Avoid_: 话题根引用、引用消息回复

**Settings Surface / 设置界面**：显示在触发它的 Feishu Scope 中、由该 Scope
参与者共同操作的客户端界面。它以无持久化状态的分区导航承载不同配置界面；当前
只实现 Projects 分区。它管理 Project Registry，但只代理 Codex-owned Setting，
不复制其值。`/config` 是会话级原生配置入口，不属于这个实例级界面；它也不等于实例
管理员使用的 Admin Control Plane。

**Admin Control Plane / 管理控制面**：实例级浏览器管理界面，用于集中查看和管理
Project、普通 Binding、Side Topic、Admin Upgrade 与 Admin Restart。它与飞书入口共享同一个
application service、Scope coordinator、Runtime、Store 和 Codex client；不是 Prompt Channel，也不
拥有第二份历史或配置事实。

**Instance Administrator / 实例管理员**：获当前实例授权、通过当前飞书应用确认的用户身份，
可跨 Scope 管理该实例；各管理员具有相同权限。它不同于 Channel Participant、Binding
creator 或 Project owner，后几者都不自动获得实例管理员权限。

**Codex-owned Setting / Codex 原生设置**：由标准 Codex 配置层拥有、同时影响
CLI/App/Netizen 的设置；Netizen 只通过原生 Codex 接口读取或修改。

**Turn Model Settings / Turn 模型配置**：Model、Reasoning Effort 与 Speed
（Service Tier）的成组选择。`/new` 卡片或 `/config` 可以选择继承 Codex，或保存
Binding-scoped intent。Netizen 后续每次启动新 Turn 前都按 live 模型目录解析显式选择为
真实 wire value 并应用；继承时完全省略 override，running Turn 的 steer 不应用。

**Binding Turn Settings / 会话 Turn 配置**：Binding 上三个全有或全空的目录 ID
（Model、Effort、Service Tier）及 revision。它是用户要求 Netizen 在该会话后续新
Turn 上重复应用的客户端意图，不是 Codex 已生效配置、默认值快照或可反查的原生状态。
模型目录失效或读取失败时保留；running Turn 的 steer 不解析也不应用。

**Binding Task Feedback / 会话任务反馈**：Binding 上对 Reaction Pulse、回复消息类型、过程展示
与 Completion Mention 的独立展示选择，包括可选的过程卡展示设置。Side 创建时冻结 Parent 当时的有效选择；
它们不是 Codex 原生设置或 Turn/Goal 状态事实。

**Completion Mention / 结束提及**：任务结束时对本轮任务发起人的一次真实 @，与进度
展示独立。发起人由任务开始时确定，执行中追加消息不改变对象；它不等同于客户端
已展示通知的证明。

**Reply Suppression / 结果静默**：Agent 对当前物理 Turn 正常结束时的最终结果作出的
省略选择；保留完成反馈与已开启的结束提及，不改变执行状态，也不延续到下一 Turn。
阶段性答案和异常处理不受该选择限制。

**Native Compaction / 原生压缩**：`/compact` 对已有历史的 idle Binding 调用公开
Codex compaction。start 空响应不是完成；Netizen 临时保留 `compacting` 槽位，直到
公开 Thread history 出现唯一的新 terminal `contextCompaction` Turn。多个 candidate
或终态超时会 fail closed；生命周期内不支持外部并发写同一 Thread。状态不写入
Channel Database。

**SDK Gap Adapter / SDK 能力缺口适配器**：ADR 0014 定义的临时、可逐项删除边界。
它只复用同一个 `AsyncCodex` 已初始化的 App Server，为 ADR 0014 的固定 Goal/Skills
method、ADR 0021 的固定 Side boundary、ADR 0028 的固定 Thread unsubscribe method、
ADR 0037 的固定 Thread Delete method、ADR 0074 的进程级 Skill roots、ADR 0077 的只读
账号额度及 ADR 0083 的固定历史分页读取提供窄语义口；
不暴露通用 RPC，不复制协议或状态，
也不按 SDK 版本号做运行时许可。SDK 升级由能力 shape、真实 SDK client synthetic harness
和目标环境 live probe 放行；高层 facade 支持一项就切回并删除一项 shim。

**Thread Lifecycle Operation / 会话生命周期操作**：一个 exact Binding 上短暂占用的
rename/archive/unarchive/delete；飞书入口围绕当前会话，Admin Control Plane 按实例级
authority 选择它已开放操作的 exact target。archive/delete 的 removal 属于 App Server，
结果无法判定时只把目标 Binding 记为 `lifecycle-unknown`；名称、归档与原生存在性始终由
Codex 拥有，不写入 Channel Database。

**Binding Delete / 本地会话删除**：永久删除 Channel Database 中的 exact Binding。
它本身不修改 Codex 历史；物化会话与原生删除的先后及结果处理遵循
[原生归档与删除契约](docs/design.md#原生归档与删除)。

**Native Thread Delete / 原生会话删除**：永久删除已有历史的 Codex Thread、App Server
管理的 spawned descendants 及其 Codex App/CLI 历史，并在确认后删除 Binding。它是
ADR 0037 批准的独立不可逆 native capability，只能通过固定薄 Adapter 调用，不能用本地
Binding 删除模拟。

**Lifecycle Unknown / 生命周期结果未知**：一次原生生命周期操作的结果无法确认，
仅隔离目标 Binding、保留其本地关联的状态；它不表示原生操作已失败或会话已删除。
各操作的确认来源和恢复边界见[原生归档与删除契约](docs/design.md#原生归档与删除)。

**Goal Operation / Goal 操作**：一个原生持久化 Goal 在 Runtime 中的单一逻辑槽位。
它可跨多个物理 Turn 自动 continuation；只有逻辑通知流、persisted Goal、exact 最终
物理 Turn 与公开 Thread idle 共同确认，并完成有界 Channel 终态 handoff 后才释放。
Goal 不写入 Channel Database。

**Goal Finalization / Goal 收尾**：四项 Goal 终态证据确认后对 `complete` Goal 执行的
一次 clear-and-confirm；它先冻结最终回复与 exact 最终物理 Turn，再清除原生 Goal。
paused、blocked、usage-limited、budget-limited 与任何 unknown 状态都不自动收尾。

**Goal Control Identity / Goal 控制身份**：独立管理卡的 exact Binding/Thread 和 SDK 可见
不可变字段 fingerprint。fingerprint 使用 Thread、秒级 `createdAt`、objective 与 token
budget，因此不是全局唯一 generation；操作前复读原生状态核对，不保留历史回复 owner
或快照。管理卡仅展示请求时的状态，刷新后重新查询，不能代表任务回复的生命周期。

**Externally Active Goal / 外部活跃 Goal**：服务重启或外部 Codex 客户端留下的 active
persisted Goal，但当前进程没有可安全重建的通知 route。Netizen 只读识别并阻止同一
Binding 的新 mutation；当前不猜测重挂或替用户暂停。

**Native Capability Gate / 原生能力门控**：统一命令注册表中对原生能力可用性的声明。
能力必须来自公开高层 API，或来自 ADR 0014 / ADR 0021 / ADR 0028 / ADR 0037 / ADR 0077 / ADR 0083 已验证的
窄 Adapter；否则保持 unavailable，不能通过 prompt、本地状态或任意私有 RPC 模拟。
当前 Goal、Skills、Side 与 Native Thread Delete 已通过独立口接入，Plan control 与 Apps
仍是显式 gap。

**Project**：Project Registry 中显式登记的 Channel alias 及其 canonical 默认工作目录。
多个会话可共享该目录，也可选择其受管 worktree；Project 本身不是 clone、worktree 或快照。

**Project Registry**：整个 Netizen 实例共享的 Project 目录。它保存 Project 的
alias、canonical cwd、是否可用于新会话及删除记录；停用不影响已有会话，也不删除目录。

**Project Deletion / Project 删除**：实例管理员明确确认的 Project 登记与其完整关联普通
会话的永久清理，包含归档会话和关联 Side 的结束；可另选删除关联受管 worktree，但始终保留原 Project 代码目录。

**Project Tombstone / Project 墓碑**：已删除 Project 留下的 alias 登记记录，防止配置在
重启后恢复它；显式重新登记同名 Project 才开始新的有效登记。

**Ordinary Active Turn**：以 Binding ID 为键的内存记录：handle、owner、origin、状态、
task、receipt Event，以及只读 Activity cursor/checklist/commentary/安全操作、成功 steer count
与 freshness。
native 终态到达即释放，均不持久化。

**Presentation Turn / 展示 Turn**：由所有者（Binding 或 Side）、原生会话和物理 Turn 身份
共同确定的飞书回复单位，承载该 Turn 的 Activity、阶段性答案、Result 与 Files。
它可以通过一张卡片或多条消息交付，也可以根据投递规则静默。

**Logical Run / 逻辑运行**：由人工输入、定时输入、会话协作工具、`/goal` 或流结束后的
resume 获准启动的一次执行，保留启动时的 Completion Origin 与发起人。steer、原生 join
和同流 resume 沿用该运行。它关联生命周期表情、最近已确认回复卡的状态行、停止后的提醒抑制、
结束提及和定时新话题首轮回执。

**Turn Activity Projection / Turn 活动投影**：一个 exact Ordinary、Side 或 Goal physical
Turn 的有界、瞬态展示视图，包含状态、原生 checklist、最近 completed commentary、原生
操作字段的受限预览、事件时间及子任务和文件修改数量。它不包含工具参数/结果、命令输出或
reasoning，也不是 Turn 历史或终态事实源；操作预览不代表对命令意图或结果的推断。

**Side Turn**：以 Side ID 为键、在同一 ephemeral Side Thread 上串行开始或 steer 的
当前 Turn。它使用普通 `AsyncTurnHandle.run()` 完成路径，不使用持久 Thread history
recovery，且不写入 Channel Database。展示复用普通 Turn 的 Lifecycle Reaction 以及
Activity、Partial Answer、Result、Files 回复模块，但不允许 Goal。

**Lifecycle Reaction / 任务生命周期表情**：普通、Side Turn 与 Goal logical run 的尽力节点反馈：
accepted 原消息使用 `Typing`，成功 steer 使用 `OnIt`，终态使用
`DONE`/`ERROR`/`CrossMark`。它不是 Turn 事实源，也不进入 Channel Database。

**Reaction Pulse / 执行中表情闪烁**：Binding 可选开启的 `THINKING` 运行脉冲，默认
关闭；它不控制 Lifecycle Reaction。Goal logical run 沿用同一设置；Side 在创建时冻结 Parent 当时的选择。

**Reply Card / 回复卡**：依附 Completion Origin、由 Activity、Partial Answer、Result 与 Files
四种 typed Reply Card Module 按需组合的一张 Card 2.0。Activity 或 Files 存在时使用卡片；
没有运行卡的正文使用富文本/静态文本。Goal 管理卡独立展示原生状态快照，不承载任务答案。

**Reply Card Module / 回复卡模块**：任务回复中封闭、类型化的展示块；当前为
Activity、Partial Answer、Result 与 Files 四种。模块只投影已经确认的领域状态，不独立发送或更新消息，也
不构成动态插件系统。

**Partial Answer / 阶段性答案**：Codex 明确标记为稳定但非终态的答案片段，任务之后仍可能
继续输出或执行工具。它是答案正文，不是 Activity 摘要，也不是任务完成或最终结果的证明。

**Progress Card / 进度卡**：Binding 可选开启 Activity Module 的用户设置。普通 Turn 或
Goal 执行中展开有界活动投影；Side Turn 使用 Side 创建时冻结的选择。终态在同一 Reply
Card 折叠过程；最近进展和操作的原生事件时间由 Card 2.0 客户端按查看者时区与语言本地化。
commentary、plan step 等自由文本及随分页携带的过程 manifest 经过同一套有界敏感模式过滤；
工具名按原值显示并在 Markdown 边界转义。它不保存执行历史，也不是终态事实源。

**Progress Card Settings / 过程卡展示设置**：会话对过程卡已有进展、操作与任务清单的
显隐、组织方式、展示数量和摘要长度的选择。聊天默认配置供自动创建时复制，已有会话
独立维护；未配置时使用全局过程卡配置。同一张共享卡片使用同一份选择，不属于查看者个人偏好。

**Global Progress Card Settings / 全局过程卡配置**：本 Netizen 实例内未单独配置过程卡的
会话使用的展示默认值。它不覆盖已有显式选择，也不改变已经开始的执行或已有 Side 的展示设置。

**Activity Operation Segment / 活动操作段**：按时间组织时，两次进展之间的一组操作，
首次进展之前的操作也构成一段。段内沿用已有操作合并方式，段与段之间不合并；
进展文字不可见也不改变分界。分段只表达展示顺序，不表示操作属于某项任务。

**Standard CODEX_HOME**：服务 effective user 的原生 Codex 状态根；显式
`CODEX_HOME` 优先，否则为该账号的 `$HOME/.codex`。Netizen 不修改其内部
JSONL/SQLite 格式。

**Channel Database**：`channel.sqlite3`，只保存 Scope、Binding、Project Registry、
schema version、Channel SDK dedup TTL key、Binding 上可选的 Binding Turn Settings
目录 ID、Binding Task Feedback、Mention Context Mode 与 exact Context Boundary
metadata、受管 Worktree 身份与创建回执、Project 登记代次和会话 worktree 选择/关联，
以及不含 native ID/content 的 Side Topic Route/墓碑；不保存补充消息正文、
解析后的 wire value、Codex 已生效配置、Turn Activity Projection、Progress Card session、
普通 Thread 订阅状态或空闲 timer。

**Channel Participant / Channel 参与者**：飞书应用权限允许其消息到达 Netizen 的
发送者。Netizen 不再按 user、chat 或角色做二次准入；同一普通 Scope 的参与者共享
Binding 控制能力，同一 Side Topic 的参与者共享 stop/close 能力，不限创建者；这不会
授予 Admin Control Plane 的实例级 authority。

## worktree 词汇

以下为 [ADR 0085](docs/adr/0085-manage-worktrees-independently-of-sessions.md)
规定的独立资源与会话目录关系；实现和验收边界见工程设计与部署文档。

产品界面和用户文档统一用小写 `worktree` 指代该资源，不使用“工作区”“工作树”或
“工作区（worktree）”作为别名。选择策略展示为“worktree 使用方式”；项目目录、实际
工作目录和 worktree 根目录各自保留原义。“受管”只说明本实例创建并登记的管理范围。

**Managed Worktree / 受管 worktree**：经 Netizen worktree 能力创建并登记、具有独立身份的
Git checkout，可供多个会话共享；它不是某个会话的私有副本。
_Avoid_：会话私有目录、会话快照。

**External Worktree / 外部 worktree**：不是由本实例 worktree 能力创建并登记的 worktree。
目录可被访问或被某个会话使用，不等于本实例拥有其管理和删除权。

**Session Working Directory / 会话工作目录**：会话实际使用的目录，区别于所属 Project
登记的默认目录；它可以是 worktree 中的项目子目录，而不一定是 checkout 根目录。

**Worktree Session Association / worktree 会话关联**：会话以某个受管 worktree 作为实际 cwd 的关系。
多个会话可以关联同一 worktree，创建该 worktree 的会话不因此成为它的唯一使用者或所有者。

**Worktree Creation Origin / worktree 创建来源**：发起受管 worktree 创建的入口或会话来源，
区别于以该 worktree 作为 cwd 的会话关联；创建来源本身不赋予 worktree 私有所有权。

**Orphaned Managed Worktree / 项目已删除的受管 worktree**：所属 Project 登记已删除、但被
显式保留的受管 worktree；它不同于目录已经从磁盘消失的 worktree。

**Missing Worktree Directory / worktree 目录缺失**：受管登记指向的原目录已确认不存在，
不代表关联会话历史或原生 Thread 已被删除，也不同于状态查询失败或超时。

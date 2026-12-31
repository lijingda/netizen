# 参与 Netizen 开发

感谢你帮助改进 Netizen。产品介绍与首次使用见 [README](../README.md)，完整命令与使用
行为见[用户手册](../skills/netizen-user-guide/references/user-guide.md)。修改代码前阅读
[工程概览](design.md#工程概览)，再按 [AGENTS.md](../AGENTS.md) 直接进入相关契约和 ADR；
精确术语见 [CONTEXT.md](../CONTEXT.md)。

## 准备开发环境

源码开发需要 Python 3.11-3.15 和 `venv`。CI 使用标准 CPython 构建，未单独覆盖
free-threaded 变体。macOS 与 Linux 都可以运行源码、本地门禁及相同的安装/服务命令；
正式服务分别使用 macOS LaunchAgent 与 Linux systemd user manager。生产实现只有
Python 包，不存在 Node.js/TypeScript 运行时、前端构建或 fallback。

在仓库根目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install 'setuptools==80.9.0'
.venv/bin/python -m pip install -c requirements.lock -e .
.venv/bin/python -m pip install -c requirements.lock -r requirements-dev.lock
node --version
make check
```

内置 Skill 根的目录布局变更后，请重新执行上面的 `pip install -c requirements.lock -e .`。旧 editable 安装仍指向旧布局，实时检查会失败。

`requirements-dev.lock` 精确固定门禁使用的 ruff 与 mypy；它们只用于开发和 CI，不是运行
依赖，也不进入发行包。

Admin JavaScript 行为测试使用 Node.js 22，请在完整开发门禁前确认版本。Node.js 仅用于
开发与 CI 测试，不是 Python 包生产运行的前置依赖。本地缺少 Node.js 时该项
测试会明确跳过；此时 `make check` 通过不代表 JavaScript 测试已完成。CI 安装 Node.js
并强制执行该项测试。

在本机运行 `make check-browser` 可用真实无头浏览器检查 Admin。需要 Node.js 22 和已安装的
Chrome 或 Chromium。测试从 PATH 和 macOS 标准 Chrome 应用目录查找浏览器，也可通过
`NETIZEN_TEST_BROWSER` 指定可执行文件的绝对路径。Linux 开发机实测约 16 秒、浏览器峰值内存约 1 GB，普通
`make check` 默认跳过它。面向 main 的 PR 和每次 main push 都在 Linux CI 执行此项检查。
测试以桌面和手机尺寸逐页打开管理页及匿名登录页，检查脚本、CSP、请求错误和手机页面横向溢出，
并打开对话中的图片与文件链接以及 Project 文件预览。Safari、Firefox、真实飞书登录以及
溢出以外的视觉布局仍需单独验收。

`make check` 先执行 `make lint`（ruff：语法、pyflakes、无效表达式、异常链、未持有引用的 asyncio 任务和失效的 noqa）和
`make typecheck`（mypy），再执行 `make test`（含 wheel／sdist 构建与隔离资源加载）、Python 编译检查、
依赖一致性检查与 SDK synthetic probes。全量测试按 unittest 的 TestCase 类并行运行，默认进程数为
可用 CPU 数，可用 `make test JOBS=4` 指定进程数。打包测试要求开发环境安装上述固定构建后端；也可
用 `NETIZEN_TEST_BUILD_PYTHON=/absolute/path/to/builder/python make check` 指定已准备好的
独立构建 Python。测试不自动下载构建依赖，不静默跳过打包门禁。它
不创建真实 Codex Thread，也不要求 Codex 登录。SDK 合同测试主要使用 fake App Server；
内置 Skill discovery 另启动真实 bundled App Server 做只读发现；这不能证明普通
start/resume、Side/fork 或子 agent 的模型执行加载，相关 live 验收见
[多实例与内置 Skills](deployment.md#多实例与内置-skills-验收)。

修改 Runtime、SDK adapter、原生会话生命周期、定时任务或 Worktree 代码时，在仓库根目录
另行运行 `make check-native`。它使用随包 App Server 和本机回环 mock provider，
无需 Codex 账号或飞书；Linux 开发机实测约 3 分钟，耗时随机器而异。命令会打印临时证据目录，
也可用 `make check-native NATIVE_EVIDENCE_DIR=/path/to/new-directory` 指定新目录或空目录。
Code mode 的 V8 运行时会预留大量虚拟地址空间，请勿用 `ulimit -v` 或 `prlimit --as` 限制它，
如需限制内存，可在 Linux 上使用 cgroup，例如 `systemd-run --user --scope -p MemoryMax=4G make check-native`。
面向 main 的 PR、main push 和手动触发均在 Linux 运行这组回归。Linux 的 `make check`
覆盖 CPython 3.11–3.15，wheel 和 sdist 的隔离安装覆盖 3.11 和 3.15。main push 和手动触发
另使用一台 macOS arm64 运行机，在 CPython 3.14 上依次执行 `make check`、原生隔离回归和
wheel／sdist 隔离安装。

### 实现导航

代码按职责归属组织，目录拆分不新增运行实例或状态所有者：

| 位置 | 职责 |
| --- | --- |
| `netizen_cli/main.py` | ServiceCore 装配并负责共享管理服务、Scheduler、Runtime、SDK 和 Store 的生命周期；管理服务注入各入口适配器。 |
| `netizen_cli/channel_app.py`、`netizen_cli/channel/` | ChannelApplication 负责准入、Runtime 提交和完成事件编排，并装配、关闭同一表情控制器和回复卡片呈现器；展示会话留在各自对象内。它由 `channel/` 中的单向分层组成（顺序见 `channel_app.py` 模块说明），下层不得调用上层，由类型检查保证；斜杠命令与卡片动作各按名称分发到独立处理函数。 |
| `netizen_cli/channel/input_preparation.py` | MessageInputPreparer 负责当前消息与引用的读取、校验和图片准备，返回 typed PreparedInput；ChannelApplication 捕获 admission 并提交。 |
| `netizen_cli/message_content.py`、`netizen_cli/message_preparation.py`、`netizen_cli/card_content.py` | 分别负责共享消息内容投影、公共 SDK 原始卡片准备，以及有界的卡片组件正文提取。卡片提取结果独立于来源消息，由当前、引用和转发子项复用；控制意图仍由 Channel 入口判定。 |
| `netizen_cli/cards/` | `controls.py` 负责管理卡片和表单，`reply.py` 负责回复、Activity、Files，`callbacks.py` 集中共享回调协议及基础组件；包入口显式导出公共接口。 |
| `netizen_cli/admin/` | `web.py` 集中路由、认证、一次性授权与请求任务生命周期；`queries.py` 负责查询和分页游标，`presentation.py` 负责响应转换。 |
| `skills/netizen-bulk-sessions/scripts/bulk_sessions.py` | 仅使用标准库，通过当前实例的受限 Admin 登录查询普通会话、生成和执行清单。 |
| `netizen_cli/config_file.py`、`netizen_cli/chat_access.py` | 前者统一既有 YAML 的原子写入和配置服务快照发布；后者共享群聊与会话权限规则的精确 chat ID 校验和映射解析。 |
| `netizen_cli/management/` | 各管理入口共用的应用边界，包括 `updates.py` 中的安装信息与本实例重启编排。 |
| `netizen_cli/schedules/` | 当前计划、时间规则、最小交接记录、唯一调度器和单工具 MCP 入口；复用同一个 BindingStore writer 与普通 Runtime。 |
| `netizen_cli/deployment/` | 有界 Admin 重启记录、维护锁与独立重启 job。 |
| `netizen_cli/runtime/` | `contracts.py` 定义共享运行态契约，`admission.py` 和 `turn_start.py` 负责普通会话准入与启动，`limits.py` 集中定义超时与预算。后端实现分别位于 `codex/` 和 `agy/`。 |
| `netizen_cli/runtime/codex/` | `runtime.py` 装配 CodexRuntime，独占任务、Goal、Side、订阅和锁。`contracts.py` 定义 Codex 专用结果和回调，`state.py` 集中管理各层共享的可变状态。 |
| `netizen_cli/ordinary_sessions.py`、`netizen_cli/file_evidence.py`、`netizen_cli/prompt_inputs.py` | `ordinary_sessions.py` 定义普通会话端口及其中立类型，后两者分别定义文件证据和提示输入的中立类型。 |

程序分发与实例数据由 [ADR 0076](adr/0076-separate-cli-installations-from-instance-data.md)
分开：`netizen_cli/cli.py` 提供命令，`cli_services.py` 控制精确系统服务，
`cli_data.py` 负责显式初始化、启动校验和迁移，`cli_packages.py` 限定包维护方式，
`cli_update.py` 与包替换范围外的临时协调器负责环境级更新。程序及依赖由用户 Python
包管理器维护；不会为每实例生成 release 或 venv，也不增加常驻总控服务。

### 静态检查与类型债务

ruff 只检查正确性，不约束格式与风格。mypy 检查整个 `netizen_cli` 包，新模块默认全量检查。
`pyproject.toml` 末尾的类型债务清单按模块列出仍被豁免的具体错误码；修复后从清单删除该
错误码或模块，不为新代码向清单添加模块或错误码。`make typecheck` 还会移除清单抑制后复查每个模块和错误码，发现失效条目就报错。行内 `type: ignore` 必须写明错误码和原因。

`CodexRuntime`（`netizen_cli/runtime/codex/`）与 `ChannelApplication`（`netizen_cli/channel/`）由单向
分层的类链组成，各层顺序记录在 `runtime/codex/runtime.py` 与 `channel_app.py` 的模块说明中。层内
方法只能调用本层和下层；调用上层方法会成为 mypy 的 `attr-defined` 错误。新增方法时放入
它实际依赖的最低一层；跨生命周期共享的守卫与状态放在最底层，声明一次并由门面类的
`__init__` 初始化。仅本生命周期及上层使用的状态，在实际使用它的最低所属层声明和
初始化；门面类按层次顺序调用各层的小型显式初始化方法。因此分层模块不得进入
`attr-defined` 债务清单。

### 局部回归与共享测试支持

不同 TestCase 类可能同时运行，测试之间不得共享固定端口、固定路径或其他全机状态。
局部回归使用与完整门禁相同的 discovery 根目录，通过文件名和用例名筛选：

```bash
.venv/bin/python -B -m unittest discover -s tests -p 'test_schedule_scope_matrix.py'
.venv/bin/python -B -m unittest discover -s tests -p 'test_channel_app.py' -k quote
```

`-p` 选择测试文件，`-k` 进一步匹配用例名称；确认输出中的执行数量，避免筛选出零项。
仓库尚有历史顶层测试导入，不将 `python -m unittest tests.<module>` 作为统一入口。
局部回归用于快速验证受影响行为，提交前仍运行 `make check`。

共享的 Channel 消息/Runtime fake、结果构造和场景装配归属 `tests/support/`，
支持模块不反向导入 `test_*.py`。带资源的 fixture 通过 `async with` 或
`IsolatedAsyncioTestCase.enterAsyncContext()` 交给调用者管理生命周期；测试之间不手工
调用其他 TestCase 的 `asyncSetUp/asyncTearDown`。特定场景的故障注入和断言留在对应测试，
已有支持代码按实际复用需要逐步迁入，不为单个用例建立通用框架。

### 真实模型评测

修改运行环境提示、输入包装、内置 Skill 描述或工具文案前，先用真实模型评测。
评测使用自己的原生账号并消耗额度。以下命令在仓库根目录、已激活的开发环境中执行。
结果写入 `--out` 指定的 JSON 文件，包含输入、回答和调用记录，保存在仓库外。

```bash
python scripts/evals/eval_codex.py --root . --out /tmp/new.json --model gpt-6.2-sol --effort low --group mention
python scripts/evals/eval_agy.py --out /tmp/agy.json --group image
python scripts/evals/eval_items.py --out /tmp/items.json --model gpt-6.2-sol --effort low --skills skills --phrase b weak_record
python scripts/evals/summarize.py /tmp/old.json /tmp/new.json
```

三个评测脚本都可用 `--list` 查看分组和场景。用 `--group` 选组或直接写场景名，
`--repeats` 指定每个场景的次数，`--jobs` 限制并发。agy 默认使用原生模型和思考强度。
Codex 需已用文件方式登录，评测使用临时配置，禁止命令联网和提权。两端都用离线
`lark-cli`。agy 以 turbo 模式运行，临时 HOME 链接原有的 `~/.gemini`，仍会使用其中的
设置，命令没有沙箱，请用独立测试账号。评测不覆盖飞书投递和展示。

先写定验收标准，再用同一套脚本和场景分别指定新旧源码目录（`--root` 默认当前仓库）。
例如把第一条命令的 `--root` 换成旧目录、`--out` 换成 `/tmp/old.json`，再对比两份结果。
事项评测需要飞书输入包装时，`--skills` 也指向对应目录下的 `skills`。记录模型和思考强度，
除了通过率，还要逐条看工具调用、参数和结果。配额、限流或容量错误不计成败，补跑后再比较。

跑 3 至 5 次可能看不出问题，跑 20 次才会暴露。明文禁止一种误用有时反会诱发它，
要保留未加这句话的对照。调优和验收使用不同问法。事项的 `a`、`b` 两套问法都已用过，
下一轮调优需要另准备一套未用过的验收问法。

### 修改数据库结构与持久化语义

Channel 数据库从 schema v14 起维护前向迁移；每次实际服务启动都检查并按需执行，
业务 Runtime 仍只接受当前完整结构。仅 setup 初始化新库，已有实例缺库必须报错。
结构或已保存数据的解释发生变化时，在同一改动中递增 schema，并提供从前一版本出发
的明确迁移；应用版本变化但数据契约未变时不新增迁移。当前 v14 是基线，不补建早期
试验版路径。冻结迁移规则见 [ADR 0075](adr/0075-migrate-channel-databases-during-installation.md)，
当前启动与失败边界由 [ADR 0076](adr/0076-separate-cli-installations-from-instance-data.md) 修订。

迁移使用稳定的 SQL／转换逻辑和对应版本校验，不调用以后会变化的当前建表函数，
不自行 commit、不使用会隐式结束事务的执行方式，也不包含网络、文件等外部副作用。
已发布步骤保持不变，后续修正以新步骤表达。新增版本同时保留独立的旧库夹具；夹具
应包含关联数据、非默认设置及相关墓碑，不能通过当前建表逻辑再改版本号冒充历史库。
每个 schema 版本只有一个冻结校验器：v14 基线单独提供，后续版本由进入该版本的
迁移登记 `validate_target`，同时用于该版本作为升级源时的校验，不重复登记 source 校验器。

测试验证最早受支持版本到当前版本的完整路径、相邻版本、重复运行、迁移后与新库的
结构／约束等价性，以及步骤中途失败后数据和版本一同回滚。补测 startup lifetime lock、
初始化证据、新库与丢库区分、迁移前备份、事务提交前中断，以及提交后服务启动失败。
提交前失败回滚事务；提交后保留新库，不能按 ready 是否出现自动还原旧快照。
执行 `make check`，并按[数据库迁移与中断恢复验收](deployment.md#数据库迁移与中断恢复验收)
记录受影响平台的隔离实机结果；没有运行的项目明确标为未验证。

## 本地运行

启动 Netizen、执行真实 Turn 或运行 live probe 前，先确认运行账号的 Codex 登录有效。
登录可以由 Codex CLI 或 Codex App 建立；已安装 CLI 时可独立验证：

```bash
codex login status
codex exec --skip-git-repo-check "Reply exactly: CLI-AUTH"
```

受管安装不要求全局 CLI；固定 bundled runtime 的登录门禁见
[部署前置条件](deployment.md#前置门禁)。上述 `codex exec` 是真实执行，与无需登录的
本地代码门禁不同。

开发安装也是普通 `netizen-cli` Python 包；`pip install -e .` 使用当前 checkout，
不复制源码到实例，不创建独立 release。选择与真实实例不同的专用 root：

```bash
.venv/bin/python -m netizen_cli setup --root /absolute/path/netizen-dev/.netizen
.venv/bin/python -m netizen_cli start --root /absolute/path/netizen-dev/.netizen
.venv/bin/python -m netizen_cli status --root /absolute/path/netizen-dev/.netizen
```

setup 只准备配置、应用凭据、首管理员、数据库和服务绑定，不自动启动。没有 TTY 时逐次
转交飞书验证 URL 并保留同一进程，不索取 App Secret；也可用 `--admin-open-id ou_...`
指定当前应用下的首位管理员。权限、租户审批、发布、安装、可用范围及入群要求
见[前置门禁](deployment.md#前置门禁)。不要使用旧 `dev-install.sh`／`install.sh`
部署新 CLI；详见[CLI 手册](cli.md)。editable 属于开发安装，不承诺自动 update 支持。

前台调试也必须先有完整准备过的实例，并先停止其受管服务，避免同实例双启动：

```bash
.venv/bin/python -m netizen_cli stop --root /absolute/path/netizen-dev/.netizen
NETIZEN_ROOT=/absolute/path/netizen-dev/.netizen .venv/bin/python -m netizen_cli.main
```

`netizen_cli.main` 是 Runtime 入口，不是空目录初始化器；它仍要求归属标记、初始化
证据、私有配置／凭据、当前应用管理员名单及数据库，启动时在同一 lifetime lock 内检查与迁移。不要通过
手工创建 marker 或删除数据库绕过准入。前台进程不在 update 的系统服务清单保证内，
结束调试后再通过 start 启动受管服务。

配置和凭据布局见[目录](deployment.md#目录)与
[配置与管理页访问](deployment.md#配置与管理页访问)。`config.example.yaml` 只是示例；
`instance.backend` 在 setup 时固定，缺省为 Codex。
`instance.dataDir` 必须是选定 root 的 `state`。`projectRoot` 限制自动创建的空
Project，不是默认 cwd；`projects` 只引导尚未登记项，后续使用飞书／Admin 管理。
服务默认 Admin host 为 0.0.0.0，缺省端口首次实际绑定后写回，已有端口不漂移；
Admin 是必备能力，不支持 `adminWeb.enabled`。管理员通过飞书登录，名单与用户凭证
分别位于实例的 `state/admin-users.json`、`credentials/admin-user-<sha256>.json`；
用户凭证按用户独立保存、使用时读取，不在启动时加载或驻留缓存。旧聚合文件不读取或
迁移，升级后重新登录生成新文件（[ADR 0091](adr/0091-load-admin-user-credentials-on-demand.md)）。
服务重启保留新格式用户凭证，但浏览器 session 失效。安装统一开通 user 类型
`component:selector`、`offline_access`，新登录也请求这两项权限；名单展示不另申请通讯录权限。
相关边界见 [ADR 0080](adr/0080-authenticate-admins-with-feishu-identities.md)，真人和平台验收
见[部署手册](deployment.md#admin-飞书登录与管理员维护验收)，本地测试通过不代表已上线。

实例命令按 root，程序更新按调用环境；另一个 venv 的 start/restart 不自动接管已有
绑定。需要切换时先 remove 保留数据，再在新环境 start，不加 --purge。修改正在被
运行服务使用的 editable 源码也会改变磁盘程序，先停止相关服务、完成修改与检查后再
启动，不视为支持热更新。

内置 Skills 从实际安装包加载；editable 使用安装时从该 checkout 的 `skills/` 构建的资源目录，
不写全局 Codex Skills。NETIZEN_ROOT 仍作为当前实例上下文提供给工具；被用户原生
环境过滤策略移除时，内置 Lark Skill 明确失败，不猜另一实例凭据。实际模型加载和
双实例隔离见[对应验收](deployment.md#多实例与内置-skills-验收)。

维护运行环境提示时，遵守[运行环境提示边界](design.md#运行环境提示与使用指南的边界)：
提示随每条输入重复，保持在 240 个 Unicode 字符内，不搬入用户指南内容。
新增内置 Skill 时同步运行清单、wheel 构建、sdist manifest
和发布资源校验，并验证包外导入及原生发现；不修改用户全局 Skill 或配置。

## 私有运维记录

仓库不定义默认部署主机或远端账号。维护者可为当前 checkout 保存开发机路径、SSH
目标、远端账号、Admin URL 和私有发布记录：

```bash
cp LOCAL_ENVIRONMENT.example.md LOCAL_ENVIRONMENT.md
chmod 600 LOCAL_ENVIRONMENT.md
```

`LOCAL_ENVIRONMENT.md` 被 Git 忽略且不进入发行包，不得包含 raw Secret。它只是
可选运维档案，不是运行时配置；没有它时仍按本文开发并
[显式选择部署目标](deployment.md#选择部署目标)。运维前若文件存在，应读取其中的目标
约定；不要把私有坐标复制到跟踪文件或公开产物。

## 设计原则

以下原则用于设计功能和处理审查发现。它们不替代 [AGENTS.md](../AGENTS.md) 中的具体边界，二者冲突时以具体边界为准。

### 按当前状态处理

每个输出都由当前状态直接得出，例如客户端是否保留、卡片显示什么、能否接收输入。

- 把状态拆成互不依赖的维度。每个维度只读取自己的当前值，不读取其他维度的历史。
- 期望结果与最后一次确认的结果不同时才执行。结果未知视为不同。只处理最新的期望值，不排队执行中间状态。
- 不写"发生 X 时顺便做 Y"的转移处理。遇到新的时序组合时，先检查是否缺少某个状态维度，不要增加分支。

### 失败只影响当次

- 一次读取或写入失败，只影响这一次。下一次触发按当时的状态重新计算，不依赖前一次的失败。不要为失败增加重试定时器或轮询，新路径上也不要加"失败 N 次后停止"。
- 必须降级时，选能兜住问题的最小范围：一次尝试、一轮、一个会话，最后才是整个实例。提示一次，然后结束这个范围，不把异常状态带入下一轮。
- 只能执行一次的动作（发送新消息、提及、提示）只记录"已尝试"。结果未知时不重发，以免重复。
- 防止资源失控的约束可以跨次保留。

例如，卡片写入结果未知时，只把这条消息的已知内容记为未知，下一次状态变化时会重写。

### 正常路径完整，异常统一降级

- 正常路径依据已经门禁验证的原生行为，提供完整体验。所有异常走同一条有界的降级路径，例如只提示一次"未能确认送达"。
- 少见的边界情况不追求完美体验。审查持续在同一类异常中发现漏洞时，先简化规则，再考虑补丁。目标是减少特例，而不是增加特例。

### 按投入产出取舍

设计和实现都要权衡投入与收益，不为追求理想的产品体验而忽视实现和维护成本。

- 为某个场景单独增加处理之前，先说明它的依据和频率：是正常路径、常见、少见，还是只在理论上可能；再说明走统一降级路径时用户实际看到什么。只有场景在正常路径上，或统一降级会违反成文保证时，才单独处理。
- 优先复用已有的概念和路径。各类会话（普通、Side、Goal）和入口（定时、问题卡片、协作）尽量共用同一条路径，各自只提供数据和身份。新增类型、身份、状态或提示等概念时，要说明原生语义上的真实差异。审查时既看代码行数，也看概念数量。
- 投入明显超过收益时及时收手。同一类问题在审查中反复出现、改动规模不断扩大，而收益只覆盖少见场景时，先简化规则，或放弃这项改动并记录原因。例如偶发的显示残留可以接受，不为它引入新的并发状态。

### 以原生公开事实为准

- 只依据原生 Agent 公开报告的事实做判断，并用门禁固定这些事实；升级时由门禁发现变化。保留原生能力的规则见 [AGENTS.md](../AGENTS.md)。
- 比较同一公开视图的前后两次读取，避免在不同视图之间推断对应关系。
- 平台违反自身的标识或响应契约（例如不同对象返回相同 ID）属于平台缺陷，由平台修复，Netizen 不为它增加兜底分支；平台响应没有报告的事实（例如新消息实际落在哪个话题）仍按需读取核实。

### 原生已实现的交给原生

- 宿主先核验自己的状态，例如所有者门禁、能力项、Scope 与 Binding 身份、捕获版本，任何一项不满足就在写入前拒绝。
- 原生已实现的语义（忙时处理、配置是否合法、权限、会话状态）不重复判断：发出请求，按原生应答映射结果。
- 判断能否委托，看原生应答能不能证明发生了什么。委托会产生无法归属或无法撤销的效果时，才由宿主前置拒绝。见 [ADR 0112](adr/0112-delegate-native-semantics-and-defer-antigravity.md)。

### 测试不变量

- 时序相关的逻辑用探索测试枚举事件顺序和失败结果，断言不变量，不为每个场景单独写测试。再用变异检查确认这些断言确实能抓住错误。
- 行为不变的重构，先冻结当前输出的解码记录，包括读写次数，再逐步替换实现。
- 异步进度使用有界的条件等待，见 [AGENTS.md](../AGENTS.md#verification)。

### 先定阻断标准

规格先写明通用降级路径和阻断标准，再开始实现和审查。

以下情况阻断合并：
- 正常路径不正确；
- 违背降级契约：内容错投或丢失，提示缺失或重复，悬挂、泄漏或异常逃逸，约定保持不变的行为发生了变化。

以下情况不阻断：
- 已被通用规则覆盖的注入异常变体；
- 失败路径中的观感问题。

运行时改动与展示层改动分开提交。

## 提交修改与验证

提交 Issue 或 PR 时说明具体场景、当前行为与预期结果；修复问题时附可复现步骤。让改动
保持可审查的范围，按行为补足相关测试，检查最终 diff 是否包含无关改动或遗漏的约束。
产品行为变化时同步更新用户手册与相应工程契约，README 保留准确的产品摘要和入口。
新建 ADR 须同时满足难以撤销、缺少上下文会令人意外、确实经过取舍三条，规则与全部 ADR 的
状态、修订链见[ADR 索引](adr/README.md#何时写-adr)；单个功能的行为直接更新[工程设计](design.md)与用户手册。
用户手册面向使用者：优先使用界面上出现的词和日常说法，不写内部实现细节与重试预算。

升级 Codex SDK 或随附 App Server 时，先完成[SDK 升级审查](deployment.md#codex-sdk-升级审查)，
逐项检查公开 API 替代、既有兼容债务和新增能力的用户价值、接入边界与成本。将讨论取舍
维护在同一份审查报告中，作为实施依据；用 `scripts/diff_codex_sdk.py` 取得原始差异材料，
以 `scripts/run_upgrade_regression.py` 注册表维护已知回归集，并在每次升级时复核这两个
脚本是否仍适用。脚本不判断新增行为的重要性，跳过须留原因，不能替代针对性验证。
报告开头与审查结束回复都按“SDK/App Server
改动简介、改哪些、验证哪些、增加哪些”总结，并把实际结果和未验收项纳入变更说明。

PR 与 main push 统一执行 `make check`。真实账号、App Server 与飞书 live phases 只按
变更触发；完整命令、触发条件、兼容性证据和未开放能力的原因统一维护在
[部署与验收](deployment.md#代码门禁与按需实时兼容性验证)。未触及相关边界的改动无需
重复 live probe。报告所运行的检查、结果以及任何跳过项或验证缺口。

PyPI 发布由维护者显式决定，开发和本地构建不授权上传。必须验收 wheel、sdist 及其
隔离安装，不能用旧 GitHub release archive 的合格结论替代；当前发布状态见
[CLI 手册](cli.md#验证与发布状态)和[发布说明](deployment.md#发布正式-release)。

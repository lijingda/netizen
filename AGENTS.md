# Netizen engineering guardrails

Netizen is a Feishu/Lark Channel for native agents. Each instance has one long-lived
Python service, one `FeishuChannel`, one Channel database, and one backend fixed at setup.
Codex Bindings share one official `AsyncCodex` client per instance. Antigravity (`agy`) Bindings share one ACP process per instance.

The Channel SDK owns messaging. ADR 0107 permits three typed Feishu process-message
writes through the instance's pinned `lark-oapi` client. Netizen owns SDK requests,
result delivery and its resources. The selected agent owns native execution, history, tools, configuration
and permissions. Keep a single runtime per instance, with no second service,
scheduler, history model or configuration layer. See the
[responsibility boundary](docs/design.md#netizen-与原生-agent-的职责边界).

Keep durable contributor rules here. Behavior, procedures and compatibility
evidence belong in linked sources; read relevant sections and cited ADRs before
changing those boundaries. Keep feature behavior in design.md; add root navigation
only for new durable contributor guardrails.
The usage guides are not implementation guides.

## Task navigation

[design.md](docs/design.md) specifies behavior and is long. Find a section by its heading
(`grep -n '^##' docs/design.md`, narrowed by a keyword), then read that section and follow
its links to other sections and ADRs. Headings by topic:

- Runtime: 后端契约 (also how a capability module is added), Antigravity 适配器, 锁与输入准入,
  普通 Turn 终态与观测恢复, Goal 物理 Turn 与逻辑终态, Side 运行与关闭, 普通会话订阅, SDK 适配边界, 失败语义.
- Sessions: Scope、Binding 与会话配置, 聊天默认配置与自动创建, 普通会话生命周期, 原生归档与删除,
  受管 Worktree 与实际目录, 普通会话协作, 与其他飞书机器人协作, 定时任务, 事项.
- Inputs and replies: 消息输入准备, 输入文件附件, 原生问题卡片与回答, 回复与活动展示, 过程卡展示设置,
  飞书命令与控制卡片, 运行环境提示与使用指南的边界.
- Data and Admin: Channel 数据库与结构校验, 飞书应用凭据, 原生环境与能力配置, 管理查询与操作,
  运行态投影与轮询, Project 文件查看, Project 未提交变更, Project 删除与交接.

Other sources:

- [CONTRIBUTING](docs/CONTRIBUTING.md): environment, [code map](docs/CONTRIBUTING.md#实现导航), tests.
  [CONTEXT](CONTEXT.md): vocabulary. [ADR index](docs/adr/README.md): status, amendments and
  [when to write one](docs/adr/README.md#何时写-adr).
- [Deployment](docs/deployment.md): installation, upgrade reviews, gates and acceptance. [CLI](docs/cli.md): commands.
- [README](README.md) and the [user guide](skills/netizen-user-guide/references/user-guide.md) describe usage.
- Codex lives in `netizen_cli/runtime/codex/`, agy in `netizen_cli/runtime/agy/`; `tests/test_backend_boundaries.py`
  keeps their SDK imports apart and `runtime/`, `sessions/`, `work_items/` and `worktrees/` off the Feishu layer.

## Architecture

Each rule below is a cross-cutting guardrail. The mechanics behind it live in the
linked design section or ADR; read them before changing that boundary.

- Every backend meets the [backend contract](docs/design.md#后端契约) (ADR 0111): core
  native facts plus only the capability modules it declares. Each capability item is
  implemented through its module port or closed at every entry. Shared execution,
  eligibility and delivery logic never branches on backend identity or grows parallel
  paths. The shared presentation event vocabulary and its single delivery policy change
  only by ADR. Guarantees rest on native facts pinned by gates, never on measured
  timing. Define modules in Netizen terms. In review, [apply the withdrawal test](docs/adr/0111-define-an-extensible-backend-contract.md#5-结构规则):
  removing a backend may change only its wiring, setup, packaging and whole exclusive units outside its own code.
- Delegate native-owned semantics (ADR 0112). First check host-owned state (owner
  gate, capability items, Scope/Binding identity, captured version, stop,
  lifecycle and unknown occupancy) and reject before writing if any fails. Then, for
  native-owned behavior such as busy handling, configuration validity or permissions,
  send the request and map the native response. Pre-reject only when a native response
  could not prove what happened.
- Preserve exact Scope/Binding-to-native-session identity. Never queue an input or
  convert it into a later Turn, and never redirect a prepared input to another physical
  Turn. Entries that require an exact physical Turn keep that identity; handoff backends
  target the captured session and admission version. Unknown side effects fail closed
  at the documented operation-specific scope; a native rejection that proves
  non-delivery, such as a structured provider (ADR 0093) or oversized input (ADR 0122)
  rejection, rejects only that operation. Never fabricate a terminal. Per-backend
  admission is in [Admission](docs/design.md#锁与输入准入) and the
  [Antigravity adapter](docs/design.md#antigravity-适配器).
- Different Bindings may run concurrently in the same actual working directory. Keep
  Project identity, its default cwd and the selected managed Worktree separate, and
  resolve a materialized session's cwd from its native backend. Do not add a global
  semaphore, Project lock, workspace copy or cross-session execution limit. Codex
  Bindings share the standard `CODEX_HOME`. Worktrees belong to no single session:
  deletion cascades stay optional, and only this instance's own worktrees are managed.
- Keep `/new`, input admission and Project deletion independent of automatic session creation.
- Channel SQLite stores only what the [data contract](docs/design.md#channel-数据库与结构校验)
  lists. Never store prompts beyond its exceptions, message bodies, responses, Turn
  history/activity, card sessions, Git state, native cwd authority, effective agent
  configuration, or Admin sessions/tokens/indexes/audit records.
- Use exact-pinned official SDKs and public high-level APIs. Only the approved
  [narrow adapters](docs/design.md#sdk-适配边界) cross that boundary, each within its
  documented gate, scope and removal trigger; model upgrades do not replace gates. Do
  not add a generic/private RPC gateway, parse CLI output, patch SDK internals, copy
  protocol models, or signal arbitrary processes. A new gap requires an accepted ADR
  and a removal trigger. Outside that table, topic reply anchor lookup uses the narrow
  typed read-only `lark-oapi` port (ADR 0126), and Admin OAuth/ticket HTTP stays the narrow
  exception of [ADR 0080](docs/adr/0080-authenticate-admins-with-feishu-identities.md).
- The native agent controls model, tools, Skills, MCP, sandboxing, permissions and
  environment policy. Netizen's public overrides are only those documented for each
  backend: Codex in [Native environment](docs/design.md#原生环境与能力配置), agy (turbo
  start, stored Model/Effort intent and the ADR 0125 file-login fallback) in the
  [Antigravity adapter](docs/design.md#antigravity-适配器).
  They never write user configuration, replace user MCP entries, or override
  developer/base instructions.
- Preserve native capabilities; users disable them in native settings. A per-session
  override requires a concrete Feishu benefit. Terminal-only interactions need not be
  reproduced, and conflicts with Netizen commands are decided explicitly. Gate an
  unsupported operation at every entry; never simulate it with prompts or local state.
  See [product boundaries](docs/design.md#目标与边界).
- Every materialized persisted non-ephemeral Codex Thread retains archive/delete
  controls. Shutdown is delegated to the native backend after reserving the exact
  lifecycle intent and releasing Binding/Scope locks: do not pre-interrupt, clean up,
  or wait for idle.
- Display is best effort and never changes native execution. Reply Cards stay within
  Activity/Partial Answer/Result/Files; Goal management cards are separate; process
  messages carry only the safe Activity projection (ADR 0107). Reasoning and raw tool
  data never reach replies or process messages; only a native approval card shows the
  request details needed for a decision. Files require exact Turn evidence, not
  workspace scans. Partial Answers never signal completion or create answer history.
- Netizen never auto-mentions bot senders or rewrites answer @ tags; notifications @
  only human initiators (ADR 0115).
- Derive the caller of every Netizen MCP tool only from native call metadata. Work
  items describe work and never start, stop or authorize it (ADR 0114); evaluate tool
  text changes [with real models](docs/CONTRIBUTING.md#真实模型评测) first.
- Admin Web is a management-only adapter over the shared application/runtime boundary
  (ADR 0031). It never creates ordinary Bindings or upgrades the program; the one-shot
  restart process is its sole deployment exception and never performs browser authorization. The sole in-process Scheduler uses
  the same boundary; Admin may request manual runs of saved plans but never submit
  arbitrary immediate Prompts. The bundled `netizen-bulk-sessions` Skill uses an administrator-approved,
  short-lived session with a default-deny route allowlist and exact Binding grants (ADR 0128).
  Keep its operations on the same Admin and management paths.
- Feishu app availability and chat membership govern Channel admission, with optional
  group access (ADR 0092). Administrators have equal authority; their only extra Feishu
  command is `/enable`. Keep multi-role RBAC and Project ACLs out.
- Project browsing uses current-directory identity, bounded descriptor-relative reads and
  inert previews, stays separate from exact-Turn Files, exposes no download endpoint and
  never executes repository-configured programs. Admin file viewing reaches whatever the
  service account can read; do not add secret-path denylists.
- Validate exact local ownership of input attachments; keep their manual deletion
  independent of native acceptance. Do not add receipt locks or infer attachment history.
- Keep runtime Agent guidance separate from user guidance. It rides in every wrapped
  input (ADR 0118); follow its scope and size budget before adding execution hints.

## Deployment boundaries

Procedures and their exact steps are in [deployment](docs/deployment.md) and [CLI](docs/cli.md).

- One canonical root (`--root` > `NETIZEN_ROOT` > the effective user's `~/.netizen`)
  derives the exact service and job names (ADR 0074). Do not add a registry,
  cross-instance manager, XDG profiles, LaunchDaemon, root helper, persistent Netizen
  environment file, or PATH snapshot. Reload the interactive-login-shell environment at
  each start; Codex tool shells must not replace it (ADR 0022/0023). Reassert the
  captured root after the shell reload, validate derived paths before any write, and
  retain the root for tools.
- The fixed `netizen` profile in `<root>/lark-app/config.json` is the sole application
  credential source (ADR 0066), without a Lark CLI dependency.
- Programs belong to the selected Python environment; instance roots hold data only.
  Every service start validates and migrates under the lifetime lock before Runtime
  admission (ADR 0076). Released migration steps and fixtures are frozen; missing data
  never means a new instance; never automatically restore an old snapshot. Only the
  private ready marker proves readiness.
- Never install, snapshot, roll back or uninstall global user Skills or Codex state, and
  never recursively remove an instance root. `--purge` deletes only verified
  instance-owned files, never Projects or Worktree contents.
- Control is root-scoped; `netizen update` is environment-scoped. Do not add a runtime
  version guard, rebind command, instance registry, cross-instance rollback or hidden
  package-manager fallback. Unknown installation state never triggers a blind restart.
- The maintainer chooses formal release timing; nothing auto-releases on main or tag pushes.
- For routine Agent installation follow README and setup output. Relay any verification
  URL from the same running setup process; never request an App Secret in chat. Package
  update and per-instance ready results are separate evidence.
- No default remote target is defined. For operations read the ignored
  `LOCAL_ENVIRONMENT.md` when present, otherwise use an explicit target. Never copy its
  coordinates into tracked files or artifacts.

## Design principles

Boundaries and examples are in the [design principles](docs/CONTRIBUTING.md#设计原则).

- Decide from current state, not from the event or scenario that produced it.
  Derive each output from independent state dimensions. Act only when the desired
  result differs from the last confirmed one, and treat an unknown result as
  different. Do not add "when X happens, also do Y" handlers.
- Keep failures local. A failed attempt affects only that attempt; the next one
  recomputes from fresh state, without retry timers or sticky failure counts.
  Degrade the smallest scope that contains the problem (attempt, Turn, session,
  instance) and notify once. Never resend a non-idempotent action whose result is
  unknown.
- Weigh cost against value. Add scenario-specific handling only for the normal path
  or when the generic degraded path would break a documented guarantee. Reuse existing
  concepts and paths across session kinds and entries; a new concept needs a real
  native difference. When effort keeps growing for a rare case, simplify the rule or
  drop the change and record why.
- Keep the normal path complete and send every anomaly through one generic
  degraded path. When review keeps finding holes in edge cases, simplify the rule
  instead of patching cases.
- Base decisions on facts the native agent publicly reports, pinned by gates, and
  compare like with like within one public view. A platform violating its own identity or response
  contract is a platform defect to be fixed upstream; do not add defensive branches for it, but
  still read facts the response does not report.
- Test invariants with ordering explorers and mutation checks rather than one
  test per scenario. Freeze decoded output before a behavior-preserving refactor.
- Write the degraded path and the blocking bar into the spec before implementation
  and review.

## Verification

- Scale planning, tests, and review to the change. Preserve behavior coverage;
  avoid tests that lock documentation wording or source layout.
  For asynchronous progress, prefer bounded condition waits or explicit synchronization
  over fixed sleeps to avoid flaky tests under slow CI scheduling.
- For every Codex SDK or bundled App Server upgrade, complete the
  [SDK upgrade review](docs/deployment.md#codex-sdk-升级审查): compare the full API and
  behavior changes, reassess adapters and workarounds, classify new capabilities,
  and report migration decisions and evidence beyond automated test results.
- When asked to review a new agy release, follow the [agy upgrade review](docs/deployment.md#agy-升级审查);
  a native agy update alone adds no per-version gate.
- Use `make check` for the repository gate; it includes ruff and mypy. `CodexRuntime`
  and `ChannelApplication` are one-way layer chains enforced by mypy; follow the
  [static checks](docs/CONTRIBUTING.md#静态检查与类型债务) rules and never grow the typing
  debt list. Run affected live phases only under
  the [documented triggers](docs/deployment.md#代码门禁与按需实时兼容性验证).
  Package changes require isolated wheel/sdist validation. Synthetic tests do not replace platform/live
  acceptance; historical release-installer evidence does not certify the new CLI.
- Formal releases classify the range with `scripts/release.py` (ADR 0103). Routine
  releases use exact-main CI, including native isolated and Admin browser smoke, and
  isolated wheel/sdist validation. Triggered manual areas require recorded evidence
  or explicit risk acceptance.
- Read the relevant acceptance gates before deployment changes. Before rollout, read
  the [multi-instance/Skills gates](docs/deployment.md#多实例与内置-skills-验收) and report platform and live validation separately.

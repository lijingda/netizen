# 架构决策记录（ADR）索引

本目录按编号保存 Netizen 的决策记录。ADR 是历史记录：说明当时的问题、选项与取舍，
不随实现更新而改写。**当前契约以 [工程设计](../design.md) 为准**；要了解某个 ADR 今天
是否仍然完整有效，先看下表的“状态”与“修订”列，再顺着修订链阅读。

## 何时写 ADR

新建 ADR 必须同时满足三条（与 domain-modeling skill 的标准一致）：

1. **难以撤销**：以后改主意的代价明显；
2. **缺少上下文会令人意外**：后来的读者看到代码会问“为什么要这样做”；
3. **确实经过取舍**：存在真实的备选方案，并出于具体理由做了选择。

本项目中常见的符合条件的决策：跨模块或跨生命周期的边界（Netizen 与 Codex 的职责、
身份与并发、持久化范围）；带锁定的技术选择（数据结构与迁移、部署与发布方式、对 SDK
私有能力的依赖）；明确拒绝某个看似合理、以后很可能被再次提出的方案。

单个功能的行为、展示与文案（例如卡片布局、统计口径、默认开关）不满足这三条，直接更新
[工程设计](../design.md)与[用户手册](../../skills/netizen-user-guide/references/user-guide.md)。
ADR 可以很短，一段话说清背景、决定和理由即可。

格式沿用本目录的现有约定：front matter 写 `status` 和 `date`。`status` 只用三个值：
`proposed`（已起草、尚未接受和实施）、`accepted`、`superseded`；修订关系写在
`amends`/`amended_by`、`supersedes`/`superseded_by` 字段，不写进 `status` 的值。草案只在
自身写 `amends`；接受并实施时改为 `accepted`，再在被修订的 ADR 中补上 `amended_by`，并同时
更新 design.md 中对应的当前契约和本索引。修订与取代字段必须双向对应，本索引的“修订”列须
列出全部 `amended_by`，由 `tests/test_repository_hygiene.py` 校验。

下表的“类型”帮助判断阅读优先级：**架构决策**是相关改动前必须了解的约束；
**功能契约**是早期以 ADR 形式记录的单个功能行为，今后同类内容写入 design.md；
**升级记录**保存依赖重新认证的证据。

## 运行时边界与 SDK 适配

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0002](0002-separate-control-and-execution-planes.md) | 飞书控制面与 Codex 执行面分离 | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0003](0003-codex-gateway-sdk-and-app-server.md) | 使用 Codex App Server 支持原生活动 Turn steering | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) | 使用官方 TypeScript SDK 作为唯一 Codex 后端边界 | 架构决策 | 已被 [0008](0008-use-python-sdk-for-native-turn-control.md) 取代 |  |
| [0008](0008-use-python-sdk-for-native-turn-control.md) | 使用官方 Python SDK 获得原生 Turn 控制 | 架构决策 | 有效 | 被 [0009](0009-use-version-gated-experimental-terminal-cleanup.md)、[0010](0010-correct-stop-and-background-cleanup-semantics.md)、[0012](0012-use-native-turn-model-settings.md)、[0013](0013-map-public-native-compaction-safely.md)、[0014](0014-use-removable-sdk-gap-adapters.md)、[0016](0016-store-binding-turn-settings.md)、[0017](0017-manage-native-thread-lifecycle.md)、[0020](0020-observe-active-turn-plans-with-a-pinned-read-only-adapter.md)、[0021](0021-support-multi-turn-ephemeral-side-topics.md)、[0026](0026-upgrade-and-requalify-python-sdk-0147.md)、[0040](0040-make-new-card-only-and-show-all-projects.md)、[0049](0049-bound-turn-observation-and-delegate-thread-removal.md)、[0055](0055-upgrade-and-requalify-lark-channel-sdk-140.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0102](0102-record-agent-self-assessment-for-scheduled-topic-runs.md)、[0104](0104-host-native-agent-backends-per-instance.md)、[0114](0114-link-work-items-to-ordinary-sessions.md) 修订 |
| [0009](0009-use-version-gated-experimental-terminal-cleanup.md) | 用版本锁定的实验接口清理 Thread 后台终端 | 架构决策 | 有效 | 被 [0010](0010-correct-stop-and-background-cleanup-semantics.md)、[0014](0014-use-removable-sdk-gap-adapters.md)、[0026](0026-upgrade-and-requalify-python-sdk-0147.md)、[0028](0028-release-idle-persistent-thread-subscriptions.md) 修订 |
| [0014](0014-use-removable-sdk-gap-adapters.md) | 用可逐项移除的薄 Adapter 补齐 Python SDK 高层能力缺口 | 架构决策 | 有效 | 被 [0017](0017-manage-native-thread-lifecycle.md)、[0018](0018-remove-skills-command.md)、[0021](0021-support-multi-turn-ephemeral-side-topics.md)、[0047](0047-compose-typed-reply-cards-and-finalize-complete-goals.md)、[0069](0069-steer-the-current-physical-goal-turn.md)、[0074](0074-deploy-independent-instances-by-root.md)、[0083](0083-page-native-session-history-through-a-narrow-read-adapter.md)、[0084](0084-separate-goal-controls-from-logical-turn-replies.md)、[0124](0124-restart-the-service-when-the-shared-app-server-is-lost.md) 修订 |
| [0020](0020-observe-active-turn-plans-with-a-pinned-read-only-adapter.md) | 用精确锁定的只读 Adapter 观察运行中 Turn 的原生 Plan | 架构决策 | 有效 | 被 [0026](0026-upgrade-and-requalify-python-sdk-0147.md)、[0046](0046-add-opt-in-binding-task-feedback.md)、[0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0071](0071-answer-native-questions-through-binding-input.md) 修订 |
| [0026](0026-upgrade-and-requalify-python-sdk-0147.md) | 升级并重新认证 Python SDK 0.147.0 | 升级记录 | 有效 | 被 [0027](0027-use-turn-diff-and-self-contained-file-cards.md) 修订 |
| [0055](0055-upgrade-and-requalify-lark-channel-sdk-140.md) | 升级并重新认证 lark-channel-sdk 1.4.0 | 升级记录 | 有效 | 被 [0064](0064-share-card-and-forward-content-projection.md)、[0099](0099-project-original-card-content-with-bounded-component-adapter.md) 修订 |
| [0077](0077-read-account-rate-limits-on-demand.md) | 按需读取共享 Codex 账号额度 | 架构决策 | 有效 |  |
| [0083](0083-page-native-session-history-through-a-narrow-read-adapter.md) | 原生会话历史采用只读分页适配 | 架构决策 | 有效 | 被 [0096](0096-read-admin-conversations-through-summary-turn-pages.md)、[0101](0101-show-session-agent-inputs-that-start-admin-conversation-turns.md) 修订 |
| [0104](0104-host-native-agent-backends-per-instance.md) | 按实例接入多个原生 Agent 后端 | 架构决策 | 有效 | 修订 [0008](0008-use-python-sdk-for-native-turn-control.md)、[0060](0060-delete-projects-with-exact-session-inventory.md)、[0062](0062-decouple-initial-app-onboarding-from-terminal-input.md)、[0068](0068-run-saved-scheduled-plans-manually.md)、[0074](0074-deploy-independent-instances-by-root.md)、[0076](0076-separate-cli-installations-from-instance-data.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md)、[0080](0080-authenticate-admins-with-feishu-identities.md)、[0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md)，[0105](0105-extend-backends-through-capabilities-and-shared-presentation.md)、[0110](0110-withdraw-the-claude-code-backend.md) 修订本条 |
| [0105](0105-extend-backends-through-capabilities-and-shared-presentation.md) | 按能力接口与共用展示扩展多后端，并规划 Claude 原生能力 | 架构决策 | 有效 | 修订 [0104](0104-host-native-agent-backends-per-instance.md)，[0108](0108-project-claude-activity-and-files-from-pinned-native-tool-frames.md)、[0109](0109-name-and-fork-exact-claude-sessions.md)、[0110](0110-withdraw-the-claude-code-backend.md)、[0111](0111-define-an-extensible-backend-contract.md) 修订本条 |
| [0110](0110-withdraw-the-claude-code-backend.md) | 撤回 Claude Code 后端 | 架构决策 | 有效 | 修订 [0104](0104-host-native-agent-backends-per-instance.md)、[0105](0105-extend-backends-through-capabilities-and-shared-presentation.md)、[0106](0106-present-each-physical-turn-as-one-feishu-presentation-turn.md)、[0107](0107-present-process-in-feishu-process-messages.md)，取代 [0108](0108-project-claude-activity-and-files-from-pinned-native-tool-frames.md)、[0109](0109-name-and-fork-exact-claude-sessions.md) |
| [0111](0111-define-an-extensible-backend-contract.md) | 以核心契约和能力模块定义可扩展的后端契约 | 架构决策 | 有效 | 修订 [0105](0105-extend-backends-through-capabilities-and-shared-presentation.md)，[0112](0112-delegate-native-semantics-and-defer-antigravity.md) 修订本条。2026-11-26，#334 已补齐 [Codex 启动窗口停止缺口](0111-define-an-extensible-backend-contract.md#实现进展)。2026-12-04 在结构规则中补充[撤回测试](0111-define-an-extensible-backend-contract.md#5-结构规则)，[0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) 修订核心契约、agent 自发段和撤回测试 |
| [0112](0112-delegate-native-semantics-and-defer-antigravity.md) | 原生已实现的语义交给原生决定，Antigravity 待 ACP v2 后再接入 | 架构决策 | 有效 | 修订 [0111](0111-define-an-extensible-backend-contract.md)，[0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) 修订本条 |
| [0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) | 以会话流模型在 ACP v1 上接入 Antigravity | 架构决策 | 有效 | 修订 [0096](0096-read-admin-conversations-through-summary-turn-pages.md)、[0106](0106-present-each-physical-turn-as-one-feishu-presentation-turn.md)、[0107](0107-present-process-in-feishu-process-messages.md)、[0111](0111-define-an-extensible-backend-contract.md)、[0112](0112-delegate-native-semantics-and-defer-antigravity.md)，[0117](0117-open-context-usage-compaction-and-quota-on-antigravity.md)、[0121](0121-switch-the-agy-process-to-the-installed-version-when-idle.md)、[0125](0125-fall-back-to-the-agy-file-login-at-process-start.md) 修订本条。2026-12-17 版本下限提到 1.5.32，订正 turbo 下 `ask` 规则的行为和模型目录的读取方式；2026-12-25 版本下限提到 1.6.4；2026-12-27 开放指定会话摘要，状态卡等处显示原生标题 |
| [0117](0117-open-context-usage-compaction-and-quota-on-antigravity.md) | 在 agy 上开放上下文用量、压缩与账号额度 | 架构决策 | 有效 | 修订 [0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) |
| [0121](0121-switch-the-agy-process-to-the-installed-version-when-idle.md) | agy 升级后，在空闲时切换到新安装的版本 | 架构决策 | 有效 | 修订 [0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md)，被 [0125](0125-fall-back-to-the-agy-file-login-at-process-start.md) 修订 |
| [0124](0124-restart-the-service-when-the-shared-app-server-is-lost.md) | 共享 App Server 连接丢失后由服务管理器重启实例 | 架构决策 | 有效 | 修订 [0014](0014-use-removable-sdk-gap-adapters.md) |
| [0125](0125-fall-back-to-the-agy-file-login-at-process-start.md) | agy 原生登录不可用时，改用凭据文件启动 | 架构决策 | 有效 | 修订 [0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md)、[0121](0121-switch-the-agy-process-to-the-installed-version-when-idle.md) |

## 会话身份、生命周期与并发

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0001](0001-scope-conversation-and-project-binding.md) | 飞书作用域映射当前对话，Project Binding 创建时即不可变 | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0004](0004-shared-conversation-permission-ceiling.md) | 共享 Conversation 的执行上限不可提升 | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0006](0006-share-project-working-directory-across-conversations.md) | 同一 Project 的 Conversation 共享唯一工作目录 | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0010](0010-correct-stop-and-background-cleanup-semantics.md) | 更正 `/stop` 与后台终端清理语义 | 架构决策 | 有效 | 被 [0049](0049-bound-turn-observation-and-delegate-thread-removal.md) 修订 |
| [0012](0012-use-native-turn-model-settings.md) | 通过真实 Turn 配置 Model、Effort 与 Speed | 架构决策 | 有效 | 被 [0014](0014-use-removable-sdk-gap-adapters.md)、[0016](0016-store-binding-turn-settings.md)、[0018](0018-remove-skills-command.md)、[0040](0040-make-new-card-only-and-show-all-projects.md) 修订 |
| [0013](0013-map-public-native-compaction-safely.md) | 安全映射原生会话压缩 | 架构决策 | 有效 |  |
| [0016](0016-store-binding-turn-settings.md) | 在 Binding 上保存持久的 Turn 配置意图 | 架构决策 | 有效 | 被 [0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0040](0040-make-new-card-only-and-show-all-projects.md)、[0046](0046-add-opt-in-binding-task-feedback.md) 修订 |
| [0017](0017-manage-native-thread-lifecycle.md) | 以当前 Binding 管理原生 Thread 生命周期 | 架构决策 | 有效 | 被 [0019](0019-keep-native-thread-delete-unavailable.md)、[0031](0031-add-in-process-admin-web-control-plane.md)、[0036](0036-archive-exact-idle-sessions-from-the-sessions-card.md)、[0037](0037-reconcile-native-thread-delete-with-a-thin-gap-adapter.md)、[0038](0038-delete-exact-idle-sessions-from-the-sessions-card.md)、[0049](0049-bound-turn-observation-and-delegate-thread-removal.md)、[0067](0067-name-threads-with-private-ephemeral-forks.md)、[0082](0082-restore-archived-sessions-from-exact-native-results.md) 修订 |
| [0019](0019-keep-native-thread-delete-unavailable.md) | 在公开 Python SDK 支持前保持原生 Thread Delete 不可用 | 架构决策 | 已被 [0037](0037-reconcile-native-thread-delete-with-a-thin-gap-adapter.md) 取代 |  |
| [0028](0028-release-idle-persistent-thread-subscriptions.md) | 释放空闲普通 Thread 的连接订阅 | 架构决策 | 有效 | 被 [0031](0031-add-in-process-admin-web-control-plane.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md)、[0082](0082-restore-archived-sessions-from-exact-native-results.md) 修订 |
| [0036](0036-archive-exact-idle-sessions-from-the-sessions-card.md) | 从 `/sessions` 卡片归档 exact idle 会话 | 功能契约 | 有效 | 被 [0049](0049-bound-turn-observation-and-delegate-thread-removal.md) 修订 |
| [0037](0037-reconcile-native-thread-delete-with-a-thin-gap-adapter.md) | 用薄 SDK Gap Adapter 与原生目录对账开放 Thread Delete | 架构决策 | 有效 | 被 [0038](0038-delete-exact-idle-sessions-from-the-sessions-card.md)、[0049](0049-bound-turn-observation-and-delegate-thread-removal.md)、[0054](0054-allow-admin-to-delete-exact-materialized-sessions.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md) 修订 |
| [0038](0038-delete-exact-idle-sessions-from-the-sessions-card.md) | 从 `/sessions` 卡片两阶段删除 exact idle 会话 | 功能契约 | 有效 | 被 [0049](0049-bound-turn-observation-and-delegate-thread-removal.md) 修订 |
| [0040](0040-make-new-card-only-and-show-all-projects.md) | 把普通会话创建收口到 `/new` 卡片并展示全部 Project | 功能契约 | 有效 | 被 [0073](0073-create-sessions-from-chat-defaults.md) 修订 |
| [0049](0049-bound-turn-observation-and-delegate-thread-removal.md) | 有界处理 Turn 观测故障，并委托 App Server 移除 Thread | 架构决策 | 有效 | 被 [0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md) 修订 |
| [0073](0073-create-sessions-from-chat-defaults.md) | 根据聊天默认配置在原消息位置自动创建普通会话 | 架构决策 | 有效 | 被 [0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md)、[0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 修订 |
| [0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md) | 持久分支使用普通会话，恢复与删除以原生返回为准 | 架构决策 | 有效 | 被 [0082](0082-restore-archived-sessions-from-exact-native-results.md)、[0093](0093-reject-only-the-operation-on-native-provider-mismatch.md)、[0094](0094-preserve-execution-observation-on-delete-rejection.md)、[0097](0097-fork-into-chat-main-lines-with-replacement-confirmation.md)、[0104](0104-host-native-agent-backends-per-instance.md)、[0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 修订 |
| [0082](0082-restore-archived-sessions-from-exact-native-results.md) | 归档恢复直接使用精确原生结果 | 架构决策 | 有效 |  |
| [0088](0088-align-steer-failures-and-input-resume-rejections.md) | 统一追加输入失败与普通消息的恢复拒绝 | 架构决策 | 有效 | 被 [0093](0093-reject-only-the-operation-on-native-provider-mismatch.md) 修订 |
| [0093](0093-reject-only-the-operation-on-native-provider-mismatch.md) | 原生模型提供方拒绝只拒绝本次操作 | 架构决策 | 有效 | 被 [0122](0122-reject-only-the-operation-on-native-input-too-large.md) 修订 |
| [0122](0122-reject-only-the-operation-on-native-input-too-large.md) | 原生超长输入拒绝只拒绝本次操作 | 架构决策 | 有效 | 修订 [0093](0093-reject-only-the-operation-on-native-provider-mismatch.md) |
| [0094](0094-preserve-execution-observation-on-delete-rejection.md) | 删除明确拒绝时保留原执行观测 | 架构决策 | 有效 |  |
| [0097](0097-fork-into-chat-main-lines-with-replacement-confirmation.md) | 持久分支可落到聊天主线，替换当前会话前确认 | 架构决策 | 有效 | 被 [0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 修订 |

## Goal、Side 与会话命名

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0021](0021-support-multi-turn-ephemeral-side-topics.md) | 用 ephemeral fork 支持多轮 Side 话题 | 架构决策 | 有效 | 被 [0028](0028-release-idle-persistent-thread-subscriptions.md)、[0029](0029-project-current-message-provenance-into-prompts.md)、[0031](0031-add-in-process-admin-web-control-plane.md)、[0048](0048-integrate-side-turns-with-task-feedback-reply-cards.md)、[0123](0123-read-side-terminals-from-the-public-stream.md) 修订 |
| [0123](0123-read-side-terminals-from-the-public-stream.md) | 从公开事件流确认 Side Turn 终态 | 架构决策 | 有效 | 修订 [0021](0021-support-multi-turn-ephemeral-side-topics.md)、[0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0063](0063-mention-task-initiators-in-terminal-results.md)、[0079](0079-deliver-partial-answers-with-existing-reply-presentation.md) |
| [0048](0048-integrate-side-turns-with-task-feedback-reply-cards.md) | 让 Side Turn 复用普通 Turn 的任务反馈与回复卡 | 功能契约 | 有效 | 被 [0051](0051-keep-lifecycle-reactions-and-make-pulse-optional.md)、[0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0056](0056-count-successful-patches-in-task-files.md)、[0063](0063-mention-task-initiators-in-terminal-results.md)、[0072](0072-share-question-interaction-across-binding-and-side.md)、[0079](0079-deliver-partial-answers-with-existing-reply-presentation.md) 修订，[0107](0107-present-process-in-feishu-process-messages.md) 修订本条 |
| [0067](0067-name-threads-with-private-ephemeral-forks.md) | 用内部临时 fork 自动补全原生会话名称 | 架构决策 | 有效 | 被 [0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md) 修订 |
| [0069](0069-steer-the-current-physical-goal-turn.md) | 将 Goal 中的普通消息 steer 到捕获的当前物理 Turn | 架构决策 | 有效 | 被 [0084](0084-separate-goal-controls-from-logical-turn-replies.md)、[0088](0088-align-steer-failures-and-input-resume-rejections.md) 修订 |
| [0084](0084-separate-goal-controls-from-logical-turn-replies.md) | Goal 管理与逻辑 Turn 回复分离 | 架构决策 | 有效 |  |

## 会话协作与 Worktree

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md) | 普通会话协作使用原生工具形态与 ExternalMessage | 架构决策 | 有效 | 被 [0083](0083-page-native-session-history-through-a-narrow-read-adapter.md)、[0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md)、[0120](0120-switch-agent-tool-groups-at-restart.md) 修订 |
| [0085](0085-manage-worktrees-independently-of-sessions.md) | Worktree 作为独立受管资源，会话使用实际工作目录 | 架构决策 | 有效 |  |
| [0114](0114-link-work-items-to-ordinary-sessions.md) | 用与普通会话关联的事项跟踪跨会话工作 | 架构决策 | 有效 | 修订 [0008](0008-use-python-sdk-for-native-turn-control.md)、[0023](0023-keep-service-environment-authoritative-for-tools.md)，[0120](0120-switch-agent-tool-groups-at-restart.md) 修订本条 |
| [0115](0115-collaborate-with-other-bots-through-feishu-mentions.md) | 用飞书 @ 承载 Agent 与其他机器人的协作 | 架构决策 | 有效 | 修订 [0063](0063-mention-task-initiators-in-terminal-results.md)，[0118](0118-carry-runtime-guidance-in-each-input-wrapper.md) 修订本条的提示承载方式 |
| [0120](0120-switch-agent-tool-groups-at-restart.md) | 按组开关 agent 工具，开关在重启后生效 | 架构决策 | 有效 | 修订 [0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md)、[0114](0114-link-work-items-to-ordinary-sessions.md) |

## 消息输入

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0005](0005-gate-websocket-inbound-on-redelivery-proof.md) | 生产 WebSocket 入站必须先证明失败重投 | 架构决策 | 已被 [0007](0007-use-official-typescript-sdk-as-codex-boundary.md) 取代 |  |
| [0011](0011-support-feishu-quoted-message-context.md) | 支持飞书逐条引用消息上下文 | 功能契约 | 有效 | 被 [0029](0029-project-current-message-provenance-into-prompts.md)、[0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0055](0055-upgrade-and-requalify-lark-channel-sdk-140.md)、[0064](0064-share-card-and-forward-content-projection.md)、[0099](0099-project-original-card-content-with-bounded-component-adapter.md)、[0119](0119-slim-input-wrappers-with-evaluated-parity.md) 修订 |
| [0015](0015-support-native-image-inputs-for-message-and-quote.md) | 支持普通消息与逐条引用中的原生图片输入 | 功能契约 | 有效 | 被 [0029](0029-project-current-message-provenance-into-prompts.md)、[0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0055](0055-upgrade-and-requalify-lark-channel-sdk-140.md)、[0064](0064-share-card-and-forward-content-projection.md) 修订 |
| [0029](0029-project-current-message-provenance-into-prompts.md) | 把当前飞书消息来源投影到每次 Prompt | 架构决策 | 有效 | 被 [0030](0030-require-resolved-current-sender-names.md)、[0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0064](0064-share-card-and-forward-content-projection.md)、[0119](0119-slim-input-wrappers-with-evaluated-parity.md) 修订 |
| [0030](0030-require-resolved-current-sender-names.md) | 要求当前 Prompt 消息有可解析的发送者姓名 | 功能契约 | 有效 | 被 [0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md)、[0127](0127-remove-avoidable-feishu-round-trips.md) 修订 |
| [0039](0039-add-binding-scoped-mention-catch-up-context.md) | 为普通 Binding 增加 @ 时补充期间消息的上下文模式 | 架构决策 | 已被 [0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 取代 | 被 [0046](0046-add-opt-in-binding-task-feedback.md)、[0064](0064-share-card-and-forward-content-projection.md)、[0070](0070-schedule-inputs-in-existing-bindings.md)、[0071](0071-answer-native-questions-through-binding-input.md)、[0073](0073-create-sessions-from-chat-defaults.md)、[0082](0082-restore-archived-sessions-from-exact-native-results.md)、[0119](0119-slim-input-wrappers-with-evaluated-parity.md) 修订 |
| [0064](0064-share-card-and-forward-content-projection.md) | 统一卡片与转发材料的输入投影 | 功能契约 | 有效 | 被 [0099](0099-project-original-card-content-with-bounded-component-adapter.md) 修订 |
| [0071](0071-answer-native-questions-through-binding-input.md) | 将原生结构化问题的回答作为原会话普通输入 | 架构决策 | 有效 | 被 [0072](0072-share-question-interaction-across-binding-and-side.md) 修订 |
| [0072](0072-share-question-interaction-across-binding-and-side.md) | 共用问答交互，分别进入 Binding 与 Side 输入入口 | 功能契约 | 有效 |  |
| [0090](0090-retain-input-attachments-independently-of-native-execution.md) | 输入附件保存原件，生命周期独立于原生执行 | 架构决策 | 有效 |  |
| [0099](0099-project-original-card-content-with-bounded-component-adapter.md) | 从原始卡片统一投影有界正文 | 架构决策 | 有效 |  |
| [0118](0118-carry-runtime-guidance-in-each-input-wrapper.md) | 在每条输入的来源包装中携带运行环境提示 | 架构决策 | 有效 | 修订 [0115](0115-collaborate-with-other-bots-through-feishu-mentions.md) |
| [0119](0119-slim-input-wrappers-with-evaluated-parity.md) | 精简输入来源包装，并以真实模型评测守住效果 | 架构决策 | 有效 | 修订 [0011](0011-support-feishu-quoted-message-context.md)、[0029](0029-project-current-message-provenance-into-prompts.md)、[0039](0039-add-binding-scoped-mention-catch-up-context.md)、[0096](0096-read-admin-conversations-through-summary-turn-pages.md)；被 [0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 修订 |
| [0126](0126-read-group-history-on-demand-instead-of-catch-up.md) | 去掉 @ 时补充期间消息的上下文模式，改由 Agent 按需读取 | 架构决策 | 有效 | 取代 [0039](0039-add-binding-scoped-mention-catch-up-context.md)，修订 [0070](0070-schedule-inputs-in-existing-bindings.md)、[0073](0073-create-sessions-from-chat-defaults.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md)、[0097](0097-fork-into-chat-main-lines-with-replacement-confirmation.md)、[0119](0119-slim-input-wrappers-with-evaluated-parity.md) |
| [0127](0127-remove-avoidable-feishu-round-trips.md) | 结果不等待表情，发送者姓名只取自群成员列表 | 架构决策 | 有效 | 修订 [0030](0030-require-resolved-current-sender-names.md) |

## 回复、Activity 与本轮文件

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0024](0024-send-structured-turn-files-from-completion-cards.md) | 从普通 Turn 终态卡片按需发送结构化本轮文件 | 功能契约 | 有效 | 被 [0027](0027-use-turn-diff-and-self-contained-file-cards.md)、[0046](0046-add-opt-in-binding-task-feedback.md)、[0047](0047-compose-typed-reply-cards-and-finalize-complete-goals.md)、[0053](0053-show-exact-turn-line-statistics-in-files.md)、[0056](0056-count-successful-patches-in-task-files.md)、[0065](0065-preview-local-images-in-result-markdown.md) 修订 |
| [0025](0025-use-turn-provenance-not-project-containment-for-files.md) | 本轮文件使用 Turn provenance，而不是 Project containment | 架构决策 | 有效 | 被 [0027](0027-use-turn-diff-and-self-contained-file-cards.md) 修订 |
| [0027](0027-use-turn-diff-and-self-contained-file-cards.md) | 以 Turn diff 补全本轮文件，并让新卡片自带文件清单 | 功能契约 | 有效 | 被 [0046](0046-add-opt-in-binding-task-feedback.md)、[0047](0047-compose-typed-reply-cards-and-finalize-complete-goals.md)、[0053](0053-show-exact-turn-line-statistics-in-files.md)、[0056](0056-count-successful-patches-in-task-files.md)、[0058](0058-use-page-selection-for-file-cards.md)、[0065](0065-preview-local-images-in-result-markdown.md) 修订 |
| [0046](0046-add-opt-in-binding-task-feedback.md) | 增加默认关闭的 Binding 任务反馈与有界进度卡 | 功能契约 | 有效 | 被 [0047](0047-compose-typed-reply-cards-and-finalize-complete-goals.md)、[0048](0048-integrate-side-turns-with-task-feedback-reply-cards.md)、[0051](0051-keep-lifecycle-reactions-and-make-pulse-optional.md)、[0063](0063-mention-task-initiators-in-terminal-results.md)、[0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md) 修订，[0107](0107-present-process-in-feishu-process-messages.md) 修订本条 |
| [0047](0047-compose-typed-reply-cards-and-finalize-complete-goals.md) | 组合类型化回复卡并只自动收尾完成的 Goal | 架构决策 | 有效 | 被 [0048](0048-integrate-side-turns-with-task-feedback-reply-cards.md)、[0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0053](0053-show-exact-turn-line-statistics-in-files.md)、[0063](0063-mention-task-initiators-in-terminal-results.md)、[0079](0079-deliver-partial-answers-with-existing-reply-presentation.md)、[0084](0084-separate-goal-controls-from-logical-turn-replies.md) 修订 |
| [0051](0051-keep-lifecycle-reactions-and-make-pulse-optional.md) | 始终反馈任务生命周期，只让执行中表情闪烁可选 | 功能契约 | 有效 |  |
| [0052](0052-project-safe-turn-activity-with-one-consumer.md) | 用单一消费链投影安全的 Turn Activity | 架构决策 | 有效 | 被 [0071](0071-answer-native-questions-through-binding-input.md)、[0072](0072-share-question-interaction-across-binding-and-side.md)、[0079](0079-deliver-partial-answers-with-existing-reply-presentation.md)、[0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md) 修订，[0107](0107-present-process-in-feishu-process-messages.md)、[0123](0123-read-side-terminals-from-the-public-stream.md) 修订本条 |
| [0053](0053-show-exact-turn-line-statistics-in-files.md) | 在 Files 模块展示 exact Turn 行数统计 | 功能契约 | 有效 | 被 [0056](0056-count-successful-patches-in-task-files.md) 修订 |
| [0056](0056-count-successful-patches-in-task-files.md) | 按成功 patch 累计本轮文件行数 | 功能契约 | 有效 |  |
| [0058](0058-use-page-selection-for-file-cards.md) | 文件卡片统一使用页码选择与跳转 | 功能契约 | 有效 |  |
| [0063](0063-mention-task-initiators-in-terminal-results.md) | 在任务结束时提及任务发起人 | 功能契约 | 有效 | 被 [0068](0068-run-saved-scheduled-plans-manually.md)、[0070](0070-schedule-inputs-in-existing-bindings.md)、[0115](0115-collaborate-with-other-bots-through-feishu-mentions.md)、[0123](0123-read-side-terminals-from-the-public-stream.md) 修订 |
| [0065](0065-preview-local-images-in-result-markdown.md) | 在结果正文中预览明确引用的本地图片 | 功能契约 | 有效 | 当前预览限额与失败提示见[工程设计](../design.md#最终正文中的本地图片) |
| [0079](0079-deliver-partial-answers-with-existing-reply-presentation.md) | 在现有回复形态中交付阶段性答案 | 架构决策 | 有效 | 被 [0084](0084-separate-goal-controls-from-logical-turn-replies.md) 修订，[0107](0107-present-process-in-feishu-process-messages.md)、[0123](0123-read-side-terminals-from-the-public-stream.md) 修订本条。2026-12-15 [修订](0079-deliver-partial-answers-with-existing-reply-presentation.md)：不带问题的 Codex 异步用户消息并入阶段性答案，任务 Result 不选择异步条目，终态补读只用 paginated 历史 |
| [0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md) | 用有界活动分段配置过程卡展示 | 功能契约 | 有效 | 被 [0087](0087-use-instance-progress-card-settings-for-missing-session-intent.md) 修订，[0107](0107-present-process-in-feishu-process-messages.md)、[0113](0113-switch-process-display-independently-of-reply-type.md) 修订本条 |
| [0087](0087-use-instance-progress-card-settings-for-missing-session-intent.md) | 未配置过程卡的会话使用实例级兜底 | 功能契约 | 有效 | [0107](0107-present-process-in-feishu-process-messages.md) 修订本条 |
| [0106](0106-present-each-physical-turn-as-one-feishu-presentation-turn.md) | 以飞书展示 Turn 统一各后端的回复展示 | 架构决策 | 有效 | [0107](0107-present-process-in-feishu-process-messages.md)、[0110](0110-withdraw-the-claude-code-backend.md)、[0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) 修订本条；Goal 按物理 Turn 展示的步骤不采用，见[接受说明](0106-present-each-physical-turn-as-one-feishu-presentation-turn.md) |
| [0107](0107-present-process-in-feishu-process-messages.md) | 用飞书过程消息作为展示 Turn 的第二种形态 | 架构决策 | 有效 | 修订 [0046](0046-add-opt-in-binding-task-feedback.md)、[0048](0048-integrate-side-turns-with-task-feedback-reply-cards.md)、[0052](0052-project-safe-turn-activity-with-one-consumer.md)、[0079](0079-deliver-partial-answers-with-existing-reply-presentation.md)、[0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md)、[0087](0087-use-instance-progress-card-settings-for-missing-session-intent.md)、[0106](0106-present-each-physical-turn-as-one-feishu-presentation-turn.md)，[0110](0110-withdraw-the-claude-code-backend.md)、[0113](0113-switch-process-display-independently-of-reply-type.md)、[0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md) 修订本条。2026-11-26 修订过程 ID 的归属，取消跨消息独占登记；2026-12-10 把 60 项窗口改为飞书单次更新上限的 50 个事件 |
| [0113](0113-switch-process-display-independently-of-reply-type.md) | 用独立开关控制过程展示，卡片生命周期与结束提及不变 | 架构决策 | 有效 | 修订 [0086](0086-configure-progress-card-presentation-with-bounded-activity-segments.md)、[0107](0107-present-process-in-feishu-process-messages.md) |
| [0108](0108-project-claude-activity-and-files-from-pinned-native-tool-frames.md) | 从固定版本的原生工具消息投影 Claude Activity 与 Files | 架构决策 | 已被 [0110](0110-withdraw-the-claude-code-backend.md) 取代 | 修订 [0105](0105-extend-backends-through-capabilities-and-shared-presentation.md) |
| [0109](0109-name-and-fork-exact-claude-sessions.md) | 通过精确的 Claude 会话元数据改名和创建持久分支 | 架构决策 | 已被 [0110](0110-withdraw-the-claude-code-backend.md) 取代 | 修订 [0105](0105-extend-backends-through-capabilities-and-shared-presentation.md) |

## 命令与 Skills

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0018](0018-remove-skills-command.md) | 删除 `/skills` 浏览命令，保留原生 Skill 调用 | 功能契约 | 有效 |  |

## 定时任务

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0061](0061-schedule-ordinary-threads-in-feishu-topics.md) | 在独立飞书话题中调度普通持久会话 | 架构决策 | 有效 | 被 [0063](0063-mention-task-initiators-in-terminal-results.md)、[0068](0068-run-saved-scheduled-plans-manually.md)、[0070](0070-schedule-inputs-in-existing-bindings.md)、[0075](0075-migrate-channel-databases-during-installation.md)、[0076](0076-separate-cli-installations-from-instance-data.md)、[0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md)、[0085](0085-manage-worktrees-independently-of-sessions.md)、[0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md)、[0102](0102-record-agent-self-assessment-for-scheduled-topic-runs.md) 修订 |
| [0068](0068-run-saved-scheduled-plans-manually.md) | 通过现有调度链路手动执行已保存的计划 | 功能契约 | 有效 | 被 [0070](0070-schedule-inputs-in-existing-bindings.md)、[0073](0073-create-sessions-from-chat-defaults.md)、[0075](0075-migrate-channel-databases-during-installation.md)、[0104](0104-host-native-agent-backends-per-instance.md) 修订 |
| [0070](0070-schedule-inputs-in-existing-bindings.md) | 定时向原会话提交普通输入 | 架构决策 | 有效 | 被 [0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md)、[0126](0126-read-group-history-on-demand-instead-of-catch-up.md) 修订 |
| [0102](0102-record-agent-self-assessment-for-scheduled-topic-runs.md) | 定时新话题会话由 Agent 自评任务是否达成 | 架构决策 | 有效 | 修订 [0008](0008-use-python-sdk-for-native-turn-control.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md) |

## Admin Web 与 Project 管理

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0031](0031-add-in-process-admin-web-control-plane.md) | 引入进程内 Admin Web 管理控制面 | 架构决策 | 有效 | 被 [0037](0037-reconcile-native-thread-delete-with-a-thin-gap-adapter.md)、[0049](0049-bound-turn-observation-and-delegate-thread-removal.md)、[0054](0054-allow-admin-to-delete-exact-materialized-sessions.md)、[0057](0057-run-manual-admin-upgrades-through-the-shared-installer.md)、[0060](0060-delete-projects-with-exact-session-inventory.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0067](0067-name-threads-with-private-ephemeral-forks.md)、[0068](0068-run-saved-scheduled-plans-manually.md)、[0073](0073-create-sessions-from-chat-defaults.md)、[0074](0074-deploy-independent-instances-by-root.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md)、[0080](0080-authenticate-admins-with-feishu-identities.md)、[0096](0096-read-admin-conversations-through-summary-turn-pages.md)、[0100](0100-batch-archive-and-delete-selected-admin-sessions.md) 修订 |
| [0054](0054-allow-admin-to-delete-exact-materialized-sessions.md) | 允许 Admin 删除 exact materialized 会话 | 功能契约 | 有效 | 被 [0060](0060-delete-projects-with-exact-session-inventory.md)、[0100](0100-batch-archive-and-delete-selected-admin-sessions.md) 修订 |
| [0057](0057-run-manual-admin-upgrades-through-the-shared-installer.md) | 通过共享安装器执行管理页手动升级 | 功能契约 | 有效 | 被 [0059](0059-support-explicit-admin-service-restart.md)、[0074](0074-deploy-independent-instances-by-root.md)、[0075](0075-migrate-channel-databases-during-installation.md)、[0076](0076-separate-cli-installations-from-instance-data.md) 修订 |
| [0059](0059-support-explicit-admin-service-restart.md) | 通过同一部署执行者支持管理页独立重启 | 功能契约 | 有效 | 被 [0074](0074-deploy-independent-instances-by-root.md)、[0075](0075-migrate-channel-databases-during-installation.md)、[0076](0076-separate-cli-installations-from-instance-data.md) 修订 |
| [0060](0060-delete-projects-with-exact-session-inventory.md) | 按精确会话清单删除 Project | 架构决策 | 有效 | 被 [0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0078](0078-fork-persistent-sessions-and-trust-native-lifecycle-results.md)、[0100](0100-batch-archive-and-delete-selected-admin-sessions.md)、[0104](0104-host-native-agent-backends-per-instance.md) 修订 |
| [0080](0080-authenticate-admins-with-feishu-identities.md) | 用飞书身份登录并维护实例管理员 | 架构决策 | 有效 | 被 [0091](0091-load-admin-user-credentials-on-demand.md)、[0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md)、[0104](0104-host-native-agent-backends-per-instance.md)、[0128](0128-let-agents-manage-sessions-with-approved-limited-admin-sessions.md) 修订 |
| [0091](0091-load-admin-user-credentials-on-demand.md) | 按用户独立存储并按需读取 Admin 飞书凭证 | 架构决策 | 有效 |  |
| [0089](0089-browse-current-project-files-through-admin.md) | Admin 按需查看 Project 当前目录中的文件 | 架构决策 | 有效 | 被 [0095](0095-show-uncommitted-changes-against-head-in-project-files.md)、[0098](0098-open-answer-file-links-in-directory-roots.md) 修订 |
| [0095](0095-show-uncommitted-changes-against-head-in-project-files.md) | Admin 文件查看显示相对 HEAD 的未提交变更 | 架构决策 | 有效 |  |
| [0096](0096-read-admin-conversations-through-summary-turn-pages.md) | Admin 按轮分页查看只读对话记录 | 架构决策 | 有效 | 被 [0101](0101-show-session-agent-inputs-that-start-admin-conversation-turns.md)、[0116](0116-integrate-antigravity-over-acp-v1-as-a-session-stream-backend.md)、[0119](0119-slim-input-wrappers-with-evaluated-parity.md) 修订 |
| [0098](0098-open-answer-file-links-in-directory-roots.md) | Admin 对话记录中的本地文件链接按所在目录只读打开 | 架构决策 | 有效 | |
| [0100](0100-batch-archive-and-delete-selected-admin-sessions.md) | Admin 普通会话按当前页勾选批量归档与删除 | 架构决策 | 有效 | 修订 [0031](0031-add-in-process-admin-web-control-plane.md)、[0054](0054-allow-admin-to-delete-exact-materialized-sessions.md)、[0060](0060-delete-projects-with-exact-session-inventory.md)；被 [0128](0128-let-agents-manage-sessions-with-approved-limited-admin-sessions.md) 修订 |
| [0128](0128-let-agents-manage-sessions-with-approved-limited-admin-sessions.md) | Agent 经管理员临时授权，用受限 Admin 会话管理普通会话 | 架构决策 | 有效 | 修订 [0080](0080-authenticate-admins-with-feishu-identities.md)、[0100](0100-batch-archive-and-delete-selected-admin-sessions.md) |
| [0101](0101-show-session-agent-inputs-that-start-admin-conversation-turns.md) | Admin 对话记录显示开启本轮的会话协作来信 | 架构决策 | 有效 | 修订 [0083](0083-page-native-session-history-through-a-narrow-read-adapter.md)、[0096](0096-read-admin-conversations-through-summary-turn-pages.md) |

## 数据、凭据与服务环境

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0022](0022-load-account-shell-environment-at-service-start.md) | 每次服务启动时加载账号 Shell 环境 | 架构决策 | 有效 |  |
| [0023](0023-keep-service-environment-authoritative-for-tools.md) | 让服务启动环境成为工具子进程的基线 | 架构决策 | 有效 | 被 [0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0081](0081-coordinate-ordinary-sessions-with-native-external-messages.md)、[0114](0114-link-work-items-to-ordinary-sessions.md) 修订 |
| [0066](0066-share-lark-app-credentials-with-optional-cli.md) | 用单一应用凭据文件与可选 Lark CLI 共享机器人身份 | 架构决策 | 有效 | 被 [0074](0074-deploy-independent-instances-by-root.md)、[0080](0080-authenticate-admins-with-feishu-identities.md) 修订 |
| [0075](0075-migrate-channel-databases-during-installation.md) | 在安装事务中维护 Channel 数据库的前向迁移 | 架构决策 | 有效 | 被 [0076](0076-separate-cli-installations-from-instance-data.md) 修订 |

## Channel 准入

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0092](0092-restrict-execution-to-enabled-group-chats-on-demand.md) | 按需限制机器人只在已启用的群聊中执行 | 架构决策 | 有效 | 被 [0104](0104-host-native-agent-backends-per-instance.md) 修订 |

## 安装、部署与发布

| ADR | 标题 | 类型 | 状态 | 修订 |
| --- | --- | --- | --- | --- |
| [0032](0032-use-single-user-product-root.md) | 使用单一用户产品根 | 架构决策 | 有效 | 被 [0066](0066-share-lark-app-credentials-with-optional-cli.md)、[0074](0074-deploy-independent-instances-by-root.md) 修订 |
| [0033](0033-use-official-sdk-for-feishu-app-onboarding.md) | 使用官方 SDK 完成飞书应用初始化 | 架构决策 | 有效 | 被 [0035](0035-gate-activation-on-effective-feishu-permissions.md)、[0041](0041-separate-published-release-and-source-install.md)、[0044](0044-decouple-existing-app-repair-from-terminal-input.md)、[0045](0045-model-chat-info-as-an-alternative-scope-requirement.md)、[0062](0062-decouple-initial-app-onboarding-from-terminal-input.md)、[0066](0066-share-lark-app-credentials-with-optional-cli.md) 修订 |
| [0034](0034-support-macos-with-a-user-launchagent.md) | 使用用户级 LaunchAgent 支持 macOS | 架构决策 | 有效 | 被 [0041](0041-separate-published-release-and-source-install.md)、[0057](0057-run-manual-admin-upgrades-through-the-shared-installer.md)、[0061](0061-schedule-ordinary-threads-in-feishu-topics.md)、[0074](0074-deploy-independent-instances-by-root.md)、[0075](0075-migrate-channel-databases-during-installation.md)、[0076](0076-separate-cli-installations-from-instance-data.md) 修订。2026-12-24 起不再支持 Intel Mac |
| [0035](0035-gate-activation-on-effective-feishu-permissions.md) | 激活前校验飞书租户权限并复用官方已有应用选择 | 功能契约 | 有效 | 被 [0044](0044-decouple-existing-app-repair-from-terminal-input.md)、[0045](0045-model-chat-info-as-an-alternative-scope-requirement.md)、[0062](0062-decouple-initial-app-onboarding-from-terminal-input.md)、[0066](0066-share-lark-app-credentials-with-optional-cli.md) 修订 |
| [0041](0041-separate-published-release-and-source-install.md) | 分离已发布 Release 安装与源码安装 | 架构决策 | 有效 | 被 [0042](0042-reuse-main-qualification-for-release.md)、[0057](0057-run-manual-admin-upgrades-through-the-shared-installer.md)、[0062](0062-decouple-initial-app-onboarding-from-terminal-input.md)、[0076](0076-separate-cli-installations-from-instance-data.md) 修订 |
| [0042](0042-reuse-main-qualification-for-release.md) | 正式发布复用 main 代码资格 | 架构决策 | 有效 | 被 [0043](0043-remove-redundant-release-approval.md) 修订 |
| [0043](0043-remove-redundant-release-approval.md) | 移除冗余的正式发布人工审批 | 功能契约 | 有效 | 被 [0050](0050-agent-executed-release-chain.md) 修订 |
| [0044](0044-decouple-existing-app-repair-from-terminal-input.md) | 将已有飞书应用补权与终端输入解耦 | 功能契约 | 有效 | 被 [0062](0062-decouple-initial-app-onboarding-from-terminal-input.md) 修订 |
| [0045](0045-model-chat-info-as-an-alternative-scope-requirement.md) | 将群信息权限建模为等价 scope 能力 | 功能契约 | 有效 |  |
| [0050](0050-agent-executed-release-chain.md) | 由脚本在维护者指令后执行发布全链 | 功能契约 | 有效 | 被 [0076](0076-separate-cli-installations-from-instance-data.md)、[0103](0103-classify-release-verification-by-changed-area.md) 修订 |
| [0062](0062-decouple-initial-app-onboarding-from-terminal-input.md) | 将首次飞书应用初始化与终端输入解耦 | 功能契约 | 有效 | 被 [0066](0066-share-lark-app-credentials-with-optional-cli.md)、[0076](0076-separate-cli-installations-from-instance-data.md)、[0080](0080-authenticate-admins-with-feishu-identities.md)、[0104](0104-host-native-agent-backends-per-instance.md) 修订 |
| [0074](0074-deploy-independent-instances-by-root.md) | 按根目录部署独立实例，继续共享 Codex 用户状态 | 架构决策 | 有效 | 被 [0076](0076-separate-cli-installations-from-instance-data.md)、[0080](0080-authenticate-admins-with-feishu-identities.md)、[0104](0104-host-native-agent-backends-per-instance.md) 修订 |
| [0076](0076-separate-cli-installations-from-instance-data.md) | 用普通 Python CLI 分发程序，以实例启动负责数据准入 | 架构决策 | 有效 | 被 [0080](0080-authenticate-admins-with-feishu-identities.md)、[0104](0104-host-native-agent-backends-per-instance.md) 修订。2026-12-24 取消 uv tool 的版本门禁。2026-12-24 包管理器失败后，确认虚拟环境未变且仍是原版本时恢复原运行实例 |
| [0103](0103-classify-release-verification-by-changed-area.md) | 按发布范围内的变更确定验收要求 | 架构决策 | 有效 | 修订 [0050](0050-agent-executed-release-chain.md) |

## 统计

共 127 个 ADR：架构决策 94 个，功能契约 31 个，升级记录 2 个；其中 116 个有效，11 个已被取代。

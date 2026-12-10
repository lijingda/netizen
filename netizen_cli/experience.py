"""Map Feishu text into model-visible prompts or client-only controls."""

from __future__ import annotations

import shlex
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum

from .backends import BackendPolicy, CapabilityItem, OperationId, OPERATIONS, command_operation
from .domain import (
    ChannelInteraction,
    ControlIntent,
    ControlName,
    FeishuScope,
    NativeCapability,
    PromptInput,
)
from .skill_references import InvalidSkillReference, parse_skill_references


class InvalidInteraction(ValueError):
    pass


class CommandOwner(str, Enum):
    CHANNEL = "channel"
    NATIVE_THREAD = "native-thread"
    HYBRID = "hybrid"
    HOST = "host"


class CommandGroup(str, Enum):
    START = "开始与设置"
    TASK = "任务操作"
    SESSION = "会话管理"


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    intent: ControlName | None
    owner: CommandOwner
    usage: str
    summary: str
    aliases: tuple[str, ...] = ()
    unavailable_reason: str | None = None
    group: CommandGroup = CommandGroup.TASK

    @property
    def requires(self) -> NativeCapability | None:
        operation = command_operation(self.name)
        return OPERATIONS[operation].command_probe if operation is not None else None

    def has_capability(self, policy: BackendPolicy, capabilities: Collection[NativeCapability]) -> bool:
        operation = command_operation(self.name)
        if operation is None:
            return True
        probe = self.requires
        return policy.provider_for(operation, "command") is not None and (probe is None or probe in capabilities)


COMMAND_SPECS = (
    CommandSpec(
        "fork", ControlName.FORK, CommandOwner.HYBRID, "/fork",
        "从当前空闲会话另建普通话题，继承上下文并共享项目文件",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "new",
        ControlName.NEW,
        CommandOwner.HYBRID,
        "/new",
        "选择项目并创建会话；创建后发送任务即可开始",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "config",
        ControlName.CONFIG,
        CommandOwner.NATIVE_THREAD,
        "/config",
        "{config_fields}",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "projects",
        ControlName.PROJECTS,
        CommandOwner.CHANNEL,
        "/projects",
        "添加、启用和管理项目（任务使用的工作目录）",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "defaults",
        ControlName.DEFAULTS,
        CommandOwner.CHANNEL,
        "/defaults",
        "查看和设置当前聊天的默认会话配置；无当前会话时自动创建",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "admin",
        ControlName.ADMIN,
        CommandOwner.CHANNEL,
        "/admin",
        "查看当前实例的管理地址和根目录；无需创建会话",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "enable", ControlName.ENABLE, CommandOwner.CHANNEL, "/enable",
        "启用本群（仅实例管理员）",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "help",
        ControlName.HELP,
        CommandOwner.CHANNEL,
        "/help",
        "显示本帮助",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "usage",
        ControlName.USAGE,
        CommandOwner.HYBRID,
        "/usage",
        "查看共享 Codex 账号的剩余额度和重置时间；无需创建会话",
        unavailable_reason="当前 SDK/App Server 的账号额度查询兼容契约未通过",
        group=CommandGroup.START,
    ),
    CommandSpec(
        "status",
        ControlName.STATUS,
        CommandOwner.HYBRID,
        "/status",
        "查看当前项目、Git 分支、会话、任务状态{context_usage}",
    ),
    CommandSpec(
        "stop",
        ControlName.STOP,
        CommandOwner.HYBRID,
        "/stop",
        "{stop_scope}",
    ),
    CommandSpec(
        "side",
        ControlName.SIDE,
        CommandOwner.HYBRID,
        "/side [首轮问题]",
        "从当前会话另开临时分支话题；话题内用 `/side close` 结束",
        unavailable_reason=(
            "当前 SDK/App Server 的 Side Thread 兼容契约未通过"
        ),
    ),
    CommandSpec(
        "goal",
        ControlName.GOAL,
        CommandOwner.NATIVE_THREAD,
        "/goal [目标|pause|resume|clear]",
        "不带参数查看当前目标；输入目标启动持续执行，或用子命令暂停、恢复、清除",
        unavailable_reason=(
            "当前 SDK/App Server 的 Goal 兼容契约未通过"
        ),
    ),
    CommandSpec(
        "cron",
        ControlName.CRON,
        CommandOwner.CHANNEL,
        "/cron",
        "管理定时任务：新建、修改、启停、删除和最近执行",
    ),
    CommandSpec(
        "sessions",
        ControlName.SESSIONS,
        CommandOwner.HYBRID,
        "/sessions [archived]",
        "列出当前聊天或话题的普通会话；加 `archived` 查看已归档会话",
        aliases=("threads",),
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "resume",
        ControlName.RESUME,
        CommandOwner.HYBRID,
        "/resume <会话短 ID>",
        "切换到已有会话；短 ID 可在 `/sessions` 查看",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "rename",
        ControlName.RENAME,
        CommandOwner.NATIVE_THREAD,
        "/rename [名称]",
        "重命名当前会话",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "compact",
        ControlName.COMPACT,
        CommandOwner.NATIVE_THREAD,
        "/compact",
        "压缩当前空闲会话的上下文",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "release",
        ControlName.RELEASE,
        CommandOwner.NATIVE_THREAD,
        "/release",
        "释放当前空闲会话的连接；会话和历史保留，之后仍可继续",
        unavailable_reason="当前 SDK/App Server 的 Thread 订阅释放契约未通过",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "archive",
        ControlName.ARCHIVE,
        CommandOwner.HYBRID,
        "/archive",
        "归档当前会话；归档后可以恢复",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "unarchive",
        ControlName.UNARCHIVE,
        CommandOwner.HYBRID,
        "/unarchive <会话短 ID>",
        "恢复已归档会话并切换到它",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "delete",
        ControlName.DELETE,
        CommandOwner.HYBRID,
        "/delete",
        "永久删除当前会话及其 {backend} 历史",
        group=CommandGroup.SESSION,
    ),
    CommandSpec(
        "plan",
        None,
        CommandOwner.NATIVE_THREAD,
        "/plan [prompt]",
        "切换 Codex Plan 模式",
        unavailable_reason="飞书中不提供 Plan 模式切换",
    ),
    CommandSpec(
        "apps",
        None,
        CommandOwner.NATIVE_THREAD,
        "/apps",
        "发现并选择 Codex App",
        unavailable_reason="飞书中不提供 App 选择器",
    ),
    CommandSpec(
        "copy",
        None,
        CommandOwner.HOST,
        "/copy",
        "复制宿主界面的最新输出",
        unavailable_reason="请使用飞书的复制功能",
    ),
    CommandSpec(
        "vim",
        None,
        CommandOwner.HOST,
        "/vim",
        "切换 CLI 输入模式",
        unavailable_reason="飞书中不提供终端输入模式",
    ),
    CommandSpec(
        "theme",
        None,
        CommandOwner.HOST,
        "/theme",
        "设置宿主界面主题",
        unavailable_reason="飞书中不提供终端主题设置",
    ),
    CommandSpec(
        "exit",
        None,
        CommandOwner.HOST,
        "/exit",
        "退出宿主应用",
        aliases=("quit",),
        unavailable_reason="飞书命令不能退出宿主应用",
    ),
)


_COMMANDS: dict[str, CommandSpec] = {
    token: spec
    for spec in COMMAND_SPECS
    for token in (spec.name, *spec.aliases)
}

_CONFIG_ALIASES = frozenset({"model", "effort", "fast"})


def _command_error(
    reason: str,
    *,
    spec: CommandSpec | None = None,
) -> InvalidInteraction:
    parts = [reason]
    if spec is not None:
        parts.append(f"用法：{spec.usage}。")
    parts.append("发送 /help 查看快速开始和可用命令。")
    return InvalidInteraction(" ".join(parts))


def require_command(policy: BackendPolicy, name: str, *, archived: bool = False) -> None:
    refusal = policy.command_refusal(name, archived=archived)
    if refusal:
        raise InvalidInteraction(refusal)


def parse_message(
    *,
    scope: FeishuScope,
    message_id: str,
    sender_id: str,
    text: str,
    available_capabilities: Collection[NativeCapability] = (),
    policy: BackendPolicy = BackendPolicy("codex"),
) -> ChannelInteraction:
    capabilities = frozenset(available_capabilities)
    body = text.strip()
    if not body:
        raise _command_error("消息内容为空。")
    if body.startswith("//"):
        return PromptInput(scope, message_id, sender_id, body[1:])
    if not body.startswith("/"):
        try:
            skill_names = parse_skill_references(body)
        except InvalidSkillReference as error:
            raise InvalidInteraction(str(error)) from error
        if skill_names and not policy.allows(OperationId.SKILLS):
            raise InvalidInteraction(policy.refusal(OPERATIONS[OperationId.SKILLS].label))
        if skill_names and NativeCapability.SKILLS not in capabilities:
            raise InvalidInteraction(
                "当前 Codex Skills 发现功能不可用，$skill 引用未执行。"
            )
        return PromptInput(scope, message_id, sender_id, body, skill_names)
    if body == "/":
        require_command(policy, "menu")
        return ControlIntent(scope, message_id, sender_id, ControlName.MENU)

    raw_parts = body[1:].lstrip().split(maxsplit=1)
    raw_spec = _COMMANDS.get(raw_parts[0].lower()) if raw_parts else None
    checked_command = False
    if raw_parts:
        name = raw_spec.name if raw_spec else raw_parts[0].lower()
        if raw_spec is not None or name in {*_CONFIG_ALIASES, "speed"}:
            require_command(policy, name, archived=len(raw_parts) > 1)
            checked_command = True
    if (
        raw_spec is not None
        and raw_spec.intent is ControlName.NEW
        and len(raw_parts) == 2
    ):
        # `/new` is deliberately card-only. Reject the raw tail before shlex
        # so quoted and even unterminated-quote variants all receive the same
        # migration result and can never reach a mutating ControlIntent.
        raise InvalidInteraction(
            "快捷创建已下线，请发送 /new 并在卡片中选择。"
        )
    if raw_spec is not None and raw_spec.intent in {
        ControlName.GOAL,
        ControlName.SIDE,
    }:
        # Goal objectives and Side first prompts are free-form text, so quotes
        # in the tail are data;
        # only the command head participates in command parsing.
        tokens = [raw_parts[0]]
    else:
        try:
            tokens = shlex.split(body[1:])
        except ValueError as error:
            raise _command_error(
                "命令格式错误：请补全成对引号，并检查末尾的反斜杠。",
                spec=raw_spec,
            ) from error
    if not tokens:
        require_command(policy, "menu")
        return ControlIntent(scope, message_id, sender_id, ControlName.MENU)
    spec = _COMMANDS.get(tokens[0].lower())
    if not checked_command:
        head = tokens[0].lower()
        if spec is not None or head in {*_CONFIG_ALIASES, "speed"}:
            require_command(policy, spec.name if spec else head, archived=len(tokens) > 1)
    if spec is None:
        unavailable = tokens[0].lower()
        if unavailable == "project":
            raise _command_error(
                "项目通过 /projects 添加或启用；准备好项目后，发送 /new 创建会话。"
                "本条消息未执行。"
            )
        if unavailable == "model" and len(tokens) == 1 and not policy.allows(OperationId.STORED_MODEL):
            return ControlIntent(scope, message_id, sender_id, ControlName.CONFIG)
        if unavailable in _CONFIG_ALIASES:
            raise _command_error(
                "Model / Effort / Speed 不提供独立命令，请统一使用 /config。"
            )
        raise _command_error(f"未知命令：/{tokens[0]}，本条消息未执行。")
    if spec.intent is None:
        assert spec.unavailable_reason is not None
        raise InvalidInteraction(
            f"/{spec.name} 尚未开放：{spec.unavailable_reason}，本条消息未执行。"
        )
    if not spec.has_capability(policy, capabilities):
        assert spec.unavailable_reason is not None
        close = policy.declaration.close_on_release if spec.intent is ControlName.RELEASE else None
        reason = close.unavailable_reason if close is not None else spec.unavailable_reason
        raise InvalidInteraction(
            f"/{spec.name} 尚未开放：{reason}，本条消息未执行。"
        )
    name = spec.intent
    assert name is not None
    arguments = tuple(tokens[1:])
    if name in {ControlName.GOAL, ControlName.SIDE}:
        # Goal objective and Side first prompt are free-form user text, not a
        # shell argv. Preserve the
        # tail (including internal whitespace and quoting) instead of rebuilding
        # it from shlex tokens. Control words remain ordinary one-word tails.
        arguments = (raw_parts[1],) if len(raw_parts) == 2 else ()
    elif name is ControlName.RENAME and len(tokens) > 1:
        arguments = (" ".join(tokens[1:]),)
    try:
        _validate_arguments(name, arguments)
    except InvalidInteraction as error:
        if name is ControlName.NEW:
            raise
        raise _command_error(str(error), spec=spec) from error
    return ControlIntent(scope, message_id, sender_id, name, arguments)


def _validate_arguments(name: ControlName, arguments: tuple[str, ...]) -> None:
    expected = {
        ControlName.MENU: 0,
        ControlName.NEW: 0,
        ControlName.SIDE: None,
        ControlName.CONFIG: 0,
        ControlName.DEFAULTS: 0,
        ControlName.COMPACT: 0,
        ControlName.PROJECTS: 0,
        ControlName.CRON: 0,
        ControlName.SESSIONS: None,
        ControlName.RESUME: 1,
        ControlName.RENAME: None,
        ControlName.ARCHIVE: 0,
        ControlName.DELETE: 0,
        ControlName.UNARCHIVE: 1,
        ControlName.STOP: 0,
        ControlName.RELEASE: 0,
        ControlName.STATUS: 0,
        ControlName.USAGE: 0,
        ControlName.FORK: 0,
        ControlName.ADMIN: 0,
        ControlName.ENABLE: 0,
        ControlName.GOAL: None,
        ControlName.HELP: 0,
    }[name]
    if name is ControlName.SIDE and len(arguments) in {0, 1}:
        if arguments:
            value = arguments[0].strip()
            if not value:
                raise InvalidInteraction("Side 首轮问题不能为空。")
            if len(value) > 4_000:
                raise InvalidInteraction("Side 首轮问题不能超过 4000 个字符。")
        return
    if name is ControlName.SESSIONS and (
        not arguments
        or (
            len(arguments) == 1
            and arguments[0].lower() == "archived"
        )
    ):
        return
    if name is ControlName.RENAME and len(arguments) in {0, 1}:
        if arguments:
            value = arguments[0].strip()
            if not value:
                raise InvalidInteraction("会话名称不能为空。")
            if len(value) > 120:
                raise InvalidInteraction("会话名称不能超过 120 个字符。")
        return
    if name is ControlName.GOAL and len(arguments) in {0, 1}:
        if arguments:
            value = arguments[0].strip()
            if not value:
                raise InvalidInteraction("目标内容不能为空。")
            if len(value) > 4_000:
                raise InvalidInteraction("Goal objective 不能超过 4000 个字符。")
            try:
                skill_names = parse_skill_references(value)
            except InvalidSkillReference as error:
                raise InvalidInteraction(str(error)) from error
            if skill_names:
                raise InvalidInteraction(
                    "当前尚未验证 Goal objective 中的 $skill 语义；"
                    "请先用普通消息调用 Skill。"
                )
        return
    if expected is not None and len(arguments) == expected:
        return
    if name is ControlName.NEW:
        raise InvalidInteraction(
            "快捷创建已下线，请发送 /new 并在卡片中选择。"
        )
    if expected == 0:
        raise InvalidInteraction(f"/{name.value} 不接受参数。")
    raise InvalidInteraction("命令参数不正确。")


def command_help(
    available_capabilities: Collection[NativeCapability] = (), *, policy: BackendPolicy = BackendPolicy("codex"),
) -> str:
    capabilities = frozenset(available_capabilities)
    available = tuple(
        spec
        for spec in COMMAND_SPECS
        if spec.intent is not None and policy.command_refusal(spec.name) is None
        and spec.has_capability(policy, capabilities)
    )
    lines = [
        "### 快速开始",
        "",
        "1. **创建会话**：发送 `/new`，在卡片中选择项目并创建会话。",
        "2. **发送任务**：创建成功后，直接发送任务，例如：介绍一下这个项目。",
        "",
        "**没有可选项目？** 先用 `/projects` 添加或启用项目（任务使用的工作目录）。",
        "",
        "**已有会话？** 发送 `/sessions` 查看并切换，继续之前的工作。",
    ]
    fields: list[str] = []
    if policy.supports(CapabilityItem.MODEL_APPLY) or policy.supports(CapabilityItem.MODEL_INTENT):
        fields.extend(("模型", "思考强度"))
    if policy.supports(CapabilityItem.SPEED):
        fields.append("速度")
    fields.append("任务反馈")
    if policy.supports(CapabilityItem.CATCH_UP):
        fields.append("群聊消息范围")
    config = "调整当前会话的" + "、".join(fields[:-1]) + ("和" if len(fields) > 1 else "") + fields[-1]
    if policy.supports(CapabilityItem.MODEL_INTENT):
        config += "，后续新任务生效"
    for group in CommandGroup:
        entries = tuple(spec for spec in available if spec.group is group)
        if entries:
            lines.extend(("", "---", "", f"### {group.value}", ""))
            for spec in entries:
                usage = spec.usage
                summary = spec.summary.format(backend=policy.display_name, config_fields=config,
                    stop_scope=policy.declaration.stop_scope.summary,
                    context_usage="和上下文用量" if policy.supports(CapabilityItem.CONTEXT_USAGE) else "")
                if spec.intent is ControlName.SESSIONS and not policy.supports(CapabilityItem.ARCHIVED_DIRECTORY):
                    usage, summary = "/sessions", "列出当前聊天或话题的普通会话"
                if spec.intent is ControlName.RELEASE and policy.declaration.close_on_release is not None:
                    summary = policy.declaration.close_on_release.summary
                lines.append(f"- `{usage}` — {summary}")
    lines.extend(
        (
            "",
            "---",
            "",
            "### 使用提示",
            "",
            "- **群聊**：群主线和群话题中的每条消息都需要 @机器人；单聊及单聊话题无需 @。",
            *(("- **补充任务**：普通任务执行中继续发消息，会补充到当前任务，不会排队成下一轮。",) if policy.supports(CapabilityItem.STEER) else ()),
            "- **发送斜杠**：用 `//` 开头可把首个 `/` 作为普通消息发送。",
            *((f"- **发送图片**：普通图片和富文本图片可直接发送，也可随逐条引用一起交给 {policy.display_name}。",) if policy.supports(CapabilityItem.IMAGE_INPUT) else ()),
        )
    )
    return "\n".join(lines)


def side_command_help(
    *, requires_mention: bool, policy: BackendPolicy = BackendPolicy("codex"),
    available_capabilities: Collection[NativeCapability] = (),
) -> str:
    lines = [
        "### Side 话题帮助",
        "",
        "当前是多轮 Side 话题。**直接发送消息**即可开始新任务；"
        "任务执行中发送的消息会补充到当前任务。",
        "",
        "---",
        "",
        "### 可用操作",
        "",
        "- `/status` — 查看 Side 状态",
        "- `/stop` — 只中断当前 Side 任务，Side 仍可继续",
        "- `/side close` — 结束当前 Side 话题，结束后不能继续",
        "- `/admin` — 查看当前实例的管理地址和根目录",
        *(
            ["- `/usage` — 查看共享 Codex 账号的剩余额度和重置时间"]
            if policy.allows(OperationId.USAGE) and NativeCapability.ACCOUNT_RATE_LIMITS in available_capabilities else []
        ),
        "- `/help` 或 `/` — 显示本帮助",
        "",
        "---",
        "",
        "### 使用提示",
        "",
    ]
    if requires_mention:
        lines.append("- **群聊**：本群 Side 话题中的每条消息都需要 @机器人。")
    else:
        lines.append("- **单聊**：本单聊 Side 话题无需 @机器人。")
    lines.append("- **发送斜杠**：用 `//` 开头可把首个 `/` 作为普通消息发送。")
    return "\n".join(lines)

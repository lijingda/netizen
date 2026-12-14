"""Native backend identifiers supported by this program version."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .runtime.contracts import ReleaseDisposition, StopDisposition

from .domain import NativeCapability
from .management_errors import ManagementError

BackendId = Literal["codex", "agy"]
Surface = Literal["command", "card", "api"]
DEFAULT_BACKEND: Literal["codex"] = "codex"
KNOWN_BACKENDS: tuple[BackendId, ...] = (DEFAULT_BACKEND, "agy")


class BackendError(ValueError):
    pass


def instance_backend(instance: Mapping[str, object]) -> BackendId:
    value = instance.get("backend", DEFAULT_BACKEND)
    if not isinstance(value, str) or value not in KNOWN_BACKENDS:
        raise BackendError(
            f"invalid instance.backend ({type(value).__name__}). "
            f"This program version supports only: {', '.join(KNOWN_BACKENDS)}"
        )
    return value


class BackendUnsupported(ManagementError):
    """A stable application gap shared by all transports."""

    code = "backend_unsupported"

    def __init__(self, feature: str, *, detail: str | None = None) -> None:
        super().__init__(detail or f"当前实例不支持【{feature}】。")


class Provider(Enum):
    REPLY_PROGRESS = "reply-progress"
    HOST = "host"
    ORDINARY = "ordinary"
    CODEX_RUNTIME = "codex-runtime"
    SESSION_DELETE = "session-delete"
    SESSION_RELEASE = "session-release"
    COMPACTION = "compaction"
    QUOTA = "quota"
    SCHEDULER = "scheduler"
    MODEL_SETTINGS = "model-settings"
    STORED_MODELS = "stored-models"
    ARCHIVED_DIRECTORY = "archived-directory"
    CONVERSATION_RECORDS = "conversation-records"
    TITLE_WRITER = "title-writer"
    PERSISTENT_FORK = "persistent-fork"
    NAME_GENERATOR = "name-generator"


class CapabilityItem(str, Enum):
    """An independently declared backend capability, separate from a live SDK probe."""

    STEER = "steer"
    IMAGE_INPUT = "image-input"
    CATCH_UP = "catch-up"
    MODEL_STATUS = "model-status"
    CONTEXT_USAGE = "context-usage"
    BACKGROUND_WORK = "background-work"
    SUBSCRIPTION_STATUS = "subscription-status"
    ACTIVE_DIRECTORY = "active-directory"
    ARCHIVED_DIRECTORY = "archived-directory"
    SESSION_SUMMARY = "session-summary"
    DIRECTORY_SEARCH = "directory-search"
    DIRECTORY_SORT = "directory-sort"
    CONVERSATION_RECORDS = "conversation-records"
    ARCHIVE = "archive"
    RESTORE = "restore"
    DELETE = "delete"
    RENAME = "rename"
    GENERATE_NAME = "generate-name"
    FORK = "fork"
    RELEASE = "release"
    MODEL_APPLY = "model-apply"
    MODEL_INTENT = "model-intent"
    SPEED = "speed"
    COMPACT = "compact"
    GOAL = "goal"
    SIDE = "side"
    QUOTA = "quota"
    SKILL_ROOT = "skill-root"
    EXPLICIT_SKILL = "explicit-skill"
    ACTIVITY = "activity"
    PARTIAL_ANSWER = "partial-answer"
    TURN_FILES = "turn-files"
    QUESTIONS = "questions"
    BLOCKING_REQUESTS = "blocking-requests"
    SILENCE = "silence"
    SCHEDULE_BINDING = "schedule-binding"
    SCHEDULE_TOPIC = "schedule-topic"
    COLLABORATION_DISCOVERY = "collaboration-discovery"
    COLLABORATION_READ = "collaboration-read"
    COLLABORATION_CREATE = "collaboration-create"
    COLLABORATION_SEND = "collaboration-send"
    WORK_ITEM_TOOLS = "work-item-tools"
    WORKTREES = "worktrees"
    PROJECT_DELETE = "project-delete"


@dataclass(frozen=True, slots=True)
class DeleteEffects:
    """Native consequences the user should confirm before deleting a session."""

    descendants: bool = False
    history_client: str | None = None
    stops_tasks: bool = False
    unavailable_reason: str = "原生会话删除能力不可用"
    activity_notice: str | None = None


@dataclass(frozen=True, slots=True)
class SessionCloseOnRelease:
    """User-visible effects when explicit release closes native background work."""

    label: str = "关闭会话连接"
    confirmation: str = "关闭当前会话连接会停止该会话的后台工作。会话和历史保留。"
    summary: str = "关闭空闲会话的连接并停止其后台工作；会话和历史保留，之后仍可继续"
    unavailable_reason: str = "当前原生会话关闭能力不可用"

    def result(self, disposition: "ReleaseDisposition") -> str:
        from .runtime.contracts import ReleaseDisposition

        return {
            ReleaseDisposition.NOT_MATERIALIZED: "会话尚未开始，没有可关闭的连接。",
            ReleaseDisposition.NOT_SUBSCRIBED: "本进程没有该会话的连接，历史已保留。",
            ReleaseDisposition.RELEASED: "当前会话连接已关闭，后台工作已停止；会话和历史保留，下次输入可继续同一会话。",
        }[disposition]


@dataclass(frozen=True, slots=True)
class SessionStopScope:
    acknowledgement: str
    already_stopping: str | None = None
    admin_acknowledgement: str | None = None
    confirmation: str | None = None
    summary: str = "停止当前任务"
    idle_label: str | None = None

    def notice(self, disposition: "StopDisposition", *, admin: bool = False) -> str | None:
        from .runtime.contracts import StopDisposition

        if disposition is StopDisposition.REQUESTED:
            return (self.admin_acknowledgement if admin else None) or self.acknowledgement
        if disposition is StopDisposition.STOPPING:
            return self.already_stopping or self.acknowledgement
        return disposition.unconfirmed_notice


AGY_STOP = SessionStopScope("正在停止当前任务、子任务和后台工作。",
                            confirmation="停止当前任务、子任务和后台工作？", summary="停止当前任务、子任务和后台工作",
                            idle_label="停止后台工作")


@dataclass(frozen=True, slots=True)
class BackendDeclaration:
    id: str
    display_name: str
    items: frozenset[CapabilityItem]
    deletion: DeleteEffects = DeleteEffects()
    close_on_release: SessionCloseOnRelease | None = None
    opening_only_assessment: bool = False
    stop_scope: SessionStopScope = SessionStopScope("正在停止当前任务。")
    binding_diagnostic_fields: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", frozenset(self.items))

    @property
    def native_session_label(self) -> str:
        return f"{self.display_name} 会话"

    def delete_subject(self, *, possessive: bool = False) -> str:
        descendants = "、其派生会话" if possessive else "、派生会话"
        if not self.deletion.descendants:
            descendants = ""
        return f"{self.native_session_label}{descendants}与 Netizen 中的会话记录"

    def delete_warning(self, *, project: bool = False) -> str:
        subjects = [self.native_session_label]
        if self.deletion.descendants:
            subjects.append("派生子会话" if project else "派生会话")
        if self.deletion.history_client:
            subjects.append(f"{self.deletion.history_client} 历史")
        records = "本地会话登记将永久删除" if project else " Netizen 中的会话记录都会永久消失"
        return "、".join(subjects) + f"和{records}，无法恢复。"

CODEX_DECLARATION = BackendDeclaration("codex", "Codex", frozenset({
    CapabilityItem.STEER, CapabilityItem.IMAGE_INPUT, CapabilityItem.CATCH_UP,
    CapabilityItem.MODEL_STATUS, CapabilityItem.CONTEXT_USAGE, CapabilityItem.BACKGROUND_WORK,
    CapabilityItem.SUBSCRIPTION_STATUS,
    CapabilityItem.ACTIVE_DIRECTORY, CapabilityItem.ARCHIVED_DIRECTORY, CapabilityItem.SESSION_SUMMARY,
    CapabilityItem.DIRECTORY_SEARCH, CapabilityItem.DIRECTORY_SORT, CapabilityItem.CONVERSATION_RECORDS,
    CapabilityItem.ARCHIVE, CapabilityItem.RESTORE, CapabilityItem.DELETE,
    CapabilityItem.RENAME, CapabilityItem.GENERATE_NAME, CapabilityItem.FORK,
    CapabilityItem.RELEASE, CapabilityItem.MODEL_APPLY, CapabilityItem.MODEL_INTENT,
    CapabilityItem.SPEED, CapabilityItem.COMPACT, CapabilityItem.GOAL,
    CapabilityItem.SIDE, CapabilityItem.QUOTA, CapabilityItem.SKILL_ROOT,
    CapabilityItem.EXPLICIT_SKILL, CapabilityItem.ACTIVITY, CapabilityItem.PARTIAL_ANSWER,
    CapabilityItem.TURN_FILES, CapabilityItem.QUESTIONS, CapabilityItem.SILENCE,
    CapabilityItem.SCHEDULE_BINDING, CapabilityItem.SCHEDULE_TOPIC, CapabilityItem.COLLABORATION_READ,
    CapabilityItem.COLLABORATION_DISCOVERY, CapabilityItem.COLLABORATION_CREATE, CapabilityItem.COLLABORATION_SEND,
    CapabilityItem.WORK_ITEM_TOOLS, CapabilityItem.WORKTREES,
    CapabilityItem.PROJECT_DELETE,
}), binding_diagnostic_fields=frozenset({"codexHome"}), deletion=DeleteEffects(descendants=True, history_client="Codex App/CLI", stops_tasks=True,
    activity_notice="Codex 会处理该 Thread 当前的活动。",
    unavailable_reason="当前 SDK/App Server 的 Thread Delete 兼容契约未通过"), stop_scope=SessionStopScope(
        "已请求中断这一轮 Codex 任务；确认终态前会话仍显示为停止中。",
        "该会话正在停止；已再次尝试完成中断与终端清理。",
        summary="中断当前任务，并请求清理已登记的后台终端；不保证前台工具进程退出",
        admin_acknowledgement="已请求中断这一轮 Codex 任务；确认终态前仍会显示为停止中。",
    ))


AGY_DECLARATION = BackendDeclaration("agy", "Antigravity", frozenset({
    CapabilityItem.STEER, CapabilityItem.IMAGE_INPUT, CapabilityItem.MODEL_STATUS, CapabilityItem.CONTEXT_USAGE,
    CapabilityItem.BACKGROUND_WORK, CapabilityItem.COMPACT, CapabilityItem.QUOTA, CapabilityItem.ACTIVE_DIRECTORY,
    CapabilityItem.CONVERSATION_RECORDS, CapabilityItem.DELETE, CapabilityItem.FORK, CapabilityItem.RELEASE,
    CapabilityItem.MODEL_INTENT, CapabilityItem.SKILL_ROOT, CapabilityItem.ACTIVITY, CapabilityItem.BLOCKING_REQUESTS,
    CapabilityItem.SCHEDULE_TOPIC, CapabilityItem.SCHEDULE_BINDING, CapabilityItem.WORK_ITEM_TOOLS,
    CapabilityItem.WORKTREES, CapabilityItem.PROJECT_DELETE,
}), deletion=DeleteEffects(stops_tasks=True), close_on_release=SessionCloseOnRelease(), opening_only_assessment=True, stop_scope=AGY_STOP)


_DECLARATIONS = {d.id: d for d in (CODEX_DECLARATION, AGY_DECLARATION)}


class OperationId(str, Enum):
    HELP = "help"
    NEW = "new"
    STOP = "stop"
    RECHECK = "recheck"
    STATUS = "status"
    LIST = "list_bindings"
    ACTIVATE = "activate_binding"
    PROJECTS = "projects"
    PROJECT_DELETE = "project_delete"
    STORED_MODEL = "stored_model"
    WORKTREES = "worktrees"
    CONTEXT = "context"
    DEFAULTS = "defaults"
    ADMIN = "admin"
    ENABLE_GROUP = "enable_group"
    MODEL = "model"
    SPEED = "speed"
    SIDE = "side"
    GOAL = "goal"
    FORK = "fork"
    COMPACT = "compact"
    USAGE = "usage"
    SCHEDULE = "schedule"
    RELEASE = "release"
    ARCHIVE = "archive"
    UNARCHIVE = "unarchive"
    DELETE = "delete"
    DELETE_BINDING = "delete_binding"
    DELETE_ARCHIVED = "delete_archived"
    MANUAL_RENAME = "rename"
    GENERATE_NAME = "generate_name"
    ARCHIVED = "archived"
    HISTORY = "history"
    WORK_ITEM_TOOLS = "work_item_tools"
    COLLABORATION = "collaboration"
    REPLY_CARD = "reply_card"
    PROGRESS = "progress"
    QUESTIONS = "questions"
    SKILLS = "skills"
    FILES = "files"


@dataclass(frozen=True, slots=True)
class Operation:
    label: str
    provider: Provider
    commands: tuple[str, ...] = ()
    cards: tuple[str, ...] = ()
    routes: tuple[tuple[str, str], ...] = ()
    command_probe: NativeCapability | None = None
    grant: str = ""
    action_key: str = ""
    excluded_surfaces: tuple[Surface, ...] = ()
    requires: tuple[CapabilityItem, ...] = ()
    requires_any: tuple[CapabilityItem, ...] = ()

# Each route is an actual authenticated endpoint. The router retains ownership
# of unknown paths, HTTP methods, request schemas and one-time grant redemption.
OPERATIONS = {
    OperationId.HELP: Operation("帮助", Provider.HOST, ("help", "menu")),
    OperationId.NEW: Operation(
        "新建会话", Provider.ORDINARY, ("new",), ("binding.create",)
    ),
    OperationId.STOP: Operation(
        "停止",
        Provider.ORDINARY,
        ("stop",),
        ("binding.stop.exact",),
        (("POST", "/sessions/stop"),),
    ),
    OperationId.RECHECK: Operation(
        "重新检查", Provider.ORDINARY, cards=("binding.turn.recheck",)
    ),
    OperationId.STATUS: Operation("本地状态", Provider.ORDINARY, ("status",)),
    OperationId.LIST: Operation(
        "会话列表",
        Provider.ORDINARY,
        ("sessions", "threads"),
        ("sessions.page",),
        (("GET", "/sessions"),),
    ),
    OperationId.ACTIVATE: Operation(
        "切换会话",
        Provider.ORDINARY,
        ("resume",),
        ("binding.activate",),
        (("POST", "/sessions/activate"),),
    ),
    OperationId.PROJECTS: Operation(
        "项目",
        Provider.HOST,
        ("projects",),
        (
            "settings.section.open",
            "settings.refresh",
            "project.register",
            "project.enabled.set",
        ),
    ),
    OperationId.PROJECT_DELETE: Operation(
        "删除项目", Provider.HOST, requires=(CapabilityItem.PROJECT_DELETE,),
        routes=(("POST", "/projects/delete"), ("POST", "/projects/delete-preview")),
    ),
    OperationId.STORED_MODEL: Operation("保存模型设置", Provider.STORED_MODELS, requires=(CapabilityItem.MODEL_INTENT,)),
    OperationId.WORKTREES: Operation(
        "worktree", Provider.HOST, cards=("binding.workspace.prepare",),
        requires=(CapabilityItem.WORKTREES,),
    ),
    OperationId.CONTEXT: Operation(
        "会话设置",
        Provider.ORDINARY,
        ("config",),
        ("binding.configure",),
        (("POST", "/sessions/configure"),),
    ),
    OperationId.DEFAULTS: Operation(
        "默认设置",
        Provider.HOST,
        ("defaults",),
        routes=(
            ("GET", "/defaults"),
            ("POST", "/defaults/save"),
            ("POST", "/defaults/delete"),
            ("POST", "/defaults/reorder"),
        ),
    ),
    OperationId.ADMIN: Operation("管理页面", Provider.HOST, ("admin",)),
    OperationId.ENABLE_GROUP: Operation("群聊启用", Provider.HOST, ("enable",)),
    OperationId.MODEL: Operation(
        "模型、思考强度或速度设置",
        Provider.MODEL_SETTINGS,
        ("model", "effort"),
        requires=(CapabilityItem.MODEL_APPLY,),
    ),
    OperationId.SPEED: Operation("速度设置", Provider.MODEL_SETTINGS, ("fast", "speed"),
                                 requires=(CapabilityItem.MODEL_APPLY, CapabilityItem.SPEED)),
    OperationId.SIDE: Operation(
        "Side",
        Provider.CODEX_RUNTIME,
        ("side",),
        ("side.close",),
        (
            ("GET", "/side-topics"),
            ("POST", "/side-topics/stop"),
            ("POST", "/side-topics/close"),
        ),
        NativeCapability.SIDE,
        requires=(CapabilityItem.SIDE,),
    ),
    OperationId.GOAL: Operation(
        "Goal",
        Provider.CODEX_RUNTIME,
        ("goal",),
        ("goal.refresh", "goal.pause", "goal.resume", "goal.clear"),
        command_probe=NativeCapability.GOAL,
        requires=(CapabilityItem.GOAL,),
    ),
    OperationId.FORK: Operation("会话分支", Provider.PERSISTENT_FORK, ("fork",), requires=(CapabilityItem.FORK,)),
    OperationId.COMPACT: Operation("上下文压缩", Provider.COMPACTION, ("compact",), requires=(CapabilityItem.COMPACT,)),
    OperationId.USAGE: Operation(
        "账号额度",
        Provider.QUOTA,
        ("usage",),
        command_probe=NativeCapability.ACCOUNT_RATE_LIMITS,
        requires=(CapabilityItem.QUOTA,),
    ),
    OperationId.SCHEDULE: Operation(
        "定时任务",
        Provider.SCHEDULER,
        ("cron",),
        routes=(
            ("GET", "/schedules"),
            ("POST", "/schedules/create"),
            ("POST", "/schedules/update"),
            ("POST", "/schedules/delete"),
            ("POST", "/schedules/run-now"),
        ),
        requires_any=(CapabilityItem.SCHEDULE_BINDING, CapabilityItem.SCHEDULE_TOPIC,),
    ),
    OperationId.RELEASE: Operation(
        "释放会话",
        Provider.SESSION_RELEASE,
        ("release",),
        routes=(("POST", "/sessions/release"),),
        command_probe=NativeCapability.RELEASE,
        excluded_surfaces=("card",),
        requires=(CapabilityItem.RELEASE,),
    ),
    OperationId.ARCHIVE: Operation(
        "会话归档",
        Provider.CODEX_RUNTIME,
        ("archive",),
        ("binding.archive", "binding.archive.exact"),
        (("POST", "/sessions/archive"),),
        requires=(CapabilityItem.ARCHIVE,),
    ),
    OperationId.UNARCHIVE: Operation(
        "会话恢复",
        Provider.CODEX_RUNTIME,
        ("unarchive",),
        ("binding.unarchive",),
        (("POST", "/sessions/unarchive"),),
        requires=(CapabilityItem.RESTORE,),
    ),
    OperationId.DELETE_BINDING: Operation(
        "会话删除", Provider.ORDINARY, ("delete",),
        ("binding.delete", "binding.delete.exact.prepare", "binding.delete.exact"),
        (("POST", "/sessions/delete-lazy"),),
    ),
    OperationId.DELETE: Operation(
        "原生会话删除", Provider.SESSION_DELETE,
        routes=(("POST", "/sessions/delete-materialized"),),
        requires=(CapabilityItem.DELETE,),
    ),
    OperationId.DELETE_ARCHIVED: Operation(
        "归档会话删除", Provider.ARCHIVED_DIRECTORY, cards=("binding.delete.archived.prepare", "binding.delete.archived"),
        requires=(CapabilityItem.ARCHIVED_DIRECTORY, CapabilityItem.DELETE),
    ),
    OperationId.MANUAL_RENAME: Operation(
        "会话命名",
        Provider.TITLE_WRITER,
        ("rename",),
        ("binding.rename",),
        (("POST", "/sessions/rename"),),
        grant="sessions.rename",
        action_key="rename",
        requires=(CapabilityItem.RENAME,),
    ),
    OperationId.GENERATE_NAME: Operation(
        "生成会话名称",
        Provider.NAME_GENERATOR,
        cards=("binding.name.generate",),
        routes=(("POST", "/sessions/generate-name"),),
        grant="sessions.generate-name",
        action_key="generateName",
        requires=(CapabilityItem.GENERATE_NAME,),
    ),
    OperationId.ARCHIVED: Operation(
        "已归档会话", Provider.ARCHIVED_DIRECTORY, cards=("sessions.archived.refresh",),
        requires=(CapabilityItem.ARCHIVED_DIRECTORY,),
    ),
    OperationId.HISTORY: Operation(
        "原生会话目录或历史",
        Provider.CONVERSATION_RECORDS,
        routes=(("GET", "/sessions/conversation"),),
        requires=(CapabilityItem.CONVERSATION_RECORDS,),
    ),
    OperationId.WORK_ITEM_TOOLS: Operation("事项工具", Provider.HOST, requires=(CapabilityItem.WORK_ITEM_TOOLS,)),
    OperationId.COLLABORATION: Operation(
        "会话工具设置",
        Provider.HOST,
        routes=(("GET", "/session-tool-access"), ("POST", "/session-tool-access/save")),
        requires_any=(CapabilityItem.COLLABORATION_DISCOVERY, CapabilityItem.COLLABORATION_READ,
                      CapabilityItem.COLLABORATION_CREATE, CapabilityItem.COLLABORATION_SEND, CapabilityItem.WORK_ITEM_TOOLS,
                      CapabilityItem.WORKTREES),
    ),
    OperationId.REPLY_CARD: Operation("执行回复卡", Provider.REPLY_PROGRESS, requires=(CapabilityItem.ACTIVITY,)),
    OperationId.PROGRESS: Operation(
        "过程展示设置",
        Provider.REPLY_PROGRESS,
        routes=(
            ("GET", "/progress-card/settings"),
            ("POST", "/progress-card/settings"),
        ),
        requires=(CapabilityItem.ACTIVITY,),
    ),
    OperationId.QUESTIONS: Operation(
        "原生提问通知",
        Provider.CODEX_RUNTIME,
        routes=(
            ("GET", "/question-notifications/settings"),
            ("POST", "/question-notifications/settings"),
        ),
        requires_any=(CapabilityItem.QUESTIONS, CapabilityItem.BLOCKING_REQUESTS),
    ),
    OperationId.SKILLS: Operation(
        "显式 Skill 调用", Provider.CODEX_RUNTIME,
        requires=(CapabilityItem.EXPLICIT_SKILL,),
    ),
    OperationId.FILES: Operation("本轮文件", Provider.REPLY_PROGRESS, requires=(CapabilityItem.TURN_FILES,)),
}
_COMMANDS = {
    command: name for name, op in OPERATIONS.items() for command in op.commands
}
_CARDS = {card: name for name, op in OPERATIONS.items() for card in op.cards}
_ROUTES = {route: name for name, op in OPERATIONS.items() for route in op.routes}

# These built-ins use the parser's own availability messages and never start work.
CORE_COMMANDS = frozenset({"apps", "copy", "exit", "plan", "quit", "theme", "vim"})

# Authenticated endpoints without an operation-level capability.
CORE_API_ROUTES = frozenset({
    ("GET", "/admin-users"),
    ("GET", "/attachment-files/content"),
    ("GET", "/attachment-files/delete-options"),
    ("GET", "/attachment-files/directory"),
    ("GET", "/attachment-files/image"),
    ("GET", "/attachment-files/root"),
    ("GET", "/chat-labels"),
    ("GET", "/chats"),
    ("GET", "/chats/validate"),
    ("GET", "/group-access"),
    ("GET", "/identity"),
    ("GET", "/instance-diagnostics"),
    ("GET", "/path-files/content"),
    ("GET", "/path-files/directory"),
    ("GET", "/path-files/image"),
    ("GET", "/path-files/root"),
    ("GET", "/project-files/changes"),
    ("GET", "/project-files/content"),
    ("GET", "/project-files/diff"),
    ("GET", "/project-files/directory"),
    ("GET", "/project-files/image"),
    ("GET", "/project-files/root"),
    ("GET", "/projects"),
    ("GET", "/projects/options"),
    ("GET", "/runtime-snapshots"),
    ("GET", "/sessions/options"),
    ("GET", "/updates"),
    ("GET", "/work-items"),
    ("GET", "/work-items/detail"),
    ("GET", "/work-items/labels"),
    ("GET", "/work-items/settings"),
    ("GET", "/worktrees"),
    ("GET", "/worktrees/create-options"),
    ("GET", "/worktrees/settings"),
    ("POST", "/admin-users/add"),
    ("POST", "/admin-users/remove"),
    ("POST", "/admin-users/selector-config"),
    ("POST", "/attachment-files/delete"),
    ("POST", "/group-access/save"),
    ("POST", "/projects/create-directory"),
    ("POST", "/projects/register"),
    ("POST", "/projects/set-enabled"),
    ("POST", "/updates/check"),
    ("POST", "/updates/install"),
    ("POST", "/updates/restart"),
    ("POST", "/work-items/settings"),
    ("POST", "/worktrees/create"),
    ("POST", "/worktrees/delete"),
    ("POST", "/worktrees/delete-preview"),
    ("POST", "/worktrees/settings"),
})

# These families also protect future authenticated descendants and alternate methods.
_API_FAMILIES = {
    path: operation for (_, path), operation in _ROUTES.items()
    if path.startswith("/sessions/") or path in ("/side-topics", "/schedules", "/session-tool-access")
} | {
    "/worktrees": OperationId.WORKTREES,
    "/session-tools": OperationId.COLLABORATION,
    "/progress-card": OperationId.PROGRESS,
    "/question-notifications": OperationId.QUESTIONS,
}


def command_operation(command: str, *, archived: bool = False) -> OperationId | None:
    op = _COMMANDS.get(command)
    return OperationId.ARCHIVED if op is OperationId.LIST and archived else op


@dataclass(frozen=True, slots=True, init=False)
class BackendPolicy:
    backend: str
    providers: Callable[[Provider], bool] | None = None
    declaration: BackendDeclaration = CODEX_DECLARATION

    def __init__(self, backend: str, providers: Callable[[Provider], bool] | None = None,
                 declaration: BackendDeclaration | None = None) -> None:
        declaration = declaration or _DECLARATIONS.get(backend)
        if declaration is None or backend != declaration.id:
            raise BackendError("unknown backend policy")
        object.__setattr__(self, "backend", backend)
        object.__setattr__(self, "providers", providers)
        object.__setattr__(self, "declaration", declaration)

    def bind(self, providers: Callable[[Provider], bool]) -> "BackendPolicy":
        return replace(self, providers=providers)

    @property
    def display_name(self) -> str:
        return self.declaration.display_name


    @property
    def inherited_model_label(self) -> str:
        return f"继承 {self.display_name}"

    def supports(self, *items: CapabilityItem) -> bool:
        return self.declaration.items.issuperset(items)

    def require_item(self, item: CapabilityItem, label: str) -> None:
        if not self.supports(item):
            raise BackendUnsupported(label, detail=self.refusal(label))

    def declares(self, operation: OperationId) -> bool:
        spec = OPERATIONS[operation]
        return self.supports(*spec.requires) and (
            not spec.requires_any or not self.declaration.items.isdisjoint(spec.requires_any)
        )

    def has_provider(self, provider: Provider) -> bool:
        if self.providers is not None:
            return self.providers(provider)
        # Standalone parser/identity compatibility. Application services bind the
        # concrete provider lookup before admission.
        return True

    def allows(self, operation: OperationId, surface: Surface = "command") -> bool:
        provider = self.provider_for(operation, surface)
        return provider is not None and self.has_provider(provider)

    def provider_for(self, operation: OperationId, surface: Surface) -> Provider | None:
        definition = OPERATIONS[operation]
        if surface in definition.excluded_surfaces or not self.declares(operation):
            return None
        if operation is OperationId.QUESTIONS and self.supports(CapabilityItem.BLOCKING_REQUESTS):
            return Provider.HOST  # The blocking-request cards also use the instance notification setting.
        return definition.provider

    def require_provider(self, provider: Provider, label: str) -> None:
        if not self.has_provider(provider):
            raise BackendUnsupported(label, detail=self.refusal(label))

    def refusal(self, label: str) -> str:
        return f"当前实例不支持【{label}】。"

    def require(self, operation: OperationId, surface: Surface = "command") -> None:
        if not self.allows(operation, surface):
            label = OPERATIONS[operation].label
            raise BackendUnsupported(label, detail=self.refusal(label))


    def command_refusal(self, command: str, *, archived: bool = False) -> str | None:
        selected = command_operation(command, archived=archived)
        if selected is None:
            return None if command in CORE_COMMANDS else self.refusal("命令")
        return (
            None if self.allows(selected) else self.refusal(OPERATIONS[selected].label)
        )

    def require_card(self, card: str) -> None:
        selected = _CARDS.get(card)
        if selected is None:
            raise BackendUnsupported("卡片操作", detail=self.refusal("卡片操作"))
        self.require(selected, "card")

    def require_api(self, method: str, path: str) -> None:
        if (selected := _ROUTES.get((method, path))) is not None:
            self.require(selected, "api")
            return
        if (method, path) not in CORE_API_ROUTES:
            raise BackendUnsupported("管理接口")
        # A core route inside an operation family still follows that family.
        self.require_reserved_api_family(path)

    def require_reserved_api_family(self, path: str) -> None:
        """Keep unavailable API families closed even for unregistered descendants."""
        for family, operation in _API_FAMILIES.items():
            if path == family or path.startswith(family + "/"):
                self.require(operation, "api")
                return

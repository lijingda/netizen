"""Ordinary prompt admission, automatic session creation and context receipts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

from lark_channel import (
    OutboundCard,
)

from ..runtime.modules import required
from .base import CHANNEL_LOGGER_NAME
from ..backends import CapabilityItem, OperationId
from ..attachments import PreparedAttachments
from ..bindings import (
    ThreadBinding,
)
from ..cards.defaults import defaults_card
from ..defaults import DefaultConfigurationError
from ..runtime.admission import record_run_proof, revisions
from ..runtime.contracts import (
    SkillCatalogError,
    InputProof, InputRejected, Submission,
    ContextCursorCommit,
    RuntimeClosed,
    SideSessionClosing,
    SideSessionConflict,
    SideSessionNotFound,
    SkillReferenceError,
    SteerRace,
    SubmissionAdmission,
    ThreadCompacting,
    ThreadArchived,
    ThreadStopping,
    ThreadOccupied,
    ThreadResumeNotFound,
)
from ..domain import (
    FeishuScope,
    MessageContextAnchor,
    MentionContextMode,
    PromptInput,
)
from ..worktrees.errors import WorktreeError
from ..model_settings import ModelCatalogError, catalog_failure_text
from ..image_inputs import (
    ImageReference,
    normalized_message_type,
)
from ..prompt_projection import (
    MessageInputProjection,
    project_current_message,
)
from ..projects import ProjectError
from ..quoted_context import (
    quoted_message_id,
)
from ..message_history import (
    MessageHistoryError,
    MessageHistoryUnavailable,
)
from ..message_projection import (
    SupplementalContextStats,
)

from . import constants
from .app_values import (
    _message_chat_type,
    _message_id,
    _message_turn_owner_id,
)
from .reply_adapters import NativeReplyChannel


logger = logging.getLogger(CHANNEL_LOGGER_NAME)


class PromptChannel(NativeReplyChannel):
    """Ordinary prompt admission, automatic session creation and context receipts."""

    async def _prompt(
        self,
        message: Any,
        prompt: PromptInput,
        *,
        current_images: tuple[ImageReference, ...] = (),
    ) -> None:
        if current_images:
            self._policy.require_item(CapabilityItem.IMAGE_INPUT, "图片输入")
        binding = self._bindings.active_binding(prompt.scope.key)
        initial_context_anchor = None
        if binding is None:
            binding, initial_context_anchor = await self._auto_create_binding(message, prompt)
        if binding is None:
            await self._reply_no_current_binding(
                message, prompt.scope, task_not_executed=True,
            )
            return
        target_id = quoted_message_id(message)
        current = project_current_message(
            message,
            expected_message_id=prompt.source_id,
            expected_sender_id=prompt.sender_id,
            message_type=normalized_message_type(message),
            content_fidelity=(
                "full_multimodal" if current_images else "full_text"
            ),
            request_text=self._model_task_text(message, prompt.text),
        )
        await self._consume_prompt(
            binding=binding, scope=prompt.scope, message=message, current=current,
            owner_id=_message_turn_owner_id(message, prompt.sender_id),
            skill_names=prompt.skill_names,
            target_id=target_id, current_images=current_images,
            initial_context_anchor=initial_context_anchor,
        )

    async def _auto_create_binding(
        self, message: Any, prompt: PromptInput,
    ) -> tuple[ThreadBinding | None, MessageContextAnchor | None]:
        service = self._management.defaults
        assert service is not None
        try:
            rule = await service.resolve(prompt.scope.chat_id, _message_chat_type(message))
            if rule is None:
                return self._bindings.active_binding(prompt.scope.key), None
            await service.validate(rule)
            settings = rule.session_settings
            anchor = None
            if settings.message_context_mode is MentionContextMode.CATCH_UP:
                self._require_catch_up_message_scope(message, prompt.scope)
                anchor = await self._resolve_context_anchor(prompt.scope, prompt.source_id)
            workspace = rule.workspace
            created = await self._management.create_current_binding(
                scope=prompt.scope, creator_id=prompt.sender_id, project_alias=rule.project,
                turn_settings=settings.turn_settings, task_feedback=settings.task_feedback,
                message_context_mode=settings.message_context_mode, context_anchor=anchor,
                only_if_empty=True,
                worktree_id=workspace.worktree_id,
                worktree_create=(
                    {"mode": "detached", "ref": workspace.ref}
                    if workspace.mode == "new" else None
                ),
            )
        except (DefaultConfigurationError, ProjectError, ModelCatalogError, MessageHistoryError, WorktreeError) as error:
            if isinstance(error, WorktreeError) and (
                error.details or error.code in {"outcome_unknown", "creation_interrupted"}
            ):
                # A retained resource or uncertain handoff must remain visible,
                # even when a manual /new has established another current.
                raise DefaultConfigurationError(
                    f"{error} 本条任务尚未执行，请核查后重新发送。",
                    code=error.code,
                ) from error
            # A concurrent manual creation wins even if the default could not be
            # prepared. Never present an existing Binding as missing, or replay
            # an input after a native operation with uncertain side effects.
            current = self._bindings.active_binding(prompt.scope.key)
            if current is not None:
                return current, None
            await self._reply(message, "默认会话配置不可用：" + str(error))
            return None, None
        if created.retained_worktree_cwd is not None:
            try:
                await self._reply(
                    message,
                    f"已有会话先完成创建，将沿用该会话；本次新建的 worktree "
                    f"{created.retained_worktree_cwd} 已保留，可在 Admin 管理或通过 /new 复用。",
                )
            except Exception:
                logger.warning("default creation retained-worktree notice failed", exc_info=True)
        return created.binding, anchor if created.created else None

    async def _defaults_card(
        self, scope: FeishuScope, *, notice: str | None = None,
        notice_is_error: bool = False,
        draft: Mapping[str, Any] | None = None,
    ) -> OutboundCard:
        service = self._management.defaults
        assert service is not None
        view = await service.manage({"mode": "view", "chat_id": scope.chat_id})
        catalog = None
        catalog_error = None
        try:
            async with asyncio.timeout(5):
                if self._session_form.model_editable:
                    catalog = await required(self._management.stored_models).model_catalog()
        except Exception as error:
            # Existing defaults must remain inspectable/deletable even when
            # the native model catalog is unavailable.
            catalog_error = catalog_failure_text(error, "")
        effective = view["exact"] if view["exact"] is not None else view["effective"]
        project_alias = draft["project"] if draft is not None else effective["project"] if effective else None
        workspace_options = None
        workspace_error = None
        worktrees = self._management.worktrees if self._policy.allows(OperationId.WORKTREES) else None
        if worktrees is not None and project_alias is not None:
            try:
                workspace_options = await worktrees.options(
                    project_alias=project_alias,
                    expected_project_revision=draft["expected_project_revision"] if draft is not None else None,
                )
            except WorktreeError as error:
                workspace_error = str(error) + " 原 worktree 使用方式已保留，请重新加载或选择有效策略。"
        return defaults_card(
            scope, view, self._projects.list(), catalog, catalog_error=catalog_error,
            notice=notice, notice_is_error=notice_is_error, form_view=self._session_form,
            workspace_options=workspace_options, workspace_error=workspace_error,
            allow_workspace_selection=worktrees is not None, draft=draft,
        )

    async def _consume_prompt(
        self, *, binding: ThreadBinding, scope: FeishuScope, message: Any,
        current: MessageInputProjection, owner_id: str,
        skill_names: tuple[str, ...], target_id: str | None = None,
        current_images: tuple[ImageReference, ...] = (),
        scheduled_run_id: str | None = None,
        admission: SubmissionAdmission | None = None,
        initial_context_anchor: MessageContextAnchor | None = None,
        on_accepted: Callable[[], None] | None = None,
    ) -> None:
        """Share preparation, exact admission, acceptance and feedback for inputs."""
        if skill_names:
            self._policy.require(OperationId.SKILLS)
        if binding.message_context_mode is MentionContextMode.CATCH_UP:
            self._policy.require_item(CapabilityItem.CATCH_UP, "群聊消息补齐")
        if admission is None:
            admission = await self._ordinary.capture_submission_admission(binding.id)
        if admission.turn_id is not None:
            self._policy.require_item(CapabilityItem.STEER, "运行中追加")
        cwd = self._binding_creation_cwd(binding)
        if revisions(binding) != revisions(admission):
            raise SteerRace("准备本条消息期间会话配置或上下文已变化，本条消息未执行。")
        context_commit = None
        if binding.message_context_mode is MentionContextMode.CATCH_UP:
            self._require_catch_up_message_scope(message, scope)
            if binding.context_anchor is None:
                raise MessageHistoryUnavailable(
                    "当前会话缺少群聊上下文边界，本条消息未执行；"
                    "请重新发送 /config 并重新选择 @ 时读取的消息范围。"
                )
            if initial_context_anchor is not None:
                if (
                    initial_context_anchor != binding.context_anchor
                    or initial_context_anchor.message_id != current.message_id
                    or binding.native_thread_id is not None
                ):
                    raise SteerRace("自动创建会话的首条消息边界已变化，请重新发送。")
                prepared = await self._input_preparer.prepare(
                    source_message=message, quoted_target_id=target_id, current=current,
                    current_images=current_images,
                )
                context_commit = ContextCursorCommit(
                    expected_context_revision=admission.context_revision,
                    anchor=initial_context_anchor,
                )
            else:
                prepared = await self._input_preparer.prepare_catch_up(
                    source_message=message,
                    scope=scope,
                    lower=binding.context_anchor,
                    upper_id=current.message_id,
                    quoted_target_id=target_id,
                    current=current,
                    current_images=current_images,
                    message_history=self._message_history,
                )
                assert prepared.context_anchor is not None
                assert prepared.context_stats is not None
                context_commit = ContextCursorCommit(
                    expected_context_revision=admission.context_revision,
                    anchor=prepared.context_anchor,
                )
        else:
            prepared = await self._input_preparer.prepare(
                source_message=message,
                quoted_target_id=target_id,
                current=current,
                current_images=current_images,
            )

        attachments = prepared.attachments
        attempted = False
        accepted = False
        early_receipt: asyncio.Task[None] | None = None

        def on_received() -> None:
            nonlocal early_receipt
            early_receipt = asyncio.create_task(self._present_steer_receipt(message))

        def record(proof: InputProof) -> None:
            nonlocal accepted
            if isinstance(proof, Submission):
                accepted = True
                if on_accepted is not None:
                    on_accepted()
            if scheduled_run_id is not None:
                record_run_proof(self._bindings, scheduled_run_id, binding.id, proof, initial=False)

        try:
            if prepared.prompt.images:
                self._policy.require_item(CapabilityItem.IMAGE_INPUT, "图片输入")
            if scheduled_run_id is not None:
                self._bindings.schedules.begin_binding_submission(scheduled_run_id, binding.id)
            if prepared.context_stats is not None:
                await self._send_context_receipt(message, prepared.context_stats)
            attempted = True
            write = await self._ordinary.submit(
                binding=binding, cwd=cwd, input=prepared.prompt, owner_id=owner_id, origin=message,
                admission=admission, context_commit=context_commit, skill_names=skill_names,
            )
            # A delayed native proof retains only attachment ownership, never the image payload.
            del prepared
            submission = await write.wait_accepted(record, on_received=on_received)
        except BaseException as error:
            if early_receipt is not None and isinstance(error, asyncio.CancelledError):
                early_receipt.cancel()
            if not accepted:
                await self._discard_unsubmitted_attachments(attachments, error, attempted=attempted)
            raise
        finally:
            if early_receipt is not None:
                await asyncio.gather(early_receipt, return_exceptions=True)
        if early_receipt is None:
            await self._present_receipt(submission, message)

    async def _discard_unsubmitted_attachments(self, attachments: PreparedAttachments | None, error: BaseException,
                                               *, attempted: bool = True) -> None:
        # Only exact pre-admission/verified-rejection errors prove no delivery.
        # Generic RPC failures, cancellation during submit and post-acceptance
        # cursor errors retain originals; manual deletion remains available.
        if attempted and not isinstance(error, (
            InputRejected, RuntimeClosed, ThreadStopping, ThreadCompacting,
            ThreadArchived, ThreadResumeNotFound, ThreadOccupied,
            SkillReferenceError, ModelCatalogError, SkillCatalogError,
            SideSessionNotFound, SideSessionClosing, SideSessionConflict,
        )):
            return
        try:
            await self._input_preparer.discard_attachments(attachments)
        except Exception:
            logger.warning("unsubmitted attachment cleanup failed", exc_info=True)

    async def _send_context_receipt(
        self,
        message: Any,
        stats: SupplementalContextStats,
    ) -> None:
        if (
            stats.selected_count == 0
            and stats.omitted_count == 0
            and not stats.is_truncated
        ):
            return
        parts = [f"本次将带入 {stats.selected_count} 条同一范围内的新增消息。"]
        if stats.omitted_count:
            parts.append(f"另有 {stats.omitted_count} 条不符合条件或不受支持，已省略。")
        if stats.is_truncated:
            parts.append("历史扫描、消息数量或文本上限已命中，仅保留较新的上下文。")
        try:
            async with asyncio.timeout(constants.CONTEXT_RECEIPT_TIMEOUT_SECONDS):
                await self._reply(message, " ".join(parts))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "failed to deliver visible catch-up context receipt",
                extra={
                    "message_id": _message_id(message),
                    "selected_count": stats.selected_count,
                    "omitted_count": stats.omitted_count,
                    "truncated": stats.is_truncated,
                },
            )

"""Strict public tool arguments. Diagnostics use only schema-owned names."""
from __future__ import annotations

from typing import Annotated, Literal, Self
from unicodedata import category

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from pydantic.json_schema import SkipJsonSchema

from .errors import WorkItemError
from .models import DependencyFilter, RelationType, Status, item_number


def _item_id(value: str) -> str:
    item_number(value)
    return value


def _stored_text(value: str, *, allowed_controls: str = "") -> str:
    if any(category(c) in {"Cc", "Cs"} and c not in allowed_controls for c in value):
        raise ValueError("unsupported character in stored text")
    return value


def _single_line(value: str) -> str:
    if "\u2028" in value or "\u2029" in value:
        raise ValueError("text must be a single line")
    return _stored_text(value)


def _title(value: str) -> str:
    value = _single_line(value).strip()
    if not 1 <= len(value) <= 120:
        raise ValueError("title length must be 1 to 120 after trimming")
    return value


ItemId = Annotated[str, Field(pattern=r"^T-[1-9][0-9]{0,18}$"), AfterValidator(_item_id)]
Title = Annotated[str, AfterValidator(_title), Field(description="Single line, 1–120 characters after trimming.")]
Description = Annotated[str, Field(max_length=1000, description="Markdown, up to 1,000 characters. Use short paragraphs or "
                                                        "lists for the goal, scope and acceptance criteria."),
                        AfterValidator(lambda s: _stored_text(s, allowed_controls="\n\r\t"))]
Note = Annotated[str, Field(min_length=1, max_length=120, description="Single line, 1–120 characters."),
                 AfterValidator(_single_line)]
Cursor = Annotated[str, Field(min_length=1, max_length=2048)]
ItemStatus = Annotated[Status, Field(strict=False)]
Relation = Annotated[RelationType, Field(strict=False)]
# Codex shows parameter descriptions, but not schema limits, so each description states its limit.
STATUS_HELP = ("todo: not started. in_progress: started and unfinished, even if no agent is active. "
               "needs_user: waiting for the user's review, decision or input. done: only after the user confirms "
               "or criteria agreed beforehand are met. cancelled: discontinued.")
RELATION_HELP = ("part_of: the item belongs to the target. depends_on: the item must wait for the target. "
                 "related_to: any other connection, in either direction.")
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @model_validator(mode="after")
    def reject_null_arguments(self) -> Self:
        if any(key != "note" and getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("omit optional fields unless setting a relation note to null")
        return self


class ListItems(Arguments):
    currentSession: bool = Field(default=False, description=(
        "Only items linked to the calling session, not the user's items. Items have no assignee, so clarify "
        "what \"my tasks\" means."))
    statuses: list[ItemStatus] | SkipJsonSchema[None] = Field(
        default=None, description="Defaults to unended items: todo, in_progress and needs_user.")
    dependencies: Annotated[DependencyFilter, Field(strict=False)] | SkipJsonSchema[None] = Field(
        default=None, description=(
            "met: no direct prerequisite is unfinished. unmet: at least one is; cancelled ones count as "
            "unfinished. To find work ready to start, use met with statuses [\"todo\"]."))
    keyword: str | SkipJsonSchema[None] = Field(
        default=None, description="Text in the title or description, or an exact item ID.")
    partOf: ItemId | SkipJsonSchema[None] = Field(default=None, description="Only direct members of this item.")
    cursor: Cursor | SkipJsonSchema[None] = None
    limit: int = Field(default=20, ge=1, le=50, description="Page size, 1–50.")


class ViewItem(Arguments):
    itemId: ItemId
    relationCursor: Cursor | SkipJsonSchema[None] = None
    sessionCursor: Cursor | SkipJsonSchema[None] = None


class InitialRelation(Arguments):
    type: Relation
    targetItemId: ItemId
    note: Note | None = None


class CreateItem(Arguments):
    title: Title
    description: Description = ""
    status: ItemStatus = Field(default=Status.TODO, description=STATUS_HELP)
    relations: list[InitialRelation] = Field(default_factory=list, max_length=20, description=(
        "Up to 20 relations from the new item to existing items. " + RELATION_HELP
        + " Optional notes are a single line of 1–120 characters."))
    requestId: Annotated[str, Field(min_length=1, max_length=200, description="Stable key, 1–200 characters."),
                         AfterValidator(_stored_text)]


class UpdateItem(Arguments):
    itemId: ItemId
    expectedRevision: Revision
    title: Title | SkipJsonSchema[None] = None
    description: Description | SkipJsonSchema[None] = None
    status: ItemStatus | SkipJsonSchema[None] = Field(default=None, description=STATUS_HELP)

    @model_validator(mode="after")
    def require_change(self) -> Self:
        if self.title is None and self.description is None and self.status is None:
            raise ValueError("provide at least one of title, description or status")
        return self


class LinkSession(Arguments):
    itemId: ItemId
    action: Literal["link", "unlink"]
    threadId: str | SkipJsonSchema[None] = Field(default=None, min_length=1, max_length=256)


class RelateItems(Arguments):
    itemId: ItemId
    type: Relation = Field(description=RELATION_HELP)
    targetItemId: ItemId
    action: Literal["set", "remove"]
    note: Note | None = Field(default=None, description="Single line, 1–120 characters. On set, omit to keep it or pass "
                              "null to clear it.")


TOOLS: dict[str, type[Arguments]] = {
    "list_items": ListItems, "view_item": ViewItem, "create_item": CreateItem,
    "update_item": UpdateItem, "link_session": LinkSession, "relate_items": RelateItems,
}


def parse(name: str, arguments: object) -> Arguments:
    model = TOOLS.get(name)
    if model is None:
        raise WorkItemError("invalid_arguments", "Unknown work-item tool.")
    try:
        return model.model_validate(arguments)
    except ValidationError as error:
        issue = error.errors(include_input=False, include_url=False, include_context=False)[0]
        location = issue["loc"]
        field = str(location[0]) if location and location[0] in model.model_fields else ""
        if field == "relations" and len(location) > 2 and location[2] in InitialRelation.model_fields:
            field += "." + str(location[2])
        if issue["type"] == "extra_forbidden":
            message = "Use only the declared fields."
        elif field.endswith(("itemId", "targetItemId", "partOf")):
            message = "Use T- followed by a positive SQLite integer without leading zeros."
        elif issue["type"] == "missing":
            message = "This field is required."
        elif field in {"status", "statuses"}:
            message = "Choose from " + ", ".join(s.value for s in Status) + "."
        elif field.endswith("type"):
            message = "Choose from " + ", ".join(r.value for r in RelationType) + "."
        elif field == "limit":
            message = "Supply an integer from 1 to 50."
        elif field == "expectedRevision":
            message = "Supply the positive integer revision from the current item."
        elif field == "relations":
            message = "Supply at most 20 relations using type, targetItemId and optional note."
        elif field.endswith("note"):
            message = "Supply a single line of 1–120 Unicode characters without controls, omit to preserve, or pass null to clear."
        elif field == "description":
            message = "Supply at most 1,000 Unicode characters. Only tab, CR and LF controls are allowed."
        elif field == "requestId":
            message = "Supply 1–200 Unicode characters without controls."
        elif field == "title":
            message = "Supply a nonblank single-line title of 1–120 Unicode characters after trimming, without controls."
        elif not field and model is UpdateItem:
            message = "Supply title, description or status, omitting unused fields."
        else:
            message = "Use the declared type, allowed values and limits. Omit unused optional fields."
        raise WorkItemError("invalid_arguments", f"{field or 'Arguments'}: {message}") from None


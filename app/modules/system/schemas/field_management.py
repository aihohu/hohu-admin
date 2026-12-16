"""Closed management DTOs. BIGINT versions are canonical decimal strings on wire."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)
from pydantic.alias_generators import to_camel

from app.core.exceptions import BusinessException

Decimal = Annotated[
    str, StringConstraints(strict=True, pattern=r"^(0|[1-9][0-9]{0,18})$")
]
Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, alias_generator=to_camel)


class AccessInput(Closed):
    operation: str = Field(max_length=32)
    purpose: str = Field(max_length=96)
    use: str = Field(max_length=32)


class RuleInput(Closed):
    field_id: str = Field(max_length=96)
    access: AccessInput
    effect: Literal["allow", "deny"]
    level: Literal["masked", "plain"]
    mask_id: str | None = Field(max_length=32)


class ManifestDraft(Closed):
    expected_version: Decimal
    catalog_digest: Digest

    @field_validator("expected_version")
    @classmethod
    def bounded_version(cls, value):
        if not 1 <= int(value) < 2**63 - 1:
            raise ValueError("Version out of range")
        return value


class FieldSelections(Closed):
    read: list[str] | None = None
    query: list[str] | None = None
    create: list[str] | None = None
    update: list[str] | None = None
    export: list[str] | None = None
    import_create: list[str] | None = None
    import_update: list[str] | None = None
    import_match: list[str] | None = None
    import_relations: list[str] | None = None


class ListPolicy(FieldSelections):
    read: list[str]
    query: list[str]
    mode: Literal["restrict_selected", "allow_selected"]
    sensitive: FieldSelections | None = None


class ObjectDraft(ManifestDraft):
    department_defaults: bool = False
    list_policy: ListPolicy | None = None
    expected_binding_version: Decimal
    rules: list[RuleInput] = Field(max_length=2048)

    @field_validator("expected_binding_version")
    @classmethod
    def bounded_binding(cls, value):
        if int(value) >= 2**63 - 1:
            raise ValueError("Version out of range")
        return value


class Mutation(Closed):
    request_id: str = Field(min_length=36, max_length=36)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("request_id")
    @classmethod
    def canonical_request(cls, value):
        if str(UUID(value)) != value:
            raise ValueError("Invalid request identity")
        return value

    @field_validator("reason")
    @classmethod
    def printable_reason(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("Invalid reason")
        return value


class Publish(ObjectDraft, Mutation):
    preview_digest: str = Field(min_length=1, max_length=512)


class MenuSelection(Closed):
    before: list[Decimal] = Field(max_length=8192)
    after: list[Decimal] = Field(max_length=256)

    @field_validator("before", "after")
    @classmethod
    def unique_ids(cls, values):
        if len(values) != len(set(values)) or any(
            not 0 < int(v) < 2**63 for v in values
        ):
            raise ValueError("Invalid menu identity")
        return values


class RoleObjectChange(ObjectDraft):
    object_id: str = Field(min_length=1, max_length=96)
    preview_digest: str = Field(min_length=1, max_length=512)


class RolePermissions(Mutation):
    expected_epoch: Decimal
    menu: MenuSelection | None = None
    changes: list[RoleObjectChange] = Field(min_length=1)

    @field_validator("changes")
    @classmethod
    def unique_objects(cls, changes):
        if len({c.object_id for c in changes}) != len(changes):
            raise ValueError("Duplicate object")
        return changes


class Build(ManifestDraft, Mutation):
    preview_digest: str = Field(min_length=1, max_length=512)


class Freeze(Mutation):
    expected_version: Decimal
    expected_epoch: Decimal
    object_id: str = Field(min_length=1, max_length=96)

    @field_validator("expected_version", "expected_epoch")
    @classmethod
    def bounded_transition(cls, value):
        return ManifestDraft.bounded_version(value)


class Receipt(Closed):
    request_id: str = Field(min_length=36, max_length=36)

    @field_validator("request_id")
    @classmethod
    def valid_request(cls, value):
        return Mutation.canonical_request(value)


class Activation(ManifestDraft, Mutation):
    expected_epoch: Decimal
    candidate_manifest_digest: Digest

    @field_validator("expected_epoch")
    @classmethod
    def bounded_epoch(cls, value):
        return ManifestDraft.bounded_version(value)


class Page(Closed):
    cursor: Decimal = "0"
    limit: int = Field(default=100, ge=1, le=100)

    @field_validator("cursor")
    @classmethod
    def bounded_cursor(cls, value):
        if int(value) >= 2**63:
            raise ValueError("Cursor out of range")
        return value


class ConfirmDefaults(Mutation):
    confirm_effective_save: bool = False
    expected_version: Decimal
    expected_epoch: Decimal
    stamp: Digest
    review: str = Field(min_length=1, max_length=280, pattern=r"^[A-Za-z0-9.]+$")
    confirmed: bool

    @field_validator("confirmed")
    @classmethod
    def explicit(cls, value):
        if value is not True:
            raise ValueError("Confirmation required")
        return value


class DefaultsPage(Page):
    stamp: Digest | None = None
    review: str | None = Field(default=None, max_length=280, pattern=r"^[A-Za-z0-9.]+$")
    limit: int = Field(default=10, ge=1, le=25)


def parse_management(operation, value):
    schema = {
        "catalog": Page,
        "roles": Page,
        "defaults-preview": DefaultsPage,
        "defaults-confirm": ConfirmDefaults,
        "object": Closed,
        "manifest": Closed,
        "preview": ObjectDraft,
        "publish": Publish,
        "role-save": RolePermissions,
        "manifest-preview": ManifestDraft,
        "build": Build,
        "ready": Activation,
        "activate": Activation,
        "freeze": Freeze,
        "receipt": Receipt,
    }.get(operation)
    if schema is None:
        raise BusinessException(
            422, "不支持的策略操作", error_code="FIELD_POLICY_INVALID"
        )
    try:
        return schema.model_validate(value).model_dump()
    except (ValidationError, ValueError):
        raise BusinessException(
            422, "字段策略请求无效", error_code="FIELD_POLICY_INVALID"
        ) from None

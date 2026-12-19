"""Fail-closed authorization for persisted AI business-result projections."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import STATUS_ENABLED
from app.core.auth import has_explicit_permission
from app.core.config import settings
from app.core.exceptions import BusinessException
from app.core.rbac import is_super_admin
from app.core.tenant import TenantContext, get_bound_tenant_context
from app.modules.ai.agents.safety.ai_config import get_ai_config_str_list
from app.modules.ai.agents.tools.registry import ToolRegistry
from app.modules.ai.constants import AI_CHAT_USE_PERMISSION
from app.modules.ai.core.data_scope_loader import build_data_scope_context
from app.modules.ai.models.conversation import AiConversation
from app.modules.ai.models.message import AiMessage
from app.modules.ai.models.operation_log import AiOperationLog
from app.modules.ai.models.prepared_action import AiPreparedAction
from app.modules.ai.service.agent_authorization_service import (
    agent_authorization_service,
)
from app.modules.ai.service.delivery_source_domains import validate_receipt
from app.modules.job.service.job_service import job_service
from app.modules.system.service.dept_service import dept_service
from app.modules.system.service.file_service import file_service
from app.modules.system.service.role_service import role_service
from app.modules.system.service.user_export_service import get_export_task
from app.modules.system.service.user_import_service import get_batch_detail
from app.modules.system.service.user_service import user_service
from app.utils.data_scope import DATA_SCOPE_UNION_RESOLVER_VERSION

DATA_SCOPE_RESOLVER_VERSION = DATA_SCOPE_UNION_RESOLVER_VERSION
RESULT_DOWNLOAD_TOKEN_TYPE = "ai_result_download"
RESULT_DOWNLOAD_TOKEN_TTL_SECONDS = 300
_RESULT_DOWNLOAD_SIGNING_CONTEXT = b"hohu:ai-result-download:v1\0"


def _canonical_hash(payload: dict[str, Any]) -> str:
    """Return the existing type-aware canonical SHA-256 representation."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        default=lambda value: f"{type(value).__qualname__}:{value!r}",
    ).encode()
    return sha256(encoded).hexdigest()


def _download_signing_key() -> bytes:
    """Derive a signing domain that cannot validate as an API access token."""
    return sha256(
        _RESULT_DOWNLOAD_SIGNING_CONTEXT + settings.SECRET_KEY.encode("utf-8")
    ).digest()


@dataclass(frozen=True)
class DeletionReceipt:
    """Safe completion facts, with no deleted targets or original payload."""

    content: str
    completed_tool_call_ids: tuple[str, ...]


@dataclass(frozen=True)
class ProjectionLineage:
    """Immutable authorization facts used by every persisted-result reader."""

    tenant_id: int
    agent_code: str
    tool_codes: tuple[str, ...]
    subject_refs: tuple[dict[str, str], ...]
    subject_refs_hash: str
    data_scope_hash: str | None
    resolver_version: str
    projection_dependency_message_ids: tuple[int, ...] = ()
    field_authority: dict | None = None


class ResultProjectionService:
    """Freeze and re-authorize AI result lineage without reading result payloads."""

    @staticmethod
    def _normalize_tool_codes(
        tool_codes: list[str] | tuple[str, ...],
    ) -> tuple[str, ...]:
        values = {str(value).strip() for value in tool_codes if str(value).strip()}
        return tuple(sorted(values))

    @staticmethod
    def normalize_subject_refs(
        subject_refs: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> tuple[dict[str, str], ...]:
        normalized: dict[tuple[str, str], dict[str, str]] = {}
        for value in subject_refs:
            if not isinstance(value, dict) or set(value) != {"type", "id"}:
                raise ValueError(
                    "projection subject refs require exact type and id keys"
                )
            subject_type = str(value["type"]).strip()
            subject_id = str(value["id"]).strip()
            if not subject_type or not subject_id:
                raise ValueError("projection subject refs cannot be blank")
            normalized[(subject_type, subject_id)] = {
                "type": subject_type,
                "id": subject_id,
            }
        return tuple(normalized[key] for key in sorted(normalized))

    @staticmethod
    def normalize_projection_dependency_message_ids(
        values: list[int | str] | tuple[int | str, ...],
    ) -> tuple[int, ...]:
        if len(values) > 4096:
            raise ValueError("projection dependency budget exceeded")
        normalized = {int(value) for value in values}
        if any(value <= 0 for value in normalized):
            raise ValueError("projection dependency message IDs must be positive")
        return tuple(sorted(normalized))

    @staticmethod
    def subject_refs_hash(subject_refs: tuple[dict[str, str], ...]) -> str:
        return _canonical_hash({"subjectRefs": list(subject_refs)})

    def freeze_lineage(
        self,
        *,
        tenant: TenantContext,
        agent_code: str,
        tool_codes: list[str] | tuple[str, ...],
        subject_refs: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        data_scope_hash: str | None = None,
        resolver_version: str = DATA_SCOPE_RESOLVER_VERSION,
        projection_dependency_message_ids: list[int | str] | tuple[int | str, ...] = (),
        field_authority: dict | None = None,
    ) -> ProjectionLineage:
        normalized_refs = self.normalize_subject_refs(subject_refs)
        return ProjectionLineage(
            tenant_id=tenant.tenant_id,
            field_authority=field_authority,
            agent_code=str(agent_code),
            tool_codes=self._normalize_tool_codes(tool_codes),
            subject_refs=normalized_refs,
            subject_refs_hash=self.subject_refs_hash(normalized_refs),
            data_scope_hash=data_scope_hash,
            resolver_version=resolver_version,
            projection_dependency_message_ids=(
                self.normalize_projection_dependency_message_ids(
                    projection_dependency_message_ids
                )
            ),
        )

    def lineage_from_record(
        self,
        record: Any,
        *,
        include_projection_dependencies: bool = True,
    ) -> ProjectionLineage | None:
        values = (
            getattr(record, "tenant_id", None),
            getattr(record, "agent_code", None),
            getattr(record, "tool_codes", None),
            getattr(record, "subject_refs", None),
            getattr(record, "subject_refs_hash", None),
            getattr(record, "resolver_version", None),
        )
        if any(value is None for value in values):
            return None
        try:
            normalized_refs = self.normalize_subject_refs(values[3])
            raw_dependencies = getattr(record, "projection_dependency_message_ids", ())
            if include_projection_dependencies and raw_dependencies is None:
                return None
            dependencies = (
                self.normalize_projection_dependency_message_ids(raw_dependencies)
                if include_projection_dependencies
                else ()
            )
        except (TypeError, ValueError):
            return None
        return ProjectionLineage(
            tenant_id=int(values[0]),
            field_authority=(
                getattr(record, "result_field_authority", None)
                if getattr(record, "status", None) in {"succeeded", "success"}
                and hasattr(record, "result_field_authority")
                else getattr(record, "field_authority", None)
            ),
            agent_code=str(values[1]),
            tool_codes=self._normalize_tool_codes(values[2]),
            subject_refs=normalized_refs,
            subject_refs_hash=str(values[4]),
            data_scope_hash=getattr(record, "data_scope_hash", None),
            resolver_version=str(values[5]),
            projection_dependency_message_ids=dependencies,
        )

    @staticmethod
    def projection_dependency_message_ids(record: Any) -> tuple[int, ...] | None:
        """Return normalized immutable message dependencies, or None for legacy rows."""
        raw = getattr(record, "projection_dependency_message_ids", None)
        if raw is None or not isinstance(raw, list):
            return None
        try:
            values = {int(value) for value in raw}
        except (TypeError, ValueError):
            return None
        if any(value <= 0 for value in values):
            return None
        return tuple(sorted(values))

    async def compute_data_scope_hash(
        self,
        db: AsyncSession,
        user: Any,
        *,
        data_scope: Any | None = None,
    ) -> str:
        scope = data_scope or await build_data_scope_context(db, user)
        dept_ids: str | list[str] = (
            "all"
            if scope.accessible_dept_ids is None
            else sorted(str(value) for value in scope.accessible_dept_ids)
        )
        payload = {
            "resolverVersion": DATA_SCOPE_RESOLVER_VERSION,
            "isSuperAdmin": is_super_admin(user),
            "enabledRoleScopes": [
                {
                    "roleId": str(role.role_id),
                    "dataScope": str(role.data_scope),
                }
                for role in sorted(
                    (role for role in user.roles if role.status == STATUS_ENABLED),
                    key=lambda item: item.role_id,
                )
            ],
            "ownerUserId": str(user.user_id),
            "accessibleDeptIds": dept_ids,
            "userScope": (
                "all" if scope.accessible_user_scope is None else "dept_or_self"
            ),
        }
        return _canonical_hash(payload)

    @staticmethod
    def projection_hash(lineage: ProjectionLineage) -> str:
        """Bind a token to the complete immutable projection lineage."""
        return _canonical_hash(
            {
                "tenantId": lineage.tenant_id,
                "agentCode": lineage.agent_code,
                "toolCodes": list(lineage.tool_codes),
                "subjectRefs": list(lineage.subject_refs),
                "subjectRefsHash": lineage.subject_refs_hash,
                "dataScopeHash": lineage.data_scope_hash,
                "resolverVersion": lineage.resolver_version,
                "projectionDependencyMessageIds": list(
                    lineage.projection_dependency_message_ids
                ),
                **(
                    {"fieldAuthority": lineage.field_authority}
                    if lineage.field_authority is not None
                    else {}
                ),
            }
        )

    async def issue_download_token(
        self,
        db: AsyncSession,
        user: Any,
        *,
        tenant: TenantContext,
        resource_type: str,
        resource_id: str,
        lineage: ProjectionLineage,
    ) -> str | None:
        """Issue a short-lived owner-bound token only after live authorization."""
        if lineage.tenant_id != tenant.tenant_id:
            return None
        # A download is an independent copy of this artifact, not of the whole
        # conversation. Re-prove the original transfer sources under the caller's
        # already complete plan; never embed potentially MiB of chat history.
        from app.db.authorization_plan_session import _Journal  # noqa: PLC0415
        from app.modules.ai.service.delivery_external_sources import (  # noqa: PLC0415
            artifact_source,  # noqa: PLC0415
        )
        from app.modules.ai.service.field_authority_runtime import (  # noqa: PLC0415
            ai_field_authority,  # noqa: PLC0415
        )

        journal = getattr(db, "_authorization_journal", None)
        if not isinstance(journal, _Journal) or resource_type != "user_export":
            return None
        if lineage.subject_refs != (
            {"type": "user_export_task", "id": str(resource_id)},
        ):
            return None
        try:
            group = await artifact_source(
                db,
                journal.handle,
                tenant=tenant,
                version=user.auth_version,
                resource_kind="export",
                identifier=str(resource_id),
                source_kind="export",
            )
            proof = await ai_field_authority.mint(
                db, journal.handle, tenant=tenant, domains=(group,)
            )
        except BusinessException:
            return None
        lineage = replace(
            lineage, field_authority=proof, projection_dependency_message_ids=()
        )
        allowed = await self.authorize_result_projection(
            db,
            user,
            owner_user_id=user.user_id,
            lineage=lineage,
        )
        if not allowed:
            return None
        now = datetime.now(UTC)
        payload = {
            "type": RESULT_DOWNLOAD_TOKEN_TYPE,
            "sub": str(user.user_id),
            "tenantId": lineage.tenant_id,
            "resourceType": resource_type,
            "resourceId": str(resource_id),
            "projection": {
                "agentCode": lineage.agent_code,
                "toolCodes": list(lineage.tool_codes),
                "subjectRefs": list(lineage.subject_refs),
                "subjectRefsHash": lineage.subject_refs_hash,
                "dataScopeHash": lineage.data_scope_hash,
                "resolverVersion": lineage.resolver_version,
                "projectionDependencyMessageIds": list(
                    lineage.projection_dependency_message_ids
                ),
                **(
                    {"fieldAuthority": lineage.field_authority}
                    if lineage.field_authority is not None
                    else {}
                ),
            },
            "projectionHash": self.projection_hash(lineage),
            "iat": now,
            "exp": now + timedelta(seconds=RESULT_DOWNLOAD_TOKEN_TTL_SECONDS),
        }
        token = jwt.encode(
            payload, _download_signing_key(), algorithm=settings.ALGORITHM
        )
        return token if len(token) <= 16384 else None

    def read_download_token(
        self,
        token: str,
        user: Any,
        *,
        tenant: TenantContext,
        resource_type: str,
        resource_id: str,
    ) -> ProjectionLineage | None:
        """Validate token identity, resource binding, and projection integrity."""
        try:
            payload = jwt.decode(
                token,
                _download_signing_key(),
                algorithms=[settings.ALGORITHM],
            )
            if payload.get("type") != RESULT_DOWNLOAD_TOKEN_TYPE:
                return None
            if int(payload.get("sub")) != int(user.user_id):
                return None
            if int(payload.get("tenantId")) != tenant.tenant_id:
                return None
            if payload.get("resourceType") != resource_type:
                return None
            if str(payload.get("resourceId")) != str(resource_id):
                return None
            projection = payload["projection"]
            lineage = self.freeze_lineage(
                tenant=tenant,
                agent_code=projection["agentCode"],
                tool_codes=projection["toolCodes"],
                subject_refs=projection["subjectRefs"],
                data_scope_hash=projection.get("dataScopeHash"),
                field_authority=projection.get("fieldAuthority"),
                resolver_version=projection["resolverVersion"],
                projection_dependency_message_ids=projection.get(
                    "projectionDependencyMessageIds", []
                ),
            )
            if lineage.subject_refs_hash != projection["subjectRefsHash"]:
                return None
            if self.projection_hash(lineage) != payload.get("projectionHash"):
                return None
            return lineage
        except (JWTError, KeyError, TypeError, ValueError):
            return None

    async def refresh_terminal_downloads(
        self,
        db: AsyncSession,
        user: Any,
        *,
        tenant: TenantContext,
        lineage: ProjectionLineage,
        action: AiPreparedAction,
    ) -> tuple[Any, Any]:
        """Refresh one terminal result and its card under the same resource checks."""
        data = action.result_data
        export_ids = []
        if action.execute_tool_name == "user.export" and isinstance(data, dict):
            export_id = data.get("exportId") or data.get("export_id")
            if export_id:
                export_ids.append(str(export_id))
        data, ui = await self.refresh_download_urls(
            db,
            user,
            tenant=tenant,
            lineage=lineage,
            value=[data, action.result_ui],
            resource_ids=export_ids,
        )
        return data, ui

    async def refresh_download_urls(
        self,
        db: AsyncSession,
        user: Any,
        *,
        tenant: TenantContext,
        lineage: ProjectionLineage,
        value: Any,
        resource_ids: list[str] | None = None,
    ) -> Any:
        """Replace persisted AI export URLs with newly authorized short tokens."""
        if lineage.tenant_id != tenant.tenant_id:
            return value
        export_ids = {
            subject["id"]
            for subject in lineage.subject_refs
            if subject["type"] == "user_export_task"
        }
        export_ids.update(str(value) for value in (resource_ids or []) if value)
        if not export_ids:
            return value

        urls: dict[str, str] = {}
        for export_id in sorted(export_ids):
            token_lineage = self.freeze_lineage(
                tenant=tenant,
                agent_code=lineage.agent_code,
                field_authority=lineage.field_authority,
                tool_codes=lineage.tool_codes,
                subject_refs=[
                    *lineage.subject_refs,
                    {"type": "user_export_task", "id": export_id},
                ],
                data_scope_hash=lineage.data_scope_hash,
                resolver_version=lineage.resolver_version,
                projection_dependency_message_ids=(
                    lineage.projection_dependency_message_ids
                ),
            )
            token = await self.issue_download_token(
                db,
                user,
                tenant=tenant,
                resource_type="user_export",
                resource_id=export_id,
                lineage=token_lineage,
            )
            if token is not None:
                urls[export_id] = f"/ai/download/user-export/{export_id}?token={token}"

        def replace(current: Any) -> Any:
            if isinstance(current, list):
                return [replace(item) for item in current]
            if isinstance(current, dict):
                return {key: replace(item) for key, item in current.items()}
            if isinstance(current, str):
                for export_id, url in urls.items():
                    if f"/ai/download/user-export/{export_id}" in current:
                        return url
            return current

        return replace(value)

    async def authorize_result_projection(
        self,
        db: AsyncSession,
        user: Any,
        *,
        owner_user_id: int,
        lineage: ProjectionLineage | None,
    ) -> bool:
        if lineage is None:
            return False
        if int(owner_user_id) != int(user.user_id):
            return False
        if lineage.tenant_id != get_bound_tenant_context(user).tenant_id:
            return False
        if validate_receipt(lineage.field_authority) is None:
            return False
        from app.modules.ai.service.field_authority_runtime import (  # noqa: PLC0415
            ai_field_authority,
        )

        if not await ai_field_authority.visible(
            db,
            tenant=get_bound_tenant_context(user),
            frozen=lineage.field_authority,
            actor_user_version=user.auth_version,
        ):
            return False
        if not has_explicit_permission(user, AI_CHAT_USE_PERMISSION):
            return False
        if self.subject_refs_hash(lineage.subject_refs) != lineage.subject_refs_hash:
            return False
        if lineage.resolver_version != DATA_SCOPE_RESOLVER_VERSION:
            return False
        if not await self._authorize_agent_and_tools(db, user, lineage):
            return False
        if lineage.data_scope_hash is not None:
            current_hash = await self.compute_data_scope_hash(db, user)
            if current_hash != lineage.data_scope_hash:
                return False
        if not await self._authorize_subjects(db, user, lineage):
            return False
        return await self._authorize_projection_dependencies(
            db,
            user,
            owner_user_id=owner_user_id,
            dependency_message_ids=lineage.projection_dependency_message_ids,
        )

    async def deletion_receipt(
        self,
        db: AsyncSession,
        user: Any,
        *,
        owner_user_id: int,
        message: AiMessage | Any,
        completion_states: dict | None = None,
    ) -> DeletionReceipt | None:
        """Expose only an actor's audited success, never deleted business data."""
        if message.role != "assistant" or not message.trace_id:
            return None
        lineage = self.lineage_from_record(message)
        if (
            lineage is None
            or "user.batch_delete" not in lineage.tool_codes
            or self.subject_refs_hash(lineage.subject_refs) != lineage.subject_refs_hash
        ):
            return None
        # This new fixed-text receipt contains no entity data or prior answer.
        # Original messages and their dependencies remain subject-authorized.
        receipt_lineage = replace(
            lineage,
            subject_refs=(),
            subject_refs_hash=self.subject_refs_hash(()),
            projection_dependency_message_ids=(),
        )
        if not await self.authorize_result_projection(
            db, user, owner_user_id=owner_user_id, lineage=receipt_lineage
        ):
            return None
        call_ids = [
            call["tool_call_id"]
            for call in message.tool_calls or ()
            if isinstance(call, dict)
            and call.get("tool") == "user.batch_delete"
            and isinstance(call.get("tool_call_id"), str)
        ]
        if not call_ids:
            return None
        successes = await db.scalars(
            select(AiOperationLog.tool_call_id).where(
                AiOperationLog.tenant_id == lineage.tenant_id,
                AiOperationLog.user_id == owner_user_id,
                AiOperationLog.conversation_id == message.conversation_id,
                AiOperationLog.trace_id == message.trace_id,
                AiOperationLog.agent_code == lineage.agent_code,
                AiOperationLog.tool_name == "user.batch_delete",
                AiOperationLog.tool_call_id.in_(call_ids),
                AiOperationLog.status == "success",
            )
        )
        from app.modules.ai.service.completion_read_state_service import (  # noqa: PLC0415
            completion_read_state_service,
        )

        if completion_states is None:
            completion_states = await completion_read_state_service.read(
                tenant=get_bound_tenant_context(user), tool_call_ids=call_ids
            )
        completed = tuple(
            sorted(
                call_id
                for call_id in set(successes.all())
                if (state := completion_states.get(call_id))
                and state.verified
                and state.status == "success"
            )
        )
        if not completed:
            return None
        return DeletionReceipt(
            content="本轮删除操作已成功完成。目标数据已删除，历史详情不再展示。",
            completed_tool_call_ids=completed,
        )

    async def authorize_message_projection(
        self,
        db: AsyncSession,
        user: Any,
        *,
        owner_user_id: int,
        message: AiMessage | Any,
    ) -> bool:
        """Authorize a message and every prior assistant projection used as context."""
        dependencies = self.projection_dependency_message_ids(message)
        if dependencies is None:
            return False
        if not await self.authorize_result_projection(
            db,
            user,
            owner_user_id=owner_user_id,
            lineage=self.lineage_from_record(
                message,
                include_projection_dependencies=False,
            ),
        ):
            return False

        root_id = int(message.message_id)
        conversation_id = int(message.conversation_id)
        tenant = get_bound_tenant_context(user)
        if root_id in dependencies:
            return False

        visited: set[int] = set()
        pending = set(dependencies)
        rounds = 0
        while pending:
            rounds += 1
            if rounds > 32 or len(pending | visited) > 4096:
                return False
            batch = pending - visited
            if not batch:
                break
            rows = (
                (
                    await db.execute(
                        select(AiMessage).where(
                            AiMessage.tenant_id == tenant.tenant_id,
                            AiMessage.conversation_id == conversation_id,
                            AiMessage.message_id.in_(batch),
                        )
                    )
                )
                .scalars()
                .all()
            )
            by_id = {int(item.message_id): item for item in rows}
            if set(by_id) != batch:
                return False
            for dependency in rows:
                if dependency.role == "user":
                    return False
                nested = self.projection_dependency_message_ids(dependency)
                if nested is None or root_id in nested:
                    return False
                if not await self.authorize_result_projection(
                    db,
                    user,
                    owner_user_id=owner_user_id,
                    lineage=self.lineage_from_record(
                        dependency,
                        include_projection_dependencies=False,
                    ),
                ):
                    return False
                pending.update(nested)
            visited.update(batch)
        return True

    async def collect_message_projection_dependencies(
        self,
        db: AsyncSession,
        *,
        conversation_id: int,
        tenant: TenantContext,
    ) -> list[int]:
        """Freeze every prior active assistant projection as a transitive dependency."""
        messages = (
            (
                await db.execute(
                    select(AiMessage).where(
                        AiMessage.tenant_id == tenant.tenant_id,
                        AiMessage.conversation_id == conversation_id,
                        AiMessage.role != "user",
                        AiMessage.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        dependencies: set[int] = set()
        for message in messages:
            dependencies.add(int(message.message_id))
            nested = self.projection_dependency_message_ids(message)
            if nested is not None:
                dependencies.update(nested)
        return sorted(dependencies)

    async def _authorize_projection_dependencies(
        self,
        db: AsyncSession,
        user: Any,
        *,
        owner_user_id: int,
        dependency_message_ids: tuple[int, ...],
    ) -> bool:
        visited: set[int] = set()
        pending = set(dependency_message_ids)
        tenant = get_bound_tenant_context(user)
        rounds = 0
        while pending:
            rounds += 1
            if rounds > 32 or len(pending | visited) > 4096:
                return False
            batch = pending - visited
            if not batch:
                break
            rows = (
                (
                    await db.execute(
                        select(AiMessage)
                        .join(
                            AiConversation,
                            (AiConversation.tenant_id == AiMessage.tenant_id)
                            & (
                                AiConversation.conversation_id
                                == AiMessage.conversation_id
                            ),
                        )
                        .where(
                            AiMessage.tenant_id == tenant.tenant_id,
                            AiMessage.message_id.in_(batch),
                            AiConversation.user_id == owner_user_id,
                            AiConversation.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            by_id = {int(item.message_id): item for item in rows}
            if set(by_id) != batch:
                return False
            for dependency in rows:
                if dependency.role == "user":
                    return False
                nested = self.projection_dependency_message_ids(dependency)
                if nested is None:
                    return False
                if not await self.authorize_result_projection(
                    db,
                    user,
                    owner_user_id=owner_user_id,
                    lineage=self.lineage_from_record(
                        dependency,
                        include_projection_dependencies=False,
                    ),
                ):
                    return False
                pending.update(nested)
            visited.update(batch)
        return True

    async def _authorize_agent_and_tools(
        self,
        db: AsyncSession,
        user: Any,
        lineage: ProjectionLineage,
    ) -> bool:
        try:
            await agent_authorization_service.authorize_agent_access(
                db, user, lineage.agent_code
            )
        except BusinessException:
            return False
        permissions = agent_authorization_service.tool_permissions(user)
        tenant = get_bound_tenant_context(user)
        enabled_extra = set(
            await get_ai_config_str_list(
                db, "ai:enabled_tools", default=[], tenant=tenant
            )
        )
        registry = ToolRegistry.get()
        for tool_code in lineage.tool_codes:
            registered = registry.find(tool_code)
            if registered is None or registered.meta.agent != lineage.agent_code:
                return False
            meta = registered.meta
            if not set(meta.required_perms) <= permissions:
                return False
            if not meta.default_enabled and meta.name not in enabled_extra:
                return False
            if not meta.llm_visible:
                source = registry.prepared_source_for(meta.name)
                if source is None or not set(source.meta.required_perms) <= permissions:
                    return False
                if (
                    not source.meta.default_enabled
                    and source.meta.name not in enabled_extra
                ):
                    return False
        return True

    async def _authorize_subjects(
        self,
        db: AsyncSession,
        user: Any,
        lineage: ProjectionLineage,
    ) -> bool:
        if not lineage.subject_refs:
            return True
        tenant = get_bound_tenant_context(user)
        if tenant.tenant_id != lineage.tenant_id:
            return False
        delegable_role_ids: list[int] = []
        managed_role_ids: list[int] = []
        grantable_menu_ids: list[int] = []
        grantable_agent_ids: list[int] = []
        complete_role_assignment_user_ids: list[int] = []
        role_assignment_access_user_ids: list[int] = []
        try:
            for subject in lineage.subject_refs:
                subject_type = subject["type"]
                if subject_type == "delegable_role":
                    delegable_role_ids.append(int(subject["id"]))
                elif subject_type == "managed_role":
                    managed_role_ids.append(int(subject["id"]))
                elif subject_type == "grantable_menu":
                    grantable_menu_ids.append(int(subject["id"]))
                elif subject_type == "grantable_agent":
                    grantable_agent_ids.append(int(subject["id"]))
                elif subject_type == "complete_user_role_assignment":
                    complete_role_assignment_user_ids.append(int(subject["id"]))
                elif subject_type == "user_role_assignment_access":
                    role_assignment_access_user_ids.append(int(subject["id"]))

            if (
                delegable_role_ids
                or managed_role_ids
                or complete_role_assignment_user_ids
                or role_assignment_access_user_ids
            ):
                from app.modules.system.service.user_role_assignment_service import (  # noqa: PLC0415
                    user_role_assignment_service,
                )

            if managed_role_ids:
                from app.modules.system.service.role_management_service import (  # noqa: PLC0415
                    role_management_service,
                )

            if grantable_menu_ids or grantable_agent_ids:
                from app.modules.system.service.grant_authority import (  # noqa: PLC0415
                    grant_authority_service,
                )

                authority = await grant_authority_service.build(
                    db,
                    int(user.user_id),
                    tenant=tenant,
                )
                if grantable_menu_ids and not authority.allows_menu_ids(
                    set(grantable_menu_ids)
                ):
                    return False
                if grantable_agent_ids and not authority.allows_agent_ids(
                    set(grantable_agent_ids)
                ):
                    return False

            if delegable_role_ids and not (
                await user_role_assignment_service.roles_are_assignable(
                    db,
                    actor_user_id=int(user.user_id),
                    role_ids=delegable_role_ids,
                    tenant=tenant,
                )
            ):
                return False
            for role_id in managed_role_ids:
                await role_management_service.authorize_role_projection(
                    db,
                    actor_user_id=int(user.user_id),
                    role_id=role_id,
                    tenant=tenant,
                )
            for target_user_id in complete_role_assignment_user_ids:
                (
                    _roles,
                    complete,
                ) = await user_role_assignment_service.get_complete_assignable_roles(
                    db,
                    actor_user_id=int(user.user_id),
                    target_user_id=target_user_id,
                    tenant=tenant,
                )
                if not complete:
                    return False
            for target_user_id in role_assignment_access_user_ids:
                await user_role_assignment_service.ensure_role_assignment_access(
                    db,
                    actor_user_id=int(user.user_id),
                    target_user_id=target_user_id,
                    tenant=tenant,
                )
        except (BusinessException, TypeError, ValueError):
            return False

        scope = await build_data_scope_context(db, user)
        for subject in lineage.subject_refs:
            if subject["type"] in {
                "delegable_role",
                "managed_role",
                "grantable_menu",
                "grantable_agent",
                "complete_user_role_assignment",
                "user_role_assignment_access",
            }:
                continue
            if not await self._authorize_subject(
                db,
                user,
                scope=scope,
                tenant_id=lineage.tenant_id,
                subject=subject,
            ):
                return False
        return True

    async def _authorize_subject(
        self,
        db: AsyncSession,
        user: Any,
        *,
        scope: Any,
        tenant_id: int,
        subject: dict[str, str],
    ) -> bool:
        subject_type = subject["type"]
        subject_id = subject["id"]
        tenant = get_bound_tenant_context(user)
        if tenant.tenant_id != tenant_id:
            return False
        try:
            if subject_type == "user":
                user_id = int(subject_id)
                if scope.accessible_user_scope is not None:
                    user_scope = scope.accessible_user_scope.subquery()
                    visible = await db.scalar(
                        select(user_scope.c.user_id)
                        .where(user_scope.c.user_id == user_id)
                        .limit(1)
                    )
                    return visible is not None
                return await user_service.user_exists(db, user_id, tenant=tenant)
            if subject_type == "dept":
                dept_id = int(subject_id)
                if scope.accessible_dept_ids is not None:
                    return dept_id in scope.accessible_dept_ids
                await dept_service.get_by_id(db, dept_id, tenant=tenant)
                return True
            if subject_type == "role":
                await role_service.get_role_detail(db, int(subject_id), tenant=tenant)
                return True
            if subject_type == "job":
                await job_service.get_by_id(db, int(subject_id), tenant=tenant)
                return True
            if subject_type == "file":
                await file_service.get_by_id(
                    db,
                    int(subject_id),
                    tenant=tenant,
                    owner_user_id=user.user_id,
                )
                return True
            if subject_type == "user_import_batch":
                batch, _operator_name = await get_batch_detail(
                    db, subject_id, tenant=tenant
                )
                return batch is not None and batch.operator_id == user.user_id
            if subject_type == "user_export_task":
                task = await get_export_task(
                    db,
                    subject_id,
                    operator_id=user.user_id,
                    allow_cross_owner=False,
                    tenant=tenant,
                )
                return task is not None
        except (BusinessException, TypeError, ValueError):
            return False
        return False

    async def lineage_for_operation_log(
        self,
        db: AsyncSession,
        log: AiOperationLog,
    ) -> ProjectionLineage | None:
        action = (
            await db.execute(
                select(AiPreparedAction).where(
                    AiPreparedAction.tenant_id == log.tenant_id,
                    AiPreparedAction.execute_tool_call_id == log.tool_call_id,
                )
            )
        ).scalar_one_or_none()
        if action is not None:
            return self.lineage_from_record(action)
        if log.tool_name == "user.import_preview":
            from app.modules.ai.service.preview_completion_service import (  # noqa: PLC0415
                preview_lineage,
                verify_historical_preview,
            )

            try:
                audit = await verify_historical_preview(
                    db,
                    log,
                    await db.get(AiConversation, log.conversation_id),
                    await db.get(AiMessage, log.source_user_message_id),
                    tenant_id=log.tenant_id,
                    user_id=log.user_id,
                )
                return preview_lineage(
                    log,
                    audit,
                    TenantContext(
                        tenant_id=log.tenant_id,
                        tenant_code="projection",
                        actor_user_id=log.user_id,
                        tenant_version=1,
                        source="access_token",
                    ),
                )
            except (BusinessException, TypeError, ValueError):
                return None
        messages = (
            await db.execute(
                select(AiMessage).where(
                    AiMessage.tenant_id == log.tenant_id,
                    AiMessage.conversation_id == log.conversation_id,
                    AiMessage.trace_id == log.trace_id,
                    AiMessage.role == "assistant",
                    AiMessage.is_active.is_(True),
                )
            )
        ).scalars()
        for message in messages:
            lineage = self.lineage_from_record(message)
            if lineage is not None and log.tool_name in lineage.tool_codes:
                return lineage
        return None


result_projection_service = ResultProjectionService()

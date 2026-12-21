"""HTTP and controlled-preparation management share the same current-authority owner."""

from app.core.authorization_plan import (
    LockMode,
    LockPlan,
    ResourceKind,
    TenantLock,
    TransactionBudget,
)
from app.core.exceptions import BusinessException
from app.core.field_policy.documents import digest
from app.core.field_policy.qualification import read_server_qualification
from app.core.rbac import is_super_admin
from app.db.authorization_owner import (
    commit_authorization_session,
    rollback_authorization_session,
)
from app.db.authorization_system_owner import require_candidate_session
from app.modules.auth.permission_collect import collect_user_permission_codes
from app.modules.system.schemas.field_management import parse_management
from app.modules.system.service.authorization_read_budget import (
    AuthorizationReadBudget,
    bounded_authorization_reads,
)
from app.modules.system.service.authorization_system_candidate import (
    system_authorization_candidate as system,
)
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions,
)
from app.modules.system.service.field_management import (
    forbidden,
    prepare_management,
    wire,
)
from app.modules.system.service.generic_field_policy_service import (
    generic_field_policy_service as policies,
)
from app.modules.system.service.user_field_context import load_current_user

PERMISSIONS = {
    **dict.fromkeys(
        (
            "catalog",
            "roles",
            "object",
            "manifest",
            "receipt",
            "preview",
            "manifest-preview",
            "defaults-preview",
        ),
        "view",
    ),
    **dict.fromkeys(("publish", "build", "ready", "role-save"), "edit"),
    **dict.fromkeys(("activate", "freeze", "defaults-confirm"), "activate"),
}


async def save_permissions(
    db, tx, *, tenant, actor, catalog, role_id, payload, menu_input
):
    """Prepare every grant against the original actor, then lock and commit as one."""
    request_hash = digest({"role": role_id, "data": payload}, 4 * 1024 * 1024)
    previous = await policies.receipt(
        db, tenant=tenant, request_id=payload["requestId"]
    )
    if previous is not None:
        if previous.get("permissionsDigest") != request_hash:
            raise BusinessException(
                409, "请求标识已使用", error_code="FIELD_POLICY_REQUEST_CONFLICT"
            )
        await prepare_management(
            db,
            tx,
            tenant=tenant,
            actor=actor,
            catalog=catalog,
            operation="object",
            payload={},
            role_id=role_id,
            object_id=payload["changes"][0]["objectId"],
            role_entry=True,
            require_direct=True,
        )
        return wire(previous)

    commands = []
    for entry in payload["changes"]:
        data = {k: v for k, v in entry.items() if k != "objectId"}
        data.update(reason=payload["reason"], requestId=payload["requestId"])
        _, command = await prepare_management(
            db,
            tx,
            tenant=tenant,
            actor=actor,
            catalog=catalog,
            operation="publish",
            role_id=role_id,
            object_id=entry["objectId"],
            payload=data,
            role_entry=True,
            require_direct=True,
        )
        commands.append(command)
    first, *rest = commands
    first.update(
        expected_epoch=int(payload["expectedEpoch"]),
        permissions_digest=request_hash,
        additional=[
            {k: obj[k] for k in ("object_id", "binding_version", "rules")}
            for obj in rest
        ],
    )
    plan = await policies.plan(
        db, tx, tenant=tenant, catalog=catalog, command=first, role_edit=True
    )
    locks = plan.lock_plan
    menus = None
    if menu_input is not None:
        menus = await system.plan(db, tx, menu_input)
        current = {
            str(r["menu_id"])
            for r in menus.facts[ResourceKind.ROLE_MENUS]
            if r["role_id"] == role_id
        }
        if current != set(payload["menu"]["before"]):
            raise BusinessException(
                409,
                "角色菜单已变化，请刷新",
                error_code="FIELD_POLICY_VERSION_CONFLICT",
            )
        locks = LockPlan(
            tuple(set(locks.existing).union(menus.locks.existing)),
            (*locks.new, *menus.locks.new),
        )
    await tx.lock(locks)
    await load_current_user(db, tenant=tenant, actor_user_version=actor.auth_version)
    async with tx.role_permissions(tenant.tenant_id):
        if menus is not None:
            await system.apply(db, tx, menus)
        return wire(await policies.apply(db, tx, plan, tenant=tenant, catalog=catalog))


class FieldManagementOwner:
    async def execute(
        self,
        db,
        *,
        tenant,
        actor_user_version,
        catalog,
        operation,
        payload,
        role_id=None,
        object_id=None,
        manifest_id=None,
        maintenance=False,
    ):
        require_candidate_session(db)
        writing = operation in {
            "role-save",
            "publish",
            "build",
            "freeze",
            "ready",
            "activate",
            "defaults-confirm",
        }
        try:
            menu_input = None
            if operation == "role-save":
                if maintenance:
                    raise forbidden()
                parsed = parse_management(operation, payload)
                if parsed["menu"] is not None:
                    menu_input = await system.prepare_input(
                        db,
                        tenant=tenant,
                        actor_user_version=actor_user_version,
                        operation="role.menus",
                        target_id=role_id,
                        payload=[int(mid) for mid in parsed["menu"]["after"]],
                    )
            qualification = read_server_qualification(catalog=catalog)
            with bounded_authorization_reads(
                db, AuthorizationReadBudget(max_bytes=128 * 1024 * 1024)
            ):
                async with authorization_transactions.scope(
                    db,
                    tenants=(
                        TenantLock(
                            tenant.tenant_id,
                            LockMode.EXCLUSIVE if writing else LockMode.SHARED,
                        ),
                    ),
                    budget=TransactionBudget(timeout_ms=15000 if writing else 8000),
                ) as tx:
                    actor = await load_current_user(
                        db, tenant=tenant, actor_user_version=actor_user_version
                    )
                    required = PERMISSIONS.get(operation)
                    codes = collect_user_permission_codes(actor)
                    role_entry = not maintenance and operation in {
                        "role-save",
                        "object",
                        "preview",
                        "publish",
                        "catalog",
                        "receipt",
                        "roles",
                    }
                    accepted = {f"system:role:field-policy-{required}"}
                    if role_entry and required == "view":
                        accepted.add("system:role:field-policy-edit")
                    if (
                        not required
                        or (
                            menu_input is not None
                            and "system:role:menu-auth" not in codes
                        )
                        or not accepted.intersection(codes)
                        or (not role_entry and not is_super_admin(actor))
                    ):
                        raise forbidden()
                    if (
                        operation in {"ready", "activate", "defaults-confirm"}
                        and qualification is None
                    ):
                        raise BusinessException(
                            409,
                            "需要当前全系统字段资格",
                            error_code="FIELD_POLICY_ACTIVATION_BLOCKED",
                        )
                    if operation == "role-save":
                        result = await save_permissions(
                            db,
                            tx,
                            tenant=tenant,
                            actor=actor,
                            catalog=catalog,
                            role_id=role_id,
                            payload=payload,
                            menu_input=menu_input,
                        )
                        command = None
                    else:
                        result, command = await prepare_management(
                            db,
                            tx,
                            tenant=tenant,
                            actor=actor,
                            catalog=catalog,
                            operation=operation,
                            payload=payload,
                            role_id=role_id,
                            object_id=object_id,
                            manifest_id=manifest_id,
                            qualification=qualification,
                            role_entry=role_entry,
                        )
                    if command is not None:
                        plan = await policies.plan(
                            db,
                            tx,
                            tenant=tenant,
                            catalog=catalog,
                            command=command,
                            role_edit=operation == "publish",
                            qualification=qualification,
                        )
                        await tx.lock(plan.lock_plan)
                        await load_current_user(
                            db, tenant=tenant, actor_user_version=actor_user_version
                        )
                        result = wire(
                            await policies.apply(
                                db, tx, plan, tenant=tenant, catalog=catalog
                            )
                        )
        except BaseException:
            await rollback_authorization_session(db)
            raise
        if writing:
            await commit_authorization_session(db)
        else:
            await rollback_authorization_session(db)
        return result

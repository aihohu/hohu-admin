"""Department function defaults. Reads and contact writes have separate authority."""

from dataclasses import replace

from app.core.exceptions import BusinessException
from app.core.field_policy import Grant
from app.core.field_policy.contracts import require
from app.modules.system.field_policy.dept.field_policy import (
    CONTACT_MASKS,
    PERMISSION_CODES,
    supports,
)
from app.modules.system.field_policy.dept.field_policy import OBJECT_ID as DEPT
from app.modules.system.field_policy.role_rules import preserve_bound_rules


def department_revision_rules(current, submitted):
    """Retain bound rules outside the declared field/use pairs during role edits."""
    previous = current["rules"] if current and current["archived_at"] is None else None
    wrapped = isinstance(submitted, dict)
    if isinstance(previous, list) and wrapped:
        raise BusinessException(
            422, "仅可变更部门联系方式规则", error_code="FIELD_POLICY_INVALID"
        )
    if wrapped:
        require(
            set(submitted) == {"department_defaults", "rules"}
            and submitted["department_defaults"] is True
        )
    return preserve_bound_rules(previous, submitted, supports)


def role_functions(roles):
    return {
        str(role.role_id): (
            role.role_code == "R_SUPER",
            {m.permission for m in role.menus},
        )
        for role in roles
        if role.status == "1"
    }


def cap_contact(grant):
    if (
        grant.ref.object_id == DEPT
        and grant.ref.field_id in CONTACT_MASKS
        and grant.access.operation == "read"
        and grant.effect == "allow"
    ):
        return replace(grant, level="masked", mask_id=CONTACT_MASKS[grant.ref.field_id])
    return grant


def function_allows(access, super_role, permissions):
    if access.operation in {"create", "update"}:
        return PERMISSION_CODES[access.operation] in permissions
    return super_role or PERMISSION_CODES["read"] in permissions


def department_grants(catalog, tenant_id, role_id, super_role, permissions):
    grants = []
    uses = {
        use
        for action in ("dept.list", "dept.create", "dept.update")
        for use in catalog.actions[action].uses
        if use.ref.object_id == DEPT and not catalog.fields[use.ref].structural
    }
    for use in sorted(uses):
        if use.ref.field_id in CONTACT_MASKS and use.access.operation in {
            "create",
            "update",
        }:
            continue
        if function_allows(use.access, super_role, permissions):
            grants.append(cap_contact(Grant(tenant_id, role_id, use.ref, use.access)))
    return tuple(grants)

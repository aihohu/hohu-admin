"""Department function defaults. Reads and contact writes have separate authority."""

from dataclasses import replace

from app.core.field_policy import Grant

CONTACT_MASKS = {"phone": "phone/v1", "email": "email/v1"}
DEPT = "system.dept"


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
        return (
            "system:dept:add" if access.operation == "create" else "system:dept:edit"
        ) in permissions
    return super_role or "system:dept:list" in permissions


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

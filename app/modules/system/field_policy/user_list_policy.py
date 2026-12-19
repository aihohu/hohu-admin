"""Reviewed field-purpose mapping for the role editor and its immutable revisions."""

from app.core.exceptions import BusinessException
from app.core.field_policy import Access, FieldRef, Grant, compile_rules
from app.core.field_policy.contracts import primitive, require
from app.core.field_policy.documents import load_rules
from app.modules.system.field_policy.department_defaults import (
    department_revision_rules,
)
from app.modules.system.field_policy.dept import field_policy as dept
from app.modules.system.field_policy.list_admission import FieldRoles
from app.modules.system.field_policy.registry import (
    MODULE_POLICIES,
    ROLE_CONFIGURABLE_OBJECTS,
)
from app.modules.system.field_policy.role_rules import preserve_bound_rules
from app.modules.system.field_policy.user import field_policy as user
from app.modules.system.field_policy.user.field_policy import (
    CONTACTS,
    READ,
    USES,
)
from app.modules.system.field_policy.user.field_policy import (
    CREATE as CREATE,
)
from app.modules.system.field_policy.user.field_policy import (
    DEFAULT as DEFAULT,
)
from app.modules.system.field_policy.user.field_policy import (
    UPDATE as UPDATE,
)

MODE_OBJECTS = frozenset({user.OBJECT_ID, *MODULE_POLICIES})


def object_uses(catalog, object_id):
    if policy := MODULE_POLICIES.get(object_id):
        return policy.editor_uses(catalog)
    require(object_id == user.OBJECT_ID)
    return user.editor_uses(catalog)


def module_default_policy(uses):
    """A newly bound module starts with no ordinary exceptions or explicit grants."""
    return {"mode": "restrict_selected", **{purpose: [] for purpose in uses}}


def editor_accesses(catalog, object_id):
    """Exact role-editable accesses, including the operation and query use."""
    if object_id == dept.OBJECT_ID:
        return {name: field.accesses for name, field in dept.CONTACT_FIELDS.items()}
    result = {}
    for fields in object_uses(catalog, object_id).values():
        for name, accesses in fields.items():
            result.setdefault(name, set()).update(accesses)
    return result


def role_revision_rules(catalog, object_id, current, submitted):
    if object_id not in ROLE_CONFIGURABLE_OBJECTS:
        raise BusinessException(
            422, "业务对象不可配置", error_code="FIELD_POLICY_INVALID"
        )
    previous = current["rules"] if current and current["archived_at"] is None else None
    if isinstance(previous, dict) and not isinstance(submitted, dict):
        raise BusinessException(
            409, "请重新加载角色字段配置", error_code="FIELD_POLICY_PROTOCOL_REQUIRED"
        )
    if object_id == dept.OBJECT_ID:
        return department_revision_rules(current, submitted)
    allowed = editor_accesses(catalog, object_id)
    return preserve_bound_rules(
        previous, submitted, lambda name, access: access in allowed.get(name, ())
    )


def sensitive_fields(object_id):
    return (
        MODULE_POLICIES[object_id].explicit_fields
        if object_id in MODULE_POLICIES
        else user.SENSITIVE
    )


def user_list_roles(roles):
    return tuple(
        str(role.role_id)
        for role in roles
        if role.status == "1"
        and any(menu.permission == user.PERMISSION_CODES["read"] for menu in role.menus)
    )


def initial_admin_policy():
    """First draft only. Never infer a password grant from a role at runtime."""
    return {**DEFAULT, "export": [], "sensitive": {"create": ["password"]}}


def with_contact_defaults(policy, contacts=CONTACTS):
    """Materialize the masked read grant when creating a new revision."""
    if policy["mode"] != "restrict_selected" or not contacts:
        return policy
    sensitive = dict(policy.get("sensitive", {}))
    read = set(sensitive.get("read", ()))
    sensitive["read"] = sorted(read | (contacts - set(policy["read"])))
    return {**policy, "sensitive": sensitive}


def selected_grants(tenant_id, role_id, policy, *, object_id="system.user", uses=None):
    uses = USES if uses is None else uses
    sensitive = sensitive_fields(object_id)
    require(
        type(policy) is dict
        and {"mode", "read", "query"}
        <= policy.keys()
        <= uses.keys() | {"mode", "sensitive"}
    )
    mode = policy["mode"]
    require(mode in ("allow_selected", "restrict_selected"))
    positive = policy.get("sensitive", {})
    require(type(positive) is dict and positive.keys() <= policy.keys() & uses.keys())
    result = []
    for purpose, fields in uses.items():
        if purpose not in policy:
            continue  # Older revisions keep their explicit rules for this purpose.
        names = policy[purpose]
        require(
            type(names) is list and all(type(n) is str and n in fields for n in names)
        )
        require(names == sorted(set(names)))
        explicit = positive.get(purpose, [])
        require(
            type(explicit) is list
            and all(type(n) is str and n in sensitive and n in fields for n in explicit)
        )
        require(
            explicit == sorted(set(explicit)) and not set(explicit).intersection(names)
        )
        require(not explicit or mode == "restrict_selected")
        selected_names = set(names)
        for name, accesses in fields.items():
            selected = name in selected_names
            if mode == "allow_selected" and not selected:
                continue
            if (
                mode == "restrict_selected"
                and not selected
                and name in sensitive
                and name not in explicit
            ):
                continue
            effect = "deny" if mode == "restrict_selected" and selected else "allow"
            for access in accesses:
                level = (
                    "masked"
                    if object_id == user.OBJECT_ID
                    and name in user.MASKED_FIELDS.get(purpose, ())
                    and effect == "allow"
                    else "plain"
                )
                result.append(
                    Grant(
                        tenant_id,
                        str(role_id),
                        FieldRef(object_id, name),
                        access,
                        effect,
                        level,
                    )
                )
    return tuple(result)


def editor_defaults(
    document, active_grants, tenant_id, role_id, *, uses=USES, object_id="system.user"
):
    grants = active_grants or ()
    current = FieldRoles(tenant_id, grants)
    copy_fields = {
        purpose: sorted(
            name
            for name, accesses in fields.items()
            if all(
                current.permits(tenant_id, {str(role_id)}, FieldRef(object_id, name), a)
                for a in ((*accesses, READ) if purpose == "export" else accesses)
            )
        )
        for purpose, fields in uses.items()
    }
    owned = {
        (name, a)
        for fields in uses.values()
        for name, accesses in fields.items()
        for a in accesses
    }
    policy = document["list_policy"] if isinstance(document, dict) else {}
    raw = document["rules"] if isinstance(document, dict) else document
    managed = {
        (name, a)
        for purpose in {"read", "query"} | (policy.keys() & uses.keys())
        for name, accesses in uses[purpose].items()
        for a in accesses
    }
    remainder = [
        rule
        for rule in raw
        if (rule["field_id"], Access(**rule["access"])) not in managed
    ]
    return {
        "list_fields": {p: sorted(fs) for p, fs in uses.items()},
        "sensitive_fields": sorted(sensitive_fields(object_id)),
        "list_accesses": [
            {"field_id": name, "access": primitive(a)} for name, a in sorted(owned)
        ],
        "copy_fields": copy_fields if active_grants is not None else None,
        "list_remainder": remainder,
    }


def load_policy_rules(catalog, document, *, tenant_id, role_id, object_id):
    if object_id == dept.OBJECT_ID and type(document) is dict:
        require(
            set(document) == {"department_defaults", "rules"}
            and document["department_defaults"] is True
        )
        result = load_rules(
            catalog,
            document["rules"],
            tenant_id=tenant_id,
            role_id=role_id,
            object_id=object_id,
        )
        # Bound v1 documents may contain a contact purpose later withdrawn from the editor.
        require(
            all(
                (
                    dept.supports(g.ref.field_id, g.access)
                    or (
                        g.ref.field_id in {"phone", "email"}
                        and g.access in {READ, CREATE, UPDATE}
                    )
                )
                and (
                    g.access.operation != "read"
                    or g.effect == "deny"
                    or g.level == "masked"
                )
                for g in result
            )
        )
        return result
    if type(document) is list:
        return load_rules(
            catalog, document, tenant_id=tenant_id, role_id=role_id, object_id=object_id
        )
    require(
        object_id in MODE_OBJECTS
        and type(document) is dict
        and set(document) == {"list_policy", "rules"}
    )
    policy = document["list_policy"]
    uses = object_uses(catalog, object_id)
    grants = selected_grants(tenant_id, role_id, policy, object_id=object_id, uses=uses)
    others = load_rules(
        catalog,
        document["rules"],
        tenant_id=tenant_id,
        role_id=role_id,
        object_id=object_id,
    )
    require(
        all(
            grant.access not in fields.get(grant.ref.field_id, ())
            for grant in others
            for purpose, fields in uses.items()
            if purpose in policy
        )
    )
    result = grants + others
    compile_rules(catalog, result)
    return result

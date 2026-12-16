"""Evaluate user management actions against tenant-bound role facts."""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

import casbin
from sqlalchemy import and_, false, or_

from app.core.exceptions import AuthorizationException
from app.modules.system.field_policy.user.field_policy import (
    OWNER_ACTIONS,
    PERMISSION_CODES,
)


@dataclass(frozen=True)
class RoleFacts:
    tenant: int
    enabled: bool
    super_admin: bool
    permissions: frozenset[str]


@lru_cache(maxsize=1)
def list_engine():
    # This model contains only reviewed actions. User/tenant facts are
    # request arguments and never stored on the shared enforcer.
    model = casbin.Model()
    model.load_model_from_text("""
[request_definition]
r = tenant, role, action
[policy_definition]
p = action, eft
[policy_effect]
e = some(where (p.eft == allow))
[matchers]
m = r.action == p.action && r.tenant == r.role.tenant && r.role.enabled && (r.role.super_admin || r.action in r.role.permissions)
""")
    engine = casbin.Enforcer(model)
    engine.enable_auto_save(False)
    for purpose in ("read", "create", "update", "export"):
        engine.add_policy(PERMISSION_CODES[purpose], "allow")
    return engine


def user_write_roles(roles, tenant_id, action):
    permission = dict(OWNER_ACTIONS[purpose] for purpose in ("create", "update"))[
        action
    ]
    return _admitted(roles, tenant_id, permission)


def user_export_roles(roles, tenant_id):
    """Only roles that can export may supply rows, fields or relation sources."""
    eligible = _admitted(roles, tenant_id, PERMISSION_CODES["export"])
    if not eligible:
        raise AuthorizationException("缺少操作权限", error_code="MISSING_PERMISSION")
    return eligible


def _admitted(roles, tenant_id, permission):
    return tuple(
        role
        for role in roles
        if list_engine().enforce(
            tenant_id,
            RoleFacts(
                role.tenant_id,
                role.status == "1",
                role.role_code == "R_SUPER",
                frozenset(menu.permission for menu in role.menus if menu.permission),
            ),
            permission,
        )
    )


@lru_cache(maxsize=1)
def field_engine():
    model = casbin.Model()
    model.load_model_from_text("""
[request_definition]
r = tenant, owner, roles, allowed, denied
[policy_definition]
p = eft
[policy_effect]
e = some(where (p.eft == allow)) && !some(where (p.eft == deny))
[matchers]
m = r.tenant == r.owner && ((p.eft == "allow" && overlaps(r.roles, r.allowed)) || (p.eft == "deny" && overlaps(r.roles, r.denied)))
""")
    engine = casbin.Enforcer(model)
    engine.enable_auto_save(False)
    engine.add_function("overlaps", lambda left, right: not left.isdisjoint(right))
    engine.add_policy("allow")
    engine.add_policy("deny")
    return engine


class FieldRoles:
    """Both the point matcher and SQL consume the same tenant-bound grant sets."""

    def __init__(self, tenant_id, grants):
        self.tenant_id = tenant_id
        self.by_field = defaultdict(lambda: (set(), set()))
        for grant in grants:
            if grant.tenant_id == tenant_id:
                allow, deny = self.by_field[grant.ref, grant.access]
                (allow if grant.effect == "allow" else deny).add(grant.role_id)

    def permits(self, tenant_id, applicable_roles, ref, access):
        allow, deny = self.by_field.get((ref, access), ((), ()))
        return field_engine().enforce(
            tenant_id, self.tenant_id, applicable_roles, allow, deny
        )

    def coverage(self, scopes, ref, access):
        allow, deny = self.by_field.get((ref, access), ((), ()))

        def intersects(roles):
            return or_(
                false(),
                *(scopes[rid].is_(True) for rid in sorted(roles) if rid in scopes),
            )

        return and_(intersects(allow), ~intersects(deny))

"""Explicit registrations for module-owned role policies in the current catalog."""

from types import MappingProxyType

from app.core.field_policy import Catalog
from app.core.field_policy.contracts import require
from app.modules.system.data_scope_demo.field_policy import POLICY as DATA_SCOPE_DEMO
from app.modules.system.field_policy.dept import field_policy as dept
from app.modules.system.field_policy.user import field_policy as user


def register_modules(*policies):
    objects = {policy.object_spec.object_id: policy for policy in policies}
    require(
        len(objects)
        == len({p.surface for p in policies})
        == len({p.route_name for p in policies})
        == len(policies)
    )
    require(
        not ({dept.OBJECT_ID, user.OBJECT_ID} & objects.keys())
        and not ({dept.ROUTE_NAME, user.ROUTE_NAME} & {p.route_name for p in policies})
    )
    codes = [code for p in policies for _, code in p.permissions]
    require(len(codes) == len(set(codes)))
    return MappingProxyType(objects)


MODULE_POLICIES = register_modules(DATA_SCOPE_DEMO)


def role_menu_routes():
    return {
        user.ROUTE_NAME: user.OBJECT_ID,
        dept.ROUTE_NAME: dept.OBJECT_ID,
        **{p.route_name: key for key, p in MODULE_POLICIES.items()},
    }


ROLE_CONFIGURABLE_OBJECTS = frozenset(role_menu_routes().values())


def compile_module_policies(base_objects, base_actions):
    objects, actions = dict(base_objects), dict(base_actions)
    for object_id, policy in MODULE_POLICIES.items():
        objects[object_id] = policy.object_spec
        for action in policy.actions():
            actions[action.action_id] = action
    catalog = Catalog(tuple(objects.values()), tuple(actions.values()))
    user.validate_catalog(catalog)
    dept.rule_fields(catalog)
    return catalog

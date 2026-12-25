"""Fresh tenant, ordinary actor, active manifest without internal bindings."""

from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, update

from app.core.authorization_plan import LockMode, TenantLock
from app.core.exceptions import BusinessException
from app.db.base import role_menus
from app.modules.system.field_policy.management_defaults import (
    ACTIONS,
    form_actions,
    management_functions,
    management_grants,
)
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.field_policy.registry import ROLE_CONFIGURABLE_OBJECTS
from app.modules.system.models.menu import Menu
from app.modules.system.models.tenant import Tenant
from app.modules.system.service.authorization_read_budget import (
    bounded_authorization_reads,
)
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions as transactions,
)
from app.modules.system.service.defaults_preview import role_changes
from app.modules.system.service.delivery_read_context import load_delivery_context
from app.modules.system.service.ordinary_field_context import load_ordinary_context
from app.modules.system.service.parameter_context import load_parameter_context
from app.modules.system.service.relation_read_context import load_relation_read_context
from tests.modules.system.test_authorization_system_candidate import TENANT
from tests.modules.system.test_ordinary_function_defaults import (
    business as business,
)
from tests.modules.system.test_ordinary_function_defaults import (
    fresh as fresh,
)
from tests.modules.system.test_ordinary_function_defaults import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_ordinary_function_defaults import (
    system_sessions as system_sessions,
)

EXAMPLES = {
    "role.list": ("system.role", "role_name"),
    "menu.list": ("system.menu", "menu_name"),
    "dict-type.list": ("system.dict_type", "dict_name"),
    "dict-data.list": ("system.dict_data", "dict_label"),
    "config.list": ("system.config", "config_name"),
    "settings.group": ("system.setting", "site_name"),
    "job.list": ("job.definition", "job_name"),
    "file.list": ("system.file", "original_name"),
    "transfer.import-list": ("transfer.import", "status"),
    "transfer.export-list": ("transfer.export", "status"),
    "transfer.audit-list": ("transfer.audit", "event"),
    "delivery.operation-list": ("system.operation_log", "action"),
    "delivery.login-list": ("system.login_log", "status"),
    "delivery.job-list": ("job.log", "status"),
    "delivery.trace-list": ("ai.operation_log", "tool_name"),
    "delivery.feedback-list": ("ai.routing_feedback", "feedback"),
}


async def enable(plain, codes):
    async with plain.begin() as db:
        for mid, code in enumerate(sorted(codes), 9601):
            await db.execute(
                insert(Menu).values(
                    tenant_id=0,
                    menu_id=mid,
                    menu_name=code,
                    menu_type="F",
                    permission=code,
                    status="1",
                )
            )
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=501, menu_id=mid)
            )


async def read(factory, action, obj):
    async with (
        factory() as db,
        transactions.scope(db, tenants=(TenantLock(0, LockMode.SHARED),)) as tx,
    ):
        with bounded_authorization_reads(db):
            args = {"tenant": TENANT, "actor_user_version": 1}
            if action.startswith("dict-"):
                surface, operation = action.split(".")
                ctx = await load_ordinary_context(
                    db, tx, **args, surface=surface, operation=operation
                )
            elif action.startswith(("config.", "settings.", "job.")):
                ctx = await load_parameter_context(db, tx, **args, action=action)
            elif action.startswith(("menu.", "role.")):
                ctx = await load_relation_read_context(
                    db, tx, **args, action=action, objects={obj}
                )
            else:
                ctx = await load_delivery_context(
                    db, tx, tenant=TENANT, version=1, action=action
                )
            return {
                (g.ref.object_id, g.ref.field_id, g.access.operation)
                for g in ctx.rules.index.values()
                if g.role_id == "501" and g.effect == "allow"
            }


async def test_role_query_does_not_grant_edit_and_revocation_applies_to_next_request(
    fresh,
):
    factory, plain = fresh
    await enable(plain, {"system:role:list"})
    grants = await read(factory, "role.list", "system.role")
    assert ("system.role", "role_name", "read") in grants
    assert not any(op in {"create", "update"} for _, _, op in grants)
    async with plain.begin() as db:
        await db.execute(
            delete(role_menus).where(
                role_menus.c.tenant_id == 0,
                role_menus.c.role_id == 501,
                role_menus.c.menu_id == 9601,
            )
        )
    with pytest.raises(BusinessException) as denied:
        await read(factory, "role.list", "system.role")
    assert denied.value.error_code == "MISSING_PERMISSION"


def test_management_defaults_are_limited_to_current_action_role_and_tenant():
    catalog = production_catalog()

    def role(rid, *, tenant=0, status="1", code="system:role:list"):
        return SimpleNamespace(
            tenant_id=tenant,
            role_code="ORDINARY",
            role_id=rid,
            status=status,
            menus=[SimpleNamespace(permission=code)],
        )

    roles = [
        role(11),
        role(12, tenant=2),
        role(13, status="2"),
        role(14, code="system:menu:list"),
        role(15),
        role(16, code="system:role:edit"),
    ]
    ids = {"11", "12", "13", "14", "16"}

    def defaults(action, bound=()):
        return management_grants(
            catalog,
            0,
            {"system.role", "system.menu"},
            ids,
            bound,
            form_actions(action),
            management_functions(roles, 0, action),
        )

    grants = defaults("role.list")
    assert {g.role_id for g in grants if g.access.operation == "read"} == {"11"}
    assert {g.role_id for g in grants if g.access.operation == "update"} == {"16"}
    assert not any(g.ref.field_id in {"agent_ids", "menu_ids"} for g in grants)
    assert {g.role_id for g in defaults("menu.list")} == {"14"}
    # Binding keys exist even when a historical allow-list is empty.
    assert not defaults("role.list", {("system.role", "11"), ("system.role", "16")})
    for action in (
        "user.list-read",
        "transfer.user-export",
        "ai.source-read",
        "ai.tool.role.list",
        "role.management-read",
        "role.assignable-read",
        "role.menus-read",
        "role.agents-read",
    ):
        assert not defaults(action)
    expected = {obj for obj, _ in EXAMPLES.values()}
    assert set(catalog.objects) - ROLE_CONFIGURABLE_OBJECTS == expected | {
        "ai.routing_log",
        "ai.agent",
        "ai.conversation",
        "ai.message",
    }
    assert set(ACTIONS.values()) == expected


@pytest.mark.parametrize(
    "action", [*EXAMPLES, "dict-type.options", "dict-data.options"]
)
async def test_fresh_builtin_action_reads_its_fields_only(fresh, monkeypatch, action):
    factory, plain = fresh
    obj, field = EXAMPLES[action.replace(".options", ".list")]
    await enable(plain, production_catalog().actions[action].permission_codes)

    async def no_agents(*_args, **_kwargs):
        return []

    monkeypatch.setattr(
        "app.modules.ai.service.agent_authorization_service.agent_authorization_service.list_agents",
        no_agents,
    )
    grants = await read(factory, action, obj)
    assert (obj, field, "read") in grants
    assert {o for o, _, _ in grants} == {obj}
    assert not any(
        op in {"create", "update", "export", "import"} for _, _, op in grants
    )


async def test_defaults_switch_and_revocation_are_checked_on_each_request(fresh):
    factory, plain = fresh
    await enable(
        plain,
        {
            "system:dict-data:list",
            "system:config:list",
            "system:file:list",
            "monitor:login-log:list",
        },
    )
    actions = ("dict-data.options", "config.list", "file.list", "delivery.login-list")
    for enabled in (False, True):
        async with plain.begin() as db:
            await db.execute(
                update(Tenant)
                .where(Tenant.tenant_id == 0)
                .values(function_field_defaults=enabled)
            )
        for action in actions:
            assert bool(await read(factory, action, ACTIONS[action])) is enabled
    async with plain.begin() as db:
        await db.execute(
            delete(role_menus).where(
                role_menus.c.tenant_id == 0,
                role_menus.c.role_id == 501,
                role_menus.c.menu_id.between(9601, 9604),
            )
        )
    for action in actions:
        with pytest.raises(BusinessException) as denied:
            await read(factory, action, ACTIONS[action])
        assert denied.value.error_code in {"MISSING_PERMISSION", "FIELD_POLICY_DENIED"}


def test_default_switch_previews_matching_uses_and_preserves_bound_objects():
    catalog = production_catalog()
    role = SimpleNamespace(role_id=11, role_code="ORDINARY", status="1")
    head = {"function_field_defaults": False, "department_contact_defaults": True}
    assign = {"system:user:role-auth"}
    assert not any(
        change["action"] == "ai.tool.user.create"
        for change in role_changes(catalog, 0, role, assign, set(), {}, head)
    )
    assert {
        change["field_id"]
        for change in role_changes(
            catalog, 0, role, assign | {"system:user:add"}, set(), {}, head
        )
        if change["action"] == "ai.tool.user.create"
    } == {"role_code", "role_name", "status"}
    codes = {"system:role:list", "system:menu:add"}
    result = role_changes(catalog, 0, role, codes, {"system.menu"}, {}, head)
    assert {item["action"] for item in result} == {"role.list"}
    assert any(
        item["field_id"] == "role_code" and item["access"]["operation"] == "sort"
        for item in result
    )
    assert not role_changes(catalog, 0, role, codes, set(ACTIONS.values()), {}, head)
    codes = {
        "system:dict-data:list",
        "system:setting:list",
        "system:file:list",
        "system:job-log:list",
        "system:job:list",
    }
    result = role_changes(
        catalog, 0, role, codes, {"system.file", "job.definition"}, {}, head
    )
    assert {item["object_id"] for item in result} == {
        "system.dict_data",
        "system.setting",
        "job.log",
    }
    assert all(
        item["access"]["operation"] not in {"update", "create"} for item in result
    )


def test_controls_and_sources_are_action_scoped():
    catalog = production_catalog()

    def fields(action, codes, *, super_role=False, bound=()):
        return {
            (g.ref.object_id, g.ref.field_id, g.access.operation)
            for g in management_grants(
                catalog,
                0,
                catalog.objects,
                {"11"},
                bound,
                form_actions(action),
                {"11": (super_role, codes)},
            )
        }

    assert not fields("config.publish", {"system:config:edit"}, super_role=True)
    assert fields("config.publish", {"system:config:publish"}, super_role=True)
    assert all(
        op == "export" for _, _, op in fields("config.list", {"system:config:export"})
    )
    assert ("system.setting", "auth:default_password", "read") not in fields(
        "settings.group", set(), super_role=True
    )
    assert ("system.setting", "registration_role_id", "update") not in fields(
        "settings.save", {"system:setting:edit"}
    )
    assert not fields("job.run", {"system:job:edit"})
    assert not fields("file.parse", {"system:file:list"}, super_role=True)
    assert fields("file.download", {"system:file:list"}) == {
        ("system.file", "content", "read")
    }
    assert not fields("transfer.export-download", {"system:user:list"}, super_role=True)
    assert not fields("delivery.operation-read", {"ai:chat:use"})
    job_codes = {"system:job-log:list", "system:job:list"}
    assert {
        name
        for obj, name, _ in fields("delivery.job-list", job_codes)
        if obj == "job.definition"
    } == {"job_key", "job_name"}
    feedback = {"ai:routing-feedback:list", "ai:chat:use"}
    assert {
        name
        for obj, name, _ in fields("delivery.feedback-list", feedback)
        if obj == "ai.agent"
    } == {"name"}
    assert not fields(
        "delivery.feedback-list",
        feedback,
        bound={("ai.agent", "11"), ("ai.routing_feedback", "11")},
    )

"""Unbound role defaults, assignment and transfer sources under a sealed tenant."""

from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select, update

from app.constants import USER_ROLE_CODE
from app.core.authorization_plan import LockMode, ResourceKind, TenantLock
from app.core.exceptions import BusinessException
from app.core.field_policy import Access
from app.db.base import role_menus, user_depts, user_roles
from app.modules.ai.service.delivery_source_guard import require_tool_sources
from app.modules.system.models.dept import Dept
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.schemas.data_scope_demo import DataScopeDemoQuery
from app.modules.system.service.authorization_read_budget import (
    bounded_authorization_reads,
)
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions as transactions,
)
from app.modules.system.service.relation_field_write_guard import (
    load_relation_write_context,
)
from app.modules.system.service.transfer_relation_sources import require_import_sources
from app.modules.system.service.user_ai_fields import user_ai_fields
from tests.modules.system.test_authorization_business_owner import business as business
from tests.modules.system.test_authorization_system_candidate import TENANT
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_ordinary_field_active import activate
from tests.modules.system.test_relation_field_writes import activate_relations


async def primary(plain):
    async with plain.begin() as db:
        await db.execute(
            insert(Dept).values(
                tenant_id=0, dept_id=401, dept_name="main", ancestors="0", status="1"
            )
        )
        await db.execute(
            insert(user_depts).values(
                tenant_id=0, user_id=101, dept_id=401, is_primary="Y"
            )
        )


@pytest.fixture
async def fresh(system_sessions, monkeypatch, business):
    factory, plain = system_sessions
    await primary(plain)
    await business[0]("data-scope-demo.create", payload={"title": "ordinary"})
    await activate(system_sessions, monkeypatch)
    async with plain.begin() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == 0)
            .values(function_field_defaults=True, department_contact_defaults=True)
        )
        await db.execute(update(Role).where(Role.role_id == 201).values(status="2"))
        await db.execute(
            insert(Role).values(
                tenant_id=0,
                role_id=501,
                role_name="new",
                role_code="NEW",
                data_scope="1",
                status="1",
            )
        )
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=501)
        )
        for mid, code in enumerate(
            (
                "data-scope-demo:list",
                "data-scope-demo:add",
                "user:import",
                "dept:list",
                "user:add",
                "user:role-auth",
            ),
            9001,
        ):
            await db.execute(
                insert(Menu).values(
                    tenant_id=0,
                    menu_id=mid,
                    menu_name=code,
                    menu_type="F",
                    permission=f"system:{code}",
                    status="1",
                )
            )
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=501, menu_id=mid)
            )
    return factory, plain


async def test_unbound_module_defaults_are_tenant_gated_and_keep_sensitive_fields_private(
    fresh, business
):
    _, plain = fresh

    async def page(**filters):
        return await business[2].read(
            tenant=TENANT,
            actor_user_version=1,
            operation="data-scope-demo.list",
            query=DataScopeDemoQuery(**filters),
        )

    result = await page(title="ordinary")
    (row,) = result["records"]
    assert (
        row["title"] == "ordinary" and "dept_id" not in row and "create_by" not in row
    )
    assert result["field_policy"]["can_create"]
    async with plain.begin() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == 0)
            .values(function_field_defaults=False)
        )
    assert "title" not in (await page())["records"][0]
    with pytest.raises(BusinessException):
        await page(title="ordinary")


async def test_creation_relations_follow_function_without_unlocking_credentials(fresh):
    factory, _ = fresh
    async with (
        factory() as db,
        transactions.scope(db, tenants=(TenantLock(0, LockMode.SHARED),)) as tx,
    ):
        ctx = await load_relation_write_context(
            db,
            tx,
            tenant=TENANT,
            actor_user_version=1,
            facts={ResourceKind.USER_DEPTS: ()},
            objects={"system.user"},
            user_action="user.create",
        )
        ctx.write(
            "system.user",
            701,
            "user.create",
            Access("replace", "management.relations"),
            ("roles", "departments"),
            proposed_depts={401},
        )
        with pytest.raises(BusinessException):
            ctx.write(
                "system.user",
                701,
                "user.create",
                Access("create", "management.create"),
                ("password",),
                proposed_depts={401},
            )


async def add_chat_and_default_role(db, *, actor_role):
    await db.execute(
        insert(Role).values(
            tenant_id=0,
            role_id=502,
            role_name="member",
            role_code=USER_ROLE_CODE,
            data_scope="1",
            status="1",
        )
    )
    await db.execute(
        insert(Menu).values(
            tenant_id=0,
            menu_id=9010,
            menu_name="chat",
            menu_type="F",
            permission="ai:chat:use",
            status="1",
        )
    )
    await db.execute(
        insert(role_menus).values(tenant_id=0, role_id=actor_role, menu_id=9010)
    )


async def test_ai_create_cannot_borrow_sensitive_fields_from_a_role_without_add(
    system_sessions, monkeypatch
):
    factory, plain = system_sessions
    await activate_relations(system_sessions, monkeypatch)
    async with plain.begin() as db:
        # Only 201 has an explicit password grant. 502 can create ordinary
        # fields and assign roles, but cannot supply the password itself.
        await db.execute(
            update(Role).where(Role.role_id == 201).values(role_code="FIRST")
        )
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == 0)
            .values(function_field_defaults=True)
        )
        await add_chat_and_default_role(db, actor_role=201)
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=502)
        )
        for code in ("system:user:role-auth", "system:user:add"):
            mid = (
                await db.scalars(select(Menu.menu_id).where(Menu.permission == code))
            ).one()
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=502, menu_id=mid)
            )

    async def check():
        async with (
            factory() as db,
            transactions.scope(db, tenants=(TenantLock(0),)) as tx,
        ):
            await user_ai_fields.before(
                db,
                tx,
                tenant=TENANT,
                version=1,
                tool="user.create",
                args={"user_name": "newmember"},
                preflight=True,
            )

    await check()
    async with plain.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 201).values(data_scope="5"))
    with pytest.raises(BusinessException) as scoped:
        await check()
    assert scoped.value.error_code == "FIELD_WRITE_DENIED"
    async with plain.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 201).values(data_scope="1"))
        await db.execute(
            delete(role_menus).where(
                role_menus.c.role_id == 201,
                role_menus.c.menu_id.in_(
                    select(Menu.menu_id).where(Menu.permission == "system:user:add")
                ),
            )
        )
    with pytest.raises(BusinessException) as missing:
        await check()
    assert missing.value.error_code == "FIELD_WRITE_DENIED"


async def test_ai_create_sources_are_limited_to_the_chosen_relations(fresh):
    factory, plain = fresh
    async with plain.begin() as db:
        await add_chat_and_default_role(db, actor_role=501)
        await db.execute(
            insert(Dept).values(
                tenant_id=0, dept_id=402, dept_name="other", ancestors="0", status="1"
            )
        )

    async def sources(**args):
        async with (
            factory() as db,
            transactions.scope(db, tenants=(TenantLock(0, LockMode.SHARED),)) as tx,
        ):
            with bounded_authorization_reads(db):
                context = await require_tool_sources(
                    db,
                    tx,
                    tenant=TENANT,
                    version=1,
                    tool="user.create",
                    args={"user_name": "proposed", **args},
                    preflight=True,
                )
            return {
                d["object_id"]: d["records"]
                for d in context.delivery_domains
                if d["records"]
            }

    assert await sources(primary_dept_id=401) == {
        "system.role": ["502"],
        "system.dept": ["401"],
    }
    assert await sources(role_assignment="NONE") == {}
    with pytest.raises(BusinessException) as absent:
        await sources(primary_dept_id=499)
    assert absent.value.error_code == "FIELD_READ_DENIED"
    async with plain.begin() as db:
        await db.execute(
            delete(role_menus).where(
                role_menus.c.role_id == 501,
                role_menus.c.menu_id == 9006,
            )
        )
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=502)
        )
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=502, menu_id=9006)
        )
    with pytest.raises(BusinessException) as missing:
        await sources()
    assert missing.value.error_code == "FIELD_READ_DENIED"


async def test_import_department_matching_requires_same_role_and_full_source_scope(
    fresh,
):
    factory, plain = fresh

    async def check():
        async with (
            factory() as db,
            transactions.scope(db, tenants=(TenantLock(0, LockMode.SHARED),)) as tx,
        ):
            with bounded_authorization_reads(db):
                await require_import_sources(
                    db,
                    tx,
                    tenant=TENANT,
                    version=1,
                    records=(SimpleNamespace(role_input=None),),
                )

    await check()
    async with plain.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 501).values(data_scope="5"))
    with pytest.raises(BusinessException):
        await check()
    async with plain.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 501).values(data_scope="1"))
        await db.execute(
            update(Menu)
            .where(Menu.menu_id == 9004)
            .values(permission="system:dept:edit")
        )
    with pytest.raises(BusinessException):
        await check()


async def test_omit_nullable_demo_content_only_not_explicit_null_or_default_status(
    business, system_sessions, monkeypatch
):
    execute, plain, owner = business
    await primary(plain)
    await activate(system_sessions, monkeypatch, missing=(("content", "create"),))
    result = await owner.read(
        tenant=TENANT,
        actor_user_version=1,
        operation="data-scope-demo.list",
        query=DataScopeDemoQuery(),
    )
    assert result["field_policy"]["can_create"]
    assert "content" not in result["field_policy"]["create"]
    assert (await execute("data-scope-demo.create", payload={"title": "ok"}))[
        "status"
    ] == "1"
    for content in (None, "", "no"):
        with pytest.raises(BusinessException) as error:
            await execute(
                "data-scope-demo.create", payload={"title": "bad", "content": content}
            )
        assert error.value.code == 403


async def test_demo_business_default_still_requires_status_grant(
    business, system_sessions, monkeypatch
):
    execute, plain, _ = business
    await primary(plain)
    await activate(system_sessions, monkeypatch, missing=(("status", "create"),))
    with pytest.raises(BusinessException) as error:
        await execute("data-scope-demo.create", payload={"title": "no status grant"})
    assert error.value.code == 403

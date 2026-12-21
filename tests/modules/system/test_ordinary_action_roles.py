"""A role may contribute rows and grants only for its own enabled actions."""

import pytest
from sqlalchemy import delete, insert, select, update

from app.core.exceptions import BusinessException
from app.core.field_policy import Grant
from app.db.base import role_depts, role_menus, user_depts, user_roles
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.models.data_scope_demo import DataScopeDemo
from app.modules.system.models.dept import Dept
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.schemas.data_scope_demo import DataScopeDemoQuery
from tests.modules.system.test_authorization_business_owner import business as business
from tests.modules.system.test_authorization_system_candidate import TENANT
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_ordinary_field_active import activate


@pytest.fixture
async def scoped(business, system_sessions, monkeypatch):
    execute, plain, owner = business
    async with plain() as db, db.begin():
        for dept_id in (401, 402):
            await db.execute(
                insert(Dept).values(
                    tenant_id=0,
                    dept_id=dept_id,
                    dept_name=str(dept_id),
                    ancestors="0",
                    status="1",
                )
            )
            await db.execute(
                insert(DataScopeDemo).values(
                    tenant_id=0,
                    demo_id=dept_id + 300,
                    dept_id=dept_id,
                    create_by=101,
                    title="record",
                    content="original",
                    status="1",
                )
            )
        await db.execute(
            insert(user_depts).values(
                tenant_id=0, user_id=101, dept_id=401, is_primary="Y"
            )
        )
        await db.execute(
            insert(Role).values(
                tenant_id=0,
                role_id=501,
                role_name="Wide",
                role_code="WIDE",
                data_scope="1",
                status="1",
            )
        )
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=501)
        )
    await activate(
        system_sessions,
        monkeypatch,
        extra_grants=tuple(
            Grant(0, "501", ref, access)
            for ref, field in production_catalog().fields.items()
            if ref.object_id == "system.data_scope_demo"
            for access in field.accesses
        ),
    )
    async with plain() as db, db.begin():
        await db.execute(
            update(Role)
            .where(Role.role_id == 201)
            .values(role_code="NARROW", data_scope="3")
        )
        for key, action in enumerate(("list", "edit", "delete", "add"), 9001):
            await db.execute(
                insert(Menu).values(
                    tenant_id=0,
                    menu_id=key,
                    menu_name=action,
                    menu_type="F",
                    status="1",
                    permission=f"system:data-scope-demo:{action}",
                )
            )
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=201, menu_id=key)
            )

    async def page():
        return await owner.read(
            tenant=TENANT,
            actor_user_version=1,
            operation="data-scope-demo.list",
            query=DataScopeDemoQuery(title="record"),
        )

    return execute, plain, page


async def test_revoke_list_removes_rows_and_total_next_request(scoped):
    _, plain, page = scoped
    async with plain() as db, db.begin():
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=501, menu_id=9001)
        )
    assert (await page())["total"] == 2
    async with plain() as db, db.begin():
        await db.execute(delete(role_menus).where(role_menus.c.role_id == 501))
    result = await page()
    assert result["total"] == 1
    assert [int(row["demo_id"]) for row in result["records"]] == [701]


@pytest.mark.parametrize("action", ["update", "delete"])
async def test_wide_list_cannot_extend_a_narrow_write(scoped, action):
    execute, plain, _ = scoped
    async with plain() as db, db.begin():
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=501, menu_id=9001)
        )
    kwargs = {"payload": {"content": "changed"}} if action == "update" else {}
    with pytest.raises(BusinessException) as rejected:
        await execute(f"data-scope-demo.{action}", ids=(702,), **kwargs)
    assert rejected.value.code == 404
    async with plain() as db:
        assert (
            await db.scalar(
                select(DataScopeDemo.content).where(DataScopeDemo.demo_id == 702)
            )
            == "original"
        )
    await execute(f"data-scope-demo.{action}", ids=(701,), **kwargs)


async def test_row_actions_and_proposed_create_use_independent_eligible_roles(scoped):
    execute, plain, page = scoped
    async with plain() as db, db.begin():
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=501, menu_id=9001)
        )
        await db.execute(
            delete(role_menus).where(
                role_menus.c.role_id == 201, role_menus.c.menu_id == 9001
            )
        )
    own, other = (await page())["records"]
    assert "content" in own["field_policy"]["update"]
    assert other["field_policy"]["update"] == []
    async with plain() as db, db.begin():
        await db.execute(update(Role).where(Role.role_id == 201).values(data_scope="2"))
        await db.execute(
            insert(role_depts).values(tenant_id=0, role_id=201, dept_id=402)
        )
    assert not (await page())["field_policy"]["can_create"]
    with pytest.raises(BusinessException) as rejected:
        await execute("data-scope-demo.create", payload={"title": "outside"})
    assert rejected.value.code == 403

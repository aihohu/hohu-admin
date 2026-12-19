"""Tenant admission must prove all maintenance capabilities on a single account."""

import json

import pytest
from sqlalchemy import delete, event, insert, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.exceptions import BusinessException
from app.db.base import Base, role_menus, user_roles
from app.db.session import engine
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.models.user import User
from tests.modules.system.field_policy_test_support import isolated_field_policy_schema
from tools.ops.policy_preparation_identity import require_preparation_administrators


async def denied(sessions):
    with pytest.raises(BusinessException) as error:
        await require_preparation_administrators(sessions)
    assert error.value.error_code == "FIELD_POLICY_ADMIN_PREFLIGHT_REQUIRED"


@pytest.fixture
async def registry():
    base = create_async_engine(engine.url, poolclass=NullPool)
    try:
        async with isolated_field_policy_schema(base) as scoped:
            async with scoped.begin() as conn:
                await conn.run_sync(
                    Base.metadata.create_all,
                    tables=[Menu.__table__, user_roles, role_menus],
                )
            yield async_sessionmaker(scoped)
    finally:
        await base.dispose()


async def populate(sessions, count):
    ids = range(count)
    async with sessions.begin() as db:
        await db.execute(
            insert(Tenant.__table__),
            [
                {
                    "tenant_id": i,
                    "tenant_code": f"tenant-{i}",
                    "tenant_name": "Tenant",
                    "status": "1",
                    "lifecycle_state": "active",
                    "bootstrap_version": 1,
                    "bootstrap_key_hash": f"{i:064x}" if i else None,
                    "bootstrap_fingerprint": "b" * 64 if i else None,
                }
                for i in ids
            ],
        )
        await db.execute(
            insert(User.__table__),
            [
                {
                    "tenant_id": i,
                    "user_id": 10000 + i,
                    "user_name": "admin",
                    "status": "1",
                    "hashed_password": "no-login",
                }
                for i in ids
            ],
        )
        await db.execute(
            insert(Role.__table__),
            [
                {
                    "tenant_id": i,
                    "role_id": 20000 + i,
                    "role_code": "R_SUPER",
                    "role_name": "admin",
                    "status": "1",
                    "data_scope": "1",
                }
                for i in ids
            ],
        )
        await db.execute(
            insert(user_roles),
            [{"tenant_id": i, "user_id": 10000 + i, "role_id": 20000 + i} for i in ids],
        )
        await db.execute(
            insert(Menu.__table__),
            [
                {
                    "tenant_id": i,
                    "menu_id": 30000 + i * 3 + n,
                    "menu_name": suffix,
                    "menu_type": "F",
                    "status": "1",
                    "permission": "system:role:field-policy-" + suffix,
                }
                for i in ids
                for n, suffix in enumerate(("view", "edit", "activate"))
            ],
        )
        await db.execute(
            insert(role_menus),
            [
                {"tenant_id": i, "role_id": 20000 + i, "menu_id": 30000 + i * 3 + n}
                for i in ids
                for n in range(3)
            ],
        )


async def test_preflight_scans_permission_catalog_once_without_correlated_plans(
    registry,
):
    await populate(registry, 2)
    scoped = registry.kw["bind"]
    statements = []

    def capture(_conn, _cursor, sql, params, _context, _many):
        statements.append((sql, params))

    event.listen(scoped.sync_engine, "before_cursor_execute", capture)
    try:
        await require_preparation_administrators(registry)
    finally:
        event.remove(scoped.sync_engine, "before_cursor_execute", capture)
    setup, (sql, params) = statements
    assert setup[0] == "SET LOCAL statement_timeout = '2s'"
    async with scoped.connect() as db:
        plan = (
            await db.exec_driver_sql("EXPLAIN (FORMAT JSON) " + sql, params)
        ).scalar_one()
    if isinstance(plan, str):
        plan = json.loads(plan)

    def walk(node):
        yield node
        for child in node.get("Plans", ()):
            yield from walk(child)

    nodes = list(walk(plan[0]["Plan"]))
    assert sum(n.get("Relation Name") == "sys_menu" for n in nodes) == 1
    assert not any(n.get("Parent Relationship") == "SubPlan" for n in nodes)


async def test_preflight_can_combine_enabled_roles_only_for_the_same_user(registry):
    await populate(registry, 2)
    await require_preparation_administrators(registry)
    async with registry.begin() as db:
        # Another user has activation. A duplicate view code and another tenant
        # with the full set cannot complete this user's proof.
        await db.execute(
            insert(User).values(
                tenant_id=0,
                user_id=101,
                user_name="other",
                status="1",
                hashed_password="no-login",
            )
        )
        await db.execute(
            insert(Role).values(
                tenant_id=0,
                role_id=201,
                role_name="operator",
                role_code="OPERATOR",
                status="1",
                data_scope="1",
            )
        )
        await db.execute(
            update(role_menus).where(role_menus.c.menu_id == 30002).values(role_id=201)
        )
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=101, role_id=201)
        )
        await db.execute(
            insert(Menu).values(
                tenant_id=0,
                menu_id=50000,
                menu_name="view twice",
                status="1",
                permission="system:role:field-policy-view",
            )
        )
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=20000, menu_id=50000)
        )
    await denied(registry)
    async with registry.begin() as db:
        await db.execute(
            insert(user_roles).values(tenant_id=0, user_id=10000, role_id=201)
        )
        # Visibility does not revoke explicit button codes.
        await db.execute(update(Menu).where(Menu.menu_id == 30002).values(status="2"))
    await require_preparation_administrators(registry)
    async with registry.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 201).values(status="2"))
    await denied(registry)
    async with registry.begin() as db:
        await db.execute(update(Role).where(Role.role_id == 201).values(status="1"))
        await db.execute(update(User).where(User.user_id == 10000).values(status="2"))
    await denied(registry)
    async with registry.begin() as db:
        await db.execute(update(User).where(User.user_id == 10000).values(status="1"))
        await db.execute(
            update(Role).where(Role.role_id == 20000).values(role_code="MANAGER")
        )
    await denied(registry)


async def test_preflight_includes_tenant_1024_but_refuses_overflow(registry):
    # Every tenant, even the one past the admission cap, has a valid account.
    await populate(registry, 1025)
    await denied(registry)
    async with registry.begin() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == 1024)
            .values(
                status="2",
                lifecycle_state="prepared",
                bootstrap_version=0,
                bootstrap_key_hash=None,
                bootstrap_fingerprint=None,
            )
        )
    await require_preparation_administrators(registry)
    async with registry.begin() as db:
        await db.execute(delete(role_menus).where(role_menus.c.tenant_id == 1023))
    await denied(registry)


async def test_empty_registry_never_opens_preparation(registry):
    await denied(registry)


async def test_real_lock_timeout_never_counts_as_success(registry):
    await populate(registry, 2)
    async with registry.begin() as blocker:
        await blocker.execute(text("LOCK TABLE sys_menu IN ACCESS EXCLUSIVE MODE"))
        with pytest.raises(DBAPIError) as cancelled:
            await require_preparation_administrators(registry)
        assert cancelled.value.orig.sqlstate == "57014"
    await require_preparation_administrators(registry)

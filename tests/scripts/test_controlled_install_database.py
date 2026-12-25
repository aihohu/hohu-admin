"""Real migration and seed on fenced connections, never a mocked database."""

import asyncio
import io
import json
import os
from uuid import uuid4

import openpyxl
import pytest
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from alembic import command
from app.core import file_storage
from app.core.authorization_plan import TenantLock
from app.core.exceptions import BusinessException
from app.core.security import get_password_hash
from app.core.tenant import TenantContext
from app.db import authorization_http, session
from app.db.authorization_runtime import AuthorizationRuntime
from app.db.base import role_menus, user_roles
from app.db.request_session import RequestSession
from app.main import app
from app.modules.ai.service.delivery_source_guard import require_tool_sources
from app.modules.system.models.menu import Menu
from app.modules.system.models.tenant import Tenant
from app.modules.system.models.user import User
from app.modules.system.service.authorization_read_budget import (
    bounded_authorization_reads,
)
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions as transactions,
)
from app.modules.system.service.user_ai_fields import user_ai_fields
from scripts.init_db import build_init_roles
from tests.scripts.console_install_client import (
    check_initial_business,
    complete_install,
    restrict_initial_creation,
)
from tests.scripts.test_authorization_maintenance_database import (
    deployment_database as deployment_database,
)
from tests.scripts.test_policy_preparation_assets import bundle
from tools.ops import controlled_install as install


def options(tmp_path, role, monkeypatch, admin, *, bootstrap):
    value = {
        "manifest": {
            "deployment_id": "install-test",
            "build_sha": "a" * 40,
            "mode": "direct",
            "surfaces": ["api", "scheduler"],
        },
        "application_roles": [role],
    }
    if bootstrap:
        value["bootstrap"] = True
    else:
        value["processes"] = {
            "mode": "direct",
            "identities": [{"pid": 987654321, "birth": "windows:123"}],
        }
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(install.ops.settings, "RELEASE_BUILD_SHA", "a" * 40)
    monkeypatch.setenv(
        "AUTHORIZATION_MAINTENANCE_DATABASE_URL",
        admin.url.render_as_string(hide_password=False),
    )
    monkeypatch.setenv("AUTHORIZATION_MAINTENANCE_PASSWORD", "Install-Test-123!")
    args = ["prepare", "--inventory", str(path), "--control-dir", str(tmp_path)]
    directory = os.getenv("HOHU_INSTALL_WEB_DIST")
    commit = os.getenv("HOHU_INSTALL_WEB_SHA")
    if directory is None and commit is None:
        bundle(tmp_path)
        directory, commit = str(tmp_path), "b" * 40
    if not directory or not commit:
        raise ValueError("Supply both the Web distribution directory and source SHA")
    args += ["--policy-web-directory", directory, "--policy-web-commit", commit]
    if bootstrap:
        args.append("--bootstrap")
    return install.arguments(args)


def test_first_install_uses_selected_web_for_maintenance(tmp_path, monkeypatch):
    web = tmp_path / "dist"
    web.mkdir()
    monkeypatch.setenv("HOHU_INSTALL_WEB_DIST", str(web))
    monkeypatch.setenv("HOHU_INSTALL_WEB_SHA", "c" * 40)
    args = options(tmp_path, "writer", monkeypatch, session.engine, bootstrap=True)
    assert args.policy_web_directory == web
    assert args.policy_web_commit == "c" * 40
    assert not (tmp_path / "policy-preparation.json").exists()


async def assert_closed(admin, writer, tmp_path):
    assert (tmp_path / "stop.json").exists()
    for engine in (admin, writer):
        with pytest.raises(Exception) as error:
            async with engine.connect():
                pytest.fail("new login admitted during controlled installation")
        assert getattr(error.value, "sqlstate", None) == "55000"


async def initialize_governed_old_schema(writer):
    def old_schema(connection):
        config = Config()
        config.set_main_option("script_location", str(install.ROOT / "alembic"))
        config.set_main_option("sqlalchemy.url", "postgresql+asyncpg://unused/unused")
        config.attributes["connection"] = connection
        command.upgrade(config, "d01010100101")

    async with writer.begin() as db:
        await db.run_sync(old_schema)
        await db.execute(
            text("CREATE TABLE retained_business (id integer PRIMARY KEY)")
        )
        await db.execute(text("INSERT INTO retained_business VALUES (42)"))
    # A governed 0.1.6 schema already has an explicitly appointed administrator.
    async with async_sessionmaker(writer).begin() as db:
        admin_role, ordinary_role = build_init_roles()
        actor = User(
            tenant_id=0,
            user_name="admin",
            hashed_password=get_password_hash("Install-Test-123!"),
            status="1",
        )
        db.add_all([admin_role, ordinary_role, actor])
        await db.flush()
        await db.execute(
            insert(user_roles).values(
                tenant_id=0, user_id=actor.user_id, role_id=admin_role.role_id
            )
        )
        # The 0.1.6 management API permits a non-routable parent for explicit buttons.
        group = Menu(
            tenant_id=0,
            menu_name="Field permissions",
            menu_type="M",
            status="1",
            hide_in_menu=True,
        )
        db.add(group)
        await db.flush()
        for suffix in ("view", "edit", "activate"):
            menu = Menu(
                tenant_id=0,
                parent_id=group.menu_id,
                menu_name=suffix,
                menu_type="F",
                status="1",
                permission="system:role:field-policy-" + suffix,
            )
            db.add(menu)
            await db.flush()
            await db.execute(
                insert(role_menus).values(
                    tenant_id=0, role_id=admin_role.role_id, menu_id=menu.menu_id
                )
            )


async def assert_initial_management(client):
    """Prove the ordinary console works without hidden policy bindings."""

    async def request(method, path, **kwargs):
        response = await client.request(method, "/system/" + path, **kwargs)
        assert response.status_code == 200, (path, response.text)
        return response.json()["data"]

    listings = {
        path: await client.get("/system/" + path)
        for path in ("role/list", "role/all", "menu/list")
    }
    assert {k: v.status_code for k, v in listings.items()} == dict.fromkeys(
        listings, 200
    )
    assert any(
        r["roleCode"] == "R_SUPER"
        for r in listings["role/list"].json()["data"]["records"]
    )
    assert listings["role/all"].json()["data"][0]["roleName"]
    assert listings["menu/list"].json()["data"]["records"][0]["menuName"]
    for surface in ("menu", "role"):
        form = await request(
            "GET", surface + "/form-context", params={"mode": "create"}
        )
        assert form["fieldPolicy"]["canCreate"]
    await request(
        "POST",
        "role/add",
        json={
            "roleName": "Operator",
            "roleCode": "INSTALL_OP",
            "status": "1",
            "dataScope": "5",
        },
    )
    roles = await request("GET", "role/list", params={"roleCode": "INSTALL_OP"})
    assert [r["roleName"] for r in roles["records"]] == ["Operator"]
    rid = roles["records"][0]["roleId"]
    assert await request("GET", "role/menus/" + rid) == []
    form = await request(
        "GET", "role/form-context", params={"mode": "update", "recordId": rid}
    )
    assert form["record"]["roleName"] == "Operator"
    assert "role_name" in form["fieldPolicy"]["update"]
    await request("PUT", "role/" + rid, json={"roleName": "Updated"})
    updated = await request("GET", "role/list", params={"roleName": "Updated"})
    assert [r["roleId"] for r in updated["records"]] == [rid]
    await request("DELETE", "role/" + rid)
    menu = {"menuName": "InstallProbe", "menuType": "C", "status": "1"}
    await request("POST", "menu/add", json=menu)
    result = await request("GET", "menu/all")
    (entry,) = [r for r in result if r["menuName"] == "InstallProbe"]
    mid = entry["menuId"]
    form = await request(
        "GET", "menu/form-context", params={"mode": "update", "recordId": mid}
    )
    assert form["record"]["menuName"] == "InstallProbe"
    assert "menu_name" in form["fieldPolicy"]["update"]
    await request("PUT", "menu/" + mid, json=menu | {"menuName": "UpdatedProbe"})
    result = await request("GET", "menu/all")
    assert [r["menuName"] for r in result if r["menuId"] == mid] == ["UpdatedProbe"]
    await request("DELETE", "menu/" + mid)

    await request(
        "POST",
        "dict-type/add",
        json={"dictName": "Install type", "dictType": "install_type", "status": "1"},
    )
    await request(
        "POST",
        "dict-data/add",
        json={
            "dictType": "install_type",
            "dictLabel": "Blue",
            "dictValue": "blue",
            "dictSort": 1,
            "isDefault": "N",
            "status": "1",
        },
    )
    options = await request("GET", "dict-data/type/install_type")
    assert [(o["dictLabel"], o["dictValue"]) for o in options] == [("Blue", "blue")]
    brand = await request("GET", "setting/brand")
    assert "site_name" in brand["fieldPolicy"]["read"]
    assert "site_name" in brand["fieldPolicy"]["update"]
    form = await request("GET", "config/form", params={"mode": "create"})
    await request(
        "POST",
        "config/add",
        json={
            "configName": "Probe",
            "configKey": "http.probe",
            "configValue": "example",
            "configGroup": "custom",
            "status": "1",
            "formReceipt": form["formReceipt"],
        },
    )
    configs = await request("GET", "config/list", params={"configKey": "http.probe"})
    assert configs["records"][0]["configValue"] == "example"
    logins = await request("GET", "login-log/list")
    assert logins["records"][0]["status"]

    exported = await client.post(
        "/system/user/export",
        json={"userName": "admin", "reason": "Initial install smoke test"},
    )
    assert exported.status_code == 200
    workbook = openpyxl.load_workbook(io.BytesIO(exported.content), data_only=True)
    header, row = workbook.active.values
    workbook.close()
    assert len(header) == 5 and "admin" in row
    tasks = await request("GET", "user/export")
    task = tasks["records"][0]
    assert task["rowCount"] == 1
    download = await client.get("/system/user/export/" + task["exportId"] + "/download")
    assert download.status_code == 200 and download.content == exported.content
    await assert_initial_user_creation(client)


async def check_ai_create(tenant_id, **extra):
    runtime = AuthorizationRuntime(authorization_http.engine)
    async with (
        runtime.sessions() as db,
        transactions.scope(db, tenants=(TenantLock(tenant_id),)) as tx,
    ):
        actor, version, code, revision = (
            await db.execute(
                select(
                    User.user_id,
                    User.auth_version,
                    Tenant.tenant_code,
                    Tenant.row_version,
                )
                .join(Tenant, Tenant.tenant_id == User.tenant_id)
                .where(User.tenant_id == tenant_id, User.user_name == "admin")
            )
        ).one()
        request = {
            "tenant": TenantContext(tenant_id, code, actor, revision, "access_token"),
            "version": version,
            "tool": "user.create",
            "args": {"user_name": "aimember", "role_assignment": "DEFAULT", **extra},
            "preflight": True,
        }
        context = await user_ai_fields.before(db, tx, **request)
        with bounded_authorization_reads(db):
            await require_tool_sources(db, tx, user_context=context, **request)


async def assert_initial_user_creation(client):
    form = await client.post("/system/user/write-form", json={})
    assert form.status_code == 200
    permissions = form.json()["data"]
    assert permissions["canSubmit"], permissions
    assert "password" in permissions["fields"]
    roles = (await client.get("/system/role/list")).json()["data"]["records"]
    ordinary = next(r for r in roles if r["roleCode"] == "R_USER")
    for name, extra in (
        ("firstlocal", {}),
        ("firstmember", {"roleIds": [ordinary["roleId"]]}),
    ):
        created = await client.post(
            "/system/user/add",
            json={
                "userName": name,
                "nickname": name,
                "password": "New-Account-123!",
                "status": "1",
                **extra,
            },
        )
        assert created.status_code == 200, created.json().get("errorCode")
        listing = await client.get("/system/user/list", params={"userName": name})
        (record,) = listing.json()["data"]["records"]
        assert record["userName"] == name
        assert "password" not in record and "hashedPassword" not in record
        assert "New-Account-123!" not in listing.text + created.text


async def assert_hosted_tenant_access(client, monkeypatch):
    departments = (await client.get("/system/dept/tree")).json()["data"]
    foreign_id = next(d["deptId"] for d in departments if d["deptName"] == "Pilot")
    monkeypatch.setattr(install.ops.settings, "TENANT_MODE", "hosted")
    monkeypatch.setattr(install.ops.settings, "TENANT_HOSTED_LOGIN_ENABLED", True)

    async def platform(path, payload=None):
        response = await client.post(
            "/platform/" + path,
            json=payload,
            headers={
                "X-Platform-Reason": "Verify hosted tenant installation",
                "X-Platform-Ticket": "INSTALL-TEST",
                "X-Correlation-ID": str(uuid4()),
                "Idempotency-Key": str(uuid4()),
            },
        )
        assert response.status_code == 200, (path, response.json().get("errorCode"))
        return response.json()["data"]

    tenant = await platform(
        "tenants", {"tenantCode": "install-lab", "tenantName": "Install lab"}
    )
    provider = await platform(
        "ai/providers",
        {
            "providerCode": "openai",
            "name": "Local test",
            "apiKey": "test-only-unusable",
        },
    )
    model = await platform(
        "ai/providers/" + provider["providerId"] + "/models",
        {"name": "local-install-test", "capabilities": ["text"]},
    )
    prefix = "tenants/" + tenant["tenantId"]
    password = "New-Tenant-123!"
    await platform(
        prefix + "/bootstrap",
        {"defaultModelId": model["modelId"], "adminPassword": password},
    )
    assert (await platform(prefix + "/activate"))["enabled"]
    source = (
        await client.get("/system/user/list", params={"userName": "admin"})
    ).json()
    (original,) = source["data"]["records"]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as other:
        login = await other.post(
            "/auth/login",
            json={
                "tenantCode": "install-lab",
                "userName": "admin",
                "password": password,
            },
        )
        assert login.status_code == 200
        other.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
        for path in ("/auth/getUserInfo", "/auth/getUserRoutes", "/system/user/list"):
            response = await other.get(path)
            assert response.status_code == 200, (path, response.json().get("errorCode"))
        (admin,) = response.json()["data"]["records"]
        assert admin["userName"] == "admin" and admin["userId"] != original["userId"]
        assert (await other.get("/platform/tenants")).status_code == 403
        # Same role code in another tenant must not accept the first tenant's department.
        form = {
            "userName": "deptmember",
            "password": "New-Account-123!",
            "status": "1",
            "deptIds": [{"deptId": foreign_id, "isPrimary": True}],
        }
        rejected = await other.post("/system/user/add", json=form)
        assert (rejected.status_code, rejected.json().get("errorCode")) == (
            400,
            "USER_DEPT_NOT_AVAILABLE",
        )
        with pytest.raises(BusinessException) as cross_tenant:
            await check_ai_create(
                int(tenant["tenantId"]), primary_dept_id=int(foreign_id)
            )
        assert cross_tenant.value.error_code == "FIELD_READ_DENIED"
        assert (await other.get("/system/user/list")).json()["data"]["total"] == 1
        created = await other.post(
            "/system/dept/add", json={"deptName": "Pilot", "status": "1"}
        )
        assert created.status_code == 200
        local = (await other.get("/system/dept/tree")).json()["data"]
        local_id = next(d["deptId"] for d in local if d["deptName"] == "Pilot")
        assert local_id != foreign_id
        tenant_id = int(tenant["tenantId"])
        await check_ai_create(tenant_id, primary_dept_id=int(local_id))
        form["deptIds"][0]["deptId"] = local_id
        assert (await other.post("/system/user/add", json=form)).status_code == 200
        # Reuse both usernames. The source tenant revoked password creation above.
        await assert_initial_user_creation(other)
        with pytest.raises(BusinessException) as sensitive:
            await check_ai_create(tenant_id, user_phone="13800000000")
        assert sensitive.value.error_code == "FIELD_WRITE_DENIED"
        await restrict_initial_creation(other, "password")
        with pytest.raises(BusinessException) as revoked:
            await check_ai_create(tenant_id)
        assert revoked.value.error_code == "FIELD_WRITE_DENIED"
    assert not (await client.post("/system/user/write-form", json={})).json()["data"][
        "canSubmit"
    ]


@pytest.mark.parametrize("bootstrap", [True, False])
async def test_install_and_explicit_resume_preserve_data_and_application_access(
    deployment_database, tmp_path, monkeypatch, bootstrap, request
):
    admin, writer, role, _ = deployment_database
    if not bootstrap:
        await initialize_governed_old_schema(writer)
    monkeypatch.setattr(
        file_storage,
        "_file_storage",
        file_storage.LocalFileStorage(tmp_path / "exports"),
    )
    args = options(tmp_path, role, monkeypatch, admin, bootstrap=bootstrap)
    result = await complete_install(args, monkeypatch)
    assert result["state"] == "prepared-admission-closed"
    await assert_closed(admin, writer, tmp_path)
    args.command = "resume"
    with pytest.raises(BusinessException):
        await install.run(args)
    await assert_closed(admin, writer, tmp_path)
    # Exercise actual permit expiry, rather than editing the protected timestamp.
    await asyncio.sleep(31)
    assert (await install.run(args))["processes_restarted"] is False
    monkeypatch.setattr(authorization_http, "engine", writer)
    monkeypatch.setattr(
        session,
        "AsyncSessionLocal",
        async_sessionmaker(
            writer, class_=RequestSession, expire_on_commit=False, autoflush=False
        ),
    )
    async with Redis.from_url(
        install.ops.settings.REDIS_URL, decode_responses=True
    ) as redis:
        monkeypatch.setattr("app.modules.auth.service.redis_client", redis)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            login = await client.post(
                "/auth/login",
                json={"userName": "admin", "password": "Install-Test-123!"},
            )
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = "Bearer " + login.json()["data"]["token"]
            if bootstrap:
                await assert_initial_management(client)
                await check_initial_business(writer, tmp_path)
                request.node.user_properties.append(
                    (
                        "install_web_commit",
                        os.getenv("HOHU_INSTALL_WEB_SHA", "api-only"),
                    )
                )
            else:
                denied = await client.get("/system/role/list")
                assert (denied.status_code, denied.json()["errorCode"]) == (
                    403,
                    "FIELD_POLICY_DENIED",
                )
            for path in (
                "/auth/getUserInfo",
                "/auth/getUserRoutes",
                "/system/field-policy/catalog",
                "/system/field-policy/roles",
            ):
                response = await client.get(path)
                assert response.status_code == 200, (path, response.text)
            roles = response.json()["data"]["records"]
            assert roles and all(set(row) == {"roleId"} for row in roles)
            target = (
                "/system/field-policy/roles/"
                + roles[0]["roleId"]
                + "/objects/system.user"
            )
            document = await client.get(target)
            assert document.status_code == 200
            if bootstrap:
                title = document.json()["data"]["role"]
                assert title["roleName"] and title["roleCode"] and title["dataScope"]
                with monkeypatch.context() as hosted:
                    await assert_hosted_tenant_access(client, hosted)
    async with writer.connect() as db:
        assert (
            await db.scalar(text("SELECT version_num FROM alembic_version"))
            == install.REVISION
        )
        assert await db.scalar(text("SELECT count(*) FROM sys_user")) >= 1
        assert (
            await db.scalar(
                text("SELECT mode FROM sys_user_field_policy_state WHERE tenant_id=0")
            )
            == "enforcing"
        )
        owner = await db.scalar(
            text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='sys_user_field_policy_state'::regclass"
            )
        )
        assert owner == role
        if not bootstrap:
            assert await db.scalar(text("SELECT id FROM retained_business")) == 42
    with pytest.raises(BusinessException):
        await install.run(args)
    if not bootstrap:
        repeated = tmp_path / "repeat"
        repeated.mkdir()
        args = options(repeated, role, monkeypatch, admin, bootstrap=False)
        assert (await complete_install(args, monkeypatch))[
            "state"
        ] == "prepared-admission-closed"
        await assert_closed(admin, writer, repeated)


@pytest.mark.parametrize(
    "failure",
    ["migration", "seed", "occupied", "unknown-revision", "inflight", "missing-admin"],
)
async def test_real_failures_keep_database_closed_without_success_receipt(
    deployment_database, tmp_path, monkeypatch, failure
):
    admin, writer, role, _ = deployment_database
    bootstrap = failure not in {"unknown-revision", "missing-admin"}
    if failure == "missing-admin":
        await initialize_governed_old_schema(writer)
        async with writer.begin() as db:
            await db.execute(
                Menu.__table__.update()
                .where(
                    Menu.tenant_id == 0,
                    Menu.permission == "system:role:field-policy-activate",
                )
                .values(permission=None)
            )
    elif failure == "occupied":
        async with writer.begin() as db:
            await db.execute(text("CREATE TABLE retained (id integer)"))
    elif failure == "unknown-revision":
        async with writer.begin() as db:
            await db.execute(
                text("CREATE TABLE alembic_version (version_num varchar(32))")
            )
            await db.execute(text("INSERT INTO alembic_version VALUES ('unknown')"))
    elif failure == "migration":

        def broken(connection):
            connection.execute(text("CREATE TABLE should_rollback (id integer)"))
            raise RuntimeError("migration failure")

        monkeypatch.setattr(install, "_alembic", broken)
    elif failure == "seed":

        async def broken_seed(*_args, **_kwargs):
            raise RuntimeError("seed failure")

        monkeypatch.setattr(install.ops.AuthorizationRuntime, "seed", broken_seed)
    inflight = None
    if failure == "inflight":
        inflight = await writer.connect()
        await inflight.execute(text("SELECT 1"))
    try:
        args = options(tmp_path, role, monkeypatch, admin, bootstrap=bootstrap)
        with pytest.raises((BusinessException, RuntimeError)) as rejected:
            await install.run(args)
        if failure == "missing-admin":
            assert rejected.value.error_code == "FIELD_POLICY_ADMIN_PREFLIGHT_REQUIRED"
            assert not (tmp_path / "policy-prepare.json").exists()
        assert not (tmp_path / "install.json").exists()
        await assert_closed(admin, writer, tmp_path)
        assert (
            json.loads((tmp_path / "stop.json").read_text())["policy_prepare_required"]
            is True
        )
        args.command = "resume"
        with pytest.raises(BusinessException):
            await install.run(args)
    finally:
        if inflight is not None:
            await inflight.close()

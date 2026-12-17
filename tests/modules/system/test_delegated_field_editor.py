"""Single-role saves from the regular HTTP router, using real owner transactions."""

from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, insert, select, update

from app.core.authorization_plan import TenantLock
from app.core.exceptions import BusinessException, setup_exception_handlers
from app.db.authorization_field_management_owner import FieldManagementOwner
from app.db.base import role_menus
from app.modules.system.api.field_management import create_management_router
from app.modules.system.models.field_policy import FieldPolicyBinding, FieldPolicyHead
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.service.authorization_transaction_service import (
    authorization_transactions,
)
from app.modules.system.service.generic_field_policy_service import (
    generic_field_policy_service,
)
from app.modules.system.service.role_management_service import role_management_service
from tests.modules.system.test_authorization_system_candidate import TENANT
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_generic_policy_persistence import run
from tests.modules.system.test_generic_policy_transitions import command
from tests.modules.system.test_ordinary_field_active import activate

DEMO = "system.data_scope_demo"
TARGET = 601
EDIT = "system:role:field-policy-edit"
VIEW = "system:role:field-policy-view"


def management_client(sessions):
    factory, _, catalog = sessions

    # Supply the authenticated test identity and the fixture database at the
    # transport boundary. The owner reloads the actor and authorizes every call.
    async def execute(**request):
        async with factory() as db:
            return await FieldManagementOwner().execute(
                db, tenant=TENANT, actor_user_version=1, catalog=catalog, **request
            )

    app = FastAPI()
    setup_exception_handlers(app)
    app.include_router(create_management_router(lambda: execute))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def current_grants(sessions, role_id, object_id):
    factory, _, catalog = sessions
    async with factory() as db:
        async with authorization_transactions.scope(db, tenants=(TenantLock(0),)) as tx:
            return await generic_field_policy_service.load_active(
                db,
                tx,
                tenant_id=0,
                catalog=catalog,
                object_id=object_id,
                role_ids=(str(role_id),),
            )


async def preview_and_save(client, path, policy):
    response = await client.get(path)
    assert response.status_code == 200, response.text
    doc = response.json()["data"]
    payload = {
        "catalogDigest": doc["catalogDigest"],
        "expectedVersion": doc["headVersion"],
        "expectedBindingVersion": doc["bindingVersion"],
        "rules": [],
        "listPolicy": policy,
    }
    preview = await client.post(f"{path}/preview", json=payload)
    assert preview.status_code == 200, preview.text
    saved = await client.post(
        f"{path}/revisions",
        json=payload
        | {
            "previewDigest": preview.json()["data"]["previewDigest"],
            "reason": "role field review",
            "requestId": str(uuid4()),
        },
    )
    assert saved.status_code == 200, saved.text
    reopened = await client.get(path)
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["data"]["listPolicy"] == policy


@pytest.fixture
async def editor(system_sessions, monkeypatch):
    sessions = await activate(system_sessions, monkeypatch)
    _, plain, _ = sessions
    async with plain() as db, db.begin():
        await db.execute(
            update(Role)
            .where(Role.role_id == 201)
            .values(role_code="FIELD_EDITOR", data_scope="5")
        )
        await db.execute(delete(role_menus).where(role_menus.c.role_id == 201))
        for role_id, scope in ((TARGET, "5"), (602, "1")):
            await db.execute(
                insert(Role).values(
                    role_id=role_id,
                    tenant_id=0,
                    role_name=f"target-{role_id}",
                    role_code=f"TARGET_{role_id}",
                    data_scope=scope,
                    status="1",
                )
            )
        for mid, code in ((801, EDIT), (802, "system:data-scope-demo:list")):
            await db.execute(
                insert(Menu).values(
                    menu_id=mid,
                    tenant_id=0,
                    menu_name=code,
                    permission=code,
                    status="1",
                    menu_type="F",
                )
            )
        for role_id, mid in ((201, 801), (201, 802), (TARGET, 802)):
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=role_id, menu_id=mid)
            )
    return sessions


async def test_edit_only_operator_saves_single_manageable_role(editor):
    policy = {
        "mode": "allow_selected",
        "read": ["title"],
        "query": [],
        "create": [],
        "update": [],
    }
    previous = await current_grants(editor, 201, DEMO)
    assert previous
    async with editor[1]() as db:
        role = await role_management_service.authorize_role_projection(
            db, actor_user_id=101, role_id=TARGET, tenant=TENANT
        )
        assert role.role_id == TARGET
        head = await db.get(FieldPolicyHead, 0)
        binding = await db.get(FieldPolicyBinding, (0, 201, DEMO))
        other_draft = command(
            "publish",
            head.head_version,
            role_id=201,
            object_id=DEMO,
            binding_version=binding.binding_version,
            rules=[],
        )
    await run(editor, other_draft)
    async with editor[1]() as db:
        head = await db.get(FieldPolicyHead, 0)
        pending = command(
            "publish",
            head.head_version,
            role_id=TARGET,
            object_id=DEMO,
            binding_version=0,
            rules={
                "list_policy": {"mode": "allow_selected", "read": [], "query": []},
                "rules": [],
            },
        )
    await run(editor, pending)
    async with management_client(editor) as client:
        opened = await client.get(f"/roles/{TARGET}/objects/{DEMO}")
        assert opened.json()["data"]["listPolicy"]["mode"] == "restrict_selected"
        await preview_and_save(client, f"/roles/{TARGET}/objects/{DEMO}", policy)
    target = await current_grants(editor, TARGET, DEMO)
    assert {
        g.ref.field_id
        for g in target
        if g.access.operation == "read" and g.effect == "allow"
    } == {"title"}
    assert await current_grants(editor, 201, DEMO) == previous


async def test_view_only_operator_can_browse_managed_role(editor):
    async with editor[1]() as db, db.begin():
        await db.execute(
            update(Menu).where(Menu.menu_id == 801).values(permission=VIEW)
        )
    async with management_client(editor) as client:
        read = await client.get(f"/roles/{TARGET}/objects/{DEMO}")
    assert read.status_code == 200, read.text
    assert read.json()["data"]["capabilities"]["edit"] is False


async def test_editor_title_follows_current_role_query_permission(editor):
    path = f"/roles/{TARGET}/objects/{DEMO}"
    async with management_client(editor) as client:

        async def title():
            response = await client.get(path)
            assert response.status_code == 200, response.text
            return response.json()["data"]["role"]

        assert await title() == {"roleId": str(TARGET)}
        async with editor[1].begin() as db:
            await db.execute(
                insert(Menu).values(
                    tenant_id=0,
                    menu_id=806,
                    menu_name="List roles",
                    permission="system:role:list",
                    status="1",
                    menu_type="F",
                )
            )
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=201, menu_id=806)
            )
        current = await title()
        assert current["roleName"] == f"target-{TARGET}"
        assert current["roleCode"] == f"TARGET_{TARGET}"
        assert str(current["dataScope"]) == "5"
        forbidden = await client.get(f"/roles/602/objects/{DEMO}")
        assert forbidden.status_code == 403
        async with editor[1].begin() as db:
            await db.execute(
                delete(role_menus).where(
                    role_menus.c.tenant_id == 0,
                    role_menus.c.role_id == 201,
                    role_menus.c.menu_id == 806,
                )
            )
        assert await title() == {"roleId": str(TARGET)}


async def test_editor_role_directory_excludes_self_out_of_scope_and_other_tenant(
    editor,
):
    async with management_client(editor) as client:
        page = await client.get("/roles", params={"limit": 1})
    assert page.status_code == 200, page.text
    assert page.json()["data"]["records"] == [{"roleId": str(TARGET)}]
    assert page.json()["data"]["nextCursor"] is None


async def test_edit_only_operator_can_preview_without_writing(editor):
    _, plain, catalog = editor
    async with plain() as db:
        head = await db.get(FieldPolicyHead, 0)
        before = (head.head_version, head.active_manifest_id)
    async with management_client(editor) as client:
        response = await client.post(
            f"/roles/{TARGET}/objects/{DEMO}/preview",
            json={
                "expectedVersion": str(before[0]),
                "expectedBindingVersion": "0",
                "catalogDigest": catalog.digest,
                "rules": [],
                "listPolicy": {
                    "mode": "allow_selected",
                    "read": ["title"],
                    "query": [],
                },
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["previewDigest"]
    async with plain() as db:
        head = await db.get(FieldPolicyHead, 0)
        assert (head.head_version, head.active_manifest_id) == before


@pytest.mark.parametrize(
    "role_id,permission",
    [(TARGET, VIEW), (602, EDIT), (202, EDIT)],
    ids=["view-only", "outside-data-scope", "other-tenant"],
)
async def test_denied_write_preserves_active_version(editor, role_id, permission):
    _, plain, catalog = editor
    async with plain() as db, db.begin():
        await db.execute(
            update(Menu).where(Menu.menu_id == 801).values(permission=permission)
        )
        head = await db.get(FieldPolicyHead, 0)
        before = (head.head_version, head.active_manifest_id)
    path = f"/roles/{role_id}/objects/{DEMO}"
    async with management_client(editor) as client:
        payload = {
            "expectedVersion": str(before[0]),
            "expectedBindingVersion": "0",
            "catalogDigest": catalog.digest,
            "rules": [],
        }
        saved = await client.post(
            f"{path}/revisions",
            json=payload
            | {
                "previewDigest": "a" * 64,
                "reason": "verify authorization",
                "requestId": str(uuid4()),
            },
        )
        assert saved.status_code == 403, saved.text
    async with plain() as db:
        assert (
            await db.execute(
                select(
                    FieldPolicyHead.head_version, FieldPolicyHead.active_manifest_id
                ).where(FieldPolicyHead.tenant_id == 0)
            )
        ).one() == before


async def test_matrix_target_role_function_grants(editor):
    async with management_client(editor) as client:
        path = f"/roles/{TARGET}/objects"
        demo = (await client.get(f"{path}/{DEMO}")).json()["data"]
        assert demo["actionGrants"] == {
            "read": True,
            "query": True,
            "create": False,
            "update": False,
        }
        async with editor[1].begin() as db:
            for mid, code in (
                (885, "system:user:import"),
                (886, "system:dept:list"),
                (887, "system:user:role-auth"),
            ):
                await db.execute(
                    insert(Menu).values(
                        tenant_id=0,
                        menu_id=mid,
                        menu_name=code,
                        permission=code,
                        menu_type="F",
                        status="1",
                    )
                )
                # The operator can manage these menus. Only the target's grants
                # change between reads of the field document.
                await db.execute(
                    insert(role_menus).values(tenant_id=0, role_id=201, menu_id=mid)
                )
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=TARGET, menu_id=885)
            )

        async def document():
            response = await client.get(f"{path}/system.user")
            assert response.status_code == 200, response.text
            return response.json()["data"]

        assert (await document())["actionGrants"]["importCreate"] is False
        async with editor[1].begin() as db:
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=TARGET, menu_id=886)
            )
        current = await document()
        groups = current["menuRequirements"]["importCreate"]
        assert len(groups) == 2
        assert sorted(sorted(set(group) & {"885", "886"}) for group in groups) == [
            ["885"],
            ["886"],
        ]
        assert any({"886", "1005"} <= set(group) for group in groups)
        assert "887" in current["fieldMenuRequirements"]["importRelations"]["roles"]
        assert current["maskedFields"] == {
            "read": ["user_email", "user_phone"],
            "export": ["user_email", "user_phone"],
        }
        assert current["actionGrants"]["importRelations"] is True
        assert current["unavailableFields"]["importRelations"] == ["roles"]
        assert "roles" not in current["listFields"]["update"]
        async with editor[1].begin() as db:
            await db.execute(
                insert(role_menus).values(tenant_id=0, role_id=TARGET, menu_id=887)
            )
        assert not (await document())["unavailableFields"].get("importRelations")


async def unified_request(client):
    changes = []
    for oid, name in ((DEMO, "title"), ("system.user", "nickname")):
        path = f"/roles/{TARGET}/objects/{oid}"
        doc = (await client.get(path)).json()["data"]
        payload = {
            "expectedVersion": doc["headVersion"],
            "expectedBindingVersion": doc["bindingVersion"],
            "catalogDigest": doc["catalogDigest"],
            "rules": doc["rules"],
            "listPolicy": {**doc["listPolicy"], "read": [name]},
        }
        preview = await client.post(path + "/preview", json=payload)
        assert preview.status_code == 200, preview.text
        changes.append(
            dict(
                payload,
                objectId=oid,
                previewDigest=preview.json()["data"]["previewDigest"],
            )
        )
    return {
        "requestId": str(uuid4()),
        "reason": "role permissions",
        "expectedEpoch": doc["epoch"],
        "changes": changes,
        "menu": {"before": ["802"], "after": ["802", "804"]},
    }


async def unified_menus(editor):
    async with editor[1].begin() as db:
        return sorted(
            await db.scalars(
                select(role_menus.c.menu_id).where(
                    role_menus.c.tenant_id == 0, role_menus.c.role_id == TARGET
                )
            )
        )


async def test_unified_role_permissions(editor, monkeypatch):
    async with management_client(editor) as client:
        path = f"/roles/{TARGET}/permissions"
        body = await unified_request(client)
        denied = await client.post(path, json=body)
        assert denied.status_code == 403, denied.text
        assert await unified_menus(editor) == [802]
        async with editor[1].begin() as db:
            for mid, code in (
                (803, "system:role:menu-auth"),
                (804, "system:user:list"),
            ):
                await db.execute(
                    insert(Menu).values(
                        tenant_id=0,
                        menu_id=mid,
                        menu_type="F",
                        menu_name=code,
                        permission=code,
                        status="1",
                    )
                )
                await db.execute(
                    insert(role_menus).values(tenant_id=0, role_id=201, menu_id=mid)
                )
        body = await unified_request(client)
        duplicate = dict(body, changes=body["changes"] * 2)
        assert (await client.post(path, json=duplicate)).status_code == 422
        stale = await client.post(
            path, json=dict(body, menu={"before": [], "after": ["802", "804"]})
        )
        assert stale.status_code == 409, stale.text
        original = generic_field_policy_service._publish
        seen = []

        async def fail_second(*args, **kwargs):
            if seen:
                db = args[0]
                assert (
                    await db.scalar(
                        select(role_menus.c.menu_id).where(
                            role_menus.c.tenant_id == 0,
                            role_menus.c.role_id == TARGET,
                            role_menus.c.menu_id == 804,
                        )
                    )
                    == 804
                )
                raise BusinessException(
                    409, "rollback", error_code="FIELD_POLICY_VERSION_CONFLICT"
                )
            seen.append(True)
            return await original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(generic_field_policy_service, "_publish", fail_second)
            failed = await client.post(path, json=body)
            assert failed.status_code == 409 and seen, failed.text
        assert await unified_menus(editor) == [802]
        assert (
            body["changes"][0]["expectedVersion"]
            == (await client.get("/catalog")).json()["data"]["headVersion"]
        )
        saved = await client.post(path, json=body)
        assert saved.status_code == 200, saved.text
        assert int(saved.json()["data"]["epoch"]) == int(body["expectedEpoch"]) + 1
        assert await unified_menus(editor) == [802, 804]
        for item in body["changes"]:
            doc = (
                await client.get(f"/roles/{TARGET}/objects/" + item["objectId"])
            ).json()["data"]
            expected = item["listPolicy"]
            if item["objectId"] == "system.user":
                expected = expected | {
                    "sensitive": {"read": ["user_email", "user_phone"]}
                }
            assert doc["listPolicy"] == expected
            assert int(doc["bindingVersion"]) == int(item["expectedBindingVersion"]) + 1
        assert (await client.post(path, json=body)).json()["data"] == saved.json()[
            "data"
        ]
        assert (
            await client.post(path, json=dict(body, requestId=str(uuid4())))
        ).status_code == 409
        conflict = dict(body, menu={"before": ["802"], "after": []})
        assert (await client.post(path, json=conflict)).status_code == 409
        assert await unified_menus(editor) == [802, 804]


async def test_unified_field_only_does_not_need_menu_grant(editor):
    async with management_client(editor) as client:
        body = await unified_request(client)
        del body["menu"]
        saved = await client.post(f"/roles/{TARGET}/permissions", json=body)
        assert saved.status_code == 200, saved.text
        assert await unified_menus(editor) == [802]


async def test_unified_rejects_revocation_stale_proof_and_out_of_scope(editor):
    async with management_client(editor) as client:
        body = await unified_request(client)
        del body["menu"]
        endpoint = f"/roles/{TARGET}/permissions"
        other = await client.post("/roles/602/permissions", json=body)
        assert other.status_code == 403
        changes = [*body["changes"]]
        changes[-1] = dict(changes[-1], previewDigest="invalid")
        stale = await client.post(endpoint, json=dict(body, changes=changes))
        assert stale.status_code == 409, stale.text
        async with editor[1].begin() as db:
            await db.execute(
                update(Menu).where(Menu.menu_id == 801).values(permission=VIEW)
            )
        revoked = await client.post(endpoint, json=body)
        assert revoked.status_code == 403
        assert (await client.get("/catalog")).json()["data"]["headVersion"] == body[
            "changes"
        ][0]["expectedVersion"]

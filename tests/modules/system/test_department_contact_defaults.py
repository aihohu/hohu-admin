"""Department contact defaults through the normal management and business APIs."""

import asyncio
import time
from types import SimpleNamespace

from sqlalchemy import insert, select, update

from app.core.authorization_plan import ResourceKind
from app.core.exceptions import BusinessException
from app.core.security import create_access_token
from app.db.base import role_menus, user_roles
from app.modules.system.field_policy import management_preview
from app.modules.system.field_policy.defaults_review import review_page
from app.modules.system.field_policy.department_defaults import department_grants
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.models.dept import Dept
from app.modules.system.models.field_policy import FieldPolicyAudit
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.models.tenant import Tenant
from app.modules.system.service.authorization_transaction_service import _Transaction
from tests.modules.system.test_relation_field_writes import activate_relations
from tests.modules.system.test_role_user_list_slice import (
    http_system as http_system,
)
from tests.modules.system.test_role_user_list_slice import (
    parameter_http as parameter_http,
)
from tests.modules.system.test_role_user_list_slice import (
    parameters as parameters,
)
from tests.modules.system.test_role_user_list_slice import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_role_user_list_slice import (
    role_editor,
    use_upgraded_tenant,
)
from tests.modules.system.test_role_user_list_slice import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_role_user_list_slice import (
    tenant_id as tenant_id,
)


def test_department_defaults_only_grant_uses_registered_for_department_management():
    catalog = production_catalog()
    allowed = {
        (use.ref, use.access)
        for action in ("dept.list", "dept.create", "dept.update")
        for use in catalog.actions[action].uses
    }
    grants = department_grants(
        catalog,
        1,
        "201",
        True,
        {"system:dept:list", "system:dept:add", "system:dept:edit"},
    )
    assert {(g.ref, g.access) for g in grants} <= allowed


async def setup_department(tid, parameters, parameter_http, monkeypatch, *, missing=()):
    client, plain = parameter_http
    catalog = production_catalog()
    await activate_relations(
        parameters, monkeypatch, tenant_id=tid, catalog=catalog, missing=missing
    )
    role = 7310 + tid
    admin, activate, mutation, _, _, _ = await role_editor(
        client, plain, tid, role, catalog, monkeypatch
    )
    async with plain() as db:
        await db.execute(
            insert(Role).values(
                role_id=role,
                tenant_id=tid,
                role_code="CONTACTS",
                role_name="Contacts",
                status="1",
                data_scope="1",
            )
        )
        for index, code in enumerate(
            (
                "system:dept:list",
                "system:user:list",
                "ai:chat:use",
                "system:dept:add",
                "system:dept:edit",
            )
        ):
            mid = await db.scalar(
                select(Menu.menu_id).where(
                    Menu.tenant_id == tid, Menu.permission == code
                )
            )
            if mid is None:
                mid = 7210 + index + tid * 10
                await db.execute(
                    insert(Menu).values(
                        menu_id=mid,
                        tenant_id=tid,
                        menu_name=code,
                        menu_type="F",
                        permission=code,
                        status="1",
                    )
                )
            await db.execute(
                insert(role_menus).values(tenant_id=tid, role_id=role, menu_id=mid)
            )
        await db.execute(
            insert(user_roles).values(tenant_id=tid, role_id=role, user_id=12000)
        )
        await db.execute(
            insert(Dept).values(
                dept_id=9700 + tid,
                tenant_id=tid,
                dept_name="Contact unit",
                status="1",
                phone="13986429751",
                email="contactprobe@example.test",
            )
        )
        await db.commit()
    token = create_access_token(
        subject="12000", tenant_id=tid, user_version=1, tenant_version=1
    )
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client, admin, activate, mutation, str(role)


async def test_legacy_department_contact_editor(
    tenant_id, parameters, parameter_http, monkeypatch, subtests
):
    client, admin, activate, mutation, _ = await setup_department(
        tenant_id,
        parameters,
        parameter_http,
        monkeypatch,
        missing={("system.dept", "dept_name", "update")},
    )
    path = f"/roles/{201 + tenant_id}/objects/system.dept"
    original = await admin(path)
    assert original["departmentContactDefaults"] and not original.get(
        "departmentDefaults"
    )
    contacts = [r for r in original["rules"] if r["fieldId"] in {"email", "phone"}]
    protected = [r for r in original["rules"] if r["fieldId"] not in {"email", "phone"}]
    assert protected and contacts
    draft = {
        "catalogDigest": original["catalogDigest"],
        "expectedVersion": original["headVersion"],
        "expectedBindingVersion": original["bindingVersion"],
        "rules": contacts,
    }
    full = await admin(path + "/preview", draft | {"rules": original["rules"]})
    assert full["changeCount"] == 0
    for echo in ([], protected[:1]):
        with subtests.test(echoed=len(echo)):
            preview = await admin(path + "/preview", draft | {"rules": contacts + echo})
            assert preview["changeCount"] == 0

    jwt = create_access_token(
        subject=str(2001 + tenant_id),
        tenant_id=tenant_id,
        user_version=1,
        tenant_version=1,
    )
    changed = next(
        r
        for r in protected
        if r["fieldId"] == "dept_name" and r["access"]["operation"] == "read"
    ) | {"effect": "deny"}
    added = changed | {
        "access": {"operation": "update", "purpose": "management.update", "use": ""},
        "effect": "allow",
    }
    for rule in (changed, added):
        for suffix in ("/preview", "/revisions"):
            with subtests.test(access=rule["access"], endpoint=suffix):
                body = draft | {"rules": contacts + [rule]}
                if suffix == "/revisions":
                    body.update(mutation(), previewDigest=full["previewDigest"])
                response = await client.post(
                    "/system/field-policy" + path + suffix,
                    json=body,
                    headers={"Authorization": f"Bearer {jwt}"},
                )
                assert (response.status_code, response.json().get("errorCode")) == (
                    422,
                    "FIELD_POLICY_INVALID",
                )
    assert await admin(path) == original

    removed = next(
        r
        for r in contacts
        if r["fieldId"] == "phone" and r["access"]["operation"] == "read"
    )
    kept = [r for r in contacts if r != removed]
    draft["rules"] = kept
    preview = await admin(path + "/preview", draft)
    with subtests.test(stage="preview contact removal"):
        assert preview["changeCount"] == 1
        assert (
            preview["diff"][0]["before"] == removed
            and preview["diff"][0]["after"] is None
        )
    request = draft | mutation() | {"previewDigest": preview["previewDigest"]}
    receipt = await admin(path + "/revisions", request)
    expected = [r for r in original["rules"] if r != removed]
    with subtests.test(stage="saved revision"):
        assert (await admin(path))["rules"] == expected
    await activate()
    assert (await admin(path))["rules"] == expected
    assert await admin(path + "/revisions", request) == receipt


async def test_department_default_hide(
    tenant_id, parameters, parameter_http, monkeypatch
):
    client, admin, _, mutation, role = await setup_department(
        tenant_id, parameters, parameter_http, monkeypatch
    )
    path = f"/dept/{9700 + tenant_id}"

    async def read():
        response = await client.get(path)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    before = await read()
    assert (
        before.get("phone") == "139****9751"
        and before.get("email") == "c**e@example.test"
    )
    assert before["deptName"] == "Contact unit"
    options = await client.get("/dept/tree-option")
    assert options.status_code == 200 and "Contact unit" in options.text
    assert "phone" not in options.text and "email" not in options.text
    for endpoint in ("/dept/list", "/dept/tree-list", "/dept/tree"):
        page = await client.get(endpoint)
        assert (
            page.status_code == 200
            and before["phone"] in page.text
            and before["email"] in page.text
        )
        assert "13986429751" not in page.text
    denied = await client.put(
        path, json={"deptName": "Rejected", "phone": "13600000000"}
    )
    assert (
        denied.status_code == 403
        and denied.json()["errorCode"] == "FIELD_POLICY_DENIED"
    ), denied.text
    assert (await read())["deptName"] == "Contact unit"
    update_name = await client.put(path, json={"deptName": "Renamed"})
    assert update_name.status_code == 200, update_name.text
    before = await read()
    assert before["deptName"] == "Renamed" and before["phone"] == "139****9751"
    created = await client.post(
        "/dept/add",
        json={"deptName": "Another unit", "parentId": 9700 + tenant_id, "status": "1"},
    )
    assert created.status_code == 200, created.text
    rejected = await client.post(
        "/dept/add",
        json={
            "deptName": "Denied unit",
            "parentId": 9700 + tenant_id,
            "status": "1",
            "email": "new@example.test",
        },
    )
    assert (
        rejected.status_code == 403
        and rejected.json()["errorCode"] == "FIELD_POLICY_DENIED"
    )
    obj = f"/roles/{role}/objects/system.dept"
    document = await admin(obj)
    async with parameter_http[1]() as db:
        expected_menu_ids = {
            purpose: [
                str(mid)
                for mid in await db.scalars(
                    select(Menu.menu_id)
                    .where(
                        Menu.tenant_id == tenant_id,
                        Menu.permission == permission,
                        Menu.status == "1",
                    )
                    .order_by(Menu.menu_id)
                )
            ]
            for purpose, permission in (
                ("read", "system:dept:list"),
                ("create", "system:dept:add"),
                ("update", "system:dept:edit"),
            )
        }
    assert all(expected_menu_ids.values())
    assert document["actionMenuIds"] == expected_menu_ids
    assert document["ruleFields"] == {
        "read": ["email", "phone"],
        "create": ["email", "phone"],
        "update": ["email", "phone"],
    }
    rules = document["rules"]
    contact = next(
        r
        for r in rules
        if r["fieldId"] == "phone" and r["access"]["operation"] == "read"
    )
    assert contact["level"] == "masked"
    assert not any(
        r["fieldId"] == "phone" and r["access"]["operation"] in {"create", "update"}
        for r in rules
    )
    contact.update(effect="deny", level="plain", maskId=None)
    rules.append(
        {
            "fieldId": "email",
            "access": {
                "operation": "update",
                "purpose": "management.update",
                "use": "",
            },
            "effect": "allow",
            "level": "plain",
            "maskId": None,
        }
    )
    assert document["departmentDefaults"] is True
    draft = {
        "expectedVersion": document["headVersion"],
        "expectedBindingVersion": document["bindingVersion"],
        "catalogDigest": document["catalogDigest"],
        "rules": rules,
        "departmentDefaults": True,
    }
    preview = await admin(obj + "/preview", draft)
    await admin(
        obj + "/revisions",
        draft | mutation() | {"previewDigest": preview["previewDigest"]},
    )
    after = await read()
    assert after == {key: value for key, value in before.items() if key != "phone"}
    email_update = await client.put(path, json={"email": "newcontact@example.test"})
    assert email_update.status_code == 200, email_update.text
    assert (await read())["email"] == "n**t@example.test"
    retry_create = await client.post(
        "/dept/add",
        json={
            "deptName": "Still denied",
            "status": "1",
            "parentId": 9700 + tenant_id,
            "email": "newcontact@example.test",
        },
    )
    assert (
        retry_create.status_code == 403
        and retry_create.json()["errorCode"] == "FIELD_POLICY_DENIED"
    )
    async with parameter_http[1]() as db:
        await db.execute(
            insert(user_roles).values(
                tenant_id=tenant_id, role_id=201 + tenant_id, user_id=12000
            )
        )
        await db.commit()
    combined = await read()
    assert "phone" not in combined and combined["email"] == "n**t@example.test"
    foreign = await client.get(f"/dept/{9701 - tenant_id}")
    assert foreign.status_code == 404


async def test_existing_tenant_preview(
    tenant_id, parameters, parameter_http, monkeypatch
):
    client, admin, _, mutation, role = await setup_department(
        tenant_id, parameters, parameter_http, monkeypatch
    )
    await use_upgraded_tenant(parameter_http[1], tenant_id)
    async with parameter_http[1]() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .values(department_contact_defaults=False, role_field_save_enabled=False)
        )
        await db.commit()
    before = await admin("/manifests/current")
    cursor = "0"
    roles = {}
    stamp = ""
    while cursor is not None:
        page = await admin("/defaults/preview?limit=1&cursor=" + cursor + stamp)
        stamp = "&stamp=" + page["stamp"]
        for item in page["records"]:
            assert item["roleId"] not in roles
            roles[item["roleId"]] = item
        cursor = page["nextCursor"]
    changes = roles[role]["changes"]
    assert all(
        c["access"]["operation"] == "read"
        for c in changes
        if c["action"] == "delivery.message-read"
    )
    assert roles[role]["expandedCount"] == len(changes)
    assert set(roles[role]["optionalContacts"]) == {"phone", "email"}
    assert {r["objectId"] for r in changes} >= {
        "system.user",
        "system.dept",
        "ai.conversation",
        "ai.message",
        "ai.agent",
    }
    assert any(
        r["fieldId"] == "phone" and r["before"] == "hidden" and r["after"] == "masked"
        for r in changes
    )
    assert str(7311 - tenant_id) not in roles
    assert before == await admin("/manifests/current")
    assert (
        await client.get("/system/field-policy/defaults/preview")
    ).status_code == 403
    path = f"/roles/{role}/objects/system.dept"
    current = await admin(path)
    deny = {
        "fieldId": "phone",
        "access": {"operation": "read", "purpose": "management.read", "use": ""},
        "effect": "deny",
        "level": "plain",
        "maskId": None,
    }
    target = {
        "catalogDigest": current["catalogDigest"],
        "expectedVersion": current["headVersion"],
        "expectedBindingVersion": current["bindingVersion"],
        "rules": [deny],
    }
    edit = await admin(path + "/preview", target)
    await admin(
        path + "/revisions",
        target | mutation() | {"previewDigest": edit["previewDigest"]},
    )
    fresh = await admin("/defaults/preview")
    entry = next(r for r in fresh["records"] if r["roleId"] == role)
    assert entry["changes"] == changes
    assert any(c["after"] == "deny" for d in entry["pending"] for c in d["changes"])
    assert fresh["stamp"] != page["stamp"]
    stale = await client.get(
        "/system/field-policy/defaults/preview",
        params={"cursor": role, "stamp": page["stamp"]},
        headers={
            "Authorization": "Bearer "
            + create_access_token(
                subject=str(2001 + tenant_id),
                tenant_id=tenant_id,
                user_version=1,
                tenant_version=1,
            )
        },
    )
    assert stale.status_code == 409
    async with parameter_http[1]() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .values(function_field_defaults=True)
        )
        await db.commit()
    partial = await admin("/defaults/preview")
    entry = next(r for r in partial["records"] if r["roleId"] == role)
    assert {r["objectId"] for r in entry["changes"]} == {"system.dept"}
    detail = await client.get(f"/dept/{9700 + tenant_id}")
    assert detail.status_code == 200 and "phone" not in detail.json()["data"]


async def test_confirm_tenant_defaults(
    tenant_id, parameters, parameter_http, monkeypatch
):
    client, admin, _, mutation, role = await setup_department(
        tenant_id, parameters, parameter_http, monkeypatch
    )
    async with parameter_http[1].begin() as db:
        await db.execute(
            update(Tenant)
            .where(Tenant.tenant_id.in_((0, 1)))
            .values(
                function_field_defaults=False,
                department_contact_defaults=False,
                role_field_save_enabled=False,
            )
        )
    base = "/system/field-policy"
    path = f"/dept/{9700 + tenant_id}"
    assert "phone" not in (await client.get(path)).json()["data"]
    tid = tenant_id
    headers = {
        "Authorization": "Bearer "
        + create_access_token(
            subject=str(2001 + tid), tenant_id=tid, user_version=1, tenant_version=1
        )
    }

    async def confirmed(body):
        return await client.post(base + "/defaults/confirm", headers=headers, json=body)

    first = await admin("/defaults/preview?limit=1")
    assert first["nextCursor"] and first["review"]
    body = mutation() | {
        "confirmed": True,
        "expectedVersion": first["headVersion"],
        "expectedEpoch": first["epoch"],
        "stamp": first["stamp"],
        "review": first["review"],
    }
    assert (await confirmed(body)).status_code == 409
    skipped = await admin(f"/defaults/preview?cursor={role}&stamp={first['stamp']}")
    assert not skipped.get("review")
    old = await admin("/defaults/preview")
    doc_path = f"/roles/{role}/objects/system.dept"
    doc = await admin(doc_path)
    deny_phone = {
        "fieldId": "phone",
        "access": {"operation": "read", "purpose": "management.read", "use": ""},
        "effect": "deny",
        "level": "plain",
        "maskId": None,
    }
    draft = {
        "expectedVersion": doc["headVersion"],
        "expectedBindingVersion": doc["bindingVersion"],
        "catalogDigest": doc["catalogDigest"],
        "rules": [deny_phone],
    }
    reviewed = await admin(doc_path + "/preview", draft)
    await admin(
        doc_path + "/revisions",
        draft | mutation() | {"previewDigest": reviewed["previewDigest"]},
    )
    assert (await confirmed(body | {"review": old["review"]})).status_code == 409
    state = await admin("/manifests/current")
    page = await admin("/defaults/preview?limit=1")
    while page["nextCursor"]:
        page = await admin(
            f"/defaults/preview?limit=1&cursor={page['nextCursor']}&stamp={page['stamp']}&review={page['review']}"
        )
    body.update(
        stamp=page["stamp"],
        review=page["review"],
        expectedVersion=page["headVersion"],
        expectedEpoch=page["epoch"],
    )
    assert (await confirmed(body | {"confirmed": False})).status_code == 422
    assert (await confirmed(body)).status_code == 409
    body["confirmEffectiveSave"] = True
    assert (await client.post(base + "/defaults/confirm", json=body)).status_code == 403
    assert (await confirmed(body | {"review": body["review"] + "x"})).status_code == 409
    for tenant, actor in ((1 - tid, 2001 + tid), (tid, 2002 + tid)):
        foreign = SimpleNamespace(
            tenant_id=tenant, tenant_version=1, actor_user_id=actor
        )
        proof = review_page(
            (0, page["stamp"]), page["records"], foreign, 1, page["stamp"], None
        )
        replay = await confirmed(body | {"review": proof})
        assert (
            replay.status_code == 409
            and replay.json()["errorCode"] == "FIELD_POLICY_PREVIEW_STALE"
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            management_preview, "time", SimpleNamespace(time=lambda: time.time() + 301)
        )
        expired = await confirmed(body)
        assert (
            expired.status_code == 409
            and expired.json()["errorCode"] == "FIELD_POLICY_PREVIEW_STALE"
        )
    original_insert = _Transaction.insert_reserved

    async def fail_receipt(tx, key, *args, **kwargs):
        if key.kind == ResourceKind.FIELD_POLICY_REQUEST:
            raise BusinessException(503, "fixture receipt failure")
        return await original_insert(tx, key, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_Transaction, "insert_reserved", fail_receipt)
        assert (await confirmed(body)).status_code == 503
    assert await admin("/manifests/current") == state
    assert await admin("/requests/" + body["requestId"]) is None
    assert "phone" not in (await client.get(path)).json()["data"]
    # Acknowledgement and its replay must agree even if both requests arrive together.
    left, right = await asyncio.gather(confirmed(body), confirmed(body))
    assert left.status_code == right.status_code == 200, (left.text, right.text)
    receipt = left.json()["data"]
    assert (
        receipt == right.json()["data"] == await admin("/requests/" + body["requestId"])
    )
    assert receipt["epoch"] == str(int(state["epoch"]) + 1)
    assert receipt["headVersion"] == str(int(state["headVersion"]) + 1)
    assert (await confirmed(body | {"reason": "changed request"})).status_code == 409
    assert (await confirmed(body | mutation())).status_code == 409
    after = await admin("/manifests/current")
    assert after["roleFieldSaveEnabled"] is True
    assert after["activeManifestDigest"] == state["activeManifestDigest"]
    assert after["candidateManifestDigest"] == state["candidateManifestDigest"]
    assert (await client.get(path)).json()["data"]["phone"] == "139****9751"
    async with parameter_http[1]() as db:
        other = await db.get(Tenant, 1 - tid)
        assert (
            not other.function_field_defaults
            and not other.department_contact_defaults
            and not other.role_field_save_enabled
        )
        audit = (
            await db.scalars(
                select(FieldPolicyAudit).where(
                    FieldPolicyAudit.tenant_id == tid,
                    FieldPolicyAudit.request_id == body["requestId"],
                )
            )
        ).one()
        assert audit.actor_user_id == 2001 + tid and audit.action == "migrate"
        assert audit.reason == body["reason"]
        assert receipt["impactDigest"] == audit.before_digest

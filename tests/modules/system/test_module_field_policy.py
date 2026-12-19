"""The role editor and the ordinary business owner consume the same declaration."""

from dataclasses import replace

import pytest
from sqlalchemy import insert

from app.core.exceptions import BusinessException
from app.core.field_policy import Access, Catalog
from app.db.base import role_menus, user_depts
from app.modules.system.api import data_scope_demo
from app.modules.system.data_scope_demo.field_policy import POLICY
from app.modules.system.field_policy import registry, user_list_policy
from app.modules.system.field_policy.department_defaults import (
    department_revision_rules,
)
from app.modules.system.field_policy.dept import field_policy as dept
from app.modules.system.field_policy.ordinary_catalog import production_catalog
from app.modules.system.field_policy.registry import register_modules
from app.modules.system.field_policy.user import field_policy as user
from app.modules.system.field_policy.user_list_policy import selected_grants
from app.modules.system.models.data_scope_demo import DataScopeDemo
from app.modules.system.models.dept import Dept
from app.modules.system.models.menu import Menu
from tests.modules.system.test_authorization_business_owner import business as business
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_system_http import (
    http_system as http_system,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_delegated_field_editor import (
    EDIT,
    management_client,
    preview_and_save,
)
from tests.modules.system.test_ordinary_field_active import activate


def test_registered_demo_preserves_active_catalog():
    catalog = production_catalog()
    assert (
        catalog.digest
        == "cba83b1a0c0890eed054b23e10c8c7c055b1703c274136b273d9931c5b2ec75b"
    )
    assert catalog.actions[POLICY.action_id("update")].permission_codes == (
        POLICY.permission("update"),
    )


async def test_role_editor_to_demo_delivery(system_sessions, http_system, monkeypatch):
    http, plain = http_system
    http._transport.app.include_router(data_scope_demo.router, prefix="/demo")
    sessions = await activate(system_sessions, monkeypatch)
    async with plain.begin() as db:
        await db.execute(
            insert(Dept).values(
                tenant_id=0, dept_id=401, dept_name="demo", ancestors="0", status="1"
            )
        )
        await db.execute(
            insert(user_depts).values(
                tenant_id=0, user_id=101, dept_id=401, is_primary="Y"
            )
        )
        await db.execute(
            insert(Menu).values(
                tenant_id=0,
                menu_id=811,
                menu_type="F",
                menu_name="Fields",
                permission=EDIT,
                status="1",
            )
        )
        await db.execute(
            insert(role_menus).values(tenant_id=0, role_id=201, menu_id=811)
        )
        await db.execute(
            insert(DataScopeDemo).values(
                tenant_id=0,
                demo_id=711,
                dept_id=401,
                create_by=101,
                title="visible",
                content="private",
                status="1",
            )
        )
    async with management_client(sessions) as client:
        response = await client.get("/catalog")
        assert response.status_code == 200, response.text
        demo = next(
            o
            for o in response.json()["data"]["objects"]
            if o["objectId"] == "system.data_scope_demo"
        )
        assert (
            next(f for f in demo["fields"] if f["fieldId"] == "content")["labelKey"]
            == "page.system.dataScopeDemo.content"
        )
        path = "/roles/201/objects/system.data_scope_demo"
        doc = (await client.get(path)).json()["data"]
        assert doc["listFields"]["query"] == ["status", "title"]
        assert set(doc["listFields"]["update"]) == {"content", "status", "title"}
        assert "demo_id" not in doc["listFields"]["read"]
        await preview_and_save(
            client,
            path,
            {
                "mode": "allow_selected",
                "read": ["title"],
                "query": ["status"],
                "create": ["title"],
                "update": ["title"],
            },
        )

    response = await http.get("/demo/list", params={"status": "1"})
    assert response.status_code == 200, response.text
    records = response.json()["data"]["records"]
    assert [(r["title"], "content" in r) for r in records] == [("visible", False)]
    for response in (
        await http.get("/demo/list", params={"title": "visible"}),
        await http.post("/demo/add", json={"title": "changed", "content": "forbidden"}),
        await http.put("/demo/711", json={"title": "changed", "content": "forbidden"}),
    ):
        assert response.status_code == 403, response.text
        assert response.json()["errorCode"] == "FIELD_POLICY_DENIED"
    response = await http.put("/demo/711", json={"title": "changed"})
    assert response.status_code == 200, response.text
    assert (await http.get("/demo/list")).json()["data"]["records"][0][
        "title"
    ] == "changed"


def test_module_field_with_user_contact_name_uses_its_own_declaration():
    read = Access("read", "management.read")
    uses = {"read": {"user_email": (read,)}, "query": {}}
    policy = {"mode": "allow_selected", "read": ["user_email"], "query": []}
    (ordinary,) = selected_grants(
        0, "201", policy, object_id=POLICY.object_spec.object_id, uses=uses
    )
    (contact,) = selected_grants(0, "201", policy, object_id="system.user", uses=uses)
    assert (ordinary.level, contact.level) == ("plain", "masked")


def test_registration_rejects_ambiguous_or_unknown_fields():
    with pytest.raises(BusinessException):
        register_modules(POLICY, POLICY)
    with pytest.raises(BusinessException):
        replace(POLICY, explicit_fields=frozenset({"unknown_field"}))


def test_list_and_export_declaration_uses_only_real_actions():
    read = Access("read", "management.read")
    export = Access("export", "export")
    fields = tuple(
        replace(
            field, accesses=(read, export) if field.field_id == "title" else (read,)
        )
        for field in POLICY.object_spec.fields
        if field.field_id in {"demo_id", "title", "content", "status"}
    )
    policy = replace(
        POLICY,
        object_spec=replace(POLICY.object_spec, fields=fields),
        permissions=(("list", "test:record:list"), ("export", "test:record:export")),
        explicit_fields=frozenset(),
        label_keys=(),
    )
    actions = policy.actions()
    catalog = Catalog((policy.object_spec,), actions)
    assert [action.action_id for action in actions] == [
        policy.action_id("list"),
        policy.action_id("export"),
    ]
    assert not any(use.access == export for use in actions[0].uses)
    assert policy.editor_uses(catalog) == {
        "read": {"title": (read,), "content": (read,), "status": (read,)},
        "query": {},
        "export": {"title": (export,)},
    }


def test_user_and_department_declarations_bind_management_and_delivery():
    catalog = production_catalog()
    assert registry.role_menu_routes() == {
        user.ROUTE_NAME: user.OBJECT_ID,
        dept.ROUTE_NAME: dept.OBJECT_ID,
        POLICY.route_name: POLICY.object_spec.object_id,
    }
    assert user_list_policy.object_uses(catalog, user.OBJECT_ID) == user.editor_uses(
        catalog
    )
    for name, purposes in dept.CONTACT_FIELDS.items():
        field = next(
            f for f in catalog.objects[dept.OBJECT_ID].fields if f.field_id == name
        )
        assert field.mask_id == purposes.mask_id
        assert set(purposes.accesses) <= set(field.accesses)


@pytest.mark.parametrize(
    "follow", [False, True], ids=["legacy-binding", "contact-binding"]
)
def test_department_withdrawn_purpose_preserves_bound_rule(monkeypatch, follow):
    phone = dept.CONTACT_FIELDS["phone"]
    monkeypatch.setitem(
        dept.CONTACT_FIELDS, "phone", replace(phone, accesses=(dept.READ,))
    )
    assert "phone" not in dept.rule_fields(production_catalog())["update"]
    write = {
        "field_id": "phone",
        "access": {"operation": "update", "purpose": "management.update", "use": ""},
        "effect": "allow",
        "level": "plain",
        "mask_id": None,
    }

    def document(rules):
        return {"department_defaults": True, "rules": rules} if follow else rules

    binding = {"archived_at": None, "rules": document([write])}
    assert department_revision_rules(binding, document([])) == document([write])
    assert department_revision_rules(binding, document([dict(write)])) == document(
        [write]
    )
    with pytest.raises(BusinessException) as exc:
        department_revision_rules(binding, document([dict(write, effect="deny")]))
    assert exc.value.error_code == "FIELD_POLICY_INVALID"
    assert (
        user_list_policy.load_policy_rules(
            production_catalog(),
            binding["rules"],
            tenant_id=0,
            role_id=201,
            object_id=dept.OBJECT_ID,
        )[0].access
        == dept.UPDATE
    )


def test_registration_rejects_editor_use_missing_from_business_owner(monkeypatch):
    catalog = production_catalog()
    monkeypatch.setitem(user.USES["read"], "password", (user.READ,))
    with pytest.raises(BusinessException):
        registry.compile_module_policies(catalog.objects, catalog.actions)


@pytest.mark.parametrize(
    ("object_id", "previous"),
    [
        ("system.user", {"list_policy": user_list_policy.DEFAULT, "rules": []}),
        (dept.OBJECT_ID, {"department_defaults": True, "rules": []}),
    ],
)
def test_raw_rule_list_cannot_remove_the_object_mode(object_id, previous):
    binding = {"archived_at": None, "rules": previous}
    with pytest.raises(BusinessException) as exc:
        user_list_policy.role_revision_rules(
            production_catalog(), object_id, binding, []
        )
    assert exc.value.error_code == "FIELD_POLICY_PROTOCOL_REQUIRED"

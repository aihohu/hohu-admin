"""Legal field selections survive declaration, wire format and active storage."""

from uuid import uuid4

import pytest
from sqlalchemy import insert

from app.core.exceptions import BusinessException
from app.core.field_policy import (
    Access,
    ActionSpec,
    Catalog,
    FieldRef,
    FieldSpec,
    FieldUse,
    ObjectSpec,
    RecordContext,
    compile_rules,
    resolve_fields,
)
from app.core.field_policy.documents import catalog_document, load_catalog
from app.db.base import role_menus
from app.modules.system.field_policy.ordinary_catalog import ordinary_catalog
from app.modules.system.field_policy.user_list_policy import load_policy_rules
from app.modules.system.models.menu import Menu
from app.modules.system.models.role import Role
from app.modules.system.schemas.field_management import ObjectDraft, Publish
from tests.modules.system.test_authorization_system_candidate import (
    system_sessions as system_sessions,
)
from tests.modules.system.test_authorization_transaction_barriers import (
    plan_sessions as plan_sessions,
)
from tests.modules.system.test_delegated_field_editor import (
    TARGET,
    current_grants,
    management_client,
    preview_and_save,
)
from tests.modules.system.test_generic_policy_persistence import run, seed_policy_object
from tests.modules.system.test_generic_policy_transitions import command, ready

# Use an object already approved for role-configurable reads and exports.
# Only this disposable catalog declares the generated ordinary business fields.
ITEM = "system.user"
READ = Access("read", "management.read")
EXPORT = Access("export", "export")
LIST_CODE = "system:user:list"
EXPORT_CODE = "system:user:export"


def names(count):
    return [f"field_{i:04}" for i in range(1, count + 1)]


def declaration(count):
    fields = tuple(FieldSpec(name, "string", (READ, EXPORT)) for name in names(count))
    reads = tuple(FieldUse(FieldRef(ITEM, f.field_id), READ) for f in fields)
    exports = tuple(FieldUse(use.ref, EXPORT) for use in reads)
    obj = ObjectSpec(ITEM, "tenant", "sample.scope", fields)
    actions = (
        ActionSpec("item.list", (ITEM,), reads, (LIST_CODE,)),
        ActionSpec("item.export", (ITEM,), reads + exports, (EXPORT_CODE,)),
    )
    return obj, actions


def selection(mode, count):
    return {
        "mode": mode,
        "read": names(count),
        "query": [],
        "create": [],
        "update": [],
        "export": names(count),
    }


@pytest.mark.parametrize(
    "invalid",
    [
        {"read": ["title", "title"]},
        {"read": ["unknown_field"]},
        {"export": ["title"]},
    ],
    ids=["duplicate", "unknown", "undeclared-purpose"],
)
def test_field_selection_still_checks_declared_field_and_use(invalid):
    policy = {"mode": "allow_selected", "read": ["title"], "query": []} | invalid
    with pytest.raises(BusinessException) as rejected:
        load_policy_rules(
            ordinary_catalog(),
            {"rules": [], "list_policy": policy},
            tenant_id=0,
            role_id=TARGET,
            object_id="system.data_scope_demo",
        )
    assert rejected.value.error_code == "FIELD_POLICY_INVALID"


@pytest.mark.parametrize("model", [ObjectDraft, Publish])
@pytest.mark.parametrize("count", [32, 33, 1024, 1025])
def test_wire_accepts_complete_read_and_export_selection(model, count):
    policy = selection("allow_selected", count)
    payload = {
        "expectedVersion": "1",
        "catalogDigest": "a" * 64,
        "expectedBindingVersion": "0",
        "listPolicy": policy,
        "rules": [],
    }
    if model is Publish:
        payload.update(
            requestId=str(uuid4()), reason="full selection", previewDigest="b" * 64
        )
    result = model.model_validate(payload).model_dump(by_alias=True, exclude_none=True)
    assert result["listPolicy"] == policy
    # The object editor also returns sparse sensitive-purpose settings.
    payload["listPolicy"] = {
        "mode": "restrict_selected",
        "read": [],
        "query": [],
        "sensitive": {"read": ["user_email"]},
    }
    reopened = model.model_validate(payload).model_dump(
        by_alias=True, exclude_none=True
    )
    assert reopened["listPolicy"] == payload["listPolicy"]


@pytest.mark.parametrize("count", [5, 129, 1024, 1025])
def test_declared_object_and_its_export_action_reload(count):
    obj, actions = declaration(count)
    catalog = Catalog((obj,), actions)
    restored = load_catalog(catalog_document(catalog), expected_digest=catalog.digest)
    assert set(restored.fields) == {FieldRef(ITEM, name) for name in names(count)}
    assert set(restored.actions["item.export"].uses) == set(actions[1].uses)


def check_delivery(catalog, grants, expected):
    context = RecordContext(
        0, ITEM, "1", frozenset({str(TARGET)}), frozenset({LIST_CODE, EXPORT_CODE})
    )
    compiled = compile_rules(catalog, grants)
    for action, purpose in (("item.list", READ), ("item.export", EXPORT)):
        decisions = resolve_fields(catalog, compiled, context, action, purpose)
        assert {
            name for name, decision in decisions.items() if decision.allowed
        } == expected


@pytest.mark.parametrize(
    "size,mode,selected",
    [
        (5, "allow_selected", 5),
        (1024, "restrict_selected", 1),
        (1024, "allow_selected", 5),
        (1024, "allow_selected", 1024),
        (1025, "allow_selected", 1025),
    ],
)
async def test_save_reopen_and_deliver_selected_fields(
    system_sessions, monkeypatch, size, mode, selected
):
    obj, actions = declaration(size)
    sessions = await seed_policy_object(system_sessions, obj, actions=actions)
    _, plain, catalog = sessions
    async with plain() as db, db.begin():
        await db.execute(
            insert(Role).values(
                role_id=TARGET,
                role_name="sales",
                role_code="SALES",
                data_scope="5",
                status="1",
                tenant_id=0,
            )
        )
        for mid, code, role in (
            (801, LIST_CODE, TARGET),
            (802, EXPORT_CODE, TARGET),
            (803, "system:role:field-policy-edit", 201),
            (804, "system:role:field-policy-view", 201),
        ):
            await db.execute(
                insert(Menu).values(
                    menu_id=mid,
                    menu_name=code,
                    permission=code,
                    status="1",
                    tenant_id=0,
                    menu_type="F",
                )
            )
            await db.execute(
                insert(role_menus).values(menu_id=mid, tenant_id=0, role_id=role)
            )
    proof, marked = await ready(sessions, monkeypatch, object_id=ITEM)
    await run(
        sessions,
        command("activate", 4, expected_epoch=marked["epoch"]),
        qualification=proof,
    )
    policy = selection(mode, selected)
    async with management_client(sessions) as client:
        await preview_and_save(client, f"/roles/{TARGET}/objects/{ITEM}", policy)
    expected = set(names(selected))
    if mode == "restrict_selected":
        expected = set(names(size)) - expected
    check_delivery(catalog, await current_grants(sessions, TARGET, ITEM), expected)
    if size == 1024:
        larger_obj, larger_actions = declaration(1025)
        upgraded = Catalog((larger_obj,), larger_actions)
        grants = load_policy_rules(
            upgraded,
            {"rules": [], "list_policy": policy},
            tenant_id=0,
            role_id=TARGET,
            object_id=ITEM,
        )
        if mode == "restrict_selected":
            expected.add("field_1025")
        check_delivery(upgraded, grants, expected)

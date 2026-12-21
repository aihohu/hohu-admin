from app.core.field_policy import FieldRef, Grant
from app.modules.system.field_policy.evaluator import (
    USER_FIELDS,
    resolve_record_fields,
)
from app.modules.system.field_policy.list_admission import FieldRoles
from app.modules.system.field_policy.ordinary_catalog import (
    ordinary_catalog,
    production_catalog,
)
from app.modules.system.field_policy.relation_catalog import CREATE, UPDATE
from app.modules.system.field_policy.transfer import project_export
from app.modules.system.field_policy.transfer_catalog import transfer_user_grants
from app.modules.system.field_policy.user_list_policy import (
    READ,
    load_policy_rules,
    selected_grants,
)


def test_demo_selection_compiles_only_selected_purposes():

    policy = {
        "mode": "allow_selected",
        "read": ["title"],
        "query": [],
        "create": [],
        "update": ["content"],
    }

    def grants():
        return load_policy_rules(
            ordinary_catalog(),
            {"list_policy": policy, "rules": []},
            tenant_id=7,
            role_id=201,
            object_id="system.data_scope_demo",
        )

    assert {(g.ref.field_id, g.access) for g in grants()} == {
        ("title", READ),
        ("content", UPDATE),
    }
    policy.update(mode="restrict_selected", read=["title"])
    effects = {(g.ref.field_id, g.access): g.effect for g in grants()}
    assert effects["title", READ] == "deny"
    assert effects["content", READ] == "allow"
    assert ("demo_id", READ) not in effects


def test_transfer_selection_separates_match_create_update_and_masked_export():

    policy = {
        "mode": "allow_selected",
        "read": [],
        "query": [],
        "export": ["user_phone"],
        "import_create": ["nickname"],
        "import_update": [],
        "import_match": ["user_name"],
    }
    grants = load_policy_rules(
        production_catalog(),
        {"list_policy": policy, "rules": []},
        tenant_id=1,
        role_id=202,
        object_id="system.user",
    )
    assert {
        (g.ref.field_id, g.access.purpose, g.access.operation, g.level) for g in grants
    } == {
        ("user_phone", "export", "export", "masked"),
        ("nickname", "import", "create", "plain"),
        ("user_name", "import", "exact", "plain"),
    }

    def export_projection(policy, role):
        grants = load_policy_rules(
            production_catalog(),
            {"list_policy": policy, "rules": []},
            tenant_id=1,
            role_id=202,
            object_id="system.user",
        )
        decision = resolve_record_fields(
            catalog=USER_FIELDS,
            trusted_grants=transfer_user_grants(1, grants),
            applicable_role_ids=frozenset({role}),
            operation="export",
            purpose="export",
            entrypoint="export",
        )
        return project_export([{"user_phone": "13812345678"}], [decision])

    assert export_projection(policy, "202").columns == ()
    policy["read"] = ["user_phone"]
    masked = export_projection(policy, "202")
    assert masked.columns == ("user_phone",)
    assert masked.rows == (("138****5678",),)
    assert export_projection(policy, "203").columns == ()
    restricted = {
        "mode": "restrict_selected",
        "read": [],
        "query": [],
        "export": ["nickname"],
        "import_update": ["nickname"],
        "import_create": [],
    }
    result = load_policy_rules(
        production_catalog(),
        {"list_policy": restricted, "rules": []},
        tenant_id=1,
        role_id=202,
        object_id="system.user",
    )
    effects = {
        (g.ref.field_id, g.access.operation, g.access.purpose): g.effect for g in result
    }
    assert effects["nickname", "create", "import"] == "allow"
    assert effects["nickname", "update", "import"] == "deny"
    assert effects["nickname", "export", "export"] == "deny"
    assert effects["nickname", "read", "management.read"] == "allow"
    assert ("password", "create", "import") not in effects
    assert ("roles", "replace", "import") not in effects


def test_point_decision_uses_only_applicable_roles_and_own_tenant():
    ref = FieldRef("system.user", "nickname")
    grants = (
        Grant(0, "201", ref, READ),
        Grant(0, "202", ref, READ, "deny"),
        Grant(1, "203", ref, READ),
    )
    indexed = FieldRoles(0, grants)
    assert indexed.permits(0, {"201"}, ref, READ)
    assert not indexed.permits(0, {"201", "202"}, ref, READ)
    assert not indexed.permits(0, {"203"}, ref, READ)
    assert not indexed.permits(1, {"201"}, ref, READ)
    assert not indexed.permits(0, set(), ref, READ)


def test_follow_can_grant_masked_phone_without_phone_query():
    policy = {
        "mode": "restrict_selected",
        "read": [],
        "query": [],
        "sensitive": {"read": ["user_phone"], "query": []},
    }
    phone = [
        g for g in selected_grants(0, 201, policy) if g.ref.field_id == "user_phone"
    ]
    assert [(g.access, g.effect, g.level) for g in phone] == [(READ, "allow", "masked")]


def test_create_update_choices_do_not_change_older_documents_or_other_uses():
    base = {"mode": "allow_selected", "read": ["nickname"], "query": []}
    assert all(g.access not in (CREATE, UPDATE) for g in selected_grants(0, 201, base))
    extended = base | {"create": ["nickname"], "update": ["user_name"]}
    grants = selected_grants(0, 201, extended)
    assert {(g.ref.field_id, g.access) for g in grants} == {
        ("nickname", READ),
        ("nickname", CREATE),
        ("user_name", UPDATE),
    }
    follow = extended | {
        "mode": "restrict_selected",
        "create": [],
        "update": ["nickname"],
    }
    rules = {
        (g.ref.field_id, g.access): g.effect for g in selected_grants(0, 201, follow)
    }
    assert rules["nickname", CREATE] == "allow"
    assert rules["nickname", UPDATE] == "deny"
    assert ("user_phone", CREATE) not in rules

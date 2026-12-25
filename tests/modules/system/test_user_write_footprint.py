"""Every carried write field is checked, including unchanged values and null."""

import pytest

from app.core.exceptions import BusinessException
from app.modules.system.ai_tools.user_management import _build_ai_user_create_schema
from app.modules.system.field_policy.ai_plan import ai_write_fields
from app.modules.system.field_policy.evaluator import FieldGrant, resolve_record_fields
from app.modules.system.field_policy.user_fields import USER_FIELDS
from app.modules.system.field_policy.write_plan import (
    user_write_footprint,
    validate_user_payload,
)
from app.modules.system.schemas.user import UserCreate, UserPatch, UserUpdate


def resolver(operation, purpose):
    return resolve_record_fields(
        catalog=USER_FIELDS,
        trusted_grants=(FieldGrant("1", "nickname", operation, purpose),),
        applicable_role_ids=frozenset({"1"}),
        operation=operation,
        purpose=purpose,
        entrypoint="user-detail",
    )


@pytest.mark.parametrize(
    "payload",
    [
        UserPatch(user_phone=None),
        UserUpdate(user_name="unchanged", status="1", nickname="allowed"),
    ],
)
def test_noop_and_explicit_clear_cannot_skip_field_authorization(payload):
    with pytest.raises(BusinessException) as error:
        validate_user_payload(payload, resolve=resolver)
    assert error.value.error_code == "FIELD_WRITE_DENIED"


def test_absent_field_is_not_a_write():
    validate_user_payload(UserPatch(nickname="allowed"), resolve=resolver)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {
            "primary_dept_id": 401,
            "nickname": "member",
            "user_email": "a@example.com",
            "user_phone": "13800000000",
        },
    ],
)
def test_ai_create_payload_matches_preflight_and_keeps_real_defaults(extra):
    args = dict(user_name="newmember", **extra)
    expected = ai_write_fields("user.create", args)
    payload = _build_ai_user_create_schema(
        user_name=args["user_name"],
        user_gender="0",
        status="1",
        nickname=args.get("nickname"),
        user_phone=args.get("user_phone"),
        user_email=args.get("user_email"),
        primary_dept_id=args.get("primary_dept_id"),
        default_password="Password123!",
    )
    groups = user_write_footprint(payload)
    assert groups["create", "management.create"] == expected["create"]
    # Assignment of the server-selected role is checked even without role_ids.
    assert (
        groups.get(("replace", "management.relations"), set()) | {"roles"}
        == expected["replace"]
    )


def test_creation_keeps_relation_replacements_separate_from_profile_and_secret():
    groups = user_write_footprint(
        UserCreate(
            user_name="created",
            password="Password123",
            status="1",
            role_ids=["1"],
            dept_ids=[],
        )
    )
    assert groups[("create", "management.create")] == frozenset(
        {"user_name", "password", "status"}
    )
    assert groups[("replace", "management.relations")] == frozenset(
        {"roles", "departments"}
    )

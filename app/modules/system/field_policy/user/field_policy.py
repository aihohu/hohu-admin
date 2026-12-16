"""User role-field declaration shared by the management, list, write and transfer owners."""

from app.core.field_policy import Access, FieldRef, FieldUse
from app.core.field_policy.contracts import require
from app.modules.system.field_policy.user_fields import USER_FIELDS

OBJECT_ID = "system.user"
ROUTE_NAME = "system_user"
OWNER_ACTIONS = {
    "read": ("user.list-read", "system:user:list"),
    "query": ("user.list-read", "system:user:list"),
    "create": ("user.create", "system:user:add"),
    "update": ("user.update", "system:user:edit"),
    "export": ("transfer.user-export", "system:user:export"),
    **dict.fromkeys(
        ("import_create", "import_update", "import_match", "import_relations"),
        ("transfer.user-import", "system:user:import"),
    ),
}
PERMISSION_CODES = {purpose: code for purpose, (_, code) in OWNER_ACTIONS.items()}
IMPORT_REQUIREMENTS = frozenset({PERMISSION_CODES["import_create"], "system:dept:list"})
ROLE_ASSIGNMENT_PERMISSION = "system:user:role-auth"

EXPORT_COLUMNS = (
    ("user_name", "user_name"),
    ("nickname", "nickname"),
    ("user_email", "user_email"),
    ("user_phone", "user_phone"),
    ("dept_id", "departments"),
    ("role_codes", "roles"),
    ("user_gender", "user_gender"),
    ("status", "status"),
    ("create_time", "create_time"),
)
READ = Access("read", "management.read")
FILTER = Access("contains", "management.query", "filter")
EQ = Access("eq", "management.query", "filter")
JOIN = Access("eq", "management.query", "join")
SORT = Access("sort", "management.query", "sort")
CREATE = Access("create", "management.create")
UPDATE = Access("update", "management.update")
PROFILE = ("user_name", "nickname", "user_gender", "status", "user_phone", "user_email")

# References are to the actual public list projection. Structural user_id is fixed.
USES = {
    "read": dict.fromkeys(
        (
            "user_name",
            "nickname",
            "user_gender",
            "status",
            "create_time",
            "user_phone",
            "user_email",
            "roles",
            "departments",
        ),
        (READ,),
    ),
    "query": {
        "user_name": (FILTER,),
        "nickname": (FILTER,),
        "user_phone": (FILTER, SORT),
        "user_email": (FILTER,),
        "user_gender": (EQ,),
        "status": (EQ,),
        "roles": (JOIN,),
        "departments": (JOIN,),
    },
    "create": dict.fromkeys((*PROFILE, "password"), (CREATE,)),
    "update": dict.fromkeys(PROFILE, (UPDATE,)),
}
SENSITIVE = frozenset(
    {"user_phone", "user_email", "roles", "departments", "password", "employee_no"}
)
DEFAULT = {"mode": "restrict_selected", **{purpose: [] for purpose in USES}}
CONTACTS = frozenset({"user_phone", "user_email"})
MASKED_FIELDS = {"read": CONTACTS, "export": CONTACTS}


def declared_uses():
    scalar = (*PROFILE, "employee_no")
    return {
        **USES,
        "export": dict.fromkeys(
            (root for _, root in EXPORT_COLUMNS), (Access("export", "export"),)
        ),
        "import_create": dict.fromkeys(
            (*scalar, "password"), (Access("create", "import"),)
        ),
        "import_update": dict.fromkeys(scalar, (Access("update", "import"),)),
        "import_match": dict.fromkeys(
            ("user_name", "employee_no"), (Access("exact", "import", "match"),)
        ),
        "import_relations": dict.fromkeys(
            ("roles", "departments"), (Access("replace", "import"),)
        ),
    }


def validate_catalog(catalog):
    """Check role declarations against their real endpoint when compiling the current catalog."""
    for purpose, fields in declared_uses().items():
        action_id, code = OWNER_ACTIONS[purpose]
        action = catalog.actions[action_id]
        require(code in action.permission_codes)
        action_uses = set(action.uses)
        for field, accesses in fields.items():
            ref = FieldRef(OBJECT_ID, field)
            require(all(FieldUse(ref, access) in action_uses for access in accesses))
        require(
            all(
                field in fields and catalog.fields[FieldRef(OBJECT_ID, field)].mask_id
                for field in MASKED_FIELDS.get(purpose, ())
            )
        )


def editor_uses(catalog):
    fields = {field.field_id: field for field in catalog.objects[OBJECT_ID].fields}
    uses = {
        p: {name: accesses for name, accesses in choices.items() if name in fields}
        for p, choices in declared_uses().items()
    }
    # Extend the two scalar delivery actions from explicit reviewed action uses.
    # Historical user fields retain their narrower role editor contract.
    for action in catalog.actions.values():
        for purpose, permission, access in (
            ("read", PERMISSION_CODES["read"], READ),
            ("export", PERMISSION_CODES["export"], Access("export", "export")),
        ):
            if action.permission_codes != (permission,):
                continue
            for use in action.uses:
                if use.ref.object_id != OBJECT_ID or use.access != access:
                    continue
                field = fields[use.ref.field_id]
                if (
                    field.field_id not in USER_FIELDS
                    and not field.sources
                    and not field.structural
                    and field.value_type != "json"
                    and not field.mask_id
                    and field.read_cap == "plain"
                ):
                    uses[purpose][field.field_id] = (access,)
    return uses

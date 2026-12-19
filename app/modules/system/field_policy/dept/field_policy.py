"""Role-configurable department contacts within the reviewed department actions."""

from app.core.field_policy import Access, FieldRef, FieldSpec, FieldUse
from app.core.field_policy.contracts import require

OBJECT_ID = "system.dept"
ROUTE_NAME = "system_dept"
PERMISSION_CODES = {
    "read": "system:dept:list",
    "create": "system:dept:add",
    "update": "system:dept:edit",
}

READ = Access("read", "management.read")
CREATE = Access("create", "management.create")
UPDATE = Access("update", "management.update")
CONTACT_FIELDS = {
    field.field_id: field
    for field in (
        FieldSpec(
            "phone", "string", (READ, CREATE, UPDATE), nullable=True, mask_id="phone/v1"
        ),
        FieldSpec(
            "email", "string", (READ, CREATE, UPDATE), nullable=True, mask_id="email/v1"
        ),
    )
}
CONTACT_MASKS = {name: field.mask_id for name, field in CONTACT_FIELDS.items()}


def rule_fields(catalog):
    """Expose only declared field uses which their actual endpoint can enforce."""
    result = {purpose: [] for purpose in PERMISSION_CODES}
    for name, contact in sorted(CONTACT_FIELDS.items()):
        ref = FieldRef(OBJECT_ID, name)
        field = catalog.fields[ref]
        require(field.mask_id == contact.mask_id and not field.structural)
        for access in contact.accesses:
            operation = access.operation
            action = catalog.actions[
                "dept." + ("list" if operation == "read" else operation)
            ]
            require(
                PERMISSION_CODES[operation] in action.permission_codes
                and FieldUse(ref, access) in action.uses
            )
            result[operation].append(name)
    return result


def supports(field_id, access):
    field = CONTACT_FIELDS.get(field_id)
    return field is not None and access in field.accesses

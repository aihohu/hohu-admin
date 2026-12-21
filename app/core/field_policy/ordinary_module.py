"""Declarations for ordinary, row-scoped objects using the two-mode editor."""

from dataclasses import dataclass

from app.core.field_policy.contracts import (
    ActionSpec,
    FieldRef,
    FieldUse,
    ObjectSpec,
    require,
)

PURPOSE_ACTIONS = {
    "read": ("list", "management.read"),
    "query": ("list", "management.query"),
    "create": ("create", "management.create"),
    "update": ("update", "management.update"),
    "export": ("export", "export"),
}


@dataclass(frozen=True)
class OrdinaryFieldPolicy:
    surface: str
    route_name: str
    object_spec: ObjectSpec
    # Endpoint operation and its existing menu permission.
    permissions: tuple[tuple[str, str], ...]
    explicit_fields: frozenset[str]
    label_keys: tuple[tuple[str, str], ...]

    def __post_init__(self):
        fields = {f.field_id for f in self.object_spec.fields}
        operations = dict(self.permissions)
        labels = dict(self.label_keys)
        require(
            len(operations) == len(self.permissions)
            and "list" in operations
            and operations.keys() <= {"list", "create", "update", "delete", "export"}
        )
        require(
            self.explicit_fields <= fields
            and labels.keys() <= fields
            and len(labels) == len(self.label_keys)
        )

    def action_id(self, operation):
        return f"{self.surface}.{operation}"

    def permission(self, operation):
        return dict(self.permissions)[operation]

    def purpose_actions(self):
        operations = dict(self.permissions)
        return {
            purpose: operation
            for purpose, (operation, _) in PURPOSE_ACTIONS.items()
            if operation in operations
        }

    def actions(self):
        result = []
        obj = self.object_spec
        for operation, code in self.permissions:
            purposes = {
                "management.read",
                *(
                    access_purpose
                    for op, access_purpose in PURPOSE_ACTIONS.values()
                    if op == operation
                ),
            }
            uses = tuple(
                FieldUse(FieldRef(obj.object_id, f.field_id), a)
                for f in obj.fields
                for a in f.accesses
                if a.purpose in purposes
            )
            result.append(
                ActionSpec(self.action_id(operation), (obj.object_id,), uses, (code,))
            )
        return tuple(result)

    def editor_uses(self, catalog):
        """Use only scalar field accesses actually bound to the business action."""
        obj = self.object_spec.object_id
        result = {}
        for purpose, operation in self.purpose_actions().items():
            action = catalog.actions[self.action_id(operation)]
            require(action.permission_codes == (self.permission(operation),))
            _, access_purpose = PURPOSE_ACTIONS[purpose]
            fields = {}
            for use in action.uses:
                if use.ref.object_id != obj or use.access.purpose != access_purpose:
                    continue
                field = catalog.fields[use.ref]
                if (
                    field.structural
                    or field.sources
                    or field.mask_id
                    or field.read_cap != "plain"
                ):
                    continue
                fields.setdefault(field.field_id, []).append(use.access)
            result[purpose] = {
                name: tuple(accesses) for name, accesses in fields.items()
            }
        return result

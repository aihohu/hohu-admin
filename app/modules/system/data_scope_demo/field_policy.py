"""Role-configurable fields of the data scope demonstration."""

from app.core.field_policy import Access, FieldSpec, ObjectSpec
from app.core.field_policy.ordinary_module import OrdinaryFieldPolicy

READ = Access("read", "management.read")
CREATE = Access("create", "management.create")
UPDATE = Access("update", "management.update")
CONTAINS = Access("contains", "management.query", "filter")
EQ = Access("eq", "management.query", "filter")
EDITABLE = (READ, CREATE, UPDATE)

POLICY = OrdinaryFieldPolicy(
    surface="data-scope-demo",
    route_name="system_data-scope-demo",
    object_spec=ObjectSpec(
        "system.data_scope_demo",
        "tenant",
        "ordinary.scope/v1",
        (
            FieldSpec("demo_id", "id", (READ,), structural=True),
            FieldSpec("title", "string", (*EDITABLE, CONTAINS)),
            FieldSpec("content", "string", EDITABLE, nullable=True),
            FieldSpec("status", "string", (*EDITABLE, EQ)),
            FieldSpec("dept_id", "id", (READ,)),
            FieldSpec("create_by", "id", (READ,)),
            FieldSpec("create_time", "datetime", (READ,), nullable=True),
            FieldSpec("update_time", "datetime", (READ,), nullable=True),
        ),
    ),
    permissions=(
        ("list", "system:data-scope-demo:list"),
        ("create", "system:data-scope-demo:add"),
        ("update", "system:data-scope-demo:edit"),
        ("delete", "system:data-scope-demo:delete"),
    ),
    explicit_fields=frozenset({"dept_id", "create_by"}),
    label_keys=(
        ("content", "page.system.dataScopeDemo.content"),
        ("title", "page.system.dataScopeDemo.title_field"),
    ),
)

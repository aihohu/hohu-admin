"""Support module field selections and gate effective saves for existing tenants."""

import sqlalchemy as sa
from alembic import op

revision = "e020ac100006"
down_revision = "e020ac100003"
branch_labels = depends_on = None
OLD = "CASE WHEN jsonb_typeof(rules) = 'array' THEN jsonb_array_length(rules) <= CASE WHEN object_id = 'system.user' THEN 512 ELSE 2048 END WHEN object_id = 'system.user' AND jsonb_typeof(rules->'rules') = 'array' THEN jsonb_array_length(rules->'rules') <= 512 AND jsonb_typeof(rules->'list_policy') IS NOT DISTINCT FROM 'object' WHEN object_id = 'system.dept' AND jsonb_typeof(rules->'rules') = 'array' THEN (rules - 'rules') = jsonb_build_object('department_defaults', true) AND jsonb_array_length(rules->'rules') <= 6 ELSE false END AND octet_length(rules::text) <= 524288"
NEW = "CASE WHEN jsonb_typeof(rules) = 'array' THEN jsonb_array_length(rules) <= CASE WHEN object_id = 'system.user' THEN 512 ELSE 2048 END WHEN object_id = 'system.user' AND jsonb_typeof(rules->'rules') = 'array' THEN jsonb_array_length(rules->'rules') <= 512 AND jsonb_typeof(rules->'list_policy') IS NOT DISTINCT FROM 'object' WHEN object_id = 'system.dept' AND jsonb_typeof(rules->'rules') = 'array' THEN (rules - 'rules') = jsonb_build_object('department_defaults', true) AND jsonb_array_length(rules->'rules') <= 6 WHEN object_id NOT IN ('system.user','system.dept') AND jsonb_typeof(rules->'rules') = 'array' THEN jsonb_typeof(rules->'list_policy') IS NOT DISTINCT FROM 'object' AND (rules - 'rules' - 'list_policy') = '{}'::jsonb AND jsonb_array_length(rules->'rules') <= 2048 ELSE false END AND octet_length(rules::text) <= 524288"


def replace_check(value):
    op.drop_constraint(
        "ck_gfp_revision_budget", "sys_field_policy_revision", type_="check"
    )
    op.create_check_constraint(
        "ck_gfp_revision_budget", "sys_field_policy_revision", value
    )


def upgrade():
    op.add_column(
        "sys_tenant",
        sa.Column(
            "role_field_save_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # The baseline creates tenant zero before the first installation seeds roles.
    op.execute(
        "UPDATE sys_tenant SET role_field_save_enabled = true WHERE tenant_id = 0 "
        "AND NOT EXISTS (SELECT 1 FROM sys_role WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_user WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_field_policy_head WHERE tenant_id = 0)"
    )
    op.alter_column("sys_tenant", "role_field_save_enabled", server_default=sa.true())
    replace_check(NEW)


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sys_field_policy_revision WHERE "
            "(object_id NOT IN ('system.user','system.dept') AND jsonb_typeof(rules) = 'object') OR "
            "(object_id = 'system.user' AND (rules->'list_policy') ?| "
            "array['import_create','import_update','import_match','import_relations','export']))"
        )
    ):
        raise RuntimeError(
            "Restore the backup containing the corresponding field policy revision"
        )
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sys_field_policy_request "
            "WHERE manifest_id IS NOT NULL "
            "AND (revision_id IS NOT NULL OR receipt ? 'permissionsDigest') "
            "AND receipt->>'activeManifestDigest' = manifest_digest "
            "AND receipt->>'candidateManifestDigest' IS NULL)"
        )
    ):
        raise RuntimeError("Restore the backup before the effective role field changes")
    replace_check(OLD)
    op.drop_column("sys_tenant", "role_field_save_enabled")

"""Preserve existing tenant grants for user, chat and department defaults."""

import sqlalchemy as sa
from alembic import op

revision = "e020ac100003"
down_revision = "e020f3b00001"
branch_labels = depends_on = None

OLD = "CASE WHEN jsonb_typeof(rules) = 'array' THEN jsonb_array_length(rules) <= CASE WHEN object_id = 'system.user' THEN 512 ELSE 2048 END ELSE false END AND octet_length(rules::text) <= 524288"
NEW = "CASE WHEN jsonb_typeof(rules) = 'array' THEN jsonb_array_length(rules) <= CASE WHEN object_id = 'system.user' THEN 512 ELSE 2048 END WHEN object_id = 'system.user' AND jsonb_typeof(rules->'rules') = 'array' THEN jsonb_array_length(rules->'rules') <= 512 AND jsonb_typeof(rules->'list_policy') IS NOT DISTINCT FROM 'object' WHEN object_id = 'system.dept' AND jsonb_typeof(rules->'rules') = 'array' THEN (rules - 'rules') = jsonb_build_object('department_defaults', true) AND jsonb_array_length(rules->'rules') <= 6 ELSE false END AND octet_length(rules::text) <= 524288"


def constraint(value):
    op.drop_constraint(
        "ck_gfp_revision_budget", "sys_field_policy_revision", type_="check"
    )
    op.create_check_constraint(
        "ck_gfp_revision_budget", "sys_field_policy_revision", value
    )


def _upgrade_chat():
    op.add_column(
        "ai_message",
        sa.Column(
            "authored_text", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "sys_tenant",
        sa.Column(
            "function_field_defaults",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # The bootstrap tenant is inserted by the first migration even on an
    # empty installation. There is no existing policy to widen in that case.
    op.execute(
        "UPDATE sys_tenant SET function_field_defaults = true WHERE tenant_id = 0 "
        "AND NOT EXISTS (SELECT 1 FROM sys_role WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_user WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_field_policy_head WHERE tenant_id = 0)"
    )
    op.alter_column("sys_tenant", "function_field_defaults", server_default=sa.true())


def _upgrade_departments():
    op.add_column(
        "sys_tenant",
        sa.Column(
            "department_contact_defaults",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.execute(
        "UPDATE sys_tenant SET department_contact_defaults = true WHERE tenant_id = 0 "
        "AND NOT EXISTS (SELECT 1 FROM sys_role WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_user WHERE tenant_id = 0) "
        "AND NOT EXISTS (SELECT 1 FROM sys_field_policy_head WHERE tenant_id = 0)"
    )
    op.alter_column(
        "sys_tenant", "department_contact_defaults", server_default=sa.true()
    )
    constraint(NEW)


def upgrade() -> None:
    _upgrade_chat()
    _upgrade_departments()


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sys_field_policy_revision "
            "WHERE jsonb_typeof(rules) = 'object') OR EXISTS (SELECT 1 FROM sys_tenant "
            "WHERE function_field_defaults OR department_contact_defaults)"
        )
    ):
        raise RuntimeError(
            "Restore the backup containing the corresponding authorization revision"
        )
    constraint(OLD)
    op.drop_column("sys_tenant", "department_contact_defaults")
    op.drop_column("sys_tenant", "function_field_defaults")
    op.drop_column("ai_message", "authored_text")

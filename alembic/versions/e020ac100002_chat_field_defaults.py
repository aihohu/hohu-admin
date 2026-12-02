"""Preserve existing tenant grants and distinguish newly authored chat input."""

import sqlalchemy as sa
from alembic import op

revision = "e020ac100002"
down_revision = "e020ac100001"
branch_labels = depends_on = None


def upgrade():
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


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sys_tenant WHERE function_field_defaults)"
        )
    ):
        raise RuntimeError(
            "Restore the matching authorization backup to preserve tenant field defaults"
        )
    op.drop_column("sys_tenant", "function_field_defaults")
    op.drop_column("ai_message", "authored_text")

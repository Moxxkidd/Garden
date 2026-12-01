"""Save structured service evidence with each network endpoint observation."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("network_observations", sa.Column("service_evidence", sa.JSON(none_as_null=True)))


def downgrade():
    # Pre-v2.5 workers would run frozen service plans as TCP-only observations.
    incompatible = op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM network_previews p, json_each(p.scope, '$.endpoints') e
            WHERE json_extract(e.value, '$.purpose') = 'service'
        )
    """)
    )
    if incompatible:
        raise RuntimeError("0019 无法读取服务观察计划。请从升级前备份恢复。")
    op.drop_column("network_observations", "service_evidence")

"""Keep manual Web-entry references separate from network observations."""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "network_web_links",
        sa.Column("run_id", sa.Integer, primary_key=True),
        sa.Column("position", sa.Integer, primary_key=True),
        sa.Column("entry_id", sa.Integer, sa.ForeignKey("project_entries.id"), primary_key=True),
        sa.Column("entry_origin", sa.String(500), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id", "position"], ["network_observations.run_id", "network_observations.position"]
        ),
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM network_web_links)")):
        raise RuntimeError("0021 无法保存已建立的 Web 入口关联。请从升级前备份恢复。")
    op.drop_table("network_web_links")

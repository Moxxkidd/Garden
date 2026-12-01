"""Keep explicit subject links and scoped owner records with their endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("network_observations", sa.Column("os_subject", sa.JSON(none_as_null=True)))
    op.create_table(
        "network_system_records",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("run_id", sa.Integer, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id", "position"], ["network_observations.run_id", "network_observations.position"]
        ),
        sa.UniqueConstraint(
            "run_id", "position", "content_sha256", name="uq_network_system_record"
        ),
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM network_system_records)")):
        raise RuntimeError("0020 无法保存已导入的系统记录。请从升级前备份恢复。")
    op.drop_table("network_system_records")
    op.drop_column("network_observations", "os_subject")

"""Identify each observation by its position in the frozen endpoint list."""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("network_previews", sa.Column("batch_timeout_seconds", sa.Integer()))
    op.add_column("network_runs", sa.Column("batch_timeout_seconds", sa.Integer()))
    op.add_column("network_runs", sa.Column("remaining_seconds", sa.Float()))
    op.create_table(
        "network_batch_observations",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("network_runs.id"), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(40)),
        sa.Column("evidence_type", sa.String(16)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("observed_at", sa.DateTime(timezone=True)),
        sa.Column("datagrams_sent", sa.Integer()),
        sa.Column("datagrams_received", sa.Integer()),
        sa.Column("dns_rcode", sa.String(16)),
        sa.Column("os_errno", sa.Integer()),
    )
    # 0018 only ran single endpoints. Its observations did not record a claim time.
    op.execute("""
        INSERT INTO network_batch_observations
            (run_id, position, state, reason, evidence_type, observed_at)
        SELECT run_id, 0, state, reason, evidence_type, observed_at FROM network_observations
    """)
    op.drop_table("network_observations")
    op.rename_table("network_batch_observations", "network_observations")


def downgrade():
    # An older engine could mistake a frozen UDP destination for TCP.
    incompatible = op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM network_previews p, json_each(p.scope, '$.endpoints') e
            WHERE json_extract(e.value, '$.protocol') = 'udp'
            UNION ALL
            SELECT 1 FROM network_runs r JOIN network_previews p ON p.id = r.preview_id
            WHERE p.address IS NULL
        )
    """)
    )
    if incompatible:
        raise RuntimeError("0018 无法读取 UDP 计划或批次运行。请从升级前备份恢复。")
    op.create_table(
        "network_single_observations",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("network_runs.id"), primary_key=True),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("evidence_type", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(40), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute("""
        INSERT INTO network_single_observations (run_id, state, reason, evidence_type, observed_at)
        SELECT run_id, state, reason, evidence_type, observed_at FROM network_observations
        WHERE state IN ('open', 'refused', 'unknown')
    """)
    op.drop_table("network_observations")
    op.rename_table("network_single_observations", "network_observations")
    op.drop_column("network_runs", "remaining_seconds")
    op.drop_column("network_runs", "batch_timeout_seconds")
    op.drop_column("network_previews", "batch_timeout_seconds")

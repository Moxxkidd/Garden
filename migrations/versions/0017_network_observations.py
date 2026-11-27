"""Single-endpoint network previews, runs and observations."""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "network_previews",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("environment", sa.String(120), nullable=False),
        sa.Column("location", sa.String(120), nullable=False),
        sa.Column("address", sa.String(45), nullable=False),
        sa.Column("address_family", sa.Integer(), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "network_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "preview_id",
            sa.String(32),
            sa.ForeignKey("network_previews.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "network_observations",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("network_runs.id"), primary_key=True),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("evidence_type", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(40), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("network_observations")
    op.drop_table("network_runs")
    op.drop_table("network_previews")

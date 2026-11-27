"""Retain network source snapshots and frozen scope previews."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "network_sources",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("environment", sa.String(120), nullable=False),
        sa.Column("location", sa.String(120), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("content_sha256", sa.String(64)),
        sa.Column("entries", sa.JSON(), nullable=False),
        sa.Column("dns_queries", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True)),
        sa.Column("imported_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "environment", "name", "kind", "content_sha256", name="uq_network_source_csv"
        ),
    )
    with op.batch_alter_table("network_previews") as batch:
        batch.add_column(sa.Column("scope", sa.JSON(none_as_null=True)))
        batch.alter_column("address", existing_type=sa.String(45), nullable=True)
        batch.alter_column("address_family", existing_type=sa.Integer(), nullable=True)
        batch.alter_column("port", existing_type=sa.Integer(), nullable=True)


def downgrade():
    # Empty and multi-endpoint plans have no representation in 0017 and cannot have runs.
    op.execute("DELETE FROM network_previews WHERE address IS NULL")
    with op.batch_alter_table("network_previews") as batch:
        batch.alter_column("address", existing_type=sa.String(45), nullable=False)
        batch.alter_column("address_family", existing_type=sa.Integer(), nullable=False)
        batch.alter_column("port", existing_type=sa.Integer(), nullable=False)
        batch.drop_column("scope")
    op.drop_table("network_sources")

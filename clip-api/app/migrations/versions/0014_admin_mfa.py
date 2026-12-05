"""Admin TOTP secret on accounts (SEC-004).

Revision ID: 0014_admin_mfa
Revises: 0013_league_hide
Create Date: 2026-11-22

Additive only: one nullable column. No DROP/RENAME.

Was 0012 (revises 0011) when written; main gained 0012_league and 0013_league_hide first, which made two
heads. It now follows them, so the chain has one head again.
"""
import sqlalchemy as sa
from alembic import op

revision = "0014_admin_mfa"
down_revision = "0013_league_hide"      # 0013_league_profile_hidden (#280)
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("mfa_secret", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "mfa_secret")

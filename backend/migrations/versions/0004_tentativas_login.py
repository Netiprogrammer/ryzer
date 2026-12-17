"""Tabela de falhas de login (limite de tentativas por e-mail).

Revision ID: 0004_tentativas_login
Revises: 0003_prazos_disputa
Create Date: 2026-12-17
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_tentativas_login"
down_revision: Union[str, None] = "0003_prazos_disputa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tentativas_login",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("criado_em", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_tentativas_login_email", "tentativas_login", ["email"])
    op.create_index("ix_tentativas_login_criado_em", "tentativas_login", ["criado_em"])


def downgrade() -> None:
    op.drop_table("tentativas_login")

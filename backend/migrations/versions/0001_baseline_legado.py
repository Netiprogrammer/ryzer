"""Baseline: o schema legado (usuarios + projetos), como o create_all criava.

Bancos que já existiam antes do Alembic (ex.: produção no Neon) são
"carimbados" nesta revisão por backend/migracoes.py, sem rodar nada.
Bancos novos passam por aqui e já seguem para a 0002, exercitando o mesmo
caminho de migração de dados que a produção vai percorrer.

Revision ID: 0001_baseline_legado
Revises:
Create Date: 2026-12-16
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_baseline_legado"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# O create_all antigo gravava o NOME do membro do enum (ex.: 'ABERTO').
STATUS_LEGADO = sa.Enum(
    "ABERTO", "AGUARDANDO_PAGAMENTO", "PAGAMENTO_RETIDO", "FINALIZADO", "CANCELADO",
    name="statusprojeto",
)


def upgrade() -> None:
    op.create_table(
        "usuarios",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("nome", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("senha_hash", sa.String(), nullable=False),
    )
    op.create_index("ix_usuarios_id", "usuarios", ["id"])
    op.create_index("ix_usuarios_email", "usuarios", ["email"], unique=True)

    op.create_table(
        "projetos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("titulo", sa.String(), nullable=False),
        sa.Column("valor", sa.Float(), nullable=False),
        sa.Column("categoria", sa.String(), nullable=False),
        sa.Column("cliente_id", sa.Integer(), sa.ForeignKey("usuarios.id"), nullable=True),
        sa.Column("vendedor_id", sa.Integer(), sa.ForeignKey("usuarios.id"), nullable=False),
        sa.Column("status", STATUS_LEGADO, nullable=True),
        sa.Column("data_criacao", sa.DateTime(), nullable=True),
        sa.Column("valor_no_escrow", sa.Float(), nullable=True),
        sa.Column("conteudo_digital", sa.String(), nullable=True),
        sa.Column("codigo_verificacao", sa.String(length=6), nullable=True),
        sa.Column("pix_txid", sa.String(), nullable=True),
        sa.Column("pix_copia_cola", sa.String(), nullable=True),
    )
    op.create_index("ix_projetos_id", "projetos", ["id"])
    op.create_index("ix_projetos_titulo", "projetos", ["titulo"])


def downgrade() -> None:
    op.drop_table("projetos")
    op.drop_table("usuarios")
    if op.get_bind().dialect.name == "postgresql":
        STATUS_LEGADO.drop(op.get_bind(), checkfirst=True)

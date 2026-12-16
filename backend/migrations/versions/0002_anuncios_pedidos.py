"""Separa anúncio de pedido, troca dinheiro float por centavos e cria o histórico.

Antes: uma tabela 'projetos' era ao mesmo tempo o anúncio e a venda (cada
anúncio só podia ser vendido uma vez) e guardava dinheiro em float.
Depois:
  - anuncios        o que está à venda, com estoque e preço em centavos
  - pedidos         cada compra, com o próprio escrow e o preço congelado
  - pedido_eventos  histórico de cada mudança de status (auditoria)

Os dados existentes são copiados (os ids dos anúncios são preservados) e a
tabela 'projetos' é removida. Tudo roda numa transação só: no Postgres, se
qualquer passo falhar, nada muda.

Esta migração não tem volta automática (downgrade): ela transforma dados.
Antes de aplicar em produção, faça um backup — no Neon, crie um branch.

Revision ID: 0002_anuncios_pedidos
Revises: 0001_baseline_legado
Create Date: 2026-12-16
"""
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_anuncios_pedidos"
down_revision: Union[str, None] = "0001_baseline_legado"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATUS_PEDIDO = ("aguardando_pagamento", "pagamento_retido", "finalizado", "cancelado")


def _criar_tabelas() -> None:
    op.create_table(
        "anuncios",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("vendedor_id", sa.Integer(), nullable=False),
        sa.Column("titulo", sa.String(), nullable=False),
        sa.Column("categoria", sa.String(), nullable=False),
        sa.Column("preco_centavos", sa.Integer(), nullable=False),
        sa.Column("estoque", sa.Integer(), nullable=False),
        sa.Column("ativo", sa.Boolean(), nullable=False),
        sa.Column("conteudo_digital", sa.String(), nullable=True),
        sa.Column("criado_em", sa.DateTime(), nullable=False),
        sa.CheckConstraint("estoque >= 0", name="ck_anuncios_estoque_nao_negativo"),
        sa.CheckConstraint("preco_centavos > 0", name="ck_anuncios_preco_positivo"),
        sa.ForeignKeyConstraint(["vendedor_id"], ["usuarios.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_anuncios_id", "anuncios", ["id"])
    op.create_index("ix_anuncios_titulo", "anuncios", ["titulo"])
    op.create_index("ix_anuncios_vendedor_id", "anuncios", ["vendedor_id"])

    op.create_table(
        "pedidos",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("anuncio_id", sa.Integer(), nullable=False),
        sa.Column("comprador_id", sa.Integer(), nullable=False),
        sa.Column("vendedor_id", sa.Integer(), nullable=False),
        sa.Column("valor_centavos", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(*STATUS_PEDIDO, name="ck_pedidos_status", native_enum=False,
                    create_constraint=True, length=30),
            nullable=False,
        ),
        sa.Column("pix_txid", sa.String(length=64), nullable=True),
        sa.Column("pix_copia_cola", sa.String(), nullable=True),
        sa.Column("codigo_verificacao", sa.String(length=6), nullable=True),
        sa.Column("criado_em", sa.DateTime(), nullable=False),
        sa.Column("atualizado_em", sa.DateTime(), nullable=False),
        sa.CheckConstraint("valor_centavos > 0", name="ck_pedidos_valor_positivo"),
        sa.ForeignKeyConstraint(["anuncio_id"], ["anuncios.id"]),
        sa.ForeignKeyConstraint(["comprador_id"], ["usuarios.id"]),
        sa.ForeignKeyConstraint(["vendedor_id"], ["usuarios.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("pix_txid"),
    )
    op.create_index("ix_pedidos_id", "pedidos", ["id"])
    op.create_index("ix_pedidos_anuncio_id", "pedidos", ["anuncio_id"])
    op.create_index("ix_pedidos_comprador_id", "pedidos", ["comprador_id"])
    op.create_index("ix_pedidos_vendedor_id", "pedidos", ["vendedor_id"])
    op.create_index("ix_pedidos_status", "pedidos", ["status"])

    op.create_table(
        "pedido_eventos",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("pedido_id", sa.Integer(), nullable=False),
        sa.Column("de_status", sa.String(length=30), nullable=True),
        sa.Column("para_status", sa.String(length=30), nullable=False),
        sa.Column("ator_id", sa.Integer(), nullable=True),
        sa.Column("criado_em", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["ator_id"], ["usuarios.id"]),
        sa.ForeignKeyConstraint(["pedido_id"], ["pedidos.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pedido_eventos_pedido_id", "pedido_eventos", ["pedido_id"])


# Mesmo teto da API (R$ 1.000.000,00). Também mantém o valor dentro de um
# INTEGER de 32 bits do Postgres (máx. 2.147.483.647 centavos).
_MAX_CENTAVOS = 100_000_000


def _centavos(valor) -> int | None:
    """
    float legado -> centavos, arredondando ao centavo (4299.9 -> 429990).
    Devolve None para valores que não são um preço válido: nulo, NaN,
    infinito, zero/negativo ou acima do teto — a API antiga chegou a aceitar
    alguns deles antes de existir validação.
    """
    if valor is None:
        return None
    try:
        d = Decimal(str(valor))
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    centavos = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if centavos <= 0 or centavos > _MAX_CENTAVOS:
        return None
    return centavos


def _copiar_dados_legados(conn) -> None:
    colunas = {c["name"] for c in sa.inspect(conn).get_columns("projetos")}

    def col(nome: str) -> str:
        # Bancos criados por versões antigas podem não ter todas as colunas
        # (o create_all nunca adiciona coluna nova a tabela existente).
        return nome if nome in colunas else f"NULL AS {nome}"

    linhas = conn.execute(sa.text(
        "SELECT id, titulo, valor, vendedor_id, cliente_id, status, "
        f"{col('categoria')}, {col('data_criacao')}, {col('conteudo_digital')}, "
        f"{col('codigo_verificacao')}, {col('pix_txid')}, {col('pix_copia_cola')} "
        "FROM projetos ORDER BY id"
    )).mappings().all()

    # Reflete as tabelas recém-criadas (com chave primária), para o INSERT
    # devolver o id gerado do pedido.
    meta = sa.MetaData()
    anuncios = sa.Table("anuncios", meta, autoload_with=conn)
    pedidos = sa.Table("pedidos", meta, autoload_with=conn)
    eventos = sa.Table("pedido_eventos", meta, autoload_with=conn)

    agora = datetime.now(timezone.utc).replace(tzinfo=None)  # o projeto guarda datas em UTC
    for p in linhas:
        status = (str(p["status"]) if p["status"] is not None else "ABERTO").lower()
        if status.startswith("statusprojeto."):
            status = status.split(".", 1)[1]
        criado_em = p["data_criacao"] or agora
        if isinstance(criado_em, str):
            # No SQLite, um SELECT em texto puro devolve a data como string.
            criado_em = datetime.fromisoformat(criado_em)
        preco = _centavos(p["valor"])

        preco_valido = preco is not None
        vira_pedido = (
            preco_valido and p["cliente_id"] is not None
            and status in STATUS_PEDIDO and status != "cancelado"
        )
        if status == "cancelado":
            ativo, estoque = False, 0
        elif vira_pedido:
            ativo, estoque = True, 0  # a única unidade já foi vendida/reservada
        else:
            ativo, estoque = True, 1  # ainda à venda (inclui Pix pendente sem comprador)
        if not preco_valido:
            # Preço inválido gravado antes da validação existir: o anúncio é
            # preservado, mas desativado e fora da vitrine (o 1 centavo só
            # satisfaz a CHECK constraint e nunca vira venda). Uma venda com
            # esse preço NÃO vira pedido: inventar um valor contaminaria o
            # saldo do vendedor. Fica registrado no log para revisão manual.
            print(f"⚠️  Migração 0002: projeto {p['id']} com valor inválido ({p['valor']!r}); "
                  f"anúncio desativado e venda (status {status}) não migrada.")
            preco, ativo, estoque = 1, False, 0

        conn.execute(anuncios.insert().values(
            id=p["id"], vendedor_id=p["vendedor_id"], titulo=p["titulo"],
            categoria=p["categoria"] or "geral", preco_centavos=preco, estoque=estoque,
            ativo=ativo, conteudo_digital=p["conteudo_digital"], criado_em=criado_em,
        ))

        if vira_pedido:
            res = conn.execute(pedidos.insert().values(
                anuncio_id=p["id"], comprador_id=p["cliente_id"], vendedor_id=p["vendedor_id"],
                valor_centavos=preco, status=status, pix_txid=p["pix_txid"],
                pix_copia_cola=p["pix_copia_cola"], codigo_verificacao=p["codigo_verificacao"],
                criado_em=criado_em, atualizado_em=agora,
            ))
            conn.execute(eventos.insert().values(
                pedido_id=res.inserted_primary_key[0], de_status=None,
                para_status=status, ator_id=None, criado_em=agora,
            ))

    if conn.dialect.name == "postgresql" and linhas:
        # Inserimos anúncios com id explícito: a sequência do SERIAL precisa
        # andar junto, senão o próximo anúncio criado colide com um id antigo.
        conn.execute(sa.text(
            "SELECT setval(pg_get_serial_sequence('anuncios', 'id'), "
            "(SELECT MAX(id) FROM anuncios))"
        ))


def upgrade() -> None:
    _criar_tabelas()
    conn = op.get_bind()
    if "projetos" in sa.inspect(conn).get_table_names():
        _copiar_dados_legados(conn)
        op.drop_table("projetos")
    if conn.dialect.name == "postgresql":
        op.execute("DROP TYPE IF EXISTS statusprojeto")


def downgrade() -> None:
    raise RuntimeError(
        "A migração 0002 transforma dados e não tem volta automática. "
        "Restaure o backup (ou o branch do Neon) feito antes de aplicá-la."
    )

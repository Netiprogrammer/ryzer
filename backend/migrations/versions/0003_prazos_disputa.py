"""Escrow completo: prazos (expiração do Pix, liberação automática), disputa e estorno.

- pedidos: pix_expira_em, pago_em, liberar_ate (+ índices para o processador de prazos)
- pedido_eventos: motivo (por que cada transição aconteceu) e ator_papel
  (comprador, vendedor, sistema ou mediacao)
- usuarios: is_admin (quem pode mediar disputas; desligado para todos)
- status do pedido aceita dois estados novos: em_disputa e estornado

Datas passam a ser guardadas em UTC. Até aqui o código gravava datetime.now(),
a hora LOCAL do servidor; as datas existentes são convertidas para UTC usando o
fuso do servidor que roda a migração (o mesmo que as gravou). No Render (UTC)
a conversão não muda nada; numa máquina em Manaus, soma 4 horas.

Pedidos que já existiam recebem prazos coerentes:
- aguardando pagamento: expira 30 min após a criação (os antigos vão expirar
  na primeira varredura e devolver a unidade ao estoque — antes ficavam presos
  para sempre);
- pagos e em escrow: o comprador ganha o prazo completo (7 dias) a partir de
  agora para liberar ou abrir disputa, em vez de um prazo retroativo.

Revision ID: 0003_prazos_disputa
Revises: 0002_anuncios_pedidos
Create Date: 2026-12-16
"""
from datetime import datetime, timedelta, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_prazos_disputa"
down_revision: Union[str, None] = "0002_anuncios_pedidos"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATUS_ANTIGOS = ("aguardando_pagamento", "pagamento_retido", "finalizado", "cancelado")
STATUS_NOVOS = STATUS_ANTIGOS + ("em_disputa", "estornado")
PIX_EXPIRA = timedelta(minutes=30)
LIBERACAO_AUTOMATICA = timedelta(days=7)


def _check_status(valores) -> str:
    return "status IN (" + ", ".join(f"'{v}'" for v in valores) + ")"


def _trocar_check_do_status(valores) -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("ck_pedidos_status", "pedidos", type_="check")
        op.create_check_constraint("ck_pedidos_status", "pedidos", _check_status(valores))
    else:
        # SQLite não altera CHECK: o modo batch recria a tabela com a regra nova.
        with op.batch_alter_table("pedidos", recreate="always") as batch:
            batch.drop_constraint("ck_pedidos_status", type_="check")
            batch.create_check_constraint("ck_pedidos_status", _check_status(valores))


# Colunas de data gravadas com datetime.now() antes desta migração.
COLUNAS_DE_DATA = {
    "anuncios": ("criado_em",),
    "pedidos": ("criado_em", "atualizado_em"),
    "pedido_eventos": ("criado_em",),
}


def _deslocamento_local() -> timedelta:
    """Diferença entre a hora local deste servidor e UTC (ex.: -4h em Manaus)."""
    return datetime.now().astimezone().utcoffset() or timedelta(0)


def _converter_datas(conn, sentido: int) -> None:
    """sentido=+1: hora local -> UTC (upgrade); sentido=-1: UTC -> hora local (downgrade)."""
    deslocamento = _deslocamento_local()
    if not deslocamento:
        return
    meta = sa.MetaData()
    for tabela, colunas in COLUNAS_DE_DATA.items():
        t = sa.Table(tabela, meta, autoload_with=conn)
        for linha in conn.execute(sa.select(t.c.id, *(t.c[c] for c in colunas))).all():
            novos = {c: v - sentido * deslocamento for c, v in zip(colunas, linha[1:], strict=True) if v is not None}
            if novos:
                conn.execute(t.update().where(t.c.id == linha.id).values(**novos))


def upgrade() -> None:
    _converter_datas(op.get_bind(), +1)

    with op.batch_alter_table("usuarios") as batch:
        batch.add_column(sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()))

    with op.batch_alter_table("pedido_eventos") as batch:
        batch.add_column(sa.Column("motivo", sa.String(length=500), nullable=True))
        batch.add_column(sa.Column("ator_papel", sa.String(length=20), nullable=True))
    # Papel dos eventos que já existiam: sem ator = sistema (inclui os criados
    # pela migração 0002); ator igual ao vendedor do pedido = vendedor; senão comprador.
    op.execute(
        "UPDATE pedido_eventos SET ator_papel = CASE "
        "WHEN ator_id IS NULL THEN 'sistema' "
        "WHEN ator_id = (SELECT vendedor_id FROM pedidos WHERE pedidos.id = pedido_eventos.pedido_id) THEN 'vendedor' "
        "ELSE 'comprador' END"
    )
    with op.batch_alter_table("pedido_eventos") as batch:
        batch.alter_column("ator_papel", existing_type=sa.String(length=20), nullable=False)

    with op.batch_alter_table("pedidos") as batch:
        batch.add_column(sa.Column("pix_expira_em", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("pago_em", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("liberar_ate", sa.DateTime(), nullable=True))
    op.create_index("ix_pedidos_pix_expira_em", "pedidos", ["pix_expira_em"])
    op.create_index("ix_pedidos_liberar_ate", "pedidos", ["liberar_ate"])

    _trocar_check_do_status(STATUS_NOVOS)

    # Prazos para os pedidos que já existiam.
    conn = op.get_bind()
    pedidos = sa.Table("pedidos", sa.MetaData(), autoload_with=conn)
    agora = datetime.now(timezone.utc).replace(tzinfo=None)  # o projeto guarda datas em UTC
    pendentes = conn.execute(
        sa.select(pedidos.c.id, pedidos.c.criado_em).where(pedidos.c.status == "aguardando_pagamento")
    ).all()
    for pid, criado_em in pendentes:
        conn.execute(pedidos.update().where(pedidos.c.id == pid).values(pix_expira_em=criado_em + PIX_EXPIRA))
    conn.execute(
        pedidos.update()
        .where(pedidos.c.status == "pagamento_retido")
        .values(pago_em=pedidos.c.atualizado_em, liberar_ate=agora + LIBERACAO_AUTOMATICA)
    )


def downgrade() -> None:
    conn = op.get_bind()
    novos = conn.execute(sa.text(
        "SELECT COUNT(*) FROM pedidos WHERE status IN ('em_disputa', 'estornado')"
    )).scalar_one()
    if novos:
        raise RuntimeError(
            f"Há {novos} pedido(s) em disputa ou estornados, estados que não existem na "
            "versão anterior. Resolva-os (ou restaure um backup) antes de voltar."
        )
    _trocar_check_do_status(STATUS_ANTIGOS)
    _converter_datas(conn, -1)
    op.drop_index("ix_pedidos_liberar_ate", table_name="pedidos")
    op.drop_index("ix_pedidos_pix_expira_em", table_name="pedidos")
    with op.batch_alter_table("pedidos") as batch:
        batch.drop_column("liberar_ate")
        batch.drop_column("pago_em")
        batch.drop_column("pix_expira_em")
    with op.batch_alter_table("pedido_eventos") as batch:
        batch.drop_column("ator_papel")
        batch.drop_column("motivo")
    with op.batch_alter_table("usuarios") as batch:
        batch.drop_column("is_admin")

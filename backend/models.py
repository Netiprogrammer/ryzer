import enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    false,
)
from sqlalchemy import (
    Enum as SQLEnum,
)
from sqlalchemy.orm import relationship

from .database import Base
from .tempo import agora_utc

# =========================================================
# BLOCO 1: STATUS DO PEDIDO (REGRAS DO ESCROW)
# =========================================================

class StatusPedido(enum.Enum):
    """
    Estados de um PEDIDO (uma compra). O anúncio em si não tem mais esses
    estados: ele só fica ativo/inativo e tem estoque. Assim um mesmo anúncio
    pode ser vendido várias vezes, e cada venda tem o seu próprio escrow.
    """
    AGUARDANDO_PAGAMENTO = "aguardando_pagamento"  # Pix gerado, esperando confirmação.
    PAGAMENTO_RETIDO = "pagamento_retido"          # Comprador pagou; o dinheiro está travado com o Ryzer.
    EM_DISPUTA = "em_disputa"                      # Comprador contestou; o dinheiro segue travado até a mediação.
    FINALIZADO = "finalizado"                      # Dinheiro liberado ao vendedor (fim feliz).
    CANCELADO = "cancelado"                        # Não foi pago (cancelado ou Pix expirado); estoque devolvido.
    ESTORNADO = "estornado"                        # Foi pago e o dinheiro voltou ao comprador.


# Transições permitidas da máquina de estados do escrow. Qualquer mudança de
# status passa por crud._transicionar, que consulta este mapa: assim não
# existe caminho "escondido" (ex.: ir de aguardando direto para finalizado).
#
#   aguardando_pagamento --pagou--> pagamento_retido --liberou/prazo--> finalizado
#          |                              |      ^
#   cancelou/expirou                disputa|      |mediação: vendedor tem razão
#          v                              v      |
#      cancelado                       em_disputa -+--mediação: comprador tem razão--> estornado
#                         pagamento_retido --vendedor reembolsa--> estornado
#
# Repare: não existe saída de "pago" para "cancelado". Depois que o dinheiro
# entrou, a única forma de desfazer é o ESTORNO, que é um evento diferente
# (dinheiro devolvido) e fica registrado como tal.
TRANSICOES_PERMITIDAS: dict[StatusPedido, set[StatusPedido]] = {
    StatusPedido.AGUARDANDO_PAGAMENTO: {StatusPedido.PAGAMENTO_RETIDO, StatusPedido.CANCELADO},
    StatusPedido.PAGAMENTO_RETIDO: {StatusPedido.FINALIZADO, StatusPedido.EM_DISPUTA, StatusPedido.ESTORNADO},
    StatusPedido.EM_DISPUTA: {StatusPedido.FINALIZADO, StatusPedido.ESTORNADO},
    StatusPedido.FINALIZADO: set(),
    StatusPedido.CANCELADO: set(),
    StatusPedido.ESTORNADO: set(),
}

# Estados finais: nada mais acontece com o pedido.
STATUS_FINAIS = {s for s, destinos in TRANSICOES_PERMITIDAS.items() if not destinos}


def _status_enum(nome: str) -> SQLEnum:
    """
    Guarda o status como texto ('pagamento_retido') com uma CHECK constraint,
    em vez de um tipo ENUM nativo do Postgres. Motivo: adicionar um estado
    novo (ex.: 'em_disputa', na Fase 2) vira só uma migração simples, sem o
    ALTER TYPE do Postgres, e o mesmo schema funciona no SQLite dos testes.
    """
    return SQLEnum(
        StatusPedido,
        name=nome,
        native_enum=False,
        create_constraint=True,
        length=30,
        values_callable=lambda e: [m.value for m in e],
    )


# =========================================================
# BLOCO 2: TABELA DE USUÁRIOS
# =========================================================

class Usuario(Base):
    """
    Aqui eu guardo todo mundo: quem compra e quem vende.
    Um mesmo usuário pode ser vendedor em um anúncio e comprador em outro.
    """
    __tablename__ = "usuarios"

    id = Column(Integer, primary_key=True, index=True)
    nome = Column(String, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)

    # IMPORTANTE: Nunca guardo senha pura, apenas o hash gerado no security.py
    senha_hash = Column(String, nullable=False)

    # Pode mediar disputas. Só é ligado por fora da API (python -m backend.admin
    # promover <email>, ou um UPDATE no banco): o cadastro é aberto e não
    # verifica e-mail, então nenhum dado que o usuário digita pode dar esse poder.
    is_admin = Column(Boolean, nullable=False, default=False, server_default=false())

    anuncios = relationship("Anuncio", back_populates="vendedor")
    compras = relationship("Pedido", foreign_keys="[Pedido.comprador_id]", back_populates="comprador")


# =========================================================
# BLOCO 3: ANÚNCIOS (O QUE ESTÁ À VENDA)
# =========================================================

class Anuncio(Base):
    """
    O produto na vitrine. Antes, anúncio e venda eram a mesma linha (tabela
    'projetos'): cada anúncio só podia ser vendido uma vez e não sobrava
    histórico. Agora o anúncio tem estoque e cada compra vira um Pedido.
    """
    __tablename__ = "anuncios"
    __table_args__ = (
        CheckConstraint("preco_centavos > 0", name="ck_anuncios_preco_positivo"),
        CheckConstraint("estoque >= 0", name="ck_anuncios_estoque_nao_negativo"),
    )

    id = Column(Integer, primary_key=True, index=True)
    vendedor_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)
    titulo = Column(String, index=True, nullable=False)
    categoria = Column(String, nullable=False, default="geral")

    # Preço em CENTAVOS (inteiro). Veja backend/dinheiro.py.
    preco_centavos = Column(Integer, nullable=False)

    # Quantas unidades ainda podem ser vendidas. O checkout reserva uma
    # unidade (estoque - 1) dentro de uma transação com lock na linha.
    estoque = Column(Integer, nullable=False, default=1)
    ativo = Column(Boolean, nullable=False, default=True)

    # O que o comprador recebe (link, chave, instruções). Só é exibido para
    # quem comprou, e só depois que o pagamento é liberado.
    conteudo_digital = Column(String, nullable=True)
    criado_em = Column(DateTime, default=agora_utc, nullable=False)

    vendedor = relationship("Usuario", back_populates="anuncios")
    pedidos = relationship("Pedido", back_populates="anuncio")


# =========================================================
# BLOCO 4: PEDIDOS (CADA COMPRA, COM SEU PRÓPRIO ESCROW)
# =========================================================

class Pedido(Base):
    __tablename__ = "pedidos"
    __table_args__ = (
        CheckConstraint("valor_centavos > 0", name="ck_pedidos_valor_positivo"),
    )

    id = Column(Integer, primary_key=True, index=True)
    anuncio_id = Column(Integer, ForeignKey("anuncios.id"), nullable=False, index=True)
    comprador_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)
    # Copiado do anúncio: consultas de vendas/ranking por vendedor não
    # precisam de JOIN com anúncios.
    vendedor_id = Column(Integer, ForeignKey("usuarios.id"), nullable=False, index=True)

    # Preço congelado no momento da compra: se o vendedor mudar o preço do
    # anúncio depois, o pedido continua com o valor que o comprador aceitou.
    valor_centavos = Column(Integer, nullable=False)

    status = Column(_status_enum("ck_pedidos_status"), nullable=False,
                    default=StatusPedido.AGUARDANDO_PAGAMENTO, index=True)

    # PIX (simulado): nenhum dinheiro real circula. O txid é único para que,
    # na Fase 2, o webhook do "gateway" ache o pedido de forma idempotente.
    pix_txid = Column(String(64), unique=True, nullable=True)
    pix_copia_cola = Column(String, nullable=True)

    # Segredo de 6 dígitos que o comprador usa para liberar o pagamento.
    codigo_verificacao = Column(String(6), nullable=True)

    criado_em = Column(DateTime, default=agora_utc, nullable=False)
    atualizado_em = Column(DateTime, default=agora_utc, onupdate=agora_utc, nullable=False)

    # Prazos (Fase 2). Indexados porque o processador de prazos procura por
    # eles a cada minuto.
    pix_expira_em = Column(DateTime, nullable=True, index=True)  # até quando o Pix pode ser pago
    pago_em = Column(DateTime, nullable=True)
    liberar_ate = Column(DateTime, nullable=True, index=True)    # depois disso, liberação automática

    anuncio = relationship("Anuncio", back_populates="pedidos")
    comprador = relationship("Usuario", foreign_keys=[comprador_id], back_populates="compras")
    vendedor = relationship("Usuario", foreign_keys=[vendedor_id])
    eventos = relationship("PedidoEvento", back_populates="pedido", order_by="PedidoEvento.id")


class TentativaLogin(Base):
    """
    Cada login com senha errada vira uma linha. Fica no banco (e não na
    memória do processo) porque são 4 workers: um contador em memória seria
    dividido por 4 e zerado a cada deploy. Linhas antigas são apagadas pelo
    processador em segundo plano.
    """
    __tablename__ = "tentativas_login"

    id = Column(Integer, primary_key=True)
    email = Column(String, nullable=False, index=True)  # sempre minúsculo
    criado_em = Column(DateTime, default=agora_utc, nullable=False, index=True)


class PedidoEvento(Base):
    """
    Histórico (trilha de auditoria) de cada mudança de status de um pedido:
    de onde veio, para onde foi, quem fez e quando. É também a base para a
    arquitetura orientada a eventos das próximas fases.
    """
    __tablename__ = "pedido_eventos"

    id = Column(Integer, primary_key=True)
    pedido_id = Column(Integer, ForeignKey("pedidos.id"), nullable=False, index=True)
    de_status = Column(String(30), nullable=True)  # None = pedido acabou de nascer
    para_status = Column(String(30), nullable=False)
    ator_id = Column(Integer, ForeignKey("usuarios.id"), nullable=True)  # None = o próprio sistema
    # Papel de quem agiu: comprador, vendedor, sistema ou mediacao. Gravado na
    # hora da transição (nunca deduzido do texto do motivo, que é digitado
    # pelo usuário e poderia fingir ser a mediação).
    ator_papel = Column(String(20), nullable=False)
    # Por que aconteceu: "pix_expirado", "liberacao_automatica", o texto da
    # disputa, a justificativa do estorno, a decisão da mediação...
    motivo = Column(String(500), nullable=True)
    criado_em = Column(DateTime, default=agora_utc, nullable=False)

    pedido = relationship("Pedido", back_populates="eventos")

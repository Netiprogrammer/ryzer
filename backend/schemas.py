import re
from enum import Enum
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.dinheiro import VALOR_MAX_REAIS, reais_para_centavos
from backend.tempo import DataHora

# Categorias que a vitrine conhece (o front tem um ícone por categoria).
# "geral" é o valor padrão antigo, mantido pra não quebrar anúncios existentes.
Categoria = Literal["hardware", "perifericos", "computadores", "software", "geral"]

# Validação simples de e-mail (sem dependência extra): algo@dominio.tld.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# O bcrypt só considera os primeiros 72 bytes da senha; limitar o tamanho
# evita senhas "truncadas em silêncio" e entradas absurdamente grandes.
SENHA_MIN, SENHA_MAX = 6, 72

# Teto de preço: evita valores como 1e308 que estouram a formatação/contas.
VALOR_MAX = VALOR_MAX_REAIS

# =========================================================
# BLOCO 1: OPÇÕES PADRONIZADAS (ENUM)
# =========================================================

class StatusPedidoSchema(str, Enum):
    """Estados de um pedido (espelho de models.StatusPedido para a API)."""
    AGUARDANDO_PAGAMENTO = "aguardando_pagamento"
    PAGAMENTO_RETIDO = "pagamento_retido"
    EM_DISPUTA = "em_disputa"
    FINALIZADO = "finalizado"
    CANCELADO = "cancelado"
    ESTORNADO = "estornado"

# =========================================================
# BLOCO 2: CONTRATOS DE USUÁRIO
# =========================================================

def normalizar_email(valor: str) -> str:
    """Tira espaços e põe em minúsculas, pra 'Ana@x.com' e 'ana@x.com' serem a mesma conta."""
    return valor.strip().lower()


class UsuarioBase(BaseModel):
    # O básico que todo usuário tem que ter
    nome: str = Field(min_length=1, max_length=80)
    email: str = Field(max_length=254)

    @field_validator("nome")
    @classmethod
    def _nome_sem_espacos_nas_pontas(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("O nome não pode ficar em branco.")
        return v

    @field_validator("email")
    @classmethod
    def _email_valido(cls, v: str) -> str:
        v = normalizar_email(v)
        if not _EMAIL_RE.match(v):
            raise ValueError("E-mail inválido.")
        return v

class UsuarioCreate(UsuarioBase):
    # Na hora de criar, eu exijo a senha em texto puro (depois o CRUD faz o hash)
    senha: str = Field(min_length=SENHA_MIN, max_length=SENHA_MAX)

class UsuarioLogin(BaseModel):
    # O que o cara digita na tela de login. Aqui não exigimos o tamanho mínimo
    # da senha (contas antigas/de demonstração podem ter regras diferentes),
    # só normalizamos o e-mail e limitamos o tamanho.
    email: str = Field(max_length=254)
    senha: str = Field(max_length=256)

    @field_validator("email")
    @classmethod
    def _email_normalizado(cls, v: str) -> str:
        return normalizar_email(v)

class Usuario(UsuarioBase):
    # O que o sistema devolve: aqui eu já mando o ID do banco
    id: int

    # Isso aqui permite que o Pydantic leia os dados direto do SQLAlchemy (models)
    model_config = ConfigDict(from_attributes=True)

# =========================================================
# BLOCO 3: CONTRATOS DE ANÚNCIOS ("projetos" na URL, por compatibilidade)
# =========================================================
# Dinheiro: na API o valor continua em reais ("valor": 19.9), para não
# quebrar quem já consome a API. Por dentro tudo é centavos (int) — veja
# backend/dinheiro.py. As respostas também trazem "valor_centavos", que é o
# campo exato e o recomendado para novos clientes.

ESTOQUE_MAX = 10_000


class ProjetoCreate(BaseModel):
    """Entrada para publicar um anúncio. O vendedor é sempre o usuário do token."""
    titulo: str = Field(min_length=3, max_length=120)
    # allow_inf_nan=False barra NaN/Infinity (o JSON do Python aceita esses
    # literais); gt=0 barra preço zero/negativo; le=VALOR_MAX barra 1e308.
    valor: float = Field(gt=0, le=VALOR_MAX, allow_inf_nan=False)
    categoria: Categoria = "geral"
    conteudo_digital: str = Field(min_length=1, max_length=2000)
    estoque: int = Field(1, ge=1, le=ESTOQUE_MAX)

    @field_validator("titulo", "conteudo_digital")
    @classmethod
    def _sem_espacos_nas_pontas(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Campo não pode ficar em branco.")
        return v

    @field_validator("valor")
    @classmethod
    def _no_maximo_dois_decimais(cls, v: float) -> float:
        # Recusa 10.999 em vez de arredondar em silêncio para 11,00.
        reais_para_centavos(v)
        return v

    @property
    def preco_centavos(self) -> int:
        return reais_para_centavos(self.valor)


class ProjetoVitrine(BaseModel):
    """
    O que qualquer visitante pode ver de um anúncio. De propósito não inclui
    conteúdo digital nem dados de compradores.
    """
    id: int
    titulo: str
    valor: float
    valor_centavos: int
    categoria: str
    estoque: int
    vendedor_id: int
    vendedor_nome: str
    data_criacao: Optional[DataHora] = None


class AnuncioDoVendedor(BaseModel):
    """Visão do próprio vendedor sobre um anúncio seu (painel)."""
    id: int
    titulo: str
    valor: float
    valor_centavos: int
    categoria: str
    estoque: int
    ativo: bool
    vendas_finalizadas: int
    em_escrow: int
    aguardando_pagamento: int
    data_criacao: Optional[DataHora] = None


# =========================================================
# BLOCO 3.1: PEDIDOS, PIX (SIMULADO) E ESCROW
# =========================================================

class PixCobranca(BaseModel):
    """
    O que devolvo quando o comprador inicia o checkout: o pedido criado e os
    dados pra ele "pagar" (QR code + copia-e-cola). É tudo simulado — nenhum
    dinheiro real circula, não tem gateway de pagamento por trás.
    """
    pedido_id: int
    projeto_id: int
    valor: float
    valor_centavos: int
    pix_txid: str
    pix_copia_cola: str
    qr_code_base64: str
    status: StatusPedidoSchema


class PedidoComprador(BaseModel):
    """
    Um pedido visto pelo próprio comprador ("/usuarios/{id}/pedidos", que
    confere que quem pergunta é o dono). Traz o código de liberação do escrow
    e o Pix pendente, para ele conseguir pagar/liberar depois.

    O 'conteudo_digital' só é preenchido depois que o pagamento é liberado
    (status "finalizado") — antes disso o escrow não faria sentido.
    """
    id: int
    projeto_id: int
    titulo: str
    valor: float
    valor_centavos: int
    status: StatusPedidoSchema
    codigo_verificacao: Optional[str] = None
    pix_copia_cola: Optional[str] = None
    conteudo_digital: Optional[str] = None
    data_criacao: Optional[DataHora] = None
    # Prazos: até quando o Pix pode ser pago, e até quando o comprador pode
    # liberar/abrir disputa antes da liberação automática.
    pix_expira_em: Optional[DataHora] = None
    liberar_ate: Optional[DataHora] = None


class EventoPedido(BaseModel):
    """Uma linha do histórico. O ator é um papel, não um id (não expõe ninguém)."""
    de_status: Optional[str] = None
    para_status: str
    ator: Literal["comprador", "vendedor", "sistema", "mediacao"]
    motivo: Optional[str] = None
    criado_em: DataHora


class PedidoDetalhe(BaseModel):
    """Pedido com histórico completo (para comprador, vendedor ou mediação)."""
    id: int
    projeto_id: int
    titulo: str
    valor: float
    valor_centavos: int
    status: StatusPedidoSchema
    data_criacao: Optional[DataHora] = None
    pix_expira_em: Optional[DataHora] = None
    pago_em: Optional[DataHora] = None
    liberar_ate: Optional[DataHora] = None
    historico: List[EventoPedido]


class VendaDoVendedor(BaseModel):
    """
    Uma venda vista pelo vendedor. De propósito NÃO traz o código de
    verificação (com ele o vendedor liberaria o próprio pagamento) nem o
    e-mail do comprador.
    """
    id: int
    projeto_id: int
    titulo: str
    valor: float
    valor_centavos: int
    status: StatusPedidoSchema
    comprador_nome: str
    data_criacao: Optional[DataHora] = None
    liberar_ate: Optional[DataHora] = None
    motivo_disputa: Optional[str] = None


class Motivo(BaseModel):
    """Justificativa de uma disputa ou de um reembolso."""
    motivo: str = Field(min_length=5, max_length=500)

    @field_validator("motivo")
    @classmethod
    def _sem_espacos_nas_pontas(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 5:
            raise ValueError("Explique em pelo menos 5 caracteres.")
        return v


class ResolucaoDisputa(Motivo):
    decisao: Literal["liberar_vendedor", "estornar_comprador"]


class PedidoLiberado(BaseModel):
    """Resposta da liberação do pagamento: o comprador recebe o conteúdo."""
    id: int
    projeto_id: int
    titulo: str
    valor: float
    valor_centavos: int
    status: StatusPedidoSchema
    conteudo_digital: Optional[str] = None


# =========================================================
# BLOCO 4: VALIDAÇÃO DE SEGURANÇA
# =========================================================

class ValidarCodigo(BaseModel):
    """
    Esse é o contrato para a liberação: o comprador precisa
    enviar exatamente um campo chamado 'codigo' com os 6 dígitos.
    """
    codigo: str = Field(min_length=1, max_length=32)


class ResultadoBusca(BaseModel):
    itens: List[ProjetoVitrine]
    total: int
    pagina: int
    paginas: int
    por_pagina: int
    # Contagem por categoria (respeita busca e faixa de preço, mas não o filtro
    # de categoria) — alimenta os números ao lado de cada filtro.
    categorias: dict[str, int]
    preco_min: Optional[float] = None
    preco_max: Optional[float] = None

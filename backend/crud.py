import base64
import secrets
import uuid
from io import BytesIO

import qrcode
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, joinedload

from backend import models, schemas, security
from backend.dinheiro import centavos_para_reais

StatusPedido = models.StatusPedido


class TransicaoInvalida(Exception):
    """Tentativa de mudar o status de um pedido por um caminho não permitido."""


# USUÁRIOS
def get_usuario_by_email(db: Session, email: str):
    # Comparação sem diferenciar maiúsculas/minúsculas: contas antigas que
    # foram salvas com letras maiúsculas continuam achando o login, e novas
    # contas não conseguem duplicar o mesmo e-mail só mudando a caixa.
    return db.query(models.Usuario).filter(
        func.lower(models.Usuario.email) == email.strip().lower()
    ).first()

def get_usuario_by_id(db: Session, usuario_id: int):
    return db.query(models.Usuario).filter(models.Usuario.id == usuario_id).first()

def create_usuario(db: Session, usuario: schemas.UsuarioCreate):
    senha_protegida = security.gerar_senha_hash(usuario.senha)
    db_usuario = models.Usuario(
        nome=usuario.nome,
        email=usuario.email,
        senha_hash=senha_protegida
    )
    db.add(db_usuario)
    db.commit()
    db.refresh(db_usuario)
    return db_usuario


# =========================================================
# ANÚNCIOS
# =========================================================

def create_anuncio(db: Session, anuncio: schemas.ProjetoCreate, vendedor_id: int) -> models.Anuncio:
    """
    vendedor_id vem sempre do usuário autenticado (nunca de um campo que o
    cliente poderia forjar no corpo da requisição) — é a rota em main.py
    quem garante isso antes de chamar essa função.
    """
    db_anuncio = models.Anuncio(
        titulo=anuncio.titulo,
        preco_centavos=anuncio.preco_centavos,
        categoria=anuncio.categoria,
        vendedor_id=vendedor_id,
        conteudo_digital=anuncio.conteudo_digital,
        estoque=anuncio.estoque,
        ativo=True,
    )
    db.add(db_anuncio)
    db.commit()
    db.refresh(db_anuncio)
    return db_anuncio


def get_anuncio_by_id(db: Session, anuncio_id: int):
    return db.query(models.Anuncio).filter(models.Anuncio.id == anuncio_id).first()


def _a_venda(consulta):
    """Filtro único do que aparece na vitrine: ativo e com estoque."""
    A = models.Anuncio
    return consulta.filter(A.ativo.is_(True), A.estoque > 0)


def para_vitrine(a: models.Anuncio) -> schemas.ProjetoVitrine:
    return schemas.ProjetoVitrine(
        id=a.id, titulo=a.titulo,
        valor=centavos_para_reais(a.preco_centavos), valor_centavos=a.preco_centavos,
        categoria=a.categoria, estoque=a.estoque,
        vendedor_id=a.vendedor_id, vendedor_nome=a.vendedor.nome,
        data_criacao=a.criado_em,
    )


def listar_vitrine(db: Session, skip: int = 0, limit: int = 100):
    A = models.Anuncio
    anuncios = (
        _a_venda(db.query(A)).options(joinedload(A.vendedor))
        .order_by(A.id.desc()).offset(skip).limit(limit).all()
    )
    return [para_vitrine(a) for a in anuncios]


ORDENS_BUSCA = ("recentes", "menor_preco", "maior_preco", "titulo")


def _escapar_like(termo: str) -> str:
    return termo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def buscar_anuncios(
    db: Session,
    q: str | None = None,
    categoria: str | None = None,
    preco_min_centavos: int | None = None,
    preco_max_centavos: int | None = None,
    ordem: str = "recentes",
    pagina: int = 1,
    por_pagina: int = 12,
) -> dict:
    """
    Vitrine pública: só anúncios à venda, com busca por texto, filtro de
    categoria e faixa de preço, ordenação e paginação — tudo feito no banco.
    """
    A = models.Anuncio
    base = _a_venda(db.query(A))
    if q and q.strip():
        base = base.filter(A.titulo.ilike(f"%{_escapar_like(q.strip())}%", escape="\\"))
    if preco_min_centavos is not None:
        base = base.filter(A.preco_centavos >= preco_min_centavos)
    if preco_max_centavos is not None:
        base = base.filter(A.preco_centavos <= preco_max_centavos)

    # Contagem por categoria ignora o filtro de categoria (como os filtros
    # de loja: você vê quantos itens existiriam se trocasse de categoria).
    contagem = dict(
        base.with_entities(A.categoria, func.count(A.id)).group_by(A.categoria).all()
    )

    consulta = base.filter(A.categoria == categoria) if categoria else base
    total = consulta.count()
    faixa = consulta.with_entities(func.min(A.preco_centavos), func.max(A.preco_centavos)).one()

    ordenacao = {
        "menor_preco": (A.preco_centavos.asc(), A.id.desc()),
        "maior_preco": (A.preco_centavos.desc(), A.id.desc()),
        "titulo": (func.lower(A.titulo).asc(), A.id.desc()),
    }.get(ordem, (A.id.desc(),))
    paginas = max(1, -(-total // por_pagina))
    pagina = min(max(1, pagina), paginas)
    itens = (
        consulta.options(joinedload(A.vendedor))
        .order_by(*ordenacao)
        .offset((pagina - 1) * por_pagina)
        .limit(por_pagina)
        .all()
    )
    return {
        "itens": [para_vitrine(a) for a in itens],
        "total": total, "pagina": pagina, "paginas": paginas, "por_pagina": por_pagina,
        "categorias": contagem,
        "preco_min": centavos_para_reais(faixa[0]) if faixa[0] is not None else None,
        "preco_max": centavos_para_reais(faixa[1]) if faixa[1] is not None else None,
    }


def get_vitrine_por_ids(db: Session, ids: list[int]):
    """Anúncios à venda entre os ids informados (usado pelo carrinho)."""
    A = models.Anuncio
    if not ids:
        return []
    anuncios = _a_venda(db.query(A)).options(joinedload(A.vendedor)).filter(A.id.in_(ids)).all()
    return [para_vitrine(a) for a in anuncios]


def anuncios_do_vendedor(db: Session, vendedor_id: int) -> list[schemas.AnuncioDoVendedor]:
    """
    Painel do vendedor: cada anúncio com o resumo das suas vendas, calculado
    numa única consulta agregada (sem N+1 consultas, uma por anúncio).
    """
    A, P = models.Anuncio, models.Pedido

    def contar(status):
        return func.coalesce(func.sum(case((P.status == status, 1), else_=0)), 0)

    linhas = (
        db.query(
            A,
            contar(StatusPedido.FINALIZADO),
            contar(StatusPedido.PAGAMENTO_RETIDO),
            contar(StatusPedido.AGUARDANDO_PAGAMENTO),
        )
        .outerjoin(P, P.anuncio_id == A.id)
        .filter(A.vendedor_id == vendedor_id)
        .group_by(A.id)
        .order_by(A.id.desc())
        .all()
    )
    return [
        schemas.AnuncioDoVendedor(
            id=a.id, titulo=a.titulo,
            valor=centavos_para_reais(a.preco_centavos), valor_centavos=a.preco_centavos,
            categoria=a.categoria, estoque=a.estoque, ativo=a.ativo,
            vendas_finalizadas=int(fin), em_escrow=int(ret), aguardando_pagamento=int(agu),
            data_criacao=a.criado_em,
        )
        for a, fin, ret, agu in linhas
    ]


# =========================================================
# PEDIDOS: MÁQUINA DE ESTADOS DO ESCROW
# =========================================================

def _transicionar(db: Session, pedido: models.Pedido, novo: StatusPedido, ator_id: int | None):
    """
    ÚNICO lugar que muda o status de um pedido. Confere se a transição é
    permitida (models.TRANSICOES_PERMITIDAS) e grava o evento no histórico,
    na mesma transação da mudança — ou acontecem os dois, ou nenhum.
    """
    atual = pedido.status
    # Um pedido novo só pode nascer aguardando pagamento.
    permitidos = models.TRANSICOES_PERMITIDAS[atual] if atual is not None else {StatusPedido.AGUARDANDO_PAGAMENTO}
    if novo not in permitidos:
        origem = atual.value if atual is not None else "(novo)"
        raise TransicaoInvalida(f"{origem} -> {novo.value}")
    pedido.status = novo
    db.add(models.PedidoEvento(
        pedido=pedido,
        de_status=atual.value if atual is not None else None,
        para_status=novo.value,
        ator_id=ator_id,
    ))


def _gerar_copia_cola_pix(valor_centavos: int, txid: str) -> str:
    """
    Gera uma string no estilo "copia e cola" só para fins de demonstração
    visual. De propósito NÃO imita o formato EMV/BR Code de um Pix de
    verdade, pra não ter risco de alguém confundir com um código real:
    isso aqui não está ligado a nenhuma instituição financeira e nenhum
    pagamento de fato acontece.
    """
    return (
        f"PIX-SIMULADO|txid={txid}|valor={centavos_para_reais(valor_centavos):.2f}|"
        f"chave=ryzer-demo@exemplo.com|{secrets.token_hex(6)}"
    )

def _gerar_qr_code_base64(payload: str) -> str:
    img = qrcode.make(payload)
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


MAX_PEDIDOS_PENDENTES = 5


class CheckoutRecusado(Exception):
    """Checkout não pode acontecer; a mensagem é exibível ao usuário."""

    def __init__(self, mensagem: str, status_http: int):
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.status_http = status_http


def criar_pedido_pix(db: Session, anuncio_id: int, comprador_id: int) -> dict:
    """
    Início do checkout: com o anúncio TRAVADO (SELECT ... FOR UPDATE), confere
    se ainda há estoque, reserva uma unidade e cria o pedido aguardando o Pix.
    O lock impede que dois compradores simultâneos levem a última unidade.
    """
    stmt = (
        select(models.Anuncio).where(models.Anuncio.id == anuncio_id).with_for_update()
        # populate_existing: se o anúncio já estava carregado nesta sessão,
        # sobrescreve com o que o banco tem AGORA (depois de obter o lock).
        .execution_options(populate_existing=True)
    )
    anuncio = db.execute(stmt).scalar_one_or_none()

    if not anuncio:
        raise CheckoutRecusado("Anúncio não encontrado.", 404)
    if anuncio.vendedor_id == comprador_id:
        # Ninguém compra o próprio anúncio (senão dava pra "vender" pra si
        # mesmo e inflar o saldo/itens vendidos sem comprador de verdade).
        raise CheckoutRecusado("Você não pode comprar o seu próprio anúncio.", 400)
    if not anuncio.ativo or anuncio.estoque <= 0:
        raise CheckoutRecusado("Este anúncio não está mais disponível.", 409)

    # Enquanto o Pix não expira (Fase 2), cada pedido pendente segura uma
    # unidade do estoque. O limite impede um único comprador de "reservar"
    # o estoque inteiro de um anúncio sem pagar.
    pendentes = db.query(models.Pedido).filter(
        models.Pedido.comprador_id == comprador_id,
        models.Pedido.status == StatusPedido.AGUARDANDO_PAGAMENTO,
    ).count()
    if pendentes >= MAX_PEDIDOS_PENDENTES:
        raise CheckoutRecusado(
            f"Você já tem {pendentes} Pix pendentes. Pague ou aguarde antes de gerar outro.", 429
        )

    anuncio.estoque -= 1
    txid = uuid.uuid4().hex
    pedido = models.Pedido(
        anuncio=anuncio,
        comprador_id=comprador_id,
        vendedor_id=anuncio.vendedor_id,
        valor_centavos=anuncio.preco_centavos,
        pix_txid=txid,
        pix_copia_cola=_gerar_copia_cola_pix(anuncio.preco_centavos, txid),
    )
    db.add(pedido)
    _transicionar(db, pedido, StatusPedido.AGUARDANDO_PAGAMENTO, ator_id=comprador_id)
    db.commit()
    db.refresh(pedido)
    return {"pedido": pedido, "qr_code_base64": _gerar_qr_code_base64(pedido.pix_copia_cola)}


def _pedido_travado(db: Session, pedido_id: int) -> models.Pedido | None:
    """
    Lê o pedido com lock de linha (SELECT ... FOR UPDATE).

    populate_existing é essencial: se a rota já carregou este pedido antes
    (para checar o dono), a sessão devolveria o objeto em memória, com o
    status ANTIGO, mesmo depois de outra requisição ter mudado o banco.
    Foi assim que um duplo clique em "Confirmar recebimento" conseguia
    finalizar o mesmo pedido duas vezes.
    """
    stmt = (
        select(models.Pedido).where(models.Pedido.id == pedido_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return db.execute(stmt).scalar_one_or_none()


def confirmar_pagamento_pix(db: Session, pedido_id: int, comprador_id: int):
    """
    Simula a confirmação do gateway de pagamento (o "Já paguei" do
    frontend). Só confirma se quem está pagando é o dono do pedido, e só se
    o pedido ainda estiver aguardando.
    """
    pedido = _pedido_travado(db, pedido_id)
    if (
        not pedido
        or pedido.comprador_id != comprador_id
        or pedido.status != StatusPedido.AGUARDANDO_PAGAMENTO
    ):
        return None

    _transicionar(db, pedido, StatusPedido.PAGAMENTO_RETIDO, ator_id=comprador_id)
    # secrets (e não random): o código é um segredo, então precisa vir de um
    # gerador criptograficamente seguro, não de um previsível.
    pedido.codigo_verificacao = f"{secrets.randbelow(900000) + 100000}"
    db.commit()
    db.refresh(pedido)
    return pedido


def validar_entrega_e_liberar(db: Session, pedido_id: int, codigo: str):
    pedido = _pedido_travado(db, pedido_id)
    if (
        pedido
        and pedido.status == StatusPedido.PAGAMENTO_RETIDO
        and pedido.codigo_verificacao
        # compare_digest: comparação em tempo constante (não vaza, pelo
        # tempo de resposta, quantos caracteres do código estavam certos).
        # (em bytes: compare_digest recusa texto com caracteres não-ASCII)
        and secrets.compare_digest(
            pedido.codigo_verificacao.encode("utf-8"), codigo.strip().encode("utf-8")
        )
    ):
        _transicionar(db, pedido, StatusPedido.FINALIZADO, ator_id=pedido.comprador_id)
        db.commit()
        db.refresh(pedido)
        return pedido
    return None


def get_pedido_by_id(db: Session, pedido_id: int):
    return db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()


# FILTROS / CONSULTAS
def get_pedidos_por_comprador(db: Session, comprador_id: int):
    P = models.Pedido
    return (
        db.query(P).options(joinedload(P.anuncio))
        .filter(P.comprador_id == comprador_id)
        .order_by(P.id.desc())
        .all()
    )

def contar_vendas_vendedor(db: Session, vendedor_id: int) -> int:
    return db.query(models.Pedido).filter(
        models.Pedido.vendedor_id == vendedor_id,
        models.Pedido.status == StatusPedido.FINALIZADO,
    ).count()

def somar_vendas_vendedor_centavos(db: Session, vendedor_id: int) -> int:
    # SUM de inteiros feito no banco: exato, sem erro de arredondamento.
    total = db.query(func.coalesce(func.sum(models.Pedido.valor_centavos), 0)).filter(
        models.Pedido.vendedor_id == vendedor_id,
        models.Pedido.status == StatusPedido.FINALIZADO,
    ).scalar()
    return int(total or 0)

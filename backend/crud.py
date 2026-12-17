import base64
import math
import secrets
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import BytesIO

import qrcode
from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.orm import Session, joinedload, selectinload

from backend import models, schemas, security
from backend.config import settings
from backend.dinheiro import centavos_para_reais
from backend.tempo import agora_utc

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
# PROTEÇÃO DO LOGIN
# =========================================================

def _inicio_da_janela() -> datetime:
    return agora_utc() - timedelta(minutes=settings.LOGIN_JANELA_MINUTOS)


def falhas_de_login_recentes(db: Session, email: str) -> list[datetime]:
    """Horários das falhas de login deste e-mail dentro da janela (mais antiga primeiro)."""
    T = models.TentativaLogin
    return [
        criado for (criado,) in db.query(T.criado_em)
        .filter(T.email == email.strip().lower(), T.criado_em > _inicio_da_janela())
        .order_by(T.criado_em)
    ]


def registrar_falha_de_login(db: Session, email: str) -> None:
    db.add(models.TentativaLogin(email=email.strip().lower()))
    db.commit()


def limpar_falhas_de_login(db: Session, email: str) -> None:
    """Login certo zera o contador do e-mail."""
    db.query(models.TentativaLogin).filter(models.TentativaLogin.email == email.strip().lower()).delete()
    db.commit()


class LoginBloqueado(Exception):
    def __init__(self, segundos: int):
        super().__init__(f"login bloqueado por {segundos}s")
        self.segundos = segundos


def _travar_email_para_login(db: Session, email: str) -> None:
    """
    Fila única por e-mail (Postgres): conferir o contador, testar a senha e
    registrar a falha viram uma operação só. Sem isso, 200 tentativas
    simultâneas liam "9 falhas" ao mesmo tempo e todas testavam a senha
    (a revisão de QA conseguiu 68 testes contra um limite de 10). O lock é
    de transação: some sozinho no commit/rollback.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:chave))"), {"chave": f"login:{email}"})


def autenticar(db: Session, email: str, senha: str) -> models.Usuario | None:
    """
    Login com limite de tentativas. Devolve o usuário (senha certa) ou None
    (e-mail/senha errados); levanta LoginBloqueado se houve falhas demais.
    """
    email = email.strip().lower()
    _travar_email_para_login(db, email)

    # 1. Muitas falhas recentes? Recusa antes de testar a senha — senão o
    #    bloqueio não impediria a adivinhação.
    falhas = falhas_de_login_recentes(db, email)
    if len(falhas) >= settings.LOGIN_MAX_FALHAS:
        # Libera quando a falha mais antiga que conta sair da janela.
        libera_em = falhas[-settings.LOGIN_MAX_FALHAS] + timedelta(minutes=settings.LOGIN_JANELA_MINUTOS)
        db.rollback()  # solta o lock do e-mail
        raise LoginBloqueado(max(1, math.ceil((libera_em - agora_utc()).total_seconds())))

    # 2. Testa a senha. E-mail sem conta gasta o mesmo tempo (hash falso).
    usuario = get_usuario_by_email(db, email=email)
    if usuario:
        senha_ok = security.verificar_senha(senha, usuario.senha_hash)
    else:
        security.gastar_tempo_de_verificacao(senha)
        senha_ok = False

    if not senha_ok:
        registrar_falha_de_login(db, email)   # commit: solta o lock
        return None

    if falhas:
        db.query(models.TentativaLogin).filter(models.TentativaLogin.email == email).delete()
    if security.precisa_refazer_hash(usuario.senha_hash):
        usuario.senha_hash = security.gerar_senha_hash(senha)
    db.commit()
    return usuario


def apagar_tentativas_antigas(db: Session) -> int:
    """Faxina: falhas fora da janela não servem para mais nada."""
    apagadas = db.query(models.TentativaLogin).filter(
        models.TentativaLogin.criado_em <= _inicio_da_janela()
    ).delete()
    db.commit()
    return apagadas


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

    def contar(*status):
        return func.coalesce(func.sum(case((P.status.in_(status), 1), else_=0)), 0)

    linhas = (
        db.query(
            A,
            contar(StatusPedido.FINALIZADO),
            contar(StatusPedido.PAGAMENTO_RETIDO, StatusPedido.EM_DISPUTA),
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

class AcaoRecusada(Exception):
    """Ação sobre um pedido que não pode acontecer; a mensagem é exibível ao usuário."""

    def __init__(self, mensagem: str, status_http: int):
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.status_http = status_http


# Nome antigo (Fase 1), mantido para quem já importava.
CheckoutRecusado = AcaoRecusada

MAX_PEDIDOS_PENDENTES = 5
NAO_ENCONTRADO = "Pedido não encontrado."


def _agora() -> datetime:
    return agora_utc()


# Papéis de quem age num pedido (gravados em pedido_eventos.ator_papel).
COMPRADOR, VENDEDOR, SISTEMA, MEDIACAO = "comprador", "vendedor", "sistema", "mediacao"


def _transicionar(
    db: Session,
    pedido: models.Pedido,
    novo: StatusPedido,
    ator_id: int | None,
    papel: str,
    motivo: str | None = None,
):
    """
    ÚNICO lugar que muda o status de um pedido. Confere se a transição é
    permitida (models.TRANSICOES_PERMITIDAS) e grava o evento no histórico,
    na mesma transação da mudança — ou acontecem os dois, ou nenhum.
    ator_id None significa "o próprio sistema" (ex.: prazo vencido).
    O papel de quem agiu é informado por quem chama (cada ação sabe quem a
    executa) e gravado no evento.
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
        ator_papel=papel,
        motivo=motivo,
    ))


def _devolver_estoque(db: Session, anuncio_id: int) -> None:
    """
    Devolve uma unidade ao anúncio com um UPDATE atômico (estoque = estoque + 1)
    feito pelo próprio banco: não depende de o anúncio estar carregado nem de
    lock, e duas devoluções simultâneas nunca se perdem.
    """
    db.execute(
        update(models.Anuncio)
        .where(models.Anuncio.id == anuncio_id)
        .values(estoque=models.Anuncio.estoque + 1)
    )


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


def criar_pedido_pix(db: Session, anuncio_id: int, comprador_id: int) -> dict:
    """
    Início do checkout: com o anúncio TRAVADO (SELECT ... FOR UPDATE), confere
    se ainda há estoque, reserva uma unidade e cria o pedido aguardando o Pix.
    O lock impede que dois compradores simultâneos levem a última unidade.
    A reserva vale até pix_expira_em; depois disso o processador de prazos
    cancela o pedido e devolve a unidade.
    """
    stmt = (
        select(models.Anuncio).where(models.Anuncio.id == anuncio_id).with_for_update()
        # populate_existing: se o anúncio já estava carregado nesta sessão,
        # sobrescreve com o que o banco tem AGORA (depois de obter o lock).
        .execution_options(populate_existing=True)
    )
    anuncio = db.execute(stmt).scalar_one_or_none()

    if not anuncio:
        raise AcaoRecusada("Anúncio não encontrado.", 404)
    if anuncio.vendedor_id == comprador_id:
        # Ninguém compra o próprio anúncio (senão dava pra "vender" pra si
        # mesmo e inflar o saldo/itens vendidos sem comprador de verdade).
        raise AcaoRecusada("Você não pode comprar o seu próprio anúncio.", 400)
    if anuncio.ativo and anuncio.estoque <= 0:
        # Sem estoque, mas talvez preso em reservas cujo Pix já venceu e que o
        # processador (que roda de tempos em tempos) ainda não varreu:
        # recupera essas unidades agora, com o anúncio já travado.
        _expirar_reservas_vencidas(db, anuncio)
    if not anuncio.ativo or anuncio.estoque <= 0:
        raise AcaoRecusada("Este anúncio não está mais disponível.", 409)

    # Cada Pix pendente segura uma unidade do estoque até expirar. O limite
    # impede um único comprador de "reservar" o estoque inteiro sem pagar.
    agora = _agora()
    pendentes = db.query(models.Pedido).filter(
        models.Pedido.comprador_id == comprador_id,
        models.Pedido.status == StatusPedido.AGUARDANDO_PAGAMENTO,
        or_(models.Pedido.pix_expira_em.is_(None), models.Pedido.pix_expira_em > agora),
    ).count()
    if pendentes >= MAX_PEDIDOS_PENDENTES:
        raise AcaoRecusada(
            f"Você já tem {pendentes} Pix pendentes. Pague ou cancele antes de gerar outro.", 429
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
        pix_expira_em=agora + timedelta(minutes=settings.PIX_EXPIRA_MINUTOS),
    )
    db.add(pedido)
    _transicionar(db, pedido, StatusPedido.AGUARDANDO_PAGAMENTO, ator_id=comprador_id, papel=COMPRADOR)
    db.commit()
    db.refresh(pedido)
    return {"pedido": pedido, "qr_code_base64": _gerar_qr_code_base64(pedido.pix_copia_cola)}


def _expirar_reservas_vencidas(db: Session, anuncio: models.Anuncio) -> None:
    """
    Cancela os Pix vencidos de UM anúncio e devolve as unidades a ele. Quem
    chama já travou o anúncio; os pedidos são lidos com SKIP LOCKED (um que
    esteja sendo pago neste instante fica para depois).
    """
    P = models.Pedido
    vencidos = db.execute(
        select(P).where(
            P.anuncio_id == anuncio.id,
            P.status == StatusPedido.AGUARDANDO_PAGAMENTO,
            P.pix_expira_em <= _agora(),
        ).with_for_update(skip_locked=True).execution_options(populate_existing=True)
    ).scalars().all()
    for pedido in vencidos:
        _transicionar(db, pedido, StatusPedido.CANCELADO, ator_id=None, papel=SISTEMA, motivo="pix_expirado")
    anuncio.estoque += len(vencidos)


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


def _pedido_do_comprador(db: Session, pedido_id: int, comprador_id: int) -> models.Pedido:
    """Pedido travado que pertence ao comprador; senão, 404 (não revela que existe)."""
    pedido = _pedido_travado(db, pedido_id)
    if not pedido or pedido.comprador_id != comprador_id:
        raise AcaoRecusada(NAO_ENCONTRADO, 404)
    return pedido


def _pix_vencido(pedido: models.Pedido, agora: datetime) -> bool:
    return pedido.pix_expira_em is not None and pedido.pix_expira_em <= agora


def _expirar(db: Session, pedido: models.Pedido) -> None:
    _transicionar(db, pedido, StatusPedido.CANCELADO, ator_id=None, papel=SISTEMA, motivo="pix_expirado")
    _devolver_estoque(db, pedido.anuncio_id)


def confirmar_pagamento_pix(db: Session, pedido_id: int, comprador_id: int) -> models.Pedido:
    """
    Simula a confirmação do gateway de pagamento (o "Já paguei" do
    frontend). Só confirma se quem está pagando é o dono do pedido, se o
    pedido ainda estiver aguardando e se o Pix não tiver vencido.
    """
    pedido = _pedido_do_comprador(db, pedido_id, comprador_id)
    if pedido.status != StatusPedido.AGUARDANDO_PAGAMENTO:
        raise AcaoRecusada("Este Pix não está mais aguardando pagamento.", 409)

    agora = _agora()
    if _pix_vencido(pedido, agora):
        # O processador de prazos faria isso no próximo minuto; fazemos já,
        # para o comprador não "pagar" uma reserva que já não vale.
        _expirar(db, pedido)
        db.commit()
        raise AcaoRecusada("Este Pix expirou e o pedido foi cancelado. Gere um novo Pix.", 409)

    _transicionar(db, pedido, StatusPedido.PAGAMENTO_RETIDO, ator_id=comprador_id, papel=COMPRADOR)
    # secrets (e não random): o código é um segredo, então precisa vir de um
    # gerador criptograficamente seguro, não de um previsível.
    pedido.codigo_verificacao = f"{secrets.randbelow(900000) + 100000}"
    pedido.pago_em = agora
    pedido.liberar_ate = agora + timedelta(days=settings.LIBERACAO_AUTOMATICA_DIAS)
    db.commit()
    db.refresh(pedido)
    return pedido


def validar_entrega_e_liberar(db: Session, pedido_id: int, codigo: str):
    """
    Comprador libera o pagamento com o código. Vale também durante uma
    disputa: se ele mesmo resolveu com o vendedor, pode encerrá-la liberando.
    """
    pedido = _pedido_travado(db, pedido_id)
    if (
        pedido
        and pedido.status in (StatusPedido.PAGAMENTO_RETIDO, StatusPedido.EM_DISPUTA)
        and pedido.codigo_verificacao
        # compare_digest: comparação em tempo constante (não vaza, pelo
        # tempo de resposta, quantos caracteres do código estavam certos).
        # (em bytes: compare_digest recusa texto com caracteres não-ASCII)
        and secrets.compare_digest(
            pedido.codigo_verificacao.encode("utf-8"), codigo.strip().encode("utf-8")
        )
    ):
        motivo = "comprador_encerrou_disputa" if pedido.status == StatusPedido.EM_DISPUTA else None
        _transicionar(db, pedido, StatusPedido.FINALIZADO, ator_id=pedido.comprador_id, papel=COMPRADOR, motivo=motivo)
        pedido.liberar_ate = None
        db.commit()
        db.refresh(pedido)
        return pedido
    return None


def cancelar_pedido(db: Session, pedido_id: int, comprador_id: int) -> models.Pedido:
    """Comprador desiste de um Pix ainda não pago; a unidade volta ao estoque."""
    pedido = _pedido_do_comprador(db, pedido_id, comprador_id)
    if pedido.status != StatusPedido.AGUARDANDO_PAGAMENTO:
        raise AcaoRecusada(
            "Só dá para cancelar um pedido que ainda não foi pago. "
            "Se já pagou e houve problema, abra uma disputa.", 409,
        )
    _transicionar(db, pedido, StatusPedido.CANCELADO, ator_id=comprador_id, papel=COMPRADOR,
                  motivo="cancelado_pelo_comprador")
    _devolver_estoque(db, pedido.anuncio_id)
    db.commit()
    db.refresh(pedido)
    return pedido


def abrir_disputa(db: Session, pedido_id: int, comprador_id: int, motivo: str) -> models.Pedido:
    """
    Comprador contesta um pedido pago (não recebeu, veio diferente...). O
    dinheiro continua retido e a liberação automática é suspensa até a
    mediação (ou até o vendedor reembolsar, ou o comprador desistir).
    """
    pedido = _pedido_do_comprador(db, pedido_id, comprador_id)
    if pedido.status != StatusPedido.PAGAMENTO_RETIDO:
        raise AcaoRecusada("Só dá para abrir disputa de um pedido pago e ainda em escrow.", 409)
    if pedido.liberar_ate is not None and pedido.liberar_ate <= _agora():
        raise AcaoRecusada("O prazo para abrir disputa deste pedido terminou.", 409)
    _transicionar(db, pedido, StatusPedido.EM_DISPUTA, ator_id=comprador_id, papel=COMPRADOR, motivo=motivo)
    pedido.liberar_ate = None
    db.commit()
    db.refresh(pedido)
    return pedido


def estornar_pelo_vendedor(db: Session, pedido_id: int, vendedor_id: int, motivo: str) -> models.Pedido:
    """
    Vendedor devolve o dinheiro ao comprador (não consegue entregar, ou
    aceitou a reclamação da disputa). O estoque NÃO volta automaticamente:
    o pagamento existiu e o item pode ter sido entregue; o vendedor ajusta o
    estoque se for o caso.
    """
    pedido = _pedido_travado(db, pedido_id)
    if not pedido or pedido.vendedor_id != vendedor_id:
        raise AcaoRecusada(NAO_ENCONTRADO, 404)
    if pedido.status not in (StatusPedido.PAGAMENTO_RETIDO, StatusPedido.EM_DISPUTA):
        raise AcaoRecusada("Só dá para reembolsar um pedido pago que ainda está em escrow.", 409)
    _transicionar(db, pedido, StatusPedido.ESTORNADO, ator_id=vendedor_id, papel=VENDEDOR, motivo=motivo)
    pedido.liberar_ate = None
    db.commit()
    db.refresh(pedido)
    return pedido


DECISOES_MEDIACAO = {
    "liberar_vendedor": StatusPedido.FINALIZADO,
    "estornar_comprador": StatusPedido.ESTORNADO,
}


def resolver_disputa(db: Session, pedido_id: int, admin_id: int, decisao: str, motivo: str) -> models.Pedido:
    """Mediação: um administrador decide quem fica com o dinheiro."""
    pedido = _pedido_travado(db, pedido_id)
    if not pedido:
        raise AcaoRecusada(NAO_ENCONTRADO, 404)
    if pedido.status != StatusPedido.EM_DISPUTA:
        raise AcaoRecusada("Este pedido não está em disputa.", 409)
    _transicionar(db, pedido, DECISOES_MEDIACAO[decisao], ator_id=admin_id, papel=MEDIACAO, motivo=motivo)
    db.commit()
    db.refresh(pedido)
    return pedido


# =========================================================
# PROCESSADOR DE PRAZOS
# =========================================================

# Chave do advisory lock do processador (diferente da usada nas migrações).
_LOCK_PRAZOS = 7_202_612


@contextmanager
def _vez_do_processador(db: Session):
    """
    Garante que só UM processo varre os prazos por vez (Postgres). Os workers
    do gunicorn sobem juntos e os seus laços disparam no mesmo instante; sem
    isso, eles se atropelavam e o Postgres abortava alguns com deadlock.
    pg_try_advisory_lock não espera: quem não conseguir a vez simplesmente
    pula esta rodada. O lock fica numa conexão separada, que dura a rodada
    inteira (a sessão troca de conexão a cada commit).
    """
    engine = db.get_bind()
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as conn:
        conseguiu = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_PRAZOS}).scalar()
        try:
            yield bool(conseguiu)
        finally:
            if conseguiu:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_PRAZOS})
                conn.commit()


def processar_prazos(db: Session, agora: datetime | None = None, lote: int = 100) -> dict:
    """
    Aplica os prazos vencidos:
      - Pix não pago depois de pix_expira_em  -> cancelado (estoque devolvido)
      - pago e não liberado até liberar_ate   -> finalizado (liberação automática)

    Proteções contra concorrência:
      - só um processo varre por vez (advisory lock, veja _vez_do_processador);
      - cada lote é lido com FOR UPDATE SKIP LOCKED: um pedido que o comprador
        está pagando/cancelando neste instante é pulado, não esperado, e volta
        na próxima rodada; a transição é validada de novo pela máquina de estados;
      - o estoque é devolvido agrupado por anúncio, em ordem de id, para que
        transações concorrentes travem os anúncios sempre na mesma ordem.
    No SQLite (testes/dev) os locks são simplesmente ignorados.
    """
    agora = agora or _agora()
    P = models.Pedido
    resultado = {"pix_expirados": 0, "liberados_automaticamente": 0}

    def _lote(filtro):
        return db.execute(
            select(P).where(*filtro).order_by(P.id).limit(lote)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).scalars().all()

    with _vez_do_processador(db) as minha_vez:
        if not minha_vez:
            return resultado

        while True:
            vencidos = _lote((P.status == StatusPedido.AGUARDANDO_PAGAMENTO, P.pix_expira_em <= agora))
            devolver = Counter()
            for pedido in vencidos:
                _transicionar(db, pedido, StatusPedido.CANCELADO, ator_id=None, papel=SISTEMA, motivo="pix_expirado")
                devolver[pedido.anuncio_id] += 1
            for anuncio_id in sorted(devolver):
                db.execute(
                    update(models.Anuncio).where(models.Anuncio.id == anuncio_id)
                    .values(estoque=models.Anuncio.estoque + devolver[anuncio_id])
                )
            db.commit()
            resultado["pix_expirados"] += len(vencidos)
            if len(vencidos) < lote:
                break

        while True:
            a_liberar = _lote((P.status == StatusPedido.PAGAMENTO_RETIDO, P.liberar_ate <= agora))
            for pedido in a_liberar:
                _transicionar(db, pedido, StatusPedido.FINALIZADO, ator_id=None, papel=SISTEMA,
                              motivo="liberacao_automatica")
                pedido.liberar_ate = None
            db.commit()
            resultado["liberados_automaticamente"] += len(a_liberar)
            if len(a_liberar) < lote:
                break

    return resultado


# =========================================================
# CONSULTAS
# =========================================================

def get_pedido_by_id(db: Session, pedido_id: int):
    return db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()


def get_pedido_com_historico(db: Session, pedido_id: int):
    P = models.Pedido
    return (
        db.query(P).options(joinedload(P.anuncio), selectinload(P.eventos))
        .filter(P.id == pedido_id).first()
    )


def get_pedidos_por_comprador(db: Session, comprador_id: int):
    P = models.Pedido
    return (
        db.query(P).options(joinedload(P.anuncio))
        .filter(P.comprador_id == comprador_id)
        .order_by(P.id.desc())
        .all()
    )


def get_vendas_do_vendedor(db: Session, vendedor_id: int, limite: int = 200):
    P = models.Pedido
    return (
        db.query(P).options(joinedload(P.anuncio), joinedload(P.comprador), selectinload(P.eventos))
        .filter(P.vendedor_id == vendedor_id)
        .order_by(P.id.desc())
        .limit(limite)
        .all()
    )


def get_disputas_abertas(db: Session):
    P = models.Pedido
    return (
        db.query(P).options(joinedload(P.anuncio), selectinload(P.eventos))
        .filter(P.status == StatusPedido.EM_DISPUTA)
        .order_by(P.id)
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

import asyncio
import math
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend import crud, migracoes, models, schemas, security
from backend.config import settings
from backend.database import SessionLocal, get_db
from backend.dinheiro import centavos_para_reais

# --- CONFIGURAÇÃO DE CAMINHOS ABSOLUTOS ---
# Isso garante que o sistema ache as pastas static e templates na raiz
BASE_DIR = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Garante que o banco esteja na versão certa do schema (migrações do
    Alembic) e com os dados de demonstração toda vez que a aplicação sobe,
    sem depender de nenhum passo manual no servidor.

    Tudo aqui é seguro de rodar repetidas vezes e por vários processos ao
    mesmo tempo: as migrações só aplicam o que falta, e um advisory lock do
    Postgres faz os workers do gunicorn esperarem a vez (veja migracoes.py).
    """
    if settings.PREPARAR_BANCO_NO_STARTUP:
        from backend.criar_usuario import criar_usuario_inicial
        # Erros transitórios de conexão (ex.: o Neon "acordando") ganham
        # algumas novas tentativas. Se ainda assim falhar, a aplicação NÃO
        # sobe: antes, o erro era só impresso e o site ficava no ar com todas
        # as rotas quebradas (e o /health dizendo que estava tudo bem). Com a
        # falha explícita, o deploy falha e a versão anterior continua no ar.
        for tentativa in range(1, 4):
            try:
                criar_usuario_inicial()
                break
            except OperationalError as e:
                if tentativa == 3:
                    raise
                print(f"⚠️  Banco indisponível no startup (tentativa {tentativa}/3): {e}")
                time.sleep(2 * tentativa)
    # Processador de prazos em segundo plano: expira Pix não pago e libera
    # pagamentos vencidos. Cada worker do gunicorn roda o seu; o SKIP LOCKED
    # em crud.processar_prazos garante que nunca processem o mesmo pedido.
    tarefa = asyncio.create_task(_laco_de_prazos()) if settings.PROCESSAR_PRAZOS_EM_SEGUNDO_PLANO else None
    yield
    if tarefa:
        tarefa.cancel()
        with suppress(asyncio.CancelledError):
            await tarefa


def _processar_prazos_uma_vez() -> dict:
    db = SessionLocal()
    try:
        resultado = crud.processar_prazos(db)
        resultado["tentativas_de_login_apagadas"] = crud.apagar_tentativas_antigas(db)
        return resultado
    finally:
        db.close()


async def _laco_de_prazos():
    while True:
        try:
            # Em thread separada: o processador usa o banco de forma síncrona
            # e não pode travar o event loop que atende as requisições.
            resultado = await run_in_threadpool(_processar_prazos_uma_vez)
            if any(resultado.values()):
                print(f"⏱️  Prazos processados: {resultado}")
        except Exception as e:  # um erro numa varredura não pode matar o laço
            print(f"⚠️  Falha ao processar prazos: {e}")
        await asyncio.sleep(settings.PRAZOS_INTERVALO_SEGUNDOS)


if settings.SENTRY_DSN:
    # Monitoramento de erros: toda exceção não tratada vira um alerta com
    # stack trace, rota e versão. Desligado quando SENTRY_DSN está vazio.
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.AMBIENTE,
        traces_sample_rate=0.0,         # só erros; sem rastreamento de desempenho
        # Nunca envia o corpo das requisições: o do /login/ tem a senha.
        max_request_body_size="never",
        data_collection={
            # Nem as variáveis locais de cada linha do stack trace: no login
            # elas têm a senha digitada, e nos middlewares, o token "Bearer ...".
            "stack_frame_variables": False,
            "http_bodies": [],
            "user_info": False,
        },
    )


app = FastAPI(title="Ryzer Marketplace", lifespan=lifespan)

# --- ERROS DE VALIDAÇÃO ---
# O erro 422 padrão do FastAPI devolve, junto de cada problema, o valor que o
# cliente enviou ("input"). Isso tem dois problemas: (1) com NaN/Infinity o
# próprio JSON de resposta não consegue ser gerado e a requisição vira 500;
# (2) ecoa de volta o que foi digitado, inclusive senhas. Aqui devolvemos só
# uma mensagem legível em português, sem repetir a entrada do usuário.
_NOMES_CAMPOS = {
    "titulo": "Título", "valor": "Valor", "categoria": "Categoria",
    "conteudo_digital": "Conteúdo a entregar", "preco_min": "Preço mínimo", "preco_max": "Preço máximo", "pagina": "Página", "por_pagina": "Itens por página", "ordem": "Ordenação", "q": "Busca", "nome": "Nome",
    "email": "E-mail", "senha": "Senha", "codigo": "Código", "estoque": "Estoque",
}


def _mensagem_amigavel(erro: dict) -> str:
    campo = _NOMES_CAMPOS.get(str(erro["loc"][-1]), str(erro["loc"][-1]))
    tipo, ctx = erro["type"], erro.get("ctx", {})
    if tipo == "missing":
        return f"{campo} é obrigatório."
    if tipo == "string_too_short":
        return f"{campo}: mínimo de {ctx.get('min_length')} caracteres."
    if tipo == "string_too_long":
        return f"{campo}: máximo de {ctx.get('max_length')} caracteres."
    if tipo == "greater_than":
        return f"{campo} deve ser maior que {ctx.get('gt'):g}."
    if tipo == "less_than_equal":
        return f"{campo} deve ser no máximo {ctx.get('le'):g}."
    if tipo in ("finite_number", "float_parsing", "float_type"):
        return f"{campo} deve ser um número válido."
    if tipo == "literal_error":
        return f"{campo} tem um valor que não é aceito."
    if tipo == "value_error":
        # Mensagens que nós mesmos escrevemos nos validators (já em português).
        return str(erro["msg"]).removeprefix("Value error, ")
    return f"{campo} é inválido."


@app.exception_handler(RequestValidationError)
async def tratar_erro_de_validacao(request: Request, exc: RequestValidationError):
    mensagens = [_mensagem_amigavel(e) for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": " ".join(mensagens)})

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Monta os arquivos estáticos e templates usando o caminho completo
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# --- ROTAS DE PÁGINAS ---

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")

# --- ROTAS DE API ---

@app.post("/login/", tags=["Usuários"])
def login(dados: schemas.UsuarioLogin, db: Session = Depends(get_db)):
    try:
        usuario = crud.autenticar(db, dados.email, dados.senha)
    except crud.LoginBloqueado as e:
        raise HTTPException(
            status_code=429,
            detail=f"Muitas tentativas de login. Tente de novo em {math.ceil(e.segundos / 60)} minuto(s).",
            headers={"Retry-After": str(e.segundos)},
        )
    if not usuario:
        raise HTTPException(status_code=401, detail="E-mail ou senha incorretos.")

    token = security.criar_token_acesso(dados={"sub": str(usuario.id)})
    return {
        "access_token": token,
        "token_type": "bearer",
        "usuario_id": usuario.id,
        "nome": usuario.nome
    }

@app.post("/usuarios/", response_model=schemas.Usuario, tags=["Usuários"])
def cadastrar_usuario(usuario: schemas.UsuarioCreate, db: Session = Depends(get_db)):
    db_usuario = crud.get_usuario_by_email(db, email=usuario.email)
    if db_usuario:
        raise HTTPException(status_code=400, detail="E-mail já cadastrado.")
    return crud.create_usuario(db=db, usuario=usuario)

def _pedido_comprador(p: models.Pedido) -> schemas.PedidoComprador:
    finalizado = p.status == models.StatusPedido.FINALIZADO
    aguardando = p.status == models.StatusPedido.AGUARDANDO_PAGAMENTO
    return schemas.PedidoComprador(
        id=p.id, projeto_id=p.anuncio_id, titulo=p.anuncio.titulo,
        valor=centavos_para_reais(p.valor_centavos), valor_centavos=p.valor_centavos,
        status=p.status.value,
        codigo_verificacao=p.codigo_verificacao,
        # O Pix pendente volta para o comprador poder pagar depois, e o
        # conteúdo digital só sai depois que ele libera o pagamento (escrow).
        pix_copia_cola=p.pix_copia_cola if aguardando else None,
        conteudo_digital=p.anuncio.conteudo_digital if finalizado else None,
        data_criacao=p.criado_em,
        pix_expira_em=p.pix_expira_em if aguardando else None,
        liberar_ate=p.liberar_ate,
    )


@app.get("/usuarios/{usuario_id}/pedidos", response_model=List[schemas.PedidoComprador], tags=["Usuários"])
def listar_meus_pedidos(
    usuario_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.id != usuario_id:
        raise HTTPException(status_code=403, detail="Você só pode ver os seus próprios pedidos.")
    return [_pedido_comprador(p) for p in crud.get_pedidos_por_comprador(db, usuario_id)]

@app.get("/vendedor/{vendedor_id}/total-vendas", tags=["Usuários"])
def total_vendas_vendedor(
    vendedor_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.id != vendedor_id:
        raise HTTPException(status_code=403, detail="Você só pode ver as suas próprias vendas.")
    total_centavos = crud.somar_vendas_vendedor_centavos(db, vendedor_id)
    return {
        "total_vendas_concluidas": centavos_para_reais(total_centavos),
        "total_vendas_concluidas_centavos": total_centavos,
        "itens_vendidos": crud.contar_vendas_vendedor(db, vendedor_id),
    }

@app.get("/vendedor/{vendedor_id}/anuncios", response_model=List[schemas.AnuncioDoVendedor], tags=["Usuários"])
def anuncios_do_vendedor(
    vendedor_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """Painel do vendedor: seus anúncios, estoque e resumo das vendas de cada um."""
    if current_user.id != vendedor_id:
        raise HTTPException(status_code=403, detail="Você só pode ver os seus próprios anúncios.")
    return crud.anuncios_do_vendedor(db, vendedor_id)

@app.post("/projetos/", response_model=schemas.ProjetoVitrine, tags=["Anúncios"])
def criar_anuncio(
    projeto: schemas.ProjetoCreate,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    # vendedor_id é sempre o usuário autenticado, nunca algo vindo do corpo
    # da requisição — isso impede qualquer pessoa de publicar um anúncio em
    # nome de outro vendedor.
    anuncio = crud.create_anuncio(db=db, anuncio=projeto, vendedor_id=current_user.id)
    return crud.para_vitrine(anuncio)

@app.get("/projetos/", response_model=List[schemas.ProjetoVitrine], tags=["Anúncios"])
def listar_anuncios(db: Session = Depends(get_db)):
    """Anúncios à venda (visão pública: sem compradores nem conteúdo digital)."""
    return crud.listar_vitrine(db)

@app.get("/projetos/busca", response_model=schemas.ResultadoBusca, tags=["Anúncios"])
def buscar_anuncios(
    q: Optional[str] = Query(None, max_length=80),
    categoria: Optional[schemas.Categoria] = None,
    preco_min: Optional[float] = Query(None, ge=0, le=schemas.VALOR_MAX, allow_inf_nan=False),
    preco_max: Optional[float] = Query(None, ge=0, le=schemas.VALOR_MAX, allow_inf_nan=False),
    ordem: Literal["recentes", "menor_preco", "maior_preco", "titulo"] = "recentes",
    pagina: int = Query(1, ge=1, le=10_000),
    por_pagina: int = Query(12),
    db: Session = Depends(get_db),
):
    """Vitrine pública com busca, filtros, ordenação e paginação."""
    if por_pagina not in (12, 24, 48):
        raise HTTPException(status_code=422, detail="Itens por página: use 12, 24 ou 48.")
    if preco_min is not None and preco_max is not None and preco_min > preco_max:
        raise HTTPException(status_code=422, detail="O preço mínimo não pode ser maior que o máximo.")
    # Filtro de preço é tolerante a casas decimais (é só um filtro): o mínimo
    # arredonda para cima e o máximo para baixo, ficando sempre dentro da faixa.
    min_c = math.ceil(round(preco_min * 100, 6)) if preco_min is not None else None
    max_c = math.floor(round(preco_max * 100, 6)) if preco_max is not None else None
    return crud.buscar_anuncios(
        db, q=q, categoria=categoria, preco_min_centavos=min_c, preco_max_centavos=max_c,
        ordem=ordem, pagina=pagina, por_pagina=por_pagina,
    )

@app.get("/projetos/por-ids", response_model=List[schemas.ProjetoVitrine], tags=["Anúncios"])
def anuncios_por_ids(ids: str = Query("", max_length=400), db: Session = Depends(get_db)):
    """Carrinho: devolve os anúncios ainda à venda entre os ids informados (ex.: ?ids=1,2,3)."""
    try:
        lista = [int(i) for i in ids.split(",") if i.strip()][:50]
    except ValueError:
        raise HTTPException(status_code=422, detail="Ids inválidos.")
    return crud.get_vitrine_por_ids(db, lista)

@app.post("/projetos/{projeto_id}/checkout/pix/", response_model=schemas.PixCobranca, tags=["Escrow / Pix"])
def iniciar_checkout_pix(
    projeto_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Cria um PEDIDO para o anúncio (reservando uma unidade do estoque) e gera
    a cobrança Pix SIMULADA (QR code + copia-e-cola). Nenhum pagamento real
    acontece aqui — é só para demonstrar o fluxo.
    """
    try:
        resultado = crud.criar_pedido_pix(db, anuncio_id=projeto_id, comprador_id=current_user.id)
    except crud.CheckoutRecusado as e:
        raise HTTPException(status_code=e.status_http, detail=e.mensagem)

    pedido = resultado["pedido"]
    return schemas.PixCobranca(
        pedido_id=pedido.id,
        projeto_id=pedido.anuncio_id,
        valor=centavos_para_reais(pedido.valor_centavos),
        valor_centavos=pedido.valor_centavos,
        pix_txid=pedido.pix_txid,
        pix_copia_cola=pedido.pix_copia_cola,
        qr_code_base64=resultado["qr_code_base64"],
        status=pedido.status.value,
    )

@app.post("/pedidos/{pedido_id}/pix/confirmar", tags=["Escrow / Pix"])
def confirmar_pagamento_pix(
    pedido_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Botão "Já paguei" do frontend: simula o webhook que um gateway de
    pagamento de verdade mandaria quando o Pix fosse compensado.
    """
    try:
        pedido = crud.confirmar_pagamento_pix(db, pedido_id=pedido_id, comprador_id=current_user.id)
    except crud.AcaoRecusada as e:
        raise HTTPException(status_code=e.status_http, detail=e.mensagem)
    return {
        "pedido_id": pedido.id,
        "status": pedido.status.value,
        "codigo_verificacao": pedido.codigo_verificacao,
        "liberar_ate": pedido.liberar_ate,
        "mensagem": f"PAGAMENTO RETIDO: Use o código {pedido.codigo_verificacao} para liberar após receber o produto.",
    }

@app.post("/pedidos/{pedido_id}/liberar/", response_model=schemas.PedidoLiberado, tags=["Escrow / Pix"])
def liberar_pagamento(
    pedido_id: int,
    dados: schemas.ValidarCodigo,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """
    O comprador confirma que recebeu o produto/serviço digitando o código
    de verificação. Só o comprador do pedido pode liberar o pagamento
    retido para o vendedor.
    """
    pedido = crud.get_pedido_by_id(db, pedido_id)
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")
    if pedido.comprador_id != current_user.id:
        raise HTTPException(status_code=403, detail="Só o comprador pode liberar este pagamento.")

    liberado = crud.validar_entrega_e_liberar(db, pedido_id=pedido_id, codigo=dados.codigo)
    if not liberado:
        raise HTTPException(status_code=400, detail="Código de verificação inválido.")
    return schemas.PedidoLiberado(
        id=liberado.id, projeto_id=liberado.anuncio_id, titulo=liberado.anuncio.titulo,
        valor=centavos_para_reais(liberado.valor_centavos), valor_centavos=liberado.valor_centavos,
        status=liberado.status.value, conteudo_digital=liberado.anuncio.conteudo_digital,
    )

def _executar(acao, *args, **kwargs):
    """Chama uma ação do escrow e traduz a recusa em erro HTTP com mensagem amigável."""
    try:
        return acao(*args, **kwargs)
    except crud.AcaoRecusada as e:
        raise HTTPException(status_code=e.status_http, detail=e.mensagem)


def _pedido_detalhe(p: models.Pedido) -> schemas.PedidoDetalhe:
    return schemas.PedidoDetalhe(
        id=p.id, projeto_id=p.anuncio_id, titulo=p.anuncio.titulo,
        valor=centavos_para_reais(p.valor_centavos), valor_centavos=p.valor_centavos,
        status=p.status.value, data_criacao=p.criado_em,
        pix_expira_em=p.pix_expira_em, pago_em=p.pago_em, liberar_ate=p.liberar_ate,
        historico=[
            schemas.EventoPedido(
                de_status=e.de_status, para_status=e.para_status, ator=e.ator_papel,
                motivo=e.motivo, criado_em=e.criado_em,
            )
            for e in p.eventos
        ],
    )


@app.get("/pedidos/{pedido_id}", response_model=schemas.PedidoDetalhe, tags=["Escrow / Pix"])
def detalhe_do_pedido(
    pedido_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """Pedido com o histórico completo. Visível para comprador, vendedor e mediação."""
    pedido = crud.get_pedido_com_historico(db, pedido_id)
    envolvido = pedido and current_user.id in (pedido.comprador_id, pedido.vendedor_id)
    if not pedido or not (envolvido or current_user.is_admin):
        raise HTTPException(status_code=404, detail=crud.NAO_ENCONTRADO)
    return _pedido_detalhe(pedido)


@app.post("/pedidos/{pedido_id}/cancelar", response_model=schemas.PedidoDetalhe, tags=["Escrow / Pix"])
def cancelar_pedido(
    pedido_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """Comprador desiste de um Pix ainda não pago. A unidade volta ao estoque."""
    pedido = _executar(crud.cancelar_pedido, db, pedido_id, current_user.id)
    return _pedido_detalhe(pedido)


@app.post("/pedidos/{pedido_id}/disputa", response_model=schemas.PedidoDetalhe, tags=["Escrow / Pix"])
def abrir_disputa(
    pedido_id: int,
    dados: schemas.Motivo,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """
    Comprador contesta um pedido pago (não recebeu, veio diferente...). O
    dinheiro fica retido até o vendedor reembolsar, o comprador desistir
    (liberando com o código) ou a mediação decidir.
    """
    pedido = _executar(crud.abrir_disputa, db, pedido_id, current_user.id, dados.motivo)
    return _pedido_detalhe(pedido)


@app.post("/pedidos/{pedido_id}/estornar", response_model=schemas.PedidoDetalhe, tags=["Escrow / Pix"])
def estornar_pedido(
    pedido_id: int,
    dados: schemas.Motivo,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """Vendedor reembolsa o comprador de um pedido pago (em escrow ou em disputa)."""
    pedido = _executar(crud.estornar_pelo_vendedor, db, pedido_id, current_user.id, dados.motivo)
    return _pedido_detalhe(pedido)


@app.get("/vendedor/{vendedor_id}/vendas", response_model=List[schemas.VendaDoVendedor], tags=["Usuários"])
def vendas_do_vendedor(
    vendedor_id: int,
    current_user: models.Usuario = Depends(security.get_current_user),
    db: Session = Depends(get_db),
):
    """Vendas do próprio vendedor (sem o código de liberação do comprador)."""
    if current_user.id != vendedor_id:
        raise HTTPException(status_code=403, detail="Você só pode ver as suas próprias vendas.")
    vendas = []
    for p in crud.get_vendas_do_vendedor(db, vendedor_id):
        disputa = next((e.motivo for e in reversed(p.eventos) if e.para_status == "em_disputa"), None)
        vendas.append(schemas.VendaDoVendedor(
            id=p.id, projeto_id=p.anuncio_id, titulo=p.anuncio.titulo,
            valor=centavos_para_reais(p.valor_centavos), valor_centavos=p.valor_centavos,
            status=p.status.value, comprador_nome=p.comprador.nome, data_criacao=p.criado_em,
            liberar_ate=p.liberar_ate,
            motivo_disputa=disputa if p.status == models.StatusPedido.EM_DISPUTA else None,
        ))
    return vendas


def _exigir_admin(current_user: models.Usuario = Depends(security.get_current_user)) -> models.Usuario:
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Apenas a mediação pode fazer isso.")
    return current_user


# Mediação: só usuários com is_admin = true. Esse campo nunca é ligado pela
# API — veja backend/admin.py (python -m backend.admin promover <email>).
@app.get("/admin/disputas", response_model=List[schemas.PedidoDetalhe], tags=["Mediação"])
def listar_disputas(_admin: models.Usuario = Depends(_exigir_admin), db: Session = Depends(get_db)):
    """Disputas abertas, com o histórico de cada uma."""
    return [_pedido_detalhe(p) for p in crud.get_disputas_abertas(db)]


@app.post("/admin/pedidos/{pedido_id}/resolver", response_model=schemas.PedidoDetalhe, tags=["Mediação"])
def resolver_disputa(
    pedido_id: int,
    dados: schemas.ResolucaoDisputa,
    admin: models.Usuario = Depends(_exigir_admin),
    db: Session = Depends(get_db),
):
    """Mediação decide a disputa: libera ao vendedor ou estorna ao comprador."""
    pedido = _executar(crud.resolver_disputa, db, pedido_id, admin.id, dados.decisao, dados.motivo)
    return _pedido_detalhe(pedido)


@app.get("/health/vivo", tags=["Saúde"])
def processo_vivo():
    """
    Liveness: o processo está de pé e respondendo. Não toca no banco — é o
    caminho para o health check do Render. Um deploy com migração quebrada
    nem chega aqui: a aplicação se recusa a subir (veja o lifespan) e o
    Render mantém a versão anterior no ar.
    """
    return {"status": "ok"}


@app.get("/health", tags=["Saúde"])
async def healthcheck(db: Session = Depends(get_db)):
    """
    Prontidão: confere que o banco responde e que ele está na versão de
    schema que este código espera (migração head). Responde 503 se não, e
    nunca demora mais que HEALTH_TIMEOUT_SEGUNDOS — com o banco travado, a
    consulta ficaria pendurada por minutos.

    Use para conferir um deploy ou num monitor externo de tempos em tempos.
    NÃO use como health check do Render: ele chama a cada poucos segundos, e
    cada chamada acorda o banco (no Neon gratuito, isso consome a cota de
    computação). Para o Render, use /health/vivo — veja docs/DEPLOY.md.
    """
    esperado = migracoes.versao_esperada()
    try:
        atual = await asyncio.wait_for(
            run_in_threadpool(migracoes.versao_atual, db), timeout=settings.HEALTH_TIMEOUT_SEGUNDOS
        )
    except Exception as e:
        print(f"⚠️  /health: banco indisponível ({type(e).__name__}: {e})")
        return JSONResponse(status_code=503, content={"status": "erro", "banco": "indisponível"})
    if atual != esperado:
        return JSONResponse(
            status_code=503,
            content={"status": "erro", "banco": "ok", "migracao": atual, "esperada": esperado},
        )
    return {"status": "ok", "banco": "ok", "migracao": atual}

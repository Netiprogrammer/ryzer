"""Fase 3: health check de verdade, proteção do login e custo do bcrypt."""
import json
from datetime import timedelta

import bcrypt
import pytest
from pydantic import ValidationError
from sqlalchemy import text

from backend import crud, migracoes, models, security
from backend.config import Settings, settings
from backend.database import get_db
from backend.main import app
from backend.tempo import agora_utc
from tests.conftest import auth_header, cadastrar_e_logar


def _sessao():
    return next(app.dependency_overrides[get_db]())


def _carimbar(versao):
    """O banco dos testes é criado sem Alembic; aqui fingimos que ele está na versão dada."""
    db = _sessao()
    db.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
    db.execute(text("DELETE FROM alembic_version"))
    db.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": versao})
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

def test_health_ok_com_banco_na_versao_esperada(client):
    _carimbar(migracoes.versao_esperada())
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "banco": "ok", "migracao": migracoes.versao_esperada()}


def test_health_503_se_migracao_nao_rodou(client):
    res = client.get("/health")          # banco sem alembic_version
    assert res.status_code == 503
    assert res.json()["migracao"] is None


def test_health_503_se_banco_esta_numa_versao_antiga(client):
    _carimbar("0002_anuncios_pedidos")
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["esperada"] == migracoes.versao_esperada()


def test_health_503_se_banco_fora_do_ar(client):
    class SessaoQuebrada:
        def connection(self):
            raise ConnectionError("banco fora do ar")

    anterior = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = lambda: SessaoQuebrada()
    try:
        res = client.get("/health")
    finally:
        app.dependency_overrides[get_db] = anterior
    assert res.status_code == 503 and res.json()["banco"] == "indisponível"


# ---------------------------------------------------------------------------
# Limite de tentativas de login
# ---------------------------------------------------------------------------

def _login(client, email, senha):
    return client.post("/login/", json={"email": email, "senha": senha})


def test_login_bloqueia_depois_de_muitas_senhas_erradas(client):
    cadastrar_e_logar(client, email="alvo@x.com", senha="senha-certa")
    for _ in range(settings.LOGIN_MAX_FALHAS):
        assert _login(client, "alvo@x.com", "chute").status_code == 401

    res = _login(client, "alvo@x.com", "senha-certa")   # nem a senha certa passa durante o bloqueio
    assert res.status_code == 429
    assert "Muitas tentativas" in res.json()["detail"]
    assert 0 < int(res.headers["Retry-After"]) <= settings.LOGIN_JANELA_MINUTOS * 60


def test_bloqueio_conta_o_email_sem_diferenciar_maiusculas(client):
    cadastrar_e_logar(client, email="alvo@x.com", senha="senha-certa")
    for i in range(settings.LOGIN_MAX_FALHAS):
        _login(client, "ALVO@x.com" if i % 2 else "alvo@x.com", "chute")
    assert _login(client, "Alvo@X.com", "senha-certa").status_code == 429


def test_bloqueio_e_por_email(client):
    cadastrar_e_logar(client, email="alvo@x.com", senha="senha-certa")
    cadastrar_e_logar(client, email="outro@x.com", senha="senha-dele")
    for _ in range(settings.LOGIN_MAX_FALHAS):
        _login(client, "alvo@x.com", "chute")
    assert _login(client, "outro@x.com", "senha-dele").status_code == 200


def test_bloqueio_vale_para_email_sem_conta(client):
    """Senão daria para descobrir quais e-mails têm conta: só os existentes seriam bloqueados."""
    for _ in range(settings.LOGIN_MAX_FALHAS):
        assert _login(client, "ninguem@x.com", "chute").status_code == 401
    assert _login(client, "ninguem@x.com", "chute").status_code == 429


def test_bloqueio_acaba_quando_a_janela_passa_e_login_certo_zera_o_contador(client):
    cadastrar_e_logar(client, email="alvo@x.com", senha="senha-certa")
    for _ in range(settings.LOGIN_MAX_FALHAS):
        _login(client, "alvo@x.com", "chute")

    db = _sessao()   # "volta no tempo": as falhas passam a ser de antes da janela
    for t in db.query(models.TentativaLogin):
        t.criado_em = agora_utc() - timedelta(minutes=settings.LOGIN_JANELA_MINUTOS, seconds=1)
    db.commit()

    _login(client, "alvo@x.com", "chute")                       # uma falha nova, dentro da janela
    assert _login(client, "alvo@x.com", "senha-certa").status_code == 200
    assert crud.falhas_de_login_recentes(db, "alvo@x.com") == []  # sucesso zerou o contador
    db.close()


def test_faxina_apaga_so_tentativas_fora_da_janela(client):
    db = _sessao()
    db.add_all([
        models.TentativaLogin(email="a@x.com", criado_em=agora_utc() - timedelta(days=1)),
        models.TentativaLogin(email="a@x.com", criado_em=agora_utc()),
    ])
    db.commit()
    assert crud.apagar_tentativas_antigas(db) == 1
    assert db.query(models.TentativaLogin).count() == 1
    db.close()


def test_email_inexistente_gasta_o_mesmo_tempo_de_verificacao(client, monkeypatch):
    chamadas = []
    original = security.verificar_senha
    monkeypatch.setattr(security, "verificar_senha", lambda s, h: chamadas.append(h) or original(s, h))
    _login(client, "ninguem@x.com", "qualquer")
    assert chamadas == [security._HASH_FALSO]   # um bcrypt de verdade foi feito mesmo sem conta


# ---------------------------------------------------------------------------
# Custo do bcrypt
# ---------------------------------------------------------------------------

def test_custo_do_bcrypt_vem_da_configuracao(client):
    uid, _ = cadastrar_e_logar(client, email="custo@x.com")
    db = _sessao()
    assert db.get(models.Usuario, uid).senha_hash.startswith(f"$2b${settings.BCRYPT_ROUNDS:02d}$")
    db.close()


def test_hash_com_outro_custo_continua_valido():
    """Mudar BCRYPT_ROUNDS não invalida senhas antigas: o custo fica gravado no próprio hash."""
    antigo = bcrypt.hashpw(b"minha-senha", bcrypt.gensalt(rounds=12)).decode()
    assert security.verificar_senha("minha-senha", antigo)
    assert not security.verificar_senha("outra", antigo)


def test_rotas_autenticadas_seguem_funcionando(client):
    uid, token = cadastrar_e_logar(client)
    assert client.get(f"/usuarios/{uid}/pedidos", headers=auth_header(token)).status_code == 200


# ---------------------------------------------------------------------------
# Correções da revisão de QA
# ---------------------------------------------------------------------------

def test_health_responde_503_rapido_se_o_banco_trava(client, monkeypatch):
    """Banco que não responde (rede travada): 503 dentro do limite, sem pendurar."""
    import time as _time

    class SessaoTravada:
        def connection(self):
            _time.sleep(5)

    monkeypatch.setattr(settings, "HEALTH_TIMEOUT_SEGUNDOS", 0.5)
    anterior = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = lambda: SessaoTravada()
    try:
        inicio = _time.monotonic()
        res = client.get("/health")
        duracao = _time.monotonic() - inicio
    finally:
        app.dependency_overrides[get_db] = anterior
    assert res.status_code == 503
    assert duracao < 2


def test_sentry_nao_envia_senha_nem_token():
    """
    Roda num processo separado (o Sentry é global): liga o Sentry com um DSN
    falso, provoca um erro no /login/ e no meio de uma rota autenticada, e
    procura a senha e o token em tudo que seria enviado.
    """
    import subprocess
    import sys

    script = r"""
import json, os
os.environ.update(SENTRY_DSN="https://chave@o0.ingest.sentry.io/0", PREPARAR_BANCO_NO_STARTUP="false",
                  PROCESSAR_PRAZOS_EM_SEGUNDO_PLANO="false", BCRYPT_ROUNDS="4", AMBIENTE="testes",
                  DATABASE_URL="sqlite://", SECRET_KEY="x")
import sentry_sdk
from sentry_sdk.transport import Transport
class SemRede(Transport):
    def capture_envelope(self, envelope):
        pass
eventos = []
_init = sentry_sdk.init
def init_capturando(*a, **kw):
    kw["before_send"] = lambda evento, dica: eventos.append(evento) and None
    kw["transport"] = SemRede          # nada sai da máquina durante o teste
    return _init(*a, **kw)
sentry_sdk.init = init_capturando
from fastapi.testclient import TestClient
from backend import crud
from backend.main import app
from backend.security import criar_token_acesso
def explode(*a, **k):
    raise RuntimeError("erro de teste")
crud.autenticar = explode
crud.get_pedidos_por_comprador = explode
token = criar_token_acesso({"sub": "1"})
c = TestClient(app, raise_server_exceptions=False)
c.post("/login/", json={"email": "vitima@x.com", "senha": "SENHA-SECRETA-123"})
from backend import security, models
app.dependency_overrides[security.get_current_user] = lambda: models.Usuario(id=1, nome="n", email="e", senha_hash="h")
c.get("/usuarios/1/pedidos", headers={"Authorization": "Bearer " + token})
sentry_sdk.flush()
print(json.dumps({"n": len(eventos), "token": token, "tudo": json.dumps(eventos, default=str)}))
"""
    saida = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert saida.returncode == 0, saida.stderr[-2000:]
    resultado = json.loads(saida.stdout.strip().splitlines()[-1])
    assert resultado["n"] == 2, "os dois erros deveriam ter sido capturados"
    for segredo in ("SENHA-SECRETA-123", resultado["token"]):
        assert segredo not in resultado["tudo"]


@pytest.mark.parametrize("variavel, valor", [
    ("LOGIN_MAX_FALHAS", 0), ("LOGIN_JANELA_MINUTOS", 0), ("BCRYPT_ROUNDS", 3), ("BCRYPT_ROUNDS", 40),
    ("PIX_EXPIRA_MINUTOS", 0), ("PRAZOS_INTERVALO_SEGUNDOS", 0),
])
def test_configuracao_invalida_e_recusada(variavel, valor):
    with pytest.raises(ValidationError):
        Settings(AMBIENTE="testes", **{variavel: valor})


def test_bcrypt_fraco_e_recusado_em_producao():
    with pytest.raises(ValidationError, match="BCRYPT_ROUNDS"):
        Settings(AMBIENTE="producao", BCRYPT_ROUNDS=4)
    assert Settings(AMBIENTE="staging", BCRYPT_ROUNDS=12).BCRYPT_ROUNDS == 12


def test_login_certo_refaz_hash_com_custo_antigo(client):
    uid, _ = cadastrar_e_logar(client, email="antigo@x.com", senha="senha-antiga")
    db = _sessao()
    db.get(models.Usuario, uid).senha_hash = bcrypt.hashpw(b"senha-antiga", bcrypt.gensalt(rounds=5)).decode()
    db.commit()
    assert _login(client, "antigo@x.com", "senha-antiga").status_code == 200
    db.expire_all()
    novo = db.get(models.Usuario, uid).senha_hash
    assert novo.startswith(f"$2b${settings.BCRYPT_ROUNDS:02d}$")
    assert security.verificar_senha("senha-antiga", novo)
    db.close()


def test_checkout_recupera_estoque_de_reserva_vencida(client):
    """Sem esperar o processador: a última unidade presa num Pix vencido volta na hora do checkout."""
    _, tv = cadastrar_e_logar(client, email="v@x.com")
    _, tc1 = cadastrar_e_logar(client, email="c1@x.com")
    _, tc2 = cadastrar_e_logar(client, email="c2@x.com")
    anuncio = client.post("/projetos/", json={"titulo": "Único", "valor": 10, "conteudo_digital": "x"},
                          headers=auth_header(tv)).json()["id"]
    pedido = client.post(f"/projetos/{anuncio}/checkout/pix/", headers=auth_header(tc1)).json()["pedido_id"]
    assert client.post(f"/projetos/{anuncio}/checkout/pix/", headers=auth_header(tc2)).status_code == 409

    db = _sessao()
    db.get(models.Pedido, pedido).pix_expira_em = agora_utc() - timedelta(seconds=1)
    db.commit()
    db.close()

    assert client.post(f"/projetos/{anuncio}/checkout/pix/", headers=auth_header(tc2)).status_code == 200
    assert client.get(f"/pedidos/{pedido}", headers=auth_header(tc1)).json()["status"] == "cancelado"

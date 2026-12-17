"""
Testes ponta a ponta no navegador (Playwright), contra um servidor de verdade:
gunicorn com 2 workers, Postgres, migrações na subida e o processador de
prazos ligado — o mesmo jeito que roda em produção.

Não rodam no `pytest` comum (são mais lentos e precisam de navegador e
Postgres). Para rodar:

    pip install playwright && playwright install chromium
    RYZER_E2E=1 TEST_POSTGRES_URL=postgresql://usuario:senha@localhost:5432/postgres pytest tests/e2e -v

O CI roda num job separado.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[2]
LOGIN_MAX_FALHAS = 5

if not os.environ.get("RYZER_E2E"):
    collect_ignore_glob = ["test_*.py"]


def _porta_livre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def banco_e2e():
    from sqlalchemy import create_engine, text

    url_pg = os.environ.get("TEST_POSTGRES_URL")
    if not url_pg:
        pytest.skip("os testes no navegador precisam de TEST_POSTGRES_URL")
    admin = create_engine(url_pg.replace("postgresql://", "postgresql+psycopg2://", 1), isolation_level="AUTOCOMMIT")
    nome = f"ryzer_e2e_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{nome}"'))
    yield admin.url.set(database=nome).render_as_string(hide_password=False).replace("+psycopg2", "")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE "{nome}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="session")
def servidor(banco_e2e):
    """Sobe o app num banco vazio e espera o /health ficar pronto (migrações aplicadas)."""
    porta = _porta_livre()
    env = {
        **os.environ,
        "DATABASE_URL": banco_e2e,
        "SECRET_KEY": "chave-dos-testes-no-navegador",
        "PREPARAR_BANCO_NO_STARTUP": "true",
        "PROCESSAR_PRAZOS_EM_SEGUNDO_PLANO": "true",
        "PRAZOS_INTERVALO_SEGUNDOS": "2",   # processador de prazos varrendo a cada 2 s
        "LOGIN_MAX_FALHAS": str(LOGIN_MAX_FALHAS),
        "BCRYPT_ROUNDS": "4",
        "AMBIENTE": "e2e",
    }
    log = open(RAIZ / "e2e-servidor.log", "w")
    processo = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "backend.main:app", "-w", "2",
         "-k", "uvicorn.workers.UvicornWorker", "-b", f"127.0.0.1:{porta}"],
        cwd=RAIZ, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{porta}"
    try:
        for _ in range(120):
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as r:
                    if r.status == 200:
                        break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            if processo.poll() is not None:
                raise RuntimeError("o servidor caiu ao subir; veja e2e-servidor.log")
            time.sleep(0.5)
        else:
            raise RuntimeError("o /health não ficou pronto em 60 s; veja e2e-servidor.log")
        yield {"url": base, "database_url": banco_e2e}
    finally:
        processo.terminate()
        try:
            processo.wait(timeout=20)
        except subprocess.TimeoutExpired:
            processo.kill()
            processo.wait()
        log.close()


class Api:
    """Atalhos para preparar cenários pela API (mais rápido que pela tela)."""

    def __init__(self, base):
        self.base = base

    def chamar(self, metodo, rota, token=None, corpo=None):
        cabecalhos = {"Content-Type": "application/json"}
        if token:
            cabecalhos["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + rota, method=metodo, headers=cabecalhos,
                                     data=json.dumps(corpo).encode() if corpo is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def conta(self, nome, senha="senha123"):
        email = f"{nome.lower().replace(' ', '.')}.{uuid.uuid4().hex[:6]}@e2e.test"
        assert self.chamar("POST", "/usuarios/", corpo={"nome": nome, "email": email, "senha": senha})[0] == 200
        login = self.chamar("POST", "/login/", corpo={"email": email, "senha": senha})[1]
        return {"email": email, "senha": senha, "token": login["access_token"], "id": login["usuario_id"]}

    def anuncio(self, vendedor, titulo, valor, estoque=1):
        status, corpo = self.chamar("POST", "/projetos/", vendedor["token"], {
            "titulo": titulo, "valor": valor, "categoria": "software",
            "conteudo_digital": f"conteúdo de {titulo}", "estoque": estoque,
        })
        assert status == 200, corpo
        return corpo["id"]


@pytest.fixture
def api(servidor):
    return Api(servidor["url"])


@pytest.fixture
def navegador():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def abrir(navegador, servidor):
    """Abre uma aba (no fuso de Manaus) e, no fim do teste, exige zero erros de JavaScript."""
    erros, contextos = [], []

    def _abrir(fuso="America/Manaus"):
        contexto = navegador.new_context(timezone_id=fuso, locale="pt-BR")
        contextos.append(contexto)
        pagina = contexto.new_page()
        pagina.set_default_timeout(15000)
        pagina.on("pageerror", lambda e: erros.append(str(e)))
        # Ícones e fontes vêm de CDN; em ambientes sem internet, respondemos vazio.
        pagina.route(re.compile(r"(cdnjs\.cloudflare|fonts\.googleapis|fonts\.gstatic)\.com"),
                     lambda rota: rota.fulfill(body="", content_type="text/css"))
        pagina.goto(servidor["url"])
        return pagina

    yield _abrir
    for contexto in contextos:
        contexto.close()
    assert not erros, f"erros de JavaScript na página: {erros}"

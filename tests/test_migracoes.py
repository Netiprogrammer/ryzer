"""
Migrações do banco (Alembic).

Rodam sempre em SQLite e também em Postgres quando a variável
TEST_POSTGRES_URL aponta para um servidor (o CI sobe um). Exemplo local:
    TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5433/postgres pytest tests/test_migracoes.py
"""
import os
import threading
import uuid
from datetime import datetime

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from backend import crud, models
from backend.database import Base
from backend.migracoes import BASELINE, _config, migrar

PG_URL = os.environ.get("TEST_POSTGRES_URL")
BACKENDS = ["sqlite"] + (["postgresql"] if PG_URL else [])


@pytest.fixture(params=BACKENDS)
def engine(request, tmp_path):
    if request.param == "sqlite":
        eng = create_engine(f"sqlite:///{tmp_path / 'teste.db'}")
        yield eng
        eng.dispose()
        return
    # Postgres: um banco novo e descartável por teste.
    nome = f"ryzer_mig_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL.replace("postgresql://", "postgresql+psycopg2://", 1),
                          isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{nome}"'))
    url = admin.url.set(database=nome)
    eng = create_engine(url)
    yield eng
    eng.dispose()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE "{nome}" WITH (FORCE)'))
    admin.dispose()


def _criar_banco_legado(engine):
    """Recria o banco como o antigo create_all deixava: tabelas, mas sem alembic_version."""
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, BASELINE)
        conn.execute(text("DROP TABLE alembic_version"))


def _versao(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_banco_novo_chega_ao_head_igual_aos_models(engine):
    migrar(engine)
    assert _versao(engine) == "0002_anuncios_pedidos"
    with engine.connect() as conn:
        diferencas = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diferencas == [], f"Models e migrações divergem: {diferencas}"


def test_migrar_duas_vezes_nao_faz_nada(engine):
    migrar(engine)
    migrar(engine)
    assert _versao(engine) == "0002_anuncios_pedidos"


def test_banco_legado_e_carimbado_e_os_dados_migrados(engine):
    _criar_banco_legado(engine)
    t0 = datetime(2026, 11, 1, 12, 0, 0)
    with engine.begin() as c:
        for i, nome in [(1, "Vendedor"), (2, "Comprador"), (3, "Outro")]:
            c.execute(text("INSERT INTO usuarios (id, nome, email, senha_hash) VALUES (:i, :n, :e, 'h')"),
                      {"i": i, "n": nome, "e": f"u{i}@x.com"})
        linhas = [
            # id, valor, status, cliente, codigo, txid
            (10, 4299.90, "ABERTO", None, None, None),
            (11, 0.1, "AGUARDANDO_PAGAMENTO", 2, None, "tx11"),
            (12, 349.9, "PAGAMENTO_RETIDO", 2, "123456", "tx12"),
            (13, 197.0, "FINALIZADO", 3, "654321", "tx13"),
            (14, 50.0, "CANCELADO", None, None, None),
            (15, 80.0, "AGUARDANDO_PAGAMENTO", None, None, None),  # Pix pendente sem comprador
        ]
        for pid, valor, status, cliente, codigo, txid in linhas:
            c.execute(text(
                "INSERT INTO projetos (id, titulo, valor, categoria, cliente_id, vendedor_id, status, "
                "data_criacao, valor_no_escrow, conteudo_digital, codigo_verificacao, pix_txid, pix_copia_cola) "
                "VALUES (:id, :t, :v, 'hardware', :c, 1, :s, :d, 0, 'segredo', :cod, :tx, :cc)"
            ), {"id": pid, "t": f"Produto {pid}", "v": valor, "c": cliente, "s": status, "d": t0,
                "cod": codigo, "tx": txid, "cc": f"PIX-{pid}" if txid else None})

    migrar(engine)

    assert _versao(engine) == "0002_anuncios_pedidos"
    assert "projetos" not in inspect(engine).get_table_names()
    with engine.connect() as c:
        anuncios = {r.id: r for r in c.execute(text("SELECT * FROM anuncios"))}
        pedidos = {r.anuncio_id: r for r in c.execute(text("SELECT * FROM pedidos"))}
        n_eventos = c.execute(text("SELECT COUNT(*) FROM pedido_eventos")).scalar_one()

    # ids preservados e dinheiro convertido sem erro de float
    assert set(anuncios) == {10, 11, 12, 13, 14, 15}
    assert anuncios[10].preco_centavos == 429990
    assert anuncios[11].preco_centavos == 10
    # estoque/ativo de acordo com a situação antiga
    assert (anuncios[10].estoque, bool(anuncios[10].ativo)) == (1, True)   # estava à venda
    assert (anuncios[11].estoque, bool(anuncios[11].ativo)) == (0, True)   # reservado
    assert (anuncios[13].estoque, bool(anuncios[13].ativo)) == (0, True)   # vendido
    assert (anuncios[14].estoque, bool(anuncios[14].ativo)) == (0, False)  # cancelado
    assert (anuncios[15].estoque, bool(anuncios[15].ativo)) == (1, True)   # volta à venda
    # um pedido por venda que tinha comprador
    assert set(pedidos) == {11, 12, 13}
    assert pedidos[11].status == "aguardando_pagamento" and pedidos[11].valor_centavos == 10
    assert pedidos[12].status == "pagamento_retido" and pedidos[12].codigo_verificacao == "123456"
    assert pedidos[13].status == "finalizado" and pedidos[13].comprador_id == 3
    assert pedidos[12].pix_txid == "tx12"
    assert n_eventos == 3
    if engine.dialect.name == "postgresql":
        with engine.connect() as c:
            tipo = c.execute(text("SELECT 1 FROM pg_type WHERE typname = 'statusprojeto'")).first()
        assert tipo is None, "o tipo ENUM legado deveria ter sido removido"

    # A aplicação continua funcionando em cima dos dados migrados: um anúncio
    # novo não colide com os ids antigos (sequência do Postgres ajustada).
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        novo = models.Anuncio(vendedor_id=1, titulo="Novo", categoria="geral",
                              preco_centavos=100, estoque=1, ativo=True)
        db.add(novo)
        db.commit()
        assert novo.id > 15
        # e o comprador consegue liberar o pedido que estava em escrow
        assert crud.validar_entrega_e_liberar(db, pedidos[12].id, "123456") is not None


def test_precos_legados_invalidos_nao_quebram_a_migracao(engine):
    """
    A API antiga chegou a aceitar valores sem validação. NaN, infinito,
    negativos e valores acima do teto (que estourariam o INTEGER do Postgres)
    não podem derrubar a migração nem virar venda com valor inventado.
    """
    _criar_banco_legado(engine)
    invalidos = [3e7, float("inf"), -5.0, 0.0]
    if engine.dialect.name == "postgresql":
        invalidos.append(float("nan"))  # o SQLite guarda NaN como NULL
    with engine.begin() as c:
        c.execute(text("INSERT INTO usuarios (id, nome, email, senha_hash) VALUES (1, 'V', 'v@x.com', 'h'), (2, 'C', 'c@x.com', 'h')"))
        c.execute(text("INSERT INTO projetos (id, titulo, valor, categoria, vendedor_id, status) "
                       "VALUES (1, 'Válido', 10.0, 'geral', 1, 'ABERTO')"))
        for i, valor in enumerate(invalidos, start=2):
            c.execute(text("INSERT INTO projetos (id, titulo, valor, categoria, vendedor_id, cliente_id, status) "
                           "VALUES (:id, 'Inválido', :v, 'geral', 1, 2, 'FINALIZADO')"), {"id": i, "v": valor})

    migrar(engine)

    with engine.connect() as c:
        anuncios = {r.id: r for r in c.execute(text("SELECT * FROM anuncios"))}
        n_pedidos = c.execute(text("SELECT COUNT(*) FROM pedidos")).scalar_one()
    assert anuncios[1].preco_centavos == 1000 and bool(anuncios[1].ativo)
    for i in range(2, len(invalidos) + 2):
        assert not bool(anuncios[i].ativo) and anuncios[i].estoque == 0
    assert n_pedidos == 0   # nenhuma venda com valor inventado


def test_banco_com_alembic_version_vazia_e_carimbado(engine):
    """Uma primeira tentativa que falhou no SQLite pode deixar a tabela de versão criada, mas vazia."""
    _criar_banco_legado(engine)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    migrar(engine)
    assert _versao(engine) == "0002_anuncios_pedidos"


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_compras_simultaneas_nao_vendem_alem_do_estoque(engine):
    """
    10 compradores tentam comprar ao mesmo tempo um anúncio com 3 unidades.
    O SELECT ... FOR UPDATE do checkout tem que garantir exatamente 3 vendas.
    (Só faz sentido no Postgres: o SQLite não tem lock de linha.)
    """
    if engine.dialect.name != "postgresql":
        pytest.skip("só no Postgres")
    migrar(engine)
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        usuarios = [models.Usuario(nome=f"U{i}", email=f"u{i}@x.com", senha_hash="h") for i in range(11)]
        db.add_all(usuarios)
        db.flush()
        anuncio = models.Anuncio(vendedor_id=usuarios[0].id, titulo="Disputado", categoria="geral",
                                 preco_centavos=1000, estoque=3, ativo=True)
        db.add(anuncio)
        db.commit()
        anuncio_id, compradores = anuncio.id, [u.id for u in usuarios[1:]]

    largada = threading.Barrier(len(compradores))
    resultados = []

    def comprar(comprador_id):
        with Sessao() as db:
            largada.wait()
            try:
                crud.criar_pedido_pix(db, anuncio_id, comprador_id)
                resultados.append("ok")
            except crud.CheckoutRecusado as e:
                resultados.append(e.status_http)

    threads = [threading.Thread(target=comprar, args=(c,)) for c in compradores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert resultados.count("ok") == 3
    assert resultados.count(409) == 7
    with Sessao() as db:
        assert db.get(models.Anuncio, anuncio_id).estoque == 0
        assert db.query(models.Pedido).filter_by(anuncio_id=anuncio_id).count() == 3


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_liberacao_dupla_nao_finaliza_duas_vezes(engine):
    """
    Duplo clique em "Confirmar recebimento": a requisição B carrega o pedido
    (ainda em escrow) para checar o dono; a requisição A finaliza e grava;
    quando B chega na liberação, tem que ler o status ATUAL do banco (com o
    lock) e recusar — e não usar o objeto antigo que já estava na sessão.
    """
    if engine.dialect.name != "postgresql":
        pytest.skip("só no Postgres")
    migrar(engine)
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        v = models.Usuario(nome="V", email="v@x.com", senha_hash="h")
        c = models.Usuario(nome="C", email="c@x.com", senha_hash="h")
        db.add_all([v, c])
        db.flush()
        a = models.Anuncio(vendedor_id=v.id, titulo="X", categoria="geral",
                           preco_centavos=1000, estoque=1, ativo=True)
        db.add(a)
        db.commit()
        anuncio_id, comprador_id = a.id, c.id
    with Sessao() as db:
        pedido_id = crud.criar_pedido_pix(db, anuncio_id, comprador_id)["pedido"].id
    with Sessao() as db:
        codigo = crud.confirmar_pagamento_pix(db, pedido_id, comprador_id).codigo_verificacao

    requisicao_b = Sessao()
    # Guardamos a referência, como a rota faz (a sessão só mantém objetos
    # que ainda estão referenciados em algum lugar).
    pedido_visto_por_b = crud.get_pedido_by_id(requisicao_b, pedido_id)
    assert pedido_visto_por_b.status == models.StatusPedido.PAGAMENTO_RETIDO
    with Sessao() as requisicao_a:
        crud.get_pedido_by_id(requisicao_a, pedido_id)
        assert crud.validar_entrega_e_liberar(requisicao_a, pedido_id, codigo) is not None
    assert crud.validar_entrega_e_liberar(requisicao_b, pedido_id, codigo) is None
    requisicao_b.close()

    with engine.connect() as conn:
        finalizacoes = conn.execute(text(
            "SELECT COUNT(*) FROM pedido_eventos WHERE pedido_id = :p AND para_status = 'finalizado'"
        ), {"p": pedido_id}).scalar_one()
    assert finalizacoes == 1

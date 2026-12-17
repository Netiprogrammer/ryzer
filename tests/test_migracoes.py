"""
Migrações do banco (Alembic).

Rodam sempre em SQLite e também em Postgres quando a variável
TEST_POSTGRES_URL aponta para um servidor (o CI sobe um). Exemplo local:
    TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5433/postgres pytest tests/test_migracoes.py
"""
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend import crud, models
from backend.database import Base
from backend.migracoes import BASELINE, _config, migrar
from backend.tempo import agora_utc

HEAD = ScriptDirectory.from_config(_config()).get_current_head()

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
    assert _versao(engine) == HEAD
    with engine.connect() as conn:
        diferencas = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diferencas == [], f"Models e migrações divergem: {diferencas}"


def test_migrar_duas_vezes_nao_faz_nada(engine):
    migrar(engine)
    migrar(engine)
    assert _versao(engine) == HEAD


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

    assert _versao(engine) == HEAD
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
    assert _versao(engine) == HEAD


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


def _upgrade_ate(engine, revisao):
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, revisao)


def _downgrade_ate(engine, revisao):
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, revisao)


def test_status_do_pedido_aceita_estados_novos_e_recusa_desconhecidos(engine):
    migrar(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO usuarios (id, nome, email, senha_hash) VALUES (1, 'V', 'v@x.com', 'h')"))
        c.execute(text("INSERT INTO anuncios (id, vendedor_id, titulo, categoria, preco_centavos, estoque, ativo, criado_em) "
                       "VALUES (1, 1, 'A', 'geral', 100, 1, true, :d)"), {"d": datetime.now()})

    def inserir(status):
        with engine.begin() as c:
            c.execute(text("INSERT INTO pedidos (anuncio_id, comprador_id, vendedor_id, valor_centavos, status, "
                           "criado_em, atualizado_em) VALUES (1, 1, 1, 100, :s, :d, :d)"),
                      {"s": status, "d": datetime.now()})

    for status in ("em_disputa", "estornado"):
        inserir(status)
    with pytest.raises(IntegrityError):
        inserir("status_inventado")


def test_0003_da_prazos_aos_pedidos_existentes_e_volta(engine, fuso_utc):
    _upgrade_ate(engine, "0002_anuncios_pedidos")
    criado = datetime(2026, 12, 1, 10, 0, 0)
    with engine.begin() as c:
        c.execute(text("INSERT INTO usuarios (id, nome, email, senha_hash) VALUES (1, 'V', 'v@x.com', 'h'), (2, 'C', 'c@x.com', 'h')"))
        c.execute(text("INSERT INTO anuncios (id, vendedor_id, titulo, categoria, preco_centavos, estoque, ativo, criado_em) "
                       "VALUES (1, 1, 'A', 'geral', 100, 0, true, :d)"), {"d": criado})
        for pid, status in ((1, "aguardando_pagamento"), (2, "pagamento_retido"), (3, "finalizado")):
            c.execute(text("INSERT INTO pedidos (id, anuncio_id, comprador_id, vendedor_id, valor_centavos, status, "
                           "criado_em, atualizado_em) VALUES (:i, 1, 2, 1, 100, :s, :d, :d)"),
                      {"i": pid, "s": status, "d": criado})
        # histórico antigo: um evento do sistema, um do comprador e um do vendedor
        for ator in (None, 2, 1):
            c.execute(text("INSERT INTO pedido_eventos (pedido_id, de_status, para_status, ator_id, criado_em) "
                           "VALUES (3, NULL, 'finalizado', :a, :d)"), {"a": ator, "d": criado})

    antes = agora_utc()
    migrar(engine)
    assert _versao(engine) == HEAD

    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        pendente, pago, finalizado = (db.get(models.Pedido, i) for i in (1, 2, 3))
        assert pendente.pix_expira_em == criado + timedelta(minutes=30)
        assert pago.pago_em == criado
        assert pago.liberar_ate >= antes + timedelta(days=7) - timedelta(seconds=5)
        assert finalizado.liberar_ate is None

        papeis = [e.ator_papel for e in db.query(models.PedidoEvento).order_by(models.PedidoEvento.id)]
        assert papeis == ["sistema", "comprador", "vendedor"]
        assert db.query(models.Usuario).filter(models.Usuario.is_admin.is_(True)).count() == 0

        # O Pix antigo (de dias atrás) expira na primeira varredura e devolve o estoque.
        assert crud.processar_prazos(db) == {"pix_expirados": 1, "liberados_automaticamente": 0}
        db.expire_all()
        assert db.get(models.Pedido, 1).status == models.StatusPedido.CANCELADO
        assert db.get(models.Anuncio, 1).estoque == 1

    # Volta para a 0002 (só é permitido sem pedidos nos estados novos) e sobe de novo.
    _downgrade_ate(engine, "0002_anuncios_pedidos")
    assert "pix_expira_em" not in {c["name"] for c in inspect(engine).get_columns("pedidos")}
    migrar(engine)
    assert _versao(engine) == HEAD


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_processador_de_prazos_em_varios_workers_nao_processa_duas_vezes(engine):
    """4 "workers" varrendo ao mesmo tempo: cada Pix vencido é cancelado uma única vez."""
    if engine.dialect.name != "postgresql":
        pytest.skip("só no Postgres")
    migrar(engine)
    Sessao = sessionmaker(bind=engine)
    vencido = agora_utc() - timedelta(minutes=1)
    with Sessao() as db:
        v = models.Usuario(nome="V", email="v@x.com", senha_hash="h")
        c = models.Usuario(nome="C", email="c@x.com", senha_hash="h")
        db.add_all([v, c])
        db.flush()
        a = models.Anuncio(vendedor_id=v.id, titulo="X", categoria="geral",
                           preco_centavos=1000, estoque=0, ativo=True)
        db.add(a)
        db.flush()
        for _ in range(300):
            p = models.Pedido(anuncio_id=a.id, comprador_id=c.id, vendedor_id=v.id, valor_centavos=1000,
                              status=models.StatusPedido.AGUARDANDO_PAGAMENTO, pix_expira_em=vencido)
            db.add(p)
        db.commit()
        anuncio_id = a.id

    largada = threading.Barrier(4)
    totais = []

    def worker():
        with Sessao() as db:
            largada.wait()
            totais.append(crud.processar_prazos(db, lote=25)["pix_expirados"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(totais) == 300
    with Sessao() as db:
        assert db.get(models.Anuncio, anuncio_id).estoque == 300   # cada unidade devolvida uma vez
        assert db.query(models.PedidoEvento).filter_by(para_status="cancelado").count() == 300


def test_downgrade_da_0003_recusa_se_houver_pedidos_nos_estados_novos(engine):
    migrar(engine)
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        v = models.Usuario(nome="V", email="v@x.com", senha_hash="h")
        db.add(v)
        db.flush()
        a = models.Anuncio(vendedor_id=v.id, titulo="X", categoria="geral", preco_centavos=100, estoque=1, ativo=True)
        db.add(a)
        db.flush()
        db.add(models.Pedido(anuncio_id=a.id, comprador_id=v.id, vendedor_id=v.id, valor_centavos=100,
                             status=models.StatusPedido.EM_DISPUTA))
        db.commit()
    with pytest.raises(RuntimeError, match="disputa ou estornados"):
        _downgrade_ate(engine, "0002_anuncios_pedidos")
    assert _versao(engine) == HEAD


def test_comando_de_admin_promove_e_rebaixa(engine, monkeypatch, capsys):
    from backend import admin
    migrar(engine)
    monkeypatch.setattr(admin, "SessionLocal", sessionmaker(bind=engine))
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        db.add(models.Usuario(nome="M", email="Mediador@x.com", senha_hash="h"))
        db.commit()

    assert admin.main(["promover", "mediador@X.com"]) == 0
    assert admin.listar_admins() == ["Mediador@x.com"]
    assert admin.main(["rebaixar", "mediador@x.com"]) == 0
    assert admin.listar_admins() == []
    assert admin.main(["promover", "ninguem@x.com"]) == 1
    assert admin.main(["qualquer"]) == 2


# ---------------------------------------------------------------------------
# Corridas no Postgres (cenários levantados na revisão de QA)
# ---------------------------------------------------------------------------

def _cenario_pg(engine):
    if engine.dialect.name != "postgresql":
        pytest.skip("só no Postgres")
    migrar(engine)
    Sessao = sessionmaker(bind=engine)
    with Sessao() as db:
        v = models.Usuario(nome="V", email="v@x.com", senha_hash="h")
        c = models.Usuario(nome="C", email="c@x.com", senha_hash="h")
        db.add_all([v, c])
        db.commit()
        return Sessao, v.id, c.id


def _novo(Sessao, modelo, **campos):
    with Sessao() as db:
        obj = modelo(**campos)
        db.add(obj)
        db.commit()
        return obj.id


def _corrida(Sessao, funcoes):
    largada = threading.Barrier(len(funcoes))
    resultados = [None] * len(funcoes)

    def rodar(i, f):
        with Sessao() as db:
            largada.wait()
            try:
                resultados[i] = ("ok", f(db))
            except crud.AcaoRecusada as e:
                resultados[i] = ("recusada", e.status_http)
            except Exception as e:  # qualquer outra exceção é um defeito
                resultados[i] = ("ERRO", repr(e))

    threads = [threading.Thread(target=rodar, args=(i, f)) for i, f in enumerate(funcoes)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return resultados


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_corrida_pix_vencido_estoque_volta_uma_unica_vez(engine):
    """Dois processadores, cancelamento e pagamento ao mesmo tempo num Pix vencido."""
    Sessao, V, C = _cenario_pg(engine)
    for _ in range(15):
        aid = _novo(Sessao, models.Anuncio, vendedor_id=V, titulo="X", categoria="geral",
                    preco_centavos=1000, estoque=0, ativo=True)
        pid = _novo(Sessao, models.Pedido, anuncio_id=aid, comprador_id=C, vendedor_id=V, valor_centavos=1000,
                    status=models.StatusPedido.AGUARDANDO_PAGAMENTO,
                    pix_expira_em=agora_utc() - timedelta(seconds=1))
        resultados = _corrida(Sessao, [
            lambda db: crud.processar_prazos(db),
            lambda db: crud.processar_prazos(db),
            lambda db, pid=pid: crud.cancelar_pedido(db, pid, C).status.value,
            lambda db, pid=pid: crud.confirmar_pagamento_pix(db, pid, C).status.value,
        ])
        assert not [r for r in resultados if r[0] == "ERRO"], resultados
        with Sessao() as db:
            assert db.get(models.Anuncio, aid).estoque == 1, resultados
            assert db.query(models.PedidoEvento).filter_by(pedido_id=pid, para_status="cancelado").count() == 1


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_corrida_no_fim_do_prazo_so_uma_saida_do_escrow(engine):
    """Processador, disputa, estorno e liberação no mesmo instante: só um vence."""
    Sessao, V, C = _cenario_pg(engine)
    for i in range(15):
        aid = _novo(Sessao, models.Anuncio, vendedor_id=V, titulo="X", categoria="geral",
                    preco_centavos=1000, estoque=0, ativo=True)
        # metade com o prazo já vencido, metade ainda em dia
        pid = _novo(Sessao, models.Pedido, anuncio_id=aid, comprador_id=C, vendedor_id=V, valor_centavos=1000,
                    status=models.StatusPedido.PAGAMENTO_RETIDO, codigo_verificacao="123456",
                    liberar_ate=agora_utc() + timedelta(seconds=-5 if i % 2 else 5))
        resultados = _corrida(Sessao, [
            lambda db: crud.processar_prazos(db),
            lambda db, pid=pid: crud.abrir_disputa(db, pid, C, "nao recebi").status.value,
            lambda db, pid=pid: crud.estornar_pelo_vendedor(db, pid, V, "sem estoque").status.value,
            lambda db, pid=pid: crud.validar_entrega_e_liberar(db, pid, "123456") is not None,
        ])
        assert not [r for r in resultados if r[0] == "ERRO"], resultados
        with Sessao() as db:
            saidas = db.query(models.PedidoEvento).filter_by(pedido_id=pid, de_status="pagamento_retido").count()
            assert saidas == 1, resultados


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_processador_pula_pedido_travado_em_vez_de_esperar(engine):
    """
    Um pedido vencido que outra transação está mexendo (lock de linha) é
    pulado e fica para a próxima rodada; os demais são processados na hora.
    """
    Sessao, V, C = _cenario_pg(engine)
    aid = _novo(Sessao, models.Anuncio, vendedor_id=V, titulo="X", categoria="geral",
                preco_centavos=1000, estoque=0, ativo=True)
    vencido = agora_utc() - timedelta(minutes=1)
    ids = [_novo(Sessao, models.Pedido, anuncio_id=aid, comprador_id=C, vendedor_id=V, valor_centavos=1000,
                 status=models.StatusPedido.AGUARDANDO_PAGAMENTO, pix_expira_em=vencido) for _ in range(3)]

    with engine.connect() as outra_transacao:
        outra_transacao.execute(text("SET lock_timeout = '3s'"))
        outra_transacao.execute(text("SELECT id FROM pedidos WHERE id = :i FOR UPDATE"), {"i": ids[0]})
        resultado = []
        t = threading.Thread(target=lambda: resultado.append(crud.processar_prazos(Sessao())))
        t.start()
        t.join(timeout=5)
        assert not t.is_alive(), "o processador ficou esperando o lock em vez de pular o pedido"
        assert resultado == [{"pix_expirados": 2, "liberados_automaticamente": 0}]
        outra_transacao.rollback()

    with Sessao() as db:
        assert crud.processar_prazos(db)["pix_expirados"] == 1   # o pulado é processado na rodada seguinte


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_varios_processadores_juntos_nao_dao_deadlock(engine):
    """Muitos Pix vencidos em vários anúncios, 4 processadores ao mesmo tempo (como os workers no deploy)."""
    Sessao, V, C = _cenario_pg(engine)
    anuncios = [_novo(Sessao, models.Anuncio, vendedor_id=V, titulo="X", categoria="geral",
                      preco_centavos=1000, estoque=0, ativo=True) for _ in range(10)]
    vencido = agora_utc() - timedelta(minutes=1)
    with Sessao() as db:
        for i in range(600):
            db.add(models.Pedido(anuncio_id=anuncios[(i * 7) % 10], comprador_id=C, vendedor_id=V,
                                 valor_centavos=1000, status=models.StatusPedido.AGUARDANDO_PAGAMENTO,
                                 pix_expira_em=vencido))
        db.commit()
    resultados = _corrida(Sessao, [lambda db: crud.processar_prazos(db, lote=50) for _ in range(4)])
    assert all(r[0] == "ok" for r in resultados), resultados
    assert sum(r[1]["pix_expirados"] for r in resultados) == 600
    with Sessao() as db:
        assert sum(db.get(models.Anuncio, a).estoque for a in anuncios) == 600


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_so_um_processador_por_vez(engine):
    """Se outro processo está com a vez (advisory lock), esta rodada é pulada, sem esperar."""
    Sessao, V, C = _cenario_pg(engine)
    aid = _novo(Sessao, models.Anuncio, vendedor_id=V, titulo="X", categoria="geral",
                preco_centavos=1000, estoque=0, ativo=True)
    _novo(Sessao, models.Pedido, anuncio_id=aid, comprador_id=C, vendedor_id=V, valor_centavos=1000,
          status=models.StatusPedido.AGUARDANDO_PAGAMENTO, pix_expira_em=agora_utc() - timedelta(minutes=1))

    with engine.connect() as outro_worker:
        outro_worker.execute(text("SELECT pg_advisory_lock(:k)"), {"k": crud._LOCK_PRAZOS})
        with Sessao() as db:
            assert crud.processar_prazos(db) == {"pix_expirados": 0, "liberados_automaticamente": 0}
        outro_worker.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": crud._LOCK_PRAZOS})
        outro_worker.commit()

    with Sessao() as db:
        assert crud.processar_prazos(db)["pix_expirados"] == 1


@contextmanager
def _fuso(nome):
    antigo = os.environ.get("TZ")
    os.environ["TZ"] = nome
    time.tzset()
    try:
        yield
    finally:
        if antigo is None:
            os.environ.pop("TZ")
        else:
            os.environ["TZ"] = antigo
        time.tzset()


@pytest.fixture
def fuso_de_manaus():
    """Faz o processo rodar no fuso de Manaus (UTC-4) durante o teste."""
    with _fuso("America/Manaus"):
        yield


@pytest.fixture
def fuso_utc():
    """Servidor em UTC (como no Render e no CI): a 0003 não precisa converter datas."""
    with _fuso("UTC"):
        yield


def test_0003_converte_datas_da_hora_local_para_utc(engine, fuso_de_manaus):
    """Um banco antigo de uma máquina em Manaus guardou hora local; depois da 0003, tudo é UTC."""
    _upgrade_ate(engine, "0002_anuncios_pedidos")
    hora_local = datetime(2026, 12, 16, 11, 0, 0)
    with engine.begin() as c:
        c.execute(text("INSERT INTO usuarios (id, nome, email, senha_hash) VALUES (1, 'V', 'v@x.com', 'h'), (2, 'C', 'c@x.com', 'h')"))
        c.execute(text("INSERT INTO anuncios (id, vendedor_id, titulo, categoria, preco_centavos, estoque, ativo, criado_em) "
                       "VALUES (1, 1, 'A', 'geral', 100, 0, true, :d)"), {"d": hora_local})
        c.execute(text("INSERT INTO pedidos (id, anuncio_id, comprador_id, vendedor_id, valor_centavos, status, "
                       "criado_em, atualizado_em) VALUES (1, 1, 2, 1, 100, 'aguardando_pagamento', :d, :d)"),
                  {"d": hora_local})
        c.execute(text("INSERT INTO pedido_eventos (pedido_id, para_status, ator_id, criado_em) "
                       "VALUES (1, 'aguardando_pagamento', 2, :d)"), {"d": hora_local})

    migrar(engine)

    em_utc = datetime(2026, 12, 16, 15, 0, 0)
    with sessionmaker(bind=engine)() as db:
        assert db.get(models.Anuncio, 1).criado_em == em_utc
        pedido = db.get(models.Pedido, 1)
        assert pedido.criado_em == em_utc and pedido.atualizado_em == em_utc
        assert pedido.pix_expira_em == em_utc + timedelta(minutes=30)
        assert db.query(models.PedidoEvento).one().criado_em == em_utc

    _downgrade_ate(engine, "0002_anuncios_pedidos")   # e a volta desfaz a conversão
    with engine.connect() as c:
        valor = c.execute(text("SELECT criado_em FROM anuncios WHERE id = 1")).scalar_one()
    assert (datetime.fromisoformat(valor) if isinstance(valor, str) else valor) == hora_local


@pytest.mark.skipif(not PG_URL, reason="precisa de Postgres (TEST_POSTGRES_URL)")
def test_rajada_de_logins_simultaneos_nao_fura_o_limite(engine):
    """
    60 tentativas erradas ao mesmo tempo para o mesmo e-mail: no máximo
    LOGIN_MAX_FALHAS chegam a testar a senha; o resto é bloqueado.
    (Antes da correção, a revisão de QA conseguiu 68 testes de senha com limite 10.)
    """
    from backend.config import settings

    Sessao, _, _ = _cenario_pg(engine)
    resultados = _corrida_login(Sessao, 60)
    testadas = resultados.count("senha_testada")
    assert testadas == settings.LOGIN_MAX_FALHAS, resultados
    assert resultados.count("bloqueado") == 60 - testadas


def _corrida_login(Sessao, n):
    largada = threading.Barrier(n)
    resultados = []

    def tentar():
        with Sessao() as db:
            largada.wait()
            try:
                crud.autenticar(db, "v@x.com", "chute-errado")
                resultados.append("senha_testada")
            except crud.LoginBloqueado:
                resultados.append("bloqueado")

    threads = [threading.Thread(target=tentar) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return resultados

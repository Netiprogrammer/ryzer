"""Dinheiro em centavos, estoque, histórico do pedido e máquina de estados."""
import pytest

from backend import crud, models
from backend.database import get_db
from backend.dinheiro import centavos_para_reais, reais_para_centavos
from backend.main import app
from tests.conftest import auth_header, cadastrar_e_logar

# ---------------------------------------------------------------------------
# Conversão de dinheiro
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reais, centavos", [
    (19.9, 1990), (4299.90, 429990), (0.1, 10), (0.3, 30), (1, 100), ("12.34", 1234), (1_000_000, 100_000_000),
])
def test_reais_para_centavos_e_exato(reais, centavos):
    assert reais_para_centavos(reais) == centavos


@pytest.mark.parametrize("invalido", [10.001, "abc", float("nan"), float("inf")])
def test_reais_para_centavos_recusa_valor_invalido(invalido):
    with pytest.raises(ValueError):
        reais_para_centavos(invalido)


def test_centavos_para_reais():
    assert centavos_para_reais(1990) == 19.9
    assert centavos_para_reais(30) == 0.3


def test_soma_em_centavos_nao_tem_erro_de_float():
    # Com float: 0.1 + 0.2 == 0.30000000000000004
    assert 0.1 + 0.2 != 0.3
    assert reais_para_centavos(0.1) + reais_para_centavos(0.2) == reais_para_centavos(0.3)


# ---------------------------------------------------------------------------
# Helpers de API
# ---------------------------------------------------------------------------

def _publicar(client, token, valor=10.0, estoque=1, titulo="Produto"):
    res = client.post("/projetos/", json={
        "titulo": titulo, "valor": valor, "categoria": "software",
        "conteudo_digital": "entrega", "estoque": estoque,
    }, headers=auth_header(token))
    assert res.status_code == 200, res.text
    return res.json()


def _comprar_e_finalizar(client, projeto_id, token):
    pedido_id = client.post(f"/projetos/{projeto_id}/checkout/pix/", headers=auth_header(token)).json()["pedido_id"]
    codigo = client.post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(token)).json()["codigo_verificacao"]
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo}, headers=auth_header(token))
    assert res.status_code == 200, res.text
    return pedido_id


def _sessao():
    """Sessão no mesmo banco em memória que o client do teste está usando."""
    return next(app.dependency_overrides[get_db]())


# ---------------------------------------------------------------------------
# Dinheiro pela API
# ---------------------------------------------------------------------------

def test_anuncio_com_mais_de_duas_casas_decimais_e_recusado(client):
    _, token = cadastrar_e_logar(client)
    res = client.post("/projetos/", json={
        "titulo": "Produto", "valor": 10.999, "conteudo_digital": "x",
    }, headers=auth_header(token))
    assert res.status_code == 422
    assert "2 casas decimais" in res.json()["detail"]


def test_anuncio_devolve_valor_em_reais_e_em_centavos(client):
    _, token = cadastrar_e_logar(client)
    anuncio = _publicar(client, token, valor=4299.9)
    assert anuncio["valor"] == 4299.9 and anuncio["valor_centavos"] == 429990


def test_total_de_vendas_e_exato_com_centavos_quebrados(client):
    uid_v, token_v = cadastrar_e_logar(client, email="v@x.com")
    _, token_c = cadastrar_e_logar(client, email="c@x.com")
    a = _publicar(client, token_v, valor=0.1, titulo="Dez centavos")
    b = _publicar(client, token_v, valor=0.2, titulo="Vinte centavos")
    _comprar_e_finalizar(client, a["id"], token_c)
    _comprar_e_finalizar(client, b["id"], token_c)

    total = client.get(f"/vendedor/{uid_v}/total-vendas", headers=auth_header(token_v)).json()
    assert total["total_vendas_concluidas_centavos"] == 30
    assert total["total_vendas_concluidas"] == 0.3   # e não 0.30000000000000004


def test_preco_do_pedido_fica_congelado(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    uid_c, token_c = cadastrar_e_logar(client, email="c@x.com")
    anuncio = _publicar(client, token_v, valor=50.0, estoque=2)
    pedido_id = client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c)).json()["pedido_id"]

    db = _sessao()
    db.get(models.Anuncio, anuncio["id"]).preco_centavos = 99900  # vendedor muda o preço
    db.commit()
    db.close()

    pedidos = client.get(f"/usuarios/{uid_c}/pedidos", headers=auth_header(token_c)).json()
    assert next(p for p in pedidos if p["id"] == pedido_id)["valor_centavos"] == 5000


# ---------------------------------------------------------------------------
# Estoque
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("estoque", [0, -1, 10_001, "muitos"])
def test_estoque_invalido_e_recusado(client, estoque):
    _, token = cadastrar_e_logar(client)
    res = client.post("/projetos/", json={
        "titulo": "Produto", "valor": 10, "conteudo_digital": "x", "estoque": estoque,
    }, headers=auth_header(token))
    assert res.status_code == 422


def test_anuncio_com_estoque_vende_ate_esgotar(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    anuncio = _publicar(client, token_v, estoque=3)
    compradores = [cadastrar_e_logar(client, email=f"c{i}@x.com")[1] for i in range(4)]

    for i, token in enumerate(compradores[:3]):
        res = client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token))
        assert res.status_code == 200, res.text
        vitrine = {p["id"]: p for p in client.get("/projetos/").json()}
        restante = 3 - (i + 1)
        if restante:
            assert vitrine[anuncio["id"]]["estoque"] == restante
        else:
            assert anuncio["id"] not in vitrine   # esgotado sai da vitrine

    res = client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(compradores[3]))
    assert res.status_code == 409
    assert "não está mais disponível" in res.json()["detail"]


def test_painel_do_vendedor_resume_vendas_por_anuncio(client):
    uid_v, token_v = cadastrar_e_logar(client, email="v@x.com")
    _, token_c = cadastrar_e_logar(client, email="c@x.com")
    anuncio = _publicar(client, token_v, estoque=5)
    outro = _publicar(client, token_v, titulo="Sem vendas")

    _comprar_e_finalizar(client, anuncio["id"], token_c)                       # finalizado
    p2 = client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c)).json()["pedido_id"]
    client.post(f"/pedidos/{p2}/pix/confirmar", headers=auth_header(token_c))  # em escrow
    client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c))  # aguardando

    painel = {a["id"]: a for a in client.get(f"/vendedor/{uid_v}/anuncios", headers=auth_header(token_v)).json()}
    assert painel[anuncio["id"]]["estoque"] == 2
    assert (painel[anuncio["id"]]["vendas_finalizadas"], painel[anuncio["id"]]["em_escrow"],
            painel[anuncio["id"]]["aguardando_pagamento"]) == (1, 1, 1)
    assert (painel[outro["id"]]["vendas_finalizadas"], painel[outro["id"]]["estoque"]) == (0, 1)


def test_painel_de_outro_vendedor_e_proibido(client):
    _, token1 = cadastrar_e_logar(client, email="a@x.com")
    uid2, _ = cadastrar_e_logar(client, email="b@x.com")
    assert client.get(f"/vendedor/{uid2}/anuncios", headers=auth_header(token1)).status_code == 403


def test_listagem_publica_nao_expoe_dados_de_compra(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    _, token_c = cadastrar_e_logar(client, email="c@x.com")
    anuncio = _publicar(client, token_v, estoque=2)
    client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c))
    item = next(p for p in client.get("/projetos/").json() if p["id"] == anuncio["id"])
    for campo in ("cliente_id", "comprador_id", "conteudo_digital", "codigo_verificacao", "pix_copia_cola", "valor_no_escrow"):
        assert campo not in item


# ---------------------------------------------------------------------------
# Histórico e máquina de estados
# ---------------------------------------------------------------------------

def test_cada_transicao_fica_no_historico(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    uid_c, token_c = cadastrar_e_logar(client, email="c@x.com")
    pedido_id = _comprar_e_finalizar(client, _publicar(client, token_v)["id"], token_c)

    db = _sessao()
    eventos = db.query(models.PedidoEvento).filter_by(pedido_id=pedido_id).order_by(models.PedidoEvento.id).all()
    assert [(e.de_status, e.para_status) for e in eventos] == [
        (None, "aguardando_pagamento"),
        ("aguardando_pagamento", "pagamento_retido"),
        ("pagamento_retido", "finalizado"),
    ]
    assert all(e.ator_id == uid_c for e in eventos)
    db.close()


def test_transicao_invalida_e_bloqueada(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    _, token_c = cadastrar_e_logar(client, email="c@x.com")
    pedido_id = _comprar_e_finalizar(client, _publicar(client, token_v)["id"], token_c)

    db = _sessao()
    pedido = db.get(models.Pedido, pedido_id)
    with pytest.raises(crud.TransicaoInvalida):
        crud._transicionar(db, pedido, models.StatusPedido.AGUARDANDO_PAGAMENTO, ator_id=None, papel=crud.SISTEMA)
    db.close()


def test_toda_transicao_do_mapa_aponta_para_estados_conhecidos():
    for origem, destinos in models.TRANSICOES_PERMITIDAS.items():
        assert isinstance(origem, models.StatusPedido)
        assert destinos <= set(models.StatusPedido)
    assert set(models.TRANSICOES_PERMITIDAS) == set(models.StatusPedido)


def test_pedido_novo_so_nasce_aguardando_pagamento(client):
    db = _sessao()
    pedido = models.Pedido()
    with pytest.raises(crud.TransicaoInvalida):
        crud._transicionar(db, pedido, models.StatusPedido.FINALIZADO, ator_id=None, papel=crud.SISTEMA)
    db.close()


def test_comprador_nao_pode_reservar_estoque_sem_limite(client):
    _, token_v = cadastrar_e_logar(client, email="v@x.com")
    _, token_c = cadastrar_e_logar(client, email="c@x.com")
    anuncio = _publicar(client, token_v, estoque=100)
    for _ in range(crud.MAX_PEDIDOS_PENDENTES):
        assert client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c)).status_code == 200
    res = client.post(f"/projetos/{anuncio['id']}/checkout/pix/", headers=auth_header(token_c))
    assert res.status_code == 429 and "Pix pendentes" in res.json()["detail"]
    # e o estoque reservado parou no limite
    item = next(p for p in client.get("/projetos/").json() if p["id"] == anuncio["id"])
    assert item["estoque"] == 100 - crud.MAX_PEDIDOS_PENDENTES

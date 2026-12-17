import pytest

from tests.conftest import auth_header, cadastrar_e_logar

# ---------------------------------------------------------------------------
# Usuários / autenticação
# ---------------------------------------------------------------------------

def test_cadastro_e_login(client):
    res = client.post("/usuarios/", json={
        "nome": "Ana", "email": "ana@exemplo.com", "senha": "123456"
    })
    assert res.status_code == 200, res.text
    assert res.json()["email"] == "ana@exemplo.com"

    res = client.post("/login/", json={"email": "ana@exemplo.com", "senha": "123456"})
    assert res.status_code == 200
    data = res.json()
    assert "access_token" in data
    assert data["nome"] == "Ana"


def test_cadastro_email_duplicado(client):
    client.post("/usuarios/", json={"nome": "Ana", "email": "ana@exemplo.com", "senha": "123456"})
    res = client.post("/usuarios/", json={"nome": "Outra Ana", "email": "ana@exemplo.com", "senha": "outrasenha"})
    assert res.status_code == 400


def test_login_senha_errada(client):
    client.post("/usuarios/", json={"nome": "Ana", "email": "ana@exemplo.com", "senha": "123456"})
    res = client.post("/login/", json={"email": "ana@exemplo.com", "senha": "errada"})
    assert res.status_code == 401


# ---------------------------------------------------------------------------
# Anúncios: exigem autenticação e não confiam em vendedor_id do cliente
# ---------------------------------------------------------------------------

def test_criar_anuncio_exige_autenticacao(client):
    res = client.post("/projetos/", json={
        "titulo": "Mouse Gamer", "valor": 100.0, "conteudo_digital": "link-secreto"
    })
    assert res.status_code == 401


def test_criar_anuncio_usa_usuario_autenticado_como_vendedor(client):
    uid_vendedor, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, _ = cadastrar_e_logar(client, email="outro@exemplo.com")

    # Mesmo tentando forjar um vendedor_id diferente no corpo, o backend
    # tem que usar o id do usuário autenticado pelo token.
    res = client.post(
        "/projetos/",
        json={
            "titulo": "Mouse Gamer", "valor": 100.0,
            "conteudo_digital": "link-secreto", "vendedor_id": 99999,
        },
        headers=auth_header(token_vendedor),
    )
    assert res.status_code == 200, res.text
    assert res.json()["vendedor_id"] == uid_vendedor


def test_listar_anuncios_e_publico(client):
    _, token = cadastrar_e_logar(client)
    client.post(
        "/projetos/",
        json={"titulo": "SSD 1TB", "valor": 399.9, "categoria": "hardware", "conteudo_digital": "codigo"},
        headers=auth_header(token),
    )
    res = client.get("/projetos/")
    assert res.status_code == 200
    titulos = [p["titulo"] for p in res.json()]
    assert "SSD 1TB" in titulos


# ---------------------------------------------------------------------------
# Fluxo completo de escrow com Pix simulado
# ---------------------------------------------------------------------------

def _publicar_produto(client, token_vendedor, valor=250.0, estoque=1):
    res = client.post(
        "/projetos/",
        json={"titulo": "Curso de Python", "valor": valor, "categoria": "software",
              "conteudo_digital": "link-curso-secreto", "estoque": estoque},
        headers=auth_header(token_vendedor),
    )
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _checkout(client, projeto_id, token):
    res = client.post(f"/projetos/{projeto_id}/checkout/pix/", headers=auth_header(token))
    assert res.status_code == 200, res.text
    return res.json()["pedido_id"]


def _pagar(client, pedido_id, token):
    res = client.post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(token))
    assert res.status_code == 200, res.text
    return res.json()["codigo_verificacao"]


def test_fluxo_completo_pix_ate_liberacao(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    uid_comprador, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")

    projeto_id = _publicar_produto(client, token_vendedor)

    # 1. Checkout Pix: cria um PEDIDO para o anúncio
    res = client.post(f"/projetos/{projeto_id}/checkout/pix/", headers=auth_header(token_comprador))
    assert res.status_code == 200, res.text
    cobranca = res.json()
    assert cobranca["status"] == "aguardando_pagamento"
    assert cobranca["projeto_id"] == projeto_id
    assert cobranca["valor"] == 250.0 and cobranca["valor_centavos"] == 25000
    assert cobranca["pix_copia_cola"]
    assert cobranca["qr_code_base64"]  # imagem do QR em base64
    pedido_id = cobranca["pedido_id"]

    # Era a única unidade: o anúncio sai da vitrine pública
    assert projeto_id not in [p["id"] for p in client.get("/projetos/").json()]

    # 2. Confirmar pagamento (simula o webhook do gateway)
    res = client.post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(token_comprador))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "pagamento_retido"
    codigo = res.json()["codigo_verificacao"]
    assert len(codigo) == 6

    # 3. Liberar com código errado falha
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": "000000"},
                      headers=auth_header(token_comprador))
    assert res.status_code == 400

    # 4. Liberar com código certo funciona e devolve o conteúdo digital
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo},
                      headers=auth_header(token_comprador))
    assert res.status_code == 200, res.text
    liberado = res.json()
    assert liberado["status"] == "finalizado"
    assert liberado["conteudo_digital"] == "link-curso-secreto"

    # 5. Pagar de novo um pedido já pago não funciona (e o dono recebe o motivo)
    res = client.post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(token_comprador))
    assert res.status_code == 409


def test_apenas_comprador_pode_liberar_pagamento(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")
    _, token_terceiro = cadastrar_e_logar(client, email="terceiro@exemplo.com")

    projeto_id = _publicar_produto(client, token_vendedor)
    pedido_id = _checkout(client, projeto_id, token_comprador)
    codigo = _pagar(client, pedido_id, token_comprador)

    # Um terceiro (nem comprador nem vendedor) não pode liberar, mesmo com o código certo
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo},
                      headers=auth_header(token_terceiro))
    assert res.status_code == 403
    # Nem o vendedor
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo},
                      headers=auth_header(token_vendedor))
    assert res.status_code == 403


def test_apenas_comprador_pode_confirmar_o_pix(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")
    _, token_terceiro = cadastrar_e_logar(client, email="terceiro@exemplo.com")
    pedido_id = _checkout(client, _publicar_produto(client, token_vendedor), token_comprador)

    res = client.post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(token_terceiro))
    assert res.status_code == 404


def test_codigo_verificacao_aparece_em_meus_pedidos_mas_nao_na_vitrine_publica(client):
    # Garante que (a) o comprador vê o código em "/usuarios/{id}/pedidos"
    # depois de confirmar o Pix, e (b) a vitrine pública ("/projetos/") não
    # tem esse campo — ele não pode vazar pra quem não é parte da transação.
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    uid_comprador, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")

    projeto_id = _publicar_produto(client, token_vendedor, estoque=2)
    pedido_id = _checkout(client, projeto_id, token_comprador)
    codigo = _pagar(client, pedido_id, token_comprador)

    pedidos = client.get(f"/usuarios/{uid_comprador}/pedidos", headers=auth_header(token_comprador)).json()
    pedido = next(p for p in pedidos if p["id"] == pedido_id)
    assert pedido["codigo_verificacao"] == codigo
    assert pedido["projeto_id"] == projeto_id

    produto_na_vitrine = next(p for p in client.get("/projetos/").json() if p["id"] == projeto_id)
    assert "codigo_verificacao" not in produto_na_vitrine
    assert "cliente_id" not in produto_na_vitrine


def test_ultima_unidade_nao_pode_ser_comprada_duas_vezes(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador1 = cadastrar_e_logar(client, email="comprador1@exemplo.com")
    _, token_comprador2 = cadastrar_e_logar(client, email="comprador2@exemplo.com")

    projeto_id = _publicar_produto(client, token_vendedor)  # estoque 1
    _checkout(client, projeto_id, token_comprador1)

    # Outro comprador tenta gerar Pix pro mesmo anúncio, já sem estoque
    res = client.post(f"/projetos/{projeto_id}/checkout/pix/", headers=auth_header(token_comprador2))
    assert res.status_code == 409


def test_checkout_de_anuncio_inexistente_da_404(client):
    _, token = cadastrar_e_logar(client)
    assert client.post("/projetos/9999/checkout/pix/", headers=auth_header(token)).status_code == 404


# ---------------------------------------------------------------------------
# Autorização: cada um só vê os próprios dados
# ---------------------------------------------------------------------------

def test_usuario_nao_pode_ver_pedidos_de_outro(client):
    uid1, token1 = cadastrar_e_logar(client, email="user1@exemplo.com")
    uid2, token2 = cadastrar_e_logar(client, email="user2@exemplo.com")

    res = client.get(f"/usuarios/{uid2}/pedidos", headers=auth_header(token1))
    assert res.status_code == 403

    res = client.get(f"/usuarios/{uid1}/pedidos", headers=auth_header(token1))
    assert res.status_code == 200


def test_usuario_nao_pode_ver_vendas_de_outro(client):
    uid1, token1 = cadastrar_e_logar(client, email="user1@exemplo.com")
    uid2, token2 = cadastrar_e_logar(client, email="user2@exemplo.com")

    res = client.get(f"/vendedor/{uid2}/total-vendas", headers=auth_header(token1))
    assert res.status_code == 403


def test_rotas_protegidas_exigem_token_valido(client):
    res = client.get("/usuarios/1/pedidos", headers={"Authorization": "Bearer token-invalido"})
    assert res.status_code == 401


# ---------------------------------------------------------------------------
# Saúde da aplicação
# ---------------------------------------------------------------------------

def test_healthcheck_vivo(client):
    res = client.get("/health/vivo")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_home_page_carrega(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]


# ---------------------------------------------------------------------------
# Validação de entrada (achados da auditoria: preço negativo/NaN, senha de
# 1 caractere, e-mail sem validar, anúncio com título de 100 KB...)
# ---------------------------------------------------------------------------

JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("valor_json", ["-50", "0", "NaN", "Infinity", "1e308"])
def test_anuncio_rejeita_valor_invalido(client, valor_json):
    _, token = cadastrar_e_logar(client)
    # Corpo montado à mão: NaN/Infinity não são JSON válido para o json=...
    corpo = '{"titulo": "Produto X", "valor": ' + valor_json + ', "conteudo_digital": "x"}'
    res = client.post("/projetos/", content=corpo, headers={**JSON, **auth_header(token)})
    assert res.status_code == 422, res.text


@pytest.mark.parametrize("campos", [
    {"titulo": "ab"},                      # curto demais
    {"titulo": "A" * 5000},                # longo demais
    {"titulo": "   "},                     # só espaços
    {"categoria": "categoria-inexistente"},
    {"conteudo_digital": "   "},
    {"conteudo_digital": "x" * 5000},
])
def test_anuncio_rejeita_campos_invalidos(client, campos):
    _, token = cadastrar_e_logar(client)
    corpo = {"titulo": "Produto X", "valor": 10.0, "categoria": "hardware", "conteudo_digital": "x", **campos}
    res = client.post("/projetos/", json=corpo, headers=auth_header(token))
    assert res.status_code == 422, res.text


def test_erro_de_validacao_nao_ecoa_a_entrada_do_usuario(client):
    # O 422 padrão devolvia o que foi digitado (inclusive a senha) em "input".
    res = client.post("/usuarios/", json={"nome": "Ana", "email": "ana@exemplo.com", "senha": "senha-curta-secreta"[:5]})
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], str)       # mensagem legível pro front
    assert "input" not in res.text and "senh" not in res.text.replace("Senha", "")


@pytest.mark.parametrize("corpo", [
    {"nome": "Ana", "email": "ana@exemplo.com", "senha": "123"},          # senha curta
    {"nome": "Ana", "email": "ana@exemplo.com", "senha": "x" * 100},      # acima do limite do bcrypt
    {"nome": "Ana", "email": "isso-nao-e-email", "senha": "123456"},
    {"nome": "   ", "email": "ana@exemplo.com", "senha": "123456"},
])
def test_cadastro_rejeita_dados_invalidos(client, corpo):
    assert client.post("/usuarios/", json=corpo).status_code == 422


def test_email_nao_diferencia_maiusculas_de_minusculas(client):
    assert client.post("/usuarios/", json={"nome": "Ana", "email": "Ana@Exemplo.com", "senha": "123456"}).status_code == 200
    # Mesmo e-mail com outra caixa/espaços não pode virar uma segunda conta...
    res = client.post("/usuarios/", json={"nome": "Outra", "email": "  ana@exemplo.com ", "senha": "123456"})
    assert res.status_code == 400
    # ...e o login funciona independentemente da caixa.
    res = client.post("/login/", json={"email": "ANA@EXEMPLO.COM", "senha": "123456"})
    assert res.status_code == 200


# ---------------------------------------------------------------------------
# Regras de negócio
# ---------------------------------------------------------------------------

def test_vendedor_nao_pode_comprar_o_proprio_anuncio(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    projeto_id = _publicar_produto(client, token_vendedor)

    res = client.post(f"/projetos/{projeto_id}/checkout/pix/", headers=auth_header(token_vendedor))
    assert res.status_code == 400

    # O anúncio continua à venda (o estoque não foi reservado).
    produto = next(p for p in client.get("/projetos/").json() if p["id"] == projeto_id)
    assert produto["estoque"] == 1


def test_conteudo_digital_so_aparece_em_pedidos_depois_de_liberar(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    uid_comprador, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")
    projeto_id = _publicar_produto(client, token_vendedor, estoque=2)

    pedido_id = _checkout(client, projeto_id, token_comprador)

    def meu_pedido():
        pedidos = client.get(f"/usuarios/{uid_comprador}/pedidos", headers=auth_header(token_comprador)).json()
        return next(p for p in pedidos if p["id"] == pedido_id)

    assert meu_pedido()["conteudo_digital"] is None          # aguardando Pix
    assert meu_pedido()["pix_copia_cola"]                     # dá pra pagar depois

    codigo = _pagar(client, pedido_id, token_comprador)
    assert meu_pedido()["conteudo_digital"] is None          # pago, mas ainda em escrow
    assert meu_pedido()["pix_copia_cola"] is None

    client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo}, headers=auth_header(token_comprador))
    # Depois de liberado, o comprador consegue rever o conteúdo quando quiser.
    assert meu_pedido()["conteudo_digital"] == "link-curso-secreto"

    # E a vitrine pública continua sem expor o conteúdo.
    publico = next(p for p in client.get("/projetos/").json() if p["id"] == projeto_id)
    assert "conteudo_digital" not in publico


def test_liberar_com_codigo_nao_ascii_responde_400_e_nao_500(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")
    pedido_id = _checkout(client, _publicar_produto(client, token_vendedor), token_comprador)
    _pagar(client, pedido_id, token_comprador)

    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": "códígo✓"}, headers=auth_header(token_comprador))
    assert res.status_code == 400


def test_liberar_antes_de_pagar_nao_funciona(client):
    _, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")
    pedido_id = _checkout(client, _publicar_produto(client, token_vendedor), token_comprador)
    res = client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": "123456"}, headers=auth_header(token_comprador))
    assert res.status_code == 400


def test_total_de_vendas_soma_apenas_finalizados(client):
    uid_vendedor, token_vendedor = cadastrar_e_logar(client, email="vendedor@exemplo.com")
    _, token_comprador = cadastrar_e_logar(client, email="comprador@exemplo.com")

    vendido = _publicar_produto(client, token_vendedor, valor=250.0)
    _publicar_produto(client, token_vendedor, valor=999.0)  # continua à venda: não conta

    pedido_id = _checkout(client, vendido, token_comprador)
    codigo = _pagar(client, pedido_id, token_comprador)
    client.post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo}, headers=auth_header(token_comprador))

    res = client.get(f"/vendedor/{uid_vendedor}/total-vendas", headers=auth_header(token_vendedor))
    assert res.json() == {
        "total_vendas_concluidas": 250.0,
        "total_vendas_concluidas_centavos": 25000,
        "itens_vendidos": 1,
    }


# --- BUSCA / FILTROS / PAGINAÇÃO DA VITRINE ---------------------------------

def _publicar(client, token, titulo, valor, categoria="geral"):
    res = client.post("/projetos/", json={
        "titulo": titulo, "valor": valor, "categoria": categoria,
        "conteudo_digital": "conteudo secreto",
    }, headers=auth_header(token))
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _vitrine_de_teste(client):
    _, token = cadastrar_e_logar(client, nome="Loja Busca", email="vend-busca@x.com")
    ids = {
        "ssd": _publicar(client, token, "SSD NVMe 1TB", 400, "hardware"),
        "ram": _publicar(client, token, "Memória RAM 16GB", 250, "hardware"),
        "mouse": _publicar(client, token, "Mouse Gamer", 120, "perifericos"),
        "curso": _publicar(client, token, "Curso de 100% Python_", 80, "software"),
    }
    return token, ids


def test_busca_sem_filtros_traz_tudo_com_nome_do_vendedor(client):
    _vitrine_de_teste(client)
    body = client.get("/projetos/busca").json()
    assert body["total"] == 4 and body["pagina"] == 1 and body["paginas"] == 1
    assert {i["vendedor_nome"] for i in body["itens"]} == {"Loja Busca"}
    assert body["categorias"] == {"hardware": 2, "perifericos": 1, "software": 1}
    assert body["preco_min"] == 80 and body["preco_max"] == 400
    # nada privado na vitrine
    for item in body["itens"]:
        assert "cliente_id" not in item and "conteudo_digital" not in item
        assert "codigo_verificacao" not in item


def test_busca_por_texto_categoria_e_preco(client):
    _vitrine_de_teste(client)
    assert [i["titulo"] for i in client.get("/projetos/busca", params={"q": "mouse"}).json()["itens"]] == ["Mouse Gamer"]
    hw = client.get("/projetos/busca", params={"categoria": "hardware"}).json()
    assert hw["total"] == 2
    # contagem por categoria ignora o filtro de categoria
    assert hw["categorias"]["perifericos"] == 1
    faixa = client.get("/projetos/busca", params={"preco_min": 100, "preco_max": 300}).json()
    assert sorted(i["valor"] for i in faixa["itens"]) == [120, 250]


def test_busca_trata_percent_e_underscore_como_texto_literal(client):
    _vitrine_de_teste(client)
    assert client.get("/projetos/busca", params={"q": "100%"}).json()["total"] == 1
    assert client.get("/projetos/busca", params={"q": "python_"}).json()["total"] == 1
    assert client.get("/projetos/busca", params={"q": "%"}).json()["total"] == 1  # só o título com '%'


def test_busca_ordenacao(client):
    _vitrine_de_teste(client)
    def valores(ordem):
        return [i["valor"] for i in client.get("/projetos/busca", params={"ordem": ordem}).json()["itens"]]
    assert valores("menor_preco") == [80, 120, 250, 400]
    assert valores("maior_preco") == [400, 250, 120, 80]
    titulos = [i["titulo"] for i in client.get("/projetos/busca", params={"ordem": "titulo"}).json()["itens"]]
    assert titulos == sorted(titulos, key=str.lower)
    ids = [i["id"] for i in client.get("/projetos/busca", params={"ordem": "recentes"}).json()["itens"]]
    assert ids == sorted(ids, reverse=True)


def test_busca_paginacao(client):
    _, token = cadastrar_e_logar(client, email="vend-pag@x.com")
    for n in range(13):
        _publicar(client, token, f"Item {n:02d}", 10 + n)
    p1 = client.get("/projetos/busca", params={"ordem": "menor_preco"}).json()
    assert (p1["total"], p1["paginas"], len(p1["itens"])) == (13, 2, 12)
    p2 = client.get("/projetos/busca", params={"ordem": "menor_preco", "pagina": 2}).json()
    assert len(p2["itens"]) == 1 and p2["itens"][0]["valor"] == 22
    # página além do fim cai na última, não dá erro
    assert client.get("/projetos/busca", params={"pagina": 99}).json()["pagina"] == 2


def test_busca_so_mostra_anuncios_com_estoque(client):
    token, ids = _vitrine_de_teste(client)
    _, comprador = cadastrar_e_logar(client, email="comp-busca@x.com")
    assert client.post(f"/projetos/{ids['mouse']}/checkout/pix/", headers=auth_header(comprador)).status_code == 200
    body = client.get("/projetos/busca").json()  # o mouse tinha 1 unidade: esgotou
    assert body["total"] == 3 and ids["mouse"] not in [i["id"] for i in body["itens"]]
    assert "perifericos" not in body["categorias"]


@pytest.mark.parametrize("params", [
    {"ordem": "aleatoria"}, {"por_pagina": 7}, {"pagina": 0}, {"preco_min": -1},
    {"preco_max": "NaN"}, {"preco_min": 50, "preco_max": 10}, {"por_pagina": "abc"}, {"preco_min": "inf"}, {"categoria": "armas"}, {"q": "x" * 81},
])
def test_busca_rejeita_parametros_invalidos(client, params):
    res = client.get("/projetos/busca", params=params)
    assert res.status_code == 422 and isinstance(res.json()["detail"], str)


def test_por_ids_devolve_so_anuncios_a_venda_e_valida_entrada(client):
    token, ids = _vitrine_de_teste(client)
    _, comprador = cadastrar_e_logar(client, email="comp-ids@x.com")
    client.post(f"/projetos/{ids['mouse']}/checkout/pix/", headers=auth_header(comprador))
    query = f"{ids['ssd']},{ids['mouse']},9999"
    res = client.get("/projetos/por-ids", params={"ids": query})
    assert [i["id"] for i in res.json()] == [ids["ssd"]]
    assert client.get("/projetos/por-ids", params={"ids": ""}).json() == []
    assert client.get("/projetos/por-ids", params={"ids": "a,b"}).status_code == 422

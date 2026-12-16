"""Fase 2: cancelamento, expiração do Pix, disputa, estorno, mediação e liberação automática."""
from datetime import datetime, timedelta, timezone

import pytest

from backend import crud, models
from backend.database import get_db
from backend.main import app
from backend.tempo import agora_utc
from tests.conftest import auth_header, cadastrar_e_logar

ADMIN = "mediador@ryzer.test"


def _sessao():
    return next(app.dependency_overrides[get_db]())


@pytest.fixture
def cenario(client):
    """Vendedor com um anúncio (estoque 5), um comprador, um terceiro e a mediação."""
    uid_v, tv = cadastrar_e_logar(client, email="vendedor@x.com")
    uid_c, tc = cadastrar_e_logar(client, email="comprador@x.com")
    _, tt = cadastrar_e_logar(client, email="terceiro@x.com")
    uid_a, ta = cadastrar_e_logar(client, email=ADMIN)
    _mudar_usuario(uid_a, is_admin=True)   # como o "python -m backend.admin promover" faz
    res = client.post("/projetos/", json={"titulo": "Curso", "valor": 100, "categoria": "software",
                                          "conteudo_digital": "link", "estoque": 5}, headers=auth_header(tv))
    return {"client": client, "anuncio": res.json()["id"], "uid_v": uid_v, "uid_c": uid_c,
            "v": tv, "c": tc, "t": tt, "admin": ta}


def _checkout(s):
    res = s["client"].post(f"/projetos/{s['anuncio']}/checkout/pix/", headers=auth_header(s["c"]))
    assert res.status_code == 200, res.text
    return res.json()["pedido_id"]


def _pagar(s, pedido_id):
    res = s["client"].post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(s["c"]))
    assert res.status_code == 200, res.text
    return res.json()["codigo_verificacao"]


def _status(s, pedido_id, token=None):
    return s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(token or s["c"])).json()["status"]


def _estoque_do_anuncio(s):
    painel = s["client"].get(f"/vendedor/{s['uid_v']}/anuncios", headers=auth_header(s["v"])).json()
    return next(a for a in painel if a["id"] == s["anuncio"])["estoque"]


def _mudar_pedido(pedido_id, **campos):
    db = _sessao()
    pedido = db.get(models.Pedido, pedido_id)
    for k, v in campos.items():
        setattr(pedido, k, v)
    db.commit()
    db.close()


def _mudar_usuario(usuario_id, **campos):
    db = _sessao()
    usuario = db.get(models.Usuario, usuario_id)
    for k, v in campos.items():
        setattr(usuario, k, v)
    db.commit()
    db.close()


def _disputar(s, pedido_id, motivo="Não recebi o produto"):
    return s["client"].post(f"/pedidos/{pedido_id}/disputa", json={"motivo": motivo}, headers=auth_header(s["c"]))


# ---------------------------------------------------------------------------
# Cancelamento e expiração do Pix
# ---------------------------------------------------------------------------

def test_comprador_cancela_pix_e_estoque_volta(cenario):
    s = cenario
    pedido_id = _checkout(s)
    assert _estoque_do_anuncio(s) == 4

    res = s["client"].post(f"/pedidos/{pedido_id}/cancelar", headers=auth_header(s["c"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelado"
    assert res.json()["historico"][-1]["motivo"] == "cancelado_pelo_comprador"
    assert _estoque_do_anuncio(s) == 5


def test_so_o_comprador_cancela_e_nao_revela_o_pedido(cenario):
    s = cenario
    pedido_id = _checkout(s)
    for token in (s["t"], s["v"]):
        assert s["client"].post(f"/pedidos/{pedido_id}/cancelar", headers=auth_header(token)).status_code == 404


def test_pedido_pago_nao_pode_ser_cancelado(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    res = s["client"].post(f"/pedidos/{pedido_id}/cancelar", headers=auth_header(s["c"]))
    assert res.status_code == 409 and "disputa" in res.json()["detail"]


def test_pix_vencido_nao_pode_ser_pago_e_devolve_estoque(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _mudar_pedido(pedido_id, pix_expira_em=agora_utc() - timedelta(seconds=1))

    res = s["client"].post(f"/pedidos/{pedido_id}/pix/confirmar", headers=auth_header(s["c"]))
    assert res.status_code == 409 and "expirou" in res.json()["detail"]
    assert _status(s, pedido_id) == "cancelado"
    assert _estoque_do_anuncio(s) == 5


def test_processador_expira_pix_vencido(cenario):
    s = cenario
    vencido, em_dia = _checkout(s), _checkout(s)
    _mudar_pedido(vencido, pix_expira_em=agora_utc() - timedelta(minutes=1))

    db = _sessao()
    assert crud.processar_prazos(db) == {"pix_expirados": 1, "liberados_automaticamente": 0}
    db.close()

    assert _status(s, vencido) == "cancelado"
    assert _status(s, em_dia) == "aguardando_pagamento"
    assert _estoque_do_anuncio(s) == 4
    evento = s["client"].get(f"/pedidos/{vencido}", headers=auth_header(s["c"])).json()["historico"][-1]
    assert (evento["ator"], evento["motivo"]) == ("sistema", "pix_expirado")


def test_pix_vencido_nao_conta_no_limite_de_pendentes(cenario):
    s = cenario
    for _ in range(crud.MAX_PEDIDOS_PENDENTES):
        _mudar_pedido(_checkout(s), pix_expira_em=agora_utc() - timedelta(minutes=1))
    # Todos venceram (mesmo antes da varredura que devolve o estoque): o
    # comprador pode gerar outro Pix, aqui num segundo anúncio com estoque.
    outro = s["client"].post("/projetos/", json={"titulo": "Outro", "valor": 10, "conteudo_digital": "x"},
                             headers=auth_header(s["v"])).json()["id"]
    assert s["client"].post(f"/projetos/{outro}/checkout/pix/", headers=auth_header(s["c"])).status_code == 200


def test_meus_pedidos_mostra_prazos(cenario):
    s = cenario
    pedido_id = _checkout(s)
    pedido = next(p for p in s["client"].get(f"/usuarios/{s['uid_c']}/pedidos", headers=auth_header(s["c"])).json()
                  if p["id"] == pedido_id)
    assert pedido["pix_expira_em"] and pedido["liberar_ate"] is None
    _pagar(s, pedido_id)
    pedido = next(p for p in s["client"].get(f"/usuarios/{s['uid_c']}/pedidos", headers=auth_header(s["c"])).json()
                  if p["id"] == pedido_id)
    assert pedido["pix_expira_em"] is None and pedido["liberar_ate"]


# ---------------------------------------------------------------------------
# Liberação automática
# ---------------------------------------------------------------------------

def test_pagamento_e_liberado_automaticamente_depois_do_prazo(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _mudar_pedido(pedido_id, liberar_ate=agora_utc() - timedelta(seconds=1))

    db = _sessao()
    assert crud.processar_prazos(db) == {"pix_expirados": 0, "liberados_automaticamente": 1}
    db.close()

    assert _status(s, pedido_id) == "finalizado"
    total = s["client"].get(f"/vendedor/{s['uid_v']}/total-vendas", headers=auth_header(s["v"])).json()
    assert total["total_vendas_concluidas_centavos"] == 10000


def test_pedido_dentro_do_prazo_nao_e_liberado(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    db = _sessao()
    assert crud.processar_prazos(db)["liberados_automaticamente"] == 0
    db.close()
    assert _status(s, pedido_id) == "pagamento_retido"


# ---------------------------------------------------------------------------
# Disputa
# ---------------------------------------------------------------------------

def test_disputa_congela_a_liberacao_automatica(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)

    res = _disputar(s, pedido_id)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "em_disputa" and res.json()["liberar_ate"] is None

    # nem com um prazo antigo forçado o processador mexe num pedido em disputa
    _mudar_pedido(pedido_id, liberar_ate=agora_utc() - timedelta(days=1))
    db = _sessao()
    crud.processar_prazos(db)
    db.close()
    assert _status(s, pedido_id) == "em_disputa"


@pytest.mark.parametrize("motivo", ["", "   ", "ruim", "x" * 501])
def test_disputa_exige_motivo(cenario, motivo):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    assert _disputar(s, pedido_id, motivo).status_code == 422


def test_disputa_so_do_comprador_e_so_de_pedido_pago(cenario):
    s = cenario
    pedido_id = _checkout(s)
    assert _disputar(s, pedido_id).status_code == 409          # ainda não pago
    _pagar(s, pedido_id)
    res = s["client"].post(f"/pedidos/{pedido_id}/disputa", json={"motivo": "Quero o dinheiro"},
                           headers=auth_header(s["v"]))
    assert res.status_code == 404                                # vendedor não abre disputa


def test_disputa_fora_do_prazo_e_recusada(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _mudar_pedido(pedido_id, liberar_ate=agora_utc() - timedelta(seconds=1))
    res = _disputar(s, pedido_id)
    assert res.status_code == 409 and "prazo" in res.json()["detail"]


def test_comprador_encerra_disputa_liberando_com_o_codigo(cenario):
    s = cenario
    pedido_id = _checkout(s)
    codigo = _pagar(s, pedido_id)
    _disputar(s, pedido_id)
    res = s["client"].post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo}, headers=auth_header(s["c"]))
    assert res.status_code == 200 and res.json()["status"] == "finalizado"
    assert s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(s["c"])).json()["historico"][-1]["motivo"] \
        == "comprador_encerrou_disputa"


# ---------------------------------------------------------------------------
# Estorno pelo vendedor
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("com_disputa", [False, True])
def test_vendedor_reembolsa_pedido_em_escrow(cenario, com_disputa):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    if com_disputa:
        _disputar(s, pedido_id)

    res = s["client"].post(f"/pedidos/{pedido_id}/estornar", json={"motivo": "Produto fora de linha"},
                           headers=auth_header(s["v"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "estornado"
    assert res.json()["historico"][-1]["ator"] == "vendedor"

    total = s["client"].get(f"/vendedor/{s['uid_v']}/total-vendas", headers=auth_header(s["v"])).json()
    assert total["itens_vendidos"] == 0                        # estorno não é venda
    assert _estoque_do_anuncio(s) == 4                          # e não devolve estoque sozinho


def test_so_o_vendedor_do_pedido_reembolsa(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    for token in (s["c"], s["t"]):
        res = s["client"].post(f"/pedidos/{pedido_id}/estornar", json={"motivo": "Quero estornar"},
                               headers=auth_header(token))
        assert res.status_code == 404


def test_pedido_finalizado_nao_pode_ser_estornado(cenario):
    s = cenario
    pedido_id = _checkout(s)
    codigo = _pagar(s, pedido_id)
    s["client"].post(f"/pedidos/{pedido_id}/liberar/", json={"codigo": codigo}, headers=auth_header(s["c"]))
    res = s["client"].post(f"/pedidos/{pedido_id}/estornar", json={"motivo": "Mudei de ideia"},
                           headers=auth_header(s["v"]))
    assert res.status_code == 409


# ---------------------------------------------------------------------------
# Mediação
# ---------------------------------------------------------------------------

def test_quem_nao_e_admin_nao_media(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id)
    for token in (s["c"], s["v"], s["t"]):
        assert s["client"].get("/admin/disputas", headers=auth_header(token)).status_code == 403
        res = s["client"].post(f"/admin/pedidos/{pedido_id}/resolver",
                               json={"decisao": "estornar_comprador", "motivo": "Decidi sozinho"},
                               headers=auth_header(token))
        assert res.status_code == 403


@pytest.mark.parametrize("decisao, status_final", [
    ("liberar_vendedor", "finalizado"), ("estornar_comprador", "estornado"),
])
def test_mediacao_resolve_disputa(cenario, decisao, status_final):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id)

    disputas = s["client"].get("/admin/disputas", headers=auth_header(s["admin"])).json()
    assert [d["id"] for d in disputas] == [pedido_id]
    assert disputas[0]["historico"][-1]["motivo"] == "Não recebi o produto"

    res = s["client"].post(f"/admin/pedidos/{pedido_id}/resolver",
                           json={"decisao": decisao, "motivo": "Analisei as provas"},
                           headers=auth_header(s["admin"]))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == status_final
    assert res.json()["historico"][-1]["ator"] == "mediacao"
    assert s["client"].get("/admin/disputas", headers=auth_header(s["admin"])).json() == []


def test_mediacao_so_resolve_pedido_em_disputa(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    res = s["client"].post(f"/admin/pedidos/{pedido_id}/resolver",
                           json={"decisao": "liberar_vendedor", "motivo": "Sem disputa"},
                           headers=auth_header(s["admin"]))
    assert res.status_code == 409


def test_decisao_invalida_da_422(cenario):
    s = cenario
    res = s["client"].post("/admin/pedidos/1/resolver", json={"decisao": "dividir", "motivo": "Meio a meio"},
                           headers=auth_header(s["admin"]))
    assert res.status_code == 422


# ---------------------------------------------------------------------------
# Visibilidade
# ---------------------------------------------------------------------------

def test_detalhe_do_pedido_so_para_envolvidos_e_mediacao(cenario):
    s = cenario
    pedido_id = _checkout(s)
    for token, esperado in ((s["c"], 200), (s["v"], 200), (s["admin"], 200), (s["t"], 404)):
        assert s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(token)).status_code == esperado
    assert s["client"].get("/pedidos/9999", headers=auth_header(s["c"])).status_code == 404


def test_detalhe_nao_expoe_codigo_nem_conteudo(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    corpo = s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(s["v"])).json()
    assert "codigo_verificacao" not in corpo and "conteudo_digital" not in corpo


def test_vendas_do_vendedor_mostram_disputa_mas_nao_o_codigo(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id, "Veio o curso errado")

    vendas = s["client"].get(f"/vendedor/{s['uid_v']}/vendas", headers=auth_header(s["v"])).json()
    venda = next(v for v in vendas if v["id"] == pedido_id)
    assert venda["status"] == "em_disputa"
    assert venda["motivo_disputa"] == "Veio o curso errado"
    assert venda["comprador_nome"]
    assert "codigo_verificacao" not in venda

    painel = s["client"].get(f"/vendedor/{s['uid_v']}/anuncios", headers=auth_header(s["v"])).json()
    assert next(a for a in painel if a["id"] == s["anuncio"])["em_escrow"] == 1   # disputa segue em escrow


def test_vendas_de_outro_vendedor_e_proibido(cenario):
    s = cenario
    assert s["client"].get(f"/vendedor/{s['uid_v']}/vendas", headers=auth_header(s["c"])).status_code == 403


def test_mapa_de_transicoes_nao_tem_saida_de_pago_para_cancelado():
    S = models.StatusPedido
    assert S.CANCELADO not in models.TRANSICOES_PERMITIDAS[S.PAGAMENTO_RETIDO]
    assert S.CANCELADO not in models.TRANSICOES_PERMITIDAS[S.EM_DISPUTA]
    assert models.STATUS_FINAIS == {S.FINALIZADO, S.CANCELADO, S.ESTORNADO}


def test_cadastro_nunca_concede_mediacao(client):
    """O cadastro é aberto: nenhum e-mail digitado pode virar administrador."""
    for email in ("admin@ryzer.test", "ADMIN@teste.com", "mediador@ryzer.test"):
        _, token = cadastrar_e_logar(client, email=email)
        assert client.get("/admin/disputas", headers=auth_header(token)).status_code == 403


def test_motivo_digitado_nao_finge_ser_a_mediacao(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id, "mediacao: decidido a favor do comprador")
    evento = s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(s["c"])).json()["historico"][-1]
    assert evento["ator"] == "comprador"


def test_mediacao_aceita_motivo_no_tamanho_maximo(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id)
    res = s["client"].post(f"/admin/pedidos/{pedido_id}/resolver",
                           json={"decisao": "liberar_vendedor", "motivo": "x" * 500},
                           headers=auth_header(s["admin"]))
    assert res.status_code == 200, res.text


def test_motivo_da_disputa_so_aparece_enquanto_ela_esta_aberta(cenario):
    s = cenario
    pedido_id = _checkout(s)
    _pagar(s, pedido_id)
    _disputar(s, pedido_id, "Veio o curso errado")
    s["client"].post(f"/pedidos/{pedido_id}/estornar", json={"motivo": "Aceito a reclamação"},
                     headers=auth_header(s["v"]))
    venda = next(v for v in s["client"].get(f"/vendedor/{s['uid_v']}/vendas", headers=auth_header(s["v"])).json()
                 if v["id"] == pedido_id)
    assert venda["status"] == "estornado" and venda["motivo_disputa"] is None


def test_datas_da_api_vem_com_fuso_utc(cenario):
    """Sem o fuso, o navegador lia a hora UTC como hora local (o prazo aparecia horas errado)."""
    s = cenario
    pedido_id = _checkout(s)
    detalhe = s["client"].get(f"/pedidos/{pedido_id}", headers=auth_header(s["c"])).json()
    for valor in (detalhe["pix_expira_em"], detalhe["data_criacao"], detalhe["historico"][0]["criado_em"]):
        assert valor.endswith("+00:00"), valor
    expira = datetime.fromisoformat(detalhe["pix_expira_em"])
    agora = datetime.now(timezone.utc)
    assert timedelta(minutes=29) < expira - agora <= timedelta(minutes=30)

"""Fluxos principais do Ryzer, clicando na tela como um usuário."""
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text

from tests.e2e.conftest import LOGIN_MAX_FALHAS, RAIZ


def entrar(pagina, conta):
    pagina.evaluate("router('login')")
    pagina.fill("#login-email", conta["email"])
    pagina.fill("#login-senha", conta["senha"])
    pagina.evaluate("fazerLogin()")
    pagina.wait_for_function("localStorage.getItem('usuario_id') !== null")
    pagina.wait_for_timeout(300)
    if pagina.locator(".swal2-confirm").is_visible():
        pagina.click(".swal2-confirm")


def confirmar_modal(pagina):
    pagina.locator(".swal2-confirm").wait_for(state="visible")
    pagina.wait_for_timeout(250)
    pagina.click(".swal2-confirm")


def card_do_pedido(pagina, titulo):
    return pagina.locator("#grid-pedidos-page .product-card", has_text=titulo).first


def test_servidor_sobe_com_migracoes_e_health_ok(api):
    status, corpo = api.chamar("GET", "/health")
    assert status == 200 and corpo["status"] == "ok" and corpo["migracao"].startswith("0004")


def test_compra_completa_pelo_carrinho(api, abrir):
    vendedor = api.conta("Loja")
    comprador = api.conta("Comprador")
    titulo = "Curso de FastAPI"
    anuncio_id = api.anuncio(vendedor, titulo, 0.10, estoque=1)

    pagina = abrir()
    entrar(pagina, comprador)
    pagina.evaluate(f"localStorage.setItem('ryzer_cart', JSON.stringify([{anuncio_id}]))")
    pagina.evaluate("router('carrinho')")
    pagina.wait_for_selector("#cart-total:has-text('0,10')")      # soma em centavos

    pagina.evaluate("void finalizarCompra()")
    confirmar_modal(pagina)                                          # gerar Pix
    pagina.wait_for_selector(".swal2-popup:has-text('Pague com Pix')")
    confirmar_modal(pagina)                                          # já paguei
    pagina.wait_for_selector(".swal2-popup:has-text('Pagamento Confirmado')")
    pagina.click(".swal2-confirm")

    # Esgotou: sai da vitrine
    assert api.chamar("GET", f"/projetos/busca?q={titulo.replace(' ', '+')}")[1]["total"] == 0

    # Libera o pagamento em "Meus Pedidos" com o código mostrado no card
    pagina.evaluate("router('meus-pedidos')")
    card = card_do_pedido(pagina, titulo)
    card.locator("button:has-text('Confirmar recebimento')").wait_for()
    codigo = re.search(r"Código de liberação:\s*(\d{6})", card.inner_text()).group(1)
    card.locator("button:has-text('Confirmar recebimento')").click()
    pagina.fill(".swal2-input", codigo)
    pagina.click(".swal2-confirm")
    pagina.wait_for_selector(".swal2-popup:has-text('Pagamento liberado')")
    pagina.click(".swal2-confirm")
    pagina.wait_for_selector(f"#grid-pedidos-page :text('conteúdo de {titulo}')")

    # O vendedor vê a venda concluída no painel
    pagina = abrir()
    entrar(pagina, vendedor)
    pagina.evaluate("router('dashboard')")
    linha = pagina.locator("#lista-vendas-table tr", has_text=titulo)
    linha.wait_for()
    assert "Esgotado" in linha.inner_text()
    pagina.wait_for_selector("#lista-minhas-vendas :text('Recebido')")


def test_cancelar_disputar_e_reembolsar(api, abrir):
    vendedor = api.conta("Loja")
    comprador = api.conta("Comprador")
    titulo = "Ebook de SQL"
    anuncio_id = api.anuncio(vendedor, titulo, 39.9, estoque=3)

    def estoque():
        painel = api.chamar("GET", f"/vendedor/{vendedor['id']}/anuncios", vendedor["token"])[1]
        return next(a for a in painel if a["id"] == anuncio_id)["estoque"]

    pagina = abrir()
    entrar(pagina, comprador)

    # 1. Cancelar um Pix: o estoque volta
    api.chamar("POST", f"/projetos/{anuncio_id}/checkout/pix/", comprador["token"])
    assert estoque() == 2
    pagina.evaluate("router('meus-pedidos')")
    card = card_do_pedido(pagina, titulo)
    card.locator("button:has-text('Cancelar pedido')").click()
    confirmar_modal(pagina)
    pagina.wait_for_selector("#grid-pedidos-page :text('Cancelado (Pix não pago)')")
    assert estoque() == 3

    # 2. Pagar e abrir disputa
    pedido = api.chamar("POST", f"/projetos/{anuncio_id}/checkout/pix/", comprador["token"])[1]["pedido_id"]
    api.chamar("POST", f"/pedidos/{pedido}/pix/confirmar", comprador["token"])
    pagina.evaluate("recarregarPedidos()")
    botao = pagina.locator("#grid-pedidos-page button:has-text('Tive um problema')")
    botao.wait_for()
    botao.click()
    pagina.fill(".swal2-textarea", "Não recebi o link do ebook")
    pagina.click(".swal2-confirm")
    pagina.wait_for_selector("#grid-pedidos-page :text('Em disputa')")

    # 3. Vendedor vê o motivo e reembolsa
    pagina_v = abrir()
    entrar(pagina_v, vendedor)
    pagina_v.evaluate("router('dashboard')")
    linha = pagina_v.locator("#lista-minhas-vendas tr", has_text="Em disputa").first
    linha.wait_for()
    assert "Não recebi o link do ebook" in linha.inner_text()
    linha.locator("button:has-text('Reembolsar')").click()
    pagina_v.fill(".swal2-textarea", "Link quebrado, vou corrigir o anúncio")
    pagina_v.click(".swal2-confirm")
    pagina_v.wait_for_selector("#lista-minhas-vendas :text('Reembolsado')")

    # 4. Comprador vê o estorno
    pagina.evaluate("recarregarPedidos()")
    pagina.wait_for_selector("#grid-pedidos-page :text('Estornado')")


def test_prazo_do_pix_aparece_na_hora_local(api, abrir):
    vendedor, comprador = api.conta("Loja"), api.conta("Comprador")
    titulo = "Planilha de Orçamento"
    anuncio_id = api.anuncio(vendedor, titulo, 15, estoque=2)
    pedido = api.chamar("POST", f"/projetos/{anuncio_id}/checkout/pix/", comprador["token"])[1]["pedido_id"]
    expira = datetime.fromisoformat(api.chamar("GET", f"/pedidos/{pedido}", comprador["token"])[1]["pix_expira_em"])

    for fuso, horas in (("America/Manaus", -4), ("Asia/Tokyo", 9)):
        pagina = abrir(fuso)
        entrar(pagina, comprador)
        pagina.evaluate("router('meus-pedidos')")
        card = card_do_pedido(pagina, titulo)
        card.locator(":text('expira às')").wait_for()
        hora_local = expira.astimezone(timezone(timedelta(hours=horas))).strftime("%H:%M")
        assert f"expira às {hora_local}" in card.inner_text(), (fuso, card.inner_text())


def test_mediacao_so_depois_do_comando_de_promover(api, servidor):
    vendedor, comprador, mediador = api.conta("Loja"), api.conta("Comprador"), api.conta("Mediador")
    anuncio_id = api.anuncio(vendedor, "Template de Currículo", 25, estoque=2)
    pedido = api.chamar("POST", f"/projetos/{anuncio_id}/checkout/pix/", comprador["token"])[1]["pedido_id"]
    api.chamar("POST", f"/pedidos/{pedido}/pix/confirmar", comprador["token"])
    api.chamar("POST", f"/pedidos/{pedido}/disputa", comprador["token"], {"motivo": "Arquivo corrompido"})

    assert api.chamar("GET", "/admin/disputas", mediador["token"])[0] == 403   # cadastro não dá poder

    saida = subprocess.run(
        [sys.executable, "-m", "backend.admin", "promover", mediador["email"]],
        cwd=RAIZ, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "DATABASE_URL": servidor["database_url"], "SECRET_KEY": "x"},
    )
    assert saida.returncode == 0, saida.stdout + saida.stderr

    status, disputas = api.chamar("GET", "/admin/disputas", mediador["token"])
    assert status == 200 and pedido in [d["id"] for d in disputas]
    status, resolvido = api.chamar("POST", f"/admin/pedidos/{pedido}/resolver", mediador["token"],
                                   {"decisao": "liberar_vendedor", "motivo": "Vendedor enviou comprovante"})
    assert status == 200 and resolvido["status"] == "finalizado"
    assert resolvido["historico"][-1]["ator"] == "mediacao"


def test_login_bloqueado_mostra_mensagem_na_tela(api, abrir):
    conta = api.conta("Alvo")
    for _ in range(LOGIN_MAX_FALHAS):
        api.chamar("POST", "/login/", corpo={"email": conta["email"], "senha": "chute-errado"})
    pagina = abrir()
    pagina.evaluate("router('login')")
    pagina.fill("#login-email", conta["email"])
    pagina.fill("#login-senha", conta["senha"])
    pagina.evaluate("fazerLogin()")
    pagina.wait_for_selector(".swal2-popup:has-text('Muitas tentativas')")


def test_pix_vencido_expira_sozinho_em_segundo_plano(api, servidor):
    """
    Vence o prazo de um Pix direto no banco e espera o processador em segundo
    plano (2 workers, varredura a cada 2 s) cancelá-lo uma única vez e
    devolver o estoque.
    """
    vendedor, comprador = api.conta("Loja"), api.conta("Comprador")
    anuncio_id = api.anuncio(vendedor, "Pack de Ícones", 9.9, estoque=1)
    pedido = api.chamar("POST", f"/projetos/{anuncio_id}/checkout/pix/", comprador["token"])[1]["pedido_id"]

    banco = create_engine(servidor["database_url"].replace("postgresql://", "postgresql+psycopg2://", 1))
    with banco.begin() as conn:
        conn.execute(text("UPDATE pedidos SET pix_expira_em = pix_expira_em - interval '1 hour' WHERE id = :p"),
                     {"p": pedido})
    banco.dispose()

    limite = time.time() + 30
    while time.time() < limite:
        detalhe = api.chamar("GET", f"/pedidos/{pedido}", comprador["token"])[1]
        if detalhe["status"] == "cancelado":
            break
        time.sleep(1)
    assert detalhe["status"] == "cancelado"
    cancelamentos = [e for e in detalhe["historico"] if e["para_status"] == "cancelado"]
    assert len(cancelamentos) == 1
    assert (cancelamentos[0]["ator"], cancelamentos[0]["motivo"]) == ("sistema", "pix_expirado")
    painel = api.chamar("GET", f"/vendedor/{vendedor['id']}/anuncios", vendedor["token"])[1]
    assert next(a for a in painel if a["id"] == anuncio_id)["estoque"] == 1

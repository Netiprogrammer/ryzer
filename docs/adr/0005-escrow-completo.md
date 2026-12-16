# ADR 0005 — Escrow completo: prazos, disputa, estorno e mediação

**Status:** aceita (Fase 2)

## Contexto
Na Fase 1, um pedido só sabia andar para a frente: aguardando → pago → finalizado.
Na prática:
- um Pix não pago segurava a unidade do estoque **para sempre**;
- o comprador que não recebia o produto não tinha o que fazer;
- o vendedor não tinha como devolver o dinheiro;
- se o comprador sumisse, o pagamento ficava retido **para sempre**.

## Decisão

**Estados novos:** `em_disputa` e `estornado`, além de `cancelado`.

```
aguardando_pagamento ──pagou──> pagamento_retido ──liberou / prazo──> finalizado
       │                          │        │                            ▲
  cancelou/expirou          disputa│        └─vendedor reembolsa─┐       │
       ▼                          ▼                             ▼       │
   cancelado                 em_disputa ──mediação: comprador──> estornado
                                  └──────mediação: vendedor / comprador libera──┘
```

- **Não existe "pago → cancelado".** Depois que o dinheiro entra, desfazer é
  um *estorno*: um evento diferente, com motivo, que não conta como venda.
- **Prazos** ficam no próprio pedido (`pix_expira_em`, `liberar_ate`):
  - **Pix:** 30 minutos. Ao vencer, o pedido é cancelado e a unidade volta ao estoque.
  - **Liberação automática:** 7 dias depois do pagamento, se não houver disputa.
    É o mesmo modelo dos grandes marketplaces: protege o vendedor do
    comprador que some.
  - Abrir disputa **suspende** a liberação automática.
- **Processador de prazos** em segundo plano, com um laço em cada worker do gunicorn:
  - Um **advisory lock** (`pg_try_advisory_lock`) deixa só um worker varrer por
    rodada; os outros pulam, sem esperar. Sem isso, os 4 workers, que sobem
    juntos, se atropelavam e o Postgres abortava alguns por deadlock
    (achado da revisão de QA).
  - Cada lote é lido com `FOR UPDATE SKIP LOCKED`: um pedido que o comprador
    está pagando ou cancelando naquele instante é pulado e volta na rodada
    seguinte.
  - O estoque é devolvido agrupado por anúncio, em ordem de id.
  - Mesmo sem a varredura, um Pix vencido é recusado na hora de pagar.
- **Datas em UTC.** O banco guarda UTC e a API envia as datas com fuso
  (`+00:00`). Antes, o navegador lia a hora do servidor como hora local e o
  "expira às" aparecia 4 horas errado em Manaus.
- **Estoque:**
  - volta no cancelamento e na expiração, com `UPDATE ... SET estoque = estoque + 1`
    atômico;
  - **não** volta no estorno: houve pagamento e o item pode ter sido entregue.
- **Mediação:** só contas com `usuarios.is_admin = true`.
  - Esse campo é ligado **por fora da API** (`python -m backend.admin promover`,
    ou um `UPDATE` no banco). Nenhuma conta nasce admin, nem as de demonstração.
  - A primeira versão usava uma lista de e-mails numa variável de ambiente. A
    revisão de QA mostrou o problema: como o cadastro é aberto e não verifica
    e-mail, quem cadastrasse primeiro o e-mail da lista virava mediador.
  - O histórico mostra o **papel** de quem agiu (comprador, vendedor, sistema,
    mediação), não ids. O papel é gravado numa coluna própria
    (`ator_papel`) na hora da transição, e não deduzido do texto do motivo,
    que é digitado pelo usuário e poderia fingir ser a mediação.
- **Privacidade:**
  - a lista de vendas do vendedor não traz o código de liberação, que
    permitiria a ele liberar o próprio pagamento;
  - o detalhe do pedido só aparece para o comprador, o vendedor e a mediação;
    para qualquer outro, responde 404.

## Consequências
- O processador é a primeira peça "assíncrona" do sistema. Na Fase 4 ele passa
  a publicar eventos na fila, em vez de só mudar o banco.
- A migração 0003 dá prazos coerentes aos pedidos antigos:
  - Pix antigos expiram na primeira varredura e liberam o estoque que estava preso;
  - pedidos pagos ganham 7 dias completos a partir da migração.

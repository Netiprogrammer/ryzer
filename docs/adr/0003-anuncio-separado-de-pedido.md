# ADR 0003 — Anúncio separado de pedido, com histórico de eventos

**Status:** aceita (Fase 1)

## Contexto
A tabela `projetos` era ao mesmo tempo o anúncio e a venda. Consequências:
cada anúncio só podia ser vendido uma vez, não havia histórico de transações e
não dava para calcular nada por período (necessário para metas e ranking).

## Decisão
- `anuncios`: o que está à venda, com `estoque` e `ativo`.
- `pedidos`: cada compra, com o próprio escrow, o **preço congelado** no momento
  da compra e `vendedor_id` copiado (consultas por vendedor sem JOIN).
- `pedido_eventos`: cada mudança de status (de, para, quem, quando).
- Toda mudança de status passa por `crud._transicionar`, que consulta o mapa
  `TRANSICOES_PERMITIDAS` e grava o evento na mesma transação.
- O checkout trava a linha do anúncio (`SELECT ... FOR UPDATE`) antes de
  baixar o estoque: dois compradores simultâneos não levam a mesma última
  unidade (há teste com 10 threads no Postgres).
- As URLs públicas `/projetos/...` foram mantidas por compatibilidade; as
  ações sobre uma compra passaram para `/pedidos/{id}/...`.

## Consequências
- O histórico de eventos é a base da arquitetura orientada a eventos (Fase 4).
- Status guardado como texto com CHECK constraint (não ENUM nativo do Postgres),
  para adicionar estados novos sem `ALTER TYPE`.
- Pedido não pago **ainda não expira** (limitação herdada): resolvido na Fase 2.

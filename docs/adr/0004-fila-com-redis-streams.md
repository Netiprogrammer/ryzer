# ADR 0004 — Fila de eventos com Redis Streams (e não Kafka)

**Status:** aceita (aplicada a partir da Fase 4)

## Contexto
As próximas fases tiram do fluxo síncrono o que não precisa estar nele:
notificações, gamificação dos vendedores e reação a webhooks de pagamento.
Opções avaliadas: Kafka, RabbitMQ e Redis Streams.

## Decisão
**Redis Streams**, com grupos de consumidores, confirmação (`XACK`), nova
tentativa e fila de mensagens que falharam.

- O Redis já entra no projeto para o ranking em tempo real (sorted sets):
  uma peça de infraestrutura a menos.
- Tem hospedagem gratuita, compatível com um projeto de portfólio no ar.
- Cobre os conceitos que importam aqui: entrega pelo menos uma vez,
  consumidores independentes, reprocessamento.

Kafka foi descartado por ser desproporcional ao volume (operação, custo e
cluster para poucos eventos por segundo). RabbitMQ seria aceitável, mas
adicionaria um serviço só para fila.

## Consequências
- Consumidores precisam ser idempotentes (entrega pelo menos uma vez).
- Eventos são publicados via padrão *outbox* (gravados na mesma transação do
  pedido), para não perder evento se o Redis estiver fora do ar.

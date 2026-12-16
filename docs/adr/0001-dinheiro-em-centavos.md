# ADR 0001 — Dinheiro em centavos (inteiro), nunca float

**Status:** aceita (Fase 1)

## Contexto
Os valores eram `Float` no banco e no Python. Float é binário e não representa
exatamente valores como 0,10: `0.1 + 0.2 == 0.30000000000000004`. Em um
marketplace com escrow, saldo de vendedor e, nas próximas fases, metas e
ranking, esses erros se acumulam em somas.

## Decisão
- No banco e em toda conta: **centavos em `Integer`** (`preco_centavos`, `valor_centavos`).
- A conversão acontece só na borda da API (`backend/dinheiro.py`), via `Decimal(str(valor))`.
- Valores com mais de 2 casas decimais são **recusados** (422), não arredondados em silêncio.
- As respostas continuam trazendo `valor` em reais (compatibilidade com o frontend)
  e passam a trazer também `valor_centavos`, que é o campo exato.

## Consequências
- Somas no banco (`SUM`) são exatas.
- Clientes novos devem preferir `valor_centavos`.
- A migração 0002 converte os floats existentes arredondando ao centavo (`ROUND_HALF_UP`).

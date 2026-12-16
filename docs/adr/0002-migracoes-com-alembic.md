# ADR 0002 — Migrações com Alembic, aplicadas na subida com advisory lock

**Status:** aceita (Fase 1)

## Contexto
O schema era criado com `Base.metadata.create_all`, que só cria tabelas que
não existem: nunca adiciona coluna nem altera tabela. Qualquer mudança de
modelo exigia apagar o banco de produção (Neon).

## Decisão
- **Alembic** versiona o schema (`backend/migrations/`).
- A revisão `0001_baseline_legado` descreve o schema antigo. Um banco que já
  existia sem `alembic_version` é **carimbado** nela e segue para as próximas
  (`backend/migracoes.py`), sem perder dados.
- A aplicação migra sozinha ao subir. Como o gunicorn sobe vários workers ao
  mesmo tempo, um **advisory lock do Postgres** garante que só um migra; os
  outros esperam e encontram o banco pronto.
- Toda a migração roda em **uma transação** (DDL transacional do Postgres):
  ou aplica tudo, ou nada.

## Consequências
- Mudanças de schema viram arquivos revisáveis em PR.
- Migrações que transformam dados (como a 0002) não têm `downgrade`
  automático: o procedimento é backup antes (no Neon, um branch).
- O CI roda as migrações em SQLite e em Postgres e compara o resultado com os
  models (`compare_metadata`), então model e migração não podem divergir.

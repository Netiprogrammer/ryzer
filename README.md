# 🚀 RYZER — Marketplace com pagamento protegido (escrow) via Pix

[![CI](https://github.com/Netiprogrammer/ryzer/actions/workflows/ci.yml/badge.svg)](https://github.com/Netiprogrammer/ryzer/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)

O **Ryzer** é um marketplace em que o dinheiro do comprador fica **retido (escrow)**
até ele confirmar que recebeu o produto. Só então o pagamento é liberado ao vendedor.

**Demo:** https://api-mercado-local.onrender.com/ · **API interativa:** `/docs`

> O Pix é **simulado**: nenhum dinheiro real circula. O objetivo do projeto é
> mostrar como se constrói um fluxo de pagamento correto, não integrar um banco.

---

## O que este projeto demonstra

| Problema real | Como o Ryzer resolve |
|---|---|
| Dinheiro com erro de arredondamento | Valores em **centavos (inteiro)**; float nunca entra em conta ([ADR 0001](docs/adr/0001-dinheiro-em-centavos.md)) |
| Mudar o banco de produção sem perder dados | **Migrações Alembic**, incluindo migração de dados do schema antigo ([ADR 0002](docs/adr/0002-migracoes-com-alembic.md)) |
| Dois compradores levando a última unidade | `SELECT ... FOR UPDATE` no checkout, testado com **10 compras simultâneas** no Postgres |
| Status de pagamento mudando por caminhos indevidos | **Máquina de estados** explícita + **histórico de eventos** de cada pedido ([ADR 0003](docs/adr/0003-anuncio-separado-de-pedido.md)) |
| Vários workers migrando o banco ao mesmo tempo | **Advisory lock** do Postgres na subida |
| Vazamento de dados | Vitrine pública sem comprador, código de liberação ou conteúdo comprado |

## Fluxo do escrow

```mermaid
stateDiagram-v2
    [*] --> aguardando_pagamento: checkout (reserva 1 unidade)
    aguardando_pagamento --> pagamento_retido: Pix confirmado (gera código)
    pagamento_retido --> finalizado: comprador digita o código
    aguardando_pagamento --> cancelado
    pagamento_retido --> cancelado
    finalizado --> [*]
    cancelado --> [*]
```

Cada transição passa por uma única função (`crud._transicionar`), que recusa
caminhos não previstos e grava o evento em `pedido_eventos` na mesma transação.

## Arquitetura

```mermaid
flowchart LR
    UI[Frontend<br/>HTML + JS] -->|REST/JSON| API[FastAPI]
    API --> CRUD[Regras de negócio<br/>crud.py]
    CRUD -->|SQLAlchemy| DB[(PostgreSQL<br/>Neon)]
    MIG[Alembic<br/>na subida, com lock] --> DB
```

**Modelo de dados**

- `usuarios`: quem compra e quem vende
- `anuncios`: o que está à venda (preço em centavos, estoque, ativo)
- `pedidos`: cada compra, com o próprio escrow e o preço congelado
- `pedido_eventos`: histórico de cada mudança de status

## Stack

FastAPI · SQLAlchemy 2 · Alembic · PostgreSQL (Neon) · JWT + bcrypt · Jinja2 + JS ·
Pytest · Ruff · Docker · GitHub Actions

## Como rodar

### Com Docker (recomendado)

```bash
git clone https://github.com/Netiprogrammer/ryzer.git
cd ryzer
docker compose up --build
```

Abra http://localhost:8000. O banco é migrado e populado com produtos de demonstração
automaticamente.

### Sem Docker

Requer Python 3.10+.

```bash
git clone https://github.com/Netiprogrammer/ryzer.git
cd ryzer
python -m venv venv
source venv/bin/activate        # Windows: .\venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env            # opcional: sem DATABASE_URL, usa SQLite local
uvicorn backend.main:app --reload
```

**Contas de demonstração:** `vendedor@ryzer.demo` / `demo12345` (vendedor com produtos)
e `admin@teste.com` / `ryzer123`.

## Testes e qualidade

```bash
pytest -q          # testes de API, dinheiro, estoque e migrações (SQLite)
ruff check .       # lint
```

Para rodar também os testes que exigem Postgres (migração real e compras simultâneas):

```bash
TEST_POSTGRES_URL=postgresql://usuario:senha@localhost:5432/postgres pytest -q
```

O CI roda lint, a suíte completa contra SQLite **e** Postgres, e o build da imagem Docker
em todo pull request.

## Principais rotas

| Método | Rota | O que faz |
|---|---|---|
| `POST` | `/usuarios/` · `/login/` | Cadastro e login (JWT) |
| `GET` | `/projetos/busca` | Vitrine com busca, filtros, ordenação e paginação |
| `POST` | `/projetos/` | Publica anúncio (com estoque) |
| `POST` | `/projetos/{id}/checkout/pix/` | Cria o pedido e o Pix simulado |
| `POST` | `/pedidos/{id}/pix/confirmar` | Simula a confirmação do pagamento |
| `POST` | `/pedidos/{id}/liberar/` | Comprador libera o pagamento com o código |
| `GET` | `/usuarios/{id}/pedidos` | Compras do usuário |
| `GET` | `/vendedor/{id}/anuncios` | Painel do vendedor (estoque e vendas por anúncio) |

Documentação completa e interativa em `/docs`.

## Roadmap

- [x] **Fase 1 — Fundação:** centavos, Alembic, anúncio × pedido, histórico, Docker, CI
- [ ] **Fase 2 — Escrow completo:** cancelamento, estorno, expiração do Pix, disputa
- [ ] **Fase 3 — Webhook de pagamento:** gateway simulado com assinatura HMAC, idempotência e padrão outbox
- [ ] **Fase 4 — Eventos:** Redis Streams com consumidores independentes ([ADR 0004](docs/adr/0004-fila-com-redis-streams.md))
- [ ] **Fase 5 — Gamificação de vendedores:** metas, pontos e ranking em tempo real
- [ ] **Fase 6 — Prova de carga:** k6 com os números publicados aqui

## Decisões de arquitetura

As escolhas importantes estão registradas em [`docs/adr/`](docs/adr/).

## 👥 Desenvolvedores

Este projeto foi idealizado e desenvolvido por:

**João Lucas Rebouças**

**João Araújo Neto**

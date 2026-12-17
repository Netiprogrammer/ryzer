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
| Pix abandonado prendendo estoque; comprador que some | **Prazos** (Pix expira, liberação automática) aplicados em segundo plano com `SKIP LOCKED` |
| Comprador que não recebeu / vendedor que não pode entregar | **Disputa**, **estorno** e **mediação**, cada um com motivo e papel de quem agiu registrados |
| Prazo exibido no fuso errado | Datas guardadas em **UTC** e enviadas com fuso; o navegador mostra na hora local |
| Deploy quebrado recebendo tráfego | Migração falhada impede a subida (a versão anterior fica no ar); `/health` confere banco **e** versão da migração, com timeout |
| Adivinhação de senha | Limite de tentativas por e-mail, com fila por e-mail no Postgres (testado com 60 tentativas simultâneas) e tempo constante para e-mail inexistente ([ADR 0006](docs/adr/0006-producao-confiavel.md)) |
| Segredos vazando para o monitoramento | Sentry sem corpo de requisição nem variáveis locais; teste procura a senha e o token no que seria enviado |
| Vazamento de dados | Vitrine pública sem comprador, código de liberação ou conteúdo comprado |

## Fluxo do escrow

```mermaid
stateDiagram-v2
    [*] --> aguardando_pagamento: checkout (reserva 1 unidade)
    aguardando_pagamento --> pagamento_retido: Pix confirmado (gera código)
    aguardando_pagamento --> cancelado: comprador cancela / Pix expira (30 min)
    pagamento_retido --> finalizado: comprador digita o código / prazo de 7 dias
    pagamento_retido --> em_disputa: comprador contesta
    pagamento_retido --> estornado: vendedor reembolsa
    em_disputa --> finalizado: mediação a favor do vendedor / comprador libera
    em_disputa --> estornado: mediação a favor do comprador / vendedor reembolsa
    finalizado --> [*]
    cancelado --> [*]
    estornado --> [*]
```

Cada transição passa por uma única função (`crud._transicionar`), que recusa
caminhos não previstos e grava o evento em `pedido_eventos` na mesma transação,
com o motivo. Depois de pago, não existe "cancelar": só **estorno**, que fica
registrado como tal e não conta como venda ([ADR 0005](docs/adr/0005-escrow-completo.md)).

Os prazos são aplicados por um **processador em segundo plano**: cada worker do gunicorn roda o
seu, e o `FOR UPDATE SKIP LOCKED` garante que dois workers nunca processem o mesmo pedido.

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
Pytest · Playwright · Ruff · Docker · GitHub Actions · Sentry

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

**Configuração opcional** (variáveis de ambiente, veja `.env.example`):
`PIX_EXPIRA_MINUTOS` (padrão 30) e `LIBERACAO_AUTOMATICA_DIAS` (padrão 7).

**Mediação de disputas:** cadastre-se pelo site e promova a sua conta:

```bash
python -m backend.admin promover voce@exemplo.com
```

Sem terminal no servidor, rode no console SQL do banco:
`UPDATE usuarios SET is_admin = true WHERE lower(email) = 'voce@exemplo.com';`

Nenhuma conta é administradora por padrão, nem as de demonstração. O cadastro
não verifica e-mail, então esse poder nunca vem de algo digitado no site.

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

### Testes no navegador

`tests/e2e` sobe o app de verdade (gunicorn, Postgres, migrações, processador de prazos) e
percorre os fluxos clicando na tela com Playwright: compra, liberação, cancelamento, disputa,
reembolso, mediação, login bloqueado e prazo no fuso local. Qualquer erro de JavaScript na
página reprova o teste.

```bash
pip install playwright && playwright install chromium
RYZER_E2E=1 TEST_POSTGRES_URL=postgresql://usuario:senha@localhost:5432/postgres pytest tests/e2e -v
```

O CI roda em todo pull request:
- lint;
- a suíte completa contra SQLite **e** Postgres;
- os testes no navegador;
- o build da imagem Docker.

Deploy, staging e monitoramento: veja [`docs/DEPLOY.md`](docs/DEPLOY.md).

## Principais rotas

| Método | Rota | O que faz |
|---|---|---|
| `POST` | `/usuarios/` · `/login/` | Cadastro e login (JWT) |
| `GET` | `/projetos/busca` | Vitrine com busca, filtros, ordenação e paginação |
| `POST` | `/projetos/` | Publica anúncio (com estoque) |
| `POST` | `/projetos/{id}/checkout/pix/` | Cria o pedido e o Pix simulado |
| `POST` | `/pedidos/{id}/pix/confirmar` | Simula a confirmação do pagamento |
| `POST` | `/pedidos/{id}/liberar/` | Comprador libera o pagamento com o código |
| `POST` | `/pedidos/{id}/cancelar` | Comprador cancela um Pix ainda não pago |
| `POST` | `/pedidos/{id}/disputa` | Comprador contesta um pedido pago |
| `POST` | `/pedidos/{id}/estornar` | Vendedor reembolsa o comprador |
| `GET` | `/pedidos/{id}` | Pedido com histórico (comprador, vendedor ou mediação) |
| `GET` | `/vendedor/{id}/vendas` | Vendas do vendedor, com disputas |
| `GET` / `POST` | `/admin/disputas` · `/admin/pedidos/{id}/resolver` | Mediação (contas com `is_admin`) |
| `GET` | `/usuarios/{id}/pedidos` | Compras do usuário |
| `GET` | `/vendedor/{id}/anuncios` | Painel do vendedor (estoque e vendas por anúncio) |

Documentação completa e interativa em `/docs`.

## Roadmap

- [x] **Fase 1 — Fundação:** centavos, Alembic, anúncio × pedido, histórico, Docker, CI
- [x] **Fase 2 — Escrow completo:** cancelamento, expiração do Pix, liberação automática, disputa, estorno e mediação
- [x] **Fase 3 — Produção confiável:** health check real, Sentry, limite de login, testes no navegador no CI, guia de deploy e staging
- [ ] **Fase 4 — Pagamento real em sandbox:** webhook assinado, idempotência e padrão outbox
- [ ] **Fase 5 — Eventos e notificações:** Redis Streams ([ADR 0004](docs/adr/0004-fila-com-redis-streams.md)), e-mails, verificação de e-mail e recuperação de senha
- [ ] **Fase 6 — Gamificação de vendedores:** metas, pontos, avaliações e ranking em tempo real
- [ ] **Fase 7 — Prova de carga:** k6 com os números publicados aqui

## Decisões de arquitetura

As escolhas importantes estão registradas em [`docs/adr/`](docs/adr/).

## 👥 Desenvolvedores

Este projeto foi idealizado e desenvolvido por:

**João Lucas Rebouças**

**João Araújo Neto**

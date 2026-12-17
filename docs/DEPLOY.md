# Deploy do Ryzer (Render + Neon)

Este guia cobre:
- publicar uma versão nova com segurança;
- montar um ambiente de **staging**;
- ligar o monitoramento.

A aplicação já faz sozinha o que costuma ser passo manual:
- **aplica as migrações na subida**, com um lock para os workers não brigarem;
- **cria os dados de demonstração**.

## 1. Variáveis de ambiente

| Variável | Obrigatória | Para quê |
|---|---|---|
| `DATABASE_URL` | sim | Conexão do Postgres (Neon). |
| `SECRET_KEY` | sim | Assina os tokens de login. Valor longo e aleatório, diferente em cada ambiente. |
| `AMBIENTE` | não | `producao` (padrão), `staging`... Aparece no Sentry. |
| `SENTRY_DSN` | não | Liga o monitoramento de erros (seção 4). |
| `PIX_EXPIRA_MINUTOS` | não | Validade do Pix. Padrão: 30. |
| `LIBERACAO_AUTOMATICA_DIAS` | não | Prazo do comprador antes da liberação automática. Padrão: 7. |
| `LOGIN_MAX_FALHAS` / `LOGIN_JANELA_MINUTOS` | não | Limite de senhas erradas por e-mail. Padrão: 10 em 15 min. |
| `BCRYPT_ROUNDS` | não | Custo do hash de senha. Padrão: 12. A aplicação recusa subir com menos de 10 em `producao`/`staging`. |
| `PRAZOS_INTERVALO_SEGUNDOS` | não | Intervalo do processador em segundo plano. Padrão: 900 (15 min); veja a seção 2. |
| `PROCESSAR_PRAZOS_EM_SEGUNDO_PLANO` | não | Padrão: `true`. Se desligar, nada expira, nada é liberado automaticamente e as tentativas de login antigas não são apagadas. |
| `WEB_CONCURRENCY` | não | Número de workers do gunicorn (Docker). |

Gere uma `SECRET_KEY` com:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## 2. Health checks

A aplicação tem dois:

| Caminho | O que confere | Quando usar |
|---|---|---|
| `/health/vivo` | Só que o processo responde. Não toca no banco. | **Health check do Render.** |
| `/health` | Que o banco responde (em até 3 s) **e** está na migração mais nova. Senão, 503. | Conferir um deploy, ou num monitor externo a cada 10–15 min. |

**Por que o Render não usa o `/health`:**
- O Render chama o health check a cada poucos segundos, e cada chamada ao
  `/health` acorda o banco.
- No plano gratuito do Neon, o banco só deixa de gastar horas de computação
  depois de 5 minutos sem consultas. Com o Render chamando o tempo todo, ele
  nunca dorme, e a cota mensal acaba no meio do mês.
- A proteção contra deploy quebrado não depende disso. Se a migração falhar
  (ou o banco não responder na subida, depois de 3 tentativas), a aplicação
  **se recusa a subir**, o deploy falha e o Render mantém a versão anterior no ar.

**Limites:**
- Se o banco cair com tudo no ar, nenhuma versão consegue atender. O `/health`
  responde 503 rápido, mas não há o que o Render possa fazer.
- Depois que uma versão nova migra o banco, as instâncias antigas que ainda
  estiverem de pé respondem 503 no `/health` (versão diferente) até serem trocadas.

**Pelo mesmo motivo do Neon,** o processador de prazos roda a cada 15 minutos,
e não a cada minuto. A precisão não sofre:
- um Pix vencido é recusado na hora de pagar;
- o checkout recupera na hora as unidades presas em reservas vencidas.

Com um plano pago do Neon, dá para baixar o intervalo (`PRAZOS_INTERVALO_SEGUNDOS`).

## 3. Staging (testar antes da produção)

Staging é uma cópia do site, com um banco separado, para testar mudanças
(principalmente migrações) antes de chegarem aos usuários.

1. **Banco:** no Neon, crie um *branch* a partir do banco de produção. Ele copia
   os dados de produção sem afetá-los. Copie a string de conexão do branch.
2. **App:** no Render, crie um segundo Web Service apontando para o mesmo
   repositório, com:
   - `DATABASE_URL` = a string do branch;
   - `SECRET_KEY` = outra chave;
   - `AMBIENTE=staging`;
   - health check em `/health/vivo`.
3. **Fluxo de trabalho:**
   - abra o PR;
   - aponte o serviço de staging para a branch do PR e publique;
   - teste no site de staging;
   - só então faça o merge na `main` (que publica a produção).
4. Para testar uma migração com dados frescos, recrie o branch do Neon a partir
   da produção antes de publicar no staging.

## 4. Monitoramento de erros (Sentry)

1. Crie um projeto Python/FastAPI no Sentry (há plano gratuito) e copie o **DSN**.
2. Coloque-o em `SENTRY_DSN` no Render, nos dois ambientes, cada um com o seu `AMBIENTE`.

O Sentry recebe as exceções não tratadas, com stack trace e rota. Por configuração, **nunca são enviados**:
- **o corpo das requisições**, porque o do `/login/` tem a senha;
- **as variáveis locais do stack trace**, que no login têm a senha digitada e
  nos middlewares têm o token de acesso (há um teste que prova isso);
- os dados do usuário.

Os cabeçalhos `Authorization` e `Cookie` são filtrados pelo próprio SDK.

## 5. Checklist de cada deploy com migração

1. [ ] CI verde no PR. Os 4 jobs: lint, testes em SQLite e Postgres, navegador, Docker.
2. [ ] Testado no staging, com um branch recente do banco de produção.
3. [ ] **Backup:** crie um branch do Neon de produção logo antes do merge.
   Algumas migrações transformam dados e não têm volta automática.
4. [ ] Merge na `main`.
5. [ ] Depois do deploy:
   - `/health` (aberto no navegador) responde `"status": "ok"` com a migração nova;
   - o fluxo de compra funciona no site;
   - não apareceu nenhum erro novo no Sentry.

## 6. Mediação de disputas

O poder de mediar nunca vem do cadastro. Cadastre a sua conta pelo site e rode,
no console SQL do Neon:

```sql
UPDATE usuarios SET is_admin = true WHERE lower(email) = 'voce@exemplo.com';
```

Com acesso a um terminal no servidor, dá para usar também `python -m backend.admin promover voce@exemplo.com`.

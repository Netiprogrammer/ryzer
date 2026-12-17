# ADR 0006 — Produção confiável: health check, proteção do login e testes no navegador

**Status:** aceita (Fase 3)

## Contexto
Depois das fases 1 e 2, o código estava bem testado, mas a operação não:
- o `/health` respondia "Online" mesmo com o banco fora ou a migração falhada,
  então o Render publicava versões quebradas;
- ninguém era avisado de erros em produção;
- dava para tentar senhas sem limite;
- os testes no navegador existiam só fora do repositório;
- a suíte levava mais de 2 minutos.

## Decisões

**Health check em dois níveis.**
- `/health` (prontidão) confere o banco **e** a versão do schema contra o head
  das migrações. Responde 503 se algo estiver errado, e **nunca demora mais de
  3 s**. Com o banco travado (rede parada, não recusada), a consulta ficava
  pendurada por minutos. Agora há timeouts de rede na conexão
  (`connect_timeout`, keepalives, `tcp_user_timeout`) e um limite de tempo no
  próprio check.
- `/health/vivo` só diz que o processo responde. **É ele que o Render usa.**
  - A primeira versão apontava o Render para o `/health`. A revisão de QA
    lembrou que o Render chama a cada poucos segundos: o Neon gratuito nunca
    dormiria e a cota de computação acabaria no meio do mês.
  - A proteção contra deploy quebrado já existe: com migração falhada, a
    aplicação se recusa a subir e o Render mantém a versão anterior.
- Pelo mesmo motivo, o processador de prazos passou a rodar a cada 15 minutos.
  Para não perder precisão, um Pix vencido é recusado na hora de pagar, e o
  checkout recupera na hora o estoque preso em reservas vencidas.

**Sentry opcional**, ligado por `SENTRY_DSN`.
- Não envia o corpo das requisições, porque o do `/login/` contém a senha.
- Não envia as **variáveis locais** do stack trace. A revisão de QA mostrou que,
  no padrão do SDK, a senha e o token `Bearer` iam junto. Um teste liga o
  Sentry, provoca erros no login e numa rota autenticada e procura os dois
  segredos em tudo o que seria enviado.
- Sem DSN, nada é importado.

**Limite de login por e-mail, guardado no banco.**
- Depois de 10 senhas erradas em 15 minutos, o login responde 429 com `Retry-After`.
  O bloqueio vem **antes** de conferir a senha; senão, não impediria a adivinhação.
- Conferir o contador, testar a senha e registrar a falha acontecem numa
  **fila por e-mail** (`pg_advisory_xact_lock`). Sem ela, 200 tentativas
  simultâneas liam "9 falhas" ao mesmo tempo: a revisão de QA conseguiu
  68 testes de senha com limite 10. Há teste com 60 tentativas simultâneas.
- No banco, e não na memória do processo: são vários workers e deploys frequentes.
- Por e-mail, e não por IP: atrás do proxy do Render o IP visto é o do proxy, e
  confiar em `X-Forwarded-For` sem configurar a cadeia de proxies abre brecha.
- O limite vale também para e-mails sem conta, e um e-mail sem conta gasta o
  mesmo tempo de bcrypt (hash falso). Assim ninguém descobre quem tem conta.
- **Trade-off aceito:** alguém pode bloquear o login de outra pessoa por até
  15 minutos errando a senha dela de propósito. É o mesmo comportamento da
  maioria dos sites. Uma recuperação por e-mail resolveria (futuro).
- Um login certo zera o contador, e a faxina das tentativas antigas roda no
  processador em segundo plano.

**Custo do bcrypt configurável.**
- Produção usa 12 e os testes usam 4: a suíte caiu de cerca de 2 minutos para cerca de 25 segundos.
- O custo fica gravado em cada hash, então mudar o valor não invalida senhas antigas.
- Um login certo **refaz o hash** quando o custo é diferente do configurado.
  Senão, contas antigas e e-mails inexistentes teriam tempos de resposta
  diferentes, e o tempo voltaria a revelar quem tem conta.
- Configurações são validadas na subida: a aplicação recusa, por exemplo,
  bcrypt abaixo de 10 em produção ou um limite de login igual a zero.

**SweetAlert2 servido pelo próprio app** (com a licença MIT). Os modais de
compra dependem dele; se a CDN caísse, ninguém conseguia comprar. Ícones e fontes
continuam em CDN: sem eles o visual piora, mas nada para de funcionar.

**Testes no navegador no repositório e no CI** (`tests/e2e`).
- Cada execução sobe o app de verdade num banco vazio: gunicorn com 2 workers,
  migrações e o processador de prazos com o Pix expirando em 1 minuto.
- Os fluxos são feitos clicando na tela: compra pelo carrinho, liberação,
  cancelamento, disputa, reembolso, mediação, login bloqueado e prazo exibido
  no fuso de quem vê.
- O teste falha se a página tiver qualquer erro de JavaScript.
- Ficam fora do `pytest` comum (exigem `RYZER_E2E=1`) e rodam num job próprio do CI.

## Fora desta fase (e por quê)
- **Token em cookie `httpOnly`:** muda todo o fluxo de autenticação do frontend
  e exige proteção CSRF. Vale fazer junto com a reescrita do frontend.
- **Verificação de e-mail e recuperação de senha:** precisam de um provedor de
  e-mail configurado. Vêm junto com as notificações (fila de eventos).

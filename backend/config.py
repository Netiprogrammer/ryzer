import secrets
import warnings

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Configurações da aplicação.

    Tudo aqui é lido de variáveis de ambiente (ou de um arquivo .env local,
    veja .env.example). Nada de segredo fica hardcoded no código-fonte —
    isso evita o que aconteceu antes: a senha do banco de produção e a
    SECRET_KEY foram commitadas e ficaram expostas publicamente no
    histórico do Git.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    PROJECT_NAME: str = "Ryzer"
    PROJECT_VERSION: str = "1.0.0"

    # Por padrão usamos SQLite local, ótimo para rodar o projeto e demonstrar
    # sem depender de nenhuma infraestrutura externa. Em produção, defina
    # DATABASE_URL no ambiente apontando para o Postgres (ou outro banco).
    DATABASE_URL: str = "sqlite:///./ryzer.db"

    # Se SECRET_KEY não vier do ambiente, geramos uma aleatória só para essa
    # execução. Isso é seguro para rodar localmente/demonstrar, mas significa
    # que tokens emitidos antes de um restart deixam de ser válidos depois.
    # Em produção, defina SECRET_KEY no ambiente com um valor fixo e secreto.
    SECRET_KEY: str = secrets.token_hex(32)

    # Na subida da aplicação: aplica as migrações pendentes e cria os dados
    # de demonstração. Os testes desligam isso (usam um banco em memória).
    PREPARAR_BANCO_NO_STARTUP: bool = True

    # ---- Prazos do escrow (Fase 2) ----
    # Pix não pago dentro deste prazo é cancelado e a unidade volta ao estoque.
    PIX_EXPIRA_MINUTOS: int = Field(30, ge=1)
    # Depois de pago, o comprador tem este prazo para liberar o pagamento ou
    # abrir uma disputa. Passado o prazo sem nenhum dos dois, o pagamento é
    # liberado automaticamente ao vendedor (como nos grandes marketplaces).
    LIBERACAO_AUTOMATICA_DIAS: int = Field(7, ge=1)
    # Processador de prazos em segundo plano (expira Pix, libera pagamentos
    # vencidos e apaga tentativas de login antigas). Intervalo entre varreduras.
    # 15 min por padrão, e não 1 min: cada varredura acorda o banco, e o Neon
    # gratuito só economiza horas de computação quando fica 5 min sem consultas.
    # A precisão não sofre: um Pix vencido é recusado na hora de pagar e o
    # checkout recupera na hora o estoque de reservas vencidas daquele anúncio.
    PROCESSAR_PRAZOS_EM_SEGUNDO_PLANO: bool = True
    PRAZOS_INTERVALO_SEGUNDOS: int = Field(900, ge=1)

    # ---- Produção (Fase 3) ----
    # Custo do bcrypt (cada +1 dobra o tempo). 12 é o padrão recomendado; os
    # testes usam 4 para rodar rápido — o hash guarda o próprio custo, então
    # senhas antigas continuam funcionando se o valor mudar.
    BCRYPT_ROUNDS: int = Field(12, ge=4, le=16)
    # Proteção contra adivinhação de senha: depois de LOGIN_MAX_FALHAS erros
    # para o mesmo e-mail dentro da janela, o login responde 429 até a janela passar.
    LOGIN_MAX_FALHAS: int = Field(10, ge=1)
    LOGIN_JANELA_MINUTOS: int = Field(15, ge=1)
    # Monitoramento de erros (opcional). Sem DSN, o Sentry fica desligado.
    SENTRY_DSN: str = ""
    AMBIENTE: str = "producao"  # aparece no Sentry: producao, staging, local...
    # Tempo máximo do /health antes de responder 503 (o Render espera 5 s).
    HEALTH_TIMEOUT_SEGUNDOS: float = Field(3, gt=0)

    @model_validator(mode="after")
    def _bcrypt_forte_em_producao(self):
        # Custo baixo só serve para testes; em produção deixaria as senhas
        # muito mais fáceis de quebrar se o banco vazasse.
        if self.AMBIENTE in ("producao", "staging") and self.BCRYPT_ROUNDS < 10:
            raise ValueError("BCRYPT_ROUNDS abaixo de 10 só é permitido fora de producao/staging.")
        return self

    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24


settings = Settings()


# model_fields_set só contém os campos que vieram de uma fonte real (env var
# ou .env) — um valor puramente default (como o secrets.token_hex acima) não
# entra aqui. É assim que sabemos se a SECRET_KEY foi configurada de verdade.
if "SECRET_KEY" not in settings.model_fields_set:
    warnings.warn(
        "SECRET_KEY não definida no ambiente — usando uma chave aleatória "
        "gerada para esta execução. Tokens de login não vão sobreviver a um "
        "restart do servidor. Defina SECRET_KEY no ambiente (ou em um "
        "arquivo .env) antes de colocar isso em produção.",
        stacklevel=1,
    )

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from backend.config import settings

SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL

if "sqlite" in SQLALCHEMY_DATABASE_URL:
    engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
else:
    # Fixamos o driver explicitamente como psycopg2 (instalado via
    # psycopg2-binary no requirements.txt). Sem isso, versões mais novas
    # do SQLAlchemy tentam usar o driver "psycopg" (v3) por padrão para
    # URLs "postgresql://" simples, e como só o psycopg2 está instalado,
    # a aplicação nem sobe (ModuleNotFoundError: No module named 'psycopg').
    url_banco = SQLALCHEMY_DATABASE_URL
    if url_banco.startswith("postgresql://"):
        url_banco = url_banco.replace("postgresql://", "postgresql+psycopg2://", 1)
    # pool_pre_ping: antes de usar uma conexão que estava parada no pool, o
    # SQLAlchemy testa se ela ainda está viva e, se não estiver, abre outra.
    # Isso é essencial com o Neon (Postgres serverless), que derruba conexões
    # ociosas: sem isso, a primeira requisição depois de um tempo parado
    # tomava "SSL connection has been closed unexpectedly" e virava um 500
    # (já aconteceu em produção na listagem da vitrine).
    # pool_recycle: renova conexões com mais de 5 min, antes do servidor
    # decidir fechá-las por conta própria.
    #
    # Timeouts de rede: sem eles, se o banco parar de responder (rede travada,
    # não recusada), qualquer consulta — inclusive a do /health — ficava
    # pendurada por minutos, segurando uma thread do servidor cada uma.
    #   connect_timeout: desiste de abrir conexão depois de 5 s;
    #   keepalives + tcp_user_timeout: derrubam em ~15 s uma conexão aberta
    #   cujo outro lado sumiu.
    engine = create_engine(
        url_banco,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_timeout=10,
        connect_args={
            "connect_timeout": 5,
            "keepalives": 1,
            "keepalives_idle": 10,
            "keepalives_interval": 5,
            "keepalives_count": 3,
            "tcp_user_timeout": 15000,
        },
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

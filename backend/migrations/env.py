"""
Ambiente do Alembic. Usa o MESMO engine da aplicação (backend/database.py),
então a URL do banco vem de DATABASE_URL e o ajuste do driver psycopg2 vale
aqui também.

Quando a migração é disparada pela própria aplicação (backend/migracoes.py),
a conexão já aberta chega em config.attributes["connection"] — assim a
migração roda dentro da transação e do lock de quem chamou.
"""
from alembic import context

from backend import models  # noqa: F401  (registra as tabelas no metadata)
from backend.database import Base, engine

target_metadata = Base.metadata


def _configurar_e_rodar(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        # render_as_batch: no SQLite, ALTER TABLE é limitado; o modo batch
        # recria a tabela por baixo dos panos. No Postgres não muda nada.
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(
        url=str(engine.url),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    conexao_existente = context.config.attributes.get("connection")
    if conexao_existente is not None:
        _configurar_e_rodar(conexao_existente)
        return
    with engine.connect() as connection:
        _configurar_e_rodar(connection)
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

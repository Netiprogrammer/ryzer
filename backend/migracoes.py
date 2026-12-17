"""
Aplica as migrações do banco (Alembic) a partir da própria aplicação.

Três situações possíveis ao subir:
1. Banco novo (vazio): roda todas as migrações desde a 0001.
2. Banco legado, criado pelo antigo Base.metadata.create_all (tem as tabelas
   mas não tem a tabela 'alembic_version'): "carimbamos" a baseline 0001 sem
   executá-la e seguimos a partir dali — é o caso da produção no Neon.
3. Banco já versionado: aplica só o que estiver pendente (ou nada).
"""
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.engine import Engine

BASELINE = "0001_baseline_legado"
_RAIZ = Path(__file__).resolve().parent.parent


@lru_cache(maxsize=1)
def versao_esperada() -> str:
    """A revisão mais nova que este código conhece (o "head" das migrações)."""
    return ScriptDirectory.from_config(_config()).get_current_head()


def versao_atual(db) -> str | None:
    """Revisão em que o banco está (None se nunca foi migrado)."""
    return MigrationContext.configure(db.connection()).get_current_revision()


def _config() -> Config:
    cfg = Config(str(_RAIZ / "alembic.ini"))
    cfg.set_main_option("script_location", str(_RAIZ / "backend" / "migrations"))
    return cfg


def migrar(engine: Engine) -> None:
    cfg = _config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        tabelas = set(inspect(conn).get_table_names())
        # Pela revisão atual (e não pela existência da tabela alembic_version):
        # no SQLite, uma primeira tentativa que falhou pode deixar a tabela
        # criada, porém vazia — e o banco precisaria ser carimbado do mesmo jeito.
        sem_versao = MigrationContext.configure(conn).get_current_revision() is None
        if sem_versao and "usuarios" in tabelas:
            print(f"🏷️  Banco legado sem versão: carimbando a baseline {BASELINE}.")
            command.stamp(cfg, BASELINE)
        command.upgrade(cfg, "head")

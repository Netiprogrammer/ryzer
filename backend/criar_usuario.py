import os
import sys

# Adiciona o diretório atual ao path para achar o pacote backend
sys.path.append(os.getcwd())

from sqlalchemy import text

from backend.database import SessionLocal, engine
from backend.migracoes import migrar
from backend.models import Anuncio, Usuario
from backend.security import gerar_senha_hash

# Chave arbitrária (só precisa ser constante) para o advisory lock do
# Postgres usado abaixo, evitando corrida entre múltiplos processos.
_ADVISORY_LOCK_KEY = 72_700_001

# (título, preço em CENTAVOS, categoria, conteúdo entregue, estoque)
PRODUTOS_DEMO = [
    ("Placa de Vídeo RTX 4070 Super 12GB", 429990, "hardware",
     "Chave de ativação enviada via e-mail após confirmação.", 3),
    ("Processador Ryzen 7 7800X3D", 219900, "hardware",
     "Código de rastreio Correios: BR123456789DEMO.", 3),
    ("Mouse Gamer Logitech G502 Lightspeed", 34990, "perifericos",
     "Link de frete grátis + nota fiscal enviados por e-mail.", 5),
    ("Teclado Mecânico Logitech Pro X", 59990, "perifericos",
     "Código de rastreio Correios: BR987654321DEMO.", 5),
    ("PC Gamer Completo Ryzen 5 + RTX 3060", 589000, "computadores",
     "Instruções de retirada/entrega combinadas via chat.", 2),
    ("Curso Completo de Python para Dados", 19700, "software",
     "Link de acesso à plataforma: https://exemplo.com/curso-python (demo).", 50),
]


def criar_usuario_inicial():
    print("🔄 Verificando integridade do banco de dados...")

    # Em produção o Render sobe a aplicação com vários processos (workers)
    # ao mesmo tempo, e cada um chama essa função no próprio startup. Sem
    # proteção, todos tentam criar as tabelas/tipos e inserir o mesmo
    # usuário admin/vendedor ao mesmo tempo — o Postgres rejeita a criação
    # duplicada (do tipo enum, ou do e-mail que é unique), abortando a
    # transação de quem perde a corrida. Um advisory lock do Postgres
    # serializa a função inteira (migrações + seed): só um processo passa
    # por vez, os demais esperam a vez e, ao continuar, tudo já existe
    # (migrações e seed são idempotentes, não fazem nada de novo).
    # SQLite (uso local/dev, processo único) não tem essa corrida, então
    # pula o lock, que nem existe nesse dialeto.
    usa_lock_postgres = engine.dialect.name == "postgresql"
    lock_conn = None
    if usa_lock_postgres:
        lock_conn = engine.connect()
        lock_conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": _ADVISORY_LOCK_KEY})

    try:
        # Migrações do Alembic (e não mais create_all): o create_all só cria
        # tabelas que não existem — nunca altera uma tabela existente, então
        # qualquer mudança de schema exigia apagar o banco.
        migrar(engine)
        _seed_dados_iniciais()
    finally:
        if lock_conn is not None:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _ADVISORY_LOCK_KEY})
            lock_conn.close()


def _seed_dados_iniciais():
    db = SessionLocal()

    try:
        # --- Usuário admin (acesso administrativo/testes) ---
        email_admin = "admin@teste.com"
        senha_admin = os.environ.get("RYZER_ADMIN_SENHA", "ryzer123")
        admin = db.query(Usuario).filter(Usuario.email == email_admin).first()
        if not admin:
            print(f"-> Criando usuário admin: {email_admin}...")
            admin = Usuario(
                nome="Administrador",
                email=email_admin,
                senha_hash=gerar_senha_hash(senha_admin),
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
            print(f"✅ Admin criado (senha: {senha_admin}).")
        else:
            print("⚠️  O usuário admin já existe.")

        # --- Vendedor de demonstração, com produtos na vitrine ---
        email_demo = "vendedor@ryzer.demo"
        senha_demo = os.environ.get("RYZER_DEMO_SENHA", "demo12345")
        vendedor = db.query(Usuario).filter(Usuario.email == email_demo).first()
        if not vendedor:
            print(f"-> Criando vendedor de demonstração: {email_demo}...")
            vendedor = Usuario(
                nome="Loja Demo Ryzer",
                email=email_demo,
                senha_hash=gerar_senha_hash(senha_demo),
            )
            db.add(vendedor)
            db.commit()
            db.refresh(vendedor)
            print(f"✅ Vendedor demo criado (senha: {senha_demo}).")
        else:
            print("⚠️  O vendedor de demonstração já existe.")

        produtos_existentes = db.query(Anuncio).filter(
            Anuncio.vendedor_id == vendedor.id
        ).count()

        if produtos_existentes == 0:
            print(f"-> Publicando {len(PRODUTOS_DEMO)} produtos de demonstração...")
            for titulo, preco_centavos, categoria, conteudo, estoque in PRODUTOS_DEMO:
                db.add(Anuncio(
                    titulo=titulo,
                    preco_centavos=preco_centavos,
                    categoria=categoria,
                    vendedor_id=vendedor.id,
                    conteudo_digital=conteudo,
                    estoque=estoque,
                    ativo=True,
                ))
            db.commit()
            print("✅ Produtos de demonstração publicados!")
        else:
            print("⚠️  Já existem produtos do vendedor demo, não vou duplicar.")

    except Exception as e:
        print(f"❌ Erro: {e}")
        db.rollback()
    finally:
        db.close()


if __name__ == "__main__":
    criar_usuario_inicial()

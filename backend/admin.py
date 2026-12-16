"""
Administração de quem pode mediar disputas.

O cadastro do Ryzer é aberto e não verifica e-mail, então o poder de mediar
NUNCA vem de algo que o usuário digita. Ele é ligado por fora da API:

    python -m backend.admin promover voce@exemplo.com
    python -m backend.admin rebaixar voce@exemplo.com
    python -m backend.admin listar

(Sem acesso a um terminal no servidor, o equivalente em SQL é
 UPDATE usuarios SET is_admin = true WHERE lower(email) = 'voce@exemplo.com';)

A conta precisa já existir: cadastre-se pelo site primeiro.
"""
import sys

from sqlalchemy import func

from backend.database import SessionLocal
from backend.models import Usuario


def definir_admin(email: str, ligado: bool) -> bool:
    """Liga/desliga a mediação para a conta com esse e-mail. False se ela não existe."""
    with SessionLocal() as db:
        usuario = db.query(Usuario).filter(func.lower(Usuario.email) == email.strip().lower()).first()
        if not usuario:
            return False
        usuario.is_admin = ligado
        db.commit()
        return True


def listar_admins() -> list[str]:
    with SessionLocal() as db:
        return [u.email for u in db.query(Usuario).filter(Usuario.is_admin.is_(True)).order_by(Usuario.id)]


def main(argv: list[str]) -> int:
    if len(argv) == 1 and argv[0] == "listar":
        admins = listar_admins()
        print("\n".join(admins) if admins else "Nenhum administrador.")
        return 0
    if len(argv) == 2 and argv[0] in ("promover", "rebaixar"):
        if definir_admin(argv[1], ligado=argv[0] == "promover"):
            print(f"OK: {argv[1]} {'agora pode' if argv[0] == 'promover' else 'não pode mais'} mediar disputas.")
            return 0
        print(f"Nenhuma conta com o e-mail {argv[1]}. Cadastre-se pelo site primeiro.")
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

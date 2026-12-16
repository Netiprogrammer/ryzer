"""
Datas e horas no Ryzer: tudo em UTC.

O banco guarda DateTime "sem fuso" (naive), e a regra do projeto é que esses
valores são SEMPRE UTC. Antes, usávamos datetime.now(), que é a hora local do
servidor: no Render (UTC) funcionava por coincidência, mas a API devolvia
"2026-12-16T15:30:00" sem fuso e o navegador em Manaus lia isso como 15:30 de
Manaus — o "Pix expira às ..." aparecia 4 horas errado.

Agora:
- agora_utc() é a única fonte de "agora" (o mesmo valor em qualquer servidor);
- a API devolve as datas com o fuso explícito ("...+00:00"), e o navegador
  converte para a hora local de quem está vendo.
"""
from datetime import datetime, timezone
from typing import Annotated

from pydantic import PlainSerializer


def agora_utc() -> datetime:
    """Agora em UTC, sem tzinfo (o formato que as colunas DateTime guardam)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso_utc(valor: datetime) -> str:
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(timezone.utc).isoformat()


# Tipo para os schemas da API: serializa sempre com o fuso (+00:00).
DataHora = Annotated[datetime, PlainSerializer(_iso_utc, return_type=str, when_used="json")]

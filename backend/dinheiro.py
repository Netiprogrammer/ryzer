"""
Dinheiro no Ryzer: tudo é guardado e calculado em CENTAVOS (inteiro).

Por que não float? Porque float é binário e não representa exatamente
valores como 0,10 ou 4299,90. Exemplo clássico: 0.1 + 0.2 == 0.30000000000000004.
Somando muitas vendas (saldo do vendedor, ranking, metas), esses erros
acumulam. Com inteiros, 10 + 20 == 30 sempre.

Regra do projeto:
- No banco e em qualquer conta: centavos (int).
- Só na borda da API (entrada/saída JSON) convertemos de/para reais, para
  não quebrar o frontend, que trabalha com "valor": 19.9.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# Teto de preço em reais (o mesmo limite que já existia na API).
VALOR_MAX_REAIS = 1_000_000


def reais_para_centavos(valor) -> int:
    """
    Converte um valor em reais (float, int, str ou Decimal) para centavos.

    Passamos por str() antes do Decimal de propósito: Decimal(19.9) vira
    19.899999999999998578914528479799628257751464843750, mas Decimal("19.9")
    é exatamente 19.9. Valores com mais de 2 casas decimais são recusados
    (ninguém paga 0,001 real) em vez de arredondados em silêncio.
    """
    try:
        d = Decimal(str(valor))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Valor monetário inválido.") from exc
    if not d.is_finite():
        raise ValueError("Valor monetário inválido.")
    centavos = d * 100
    if centavos != centavos.to_integral_value():
        raise ValueError("Use no máximo 2 casas decimais no valor.")
    return int(centavos)


def centavos_para_reais(centavos: int) -> float:
    """
    Converte centavos para reais só para EXIBIR (resposta JSON). Nunca faça
    conta com o resultado: some os centavos e converta no final.
    """
    return float((Decimal(centavos) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

"""Escolha automática das duas fotos do Stories.

A galeria vem do anúncio na ordem do site (AutoCerto): a imagem em destaque entra
primeiro e é a foto principal (frente). O restante segue a sessão de fotos da loja,
observada no estoque real em novembro de 2026 (10, 11, 12 e 14 fotos):

- volta externa (frente, 3/4, lateral, traseira);
- porta aberta / banco de trás;
- painel aberto (a foto de interior do story);
- volante, bancos, teto, painel de instrumentos.

O nome do arquivo (`1_`, `2_`) só desempata fotos no mesmo segundo. Não diz se é interior.

Galeria curta demais para essa sequência: a capa continua sendo a primeira foto e o
interior cai na foto do meio (nunca a capa). Uma foto só ocupa as duas posições.
`?photos=` (índices 0-based) substitui esta escolha.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StoryChoice:
    top: int
    interior: int
    motivo: str


def story_choice(n: int) -> StoryChoice:
    """Índices 0-based (capa, interior) para uma galeria de `n` fotos."""
    if n <= 0:
        raise ValueError("anúncio sem fotos")
    if n == 1:
        return StoryChoice(0, 0, "só uma foto: a mesma nas duas posições")
    if n >= 13:
        exteriors = 7
    elif n >= 11:
        exteriors = 6
    elif n >= 8:
        exteriors = 5
    else:
        interior = max(1, n // 2)
        return StoryChoice(0, interior, "galeria curta: foto do meio, depois da capa")
    interior = exteriors + 1  # pula a foto da porta; o próximo quadro é o painel aberto
    if interior >= n:
        interior = n - 1
    return StoryChoice(
        0, interior,
        "ordem da loja: depois da volta externa e da porta, a foto do painel aberto",
    )

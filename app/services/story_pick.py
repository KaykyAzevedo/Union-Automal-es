"""Escolha automática das duas fotos do Stories.

A capa é sempre a primeira foto (a frente). O interior é o painel, não a porta
aberta nem o close do volante.

A loja fotografa numa ordem parecida, mas o número de fotos externas muda de
carro para carro. Contar "8 a 10 fotos → índice 6" erra no Corolla Cross de 10
fotos: o 6 é a porta com os bancos de trás e o painel é o 7. Por isso a escolha
olha a imagem: o painel é o primeiro quadro (a partir do 4º) em que o topo está
bem mais claro que a parte de baixo — o para-brisa contra o assoalho escuro.
A porta ainda mostra a oficina clara; o close do volante vem depois e não é o
primeiro quadro assim.

Se a foto não abrir, vale a regra antiga pelo tamanho da galeria. Uma foto só
ocupa as duas posições. `?photos=` (índices 0-based) substitui esta escolha, e
a escolha salva no navegador do Editor também.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger("union.story")

# Medido nas galerias reais (nov/2026). Porta aberta fica abaixo; painel passa.
COCKPIT_GAP = 52.0
# A conta não muda enquanto a URL da foto for a mesma. Evita baixar a galeria de novo
# a cada story.png / fotos.json na mesma instância.
_GAP_CACHE: dict[str, float] = {}


@dataclass(frozen=True)
class StoryChoice:
    top: int
    interior: int
    motivo: str


def _by_count(n: int) -> StoryChoice:
    """Fallback quando a imagem não pôde ser lida. Mesma conta de antes."""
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
    interior = exteriors + 1
    if interior >= n:
        interior = n - 1
    return StoryChoice(
        0, interior,
        "ordem da loja pelo tamanho da galeria: depois da volta externa e da porta",
    )


def cockpit_gap(image) -> float:
    """Topo menos a parte de baixo, em luminosidade. Alto no painel, baixo na foto externa."""
    gray = image.convert("L").resize((80, 54))
    pixels = [gray.getpixel((x, y)) for y in range(gray.size[1]) for x in range(gray.size[0])]
    count = len(pixels)
    quarter = max(1, count // 4)
    top = sum(pixels[:quarter]) / quarter
    bottom_pixels = pixels[3 * quarter:]
    bottom = sum(bottom_pixels) / len(bottom_pixels)
    return top - bottom


def interior_from_gaps(gaps: list[float]) -> int | None:
    """Primeiro quadro, a partir do 4º, com cara de painel. None se nenhum passar."""
    for index, gap in enumerate(gaps):
        if index >= 3 and gap >= COCKPIT_GAP:
            return index
    return None


def story_choice(n: int, images=None) -> StoryChoice:
    """Índices 0-based (capa, interior). `images` são as fotos já abertas, na ordem do site."""
    counted = _by_count(n)
    if not images or len(images) != n or n < 4:
        return counted
    try:
        gaps = [cockpit_gap(image) for image in images]
    except Exception as exc:
        log.warning("story: leitura da galeria falhou (%s); uso o tamanho", type(exc).__name__)
        return counted
    found = interior_from_gaps(gaps)
    if found is None:
        return counted
    return StoryChoice(
        0, found,
        "painel: o para-brisa está claro e a parte de baixo do quadro está escura",
    )


def story_choice_for_urls(urls: list[str]) -> StoryChoice:
    """Abre cada foto ainda não medida e escolhe o painel. Falha de download cai no tamanho."""
    n = len(urls)
    if n < 4:
        return story_choice(n)
    from ..encarte.photos import load_photo

    try:
        for url in urls:
            if url in _GAP_CACHE:
                continue
            _GAP_CACHE[url] = cockpit_gap(load_photo(url))
    except Exception as exc:
        log.warning("story: não deu para abrir a galeria (%s); uso o tamanho", type(exc).__name__)
        return story_choice(n)
    found = interior_from_gaps([_GAP_CACHE[url] for url in urls])
    if found is None:
        return story_choice(n)
    return StoryChoice(
        0, found,
        "painel: o para-brisa está claro e a parte de baixo do quadro está escura",
    )

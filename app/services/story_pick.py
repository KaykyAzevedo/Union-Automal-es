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
ocupa as duas posições. `?photos=` (índices 0-based) substitui esta escolha.
A escolha gravada no carro (`cars.story_top` / `story_int`) também: se os dois
índices ainda cabem na galeria, ela vence a heurística. O localStorage do
Editor é só cache dessa escolha.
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
# Resultado da heurística para a mesma sequência de URLs (fotos.json repetido fica barato).
_CHOICE_CACHE: dict[tuple[str, ...], StoryChoice] = {}
MANUAL = "escolha manual"
_MAX_INDEX = 59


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
    key = tuple(urls)
    cached = _CHOICE_CACHE.get(key)
    if cached is not None:
        return cached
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
        choice = story_choice(n)
    else:
        choice = StoryChoice(
            0, found,
            "painel: o para-brisa está claro e a parte de baixo do quadro está escura",
        )
    _CHOICE_CACHE[key] = choice
    return choice


def _pair_ok(top: int, interior: int, n: int) -> bool:
    if n <= 0 or not (0 <= top < n and 0 <= interior < n):
        return False
    if n == 1:
        return (top, interior) == (0, 0)
    return top != interior


def saved_story_choice(conn, car_id: int, n: int) -> StoryChoice | None:
    """Escolha gravada no carro, se os dois índices ainda cabem na galeria atual."""
    if n <= 0:
        return None
    row = conn.execute(
        "SELECT story_top, story_int FROM cars WHERE id = ?", (car_id,)
    ).fetchone()
    if row is None or row["story_top"] is None or row["story_int"] is None:
        return None
    top, interior = int(row["story_top"]), int(row["story_int"])
    if not _pair_ok(top, interior, n):
        return None
    return StoryChoice(top, interior, MANUAL)


def resolve_story_choice(conn, car_id: int, urls: list[str]) -> StoryChoice:
    """Manual salva, se for válida. Senão a heurística (e o tamanho, se a foto não abrir)."""
    saved = saved_story_choice(conn, car_id, len(urls))
    if saved is not None:
        return saved
    return story_choice_for_urls(urls)


def gallery_length(conn, car_id: int) -> int | None:
    """Quantas fotos o anúncio tem agora. None se o carro não existe ou a página não abriu.

    Site fora do ar não deve impedir gravar: a leitura é que ignora um índice que
    não cabe mais na galeria.
    """
    from ..encarte import source as encarte_source
    from ..scraper import ScraperError
    from . import queries
    from .finance import valid_id

    if not valid_id(car_id):
        return None
    car = queries.get_car(conn, car_id)
    if car is None:
        return None
    try:
        detail = encarte_source.get_detail(car, conn)
    except ScraperError:
        log.warning("story: galeria do carro %s indisponível; a escolha entra mesmo assim", car_id)
        return None
    return len(detail.photos or [])


def _check_indices(top: int, interior: int) -> None:
    if isinstance(top, bool) or isinstance(interior, bool):
        raise ValueError("índice inválido")
    if not (0 <= top <= _MAX_INDEX and 0 <= interior <= _MAX_INDEX):
        raise ValueError("índice fora da faixa")
    if top == interior and (top, interior) != (0, 0):
        raise ValueError("as duas fotos precisam ser diferentes")


def save_story_choice(conn, car_id: int, top: int, interior: int) -> bool:
    """Grava a dupla do story. False se o carro não existe."""
    from .finance import valid_id

    _check_indices(top, interior)
    if not valid_id(car_id):
        return False
    if conn.execute("SELECT 1 FROM cars WHERE id = ?", (car_id,)).fetchone() is None:
        return False
    n = gallery_length(conn, car_id)
    if n is not None and (top >= n or interior >= n):
        raise ValueError(f"o índice não existe neste anúncio ({n} fotos)")
    conn.execute(
        "UPDATE cars SET story_top = ?, story_int = ? WHERE id = ?",
        (top, interior, car_id),
    )
    conn.commit()
    return True


def indices_from_payload(topo: int | None, interior: int | None, fotos: list[int] | None) -> tuple[int, int]:
    if fotos is not None:
        if (len(fotos) != 2 or any(isinstance(item, bool) or not isinstance(item, int) for item in fotos)):
            raise ValueError("fotos deve ter dois índices, ex.: [0, 7]")
        topo, interior = fotos
    if topo is None or interior is None or isinstance(topo, bool) or isinstance(interior, bool):
        raise ValueError("informe topo e interior")
    return int(topo), int(interior)


def clear_story_choice(conn, car_id: int) -> bool:
    from .finance import valid_id

    if not valid_id(car_id):
        return False
    if conn.execute("SELECT 1 FROM cars WHERE id = ?", (car_id,)).fetchone() is None:
        return False
    conn.execute("UPDATE cars SET story_top = NULL, story_int = NULL WHERE id = ?", (car_id,))
    conn.commit()
    return True

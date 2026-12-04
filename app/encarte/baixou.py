"""Arte BAIXOU O PREÇO: slide do feed (1080x1350) e selo do Stories (1080x1920).

Mesma linguagem visual do encarte (render.py): a capa do feed é a própria capa do
encarte (capa_base.png, foto na moldura chanfrada, marca/modelo/versão, KM, ano e o
preço novo na caixa R$), com duas peças por cima, no estilo das caixas inclinadas do molde:

- faixa vermelha "BAIXOU O PREÇO" no topo da moldura da foto;
- etiqueta escura "DE R$ X" com o preço antigo riscado, no canto de baixo da foto.

O preço novo sai em destaque (amarelo) no lugar de sempre. No Stories o layout
não muda: entra uma faixa com o selo e o preço antigo riscado entre a foto do
interior e a marca, e o preço novo fica em destaque na barra preta.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import replace

from PIL import Image, ImageDraw

from .render import (
    COVER_DEFAULT_ADJ,
    _draw,
    _fit_size,
    _gradient,
    _text_mask,
    fmt_price,
    norm_adj,
    render_cover,
    to_png,
)

SEAL_TEXT = "BAIXOU O PREÇO"
RED_TOP = (236, 22, 28)
RED_BOTTOM = (128, 0, 6)
RED_EDGE = (255, 92, 96)
DARK_TOP = (24, 28, 40)
DARK_BOTTOM = (6, 9, 16)
STRIKE = (236, 22, 28)
OLD_TEXT = (196, 198, 206)
HIGHLIGHT = (255, 206, 0)  # preço novo
WHITE = (255, 255, 255)

# ---- feed (coordenadas da capa_base 1080x1350) --------------------------------
FEED_RIBBON = (262, 206, 818, 296)        # faixa: cruza a linha vermelha do cabeçalho e o topo da moldura
FEED_RIBBON_TEXT = dict(style="price", cap=40, max_w=430, color=WHITE)
FEED_OLD_TAG = (520, 760, 986, 846)       # etiqueta do preço antigo: canto de baixo da foto, acima do KM/ANO
FEED_OLD_LABEL = dict(style="value", cap=24, color=OLD_TEXT)
FEED_OLD_PRICE = dict(style="price", cap=40, color=OLD_TEXT)
SLANT = 0.32                              # inclinação das caixas (as do molde são itálicas)

# ---- Stories (1080x1920) ------------------------------------------------------
STORY_BAND_Y = (1404, 1484)               # entre o interior (que some em degradê) e a marca
STORY_SEAL_X = (60, 556)
STORY_OLD_X = (548, 1020)
STORY_SEAL_TEXT = dict(style="price", cap=34, max_w=320, color=WHITE)
STORY_OLD_LABEL = dict(style="value", cap=22, color=OLD_TEXT)
STORY_OLD_PRICE = dict(style="price", cap=36, color=OLD_TEXT)


def shows_drop(old_price_cents: int | None, new_price_cents: int | None) -> bool:
    """Selo só quando os dois preços existem e o novo é menor."""
    return old_price_cents is not None and new_price_cents is not None and new_price_cents < old_price_cents


def _slanted_mask(w: int, h: int, slant: float, ss: int = 4) -> Image.Image:
    """Paralelogramo inclinado para a direita (como as caixas do molde), antialias 4x."""
    off = round(h * slant)
    big = Image.new("L", (w * ss, h * ss), 0)
    W, H, O = w * ss, h * ss, off * ss
    ImageDraw.Draw(big).polygon([(O, 0), (W, 0), (W - O, H), (0, H)], fill=255)
    return big.resize((w, h), Image.Resampling.LANCZOS)


def _panel(img: Image.Image, box: tuple[int, int, int, int], top, bottom, edge=None, edge_w: int = 3,
           shadow: bool = True) -> None:
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if shadow:
        sh = _slanted_mask(w, h, SLANT).point(lambda v: v * 150 // 255)
        img.paste(Image.new("RGB", (w, h), (0, 0, 0)), (x0 + 6, y0 + 7), sh)
    if edge is not None:
        img.paste(Image.new("RGB", (w, h), edge), (x0, y0), _slanted_mask(w, h, SLANT))
        inner = _slanted_mask(w - 2 * edge_w, h - 2 * edge_w, SLANT)
        img.paste(_gradient((w - 2 * edge_w, h - 2 * edge_w), top, bottom), (x0 + edge_w, y0 + edge_w), inner)
    else:
        img.paste(_gradient((w, h), top, bottom), (x0, y0), _slanted_mask(w, h, SLANT))


def _ink_width(text: str, style: str, size: int) -> int:
    box = _text_mask(text, style, size)[0].getbbox()
    return 0 if not box else box[2] - box[0]


def _arrow(img: Image.Image, cx: int, cy: int, size: int, color) -> None:
    """Seta para baixo (▼) desenhada, sem depender do glifo da fonte."""
    half = size // 2
    ImageDraw.Draw(img).polygon([(cx - half, cy - half * 0.8), (cx + half, cy - half * 0.8), (cx, cy + half * 0.9)],
                                fill=color)


def _seal(img: Image.Image, box: tuple[int, int, int, int], text_spec: dict) -> None:
    """Faixa vermelha com ▼ BAIXOU O PREÇO ▼, centralizada na caixa."""
    x0, y0, x1, y1 = box
    _panel(img, box, RED_TOP, RED_BOTTOM, edge=RED_EDGE, edge_w=3)
    cap = text_spec["cap"]
    size = _fit_size(SEAL_TEXT, text_spec["style"], cap, text_spec["max_w"])
    ink_w = _ink_width(SEAL_TEXT, text_spec["style"], size)
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    arrow = round(cap * 0.8)
    gap = round(cap * 0.45)
    _draw(img, SEAL_TEXT, style=text_spec["style"], cap=cap, top=cy - cap // 2, color=text_spec["color"],
          center_x=cx, size=size)
    _arrow(img, cx - ink_w // 2 - gap - arrow // 2, cy, arrow, HIGHLIGHT)
    _arrow(img, cx + ink_w // 2 + gap + arrow // 2, cy, arrow, HIGHLIGHT)


def _old_price(img: Image.Image, box: tuple[int, int, int, int], old_cents: int, label: dict, price: dict) -> None:
    """Etiqueta escura: "DE" + "R$ 319.900" riscado em vermelho."""
    x0, y0, x1, y1 = box
    _panel(img, box, DARK_TOP, DARK_BOTTOM, edge=(150, 10, 16), edge_w=3)
    text = f"R$ {fmt_price(old_cents)}"
    cy = (y0 + y1) // 2
    pad = round((y1 - y0) * SLANT) + 10
    room = (x1 - x0) - 2 * pad
    lsize = _fit_size("DE", label["style"], label["cap"], None)
    lw = _ink_width("DE", label["style"], lsize)
    gap = 16
    psize = _fit_size(text, price["style"], price["cap"], room - lw - gap)
    pw = _ink_width(text, price["style"], psize)
    left = round((x0 + x1) / 2 - (lw + gap + pw) / 2)
    _draw(img, "DE", style=label["style"], cap=label["cap"], top=cy - label["cap"] // 2, color=label["color"],
          left=left, size=lsize)
    px = left + lw + gap
    _draw(img, text, style=price["style"], cap=price["cap"], top=cy - price["cap"] // 2, color=price["color"],
          left=px, size=psize)
    thick = max(4, price["cap"] // 8)
    draw = ImageDraw.Draw(img)
    # risco levemente inclinado, como caneta
    draw.line((px - 8, cy + thick // 2 + 3, px + pw + 8, cy - thick // 2 - 3), fill=STRIKE, width=thick)


def render_baixou(detail, photo: Image.Image, old_price_cents: int, new_price_cents: int, adj=None) -> Image.Image:
    """Slide 1080x1350: capa do encarte com o preço NOVO em destaque, faixa BAIXOU O PREÇO e
    o preço antigo riscado."""
    detail = replace(detail, price_cents=new_price_cents)
    img = render_cover(detail, photo, adj, price_color=HIGHLIGHT)
    _seal(img, FEED_RIBBON, FEED_RIBBON_TEXT)
    _old_price(img, FEED_OLD_TAG, old_price_cents, FEED_OLD_LABEL, FEED_OLD_PRICE)
    return img


def draw_story_seal(img: Image.Image, old_price_cents: int) -> None:
    y0, y1 = STORY_BAND_Y
    _seal(img, (STORY_SEAL_X[0], y0, STORY_SEAL_X[1], y1), STORY_SEAL_TEXT)
    _old_price(img, (STORY_OLD_X[0], y0, STORY_OLD_X[1], y1), old_price_cents, STORY_OLD_LABEL, STORY_OLD_PRICE)


_CACHE: "OrderedDict[tuple, bytes]" = OrderedDict()
_CACHE_MAX = 12
_cache_lock = threading.Lock()


def baixou_png(detail, url: str, old_price_cents: int, new_price_cents: int, adj=None) -> bytes:
    """PNG do slide BAIXOU, com cache LRU (chave: foto, textos e os dois preços)."""
    from .photos import load_photo

    adj = norm_adj(adj, COVER_DEFAULT_ADJ)
    key = (url, detail.brand, detail.model, detail.version, detail.year_fab, detail.year_model, detail.km,
           bool(getattr(detail, "armored", False)), old_price_cents, new_price_cents, adj)
    with _cache_lock:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    data = to_png(render_baixou(detail, load_photo(url), old_price_cents, new_price_cents, adj))
    with _cache_lock:
        _CACHE[key] = data
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return data

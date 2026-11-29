"""Painel do Stories: a diferença topo/baixo, não só o tamanho da galeria."""
from __future__ import annotations

from PIL import Image

from app.services.story_pick import cockpit_gap, interior_from_gaps, story_choice

# Diferença topo−baixo medida nas galerias reais da loja em 29/11/2026.
# O primeiro valor >= 52, a partir do 4º quadro, é o painel (conferido na foto).
LIVE = {
    "corolla-cross-10 5223809": ([ -5.3, 8.2, -5.8, 6.2, 22.3, 11.0, -13.6, 86.9, 62.9, 2.6], 7),
    "corolla-cross-11 5819816": ([-45.9, -0.1, -23.8, -21.9, -17.8, -10.6, -13.9, 109.2, 90.4, -1.9, 31.5], 7),
    "corolla-cross-12 5787421": ([33.2, 16.8, 20.9, 30.6, 28.3, 18.8, -5.2, 75.3, 70.8, 14.0, 34.3, 2.4], 7),
    "corolla-sedan-10 5772934": ([-8.9, -0.4, -6.4, -34.6, 3.2, -1.2, 95.2, 78.1, 5.2, 39.1], 6),
    "a5-12 5744272": ([10.8, 32.4, 28.8, 16.9, 22.5, 18.7, -2.9, 54.3, 75.2, 19.6, -30.0, -24.7], 7),
    "compass-11 5833339": ([1.4, -1.5, -1.6, -1.0, -4.4, 18.8, 16.8, 56.3, 107.4, 41.3, -4.5], 7),
    "compass-12 5819838": ([-13.6, 7.7, -19.5, -11.8, -18.1, -19.8, -6.5, 94.0, 90.9, 45.2, 59.9, -14.5], 7),
    "compass-11b 5462415": ([19.3, 23.9, 11.8, 14.6, 2.8, 9.3, 42.9, 106.2, 118.1, 46.2, 9.2], 7),
    "tracker-11 5575766": ([8.8, 15.2, 14.4, 0.7, 30.0, 11.9, 40.8, 54.6, 119.7, 59.7, 8.0], 7),
    "bmw-320-12 5555997": ([16.0, 12.2, -2.2, 8.0, 12.7, 8.7, -10.5, 65.3, 64.0, 28.3, 8.8, -17.1], 7),
    "rav4-14 4173772": ([-17.7, -38.1, -19.2, -24.2, 14.2, -37.7, -43.6, 0.8, 49.9, 144.1, 114.9, 38.3, 68.0, 19.5], 9),
}


def _frame(top: int, bottom: int) -> Image.Image:
    image = Image.new("RGB", (80, 54), (top, top, top))
    for y in range(40, 54):
        for x in range(80):
            image.putpixel((x, y), (bottom, bottom, bottom))
    return image


def test_live_galleries_pick_the_dashboard_not_the_door():
    for name, (gaps, interior) in LIVE.items():
        assert interior_from_gaps(gaps) == interior, name
        # a conta pelo tamanho erra no Corolla Cross de 10 fotos (porta no 6, painel no 7)
        if name.startswith("corolla-cross-10"):
            assert story_choice(len(gaps)).interior == 6
            assert interior == 7


def test_image_gap_overrides_the_count_on_a_ten_photo_gallery():
    images = [_frame(120, 110) for _ in range(10)]
    images[6] = _frame(140, 130)   # porta: ainda clara embaixo
    images[7] = _frame(210, 30)    # painel
    images[8] = _frame(180, 40)    # volante, vem depois
    choice = story_choice(10, images)
    assert (choice.top, choice.interior) == (0, 7)
    assert cockpit_gap(images[7]) >= 52
    assert cockpit_gap(images[6]) < 52


def test_explicit_count_fallback_when_no_cockpit():
    images = [_frame(100, 90) for _ in range(11)]
    assert story_choice(11, images).interior == story_choice(11).interior == 7
    assert story_choice(1).interior == 0

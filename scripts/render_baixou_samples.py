"""Amostras locais das artes novas (sem rede, sem banco, sem Instagram).

    python scripts/render_baixou_samples.py [saida] [pasta-com-stories-png]

Gera 3 slides BAIXOU O PREÇO (feed 1080x1350) e 2 stories (um com selo BAIXOU, um normal).
Fotos: recortadas de stories PNG já gerados (padrão: /workspace/union-estoque-semanal/2026-11-30);
sem eles, usa um fundo liso. Dados realistas (alertas de preço caiu de 04/12/2026).
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from app.encarte.baixou import render_baixou  # noqa: E402
from app.encarte.render import render_story  # noqa: E402
from app.encarte.source import TRACKER_SAMPLE  # noqa: E402

CARS = [
    # (trecho do arquivo de story, marca, modelo, versão, ano fab, ano mod, km, de, por)
    ("jaguar-f-pace", "JAGUAR", "F-PACE", "3.0 P340 MHEV R-DYNAMIC SE AWD AUTOMÁTICO", 2022, 2023, 38000,
     31_990_000, 27_990_000),
    ("audi-q3", "AUDI", "Q3", "2.0 40 TFSI SPORTBACK PERFORMANCE BLACK QUATTRO", 2024, 2024, 21000,
     31_990_000, 29_990_000),
    ("toyota-corolla-cross", "TOYOTA", "COROLLA CROSS", "2.0 VVT-IE FLEX XRE DIRECT SHIFT", 2025, 2026, 9000,
     24_990_000, 22_990_000),
]


def photos(folder: Path, key: str) -> tuple[Image.Image, Image.Image]:
    found = sorted(folder.glob(f"*{key}*.png")) if folder.is_dir() else []
    if not found:
        plain = Image.new("RGB", (1440, 1080), (70, 72, 80))
        return plain, plain
    art = Image.open(found[0]).convert("RGB")  # story 1080x1920: foto de cima e interior
    return art.crop((0, 190, 1080, 860)), art.crop((0, 880, 1080, 1450))


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "/workspace/union-api-test/pr-baixou")
    src = Path(sys.argv[2] if len(sys.argv) > 2 else "/workspace/union-estoque-semanal/2026-11-30")
    out.mkdir(parents=True, exist_ok=True)
    details = []
    for n, (key, brand, model, version, fab, mod, km, old, new) in enumerate(CARS, start=1):
        detail = replace(TRACKER_SAMPLE, brand=brand, model=model, version=version, year_fab=fab, year_model=mod,
                         km=km, price_cents=new, photos=[])
        top, interior = photos(src, key)
        details.append((detail, top, interior, old))
        path = out / f"feed-baixou-{n:02d}-{key}.jpg"
        render_baixou(detail, top, old, new).save(path, quality=90)
        print(path)
    detail, top, interior, old = details[0]
    for name, previous in (("story-baixou", old), ("story-normal", None)):
        path = out / f"{name}-{CARS[0][0]}.jpg"
        render_story(detail, top, interior, old_price_cents=previous).save(path, quality=90)
        print(path)


if __name__ == "__main__":
    main()

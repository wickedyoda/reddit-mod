#!/usr/bin/env python3
"""Render the r/glinet mod console logo + favicon.

Outputs (transparent PNG, supersampled then downscaled with LANCZOS):
  static/logo.png      512x512  — badge for the login page and header
  static/logo-180.png  180x180  — apple-touch-icon
  static/favicon.png    64x64   — simplified mark for the browser tab
  static/favicon.ico            — 16/32/48/64 multi-size icon

Small sizes use a simplified mark (no ring, larger glyphs, thicker antenna) so the
"r/" still reads at 16-32 px.

Run:  python3 scripts/make_logo.py
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "static"
SS = 4  # supersample factor

BG_TOP = (18, 22, 27)
BG_BOT = (32, 40, 50)
GREEN = (63, 185, 80)
GREEN_LIGHT = (86, 211, 100)
WHITE = (238, 243, 248)
ORANGE = (255, 69, 0)

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]


def font(size: int) -> ImageFont.FreeTypeFont:
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    raise SystemExit("no bold sans font found")


def vertical_gradient(size: int, top, bottom) -> Image.Image:
    img = Image.new("RGB", (1, size))
    px = img.load()
    for y in range(size):
        t = y / max(1, size - 1)
        px[0, y] = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
    return img.resize((size, size))


def render(size: int, variant: str = "full") -> Image.Image:
    """variant: full (ring + antenna) | simple (no ring, chunkier) | tiny (no antenna)."""
    simple = variant in ("simple", "tiny")
    tiny = variant == "tiny"
    n = size * SS
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))

    # badge silhouette (rounded square) filled with the gradient
    radius = int(n * (0.26 if simple else 0.22))
    mask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, n - 1, n - 1], radius=radius, fill=255)
    grad = vertical_gradient(n, BG_TOP, BG_BOT).convert("RGBA")
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    if not simple:
        inset = int(n * 0.05)
        d.rounded_rectangle(
            [inset, inset, n - 1 - inset, n - 1 - inset],
            radius=int(radius * 0.86),
            outline=GREEN,
            width=max(2, int(n * 0.022)),
        )

    # "r/" mark — white r, light-green slash
    f = font(int(n * (0.86 if tiny else 0.78 if simple else 0.60)))
    r_box = d.textbbox((0, 0), "r", font=f)
    s_box = d.textbbox((0, 0), "/", font=f)
    r_w = r_box[2] - r_box[0]
    s_w = s_box[2] - s_box[0]
    gap = int(n * (0.07 if tiny else 0.005))
    slash_w = int(n * 0.24) if tiny else s_w
    total_w = r_w + gap + slash_w

    dot_r = int(n * (0.085 if simple else 0.052))
    stem_w = max(2, int(n * (0.048 if simple else 0.022)))
    stem_gap = int(n * 0.012)
    stem_h = int(n * (0.10 if simple else 0.085))
    glyph_h = max(r_box[3] - r_box[1], s_box[3] - s_box[1])
    antenna_h = 0 if tiny else (stem_h + 2 * dot_r + stem_gap)
    block_h = antenna_h + glyph_h

    # centre the whole block (antenna + glyphs) vertically, optically a touch high
    block_top = int((n - block_h) / 2) - int(n * 0.01)
    dot_cy = block_top + dot_r
    glyph_top = block_top + antenna_h

    x0 = (n - total_w) // 2 - r_box[0]
    y_r = glyph_top - r_box[1]
    y_s = glyph_top - s_box[1]
    d.text((x0, y_r), "r", font=f, fill=WHITE)
    if tiny:
        # a drawn slash survives 16 px far better than the glyph
        sx0 = x0 + r_box[0] + r_w + gap
        d.line(
            [(sx0 + slash_w, glyph_top + int(n * 0.06)), (sx0, glyph_top + int(n * 0.94))],
            fill=GREEN_LIGHT,
            width=max(2, int(n * 0.13)),
        )
    else:
        d.text((x0 + r_w + gap - s_box[0], y_s), "/", font=f, fill=GREEN_LIGHT)

    # reddit antenna: centred over the r's own stem (measured from the glyph ink) + dot on top
    if not tiny:
        probe = Image.new("L", (r_w + 2, r_box[3] - r_box[1] + 2), 0)
        ImageDraw.Draw(probe).text((1 - r_box[0], 1 - r_box[1]), "r", font=f, fill=255)
        px = probe.load()
        h = probe.size[1]
        col = [sum(1 for y in range(h // 2, h) if px[x, y] > 128) for x in range(probe.size[0])]
        stem_x = max(range(len(col)), key=lambda i: col[i])
        cx = x0 + r_box[0] + stem_x
        d.line([(cx, glyph_top + int(n * 0.01)), (cx, dot_cy + dot_r)], fill=ORANGE, width=stem_w)
        d.ellipse([cx - dot_r, dot_cy - dot_r, cx + dot_r, dot_cy + dot_r], fill=ORANGE)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    big = render(512)
    big.save(OUT / "logo.png", optimize=True)
    big.resize((180, 180), Image.LANCZOS).save(OUT / "logo-180.png", optimize=True)
    render(64, "simple").save(OUT / "favicon.png", optimize=True)
    # .ico: 48/64 with the antenna, 16/32 as the tiny mark (no antenna — it turns to a speck)
    render(64, "simple").save(
        OUT / "favicon.ico",
        format="ICO",
        sizes=[(64, 64), (48, 48), (32, 32), (16, 16)],
        append_images=[render(48, "simple"), render(32, "tiny"), render(16, "tiny")],
    )
    for name in ("logo.png", "logo-180.png", "favicon.png", "favicon.ico"):
        p = OUT / name
        print(f"{p.relative_to(ROOT)}  {p.stat().st_size} bytes")


if __name__ == "__main__":
    main()

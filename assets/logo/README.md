# Logo assets — what to drop in here

This folder holds the **source / brand** artwork for the r/glinet mod console (app icon,
site logo, favicon, social card). The runtime files the console serves live in
[`static/`](../../static) and are produced from these with
[`scripts/make_logo.py`](../../scripts/make_logo.py) — drop the artwork here and it gets
processed into `static/` and wired into the image.

## Required files

| File | Size | Format | Notes |
|---|---|---|---|
| `mark.svg` | — (vector) | SVG | **The master.** Square icon/mark, no wordmark. Transparent background, no filters/raster images inside, paths or outline text only. |
| `logo-horizontal-dark.svg` | 3:1 or wider | SVG | Mark + wordmark, light text — for dark UI (the console header, login page). |
| `logo-horizontal-light.svg` | 3:1 or wider | SVG | Same lockup, dark text — for light backgrounds (README, docs, print). |
| `mark-1024.png` | 1024×1024 | PNG, 32-bit RGBA, transparent | Source bitmap for all the raster sizes. |
| `logo-horizontal-dark.png` | 1600×500 (or 1200×400) | PNG, 32-bit RGBA, transparent | Raster fallback for the dark lockup. |
| `logo-horizontal-light.png` | 1600×500 (or 1200×400) | PNG, 32-bit RGBA, transparent | Raster fallback for the light lockup. |
| `mark-maskable-512.png` | 512×512 | PNG, opaque (no alpha) | PWA "maskable" icon — the mark inside the central **80 % safe zone**, full-bleed brand background. |
| `mark-maskable-192.png` | 192×192 | PNG, opaque | Same as above, small size. |
| `monochrome-white.svg` | — | SVG | Single-colour white mark (one path, `fill` set on the path) for stamps/watermarks. |
| `monochrome-black.svg` | — | SVG | Single-colour black mark. |
| `og-1200x630.png` | 1200×630 | PNG or JPG | Open Graph / social card: mark (+ wordmark) centred on the brand background, readable as a thumbnail. |
| `avatar-400x400.png` | 400×400 | PNG | Round-crop-safe avatar (Reddit profile/sidebar). |
| `favicon.ico` | 16, 32, 48 multi-size | ICO | Optional — if you give a 32×32 or 48×48 PNG instead I will generate the `.ico`. |
| `favicon-32.png` | 32×32 | PNG, transparent | Browser tab icon. |
| `favicon-16.png` | 16×16 | PNG, transparent | Optional; simplified mark reads better than a scaled one. |

### Sizes generated from `mark-1024.png` / `mark.svg` (no need to send these)

`1024, 512, 256, 192, 180 (apple-touch), 152, 144, 120, 96, 72, 64, 48, 32, 16` PNG + `.ico` —
I render these in `scripts/make_logo.py` with a simplified variant for 16/32 px (no antenna,
drawn slash) so it stays legible.

## Also useful (any format, in this folder)

- `brand.md` or a note: exact **hex codes**, font family/weights used, and clear-space rule
  (usually the height of the mark's inner glyph).
- Editable source if you have one — `.ai`, `.psd`, `.fig`, `.kra`, `.afdesign`, `.xcf`.

## Notes / rules

- **Transparent background** for everything except `mark-maskable-*` and `og-1200x630.png`.
- **SVG:** no embedded bitmaps, no `<filter>`/`<style>` blocks (outlined paths or a plain
  `<text>` with a web-safe font is fine); keep the `viewBox` tight to the art.
- **PNG:** RGBA, sRGB. Don't upscale a small bitmap — send the biggest you have.
- Square art must stay legible at 32 px: plenty of padding (≈10 % margin) and bold shapes.
- The Reddit mark itself is a trademark — the console's own mark should be clearly ours
  (e.g. `r/` or a shield/terminal glyph), not Reddit's Snoo.

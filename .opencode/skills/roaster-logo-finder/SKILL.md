---
name: roaster-logo-finder
description: Find, download, and normalize roaster logo.png / logo_sticker.png assets for Kissaten. Use when the user says "find the logo for <roaster>", "add a logo/sticker", or asks which roasters are missing logos.
license: Proprietary
compatibility: Python 3.10+, uv, Pillow, network access, optional CDP browser on port 9222
allowed-tools: Bash(curl:*) Bash(python:*) Read Write Edit Grep Glob
---

# Roaster Logo Finder

Workflow + patterns distilled from processing 30+ roaster logos.

## Files & conventions

- Source logo: `data/roasters/<directory_name>/logo.png`
- Sticker (white contour die-cut): `data/roasters/<directory_name>/logo_sticker.png`
- `logo_sticker.png` is the primary display asset (RoasterCard, sticker wall, bean tiles); `logo.png` is the fallback + source.
- `directory_name` comes from the scraper registry: `ScraperInfo.directory_name` (e.g. `bean's_beans`, `coffea_cafés_especiales`).
- NEVER overwrite existing assets without checking first. Audit all three names (`logo.png`, `logo_sticker.png`, `logo.webp`) — a roaster with a sticker but no logo.png does NOT need re-hunting; just add the missing source.

## Worklist query (registry-aware)

```python
import os
from kissaten.scrapers import get_registry  # imports all scraper modules, populates registry
reg = get_registry()
missing = [s for s in reg.list_scrapers()
           if not any(os.path.exists(f"data/roasters/{s.directory_name}/{f}")
                      for f in ("logo.png", "logo_sticker.png", "logo.webp"))]
```

Do NOT scan for `logo.png` alone — that overstates the backlog ~40%.

## Candidate selection priority

1. `header img`, `h1 img`, `[class*=logo] img`, `a[href='/'] img` — covers ~70%
2. WordPress standard: `img.custom-logo`
3. `link[rel=apple-touch-icon]` (180×180 clean brand mark)
4. `meta[property=og:image]`
5. Text-only wordmark headers → render in browser (see below)

Token-efficient scan (do this before any CDP/LLM work):

```bash
curl -sL -A "Mozilla/5.0" "$URL" | grep -oE '(og:image" content="[^"]*"|apple-touch-icon[^>]*|(data-src|src)="[^"]*(logo|brand|mark)[^"]*")' | sort -u | head
```

If HTML-driven (Shopify/WP/Weebly), this alone usually finds the logo. Use CDP
(`http://localhost:9222`) only for JS-rendered headers or text wordmarks.

Return at most ~5 ranked candidates as `[{src, w, h}]` — never dump every `<img>`
(one site returned 100+ URLs). Rank by filename matching `/logo|brand|mark/i`,
alpha channel presence, then width.

## Full-res URL tricks (per platform)

Strip resize params to get the original upload:

- **Shopify** `/cdn/shop/files/x.png?width=&height=&v=&crop=` → remove query entirely
- **Squarespace** `images.squarespace-cdn.com/content/v1/...?format=1500w` → remove `?format=`
- **Wix** `static.wixstatic.com/media/<id>~mv2.png/v1/fill/...` → keep only `/media/<id>~mv2.png`
- **Weebly** `*.cdn6.editmysite.com/uploads/...?width=&optimize=` → remove query
- **WordPress** remove size infix (`-300x300`, `-1024x683`); `cropped-foo-32x32.png` → try the uncropped original path

## Browser render (text-only wordmark headers)

When the "logo" is live text (no image anywhere), render it with the site's own fonts:

1. Read computed styles of the wordmark element: `getComputedStyle()` → fontFamily, fontWeight, fontSize, letterSpacing, color, textTransform.
2. Inject a fixed-position div with that text + styles (black on white), hide `body` with
   `visibility:hidden` but **re-set `visibility:visible` on the div itself** (it inherits — forgetting this yields a blank capture).
3. Screenshot via CDP `Page.captureScreenshot` with `clip` in **document coordinates**
   (`rect.left + scrollX`, `rect.top + scrollY` — fixed elements need the scroll offset added).
4. Threshold dark pixels → transparent PNG.

Known-good examples: Brandywine (Poppins 700), Ceto (Crimson Text + Montserrat).

## Post-processing checklist

1. `file` the download FIRST — extensions lie (caught PNG→JPEG and PNG→WebP repeatedly).
   Convert with Pillow: `Image.open(x).convert("RGBA").save(x, "PNG")`.
2. Crop oversized canvases: `im.crop(im.getbbox())` (Aero, Arrowroot, Cofmos had huge empty margins).
3. Background knockout (only when asked): flood-fill from the edges matching the corner color,
   so white/orange INSIDE glyphs is preserved (Bean Smitten lesson). Simple global threshold
   hollows out letters.
4. Verify color by compositing on white AND dark before previewing — white-on-transparent art
   is invisible on white, black-on-transparent is invisible in most previewers (renders black-on-black).

## Sticker generation

User-driven via kissaten.app/stickers (Sticker Studio). Assistant exports the rendered canvas:

```python
# via CDP Runtime.evaluate: document.querySelector("canvas").toDataURL("image/png")
import json, base64
raw = json.load(open("/tmp/sticker.json"))          # helper prints JSON-encoded string
png = base64.b64decode(raw.split(",", 1)[1])
open("data/roasters/<dir>/logo_sticker.png", "wb").write(png)
```

- DOM file upload does NOT work with this Svelte dropzone (`DOM.setFileInputFiles`
  sets files but the EDT render hangs) — the user drags files manually.
- White artwork needs INVERT ARTWORK toggled in the studio.
- Pace: one roaster at a time — find + download logo, hand off to user, wait for
  "ready", then export the canvas. Don't pipeline ahead unless asked.

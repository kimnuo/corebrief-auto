#!/usr/bin/env python3
"""Render crisp 1080x1080 CoreBrief editorial news cards (KR dark navy & Global light).

Works locally (macOS/Windows/Linux) and on GitHub Actions `ubuntu-latest`
(after `apt-get install -y fonts-noto-cjk`) by auto-detecting an installed
Noto Sans CJK KR (or AppleSDGothicNeo / Malgun Gothic) font.

Usage:
    python3 render_card.py config.json output.png
"""
from __future__ import annotations

import glob
import json
import os
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Font resolution (Noto Sans CJK KR first, then OS fallbacks)
# ---------------------------------------------------------------------------
_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_RESOLVED: dict[str, tuple[str, int]] = {}


def _known_paths(mono: bool) -> list[str]:
    env = os.environ.get("COREBRIEF_MONO_FONT_PATH" if mono else "COREBRIEF_FONT_PATH")
    paths: list[str] = [env] if env else []
    if mono:
        paths += [
            "/usr/share/fonts/pickle-hwp/NotoSansMonoCJKkr-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansMonoCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansMonoCJKkr-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSansMonoCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansMonoCJKkr-Regular.ttf",
            "C:/Windows/Fonts/consola.ttf",
            "/System/Library/Fonts/Menlo.ttc",
        ]
    else:
        paths += [
            "/usr/share/fonts/pickle-hwp/NotoSansCJKkr-Regular.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJKkr-Regular.otf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-KR-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansKR-Regular.otf",
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
            "/Library/Fonts/AppleSDGothicNeo.ttc",
            "C:/Windows/Fonts/malgun.ttf",
            "C:/Windows/Fonts/malgunbd.ttf",
        ]
    return paths


def _glob_fonts(mono: bool) -> list[str]:
    found: list[str] = []
    for pattern in ("/usr/share/fonts/**/*.ttc", "/usr/share/fonts/**/*.otf", "/usr/share/fonts/**/*.ttf"):
        found.extend(glob.glob(pattern, recursive=True))
    files = sorted(set(found))

    def rank(p: str) -> tuple[int, str]:
        name = os.path.basename(p).lower()
        score = 100
        if "notosans" in name or "sourcehansans" in name or "nanumgothic" in name:
            score -= 20
        if "cjk" in name or "-kr" in name or "kr" in name or "korean" in name:
            score -= 10
        if "serif" in name:
            score += 20
        if "bold" in name or "italic" in name:
            score += 5
        if mono:
            if "mono" in name:
                score -= 15
            else:
                score += 30
        else:
            if "mono" in name:
                score += 15
        return (score, name)

    files.sort(key=rank)
    return files


def _pick_ttc_index(path: str, mono: bool) -> int:
    """For a .ttc collection, pick the Korean (KR) face index when possible."""
    if not path.lower().endswith(".ttc"):
        return 0
    best = 0
    for idx in range(16):
        try:
            f = ImageFont.truetype(path, 16, index=idx)
        except Exception:
            break
        fam = " ".join(f.getname()).lower()
        if "kr" in fam or "korean" in fam:
            if mono and "mono" not in fam:
                continue
            best = idx
            break
        if best == 0 and "cjk" in fam:
            best = idx
    return best


def _resolve_font(mono: bool) -> tuple[str, int]:
    key = "mono" if mono else "sans"
    if key in _RESOLVED:
        return _RESOLVED[key]
    for path in _known_paths(mono) + _glob_fonts(mono):
        if path and os.path.isfile(path):
            idx = _pick_ttc_index(path, mono)
            _RESOLVED[key] = (path, idx)
            return _RESOLVED[key]
    # last resort: let Pillow try a default font (will raise with a clear message)
    raise RuntimeError(
        "No Korean-capable font found. Install fonts-noto-cjk (Linux) or set "
        "COREBRIEF_FONT_PATH to a Noto Sans CJK KR / AppleSDGothicNeo / Malgun Gothic file."
    )


def get_font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    key = (kind, size)
    if key not in _FONT_CACHE:
        path, idx = _resolve_font(kind == "mono")
        _FONT_CACHE[key] = ImageFont.truetype(path, size, index=idx)
    return _FONT_CACHE[key]


font_info = lambda: _resolve_font(False)  # noqa: E731  (kept for debugging hook)


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def wrap_text(draw, text, font, max_width, stroke_width=0):
    words = text.split(" ")
    lines = []
    cur = ""
    for w in words:
        cand = w if not cur else f"{cur} {w}"
        bbox = draw.textbbox((0, 0), cand, font=font, stroke_width=stroke_width)
        if bbox[2] - bbox[0] <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            if draw.textbbox((0, 0), w, font=font, stroke_width=stroke_width)[2] > max_width:
                tmp = ""
                for ch in w:
                    c2 = tmp + ch
                    if draw.textbbox((0, 0), c2, font=font, stroke_width=stroke_width)[2] <= max_width:
                        tmp = c2
                    else:
                        if tmp:
                            lines.append(tmp)
                        tmp = ch
                cur = tmp
            else:
                cur = w
    if cur:
        lines.append(cur)
    return lines


def _ellipsize_line(draw, line, font, max_width, stroke_width=1):
    if draw.textbbox((0, 0), line + "…", font=font, stroke_width=stroke_width)[2] <= max_width:
        return line + "…"
    s = line
    while s and draw.textbbox((0, 0), s + "…", font=font, stroke_width=stroke_width)[2] > max_width:
        s = s[:-1]
    return s.rstrip() + "…"


def _fit_headline(draw, text, max_width, sizes=(56, 52, 48, 44, 40), max_lines=3):
    font = None
    lines = []
    for size in sizes:
        font = get_font("sans", size)
        lines = wrap_text(draw, text, font, max_width, stroke_width=1)
        if len(lines) <= max_lines:
            return font, lines
    # too long even at the smallest size: clamp to max_lines with an ellipsis
    font = get_font("sans", sizes[-1])
    lines = lines[:max_lines]
    lines[-1] = _ellipsize_line(draw, lines[-1], font, max_width)
    return font, lines


def _fit_bullets(draw, facts, max_width, avail_height, sizes=(30, 28, 26, 24, 23, 22, 21, 20)):
    """Pick the largest bullet font size that fits all facts inside the panel."""
    n = len(facts)
    inter = 28          # gap (20) + space around divider (8-ish)
    top_pad = 36
    bottom_pad = 8
    for size in sizes:
        font = get_font("sans", size)
        line_h = size + 13
        wraps = [wrap_text(draw, f, font, max_width) for f in facts]
        if any(len(w) > 4 for w in wraps):
            continue
        total = top_pad + bottom_pad + sum(len(w) * line_h for w in wraps) + inter * (n - 1)
        if total <= avail_height:
            return font, wraps, size, line_h

    # smallest size with clamped line counts
    size = sizes[-1]
    font = get_font("sans", size)
    line_h = size + 13
    wraps = [wrap_text(draw, f, font, max_width) for f in facts]
    budget = avail_height - top_pad - bottom_pad - inter * (n - 1)
    allowed = max(n, budget // line_h)
    # give every bullet at least 1 line, then distribute extras round-robin up to 4 lines
    counts = [1] * n
    remaining = allowed - n
    while remaining > 0:
        progressed = False
        for i in range(n):
            if remaining > 0 and counts[i] < min(4, len(wraps[i])):
                counts[i] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    clamped = []
    for lines, allowed_lines in zip(wraps, counts):
        if len(lines) > allowed_lines:
            lines = lines[:allowed_lines]
            lines[-1] = _ellipsize_line(draw, lines[-1], font, max_width, stroke_width=0)
        clamped.append(lines)
    return font, clamped, size, line_h


# ---------------------------------------------------------------------------
# Card renderer
# ---------------------------------------------------------------------------
def render_card(cfg, out_path):
    W, H = 1080, 1080
    theme = cfg.get("theme", "kr")

    if theme == "kr":
        bg = (15, 23, 42)          # #0F172A deep navy
        card_bg = (24, 35, 58)     # subtle elevated panel
        fg = (248, 250, 252)       # off-white
        muted = (148, 163, 184)    # slate-400
        accent = (255, 89, 73)     # coral red (matches logo dot)
        badge_bg = (255, 89, 73)
        badge_fg = (255, 255, 255)
        divider = (51, 65, 85)
        footer_bg = (11, 17, 32)
        cta_color = (96, 165, 250)
    else:
        bg = (248, 250, 252)       # #F8FAFC crisp off-white
        card_bg = (255, 255, 255)
        fg = (15, 23, 42)          # deep navy
        muted = (71, 85, 105)      # slate-600
        accent = (29, 78, 216)     # royal blue (matches logo dot)
        badge_bg = (29, 78, 216)
        badge_fg = (255, 255, 255)
        divider = (203, 213, 225)
        footer_bg = (239, 243, 249)
        cta_color = (29, 78, 216)

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    # Top accent bar
    draw.rectangle([0, 0, W, 10], fill=accent)

    pad = 72

    # Header: logo + brand + date
    logo_path = Path(cfg["logo"])
    if not logo_path.is_absolute():
        logo_path = BASE_DIR / logo_path
    if logo_path.exists():
        logo = Image.open(logo_path).convert("RGB").resize((68, 68), Image.LANCZOS)
        mask = Image.new("L", (68, 68), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, 67, 67], radius=14, fill=255)
        img.paste(logo, (pad, 58), mask)

    f_brand = get_font("sans", 30)
    f_sub = get_font("sans", 20)
    f_date = get_font("mono", 22)
    f_badge = get_font("sans", 22)
    f_bullet_num = get_font("mono", 24)
    f_foot_lbl = get_font("sans", 22)
    f_foot_cta = get_font("sans", 24)

    draw.text((pad + 86, 58), cfg["brand"], font=f_brand, fill=fg, stroke_width=1)
    draw.text((pad + 86, 98), cfg["brand_sub"], font=f_sub, fill=muted)

    date_txt = cfg["date"]
    db = draw.textbbox((0, 0), date_txt, font=f_date)
    draw.text((W - pad - (db[2] - db[0]), 78), date_txt, font=f_date, fill=muted)

    # Header rule
    draw.line([(pad, 152), (W - pad, 152)], fill=divider, width=2)

    # Category pill badge
    badge_txt = cfg["category"]
    bb = draw.textbbox((0, 0), badge_txt, font=f_badge, stroke_width=1)
    bw = bb[2] - bb[0] + 40
    bh = 44
    by = 192
    draw.rounded_rectangle([pad, by, pad + bw, by + bh], radius=8, fill=badge_bg)
    draw.text((pad + 20, by + 7), badge_txt, font=f_badge, fill=badge_fg, stroke_width=1)

    if cfg.get("kicker"):
        draw.text((pad + bw + 20, by + 9), cfg["kicker"], font=f_sub, fill=muted)

    # Headline (auto-fit up to 3 lines)
    y = 266
    head_size_pref = (54, 50, 46, 42) if theme == "kr" else (56, 52, 48, 44, 40)
    f_head, head_lines = _fit_headline(draw, cfg["headline"], W - pad * 2, sizes=head_size_pref, max_lines=3)
    head_line_h = int(round(f_head.size * 1.37))
    for line in head_lines:
        draw.text((pad, y), line, font=f_head, fill=fg, stroke_width=1)
        y += head_line_h

    y += 28

    # Bullet panel
    panel_top = y
    panel_bottom = H - 150
    draw.rounded_rectangle([pad, panel_top, W - pad, panel_bottom], radius=20, fill=card_bg)
    if theme == "gl":
        draw.rounded_rectangle([pad, panel_top, W - pad, panel_bottom], radius=20, outline=divider, width=2)

    facts = cfg.get("facts", [])[:3]
    inner_w = W - pad * 2 - 120
    avail_h = panel_bottom - panel_top
    f_bullet, wrapped, bsize, line_h = _fit_bullets(draw, facts, inner_w, avail_h)

    cy = panel_top + 36
    for idx, flines in enumerate(wrapped, 1):
        # Number pill
        num_s = f"0{idx}"
        pill_top = cy + 2
        draw.rounded_rectangle([pad + 34, pill_top, pad + 80, pill_top + 36], radius=8, fill=accent)
        nb = draw.textbbox((0, 0), num_s, font=f_bullet_num, stroke_width=0)
        draw.text((pad + 34 + (46 - (nb[2] - nb[0])) // 2, pill_top + 4), num_s, font=f_bullet_num, fill=(255, 255, 255))

        for fl in flines:
            draw.text((pad + 104, cy), fl, font=f_bullet, fill=fg)
            cy += line_h
        cy += 20
        if idx < len(wrapped):
            draw.line([(pad + 34, cy - 8), (W - pad - 34, cy - 8)], fill=divider, width=1)
            cy += 8

    # Footer bar
    fy = H - 118
    draw.rectangle([0, fy, W, H], fill=footer_bg)
    draw.line([(0, fy), (W, fy)], fill=divider, width=2)

    draw.text((pad, fy + 28), cfg["source"], font=f_foot_lbl, fill=muted)
    draw.text((pad, fy + 62), cfg["disclaimer"], font=f_sub, fill=muted)

    cta = cfg["cta"]
    cb = draw.textbbox((0, 0), cta, font=f_foot_cta, stroke_width=1)
    draw.text((W - pad - (cb[2] - cb[0]), fy + 42), cta, font=f_foot_cta, fill=cta_color, stroke_width=1)

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)
    print(f"saved {out_path}")
    return out_path


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: python3 render_card.py <config.json> <output.png>", file=sys.stderr)
        sys.exit(2)
    cfg_path, out_path = sys.argv[1], sys.argv[2]
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    print(f"font: {_resolve_font(False)}")
    render_card(cfg, out_path)

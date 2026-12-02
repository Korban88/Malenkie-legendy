import logging
import random
import struct
import uuid
from pathlib import Path

from fpdf import FPDF

from ..config import get_settings
from ..story_structure import story_sections
from .paper_stock import write_with_paper
from .a5_layout import render_a5

settings = get_settings()
logger = logging.getLogger(__name__)

# ── Font paths ───────────────────────────────────────────────────────────────
_FONTS_DIR = Path('/opt/malenkie-legendy/backend/app/fonts')

_REGULAR_CANDIDATES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/DejaVuSans.ttf',
    '/usr/share/fonts/TTF/DejaVuSans.ttf',
    str(_FONTS_DIR / 'DejaVuSans.ttf'),
    'C:/Windows/Fonts/arial.ttf',
]
_BOLD_CANDIDATES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/TTF/DejaVuSans-Bold.ttf',
    str(_FONTS_DIR / 'DejaVuSans-Bold.ttf'),
    'C:/Windows/Fonts/arialbd.ttf',
]
_ITALIC_CANDIDATES = [
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf',
    '/usr/share/fonts/dejavu/DejaVuSans-Oblique.ttf',
    '/usr/share/fonts/truetype/DejaVuSans-Oblique.ttf',
    '/usr/share/fonts/TTF/DejaVuSans-Oblique.ttf',
    str(_FONTS_DIR / 'DejaVuSans-Oblique.ttf'),
    'C:/Windows/Fonts/ariali.ttf',
]

# Fairy-tale Cyrillic font (Neucha — handwritten, child-friendly)
_FAIRY_FONT_PATH = _FONTS_DIR / 'Neucha-Regular.ttf'


def _ensure_fairy_font() -> str | None:
    """Return path to Neucha font if present on disk."""
    if _FAIRY_FONT_PATH.exists():
        return str(_FAIRY_FONT_PATH)
    logger.warning('Neucha font not found at %s', _FAIRY_FONT_PATH)
    return None


# ── Page geometry (A4) ───────────────────────────────────────────────────────
PAGE_W = 210
PAGE_H = 297
MARGIN_OUTER = 18
MARGIN_TOP = 22
MARGIN_BOTTOM = 22
CONTENT_W = PAGE_W - 2 * MARGIN_OUTER   # 174 mm
_CONTINUATION_NOTICE = 'Продолжение — в следующей сказке.'

# Image display width = full content width
IMG_W = CONTENT_W          # 174 mm
# IMG_H is computed per-image from actual pixel dimensions (see _get_img_display_h)
# Fallback ratio used only for space estimation
_IMG_H_FALLBACK = IMG_W    # assume square (1024×1024) by default
IMG_TOTAL = _IMG_H_FALLBACK + 4 + 4 + 10   # used for rough space checks

# ── Universal noble "old book" palette ───────────────────────────────────────
# Warm parchment background with antique mahogany / gold accents.
# Same for all genders — "общий благородный цвет".
_BOOK = {
    'BG':       (252, 248, 233),   # aged parchment
    'HDR':      (48,  28,  12),    # deep mahogany (like old leather cover)
    'HDR_TXT':  (252, 248, 233),   # cream text on dark header
    'BODY':     (28,  16,   8),    # very dark warm brown body text
    'ACC':      (148, 108,  40),   # antique gold accents
    'RHD':      (95,  65,  30),    # warm medium brown running header
    'TTL':      (68,  32,  10),    # dark mahogany title
    'IMG_BRD':  (168, 120,  46),   # antique gold frame
    'HOOK_BG':  (244, 238, 215),   # slightly darker parchment
    'TEX':      (228, 216, 196),   # paper grain dots (clearly darker than BG)
}
_PALETTE = {
    'female':  _BOOK,
    'male':    _BOOK,
    'neutral': _BOOK,
}

# Pre-computed texture points with fixed seed — same grain on every page
_TEX_RNG = random.Random(2025)
_TEX_POINTS = [
    (_TEX_RNG.uniform(1, PAGE_W - 1), _TEX_RNG.uniform(1, PAGE_H - 1),
     _TEX_RNG.uniform(0.5, 1.2))
    for _ in range(500)
]


def _to_genitive(name: str) -> str:
    if not name:
        return name
    n = name.strip()
    if len(n) < 2:
        return n
    last = n[-1].lower()
    pre = n[-2].lower() if len(n) > 1 else ''
    if last == 'а':
        # After sibilants / velars (г,к,х,ж,ш,щ,ч,ц) → и (Маша→Маши, Наташа→Наташи)
        # After other consonants → ы (Лера→Леры, Нина→Нины, Алина→Алины)
        return n[:-1] + ('и' if pre in 'гкхжшщчц' else 'ы')
    if last == 'я':
        return n[:-1] + 'и'
    if last == 'й':
        return n[:-1] + 'я'
    if last == 'ь':
        return n[:-1] + 'я'
    consonants = 'бвгджзклмнпрстфхцчшщ'
    if last in consonants:
        return n + 'а'
    return n


def _find_font(candidates: list[str], label: str) -> str:
    for path in candidates:
        if Path(path).exists():
            return path
    raise RuntimeError(f'Font {label} not found. Install DejaVu Sans or provide bundled font assets.')


def _get_img_display_h(path: Path, display_w: float) -> float:
    """Return display height that preserves the image's actual aspect ratio."""
    try:
        with open(path, 'rb') as f:
            header = f.read(24)
        # PNG: signature (8) + chunk length (4) + 'IHDR' (4) + width (4) + height (4)
        if header[:8] == b'\x89PNG\r\n\x1a\n' and header[12:16] == b'IHDR':
            px_w = struct.unpack('>I', header[16:20])[0]
            px_h = struct.unpack('>I', header[20:24])[0]
            if px_w > 0:
                return display_w * px_h / px_w
    except Exception:
        pass
    return _IMG_H_FALLBACK  # fallback: assume square


def _url_to_local_path(url: str) -> Path | None:
    try:
        filename = url.rstrip('/').split('/')[-1]
        path = Path(settings.images_dir) / filename
        return path if path.exists() else None
    except Exception:
        return None


def _without_closing_notice(text: str) -> str:
    # A previously written manuscript or teaser can already carry the book's sign-off.
    if _CONTINUATION_NOTICE not in text:
        return text
    text = '\n'.join(line for line in text.splitlines() if line.strip() != _CONTINUATION_NOTICE).rstrip()
    while text.endswith(_CONTINUATION_NOTICE):
        text = text.removesuffix(_CONTINUATION_NOTICE).rstrip()
    return text


# ── Drawing helpers ──────────────────────────────────────────────────────────

def _fill_bg(pdf: FPDF, C: dict) -> None:
    """Fill page with parchment color, then overlay subtle paper grain texture."""
    r, g, b = C['BG']
    pdf.set_fill_color(r, g, b)
    pdf.rect(0, 0, PAGE_W, PAGE_H, style='F')
    # Paper grain — visible dots, fixed pattern
    tr, tg, tb = C['TEX']
    pdf.set_fill_color(tr, tg, tb)
    for (x, y, size) in _TEX_POINTS:
        pdf.ellipse(x, y, size, size, style='F')


def _draw_corner_ornaments(pdf: FPDF, C: dict, margin: float = 10.0, size: float = 8.0) -> None:
    r, g, b = C['ACC']
    pdf.set_draw_color(r, g, b)
    pdf.set_line_width(0.5)
    for (cx, cy, sx, sy) in [
        (margin, margin, size, size),
        (PAGE_W - margin, margin, -size, size),
        (margin, PAGE_H - margin, size, -size),
        (PAGE_W - margin, PAGE_H - margin, -size, -size),
    ]:
        pdf.line(cx, cy, cx + sx, cy)
        pdf.line(cx, cy, cx, cy + sy)


def _draw_ornament_divider(pdf: FPDF, C: dict) -> None:
    cy = pdf.get_y() + 3
    cx = PAGE_W / 2
    r, g, b = C['ACC']
    pdf.set_draw_color(r, g, b)
    pdf.set_line_width(0.3)
    pdf.line(cx - 30, cy, cx - 6, cy)
    pdf.line(cx + 6,  cy, cx + 30, cy)
    pdf.set_fill_color(r, g, b)
    pdf.ellipse(cx - 2, cy - 2, 4, 4, style='F')
    pdf.set_y(pdf.get_y() + 8)


def _draw_page_number(pdf: FPDF, C: dict, page_num: int) -> None:
    r, g, b = C['RHD']
    pdf.set_y(PAGE_H - MARGIN_BOTTOM + 4)
    pdf.set_font('DejaVu', style='', size=8)
    pdf.set_text_color(r, g, b)
    pdf.set_x(MARGIN_OUTER)
    pdf.cell(CONTENT_W, 5, f'— {page_num} —', align='C')


def _draw_running_header(pdf: FPDF, C: dict, title: str) -> None:
    r, g, b = C['RHD']
    pdf.set_y(10)
    pdf.set_font('DejaVu', style='', size=7.5)
    pdf.set_text_color(r, g, b)
    pdf.set_x(MARGIN_OUTER)
    display = title if len(title) <= 50 else title[:47] + '...'
    pdf.cell(CONTENT_W, 5, display, align='C')
    ar, ag, ab = C['ACC']
    pdf.set_draw_color(ar, ag, ab)
    pdf.set_line_width(0.2)
    y = pdf.get_y() + 5
    pdf.line(MARGIN_OUTER, y, PAGE_W - MARGIN_OUTER, y)


def _draw_framed_image(pdf: FPDF, C: dict, img_path: Path,
                       x: float, y: float, w: float, h: float,
                       frame_pad: float = 2.0) -> None:
    r, g, b = C['IMG_BRD']
    pdf.set_draw_color(r, g, b)
    pdf.set_line_width(0.8)
    pdf.rect(x - frame_pad, y - frame_pad, w + frame_pad * 2, h + frame_pad * 2)
    pdf.set_line_width(0.2)
    pdf.rect(x - frame_pad - 2, y - frame_pad - 2,
             w + (frame_pad + 2) * 2, h + (frame_pad + 2) * 2)
    try:
        pdf.image(str(img_path), x=x, y=y, w=w, h=h)
    except Exception as e:
        logger.warning('Image render failed: %s', e)


def _draw_wide_image(pdf: FPDF, C: dict, img_path: Path) -> None:
    """Draw image at full content width, preserving the image's actual aspect ratio."""
    display_h = _get_img_display_h(img_path, IMG_W)
    iy = pdf.get_y() + 3
    _draw_framed_image(pdf, C, img_path, MARGIN_OUTER, iy, IMG_W, display_h, frame_pad=2)
    pdf.set_y(iy + display_h + 4 + 8)


def _draw_hook_box(pdf: FPDF, C: dict, hook_text: str) -> None:
    pdf.set_font('DejaVu', style='', size=10)
    lines = pdf.multi_cell(CONTENT_W - 12, 7, hook_text, align='C',
                           dry_run=True, output='LINES',
                           new_x='LMARGIN', new_y='NEXT')
    text_h = len(lines) * 7
    box_h = text_h + 12

    bx = MARGIN_OUTER
    by = pdf.get_y() + 4
    hr, hg, hb = C['HOOK_BG']
    pdf.set_fill_color(hr, hg, hb)
    pdf.rect(bx, by, CONTENT_W, box_h, style='F')
    ar, ag, ab = C['ACC']
    pdf.set_draw_color(ar, ag, ab)
    pdf.set_line_width(0.6)
    pdf.rect(bx, by, CONTENT_W, box_h)
    pdf.set_line_width(0.2)
    pdf.rect(bx + 2, by + 2, CONTENT_W - 4, box_h - 4)

    pdf.set_y(by + 5)
    tr, tg, tb = C['TTL']
    pdf.set_font('DejaVu', style='I', size=10)
    pdf.set_text_color(tr, tg, tb)
    pdf.set_x(MARGIN_OUTER + 6)
    pdf.multi_cell(CONTENT_W - 12, 7, hook_text, align='C',
                   new_x='LMARGIN', new_y='NEXT')
    pdf.set_y(by + box_h + 6)


# ── Main generator ───────────────────────────────────────────────────────────

def generate_pdf(title: str, story_text: str, image_urls: list[str],
                 episode_number: int = 1, child_name: str = '',
                 next_hook: str = '', gender: str = 'neutral') -> str:
    out_dir = Path(settings.stories_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    filename = f'{uuid.uuid4().hex}.pdf'
    full_path = out_dir / filename

    C = _PALETTE.get(gender, _BOOK)

    try:
        regular = _find_font(_REGULAR_CANDIDATES, 'regular')
        bold = _find_font(_BOLD_CANDIDATES, 'bold')
        italic_path = next((c for c in _ITALIC_CANDIDATES if Path(c).exists()), regular)
        pdf = FPDF()
        pdf.set_auto_page_break(auto=False)
        pdf.add_font('DejaVu', style='',  fname=regular)
        pdf.add_font('DejaVu', style='B', fname=bold)
        pdf.add_font('DejaVu', style='I', fname=italic_path)

        fairy_font_path = _ensure_fairy_font()
        has_fairy = fairy_font_path is not None
        if has_fairy:
            try:
                pdf.add_font('Fairy', style='', fname=fairy_font_path)
            except Exception:
                has_fairy = False

        local_images: list[Path | None] = [_url_to_local_path(u) for u in image_urls]

        chapters = story_sections(_without_closing_notice(story_text))
        name_gen = _to_genitive(child_name) if child_name else ''
        dedication = f'Персональная сказка для {name_gen}' if name_gen else 'Персональная сказка'
        farewell = f'{child_name}, до встречи в будущих приключениях!' if child_name else 'До встречи в будущих приключениях!'
        render_a5(pdf, title=title, chapters=chapters, images=local_images,
                  episode_number=episode_number, dedication=dedication,
                  farewell=farewell, hook=_without_closing_notice(next_hook or ''),
                  colors=C, has_fairy=has_fairy)
        write_with_paper(pdf.output(), full_path)
        logger.info('PDF generated: %s (%d bytes, %d pages)', filename, full_path.stat().st_size, pdf.page_no())

    except Exception as exc:
        logger.exception('PDF generation failed: %s', exc)
        raise

    return f'{settings.public_base_url}/files/stories/{filename}'

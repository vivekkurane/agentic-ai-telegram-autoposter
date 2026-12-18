"""A downloadable PDF of an album post (study notes, interview prep, cheat sheet).

It is built straight from the album's cards, so it holds exactly the words already in the post and costs no extra
model call: a cover page, one section per card (key line, points, command) and a closing page with the channel link.
Fonts are bundled static copies of IBM Plex Sans and JetBrains Mono; if they are missing the PDF uses the standard
PDF fonts, so it can always be built.
"""
from __future__ import annotations

import io
import logging
import os
import re
from xml.sax.saxutils import escape

from . import brand as B
from .card import ACCENTS, DEFAULT_ACCENT, FONT_DIR, drawable_text

log = logging.getLogger(__name__)

LINK = B.TELEGRAM_LINK  # the channel link printed on the cover and every page (brand.json channel.telegram_link)
FONT_FILES = {"Body": B.FONT_FILES["sans_regular"], "Bold": B.FONT_FILES["sans_bold"], "Mono": B.FONT_FILES["mono_regular"]}
BUILTIN = {"Body": "Helvetica", "Bold": "Helvetica-Bold", "Mono": "Courier"}
NAVY, NAVY_2 = B.TG_COLORS["bg_top"], B.TG_COLORS["bg_bottom"]
INK, MUTED = B.PDF_COLORS_MAP["ink"], B.PDF_COLORS_MAP["muted"]
TITLE, RULE = B.PDF_COLORS_MAP["title"], B.PDF_COLORS_MAP["rule"]
CODE_TEXT, CODE_BG, COVER_MUTED, COVER_SOFT = B.TG_COLORS["code_text"], B.TG_COLORS["bg_top"], B.TG_COLORS["muted"], B.TG_COLORS["soft"]


def _hex(rgb: tuple[int, int, int], darken: float = 1.0) -> str:
    return "#%02x%02x%02x" % tuple(int(c * darken) for c in rgb)


def _fonts() -> dict[str, str]:
    """Register the bundled fonts once; returns role -> font name (falling back to the standard PDF fonts)."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    names = {}
    for role, filename in FONT_FILES.items():
        names[role] = BUILTIN[role]
        path = os.path.join(FONT_DIR, filename)
        if not os.path.exists(path):
            continue
        try:
            pdfmetrics.registerFont(TTFont(f"AG-{role}", path))
            names[role] = f"AG-{role}"
        except Exception as exc:  # a damaged font file must not stop the PDF
            log.warning("PDF font %s could not be loaded (%s); using the standard font.", filename, exc)
    if names["Body"].startswith("AG-") and names["Bold"].startswith("AG-"):
        pdfmetrics.registerFontFamily(names["Body"], normal=names["Body"], bold=names["Bold"], italic=names["Body"], boldItalic=names["Bold"])
    return names


def _t(text: str) -> str:
    """Text for a reportlab paragraph: emoji dropped, markup escaped."""
    return escape(drawable_text(str(text)))


def build_pdf(headline: str, intro: str, cards, *, pillar_key: str, handle: str, tag: str = "") -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        BaseDocTemplate, Frame, KeepTogether, NextPageTemplate, PageBreak, PageTemplate, Paragraph, Spacer, Table,
        TableStyle, XPreformatted,
    )

    f = _fonts()
    accent = ACCENTS.get(pillar_key, DEFAULT_ACCENT)
    primary, soft = _hex(accent, 0.62), _hex(tuple(int(c * 0.12 + 255 * 0.88) for c in accent))
    width, height = A4
    margin = 19 * mm
    title_clean = drawable_text(headline)
    handle = drawable_text(handle)

    def style(name, font="Body", size=10.5, leading=None, colour=INK, **kw):
        return ParagraphStyle(name, fontName=f[font], fontSize=size, leading=leading or size * 1.45, textColor=colors.HexColor(colour), **kw)

    h_card = style("card", "Bold", 17, 21, primary, spaceAfter=3)
    s_key = style("key", "Bold", 11, 15, INK)
    s_head = style("head", "Bold", 11, 15, INK)
    s_body = style("body", "Body", 10.5, 15, MUTED)
    s_code = style("code", "Mono", 8.8, 12.5, CODE_TEXT)
    s_close = style("close", "Body", 11.5, 17, INK)

    def cover(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(NAVY))
        canvas.rect(0, 0, width, height, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(NAVY_2))
        canvas.rect(0, 0, width, height * 0.45, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(_hex(accent)))
        canvas.rect(margin, height - 62 * mm, 14 * mm, 1.6 * mm, stroke=0, fill=1)
        canvas.setFont(f["Bold"], 10)
        canvas.drawString(margin, height - 54 * mm, (drawable_text(tag) or "STUDY NOTES").upper())
        canvas.setFillColor(colors.HexColor(_hex(accent)))
        canvas.setFont(f["Bold"], 11)
        canvas.drawString(margin, 22 * mm, handle)
        canvas.setFillColor(colors.HexColor(COVER_MUTED))
        canvas.setFont(f["Body"], 10)
        canvas.drawString(margin, 16 * mm, LINK)
        canvas.restoreState()

    def page(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(_hex(accent)))
        canvas.rect(0, height - 4 * mm, width, 4 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.HexColor(COVER_MUTED))
        canvas.setFont(f["Body"], 8.5)
        canvas.drawString(margin, 11 * mm, f"{handle}   |   {LINK}")
        canvas.drawRightString(width - margin, 11 * mm, str(doc.page - 1))
        canvas.restoreState()

    buffer = io.BytesIO()
    doc = BaseDocTemplate(buffer, pagesize=A4, title=title_clean, author=handle, leftMargin=margin, rightMargin=margin, topMargin=18 * mm, bottomMargin=20 * mm)
    cover_frame = Frame(margin, 70 * mm, width - 2 * margin, height - 150 * mm, id="cover", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    body_frame = Frame(margin, 20 * mm, width - 2 * margin, height - 38 * mm, id="body", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate("cover", [cover_frame], onPage=cover), PageTemplate("body", [body_frame], onPage=page)])

    story = [
        Paragraph(_t(title_clean), style("title", "Bold", 30, 37, TITLE)),
        Spacer(1, 7 * mm),
        Paragraph(_t(intro), style("intro", "Body", 13.5, 20, COVER_SOFT)),
        NextPageTemplate("body"),
        PageBreak(),
    ]
    inner = width - 2 * margin
    for number, card in enumerate(cards, 1):
        block = [Paragraph(f"{number}. {_t(card.title)}", h_card)]
        if card.subtitle:
            key = Table([[Paragraph(_t(card.subtitle), s_key)]], colWidths=[inner])
            key.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(soft)), ("LINEBEFORE", (0, 0), (0, -1), 3, colors.HexColor(_hex(accent, 0.8))),
                ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ]))
            block += [key, Spacer(1, 3 * mm)]
        for point in card.points:
            row = Table([[Paragraph(f"<b>{_t(point.head)}</b>", s_head), Paragraph(_t(point.body), s_body)]], colWidths=[inner * 0.32, inner * 0.68])
            row.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor(RULE)),
                ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]))
            block.append(row)
        if card.code:
            code = Table([[XPreformatted(escape("\n".join(card.code)), s_code)]], colWidths=[inner])
            code.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(CODE_BG)), ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ]))
            block += [Spacer(1, 3 * mm), code]
        story += [KeepTogether(block), Spacer(1, 9 * mm)]
    story += [
        Spacer(1, 4 * mm),
        Paragraph("<b>Enjoyed these notes?</b>", style("c1", "Bold", 14, 19, primary)),
        Spacer(1, 2 * mm),
        Paragraph(_t(f"Follow {handle} on Telegram ({LINK}) for three AI posts a day: tools, workflows and research, with study notes and interview prep every week. Forward this PDF to a friend who builds with AI."), s_close),
    ]
    doc.build(story)
    return buffer.getvalue()


def pdf_filename(headline: str) -> str:
    """A safe file name from the headline, e.g. 'Study notes: how agent loops work' -> 'study-notes-how-agent-loops-work.pdf'."""
    slug = re.sub(r"[^a-z0-9]+", "-", drawable_text(headline).lower()).strip("-")[:60].strip("-")
    return (slug or "notes") + ".pdf"

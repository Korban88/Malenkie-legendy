"""A5 layout candidate. Uses the caller's registered Cyrillic fonts and palette.
No generation or provider I/O; caller keeps atomic paper-stock writer.
"""
from PIL import Image
from fpdf import FPDF

W, H = 148, 210
LEFT, TOP, BOTTOM = 14, 21, 187
CW = W - 2 * LEFT
BODY, NOTICE, LINE = 16, 12, 8
SIGNOFF = 'Продолжение — в следующей сказке.'


def render_a5(pdf: FPDF, *, title, chapters, images, episode_number, dedication,
              farewell, hook, colors, has_fairy=False):
    """Compose fresh A5 pages, never scale an A4 page or squeeze a paragraph."""
    pdf.set_margins(LEFT, TOP, LEFT)
    pdf.set_auto_page_break(False)
    body_face = 'Fairy' if has_fairy else 'DejaVu'
    title_style = '' if has_fairy else 'B'

    def font(size=BODY, bold=False):
        pdf.set_font(body_face, title_style if bold else '', size)
        pdf.set_text_color(*colors['TTL' if bold else 'BODY'])

    def lines(text, size=BODY, line=LINE, bold=False, align='L'):
        font(size, bold)
        pdf.set_x(LEFT)
        return pdf.multi_cell(CW, line, text, align=align, dry_run=True,
                              output='LINES', new_x='LMARGIN', new_y='NEXT')

    def cell(text, size=BODY, line=LINE, bold=False, align='L'):
        font(size, bold)
        pdf.set_x(LEFT)
        pdf.multi_cell(CW, line, text, align=align,
                       new_x='LMARGIN', new_y='NEXT')

    def page(cover=False):
        pdf.add_page(format=(W,H))
        if cover:
            pdf.set_fill_color(*colors['BG'])
            pdf.rect(0,0,W,H,'F')
        else:
            pdf.set_font('DejaVu', '', 8)
            pdf.set_text_color(*colors['RHD'])
            # Measure rather than truncate by character count.
            label = title
            while pdf.get_string_width(label) > CW-2:
                label = label[:-2].rstrip() + '…' if not label.endswith('…') else label[:-2].rstrip() + '…'
            pdf.set_xy(LEFT, 9)
            pdf.cell(CW, 5, label, align='C')
            pdf.set_draw_color(*colors['ACC'])
            pdf.line(LEFT, 15, W-LEFT, 15)
            pdf.set_xy(LEFT, 196)
            pdf.cell(CW, 5, f'— {pdf.page_no()} —', align='C')
        pdf.set_xy(LEFT, TOP)

    def art(path, top, max_h, max_w=CW, center=False):
        if not path:
            return
        if max_h <= 0:
            raise ValueError('No space for illustration')
        with Image.open(path) as im:
            iw, ih = im.size
        scale = min(max_w/iw, max_h/ih)
        w,h = iw*scale,ih*scale
        x = (W-w)/2
        y = top + (max_h-h)/2 if center else top
        pdf.image(str(path), x=x, y=y, w=w, h=h)
        pdf.set_draw_color(*colors['ACC'])
        pdf.set_line_width(.3)
        pdf.rect(x-.8,y-.8,w+1.6,h+1.6)
        pdf.set_y(top+max_h if center else y+h)

    def flow(text, size=BODY, line=LINE, align='L'):
        # Wrapping occurs once against the A5 content width. Each physical line
        # is placed in an available text row; even a page-long paragraph flows.
        for row in lines(text, size, line, align=align):
            if pdf.get_y() + line > BOTTOM:
                page()
            cell(row, size, line, align=align)
        pdf.ln(3)

    page(True)
    cell('Маленькие легенды', 13, 7, align='C')
    if episode_number > 1:
        cell(f'Эпизод {episode_number}', 10, 6, align='C')
    title_h = len(lines(title, 23, 11, True, 'C')) * 11
    dedication_h = len(lines(dedication, 11, 6, align='C')) * 6
    max_h = BOTTOM - pdf.get_y() - title_h - dedication_h - 12
    if max_h < 30:
        raise ValueError('Cover title/dedication too long for readable A5 cover')
    if images and images[0]:
        art(images[0], pdf.get_y()+3, max_h-3, center=True)
        pdf.ln(5)
    cell(title, 23, 11, True, 'C')
    pdf.ln(3)
    cell(dedication, 11, 6, align='C')

    scenes = iter(images[1:5])
    for heading, paragraphs in chapters:
        page()
        if heading:
            heading_h = len(lines(heading, 21, 10, True, 'C')) * 10
            if heading_h > 60:
                raise ValueError('Chapter heading too long for readable A5')
            cell(heading, 21, 10, True, 'C')
            path = next(scenes, None)
            if path:
                art(path, pdf.get_y()+6, BOTTOM-pdf.get_y()-8, center=True)
                page()
        for paragraph in paragraphs:
            flow(paragraph)

    # Keep the artistic hook and the mandatory signoff together for normal
    # hooks; longer hooks can flow, but the final two lines stay together.
    farewell_rows = lines(farewell, BODY, LINE, align='C')
    hook_rows = lines(hook, BODY, LINE, align='L') if hook else []
    notice_rows = lines(SIGNOFF, NOTICE, 7, align='C')
    if len(notice_rows) != 1:
        raise ValueError('Continuation notice does not fit on one line')
    block_h = len(hook_rows)*LINE + 4 + 7
    farewell_h = 3 + 10 + len(farewell_rows)*LINE + 3
    full_h = farewell_h + block_h
    keep_h = full_h if full_h <= BOTTOM-TOP else farewell_h
    if keep_h <= BOTTOM-TOP and pdf.get_y()+keep_h > BOTTOM:
        page()
    pdf.ln(3)
    cell('Конец', 20, 10, True, 'C')
    flow(farewell, align='C')
    if block_h <= BOTTOM-TOP and pdf.get_y()+block_h > BOTTOM:
        page()
    for i, row in enumerate(hook_rows):
        remaining = LINE + (11 if i == len(hook_rows)-1 else 0)
        if pdf.get_y()+remaining > BOTTOM:
            page()
        cell(row)
    if pdf.get_y()+11 > BOTTOM:
        page()
    pdf.ln(4)
    cell(SIGNOFF, NOTICE, 7, align='C')
    return pdf

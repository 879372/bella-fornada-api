import base64
import io
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


INK = colors.HexColor("#2E1B16")
COCOA = colors.HexColor("#63392D")
GOLD = colors.HexColor("#B98265")
PAPER = colors.HexColor("#F7F1ED")
LINE = colors.HexColor("#E2D2C8")
MUTED = colors.HexColor("#806961")
STATUS_ORDER = ("TRANSMITIDO", "CANCELADO", "INUTILIZADO")


def _brl(value):
    formatted = f"{Decimal(value or 0):,.2f}"
    return "R$ " + formatted.replace(",", "X").replace(".", ",").replace("X", ".")


def _date_value(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return date.min


def _date_label(value):
    parsed = _date_value(value)
    return parsed.strftime("%d/%m/%Y") if parsed != date.min else "—"


def _fit_text(canvas, value, x, y, width, font="Helvetica", size=7.5):
    value = str(value or "")
    canvas.setFont(font, size)
    while value and canvas.stringWidth(value, font, size) > width:
        value = value[:-2] + "…"
    canvas.drawString(x, y, value)


@lru_cache(maxsize=1)
def _logo_reader():
    asset = Path(__file__).resolve().parent.parent / "assets" / "bella-fornada-logo.png.b64"
    try:
        return ImageReader(io.BytesIO(base64.b64decode(asset.read_bytes())))
    except (OSError, ValueError):
        return None


def _header_lines(configuracao):
    company = configuracao.nome_fantasia or configuracao.razao_social or "Bella Fornada"
    legal_name = configuracao.razao_social or company
    cnpj = "".join(char for char in str(configuracao.cnpj or "") if char.isdigit())
    if len(cnpj) == 14:
        cnpj = f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"

    street = " ".join(part for part in (
        configuracao.logradouro,
        f"nº {configuracao.numero}" if configuracao.numero else "",
        configuracao.complemento,
        configuracao.bairro,
    ) if part)
    city = " - ".join(part for part in (
        configuracao.municipio,
        configuracao.uf,
    ) if part)
    address = " · ".join(part for part in (street, city) if part)
    contact = " · ".join(part for part in (
        f"Fone: {configuracao.telefone}" if configuracao.telefone else "",
        f"E-mail: {configuracao.email_contador or configuracao.email}"
        if (configuracao.email_contador or configuracao.email) else "",
    ) if part)
    return company, legal_name, cnpj, address, contact


def _status_groups(documentos):
    groups = defaultdict(lambda: defaultdict(list))
    for item in documentos:
        status = str(item.get("status") or "TRANSMITIDO").upper()
        if status not in STATUS_ORDER:
            status = "TRANSMITIDO"
        groups[status][_date_value(item.get("data_emissao"))].append(item)
    return groups


def _status_total(dates):
    return sum((Decimal(item.get("valor_total") or 0) for rows in dates.values() for item in rows), Decimal("0.00"))


def gerar_relatorio_xmls_pdf(documentos, configuracao, inicio, fim):
    """Gera relatório fiscal resumido e detalhado, agrupado por situação e emissão."""
    output = io.BytesIO()
    page_width, page_height = A4
    left_margin = 18 * mm
    right_margin = 18 * mm
    content_width = page_width - left_margin - right_margin
    company, legal_name, cnpj, address, contact = _header_lines(configuracao)
    groups = _status_groups(documentos)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="ReportTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=17, leading=21, textColor=INK, alignment=TA_LEFT, spaceAfter=2,
    ))
    styles.add(ParagraphStyle(
        name="ReportSubtitle", parent=styles["Normal"], fontSize=8.5,
        leading=12, textColor=MUTED, alignment=TA_LEFT,
    ))
    styles.add(ParagraphStyle(
        name="ReportSection", parent=styles["Heading2"], fontName="Helvetica-Bold",
        fontSize=10, leading=13, textColor=COCOA, spaceBefore=5 * mm,
        spaceAfter=2 * mm, keepWithNext=True,
    ))
    styles.add(ParagraphStyle(
        name="ReportDate", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=8, leading=10, textColor=INK, spaceBefore=2 * mm,
        spaceAfter=1 * mm, keepWithNext=True,
    ))
    styles.add(ParagraphStyle(
        name="ReportKey", parent=styles["Normal"], fontName="Courier",
        fontSize=6.4, leading=8, textColor=INK,
    ))
    styles.add(ParagraphStyle(
        name="ReportCell", parent=styles["Normal"], fontSize=7.5,
        leading=9, textColor=INK,
    ))
    styles.add(ParagraphStyle(
        name="ReportSummaryLabel", parent=styles["Normal"], fontSize=8,
        leading=10, textColor=MUTED,
    ))
    styles.add(ParagraphStyle(
        name="ReportSummaryValue", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=14, leading=17, textColor=COCOA,
    ))
    styles.add(ParagraphStyle(
        name="ReportHeaderCell", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=7, leading=8.5, textColor=colors.white,
    ))
    styles.add(ParagraphStyle(
        name="ReportTotalCell", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=8, leading=10, textColor=COCOA, alignment=TA_RIGHT,
    ))

    doc = SimpleDocTemplate(
        output, pagesize=A4,
        leftMargin=left_margin, rightMargin=right_margin,
        topMargin=39 * mm, bottomMargin=18 * mm,
        title=f"Relatório fiscal - {company}", author=company,
    )
    period = f"{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}"
    story = [
        Paragraph("RELATÓRIO FISCAL | NFC-e e NF-e", styles["ReportTitle"]),
        Paragraph(f"Período de emissão: <b>{period}</b>", styles["ReportSubtitle"]),
        Spacer(1, 4 * mm),
        Paragraph("RESUMO POR SITUAÇÃO E DATA", styles["ReportSection"]),
    ]

    summary_total = Decimal("0.00")
    for status in STATUS_ORDER:
        dates = groups.get(status)
        if not dates:
            continue
        status_total = _status_total(dates)
        summary_total += status_total
        story.append(Paragraph(f"SITUAÇÃO → {status}", styles["ReportSection"]))
        rows = [[
            Paragraph("DATA DE EMISSÃO", styles["ReportHeaderCell"]),
            Paragraph("QUANTIDADE", styles["ReportHeaderCell"]),
            Paragraph("TOTAL", styles["ReportHeaderCell"]),
        ]]
        for issued_on, entries in sorted(dates.items()):
            rows.append([
                _date_label(issued_on),
                str(len(entries)),
                _brl(sum((Decimal(item.get("valor_total") or 0) for item in entries), Decimal("0.00"))),
            ])
        rows.append([
            Paragraph("TOTAL DA SITUAÇÃO", styles["ReportTotalCell"]),
            Paragraph(str(sum(len(entries) for entries in dates.values())), styles["ReportTotalCell"]),
            Paragraph(_brl(status_total), styles["ReportTotalCell"]),
        ])
        table = Table(rows, colWidths=[content_width * 0.48, content_width * 0.22, content_width * 0.30], repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), COCOA),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.35, LINE),
            ("BACKGROUND", (0, -1), (-1, -1), PAPER),
            ("SPAN", (0, -1), (0, -1)),
        ]
        for row_index in range(1, len(rows) - 1):
            if row_index % 2 == 0:
                style.append(("BACKGROUND", (0, row_index), (-1, row_index), PAPER))
        table.setStyle(TableStyle(style))
        story.append(table)

    story.extend([
        PageBreak(),
        Paragraph("RELATÓRIO FISCAL | DETALHADO", styles["ReportTitle"]),
        Paragraph(f"Período de emissão: <b>{period}</b>", styles["ReportSubtitle"]),
    ])

    detail_widths = [35, 31, 55, 219, 74, content_width - 414]
    detail_header = ["Nº", "SÉRIE", "EMISSÃO", "CHAVE DE ACESSO", "PROTOCOLO", "TOTAL"]
    for status in STATUS_ORDER:
        dates = groups.get(status)
        if not dates:
            continue
        status_total = _status_total(dates)
        count = sum(len(entries) for entries in dates.values())
        story.append(Paragraph(
            f"SITUAÇÃO → {status} | {count} documento(s) | {_brl(status_total)}",
            styles["ReportSection"],
        ))
        for issued_on, entries in sorted(dates.items()):
            day_total = sum((Decimal(item.get("valor_total") or 0) for item in entries), Decimal("0.00"))
            story.append(Paragraph(f"EMISSÃO → {_date_label(issued_on)}", styles["ReportDate"]))
            rows = [[Paragraph(label, styles["ReportHeaderCell"]) for label in detail_header]]
            for item in sorted(entries, key=lambda row: (str(row.get("numero") or ""), str(row.get("serie") or ""))):
                access_key = str(item.get("chave_acesso") or "CHAVE NÃO GERADA")
                rows.append([
                    Paragraph(escape(str(item.get("numero") or "—")), styles["ReportCell"]),
                    Paragraph(escape(str(item.get("serie") or "—")), styles["ReportCell"]),
                    Paragraph(_date_label(item.get("data_emissao")), styles["ReportCell"]),
                    Paragraph(escape(access_key), styles["ReportKey"]),
                    Paragraph(escape(str(item.get("protocolo") or "—")), styles["ReportKey"]),
                    Paragraph(_brl(item.get("valor_total")), styles["ReportCell"]),
                ])
            rows.append([
                Paragraph("TOTAL DO DIA", styles["ReportTotalCell"]), "", "", "", "",
                Paragraph(_brl(day_total), styles["ReportTotalCell"]),
            ])
            table = Table(rows, colWidths=detail_widths, repeatRows=1, hAlign="LEFT")
            table_style = [
                ("BACKGROUND", (0, 0), (-1, 0), COCOA),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("ALIGN", (5, 1), (5, -1), "RIGHT"),
                ("LINEBELOW", (0, 0), (-1, -1), 0.35, LINE),
                ("BACKGROUND", (0, -1), (-1, -1), PAPER),
                ("SPAN", (0, -1), (4, -1)),
            ]
            for row_index in range(1, len(rows) - 1):
                if row_index % 2 == 0:
                    table_style.append(("BACKGROUND", (0, row_index), (-1, row_index), PAPER))
            table.setStyle(TableStyle(table_style))
            story.extend([table, Spacer(1, 2 * mm)])
        story.append(Paragraph(
            f"Total da situação {status}: {_brl(status_total)}",
            styles["ReportTotalCell"],
        ))

    summary = Table([
        [
            Paragraph("QUANTIDADE DE DOCUMENTOS", styles["ReportSummaryLabel"]),
            Paragraph("TOTAL DO PERÍODO", styles["ReportSummaryLabel"]),
        ],
        [
            Paragraph(str(len(documentos)), styles["ReportSummaryValue"]),
            Paragraph(_brl(summary_total), styles["ReportSummaryValue"]),
        ],
    ], colWidths=[content_width / 2, content_width / 2])
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PAPER),
        ("BOX", (0, 0), (-1, -1), 0.7, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.7, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, 0), 7),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 3),
        ("TOPPADDING", (0, 1), (-1, 1), 1),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.extend([Spacer(1, 7 * mm), summary])

    def draw_page(canvas, document):
        canvas.saveState()
        left = left_margin
        right = page_width - right_margin
        header_top = page_height - 11 * mm
        badge_size = 17 * mm
        logo = _logo_reader()
        if logo:
            canvas.drawImage(
                logo, left, header_top - badge_size, badge_size, badge_size,
                preserveAspectRatio=True, anchor="c", mask="auto",
            )
        else:
            canvas.setFillColor(COCOA)
            canvas.roundRect(left, header_top - badge_size, badge_size, badge_size, 2 * mm, fill=1, stroke=0)
            canvas.setFillColor(colors.white)
            canvas.setFont("Helvetica-Bold", 11)
            canvas.drawCentredString(left + badge_size / 2, header_top - 10.5 * mm, "BF")
        text_x = left + badge_size + 5 * mm
        text_width = right - text_x
        canvas.setFillColor(COCOA)
        _fit_text(canvas, company.upper(), text_x, header_top - 4 * mm, text_width, "Helvetica-Bold", 10)
        canvas.setFillColor(INK)
        legal_line = legal_name + (f" | CNPJ: {cnpj}" if cnpj else "")
        _fit_text(canvas, legal_line, text_x, header_top - 9 * mm, text_width, "Helvetica", 7.5)
        _fit_text(canvas, f"END: {address}" if address else "", text_x, header_top - 14 * mm, text_width, "Helvetica", 7.2)
        _fit_text(canvas, contact, text_x, header_top - 19 * mm, text_width, "Helvetica", 7.2)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.8)
        canvas.line(left, header_top - 22 * mm, right, header_top - 22 * mm)
        canvas.line(left, 12 * mm, right, 12 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        emitted = timezone.localtime().strftime("%d/%m/%Y %H:%M")
        canvas.drawString(left, 7.5 * mm, f"Relatório emitido em {emitted}")
        canvas.drawRightString(right, 7.5 * mm, f"Página {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return output.getvalue(), summary_total

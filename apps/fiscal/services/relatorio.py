import io
from decimal import Decimal

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from xml.sax.saxutils import escape


INK = colors.HexColor("#2E1B16")
COCOA = colors.HexColor("#63392D")
GOLD = colors.HexColor("#B98265")
PAPER = colors.HexColor("#F7F1ED")
LINE = colors.HexColor("#E2D2C8")
MUTED = colors.HexColor("#806961")


def _brl(value):
    formatted = f"{Decimal(value or 0):,.2f}"
    return "R$ " + formatted.replace(",", "X").replace(".", ",").replace("X", ".")


def gerar_relatorio_xmls_pdf(documentos, configuracao, inicio, fim):
    """Gera o relatório de notas fiscais que acompanham o pacote XML do contador."""
    output = io.BytesIO()
    page_width, _page_height = landscape(A4)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="ReportBrand", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=9, leading=12, textColor=GOLD, alignment=TA_LEFT,
    ))
    styles.add(ParagraphStyle(
        name="ReportTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=22, leading=27, textColor=INK, alignment=TA_LEFT, spaceAfter=3,
    ))
    styles.add(ParagraphStyle(
        name="ReportSubtitle", parent=styles["Normal"], fontSize=9,
        leading=13, textColor=MUTED, alignment=TA_LEFT,
    ))
    styles.add(ParagraphStyle(
        name="ReportKey", parent=styles["Normal"], fontName="Courier",
        fontSize=7.5, leading=10, textColor=INK,
    ))
    styles.add(ParagraphStyle(
        name="ReportSummaryLabel", parent=styles["Normal"], fontSize=8,
        leading=11, textColor=MUTED,
    ))
    styles.add(ParagraphStyle(
        name="ReportSummaryValue", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=15, leading=19, textColor=COCOA,
    ))
    styles.add(ParagraphStyle(
        name="ReportHeaderCell", parent=styles["Normal"], fontName="Helvetica-Bold",
        fontSize=8, leading=10, textColor=colors.white,
    ))

    company = (configuracao.nome_fantasia or configuracao.razao_social or "Bella Fornada")
    safe_company = escape(company)
    cnpj = "".join(char for char in str(configuracao.cnpj or "") if char.isdigit())
    if len(cnpj) == 14:
        cnpj = f"{cnpj[:2]}.{cnpj[2:5]}.{cnpj[5:8]}/{cnpj[8:12]}-{cnpj[12:]}"

    doc = SimpleDocTemplate(
        output, pagesize=landscape(A4),
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=15 * mm, bottomMargin=18 * mm,
        title=f"Relatório de XMLs fiscais - {company}",
        author=company,
    )
    period = f"{inicio:%d/%m/%Y} a {fim:%d/%m/%Y}"
    story = [
        Paragraph(safe_company.upper(), styles["ReportBrand"]),
        Spacer(1, 2 * mm),
        Paragraph("Relatório de XMLs fiscais", styles["ReportTitle"]),
        Paragraph(
            f"Período de emissão: <b>{period}</b>"
            + (f"&nbsp;&nbsp; · &nbsp;&nbsp; CNPJ: {cnpj}" if cnpj else ""),
            styles["ReportSubtitle"],
        ),
        Spacer(1, 8 * mm),
    ]

    header = [
        Paragraph("Número", styles["ReportHeaderCell"]),
        Paragraph("Série", styles["ReportHeaderCell"]),
        Paragraph("Chave de acesso", styles["ReportHeaderCell"]),
        Paragraph("Valor da nota", styles["ReportHeaderCell"]),
    ]
    rows = [header]
    total = Decimal("0.00")
    for item in documentos:
        value = Decimal(item.get("valor_total") or 0)
        total += value
        rows.append([
            str(item.get("numero") or "—"),
            str(item.get("serie") or "—"),
            Paragraph(str(item.get("chave_acesso") or "—"), styles["ReportKey"]),
            _brl(value),
        ])

    table_widths = [58, 50, 498, 122]
    table = Table(rows, colWidths=table_widths, repeatRows=1, hAlign="LEFT")
    table_style = [
        ("BACKGROUND", (0, 0), (-1, 0), COCOA),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, 0), 10),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 10),
        ("TOPPADDING", (0, 1), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 7),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, GOLD),
        ("LINEBELOW", (0, 1), (-1, -1), 0.35, LINE),
        ("ALIGN", (0, 0), (1, -1), "CENTER"),
        ("ALIGN", (3, 1), (3, -1), "RIGHT"),
        ("FONTNAME", (0, 1), (1, -1), "Helvetica"),
        ("FONTSIZE", (0, 1), (1, -1), 9),
        ("TEXTCOLOR", (0, 1), (-1, -1), INK),
    ]
    for row_index in range(1, len(rows)):
        if row_index % 2 == 0:
            table_style.append(("BACKGROUND", (0, row_index), (-1, row_index), PAPER))
    table.setStyle(TableStyle(table_style))
    story.append(table)
    story.extend([Spacer(1, 8 * mm), Paragraph("Resumo do período", styles["ReportBrand"]), Spacer(1, 2 * mm)])

    summary = Table([
        [
            Paragraph("QUANTIDADE DE NOTAS", styles["ReportSummaryLabel"]),
            Paragraph("TOTAL DAS NOTAS INCLUÍDAS", styles["ReportSummaryLabel"]),
        ],
        [
            Paragraph(str(len(documentos)), styles["ReportSummaryValue"]),
            Paragraph(_brl(total), styles["ReportSummaryValue"]),
        ],
    ], colWidths=[page_width / 2 - 18 * mm, page_width / 2 - 18 * mm])
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PAPER),
        ("BOX", (0, 0), (-1, -1), 0.7, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.7, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 3),
        ("TOPPADDING", (0, 1), (-1, 1), 1),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(summary)

    def draw_footer(canvas, document):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.6)
        canvas.line(18 * mm, 12 * mm, page_width - 18 * mm, 12 * mm)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 7.5 * mm, "Bella Fornada · Relatório de documentos fiscais")
        canvas.drawRightString(page_width - 18 * mm, 7.5 * mm, f"Página {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return output.getvalue(), total

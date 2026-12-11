"""Generate branded Alpha School Excel and PDF export files for the mobile API.

This module only formats read-only report data. It does not modify any Alpha
records or participate in substitution eligibility/assignment logic.
"""

from __future__ import annotations

from datetime import date, datetime
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Sequence


SCHOOL_NAME = "ALPHA SCHOOL, CIT NAGAR"
SYSTEM_NAME = "SUBSTITUTION MANAGEMENT SYSTEM"
NAVY = "173B70"
BLUE = "2D74C7"
PALE_BLUE = "EAF2FC"
PALE_ROW = "F4F8FD"
BORDER = "D9E4F2"
TEXT = "26384D"


def _display_date(value) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime("%d-%m-%Y")
    text = str(value or "")
    try:
        return date.fromisoformat(text[:10]).strftime("%d-%m-%Y")
    except ValueError:
        return text


def _excel_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "")
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return text


def build_excel_report(
    *,
    report_title: str,
    period_label: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    logo_path: str | Path | None,
    generated_at: datetime | None = None,
) -> BytesIO:
    """Build a formatted .xlsx workbook with centred school name and right logo."""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    generated_at = generated_at or datetime.now()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Alpha Report"
    sheet.sheet_view.showGridLines = False
    workbook.properties.creator = SCHOOL_NAME
    workbook.properties.title = report_title
    workbook.properties.subject = SYSTEM_NAME

    data_columns = len(headers)
    logo_column = data_columns + 1
    logo_letter = get_column_letter(logo_column)
    data_last_letter = get_column_letter(data_columns)
    overall_last_letter = logo_letter

    # Brand masthead: school name stays centred over the data area; logo sits
    # in a dedicated column to the right and never overlaps the heading.
    sheet.merge_cells(f"A1:{data_last_letter}2")
    school_cell = sheet["A1"]
    school_cell.value = SCHOOL_NAME
    school_cell.font = Font(name="Aptos Display", size=17, bold=True, color=NAVY)
    school_cell.alignment = Alignment(horizontal="center", vertical="center")

    if logo_path and Path(logo_path).is_file():
        try:
            logo = XLImage(str(logo_path))
            logo.width = 52
            logo.height = 52
            sheet.add_image(logo, f"{logo_letter}1")
        except Exception:
            # The report remains usable if a deployment is missing the logo.
            pass

    sheet.merge_cells(f"A3:{overall_last_letter}3")
    sheet["A3"] = SYSTEM_NAME
    sheet["A3"].font = Font(name="Aptos", size=10, bold=True, color=BLUE)
    sheet["A3"].alignment = Alignment(horizontal="center", vertical="center")

    sheet.merge_cells(f"A4:{overall_last_letter}4")
    sheet["A4"] = report_title
    sheet["A4"].font = Font(name="Aptos Display", size=14, bold=True, color=NAVY)
    sheet["A4"].alignment = Alignment(horizontal="center", vertical="center")

    sheet.merge_cells(f"A5:{overall_last_letter}5")
    sheet["A5"] = f"Report period: {period_label}"
    sheet["A5"].font = Font(name="Aptos", size=10, color=TEXT)
    sheet["A5"].alignment = Alignment(horizontal="center", vertical="center")

    sheet.merge_cells(f"A6:{overall_last_letter}6")
    sheet["A6"] = f"Generated on: {generated_at.strftime('%d-%m-%Y %I:%M %p')}  |  Total records: {len(rows)}"
    sheet["A6"].font = Font(name="Aptos", size=9, color="657A93", italic=True)
    sheet["A6"].alignment = Alignment(horizontal="center", vertical="center")

    header_row = 8
    for column_index, heading in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column_index, value=heading)
        cell.font = Font(name="Aptos", size=10, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=Side(style="medium", color=BLUE))

    thin_blue = Side(style="hair", color=BORDER)
    for row_index, row in enumerate(rows, start=header_row + 1):
        for column_index, value in enumerate(row, start=1):
            cell_value = value
            if "Date" in str(headers[column_index - 1]):
                cell_value = _excel_date(value)
            cell = sheet.cell(row=row_index, column=column_index, value=cell_value)
            cell.font = Font(name="Aptos", size=10, color=TEXT)
            cell.fill = PatternFill("solid", fgColor=("FFFFFF" if (row_index - header_row) % 2 else PALE_ROW))
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = Border(bottom=thin_blue)
            if isinstance(cell_value, date):
                cell.number_format = "dd-mmm-yyyy"
        sheet.row_dimensions[row_index].height = 22

    if not rows:
        empty_row = header_row + 1
        sheet.merge_cells(start_row=empty_row, start_column=1, end_row=empty_row, end_column=data_columns)
        empty = sheet.cell(row=empty_row, column=1, value="No records found for the selected export options.")
        empty.font = Font(name="Aptos", size=10, italic=True, color="657A93")
        empty.alignment = Alignment(horizontal="center", vertical="center")
        empty.fill = PatternFill("solid", fgColor=PALE_BLUE)
        sheet.row_dimensions[empty_row].height = 30

    default_widths = {
        "Teacher": 30,
        "Date": 17,
        "Day": 17,
        "Period": 12,
        "Class": 24,
        "Substitute Teacher": 30,
    }
    for index, heading in enumerate(headers, start=1):
        letter = get_column_letter(index)
        sheet.column_dimensions[letter].width = default_widths.get(heading, 22)
    sheet.column_dimensions[logo_letter].width = 12
    sheet.row_dimensions[1].height = 28
    sheet.row_dimensions[2].height = 28
    sheet.row_dimensions[3].height = 20
    sheet.row_dimensions[4].height = 25
    sheet.row_dimensions[5].height = 19
    sheet.row_dimensions[6].height = 18
    sheet.row_dimensions[header_row].height = 28

    final_data_row = max(header_row, header_row + len(rows))
    if rows:
        sheet.auto_filter.ref = f"A{header_row}:{data_last_letter}{final_data_row}"
    sheet.freeze_panes = f"A{header_row + 1}"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins.left = 0.3
    sheet.page_margins.right = 0.3
    sheet.page_margins.top = 0.55
    sheet.page_margins.bottom = 0.55
    sheet.print_title_rows = f"1:{header_row}"
    sheet.print_area = f"A1:{overall_last_letter}{max(final_data_row, header_row + 1)}"
    sheet.oddFooter.left.text = f"{SCHOOL_NAME}"
    sheet.oddFooter.center.text = "Page &P of &N"
    sheet.oddFooter.right.text = "Alpha Report"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer


def build_pdf_report(
    *,
    report_title: str,
    period_label: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    logo_path: str | Path | None,
    generated_at: datetime | None = None,
) -> BytesIO:
    """Build a paginated branded PDF with a centred school name and right logo."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    generated_at = generated_at or datetime.now()
    buffer = BytesIO()
    page_size = landscape(A4)
    page_width, page_height = page_size
    left_margin = 13 * mm
    right_margin = 13 * mm
    top_margin = 34 * mm
    bottom_margin = 17 * mm

    def draw_page(canvas, document):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(f"#{NAVY}"))
        canvas.setFont("Helvetica-Bold", 15)
        canvas.drawCentredString(page_width / 2, page_height - 11 * mm, SCHOOL_NAME)
        canvas.setFillColor(colors.HexColor(f"#{BLUE}"))
        canvas.setFont("Helvetica-Bold", 8)
        canvas.drawCentredString(page_width / 2, page_height - 17 * mm, SYSTEM_NAME)
        canvas.setFillColor(colors.HexColor(f"#{NAVY}"))
        canvas.setFont("Helvetica-Bold", 11)
        canvas.drawCentredString(page_width / 2, page_height - 24 * mm, report_title)

        if logo_path and Path(logo_path).is_file():
            try:
                from reportlab.lib.utils import ImageReader
                image = ImageReader(str(logo_path))
                image_width, image_height = image.getSize()
                max_size = 17 * mm
                scale = min(max_size / image_width, max_size / image_height)
                draw_width = image_width * scale
                draw_height = image_height * scale
                x = page_width - right_margin - draw_width
                y = page_height - 28 * mm
                canvas.drawImage(image, x, y, width=draw_width, height=draw_height, mask="auto")
            except Exception:
                pass

        canvas.setStrokeColor(colors.HexColor(f"#{BORDER}"))
        canvas.setLineWidth(0.7)
        canvas.line(left_margin, page_height - 29 * mm, page_width - right_margin, page_height - 29 * mm)
        canvas.setFillColor(colors.HexColor("#657A93"))
        canvas.setFont("Helvetica", 8)
        canvas.drawString(left_margin, 9 * mm, SCHOOL_NAME)
        canvas.drawRightString(page_width - right_margin, 9 * mm, f"Page {document.page}")
        canvas.restoreState()

    document = SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        leftMargin=left_margin,
        rightMargin=right_margin,
        topMargin=top_margin,
        bottomMargin=bottom_margin,
        title=report_title,
        author=SCHOOL_NAME,
        subject=SYSTEM_NAME,
    )

    styles = getSampleStyleSheet()
    meta_style = ParagraphStyle(
        "AlphaReportMeta", parent=styles["Normal"], fontName="Helvetica", fontSize=8,
        leading=12, textColor=colors.HexColor(f"#{TEXT}"), alignment=TA_LEFT,
    )
    cell_style = ParagraphStyle(
        "AlphaReportCell", parent=styles["Normal"], fontName="Helvetica", fontSize=8,
        leading=10, textColor=colors.HexColor(f"#{TEXT}"), spaceAfter=0,
    )
    header_style = ParagraphStyle(
        "AlphaReportHeader", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8,
        leading=10, textColor=colors.white, alignment=TA_CENTER,
    )

    story = [
        Paragraph(f"<b>Report period:</b> {escape(period_label)}", meta_style),
        Paragraph(f"<b>Generated on:</b> {generated_at.strftime('%d-%m-%Y %I:%M %p')}  &nbsp;&nbsp; <b>Total records:</b> {len(rows)}", meta_style),
        Spacer(1, 5 * mm),
    ]

    table_data = [[Paragraph(escape(str(item)), header_style) for item in headers]]
    if rows:
        for row in rows:
            rendered = []
            for value in row:
                if isinstance(value, (date, datetime)):
                    value = _display_date(value)
                rendered.append(Paragraph(escape(str(value if value is not None else "")), cell_style))
            table_data.append(rendered)
    else:
        table_data.append([Paragraph("No records found for the selected export options.", cell_style)] + [""] * (len(headers) - 1))

    available_width = page_width - left_margin - right_margin
    proportions = [0.48, 0.28, 0.24] if len(headers) == 3 else [0.19, 0.12, 0.31, 0.38]
    if len(proportions) != len(headers):
        proportions = [1 / len(headers)] * len(headers)
    column_widths = [available_width * proportion for proportion in proportions]

    table = LongTable(table_data, colWidths=column_widths, repeatRows=1, hAlign="LEFT")
    table_commands = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(f"#{NAVY}")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor(f"#{BORDER}")),
    ]
    for row_index in range(1, len(table_data)):
        fill = colors.white if row_index % 2 else colors.HexColor(f"#{PALE_ROW}")
        table_commands.append(("BACKGROUND", (0, row_index), (-1, row_index), fill))
    if not rows:
        table_commands.append(("SPAN", (0, 1), (-1, 1)))
        table_commands.append(("ALIGN", (0, 1), (-1, 1), "CENTER"))
    table.setStyle(TableStyle(table_commands))
    story.append(table)

    document.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    buffer.seek(0)
    return buffer

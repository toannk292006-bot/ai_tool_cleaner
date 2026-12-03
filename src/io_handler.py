"""Zero-dependency CSV and XLSX input/output handler.

Supports reading UTF-8/UTF-8-SIG/CP1258 CSV files and standard .xlsx workbooks,
and exporting cleaned reports to UTF-8-SIG CSV (Excel-friendly for Vietnamese)
and styled multi-sheet .xlsx workbooks with conditional row highlighting.
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _col_letters_to_index(letters: str) -> int:
    """Convert Excel column letters (e.g. 'A', 'AA') to 0-based column index."""
    idx = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _index_to_col_letters(idx: int) -> str:
    """Convert 0-based column index to Excel column letters."""
    result = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result.append(chr(ord("A") + rem))
    return "".join(reversed(result))


def read_csv_bytes(data: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Decode CSV bytes and return (headers, rows_as_dicts)."""
    text = None
    for encoding in ("utf-8-sig", "utf-8", "cp1258", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = data.decode("utf-8", errors="replace")

    sample = text[:4096]
    delimiter = ","
    if sample.count(";") > sample.count(","):
        delimiter = ";"

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not raw_rows:
        return [], []

    headers = [str(h) for h in raw_rows[0]]
    rows: list[dict[str, str]] = []
    for raw in raw_rows[1:]:
        row_dict: dict[str, str] = {}
        for i, h in enumerate(headers):
            row_dict[h] = raw[i] if i < len(raw) else ""
        rows.append(row_dict)
    return headers, rows


def read_xlsx_bytes(data: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Read the first worksheet of an .xlsx file from bytes without third-party libs."""
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{{{_NS_MAIN}}}si"):
                parts = [t.text or "" for t in si.iter(f"{{{_NS_MAIN}}}t")]
                shared_strings.append("".join(parts))

        sheet_path = "xl/worksheets/sheet1.xml"
        if sheet_path not in zf.namelist():
            candidates = sorted(
                n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            if not candidates:
                raise ValueError("Không tìm thấy worksheet nào trong file .xlsx.")
            sheet_path = candidates[0]

        ws_root = ET.fromstring(zf.read(sheet_path))
        table_rows: list[list[str]] = []

        for row_el in ws_root.findall(f".//{{{_NS_MAIN}}}sheetData/{{{_NS_MAIN}}}row"):
            cells_by_idx: dict[int, str] = {}
            max_idx = -1
            for c_el in row_el.findall(f"{{{_NS_MAIN}}}c"):
                ref = c_el.attrib.get("r", "")
                match = re.match(r"([A-Za-z]+)", ref)
                col_idx = _col_letters_to_index(match.group(1)) if match else (max_idx + 1)
                max_idx = max(max_idx, col_idx)

                cell_type = c_el.attrib.get("t", "")
                val = ""
                if cell_type == "s":
                    v_el = c_el.find(f"{{{_NS_MAIN}}}v")
                    if v_el is not None and v_el.text is not None:
                        s_idx = int(v_el.text)
                        val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                elif cell_type == "inlineStr":
                    is_el = c_el.find(f"{{{_NS_MAIN}}}is")
                    if is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(f"{{{_NS_MAIN}}}t"))
                else:
                    v_el = c_el.find(f"{{{_NS_MAIN}}}v")
                    if v_el is not None and v_el.text is not None:
                        val = v_el.text
                cells_by_idx[col_idx] = val

            if max_idx >= 0:
                row_vals = [cells_by_idx.get(i, "") for i in range(max_idx + 1)]
                if any(str(v).strip() for v in row_vals):
                    table_rows.append(row_vals)

    if not table_rows:
        return [], []

    width = max(len(r) for r in table_rows)
    headers = [table_rows[0][i] if i < len(table_rows[0]) else f"col_{i+1}" for i in range(width)]
    rows: list[dict[str, str]] = []
    for raw in table_rows[1:]:
        row_dict = {headers[i]: (raw[i] if i < len(raw) else "") for i in range(width)}
        rows.append(row_dict)
    return headers, rows


def read_table_file(path: str) -> tuple[list[str], list[dict[str, str]]]:
    """Read a CSV or XLSX file from disk."""
    with open(path, "rb") as f:
        data = f.read()
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xlsx":
        return read_xlsx_bytes(data)
    return read_csv_bytes(data)


def read_table_bytes(filename: str, data: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Read uploaded bytes based on filename extension."""
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".xlsx":
        return read_xlsx_bytes(data)
    return read_csv_bytes(data)


def to_csv_bytes(headers: list[str], rows: list[dict[str, object]]) -> bytes:
    """Serialize rows to UTF-8 with BOM CSV bytes for Excel compatibility."""
    def safe_csv_value(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
            return "'" + value
        return str(value)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([safe_csv_value(row.get(h)) for h in headers])
    return buf.getvalue().encode("utf-8-sig")


def _build_styles_xml() -> str:
    """Create Office Open XML styles with header, OK, AUTO_FIXED, and NEEDS_REVIEW fills."""
    # Style indices:
    # 0: Default
    # 1: Header (navy fill #1E3A8A, white bold text)
    # 2: NEEDS_REVIEW (soft red fill #FEE2E2, dark red text #991B1B)
    # 3: AUTO_FIXED (soft amber fill #FEF3C7, dark amber text #92400E)
    # 4: OK (soft green fill #DCFCE7, dark green text #166534)
    # 5: Bold label
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="6">
    <font><sz val="11"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><sz val="11"/><color rgb="FF991B1B"/><name val="Calibri"/></font>
    <font><sz val="11"/><color rgb="FF92400E"/><name val="Calibri"/></font>
    <font><sz val="11"/><color rgb="FF166534"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><color rgb="FF1E293B"/><name val="Calibri"/></font>
  </fonts>
  <fills count="6">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E3A8A"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFEF3C7"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCFCE7"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD1D5DB"/></left>
      <right style="thin"><color rgb="FFD1D5DB"/></right>
      <top style="thin"><color rgb="FFD1D5DB"/></top>
      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="6">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="5" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1"/>
  </cellXfs>
</styleSheet>"""


def _build_sheet_xml(
    headers: list[str],
    rows: list[dict[str, object]],
    style_resolver=None,
) -> str:
    """Render a worksheet XML string with auto-sized column widths."""
    col_widths = [max(len(str(h)), 12) for h in headers]
    for row in rows:
        for i, h in enumerate(headers):
            val_str = "" if row.get(h) is None else str(row.get(h))
            col_widths[i] = min(max(col_widths[i], len(val_str) + 2), 48)

    cols_xml = "".join(
        f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(col_widths)
    )

    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{_NS_MAIN}">',
        f"<cols>{cols_xml}</cols>",
        "<sheetData>",
    ]

    # Header row
    header_cells = []
    for c_idx, h in enumerate(headers):
        ref = f"{_index_to_col_letters(c_idx)}1"
        header_cells.append(
            f'<c r="{ref}" t="inlineStr" s="1"><is><t>{escape(str(h))}</t></is></c>'
        )
    lines.append(f'<row r="1">{"".join(header_cells)}</row>')

    # Data rows
    for r_idx, row in enumerate(rows, start=2):
        row_style = style_resolver(row) if style_resolver else 0
        cells = []
        for c_idx, h in enumerate(headers):
            ref = f"{_index_to_col_letters(c_idx)}{r_idx}"
            raw_val = row.get(h)
            if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                cells.append(f'<c r="{ref}" s="{row_style}"><v>{raw_val}</v></c>')
            else:
                text_val = "" if raw_val is None else str(raw_val)
                # Strip control chars disallowed in XML 1.0
                safe_text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", text_val)
                cells.append(
                    f'<c r="{ref}" t="inlineStr" s="{row_style}"><is><t>{escape(safe_text)}</t></is></c>'
                )
        lines.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    lines.append("</sheetData></worksheet>")
    return "\n".join(lines)


def to_xlsx_bytes(
    headers: list[str],
    rows: list[dict[str, object]],
    summary_rows: list[dict[str, object]] | None = None,
) -> bytes:
    """Create a styled two-sheet .xlsx workbook in memory."""

    def _row_style(row: dict[str, object]) -> int:
        status = str(row.get("qc_status", ""))
        if status == "NEEDS_REVIEW":
            return 2
        if status == "AUTO_FIXED":
            return 3
        if status == "OK":
            return 4
        return 0

    sheet1_xml = _build_sheet_xml(headers, rows, style_resolver=_row_style)
    summary_headers = ["Chỉ số (Metric)", "Giá trị (Value)", "Ghi chú (Note)"]
    sheet2_xml = _build_sheet_xml(
        summary_headers,
        summary_rows or [],
        style_resolver=lambda r: 5 if r.get("highlight") else 0,
    )

    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    workbook_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">
  <sheets>
    <sheet name="Cleaned_Data" sheetId="1" r:id="rId1"/>
    <sheet name="Summary_Report" sheetId="2" r:id="rId2"/>
  </sheets>
</workbook>"""

    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", _build_styles_xml())
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
    return out.getvalue()

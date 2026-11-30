"""Exporta a lista do Controle de Contas para Excel .xlsx sem dependências extras.

Não modifica lançamentos e mantém textos de fornecedores/observações como texto,
inclusive quando começam com "=" (proteção contra fórmulas injetadas).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import math
import re
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZIP_DEFLATED

MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COLUMNS = ("Fornecedor", "Observações", "Vencimento", "Valor (R$)",
           "Status", "Último envio")
MAX_ROWS = 6000
# XLSX uses Excel's historical 1900 date system (including the leap-year bug).
_EXCEL_EPOCH = datetime(1899, 12, 30)
_INVALID_XML = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)


def _text(value):
    if value is None:
        return ""
    return _INVALID_XML.sub("", str(value))[:32767]


def _inline_cell(ref, value, style):
    content = escape(_text(value))
    return (f'<c r="{ref}" s="{style}" t="inlineStr">'
            f'<is><t xml:space="preserve">{content}</t></is></c>')


def _number_cell(ref, value, style):
    number = float(value or 0)
    if not math.isfinite(number):
        number = 0.0
    return f'<c r="{ref}" s="{style}"><v>{number:.2f}</v></c>'


def _date_number(value, has_time=False):
    if not value:
        return None
    try:
        original = str(value).strip()
        if has_time:
            dt = datetime.fromisoformat(original.replace("Z", "+00:00"))
            # São Paulo has used UTC-03 since 2019. Treat naive times as
            # already local; UTC/offset timestamps should match the UI.
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone(timedelta(hours=-3))).replace(tzinfo=None)
        else:
            dt = datetime.combine(date.fromisoformat(original[:10]), datetime.min.time())
        delta = dt - _EXCEL_EPOCH
        if delta.days < 1 or delta.days > 2958465:
            return None
        return round(delta.total_seconds() / 86400, 9)
    except (ValueError, TypeError, OverflowError):
        return None


def _date_cell(ref, value, style, has_time=False):
    if not value:
        return f'<c r="{ref}" s="{style}"/>'
    number = _date_number(value, has_time)
    if number is None:
        return _inline_cell(ref, value, 0)
    return f'<c r="{ref}" s="{style}"><v>{number}</v></c>'


def _styles_xml():
    return ('''<?xml version="1.0" encoding="UTF-8"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="3">
<numFmt numFmtId="164" formatCode="dd/mm/yyyy"/>
<numFmt numFmtId="165" formatCode="&quot;R$&quot; #,##0.00"/>
<numFmt numFmtId="166" formatCode="dd/mm/yyyy hh:mm"/>
</numFmts>
<fonts count="2">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
</fonts>
<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="5">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>''').encode("utf-8")


def _sheet_xml(accounts, label, generated):
    end = 1 + len(accounts)
    rows = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        f'<dimension ref="A1:F{end}"/>',
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews>',
        '<sheetFormatPr defaultRowHeight="16"/>',
        '<cols>' + ''.join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>' for i,width in enumerate((36,55,16,18,14,24),1)) + '</cols>',
        '<sheetData><row r="1">' + ''.join(_inline_cell(f"{col}1",title,1) for col,title in zip("ABCDEF",COLUMNS)) + '</row>',
    ]
    for i, entry in enumerate(accounts, start=2):
        cells = [
            _inline_cell(f"A{i}",entry.get("fornecedor"),0),
            _inline_cell(f"B{i}",entry.get("observacoes"),0),
            _date_cell(f"C{i}",entry.get("vencimento"),2),
            _number_cell(f"D{i}",entry.get("valor"),3),
            _inline_cell(f"E{i}",entry.get("status"),0),
            _date_cell(f"F{i}",entry.get("last_sent_at") or entry.get("enviado_pagamento_em"),4,True),
        ]
        rows.append(f'<row r="{i}">' + ''.join(cells) + '</row>')
    rows.append(f'</sheetData><autoFilter ref="A1:F{end}"/></worksheet>')
    return ''.join(rows).encode("utf-8")


def build_xlsx(accounts, label="Lista filtrada", generated=None):
    """Returns binary XLSX for an already selected and ordered list of accounts."""
    if not isinstance(accounts, list) or len(accounts) > MAX_ROWS:
        raise ValueError(f"A exportação permite até {MAX_ROWS} lançamentos.")
    generated = generated or datetime.now()
    label = _text(label)[:120]
    sheet = _sheet_xml(accounts, label, generated)
    ns_package = "http://schemas.openxmlformats.org/package/2006/relationships"
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    rels = (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{ns_package}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>')
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Lançamentos" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    book_rels = (f'<?xml version="1.0" encoding="UTF-8"?>'
                 f'<Relationships xmlns="{ns_package}">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                 '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                 '</Relationships>')
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        for path, contents in (
            ("[Content_Types].xml", content_types),
            ("_rels/.rels", rels),
            ("xl/workbook.xml", workbook),
            ("xl/_rels/workbook.xml.rels", book_rels),
            ("xl/styles.xml", _styles_xml()),
            ("xl/worksheets/sheet1.xml", sheet),
        ):
            archive.writestr(path, contents)
    return result.getvalue()

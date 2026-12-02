"""Word table cells and paragraphs in source order, without a lossy HTML-to-text hop."""
from html import escape
import io


def docx_markdown(data: bytes, images) -> str:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table, _Cell
    document = Document(io.BytesIO(data))
    image_urls = {image.source_name: image.url for image in images if image.source_name}
    result = []
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            rows = []
            active = {}
            for tr in item._tbl.tr_lst:
                row = []
                column = 0
                for tc in tr.tc_lst:
                    span = tc.grid_span
                    merge = tc.vMerge
                    if merge == "continue":
                        above = active.get(column)
                        if above is None or above["colspan"] != span:
                            raise ValueError("Unresolved Word table merge; review source layout")
                        above["rowspan"] += 1
                    else:
                        cell = _Cell(tc, item)
                        if cell.tables:
                            raise ValueError("Nested Word tables require a layout-aware parser")
                        value = {"text": cell.text, "rowspan": 1, "colspan": span}
                        row.append(value)
                        if merge == "restart":
                            active[column] = value
                        else:
                            active.pop(column, None)
                    column += span
                rows.append(row)
            result.append("<table>\n" + "\n".join(
                "<tr>" + "".join(
                    f'<td rowspan="{cell["rowspan"]}" colspan="{cell["colspan"]}">{escape(cell["text"]).replace(chr(10), "<br>")}</td>'
                    for cell in row
                ) + "</tr>" for row in rows
            ) + "\n</table>")
            continue
        parts = []
        for element in item._p.iter():
            if element.tag == qn("w:t") and element.text:
                parts.append(element.text)
            elif element.tag == qn("w:tab"):
                parts.append("\t")
            elif element.tag == qn("w:br"):
                parts.append("\n")
            elif element.tag == qn("a:blip"):
                rid = element.get(qn("r:embed"))
                part = document.part.related_parts.get(rid)
                url = image_urls.get(str(part.partname).lstrip("/")) if part else None
                if url:
                    parts.append(f"\n\n![Hình trong tài liệu]({url})\n\n")
        text = "".join(parts).strip()
        if not text:
            continue
        style = item.style.name if item.style else ""
        if style.startswith("Heading ") and style[8:].isdigit():
            text = "#" * min(6, max(1, int(style[8:]))) + " " + text
        result.append(text)
    return "\n\n".join(result)


def pptx_markdown(data: bytes, images) -> str:
    from pptx import Presentation
    from pptx.oxml.ns import qn
    image_urls = {image.source_name: image.url for image in images if image.source_name}
    parts = []
    for number, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        parts.append(f"<!-- bdc-page:{number} -->\n\n## Slide {number}")

        def shapes(items):
            for shape in sorted(items, key=lambda item: (item.top, item.left)):
                if hasattr(shape, "shapes"):
                    yield from shapes(shape.shapes)
                else:
                    yield shape

        for shape in shapes(slide.shapes):
            if shape.has_chart:
                raise ValueError("PPTX charts require PDF export for visual preprocessing")
            if shape.has_table:
                rows = []
                for row in shape.table.rows:
                    values = []
                    for cell in row.cells:
                        if cell.is_spanned:
                            continue
                        values.append(f'<td rowspan="{cell.span_height}" colspan="{cell.span_width}">{escape(cell.text).replace(chr(10), "<br>")}</td>')
                    rows.append("<tr>" + "".join(values) + "</tr>")
                parts.append("<table>\n" + "\n".join(rows) + "\n</table>")
            elif shape.has_text_frame and shape.text.strip():
                parts.append(shape.text.strip())
            for blip in shape._element.xpath(".//a:blip"):
                rid = blip.get(qn("r:embed"))
                image_part = slide.part.related_part(rid) if rid else None
                url = image_urls.get(str(image_part.partname).lstrip("/")) if image_part else None
                if url:
                    parts.append(f"![Hình trong slide {number}]({url})")
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append("Ghi chú giảng viên:\n" + notes)
    return "\n\n".join(parts)

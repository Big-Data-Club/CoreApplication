"""Structure-preserving retrieval units; never rewrite source values with an LLM."""
from dataclasses import dataclass
from html.parser import HTMLParser
import re


@dataclass
class MarkdownBlock:
    text: str
    kind: str
    page: int | None
    headings: tuple[str, ...]


def cells(line: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _separator(line: str) -> bool:
    return "|" in line and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells(line))


def markdown_blocks(text: str):
    """Keep fences, tables and generated figure descriptions out of prose splitting."""
    lines = text.splitlines()
    headings: list[tuple[int, str]] = []
    page = None
    paragraph: list[str] = []
    index = 0

    def block(body, kind="text"):
        return MarkdownBlock("\n".join(body).strip(), kind, page, tuple(title for _, title in headings))

    while index < len(lines):
        line = lines[index]
        marker = re.fullmatch(r"\s*<!-- bdc-page:([1-9]\d*) -->\s*", line)
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        table = index + 1 < len(lines) and "|" in line and _separator(lines[index + 1])
        html_table = bool(re.match(r"\s*<table\b", line, re.I))
        figure = line.startswith('<figure data-bdc-description="generated">')
        if not line.strip() or marker or heading or fence or table or html_table or figure:
            if paragraph:
                yield block(paragraph)
                paragraph = []
            if marker:
                page = int(marker.group(1))
                # A page marker is location metadata, not a curriculum heading.
            elif heading:
                level = len(heading.group(1))
                title = heading.group(2)
                if not re.fullmatch(r"Trang \d+", title):
                    headings = [(depth, label) for depth, label in headings if depth < level]
                    headings.append((level, title))
            elif fence or html_table or figure:
                body = [line]
                index += 1
                closed_inline = html_table and "</table>" in line.lower() or figure and "</figure>" in line
                while not closed_inline and index < len(lines):
                    current = lines[index]
                    body.append(current)
                    index += 1
                    if fence and re.fullmatch(r"\s*" + re.escape(fence.group(1)[0]) + "{" + str(len(fence.group(1))) + r",}\s*", current):
                        break
                    if html_table and "</table>" in current.lower() or figure and "</figure>" in current:
                        break
                yield block(body, "code" if fence else "table" if html_table else "figure")
                continue
            elif table:
                body = [line, lines[index + 1]]
                index += 2
                while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                    body.append(lines[index])
                    index += 1
                yield block(body, "table")
                continue
        else:
            paragraph.append(line)
        index += 1
    if paragraph:
        yield block(paragraph)


def table_segments(text: str, max_chars: int) -> list[str]:
    """Repeat headers; a row or merged-cell HTML table is an indivisible unit."""
    lines = text.splitlines()
    if text.lstrip().lower().startswith("<table"):
        return html_table_segments(text, max_chars)
    if len(lines) < 2 or not _separator(lines[1]):
        return [text]  # HTML preserves rowspan/colspan; don't guess a flat table.
    header = "\n".join(lines[:2])
    rows = []
    segments = []
    size = len(header)
    for row in lines[2:]:
        if rows and size + len(row) + 1 > max_chars:
            segments.append(header + "\n" + "\n".join(rows))
            rows = []
            size = len(header)
        rows.append(row)
        size += len(row) + 1
    segments.append(header + ("\n" + "\n".join(rows) if rows else ""))
    return segments


def html_table_segments(text: str, max_chars: int) -> list[str]:
    """Keep rowspan-connected row groups together and repeat declared headers."""
    class Rows(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.rows, self.current, self.tags = [], None, []
            self.depth, self.in_head, self.span = 0, False, 1

        def handle_starttag(self, tag, attrs):
            if tag == "table":
                self.depth += 1
                if self.depth > 1:
                    raise ValueError("Nested tables require layout review")
            if tag == "thead":
                self.in_head = True
            if tag == "tr":
                if self.current is not None:
                    raise ValueError("Incomplete HTML table row")
                self.current, self.tags, self.span = [], [], 1
            if self.current is not None:
                self.current.append(self.get_starttag_text())
                if tag in {"td", "th"}:
                    self.tags.append(tag)
                    span = int(dict(attrs).get("rowspan", "1"))
                    if span < 1:
                        raise ValueError("Invalid table rowspan")
                    self.span = max(self.span, span)

        def handle_endtag(self, tag):
            if self.current is not None:
                self.current.append(f"</{tag}>")
            if tag == "tr":
                if self.current is None:
                    raise ValueError("Invalid table row")
                self.rows.append(("".join(self.current), self.span,
                                  self.in_head or bool(self.tags) and all(tag == "th" for tag in self.tags)))
                self.current = None
            if tag == "thead":
                self.in_head = False
            if tag == "table":
                self.depth -= 1

        def handle_data(self, data):
            if self.current is not None:
                self.current.append(data)

        def handle_entityref(self, name):
            self.handle_data(f"&{name};")

        def handle_charref(self, name):
            self.handle_data(f"&#{name};")

    parsed = Rows()
    parsed.feed(text)
    if parsed.current is not None or parsed.depth != 0 or not parsed.rows:
        raise ValueError("Incomplete HTML table")
    header_count = 0
    for _, _, header in parsed.rows:
        if not header:
            break
        header_count += 1
    # Word may not declare a header; never guess that its first data row is one.
    headers = [row for row, _, _ in parsed.rows[:header_count]]
    body = parsed.rows[header_count:]
    if any(index + span > header_count for index, (_, span, _) in enumerate(parsed.rows[:header_count])):
        return [text]  # A header merged into body cannot be repeated independently.
    groups, group, end = [], [], -1
    for index, (row, span, _) in enumerate(body):
        end = max(end, index + span - 1)
        if end >= len(body):
            raise ValueError("Table rowspan extends beyond its source rows")
        group.append(row)
        if index == end:
            groups.append("\n".join(group))
            group = []
    caption = re.search(r"<caption\b[^>]*>[\s\S]*?</caption\s*>", text, re.I)
    prefix = "<table>\n" + (caption.group(0) + "\n" if caption else "") + "\n".join(headers) + ("\n" if headers else "")
    segments, current = [], []
    size = len(prefix) + len("\n</table>")
    for group in groups:
        if current and size + len(group) + 1 > max_chars:
            segments.append(prefix + "\n".join(current) + "\n</table>")
            current, size = [], len(prefix) + len("\n</table>")
        current.append(group)
        size += len(group) + 1
    if current or not segments:
        segments.append(prefix + "\n".join(current) + "\n</table>")
    return segments


def pack_prose(blocks, max_chars: int):
    """Avoid one vector per short PDF line; never merge pages or block types."""
    pending = None
    for block in blocks:
        prefix_size = len(" > ".join(block.headings)) + 3 if block.headings else 0
        if block.kind != "text":
            if pending:
                yield pending
                pending = None
            yield block
        elif pending and pending.page == block.page and pending.headings == block.headings and len(pending.text) + len(block.text) + 2 + prefix_size <= max_chars:
            pending.text += "\n\n" + block.text
        else:
            if pending:
                yield pending
            pending = block
    if pending:
        yield pending

"""Native PDF extraction with table exclusion and coordinate-backed reading order."""


class TableLayoutNeedsOCR(ValueError):
    """Native cell geometry is ambiguous; don't fabricate merged-cell values."""


def _cell(value):
    # Escape cell syntax without changing its values or filling merged blanks.
    return (value or "").replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def table_markdown(table):
    rows = table.extract()
    if not rows or table.col_count < 2:
        return ""
    header = table.header
    names = list(header.names)
    if not names or len(names) != table.col_count:
        raise ValueError("PDF table header does not match its columns")
    body = rows if header.external else rows[1:]
    if any(len(row) != table.col_count for row in body):
        raise ValueError("PDF table rows do not match their columns")
    # Native extraction exposes ambiguous/merged cells as None. Ask for
    # visual transcription rather than inventing repeated values.
    if any(value is None for row in rows for value in row):
        raise TableLayoutNeedsOCR("Merged PDF cells require visual transcription")
    line = lambda row: "| " + " | ".join(_cell(value) for value in row) + " |"
    return "\n".join([line(names), line(["---"] * table.col_count), *(line(row) for row in body)])


def page_markdown(page):
    import pymupdf
    info = page.get_text("dict", sort=True)
    # Keep finder alive until table data is serialized (it owns cell lifetimes).
    finder = page.find_tables()
    tables = []
    for table in finder.tables:
        text = table_markdown(table)
        if text:
            bbox = pymupdf.Rect(table.bbox)
            if table.header.external:
                bbox |= pymupdf.Rect(table.header.bbox)
            tables.append((bbox, text))
    sizes = [span.get("size", 0) for block in info.get("blocks", [])
             for line in block.get("lines", []) for span in line.get("spans", []) if span.get("size")]
    body_size = sorted(sizes)[len(sizes) // 2] if sizes else 12
    items = [(tuple(bbox), text) for bbox, text in tables]
    for block in info.get("blocks", []):
        if block.get("type") != 0:
            continue
        kept = []
        for line in block.get("lines", []):
            rect = pymupdf.Rect(line["bbox"])
            # Exclude only fully covered lines. A partially overlapping line
            # might contain a caption outside the table and must not disappear.
            if any(bbox.contains(rect) for bbox, _ in tables):
                continue
            spans = line.get("spans", [])
            text = "".join(span.get("text", "") for span in spans).strip()
            if not text:
                continue
            size = max((span.get("size", 0) for span in spans), default=0)
            if size >= body_size * 1.4 and len(text) < 120:
                text = "### " + text
            kept.append(text)
        if kept:
            items.append((tuple(block["bbox"]), "\n".join(kept)))
    # Read columns top-to-bottom when blocks occupy disjoint left/right bands.
    # Full-width headings/tables form separators so unrelated columns don't mix.
    width = page.rect.width
    pending = []
    ordered = []

    def flush():
        if not pending:
            return
        left = [item for item in pending if item[0][2] <= width * .55]
        right = [item for item in pending if item[0][0] >= width * .45]
        if left and right and len(left) + len(right) == len(pending) and not set(id(item) for item in left) & set(id(item) for item in right):
            ordered.extend(sorted(left, key=lambda item: item[0][1]) + sorted(right, key=lambda item: item[0][1]))
        else:
            ordered.extend(sorted(pending, key=lambda item: (item[0][1], item[0][0])))
        pending.clear()

    for item in sorted(items, key=lambda item: (item[0][1], item[0][0])):
        if item[0][2] - item[0][0] > width * .65:
            flush()
            ordered.append(item)
        else:
            pending.append(item)
    flush()
    return "\n\n".join(text for _, text in ordered)

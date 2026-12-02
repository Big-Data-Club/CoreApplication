import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest

from app.services.chunker import MarkdownChunker, build_hierarchical_chunks
from app.services.pdf_layout import page_markdown
from app.services.office_structure import docx_markdown


def test_tables_keep_rows_headers_units_and_escaped_values():
    rows = [f"| experiment-{i} | {i}.25 ms | A\\|B |" for i in range(12)]
    chunks = MarkdownChunker(chunk_size=160, overlap=0).chunk_bytes(
        ("# Results\n\n| Name | Latency | Group |\n| --- | --- | --- |\n" + "\n".join(rows)).encode()
    )
    assert len(chunks) > 1
    assert all(chunk.block_type == "table" for chunk in chunks)
    assert all("| Name | Latency | Group |\n| --- | --- | --- |" in chunk.text for chunk in chunks)
    assert all(chunk.heading_path == ("Results",) for chunk in chunks)
    assert [line for chunk in chunks for line in chunk.text.splitlines() if line.startswith("| experiment-")] == rows


def test_pdf_page_markers_and_short_source_passages_survive_parent_hydration():
    chunks = MarkdownChunker().chunk_bytes(b"<!-- bdc-page:2 -->\n## Trang 2\n\n# Return\n\nG = 12.\n\n<!-- bdc-page:3 -->\n\nG = 19.")
    assert [chunk.page_number for chunk in chunks] == [2, 3]
    assert "12" in chunks[0].text and "19" not in chunks[0].text
    parents = build_hierarchical_chunks(chunks)
    assert len(parents) == 2


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_code_is_atomic_and_images_inside_code_never_call_vlm(fence):
    describe = AsyncMock()
    code = f"{fence}python\n# not a heading\n![do not fetch](https://example.test/private)\nprint('x')\n{fence}"
    chunks = asyncio.run(MarkdownChunker(chunk_size=20).chunk_async(code, describe))
    describe.assert_not_awaited()
    assert len(chunks) == 1 and chunks[0].text == code
    assert chunks[0].block_type == "code"
    assert "oversized_atomic_block" in chunks[0].quality_flags


def test_html_table_spans_are_not_flattened_or_split():
    table = '<table>\n<tr><td rowspan="2">R</td><td>A</td></tr>\n<tr><td>B</td></tr>\n</table>'
    chunks = MarkdownChunker(chunk_size=40).chunk_bytes(table.encode())
    assert len(chunks) == 1 and chunks[0].text == table


def test_image_descriptions_are_bounded_deduplicated_and_separate_from_source_prose():
    active = peak = calls = 0
    async def describe(url, alt):
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.001)
        active -= 1
        return "Visible chart labels: X = episode, Y = reward; numeric values are illegible."
    images = "\n\n".join(f"![chart](https://example.test/{i % 6}.png)" for i in range(12))
    chunks = asyncio.run(MarkdownChunker().chunk_async("A verified source statement.\n\n" + images, describe))
    assert calls == 6 and peak <= 3
    figures = [chunk for chunk in chunks if chunk.block_type == "figure"]
    assert len(figures) == 12
    assert all("ai_generated_description" in chunk.quality_flags for chunk in figures)
    assert "Visible chart" not in chunks[0].text


@pytest.mark.parametrize("description", ["", "chart", "[Hình ảnh chưa được mô tả]"])
def test_image_fallback_is_not_accepted_as_success(description):
    with pytest.raises(ValueError, match="description unavailable"):
        asyncio.run(MarkdownChunker().chunk_async("![chart](https://example.test/figure.png)", AsyncMock(return_value=description)))


def test_native_pdf_table_values_appear_once_in_correct_cells():
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((40, 40), "Measured performance", fontsize=18)
    for x in (40, 200, 350):
        page.draw_line((x, 100), (x, 190))
    for y in (100, 130, 160, 190):
        page.draw_line((40, y), (350, y))
    for row, values in enumerate([("Algorithm", "Time (ms)"), ("HARMOS", "12.5"), ("PPO", "19.0")]):
        for x, value in zip((45, 205), values):
            page.insert_text((x, 120 + row * 30), value)
    markdown = page_markdown(page)
    assert "| Algorithm | Time (ms) |" in markdown
    assert "| HARMOS | 12.5 |" in markdown
    assert markdown.count("HARMOS") == 1
    assert markdown.count("19.0") == 1
    document.close()


def test_word_preserves_paragraph_table_order_and_merged_cells():
    from docx import Document
    document = Document()
    document.add_paragraph("Before table")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Group"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).merge(table.cell(1, 1)).text = "Merged source cell"
    document.add_paragraph("After table")
    stream = io.BytesIO()
    document.save(stream)
    markdown = docx_markdown(stream.getvalue(), [])
    assert markdown.index("Before table") < markdown.index("<table>") < markdown.index("After table")
    assert 'colspan="2"' in markdown
    assert markdown.count("Merged source cell") == 1


def test_strict_vlm_does_not_return_alt_text_when_disabled(monkeypatch):
    from app.core import vlm
    monkeypatch.setattr(vlm, "settings", SimpleNamespace(vlm_enabled=False))
    with pytest.raises(ValueError, match="disabled"):
        asyncio.run(vlm.describe_image_url("https://example.test/image.png", alt_text="An illustration", require_description=True))


def test_index_failure_retains_sanitized_gateway_failure_stage(monkeypatch):
    from app.core import vlm
    from app.core.llm_gateway.errors import ContextLengthError
    monkeypatch.setattr(vlm, "settings", SimpleNamespace(vlm_enabled=True))
    monkeypatch.setattr(vlm, "_vlm_cache", {})
    monkeypatch.setattr(vlm, "_fetch_image_base64", AsyncMock(return_value=("fixture-b64", "image/png")))
    monkeypatch.setattr(vlm, "_call_vlm", AsyncMock(side_effect=ContextLengthError("private provider payload")))
    async def describe(url, alt):
        return await vlm.describe_image_url(url, alt_text=alt, require_description=True)
    with pytest.raises(ValueError, match="description unavailable") as raised:
        asyncio.run(MarkdownChunker().chunk_async("![chart](https://example.test/figure.png)", describe))
    cause = raised.value.__cause__
    assert str(cause) == "Image evidence failed at gateway (ContextLengthError)"
    assert cause.__suppress_context__
    assert "private" not in str(cause)


def test_indexing_does_not_fall_back_to_flattened_pdf_after_conversion_failure(monkeypatch):
    from app.services.auto_index_service import AutoIndexService
    monkeypatch.setattr("app.services.file_to_markdown.convert_to_markdown", AsyncMock(side_effect=ValueError("OCR failed")))
    with pytest.raises(ValueError, match="refusing lossy"):
        asyncio.run(AutoIndexService()._extract_text_and_chunks(b"pdf", "pdf", 12, "https://example.test/file.pdf"))


def test_pdf_two_column_reading_order_is_not_interleaved():
    document = pymupdf.open()
    page = document.new_page(width=600, height=800)
    for x, y, text in [(320, 100, "Right first"), (320, 130, "Right second"), (40, 100, "Left first"), (40, 130, "Left second")]:
        page.insert_text((x, y), text)
    markdown = page_markdown(page)
    assert markdown.index("Left first") < markdown.index("Left second") < markdown.index("Right first") < markdown.index("Right second")
    document.close()


def test_pdf_conversion_to_chunks_preserves_actual_pages_without_network(monkeypatch):
    from app.services import file_to_markdown as converter
    document = pymupdf.open()
    for number in (1, 2):
        document.new_page().insert_text((40, 80), f"Page {number}: a sufficiently long verified academic source paragraph.")
    monkeypatch.setattr(converter, "settings", SimpleNamespace(vlm_enabled=False))
    converted = asyncio.run(converter.convert_to_markdown(document.tobytes(), "pdf", "test"))
    chunks = asyncio.run(MarkdownChunker().chunk_async(converted.markdown))
    assert [chunk.page_number for chunk in chunks] == [1, 2]
    assert "Page 2:" not in chunks[0].text
    document.close()


def test_vector_figures_are_rendered_without_mistaking_table_grids_for_figures(monkeypatch):
    from app.services import image_extractor
    upload = AsyncMock(return_value="/files/test-figure.png")
    monkeypatch.setattr(image_extractor, "upload_bytes", upload)
    document = pymupdf.open()
    page = document.new_page()
    page.draw_circle((160, 180), 80)
    page.draw_line((80, 180), (240, 180))
    images = asyncio.run(image_extractor.extract_pdf_images(document.tobytes(), "test"))
    assert len(images) == 1 and images[0].page_number == 1
    assert upload.await_count == 1
    document.close()


def test_scanned_page_cannot_be_reported_as_success_when_ocr_is_disabled(monkeypatch):
    from app.services import file_to_markdown as converter
    document = pymupdf.open()
    page = document.new_page()
    page.draw_circle((160, 180), 80)
    monkeypatch.setattr(converter, "extract_pdf_images", AsyncMock(return_value=[]))
    monkeypatch.setattr(converter, "settings", SimpleNamespace(vlm_enabled=False))
    with pytest.raises(ValueError, match="OCR did not complete"):
        asyncio.run(converter.convert_to_markdown(document.tobytes(), "pdf", "test"))
    document.close()


def test_word_vertical_merge_preserves_rowspan():
    from docx import Document
    document = Document()
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).merge(table.cell(2, 0)).text = "All rows"
    stream = io.BytesIO()
    document.save(stream)
    markdown = docx_markdown(stream.getvalue(), [])
    assert 'rowspan="3"' in markdown
    assert markdown.count("All rows") == 1


def test_pptx_tables_and_source_slide_numbers_survive_conversion():
    from pptx import Presentation
    from pptx.util import Inches
    from app.services.office_structure import pptx_markdown
    presentation = Presentation()
    for number in (1, 2):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        table = slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(4), Inches(2)).table
        table.cell(0, 0).text = "Algorithm"
        table.cell(0, 1).text = "Time"
        table.cell(1, 0).text = f"Experiment {number}"
        table.cell(1, 1).text = "12.5 ms"
    stream = io.BytesIO()
    presentation.save(stream)
    chunks = MarkdownChunker().chunk_bytes(pptx_markdown(stream.getvalue(), []).encode())
    assert [chunk.page_number for chunk in chunks] == [1, 2]
    assert all(chunk.block_type == "table" for chunk in chunks)


def test_xlsx_preserves_formulas_and_rejects_silent_row_truncation():
    from openpyxl import Workbook
    from app.services.file_to_markdown import _xlsx_to_markdown
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Value", "Formula"])
    sheet.append([12.5, "=A2*2"])
    stream = io.BytesIO()
    workbook.save(stream)
    assert "=A2*2" in asyncio.run(_xlsx_to_markdown(stream.getvalue())).markdown
    for number in range(1000):
        sheet.append([number, "observed"])
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ValueError, match="split it"):
        asyncio.run(_xlsx_to_markdown(stream.getvalue()))


def test_incomplete_visual_completions_are_not_indexable():
    from app.core.vlm import visual_response_text
    with pytest.raises(ValueError, match="did not finish"):
        visual_response_text(SimpleNamespace(content="Half of a table", raw={"choices": [{"finish_reason": "length"}]}))
    assert visual_response_text(SimpleNamespace(content="Complete transcription", raw={"choices": [{"finish_reason": "stop"}]})) == "Complete transcription"


def test_generated_figure_descriptions_cannot_create_graph_concepts(monkeypatch):
    from app.services.auto_index_service import AutoIndexService
    from app.services.chunker import DocumentChunk
    gateway = AsyncMock()
    monkeypatch.setattr("app.services.auto_index_service.chat_complete_json", gateway)
    figure = DocumentChunk(text="A detailed generated chart explanation. " * 10, index=0, source_type="document", block_type="figure")
    assert asyncio.run(AutoIndexService()._batch_extract_nodes([figure], figure.text, "pdf", "en")) == ([], [])
    gateway.assert_not_awaited()


def test_mistral_mode_uses_document_ocr_gateway_binding(monkeypatch):
    from app.services import file_to_markdown as converter
    document = pymupdf.open()
    document.new_page().insert_text((40, 80), "This is a long native text page, which strict Mistral mode should still OCR.")
    gateway = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(
        content="| Name | Time |\n| --- | --- |\n| HARMOS | 12.5 ms |", raw={}, model=SimpleNamespace(model_name="mistral-ocr-latest"))))
    monkeypatch.setattr(converter, "extract_pdf_images", AsyncMock(return_value=[]))
    monkeypatch.setattr(converter, "settings", SimpleNamespace(vlm_enabled=True, document_ocr_mode="mistral"))
    monkeypatch.setattr("app.core.llm_gateway.get_gateway", lambda: gateway)
    converted = asyncio.run(converter.convert_to_markdown(document.tobytes(), "pdf", "test"))
    assert converted.ocr_pages == 1 and "12.5 ms" in converted.markdown
    request = gateway.chat.await_args.args[0]
    assert request.task == "document_ocr"
    assert request.messages[0]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    document.close()


def test_ocr_preflight_budget_is_checked_before_any_paid_call(monkeypatch):
    from app.services import file_to_markdown as converter
    document = pymupdf.open()
    for _ in range(3):
        document.new_page().insert_text((40, 80), "A native page with a sufficiently detailed text layer for this fixture.")
    call = AsyncMock(return_value="Transcribed source")
    monkeypatch.setattr(converter, "_OCR_MAX_PAGES", 2)
    monkeypatch.setattr(converter, "_vlm_ocr_pdf_page_from_bytes", call)
    monkeypatch.setattr(converter, "extract_pdf_images", AsyncMock(return_value=[]))
    monkeypatch.setattr(converter, "settings", SimpleNamespace(vlm_enabled=True, document_ocr_mode="mistral"))
    with pytest.raises(ValueError, match="split it"):
        asyncio.run(converter.convert_to_markdown(document.tobytes(), "pdf", "test"))
    call.assert_not_awaited()
    document.close()


def test_html_ocr_tables_repeat_declared_headers_and_keep_rowspan_groups():
    from app.services.structured_markdown import table_segments
    table = '<table><caption>Measured time (ms)</caption><tr><th>Name</th><th>Value</th></tr>'
    for index in range(8):
        table += f'<tr><td rowspan="2">Experiment {index}</td><td>{index}.5</td></tr><tr><td>{index}.7</td></tr>'
    table += '</table>'
    chunks = table_segments(table, 270)
    assert len(chunks) > 1
    assert all('<th>Name</th>' in chunk and 'Measured time (ms)' in chunk for chunk in chunks)
    for index in range(8):
        matching = [chunk for chunk in chunks if f'Experiment {index}' in chunk]
        assert len(matching) == 1
        assert f'{index}.5' in matching[0] and f'{index}.7' in matching[0]


def test_embedding_passages_cannot_be_silently_truncated(monkeypatch):
    from app.core import embeddings
    calls = []
    def tokenize(texts, **kwargs):
        calls.append(kwargs)
        return {"input_ids": [list(range(len(text))) for text in texts]}
    monkeypatch.setattr(embeddings, "get_embed_model", lambda: SimpleNamespace(tokenizer=tokenize, max_seq_length=10))
    embeddings._validate_passages_sync(["short"])
    with pytest.raises(ValueError, match="embedding token budget"):
        embeddings._validate_passages_sync(["source table exceeds model context"])
    assert all(call["truncation"] is False and call["add_special_tokens"] is True for call in calls)


def _picture_pdf(count=7, repeat=False, pages=1):
    document = pymupdf.open()
    for _ in range(pages):
        page = document.new_page()
        for index in range(count):
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100))
            pix.clear_with(40 if repeat else index * 30)
            x, y = 20 + (index % 3) * 180, 20 + (index // 3) * 180
            page.insert_image(pymupdf.Rect(x, y, x + 100, y + 100), stream=pix.tobytes("png"))
    data = document.tobytes()
    document.close()
    return data


def test_seven_figures_use_a_bounded_page_composite_instead_of_failing(monkeypatch):
    from app.services import image_extractor
    upload = AsyncMock(return_value="/files/composite.png")
    monkeypatch.setattr(image_extractor, "upload_bytes", upload)
    images = asyncio.run(image_extractor.extract_pdf_images(_picture_pdf(), "test"))
    assert len(images) == 1
    assert images[0].page_composite and images[0].page_number == 1
    assert images[0].width * images[0].height <= 2_510_000
    assert "Toàn trang 1" in images[0].caption_hint
    assert upload.await_count == 1


def test_repeated_pdf_resource_is_not_counted_as_seven_independent_images(monkeypatch):
    from app.services import image_extractor
    monkeypatch.setattr(image_extractor, "upload_bytes", AsyncMock(return_value="/files/figure.png"))
    images = asyncio.run(image_extractor.extract_pdf_images(_picture_pdf(repeat=True), "test"))
    assert len(images) == 1 and not images[0].page_composite


def test_pdf_more_than_128_pages_keeps_all_figure_page_references(monkeypatch):
    from app.services import image_extractor
    upload = AsyncMock(return_value="/files/figure.png")
    monkeypatch.setattr(image_extractor, "upload_bytes", upload)
    images = asyncio.run(image_extractor.extract_pdf_images(_picture_pdf(count=1, pages=129), "test"))
    assert len(images) == upload.await_count == 129
    assert [image.page_number for image in images] == list(range(1, 130))


def test_more_than_128_figures_are_processed_by_the_bounded_description_pool():
    describe = AsyncMock(return_value="Observed chart axes and labels, with unreadable numbers identified.")
    source = "\n\n".join(f"![chart](https://example.test/{number}.png)" for number in range(129))
    chunks = asyncio.run(MarkdownChunker().chunk_async(source, describe))
    assert len(chunks) == describe.await_count == 129

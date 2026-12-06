"""Long logic clauses remain complete and mapped to their graph nodes."""
import asyncio
import os

import pytest

from app.services.studio.browser_renderer import browser_page, render_pdf, screenshot_qa
from app.services.studio.html_renderer import render_html
from app.services.studio.plan_schema import VisualSpec
from app.services.studio.storyboard import compile_storyboard
from tests.test_studio_media import lesson

pytestmark = pytest.mark.skipif(os.environ.get("STUDIO_RENDER_SMOKE") != "1", reason="Requires Chromium")
CLAUSES = [
    "C1: ¬person(x)∨pompeian(x)",
    "C10: pompeian(Marcus)",
    "C8: tryassassinate(Marcus,Caesar)→¬loyalto(Marcus,Caesar)",
    "C12: tryassassinate(Marcus,Caesar)",
]


def logic_lesson(kind):
    plan = lesson()
    section = plan.sections[0]
    section.title = "Suy luận với các mệnh đề"
    section.narration = "Theo dõi các mệnh đề và quan hệ giữa các nút trong sơ đồ."
    section.slide_bullets = ["Đối chiếu từng mệnh đề."]
    section.visual_type = kind
    labels = [*CLAUSES, "Kết hợp", "Kiểm tra", "Kết luận"] if kind == "algorithm_tree" else CLAUSES
    section.visual_spec = VisualSpec(
        nodes=[{"id": f"n{i}", "label": label} for i, label in enumerate(labels)],
        edges=[{"source": f"n{i}", "target": f"n{i+1}"} for i in range(len(labels)-1)],
    )
    return plan


@pytest.mark.parametrize("aspect,resolution", [("16:9", "1080p"), ("16:9", "720p"), ("9:16", "1080p")])
@pytest.mark.parametrize("kind", ["flow", "algorithm_tree"])
def test_logic_clauses_use_readable_key_without_losing_graph(aspect, resolution, kind, tmp_path):
    async def run():
        board = compile_storyboard(logic_lesson(kind), {"aspect_ratio": aspect, "resolution": resolution}, video=True)
        original = board.model_dump()
        pdf, report = await render_pdf(board, render_html(board), tmp_path)
        assert pdf.startswith(b"%PDF") and report["passed"]
        async with browser_page(board, render_html(board, video=True)) as page:
            assert (await screenshot_qa(page, board, tmp_path / "video"))["passed"]
            await page.evaluate("window.seekScene(0, 1)")
            assert await page.locator('.node-detail span').all_text_contents() == [n.label for n in board.scenes[0].visual_spec.nodes]
            assert await page.locator('[data-node-boundary]').count() == len(board.scenes[0].visual_spec.nodes)
            for clause in ("C1", "C10", "C8", "C12"):
                assert clause in await page.locator('.node-label span').all_text_contents()
            assert not await page.evaluate("window.inspectLayout()")
            await page.evaluate("window.originalNodeKey=document.querySelector('.node-key')")
            assert await page.locator('svg path[marker-end]').count() == len(board.scenes[0].visual_spec.edges)
            await page.evaluate("window.seekScene(0, .2)")
            assert await page.evaluate("window.originalNodeKey===document.querySelector('.node-key')")
            assert await page.locator('.node-detail span').all_text_contents() == [n.label for n in board.scenes[0].visual_spec.nodes]
        assert board.model_dump() == original
    asyncio.run(run())


def test_short_labels_stay_in_nodes_and_duplicate_codes_get_unique_references():
    async def run():
        for labels, fallback in [(["C1: p", "C2: q"], False), ([CLAUSES[2], CLAUSES[2], '<img src=x onerror=alert(1)>'], True)]:
            plan = logic_lesson("flow")
            plan.sections[0].visual_spec = VisualSpec(nodes=[{"id": f"n{i}", "label": text} for i, text in enumerate(labels)])
            board = compile_storyboard(plan, {})
            async with browser_page(board, render_html(board)) as page:
                await page.evaluate("window.seekScene(0, 1)")
                assert not await page.evaluate("window.inspectLayout()")
                if fallback:
                    assert await page.locator('.node-detail span').all_text_contents() == labels
                    refs = await page.locator('.node-label span').all_text_contents()
                    assert len(set(refs)) == len(labels)
                    assert await page.locator('.node-key img').count() == 0
                else:
                    assert await page.locator('.node-key').count() == 0
                    assert await page.locator('.node-label span').all_text_contents() == labels
    asyncio.run(run())

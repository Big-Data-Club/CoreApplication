"""Real-browser regression for readable Vietnamese points and bounded recovery."""
import asyncio
import os

import pytest

from app.services.studio.browser_renderer import browser_page, render_pdf, screenshot_qa
from app.services.studio.html_renderer import render_html
from app.services.studio.storyboard import compile_storyboard
from tests.test_studio_media import lesson

pytestmark = pytest.mark.skipif(os.environ.get("STUDIO_RENDER_SMOKE") != "1", reason="Requires Chromium")
POINT = "Giá trị lá = hàm đánh giá hoặc kết quả cuối."


def text_lesson():
    plan = lesson()
    section = plan.sections[0]
    section.title = "Giá trị tại các nút trong cây tìm kiếm"
    section.slide_bullets = [
        POINT,
        "Ở mỗi nút, xét giá trị của các trạng thái tiếp theo để chọn nước đi phù hợp với lượt hiện tại.",
        "Kết quả cuối được truyền ngược lên cây; cần phân biệt giá trị đã biết với giá trị do hàm đánh giá ước lượng.",
    ]
    return plan


@pytest.mark.parametrize("aspect,resolution", [("16:9", "1080p"), ("16:9", "720p"), ("9:16", "1080p")])
@pytest.mark.parametrize("theme", ["google", "nvidia"])
def test_points_reflow_in_pdf_and_video_without_text_loss(aspect, resolution, theme, tmp_path):
    async def run():
        board = compile_storyboard(text_lesson(), {"aspect_ratio": aspect, "resolution": resolution}, video=True)
        original = board.model_dump()
        pdf, qa = await render_pdf(board, render_html(board, theme), tmp_path)
        assert pdf.startswith(b"%PDF") and qa["passed"]
        async with browser_page(board, render_html(board, theme, video=True)) as page:
            report = await screenshot_qa(page, board, tmp_path / "video")
            assert report["passed"]
            await page.evaluate("window.seekScene(0, 1)")
            assert await page.locator('[data-safe="point"]').all_text_contents() == board.scenes[0].points
            fonts = await page.locator('[data-safe="point"]').evaluate_all("els=>els.map(e=>parseFloat(getComputedStyle(e).fontSize))")
            expected = round((30 if aspect == "9:16" else 32) * board.video.width / (1080 if aspect == "9:16" else 1920))
            assert all(size == expected for size in fonts)
            assert await page.locator("aside").evaluate("el=>Boolean(el.style.flex)")
            assert not await page.evaluate("window.inspectLayout()")
            layout = await page.locator('.scene').get_attribute('data-notes-layout')
            await page.evaluate("window.seekScene(0, .2)")
            assert await page.locator('.scene').get_attribute('data-notes-layout') == layout
        assert board.model_dump() == original
    asyncio.run(run())


def test_unreadable_scene_is_still_rejected_after_bounded_reflow(tmp_path):
    async def run():
        plan = text_lesson()
        plan.sections[0].slide_bullets = ["W" * 120] * 3
        board = compile_storyboard(plan, {})
        async with browser_page(board, render_html(board)) as page:
            with pytest.raises(ValueError, match="Layout QA failed"):
                await screenshot_qa(page, board, tmp_path)
            assert await page.locator('[data-safe="point"]').all_text_contents() == ["W" * 120] * 3
    asyncio.run(run())

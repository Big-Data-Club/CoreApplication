"""Local audio transcription keeps real speech and timestamps without API calls."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import video_index_service as video


@pytest.mark.asyncio
async def test_extracts_lossless_mono_audio_before_transcribing(monkeypatch, tmp_path):
    def ffmpeg(command, **kwargs):
        assert command[:3] == ["ffmpeg", "-y", "-nostdin"]
        assert command[command.index("-map") + 1] == "0:a:0"
        assert command[command.index("-ar") + 1] == "16000"
        assert command[command.index("-ac") + 1] == "1"
        assert command[command.index("-c:a") + 1] == "flac"
        Path(command[-1]).write_bytes(b"test audio")
    model = Mock()
    model.transcribe.return_value = (iter([SimpleNamespace(text=" MPI Scatterv ", start=3.5, end=7.5)]),
                                    SimpleNamespace(language="vi"))
    monkeypatch.setattr(video, "_run", ffmpeg)
    monkeypatch.setattr(video, "_get_whisper_model", AsyncMock(return_value=model))
    result = await video.VideoIndexService()._transcribe(tmp_path / "video.mp4", tmp_path)
    assert result == {"language": "vi", "segments": [{"text": "MPI Scatterv", "start": 3.5, "end": 7.5}]}
    assert model.transcribe.call_args.kwargs["vad_filter"] is True


@pytest.mark.asyncio
async def test_transcript_remains_usable_when_optional_visuals_return_nothing(monkeypatch):
    service = video.VideoIndexService()
    paths = []
    def probe(path):
        paths.append(path)
        return 30
    monkeypatch.setattr(video, "_probe_duration", probe)
    monkeypatch.setattr(service, "_transcribe", AsyncMock(return_value={"language": "vi", "segments": [
        {"text": "MPI Scatterv giải thích phân phối dữ liệu.", "start": 3, "end": 10}]}))
    monkeypatch.setattr(service, "_extract_visual_evidence", AsyncMock(return_value=[]))
    text, chunks = await service.extract(b"video")
    assert "MPI Scatterv" in text
    assert chunks[0].start_time_sec == 3 and chunks[0].end_time_sec == 10
    assert all(not path.exists() for path in paths)


@pytest.mark.asyncio
async def test_sampled_frames_are_instant_evidence_not_interval_or_graph_facts(monkeypatch, tmp_path):
    monkeypatch.setattr(video, "settings", SimpleNamespace(
        video_visual_index_enabled=True, vlm_enabled=True,
        video_keyframe_interval_sec=90, video_max_keyframes=2,
    ))
    def ffmpeg(command, **kwargs):
        Path(command[-1]).write_bytes((b"a" if "frame-0." in command[-1] else b"b") * 2048)
    monkeypatch.setattr(video, "_run", ffmpeg)
    async def describe_frame(raw, language, mime):
        return "Visible MPI code" if raw[:1] == b"a" else "[Hình ảnh không thể mô tả]"
    describe = AsyncMock(side_effect=describe_frame)
    monkeypatch.setattr("app.core.vlm.describe_image_bytes", describe)
    chunks = await video.VideoIndexService()._extract_visual_evidence(
        tmp_path / "video.mp4", 360, "vi", tmp_path,
    )
    assert describe.await_count == 2
    assert len(chunks) == 1
    assert (chunks[0].start_time_sec, chunks[0].end_time_sec) == (0, 1)
    assert chunks[0].block_type == "figure"
    assert "model_generated" in chunks[0].quality_flags


@pytest.mark.asyncio
async def test_zero_frame_budget_disables_vision_without_division_by_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(video, "settings", SimpleNamespace(
        video_visual_index_enabled=True, vlm_enabled=True, video_max_keyframes=0))
    assert await video.VideoIndexService()._extract_visual_evidence(tmp_path/"video",60,"en",tmp_path) == []

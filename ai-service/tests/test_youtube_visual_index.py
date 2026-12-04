"""YouTube visual acquisition and the real transcript/chunk merge, without network/models."""
import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import youtube_service as youtube
from app.services import video_index_service as video
from app.services.auto_index_service import AutoIndexService
from app.services.chunker import DocumentChunk


def figure(second=0):
    return DocumentChunk(text=f"[Visual evidence at 00:{second:02}] Visible MPI code", index=0,
        source_type="video", start_time_sec=second, end_time_sec=second+1, language="en",
        block_type="figure", quality_flags=("model_generated","sampled_frame"))


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False,True])
async def test_visual_download_is_public_bounded_and_temp_files_are_removed(monkeypatch,blocked):
    paths=[]
    class Downloader:
        def __init__(self,options): self.options=options
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def extract_info(self,url,download):
            assert url == "https://www.youtube.com/watch?v=abcdefghijk" and download
            options=self.options
            assert "bestvideo[height<=720][vcodec!=none]" in options["format"]
            assert options["noplaylist"] and options["concurrent_fragment_downloads"]==1
            assert "cookiefile" not in options and "cookiesfrombrowser" not in options
            assert options["remote_components"]==[] and options["js_runtimes"]=={"node":{}}
            validate=options["match_filter"]
            assert validate({"duration":60}) is None
            for info in ({"duration":float("nan")},{"duration":float("inf")},{"duration":None},
                         {"duration":youtube.settings.video_max_duration_sec+1},{"duration":60,"is_live":True}):
                assert validate(info)
            with pytest.raises(ValueError,match="budget"):
                options["progress_hooks"][0]({"downloaded_bytes":youtube.settings.video_max_input_bytes+1})
            path=Path(options["outtmpl"]);paths.append(path);path.write_bytes(b"public video")
            if blocked:raise RuntimeError("Blocked video")
    monkeypatch.setitem(sys.modules,"yt_dlp",SimpleNamespace(YoutubeDL=Downloader))
    monkeypatch.setattr(video,"_probe_duration",lambda path:60)
    frames=AsyncMock(return_value=[figure(0)])
    monkeypatch.setattr(video.video_index_service,"_extract_visual_evidence",frames)
    result=await youtube.YouTubeTranscriptFetcher().fetch_visual_chunks("https://youtu.be/abcdefghijk?si=extra","en")
    if blocked:
        assert result==[];frames.assert_not_awaited()
    else:
        assert len(result)==1 and result[0].start_time_sec==0
        assert frames.call_args.args[1:3]==(60,"en")
    assert paths and all(not path.exists() and not path.parent.exists() for path in paths)


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"video_visual_index_enabled":False},{"vlm_enabled":False},{"video_max_keyframes":0}])
async def test_disabled_visuals_make_no_download_or_model_calls(monkeypatch,changes):
    monkeypatch.setattr(youtube,"settings",youtube.settings.model_copy(update=changes))
    fetcher=youtube.YouTubeTranscriptFetcher()
    download=AsyncMock();monkeypatch.setattr(fetcher,"_download_public_media",download)
    assert await fetcher.fetch_visual_chunks("https://youtu.be/abcdefghijk","en")==[]
    download.assert_not_awaited()


@pytest.mark.asyncio
async def test_download_cancellation_joins_thread_before_temp_cleanup(monkeypatch):
    started=threading.Event();paths=[];stopped=threading.Event()
    def download(video_id,path,*,audio_only,stop):
        paths.append(path);path.write_bytes(b"partial")
        started.set()
        assert stop.wait(3), "cancel must signal the download thread"
        assert path.parent.exists(), "temp directory removed before the download stopped"
        stopped.set()
        raise ValueError("cancelled")
    fetcher=youtube.YouTubeTranscriptFetcher()
    monkeypatch.setattr(fetcher,"_download_media",download)
    task=asyncio.create_task(fetcher.fetch_visual_chunks("https://youtu.be/abcdefghijk","en"))
    async with asyncio.timeout(3):
        while not started.is_set():await asyncio.sleep(.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert stopped.is_set() and all(not path.parent.exists() for path in paths)


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [float("nan"),float("inf"),0,100000])
async def test_probe_rechecks_actual_duration_before_vlm(monkeypatch,duration):
    fetcher=youtube.YouTubeTranscriptFetcher()
    async def download(video_id,path,**kwargs):path.write_bytes(b"video")
    monkeypatch.setattr(fetcher,"_download_public_media",download)
    monkeypatch.setattr(video,"_probe_duration",lambda path:duration)
    frames=AsyncMock();monkeypatch.setattr(video.video_index_service,"_extract_visual_evidence",frames)
    assert await fetcher.fetch_visual_chunks("https://youtu.be/abcdefghijk","en")==[]
    frames.assert_not_awaited()


@pytest.mark.asyncio
async def test_captions_and_figures_merge_with_independent_searchable_timestamps(monkeypatch):
    fetch=AsyncMock(return_value={"language":"en","segments":[{"text":"Audio-only concept is explained here.","start":8,"end":18}]})
    visuals=AsyncMock(return_value=[figure(0),figure(20)])
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch",fetch)
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch_visual_chunks",visuals)
    text,chunks=await AutoIndexService()._extract_youtube("https://youtu.be/abcdefghijk")
    assert [chunk.index for chunk in chunks]==list(range(3))
    assert [chunk.start_time_sec for chunk in chunks]==[0,8,20]
    assert "Audio-only concept" in text and "Visible MPI code" in text
    assert all(chunk.source_type=="video" for chunk in chunks)
    assert AutoIndexService._is_artifact_chunk(chunks[0])
    visuals.assert_awaited_once_with("https://youtu.be/abcdefghijk","en")


@pytest.mark.asyncio
async def test_visual_only_video_can_index_but_empty_evidence_fails(monkeypatch):
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch",AsyncMock(side_effect=ValueError("no transcript")))
    visuals=AsyncMock(return_value=[figure(0)])
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch_visual_chunks",visuals)
    text,chunks=await AutoIndexService()._extract_youtube("https://youtu.be/abcdefghijk")
    assert len(chunks)==1 and "Visible MPI code" in text
    visuals.return_value=[]
    with pytest.raises(ValueError,match="no usable transcript or visual"):
        await AutoIndexService()._extract_youtube("https://youtu.be/abcdefghijk")


@pytest.mark.asyncio
async def test_caption_only_remains_truthful_when_video_is_unavailable(monkeypatch):
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch",AsyncMock(return_value={"language":"en","segments":[{"text":"Available spoken words.","start":0,"end":5}]}))
    monkeypatch.setattr(youtube.youtube_fetcher,"fetch_visual_chunks",AsyncMock(return_value=[]))
    text,chunks=await AutoIndexService()._extract_youtube("https://youtu.be/abcdefghijk")
    assert len(chunks)==1 and chunks[0].block_type!="figure"
    assert "Visual evidence" not in text


def test_real_ytdlp_selector_chooses_a_smaller_stream_that_fits(monkeypatch, tmp_path):
    yt_dlp = pytest.importorskip("yt_dlp")
    path = tmp_path / "source.video"
    def extract_info(downloader, url, download):
        select = downloader.build_format_selector(downloader.params["format"])
        formats = [
            {"format_id":"small", "height":360,"filesize":8_000_000,"vcodec":"h264","acodec":"none","ext":"mp4","url":"https://example.invalid/small"},
            {"format_id":"large", "height":720,"filesize":1_000_000_000,"vcodec":"h264","acodec":"none","ext":"mp4","url":"https://example.invalid/large"},
        ]
        picked = list(select({"formats":formats,"has_merged_format":False,"incomplete_formats":False}))
        assert [item["format_id"] for item in picked] == ["small"]
        path.write_bytes(b"bounded")
    monkeypatch.setattr(yt_dlp.YoutubeDL,"extract_info",extract_info)
    youtube.YouTubeTranscriptFetcher._download_media("abcdefghijk",path,audio_only=False,stop=threading.Event())

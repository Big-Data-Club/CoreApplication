"""
app/services/youtube_service.py

Caption-first transcription plus bounded public-video frames for visual evidence.
"""
from __future__ import annotations

import asyncio
import logging
import re
import math
import tempfile
import time
import threading
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from app.core.config import get_settings

settings = get_settings()

if TYPE_CHECKING:
    from app.services.chunker import DocumentChunk

logger = logging.getLogger(__name__)

_YT_RE = re.compile(
    r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/)([a-zA-Z0-9_-]{11})"
)


def extract_video_id(url: str) -> Optional[str]:
    m = _YT_RE.search(url)
    return m.group(1) if m else None


def is_youtube_url(url: str) -> bool:
    return bool(re.search(r"(youtube\.com|youtu\.be)", url) and extract_video_id(url))


class YouTubeTranscriptFetcher:
    """
    Lấy transcript YouTube theo thứ tự ưu tiên:
      1. Manual subtitles (vi hoặc en)
      2. Auto-generated captions
      3. Nếu không lấy được caption: thử audio công khai và Whisper nội bộ.

    Output tương thích VideoTranscriptChunker.chunk_whisper_json():
      {"segments": [{"start": float, "end": float, "text": str}, ...]}
    """

    async def fetch(
        self,
        video_url: str,
        preferred_language: str = "vi",
    ) -> dict:
        video_id = extract_video_id(video_url)
        if not video_id:
            raise ValueError(f"Cannot extract video ID from: {video_url}")

        loop = asyncio.get_event_loop()

        # Method 1: youtube-transcript-api (nhanh, nhẹ)
        result = await loop.run_in_executor(
            None, self._fetch_api, video_id, preferred_language
        )
        if result:
            return result

        try:
            return await self._fetch_audio(video_id)
        except Exception as exc:
            logger.warning("YouTube audio fallback failed id=%s error_type=%s", video_id, type(exc).__name__)
            raise ValueError(
                "YouTube captions and public audio are unavailable. Upload the source video "
                "to BDC Hub or add captions on YouTube, then retry indexing."
            ) from exc

    async def _download_public_media(self, video_id: str, path: Path, *, audio_only: bool) -> None:
        """Keep the downloader alive until its thread stops before removing temp files."""
        stop = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(
            self._download_media, video_id, path, audio_only=audio_only, stop=stop,
        ))
        try:
            async with asyncio.timeout(settings.video_ffmpeg_timeout_sec + 30):
                await asyncio.shield(task)
        except (asyncio.CancelledError, TimeoutError):
            stop.set()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            raise

    @staticmethod
    def _download_media(video_id: str, path: Path, *, audio_only: bool, stop: threading.Event) -> None:
        from yt_dlp import YoutubeDL
        if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
            raise ValueError("Invalid YouTube video ID")
        deadline = time.monotonic() + settings.video_ffmpeg_timeout_sec

        def check_budget():
            if stop.is_set() or time.monotonic() > deadline:
                raise ValueError("YouTube media exceeds the download time budget or was cancelled")

        def validate(info, *, incomplete=False):
            check_budget()
            duration = info.get("duration")
            if incomplete and duration is None:
                return None
            if (info.get("is_live") or type(duration) not in (int, float)
                    or not math.isfinite(duration) or not 0 < duration <= settings.video_max_duration_sec):
                return "Video duration is unavailable, live, or exceeds the indexing limit"
            return None

        def check_progress(progress):
            check_budget()
            if progress.get("downloaded_bytes", 0) > settings.video_max_input_bytes:
                raise ValueError("YouTube media exceeds the download byte budget")

        height = settings.video_youtube_max_height
        # Prefer a video-only stream: captions already provide the audio evidence.
        # Never pass a user URL, cookies, playlists or custom downloader options.
        size_filter = (f"[filesize<=?{settings.video_max_input_bytes}]"
                       f"[filesize_approx<=?{settings.video_max_input_bytes}]")
        media_format = "bestaudio" if audio_only else (
            f"bestvideo[height<={height}][vcodec!=none]{size_filter}/"
            f"best[height<={height}][vcodec!=none]{size_filter}"
        )
        with YoutubeDL({
            "format": media_format, "noplaylist": True, "outtmpl": str(path),
            "max_filesize": settings.video_max_input_bytes,
            "socket_timeout": 10, "retries": 1, "extractor_retries": 1, "fragment_retries": 1,
            "concurrent_fragment_downloads": 1,
            "match_filter": validate, "progress_hooks": [check_progress],
            "js_runtimes": {"node": {}}, "remote_components": [],
            "quiet": True, "no_warnings": True, "noprogress": True,
        }) as downloader:
            downloader.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        check_budget()
        if not path.exists() or not 0 < path.stat().st_size <= settings.video_max_input_bytes:
            raise ValueError("No bounded public media could be downloaded")

    async def _fetch_audio(self, video_id: str) -> dict:
        from app.services.video_index_service import video_index_service
        with tempfile.TemporaryDirectory(prefix="bdc-youtube-audio-") as tmp:
            folder = Path(tmp)
            audio_path = folder / "source.audio"
            await self._download_public_media(video_id, audio_path, audio_only=True)
            result = await video_index_service._transcribe(audio_path, folder)
            return {**result, "method": "youtube_audio_whisper"}

    async def fetch_visual_chunks(self, video_url: str, language: str) -> list[DocumentChunk]:
        """Best-effort frames, independent of caption availability, with existing VLM routing."""
        if not settings.video_visual_index_enabled or not settings.vlm_enabled or settings.video_max_keyframes <= 0:
            logger.info("YouTube visual evidence skipped", extra={"reason": "disabled_or_zero_budget"})
            return []
        video_id = extract_video_id(video_url)
        if not video_id:
            raise ValueError("Invalid YouTube video URL")
        from app.services.video_index_service import video_index_service, _probe_duration
        try:
            with tempfile.TemporaryDirectory(prefix="bdc-youtube-visual-") as tmp:
                folder = Path(tmp)
                video_path = folder / "source.video"
                await self._download_public_media(video_id, video_path, audio_only=False)
                duration = await asyncio.to_thread(_probe_duration, video_path)
                if not math.isfinite(duration) or not 0 < duration <= settings.video_max_duration_sec:
                    raise ValueError("YouTube video exceeds the duration budget")
                chunks = await video_index_service._extract_visual_evidence(video_path, duration, language, folder)
                logger.info("YouTube visual evidence summary", extra={
                    "video_id": video_id, "duration_sec": duration, "visual_chunks": len(chunks),
                    "status": "ready" if chunks else "no_usable_frames",
                })
                return chunks
        except Exception as exc:
            # Captions/audio remain useful when YouTube blocks video downloads.
            # Report absence explicitly; never label transcript as visual evidence.
            logger.warning("YouTube visual evidence unavailable", extra={
                "video_id": video_id, "error_type": type(exc).__name__,
            })
            return []

    # ── Method 1: youtube-transcript-api ──────────────────────────────────────

    def _fetch_api(self, video_id: str, preferred_lang: str) -> Optional[dict]:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
        except ImportError:
            logger.error("youtube-transcript-api not installed. Run: pip install youtube-transcript-api")
            return None

        try:
            transcript_list = YouTubeTranscriptApi().list(video_id)
        except Exception as exc:
            logger.warning("list_transcripts failed for %s: %s", video_id, exc)
            return None

        # Thứ tự ưu tiên: manual vi/en -> auto vi/en -> bất kỳ
        other_lang = "en" if preferred_lang == "vi" else "vi"
        attempts = [
            (preferred_lang, False),
            (other_lang, False),
            (preferred_lang, True),
            (other_lang, True),
        ]

        for lang, generated in attempts:
            try:
                t = (
                    transcript_list.find_generated_transcript([lang])
                    if generated
                    else transcript_list.find_manually_created_transcript([lang])
                )
                raw = t.fetch().to_raw_data()
                segments = self._normalize(raw)
                logger.info(
                    "YouTube transcript: %d segments, lang=%s, generated=%s, id=%s",
                    len(segments), lang, generated, video_id,
                )
                return {"segments": segments, "language": lang, "method": "youtube_api"}
            except Exception:
                continue

        # Last resort: lấy bất kỳ transcript nào, dịch nếu cần
        try:
            t = next(iter(transcript_list))
            actual_lang = t.language_code
            if actual_lang not in (preferred_lang, "en", "vi"):
                t = t.translate(preferred_lang)
                actual_lang = preferred_lang
            raw = t.fetch().to_raw_data()
            segments = self._normalize(raw)
            logger.info(
                "YouTube transcript (translated): %d segments, id=%s", len(segments), video_id
            )
            return {"segments": segments, "language": actual_lang, "method": "youtube_api_translated"}
        except Exception as exc:
            logger.warning("All transcript API attempts failed for %s: %s", video_id, exc)
            return None

    def _normalize(self, raw: list) -> list[dict]:
        """youtube-transcript-api -> Whisper format"""
        segments = []
        for item in raw:
            text = item.get("text", "").strip()
            # Bỏ noise tags
            if not text or text in ("[Music]", "[Applause]", "[Laughter]", "[music]"):
                continue
            start = float(item.get("start", 0))
            dur = float(item.get("duration", 2))
            segments.append({"text": text, "start": start, "end": start + max(dur, 0.5)})
        return segments

youtube_fetcher = YouTubeTranscriptFetcher()

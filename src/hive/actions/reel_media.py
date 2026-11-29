"""Video and image handling for the reel library's Breaker (build plan item 8).

Everything here runs locally and costs nothing:
- download a reel's video or cover image from Meta's CDN (Meta hosts only,
  size-capped, redirects checked too);
- pull frames as small JPEGs with PyAV (no Pillow or ffmpeg binary needed);
- transcribe the audio with faster-whisper, the Whisper HIVE's voice uses.

PyAV and faster-whisper come with the [voice] extra. Without them, or when
Instagram gives no video link, Breaker works from the cover image, the
caption and the numbers, as the build plan allows.
"""

from __future__ import annotations

import os
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

# Business Discovery hands out media links on Meta's CDNs. Nothing else is
# fetched, so a bad link can't point HIVE at another server.
ALLOWED_HOSTS = ("cdninstagram.com", "fbcdn.net")
MAX_VIDEO_BYTES = 100 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
FRAME_WIDTH = 480          # about 600 input tokens per frame; on-screen text stays readable
HOOK_SECONDS = 2.0         # the hook: what a viewer sees before scrolling on


class MediaError(RuntimeError):
    pass


def check_url(url: str) -> None:
    parts = urlparse(str(url))
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS):
        raise MediaError(f"not a Meta media link: {parts.scheme}://{host}")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: Path, max_bytes: int, timeout: float = 60.0,
             opener: Callable[..., Any] | None = None) -> Path:
    """Stream `url` to `dest`, refusing non-Meta hosts and anything over
    `max_bytes`. No HIVE credentials are ever sent: the CDN links are signed."""
    check_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "hive-reel-library"})
    open_url = opener or urllib.request.build_opener(_CheckedRedirect).open
    total = 0
    try:
        with open_url(request, timeout=timeout) as raw, open(dest, "wb") as out:
            while chunk := raw.read(1 << 16):
                total += len(chunk)
                if total > max_bytes:
                    raise MediaError(f"over {max_bytes // (1024 * 1024)} MB")
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise MediaError(f"HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise MediaError(str(exc.reason)) from None
    return dest


def frame_times(duration: float, n: int) -> list[float]:
    """Where to look: two frames inside the hook (0.3 s and 1.5 s), the rest
    spread evenly over what follows. Short clips are simply spread evenly."""
    if n <= 0:
        return []
    if duration <= 0:
        return [0.0]
    if n <= 2 or duration <= HOOK_SECONDS + 0.5:
        return [duration * (i + 0.5) / n for i in range(n)]
    rest, span = n - 2, duration - HOOK_SECONDS
    return [0.3, 1.5] + [HOOK_SECONDS + span * (i + 0.5) / rest for i in range(rest)]


def _jpeg(frame, width: int = FRAME_WIDTH) -> bytes:
    import av

    w = min(width, frame.width)
    h = max(2, round(frame.height * w / frame.width))
    w, h = w - w % 2, h - h % 2
    small = frame.reformat(width=w, height=h, format="yuvj420p")
    codec = av.CodecContext.create("mjpeg", "w")
    codec.width, codec.height, codec.pix_fmt = w, h, "yuvj420p"
    codec.time_base = Fraction(1, 25)
    return b"".join(bytes(p) for p in codec.encode(small) + codec.encode(None))


def frames(path: Path, n: int = 8, width: int = FRAME_WIDTH) -> tuple[list[bytes], float | None]:
    """Up to `n` JPEG frames from a video (one from a still image), and the
    video's length in seconds (None for a still)."""
    import av

    with av.open(str(path)) as container:
        stream = next((s for s in container.streams if s.type == "video"), None)
        if stream is None:
            return [], None
        stream.thread_type = "AUTO"
        duration = container.duration / 1_000_000 if container.duration else None
        if not duration or duration < 0.2:   # a still image, or nearly
            first = next(container.decode(stream), None)
            return ([_jpeg(first, width)] if first is not None else []), None
        targets = frame_times(duration, n)
        out: list[bytes] = []
        i = 0
        last, last_sent = None, False
        for frame in container.decode(stream):
            if frame.time is None:
                continue
            last, last_sent = frame, False
            if frame.time >= targets[i]:
                out.append(_jpeg(frame, width))
                last_sent = True
                while i < len(targets) and frame.time >= targets[i]:
                    i += 1  # one frame can cover two nearby targets; send it once
                if i >= len(targets):
                    break
        if i < len(targets) and last is not None and not last_sent:
            out.append(_jpeg(last, width))  # the stream ended just before the final target
    return out, duration


class Transcriber:
    """faster-whisper on a video file, loaded once per run. The model is the
    one set for voice (HIVE_WHISPER_MODEL, default `small`)."""

    def __init__(self, model_size: str = "small", model_dir: str | Path | None = None) -> None:
        self.model_size = model_size
        if model_dir:
            os.environ.setdefault("HF_HOME", str(model_dir))  # before faster-whisper imports
        self._model = None

    @staticmethod
    def available() -> bool:
        import importlib.util

        return importlib.util.find_spec("faster_whisper") is not None

    def __call__(self, path: Path) -> str:
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
        segments, _ = self._model.transcribe(
            str(path), beam_size=5, vad_filter=True,   # skip music-only stretches
            condition_on_previous_text=False)           # curb looping, hallucinated text
        return "".join(seg.text for seg in segments).strip()


@dataclass
class ReelMediaResult:
    images: list[bytes] = field(default_factory=list)
    duration: float | None = None
    transcript: str = ""
    source: str = "caption"          # "video", "cover" or "caption": what Breaker could see
    notes: list[str] = field(default_factory=list)


class LocalReelMedia:
    """What Breaker gets for one reel: frames and a transcript from the video
    when Instagram gives a link, else the cover image, else nothing. The
    downloads live in a temp folder that's deleted straight after."""

    def __init__(self, frames: int = 8, whisper_model: str = "small",
                 model_dir: str | Path | None = None,
                 transcriber: Callable[[Path], str] | None = None) -> None:
        self.frame_count = frames
        self.transcribe = transcriber or (Transcriber(whisper_model, model_dir)
                                          if Transcriber.available() else None)

    def fetch(self, reel: dict) -> ReelMediaResult:
        result = ReelMediaResult()
        with tempfile.TemporaryDirectory(prefix="hive-reel-") as tmp:
            if reel.get("media_url"):
                try:
                    video = download(reel["media_url"], Path(tmp) / "reel.mp4", MAX_VIDEO_BYTES)
                    result.images, result.duration = frames(video, self.frame_count)
                    result.source = "video" if result.images else result.source
                    if self.transcribe is None:
                        result.notes.append("no transcript: faster-whisper isn't installed")
                    else:
                        try:
                            result.transcript = self.transcribe(video)
                        except Exception as exc:  # no audio track, decode error
                            result.notes.append(f"no transcript: {type(exc).__name__}: {exc}"[:200])
                except Exception as exc:
                    result.notes.append(f"video unavailable: {type(exc).__name__}: {exc}"[:200])
            if not result.images and reel.get("thumbnail_url"):
                try:
                    cover = download(reel["thumbnail_url"], Path(tmp) / "cover", MAX_IMAGE_BYTES)
                    result.images, _ = frames(cover, 1)
                    result.source = "cover" if result.images else result.source
                except Exception as exc:
                    result.notes.append(f"cover unavailable: {type(exc).__name__}: {exc}"[:200])
        return result

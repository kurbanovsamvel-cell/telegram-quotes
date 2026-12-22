"""TASK-005 local rendering and technical media inspection.

Only explicit, already loaded byte inputs; no URLs, credentials, shell, bot,
or arbitrary FFmpeg arguments. These are development tools, not an assurance
of licensing, editorial suitability, or Telegram acceptance.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import io
import json
import os
import selectors
import time
from pathlib import Path
import subprocess
import tempfile
import wave
import warnings

from . import content, video_policy

SIZE = 1080
FPS = 24
PILLOW_VERSION = "13.0.0"
FFMPEG_VERSION = "7.1.6-0+deb13u1"
FFMPEG = Path("/usr/bin/ffmpeg")
FFPROBE = Path("/usr/bin/ffprobe")
TIMEOUT = 45
MAX_IMAGE_BYTES = 10_000_000
MAX_VIDEO_BYTES = 50_000_000
MAX_AUDIO_BYTES = 10_000_000
MAX_FONT_BYTES = 10_000_000
MAX_PIXELS = 16_000_000


class MediaError(ValueError):
    """Fixed diagnostic. Never include a path, raw subprocess stderr, or input."""


@dataclass(frozen=True)
class MediaInspection:
    kind: str
    width: int
    height: int
    duration_seconds: float | None
    audio_present: bool


def _pillow():
    try:
        import PIL
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        raise MediaError("approved local Pillow is unavailable") from None
    if PIL.__version__ != PILLOW_VERSION:
        raise MediaError("local Pillow version is not approved")
    return Image, ImageDraw, ImageFont, ImageOps


def _image(raw: bytes, *, logo=False):
    Image, _, _, _ = _pillow()
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_IMAGE_BYTES:
        raise MediaError("invalid image input size")
    # Restrict decoder formats (no SVG, PDF, URL, animation, or delegated loaders).
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG"]) as image:
                if image.width < 1 or image.height < 1 or image.width * image.height > MAX_PIXELS:
                    raise MediaError("image dimensions exceed local budget")
                if getattr(image, "n_frames", 1) != 1:
                    raise MediaError("animated image input forbidden")
                image.load()
                return image.convert("RGBA" if logo else "RGB")
    except MediaError:
        raise
    except Exception:
        raise MediaError("invalid image input") from None


def _font(raw, size):
    _, _, ImageFont, _ = _pillow()
    if (type(raw) is not bytes or not 0 < len(raw) <= MAX_FONT_BYTES
            or raw[:4] not in (b"\x00\x01\x00\x00", b"OTTO")):
        raise MediaError("invalid local font input")
    try:
        return ImageFont.truetype(io.BytesIO(raw), size=size)
    except Exception:
        raise MediaError("local font is not usable") from None


def _lines(draw, text, font, max_width):
    """Split only at existing whitespace where possible; preserve characters.

    No paraphrase, truncation or attribution invention. Extra line breaks are
    visual layout only; original text remains pinned in the draft manifest.
    """
    import re
    result = []
    for paragraph in text.split("\n"):
        line = ""
        for word in re.findall(r"\S+|[^\S\n]+", paragraph):
            candidate = line + word
            if draw.textlength(candidate, font=font) <= max_width:
                line = candidate
                continue
            if line:
                result.append(line.rstrip())
                line = ""
            # Long unbroken strings are not silently cut or hyphenated.
            if draw.textlength(word.lstrip(), font=font) > max_width:
                return None
            line = word.lstrip()
        result.append(line.rstrip())
    return "\n".join(result)


def render_card(background: bytes, logo: bytes, font_bytes: bytes, text: str, *, primary_text: str | None = None) -> bytes:
    """Compose a square card from explicit local bytes. Human review still required."""
    Image, ImageDraw, _, ImageOps = _pillow()
    if not isinstance(text, str) or not text.strip() or content.utf16_units(text) > content.CAPTION_LIMIT:
        raise MediaError("text exceeds readable/caption budget")
    try:
        canvas = ImageOps.fit(_image(background), (SIZE, SIZE), Image.Resampling.LANCZOS).convert("RGBA")
        overlay = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
        painter = ImageDraw.Draw(overlay)
        painter.rounded_rectangle((92, 220, 988, 814), radius=40, fill=(251, 241, 223, 224))
        painter.rounded_rectangle((260, 42, 820, 202), radius=32, fill=(251, 241, 223, 228))
        canvas = Image.alpha_composite(canvas, overlay)
        draw = ImageDraw.Draw(canvas)
        # Quote hierarchy separates the exact quote from attribution/status/
        # credits, always leaving the latter visible and legible.
        if primary_text is None:
            primary_text = text
        if (type(primary_text) is not str or not primary_text.strip()
                or text != primary_text and not text.startswith(primary_text + "\n")):
            raise MediaError("invalid pinned quote/attribution layout")
        footer = text[len(primary_text):].lstrip("\n")
        footer_layout = None
        footer_height = 0
        if footer:
            for small_size in range(31, 23, -2):
                small = _font(font_bytes, small_size)
                foot_lines = _lines(draw, footer, small, 804)
                if foot_lines is None:
                    continue
                foot_gap = max(6, small_size // 5)
                foot_box = draw.multiline_textbbox((0, 0), foot_lines, font=small, spacing=foot_gap, align="center")
                if foot_box[2]-foot_box[0] <= 804 and foot_box[3]-foot_box[1] <= 204:
                    footer_layout = (foot_lines, small, foot_gap, foot_box)
                    footer_height = foot_box[3]-foot_box[1]+24
                    break
            if footer_layout is None:
                raise MediaError("attribution does not fit at readable size")
        layout = None
        for size in range(56, 25, -2):
            font = _font(font_bytes, size)
            lines = _lines(draw, primary_text, font, 804)
            if lines is None:
                continue
            spacing = max(6, size // 4)
            box = draw.multiline_textbbox((0, 0), lines, font=font, spacing=spacing, align="center")
            if box[2]-box[0] <= 804 and box[3]-box[1]+footer_height <= 526:
                layout = (lines, font, spacing, box)
                break
        if layout is None:
            raise MediaError("text does not fit at readable size")
        lines, font, spacing, box = layout
        primary_height = box[3]-box[1]
        top = (220 + 814 - primary_height - footer_height) // 2
        x = (SIZE - (box[2] - box[0])) // 2 - box[0]
        draw.multiline_text((x, top-box[1]), lines, fill=(91, 53, 26, 255), font=font,
                            spacing=spacing, align="center")
        if footer_layout is not None:
            foot_lines, small, foot_gap, foot_box = footer_layout
            foot_x = (SIZE - (foot_box[2] - foot_box[0])) // 2 - foot_box[0]
            draw.multiline_text((foot_x, top+primary_height+24-foot_box[1]), foot_lines,
                                fill=(102, 70, 42, 255), font=small, spacing=foot_gap, align="center")
        mark = _image(logo, logo=True)
        mark.thumbnail((500, 140), Image.Resampling.LANCZOS)
        if mark.width < 8 or mark.height < 8:
            raise MediaError("logo is unreadably small in the layout")
        canvas.alpha_composite(mark, ((SIZE-mark.width)//2, 42+(160-mark.height)//2))
        out = io.BytesIO()
        # RGB PNG, no inherited EXIF, comments, source filename, profiles or rights assertions.
        canvas.convert("RGB").save(out, format="PNG", optimize=False)
        raw = out.getvalue()
        if len(raw) > MAX_IMAGE_BYTES:
            raise MediaError("rendered card exceeds size limit")
        inspect_card(raw)
        return raw
    except MediaError:
        raise
    except Exception:
        raise MediaError("card rendering failed") from None


def inspect_card(raw: bytes) -> MediaInspection:
    Image, _, _, _ = _pillow()
    if not isinstance(raw, bytes) or len(raw) > MAX_IMAGE_BYTES or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise MediaError("rendered card must be PNG")
    try:
        # verify CRC/container separately, then load actual pixels.
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if image.size != (SIZE, SIZE) or image.mode != "RGB" or getattr(image, "n_frames", 1) != 1:
                raise MediaError("card format/dimensions must match profile")
            image.verify()
        image = _image(raw)
        if image.size != (SIZE, SIZE):
            raise MediaError("card dimensions must match profile")
    except MediaError:
        raise
    except Exception:
        raise MediaError("card decode failed") from None
    return MediaInspection("card", SIZE, SIZE, None, False)


def _run(binary: Path, args: list[str], cwd: Path, *, timeout=TIMEOUT) -> bytes:
    deadline = time.monotonic() + timeout
    try:
        # Capture bounded output *during* the read, not after unbounded
        # communicate(). Child receives a minimal environment, no secrets.
        with subprocess.Popen([str(binary), *args], cwd=cwd,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(cwd)},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL) as process:
            try:
                raw = bytearray()
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise MediaError("local media executable timed out")
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if len(raw) > 1024 * 1024:
                            raise MediaError("local media executable output exceeds budget")
                remaining = deadline-time.monotonic()
                if remaining <= 0 or process.wait(timeout=remaining):
                    raise MediaError("local media executable rejected input")
                return bytes(raw)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    except MediaError:
        raise
    except (OSError, subprocess.SubprocessError):
        raise MediaError("local media executable failed or timed out") from None



def _check_toolchain(cwd):
    for binary, name in ((FFMPEG, "ffmpeg"), (FFPROBE, "ffprobe")):
        prefix = f"{name} version {FFMPEG_VERSION} ".encode("ascii")
        if not _run(binary, ["-version"], cwd, timeout=10).startswith(prefix):
            raise MediaError("local FFmpeg/ffprobe version is not approved")


def _duration(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise MediaError("invalid media duration") from None
    if not number.is_finite() or not (Decimal(5) <= number <= Decimal(7) or Decimal("14.95") <= number <= Decimal("15.05")):
        raise MediaError("duration must be legacy 5–7 seconds or 15 seconds")
    return number


def _check_audio(raw: bytes, duration: int) -> None:
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_AUDIO_BYTES:
        raise MediaError("invalid audio input size")
    try:
        with wave.open(io.BytesIO(raw), "rb") as wav:
            channels, width, rate, count = wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()
            if (channels not in (1, 2) or width != 2 or rate not in (16000, 22050, 24000, 32000, 44100, 48000)
                    or wav.getcomptype() != "NONE" or count < duration*rate or count > 60*rate):
                raise MediaError("audio must be bounded PCM16 WAV long enough for video")
            samples = wav.readframes(count)
            if len(samples) != count*width*channels or not any(samples[:duration*rate*width*channels]):
                raise MediaError("audio is incomplete or entirely silent")
    except MediaError:
        raise
    except Exception:
        raise MediaError("invalid local WAV audio") from None


def normalize_soundtrack(raw: bytes, suffix: str, duration: int, *, scratch_root: Path) -> bytes:
    """Offline decode only local bounded MP3, M4A or WAV; never infer public rights."""
    if not video_policy.valid_render_request(duration) or type(raw) is not bytes or not 0 < len(raw) <= MAX_AUDIO_BYTES:
        raise MediaError("invalid soundtrack request")
    if suffix == ".wav":
        _check_audio(raw,duration)
        return raw
    demuxer={".mp3":"mp3",".m4a":"mov"}.get(suffix)
    if demuxer is None:
        raise MediaError("unsupported soundtrack format")
    with tempfile.TemporaryDirectory(prefix="audio-",dir=scratch_root) as tmp:
        cwd=Path(tmp);_check_toolchain(cwd)
        source=cwd/("source"+suffix);source.write_bytes(raw)
        extra=["-enable_drefs","0","-use_absolute_path","0"] if demuxer=="mov" else []
        _run(FFMPEG,["-nostdin","-v","error","-xerror","-n","-threads","2",
            "-protocol_whitelist","file,pipe","-f",demuxer,*extra,"-i",source.name,
            "-map","0:a:0","-vn","-t",str(duration),"-ar","44100","-ac","2",
            "-c:a","pcm_s16le","-map_metadata","-1","-map_chapters","-1",
            "-fs","3000000","-f","wav","audio.wav"],cwd)
        path=cwd/"audio.wav"
        if not path.is_file() or not 0<path.stat().st_size<=3_000_000:
            raise MediaError("decoded soundtrack exceeds budget")
        data=path.read_bytes()
        _check_audio(data,duration)
        return data


def _probe_video(path: Path, cwd: Path) -> MediaInspection:
    try:
        data = json.loads(_run(FFPROBE, [
            "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path),
            "-show_entries", "format=format_name,duration:stream=codec_type,codec_name,width,height,pix_fmt,duration,avg_frame_rate,nb_frames,channels,sample_rate",
            "-of", "json"], cwd))
        streams = data["streams"]
        formats = data["format"]["format_name"].split(",")
        if len(streams) != 2 or "mp4" not in formats:
            raise MediaError("expected MP4 with exactly one video and one audio stream")
        video = next((s for s in streams if s["codec_type"] == "video"), None)
        audio = next((s for s in streams if s["codec_type"] == "audio"), None)
        if (video is None or audio is None or video["codec_name"] != "h264" or audio["codec_name"] != "aac"
                or video["width"] != SIZE or video["height"] != SIZE or video["pix_fmt"] != "yuv420p"
                or video["avg_frame_rate"] != f"{FPS}/1"
                or audio["channels"] not in (1, 2) or audio["sample_rate"] != "44100"):
            raise MediaError("video/audio profile mismatch")
        duration = _duration(data["format"]["duration"])
        video_duration, audio_duration = _duration(video["duration"]), _duration(audio["duration"])
        frame_count = int(video["nb_frames"])
        if (not video_policy.valid_frames(frame_count,FPS) or abs(Decimal(frame_count)/FPS-video_duration) > Decimal("0.001")
                or abs(duration-video_duration) > Decimal("0.05")
                or abs(video_duration-audio_duration) > Decimal("0.05")):
            raise MediaError("video frame count and stream durations disagree")
        # Actual full decode: no source masking/truncating on decode. Progress last
        # values independently check decoded frame count and presentation time.
        progress = _run(FFMPEG, [
            "-nostdin", "-v", "error", "-xerror", "-nostats", "-threads", "2",
            "-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0", "-i", str(path),
            "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough",
            "-progress", "pipe:1", "-f", "null", "-"], cwd)
        final = dict(line.split("=", 1) for line in progress.decode("ascii").splitlines() if "=" in line)
        elapsed = Decimal(final["out_time_us"]) / Decimal(1_000_000)
        if (final.get("progress") != "end" or int(final["frame"]) != frame_count
                or not elapsed.is_finite() or abs(elapsed - duration) > Decimal("0.06")):
            raise MediaError("decoded media duration or frame count mismatch")
        # Decode the soundtrack separately to bounded PCM, preserving channel
        # count, to measure actual audible-stream duration rather than relying
        # on video-dominated overall output time or container declarations.
        channels = audio["channels"]
        pcm = _run(FFMPEG, [
            "-nostdin", "-v", "error", "-xerror", "-threads", "2",
            "-protocol_whitelist", "file,pipe", "-f", "mov", "-enable_drefs", "0",
            "-use_absolute_path", "0", "-i", str(path),
            "-map", "0:a:0", "-vn", "-ac", str(channels), "-ar", "16000",
            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1"], cwd)
        bytes_per_frame = channels*2
        if not pcm or len(pcm) % bytes_per_frame or not any(pcm):
            raise MediaError("decoded soundtrack is missing or entirely silent")
        actual_audio = Decimal(len(pcm)) / Decimal(16000*bytes_per_frame)
        if abs(actual_audio-audio_duration) > Decimal("0.06"):
            raise MediaError("actual decoded audio duration mismatch")
        return MediaInspection("video", SIZE, SIZE, float(video_duration), True)
    except MediaError:
        raise
    except Exception:
        raise MediaError("invalid MP4 probe or decode output") from None


def inspect_video(raw: bytes, *, scratch_root: Path) -> MediaInspection:
    if (type(raw) is not bytes or not 12 <= len(raw) <= MAX_VIDEO_BYTES
            or raw[4:8] != b"ftyp"):
        raise MediaError("invalid MP4 input or size")
    with tempfile.TemporaryDirectory(prefix="inspect-", dir=scratch_root) as tmp:
        cwd = Path(tmp)
        _check_toolchain(cwd)
        path = cwd / "video.mp4"
        path.write_bytes(raw)
        return _probe_video(path, cwd)


def render_video(card: bytes, audio: bytes, duration_seconds: int, *, scratch_root: Path) -> bytes:
    """Gently zoom the legible card over a locally approved PCM soundtrack."""
    if not video_policy.valid_render_request(duration_seconds):
        raise MediaError("requested duration must be legacy 5, 6, 7 or new 15")
    inspect_card(card)
    _check_audio(audio, duration_seconds)
    with tempfile.TemporaryDirectory(prefix="render-", dir=scratch_root) as tmp:
        cwd = Path(tmp)
        _check_toolchain(cwd)
        (cwd / "card.png").write_bytes(card)
        (cwd / "audio.wav").write_bytes(audio)
        _run(FFMPEG, [
            "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-n",
            "-protocol_whitelist", "file,pipe", "-f", "image2", "-loop", "1",
            "-framerate", str(FPS), "-i", "card.png",
            "-protocol_whitelist", "file,pipe", "-f", "wav", "-i", "audio.wav",
            "-map", "0:v:0", "-map", "1:a:0", "-t", str(duration_seconds), "-frames:v", str(duration_seconds*FPS),
            "-map_metadata", "-1", "-map_chapters", "-1", "-filter_threads", "1",
            "-vf", (f"scale=2160:2160:flags=lanczos,zoompan=z=1+0.02*on/{duration_seconds*FPS-1}:"
                    f"x=iw/2-iw/zoom/2:y=ih/2-ih/zoom/2:d=1:s={SIZE}x{SIZE}:fps={FPS}"),
            "-c:v", "libx264",
            "-preset", "veryfast", "-crf", "21", "-threads", "2", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart",
            "-fs", str(MAX_VIDEO_BYTES), "-f", "mp4", "video.mp4"], cwd)
        path = cwd / "video.mp4"
        if not path.is_file() or not 12 <= path.stat().st_size <= MAX_VIDEO_BYTES:
            raise MediaError("rendered video exceeds size limit or is missing")
        inspected = _probe_video(path, cwd)
        if inspected.duration_seconds != float(duration_seconds):
            raise MediaError("rendered video duration differs from request")
        return path.read_bytes()

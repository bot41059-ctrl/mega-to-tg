# Copyright (c) 2021 - Present partiallywritten
# Video metadata, thumbnail extraction, and Telegram MP4 auto-converter

import os
import shutil
import asyncio
import logging
from typing import Tuple, Optional, Callable

logger = logging.getLogger(__name__)


def format_duration(seconds: int) -> str:
    """Format duration in seconds to HH:MM:SS or MM:SS."""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


async def get_video_metadata(file_path: str) -> Tuple[int, int, int]:
    """
    Returns (duration_seconds, width, height) of a video file.
    Uses ffprobe if available.
    """
    duration = 0
    width = 0
    height = 0

    if not shutil.which("ffprobe"):
        return duration, width, height

    # 1. Get duration
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", file_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        out_str = stdout.decode().strip()
        if out_str:
            duration = int(float(out_str))
    except Exception as e:
        logger.debug(f"ffprobe duration error: {e}")

    # 2. Get width and height
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", file_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        out_str = stdout.decode().strip()
        if out_str and "x" in out_str:
            w_str, h_str = out_str.split("x")[:2]
            width = int(w_str)
            height = int(h_str)
    except Exception as e:
        logger.debug(f"ffprobe dimensions error: {e}")

    return duration, width, height


async def get_video_codecs(file_path: str) -> Tuple[str, str]:
    """
    Returns (video_codec, audio_codec) in lowercase using ffprobe.
    """
    v_codec = ""
    a_codec = ""

    if not shutil.which("ffprobe"):
        return v_codec, a_codec

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        v_codec = stdout.decode().strip().lower()
    except Exception:
        pass

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        a_codec = stdout.decode().strip().lower()
    except Exception:
        pass

    return v_codec, a_codec


async def _run_ffmpeg(cmd: list, cancel_check: Optional[Callable[[], bool]] = None) -> int:
    """Run an ffmpeg command asynchronously with cancellation support."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    while proc.returncode is None:
        if cancel_check and cancel_check():
            proc.kill()
            await proc.wait()
            raise asyncio.CancelledError("Conversion cancelled by user.")
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            continue
    return proc.returncode


async def ensure_mp4(
    file_path: str,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Tuple[str, bool]:
    """
    Ensures a video file is in Telegram-playable MP4 (H.264 + AAC) format.
    - If already .mp4 with H.264 & compatible audio, returns (file_path, False).
    - If non-.mp4 (like .avi, .mkv, .flv, .wmv) already has H.264/AAC, fast remuxes (<1s).
    - Otherwise transcodes cleanly with libx264 (veryfast) + AAC + faststart.
    Deletes the original file on successful conversion to preserve disk space.
    """
    if not shutil.which("ffmpeg"):
        return file_path, False

    base, ext = os.path.splitext(file_path)
    ext_lower = ext.lower()
    v_codec, a_codec = await get_video_codecs(file_path)

    is_h264 = v_codec in ("h264", "avc1")
    is_audio_ok = a_codec in ("", "aac", "mp3")

    if ext_lower == ".mp4" and is_h264 and is_audio_ok:
        return file_path, False

    out_path = f"{base}.mp4" if ext_lower != ".mp4" else f"{base}_tg.mp4"

    # 1. Try fast remux (zero re-encoding) if codecs are already Telegram-compatible
    if is_h264 and is_audio_ok:
        remux_cmd = [
            "ffmpeg", "-y", "-i", file_path,
            "-c", "copy", "-movflags", "+faststart",
            out_path,
        ]
        try:
            rc = await _run_ffmpeg(remux_cmd, cancel_check=cancel_check)
            if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                try:
                    os.remove(file_path)
                except Exception:
                    pass
                return out_path, True
        except asyncio.CancelledError:
            if os.path.exists(out_path):
                os.remove(out_path)
            raise
        except Exception as e:
            logger.debug(f"Fast remux failed, falling back to transcode: {e}")

        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except Exception:
                pass

    # 2. Fast transcode to H.264 + AAC + yuv420p + faststart for universal Telegram playback
    transcode_cmd = [
        "ffmpeg", "-y", "-i", file_path,
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]
    try:
        rc = await _run_ffmpeg(transcode_cmd, cancel_check=cancel_check)
        if rc == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            try:
                os.remove(file_path)
            except Exception:
                pass
            return out_path, True
    except asyncio.CancelledError:
        if os.path.exists(out_path):
            os.remove(out_path)
        raise
    except Exception as e:
        logger.warning(f"MP4 conversion failed for {file_path}: {e}")

    # Cleanup partial failed output & fallback to original
    if os.path.exists(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass
    return file_path, False


async def generate_thumbnail(
    file_path: str, output_thumb_path: str, duration: int = 0
) -> Optional[str]:
    """
    Generates a JPEG thumbnail for a video file at ~10% timestamp using ffmpeg.
    """
    if not shutil.which("ffmpeg"):
        return None

    try:
        seek_time = max(1, int(duration * 0.1)) if duration > 0 else 5
        os.makedirs(os.path.dirname(output_thumb_path), exist_ok=True)

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-ss", str(seek_time), "-i", file_path,
            "-vframes", "1", "-q:v", "2", output_thumb_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

        if os.path.exists(output_thumb_path) and os.path.getsize(output_thumb_path) > 0:
            return output_thumb_path
    except Exception as e:
        logger.debug(f"ffmpeg thumbnail generation failed: {e}")

    return None

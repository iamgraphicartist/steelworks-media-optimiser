"""ffmpeg wrappers: video compression (1080p, H.264 CRF 22, AAC 128k, faststart)
and GIF -> silent MP4."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Optional

MAX_SIDE = 1920          # long edge; 1920x1080 for landscape, 1080x1920 for portrait
CRF = 22
AUDIO_BITRATE = "128k"

# Quality presets (Settings > Quality). "best" is visually lossless at the size the
# video is shown: CRF 18, sized to 2x its on-slide size (so it stays sharp full screen
# on a 4K display; at least 720p, at most 4K, never upscaled), 192k audio, and a
# measured PSNR check against the source afterwards.
# Decks often play several videos at once, so every encode is also made easy to play:
# at most 30 fps and a peak bitrate that scales with the picture size ("rate_1080" is
# the cap in kbit/s for a 1920x1080 picture).
PRESETS = {
    "best":    {"crf": 18, "gif_crf": 14, "audio": "192k", "min_side": 1280, "max_side": 3840, "scale": 2.0,
                "min_psnr": 38.0, "rate_1080": 12000, "max_fps": 30},
    "smaller": {"crf": 22, "gif_crf": 20, "audio": "128k", "min_side": 960, "max_side": 1920, "scale": 1.5,
                "min_psnr": 34.0, "rate_1080": 6000, "max_fps": 30},
}
UNKNOWN_DISPLAY_SIDE = 1920   # when the on-slide size isn't known


def target_side(preset: str, display_long: float = 0) -> int:
    P = PRESETS.get(preset, PRESETS["best"])
    if not display_long:
        return min(P["max_side"], UNKNOWN_DISPLAY_SIDE)
    side = int(min(P["max_side"], max(P["min_side"], P["scale"] * display_long)))
    return side - side % 2


def out_size(width: int, height: int, side: int) -> tuple[int, int]:
    """The encode's size: long edge at most `side`, never upscaled, even numbers."""
    if not width or not height:
        return side, side * 9 // 16
    k = min(1.0, side / max(width, height))
    return max(2, int(width * k) // 2 * 2), max(2, int(height * k) // 2 * 2)


def playback_caps(preset: str, width: int, height: int, fps: float, side: int) -> tuple[int, Optional[float]]:
    """(peak bitrate in kbit/s, frame rate to convert to or None) so several videos play smoothly together."""
    P = PRESETS.get(preset, PRESETS["best"])
    w, h = out_size(width, height, side)
    kbps = max(1500, int(P["rate_1080"] * (w * h) / (1920 * 1080)))
    new_fps = None
    if fps and fps > P["max_fps"] + 0.5:
        f = fps
        while f > P["max_fps"] + 0.5:      # 60 -> 30, 50 -> 25, 120 -> 30: whole frames dropped, motion stays even
            f /= 2
        new_fps = round(f, 3) if f >= 23.9 else float(P["max_fps"])
    return kbps, new_fps
MIN_SAVING = 0.10        # videos already well encoded are left alone

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _bundled(name: str) -> Optional[str]:
    exe = name + (".exe" if sys.platform == "win32" else "")
    roots = [getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "vendor", "ffmpeg")]
    for r in roots:
        if r:
            for p in (os.path.join(r, exe), os.path.join(r, "ffmpeg", exe)):
                if os.path.isfile(p):
                    return os.path.abspath(p)
    return None


def find_tool(name: str, configured: Optional[str] = None) -> Optional[str]:
    if configured and os.path.isfile(configured):
        return configured
    p = _bundled(name) or shutil.which(name)
    if p:
        return p
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        cand = os.path.join(d, name)
        if os.path.isfile(cand):
            return cand
    return None


def scale_filter(side: int = MAX_SIDE) -> str:
    return (f"scale='if(gt(iw,ih),min({side},iw),-2)':'if(gt(iw,ih),-2,min({side},ih))'"
            ":flags=lanczos")


SCALE_FILTER = scale_filter(MAX_SIDE)


def _rate_args(maxrate_k: Optional[int], fps: Optional[float]) -> list[str]:
    a = []
    if maxrate_k:
        a += ["-maxrate", f"{maxrate_k}k", "-bufsize", f"{maxrate_k * 2}k"]
    # a keyframe every ~2 s keeps seeking and looping smooth
    a += ["-g", str(int(round((fps or 30) * 2)))]
    return a


def compress_args(ffmpeg: str, src: str, out: str, side: int = MAX_SIDE, crf: int = CRF,
                  audio: str = AUDIO_BITRATE, maxrate_k: Optional[int] = None,
                  fps: Optional[float] = None, src_fps: Optional[float] = None) -> list[str]:
    vf = scale_filter(side) + (f",fps={fps:g}" if fps else "") + ",format=yuv420p"
    return [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", src,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-profile:v", "high",
            *_rate_args(maxrate_k, fps or src_fps),
            "-c:a", "aac", "-b:a", audio, "-ac", "2",
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out]


def gif_args(ffmpeg: str, src: str, out: str, side: int = MAX_SIDE, crf: int = CRF,
             maxrate_k: Optional[int] = None, fps: Optional[float] = None) -> list[str]:
    # GIF frame sizes may be odd; H.264 4:2:0 needs even dimensions.
    # GIFs are RGB: convert with an explicit BT.709 matrix and say so in the file, so every player
    # (and every ffmpeg version) shows the same colours.
    vf = (f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease:flags=lanczos,"
          "scale=trunc(iw/2)*2:trunc(ih/2)*2:out_color_matrix=bt709:out_range=tv"
          + (f",fps={fps:g}" if fps else "") + ",format=yuv420p")
    return [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", src, "-an", "-vf", vf,
            "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-profile:v", "high",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
            *_rate_args(maxrate_k, fps),
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", out]


def measure_psnr(ffmpeg: str, src: str, out: str, rgb_source: bool = False) -> Optional[float]:
    """Average PSNR (dB) of the encode against the source, compared at the encode's size.
    For RGB sources (GIFs) both sides go through the same explicit BT.709 conversion."""
    import re
    if rgb_source:
        flt = ("[1:v][0:v]scale2ref=flags=lanczos:out_color_matrix=bt709:out_range=tv[ref][enc];"
               "[enc]scale=in_color_matrix=bt709:in_range=tv:out_color_matrix=bt709:out_range=tv,format=yuv420p[e];"
               "[ref]format=yuv420p[r];[e][r]psnr")
    else:
        flt = ("[1:v][0:v]scale2ref=flags=lanczos[ref][enc];"
               "[enc]format=yuv420p[e];[ref]format=yuv420p[r];[e][r]psnr")
    r = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-i", out, "-i", src, "-filter_complex", flt,
                        "-an", "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=_NO_WINDOW)
    m = re.findall(r"PSNR .*?average:([0-9.]+|inf)", r.stderr)
    if not m:
        return None
    return 99.0 if m[-1] == "inf" else float(m[-1])


@dataclass
class Probe:
    duration: float
    width: int
    height: int
    has_audio: bool
    codec: str
    psnr: Optional[float] = None
    fps: float = 0.0
    bitrate: int = 0          # video, bit/s (0 if unknown)


def probe(ffprobe: str, path: str) -> Probe:
    r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
                       capture_output=True, text=True, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-300:] or "ffprobe failed")
    j = json.loads(r.stdout)
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
    a = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    dur = float(j.get("format", {}).get("duration") or v.get("duration") or 0)
    fps = 0.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            n, d = (v.get(key) or "0/1").split("/")
            if float(d) and float(n) / float(d) < 500:
                fps = float(n) / float(d)
                break
        except (ValueError, ZeroDivisionError):
            pass
    try:
        br = int(v.get("bit_rate") or j.get("format", {}).get("bit_rate") or 0)
    except ValueError:
        br = 0
    return Probe(dur, int(v.get("width") or 0), int(v.get("height") or 0), a, v.get("codec_name", ""),
                 fps=fps, bitrate=br)


def run(args: list[str], duration: float = 0.0, progress: Optional[Callable[[float], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None) -> None:
    """Run ffmpeg, reporting 0..1 progress from its -progress output."""
    import threading

    err_tail: list[str] = []
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          encoding="utf-8", errors="replace", creationflags=_NO_WINDOW) as p:
        def drain():
            for line in p.stderr:  # type: ignore[union-attr]
                err_tail.append(line)
                del err_tail[:-30]

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        for line in p.stdout:  # type: ignore[union-attr]
            if cancelled and cancelled():
                p.kill()
                raise RuntimeError("Cancelled")
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                if progress and duration > 0:
                    progress(min(1.0, us / 1e6 / duration))
        p.wait()
        t.join(timeout=2)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + "".join(err_tail).strip()[-400:])
    if progress:
        progress(1.0)


def compress_video(ffmpeg: str, ffprobe: str, src: str, out: str, progress=None, cancelled=None,
                   preset: str = "best", display_long: float = 0, check: bool = True) -> Probe:
    P = PRESETS.get(preset, PRESETS["best"])
    info = probe(ffprobe, src)
    side = target_side(preset, display_long)
    kbps, fps = playback_caps(preset, info.width, info.height, info.fps, side)
    # Quality comes first: if the bitrate ceiling would cost visible quality, raise it, then drop it.
    for cap in (kbps, kbps * 2, None):
        run(compress_args(ffmpeg, src, out, side, P["crf"], P["audio"], cap, fps, info.fps or None),
            info.duration, progress, cancelled)
        info.psnr = measure_psnr(ffmpeg, src, out) if check else None
        if info.psnr is None or info.psnr >= P["min_psnr"]:
            break
    return info


def gif_to_mp4(ffmpeg: str, ffprobe: str, src: str, out: str, progress=None, cancelled=None,
               preset: str = "best", display_long: float = 0, check: bool = True) -> Probe:
    """GIFs have hard-edged, limited-colour frames; if the first encode isn't
    visually identical, retry at a higher quality."""
    P = PRESETS.get(preset, PRESETS["best"])
    try:
        info = probe(ffprobe, src)
    except RuntimeError:
        info = Probe(0, 0, 0, False, "gif")
    side = target_side(preset, display_long)
    for crf in (P["gif_crf"], max(4, P["gif_crf"] - 6), 2):
        # GIFs are short and flat: no bitrate cap (the retries must be able to raise quality), and their
        # timing is kept as it is (GIF frame delays vary, and ffmpeg may report a nominal 100 fps).
        run(gif_args(ffmpeg, src, out, side, crf), info.duration, progress, cancelled)
        info.psnr = measure_psnr(ffmpeg, src, out, rgb_source=True) if check else None
        if info.psnr is None or info.psnr >= P["min_psnr"]:
            break
    return info

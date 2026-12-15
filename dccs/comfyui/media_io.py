"""2D Media I/O for ComfyUI custom nodes: stills, EXR/PNG sequences, MOV/MP4 video, and Linear<->sRGB color math."""

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps
from PIL.PngImagePlugin import PngInfo

from config import SEQUENCE_EXTENSIONS, get_ffmpeg_bin, get_ffprobe_bin
from core.models import MediaItem
from core.storage import ProjectRepository
from core.thumbnails import generate_media_thumbnail
from dccs.comfyui.context import (
    EXR_LIKE_EXTENSIONS,
    MEDIA_FORMAT_SPECS,
    MOVIE_EXTENSIONS,
    build_media_output_spec,
    get_shot_specs,
)


COLOR_LOAD_MODES: Tuple[str, ...] = (
    "Auto (Linear EXR -> sRGB)",
    "None (Raw)",
    "Linear -> sRGB",
    "sRGB -> Linear",
)

COLOR_SAVE_MODES: Tuple[str, ...] = (
    "Auto (sRGB -> Linear EXR)",
    "None (Raw)",
    "sRGB -> Linear",
    "Linear -> sRGB",
)

FRAME_MODES: Tuple[str, ...] = (
    "All Frames",
    "Single Frame",
    "Frame Range",
)

SINGLE_FRAME_NAMING_MODES: Tuple[str, ...] = (
    "Frame Numbered",
    "Single File",
)

_SEQ_FRAME_RE = re.compile(r"^(.*?)([._])(\d{3,6})\.([a-zA-Z0-9]+)$")


def _subprocess_kwargs(timeout: Optional[int] = None) -> Dict[str, Any]:
    kw: Dict[str, Any] = {}
    if timeout is not None:
        kw["timeout"] = timeout
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kw


def _require_ffmpeg() -> str:
    exe = get_ffmpeg_bin()
    if exe and (os.path.isfile(exe) or shutil.which(exe)):
        return exe
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise RuntimeError(
        f"FFmpeg executable not found (checked {exe}). Configure FFmpeg in App Settings or bundle bin/ffmpeg."
    )


def _require_ffprobe() -> str:
    exe = get_ffprobe_bin()
    if exe and (os.path.isfile(exe) or shutil.which(exe)):
        return exe
    found = shutil.which("ffprobe")
    if found:
        return found
    return ""


# =============================================================================
# COLOR TRANSFORMS (IEC 61966-2-1 sRGB <-> LINEAR)
# =============================================================================

def apply_exposure(rgb: np.ndarray, stops: float) -> np.ndarray:
    """Apply photographic exposure offset in stops (2 ** stops)."""
    if not stops or abs(float(stops)) < 1e-6:
        return rgb
    scale = float(2.0 ** float(stops))
    return (rgb * scale).astype(np.float32, copy=False)


def linear_to_srgb(rgb: np.ndarray) -> np.ndarray:
    """Convert scene-linear RGB float32 array to display-referred sRGB [0, 1]."""
    x = np.nan_to_num(rgb, nan=0.0, posinf=1.0, neginf=0.0).astype(np.float32, copy=False)
    x = np.clip(x, 0.0, 1.0)
    safe = np.maximum(x, 0.0031308)
    out = np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(safe, 1.0 / 2.4) - 0.055)
    return np.clip(out, 0.0, 1.0).astype(np.float32, copy=False)


def srgb_to_linear(rgb: np.ndarray) -> np.ndarray:
    """Convert display-referred sRGB float32 array to scene-linear float32 (preserving HDR > 1.0)."""
    x = np.nan_to_num(rgb, nan=0.0, posinf=1.0, neginf=0.0).astype(np.float32, copy=False)
    x_clamped = np.clip(x, 0.0, 1.0)
    safe = np.maximum(x_clamped, 0.04045)
    lin = np.where(x_clamped <= 0.04045, x_clamped / 12.92, np.power((safe + 0.055) / 1.055, 2.4))
    out = np.where(x > 1.0, x, lin)
    return out.astype(np.float32, copy=False)


def apply_color_transform(
    rgb: np.ndarray,
    mode: str,
    is_exr: bool,
    direction: str = "load",
    exposure: float = 0.0,
) -> np.ndarray:
    """Apply exposure + selected Linear<->sRGB transform for load or save."""
    arr = np.nan_to_num(rgb, nan=0.0, posinf=1.0, neginf=0.0).astype(np.float32, copy=False)
    if exposure and abs(float(exposure)) >= 1e-6:
        arr = apply_exposure(arr, float(exposure))

    m = (mode or "").strip()
    if m.startswith("None"):
        return arr
    if m == "Linear -> sRGB":
        return linear_to_srgb(arr)
    if m == "sRGB -> Linear":
        return srgb_to_linear(arr)

    # Auto modes
    if direction == "load":
        return linear_to_srgb(arr) if is_exr else np.clip(arr, 0.0, 1.0)
    return srgb_to_linear(arr) if is_exr else np.clip(arr, 0.0, 1.0)


# =============================================================================
# FFPROBE / EXR / IMAGE FRAME READERS
# =============================================================================

def probe_media_stream(file_path: str) -> Dict[str, Any]:
    """Probe width, height, pix_fmt, and fps via ffprobe."""
    ffprobe_exe = _require_ffprobe()
    if not ffprobe_exe or not os.path.isfile(file_path):
        return {}
    cmd = [
        ffprobe_exe,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,pix_fmt,r_frame_rate,avg_frame_rate,nb_frames",
        "-of", "json",
        file_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, **_subprocess_kwargs(timeout=15))
        if res.returncode != 0 or not res.stdout:
            return {}
        data = json.loads(res.stdout)
        streams = data.get("streams") or []
        if not streams:
            return {}
        st = streams[0]
        fps = 0.0
        for key in ("r_frame_rate", "avg_frame_rate"):
            raw = str(st.get(key) or "").strip()
            if raw and raw not in ("0/0", "0"):
                if "/" in raw:
                    n, d = raw.split("/", 1)
                    try:
                        if float(d) != 0:
                            fps = float(n) / float(d)
                            break
                    except ValueError:
                        pass
                else:
                    try:
                        fps = float(raw)
                        break
                    except ValueError:
                        pass
        return {
            "width": int(st.get("width") or 0),
            "height": int(st.get("height") or 0),
            "pix_fmt": str(st.get("pix_fmt") or ""),
            "fps": fps,
            "nb_frames": int(st["nb_frames"]) if str(st.get("nb_frames") or "").isdigit() else 0,
        }
    except Exception:
        return {}


def read_image_file_numpy(file_path: str) -> Tuple[np.ndarray, np.ndarray, bool]:
    """
    Read a single image file (PNG/JPG/TIF/EXR/DPX) to `(rgb, alpha, is_exr)`.
    Returns:
        rgb: float32 array `(H, W, 3)`
        alpha: float32 array `(H, W)` in `[0, 1]` (1.0 = opaque)
        is_exr: True if source is OpenEXR
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext in EXR_LIKE_EXTENSIONS:
        rgb, alpha = _read_exr_or_dpx_ffmpeg(file_path)
        return rgb, alpha, (ext == ".exr")

    with Image.open(file_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("I;16", "I;16L", "I;16B", "I;16N"):
            arr = np.asarray(img, dtype=np.float32) / 65535.0
            rgb = np.stack([arr, arr, arr], axis=-1)
            alpha = np.ones((rgb.shape[0], rgb.shape[1]), dtype=np.float32)
            return rgb, alpha, False
        if img.mode == "F":
            arr = np.asarray(img, dtype=np.float32)
            rgb = np.stack([arr, arr, arr], axis=-1)
            alpha = np.ones((rgb.shape[0], rgb.shape[1]), dtype=np.float32)
            return rgb, alpha, False

        has_alpha = "A" in img.getbands()
        converted = img.convert("RGBA" if has_alpha else "RGB")
        arr = np.asarray(converted, dtype=np.float32) / 255.0
        if has_alpha:
            rgb = arr[..., :3]
            alpha = arr[..., 3]
        else:
            rgb = arr[..., :3]
            alpha = np.ones((rgb.shape[0], rgb.shape[1]), dtype=np.float32)
        return rgb, alpha, False


def _read_exr_or_dpx_ffmpeg(file_path: str) -> Tuple[np.ndarray, np.ndarray]:
    """
    Decode EXR or DPX via bundled FFmpeg outputting planar float32 `gbrapf32le` (G, B, R, A).
    Never passes `-apply_trc` before EXR inputs.
    """
    ffmpeg_exe = _require_ffmpeg()
    info = probe_media_stream(file_path)
    width = int(info.get("width") or 0)
    height = int(info.get("height") or 0)
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Could not determine image dimensions via ffprobe for: {file_path}")

    cmd = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel", "error",
        "-i", file_path,
        "-frames:v", "1",
        "-f", "rawvideo",
        "-pix_fmt", "gbrapf32le",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, **_subprocess_kwargs(timeout=30))
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg failed decoding {os.path.basename(file_path)}: {err}")

    expected_floats = 4 * width * height
    buf = np.frombuffer(res.stdout, dtype="<f4")
    if buf.size < expected_floats:
        raise RuntimeError(
            f"Truncated FFmpeg output decoding {os.path.basename(file_path)}: "
            f"got {buf.size} floats, expected {expected_floats}"
        )

    planes = buf[:expected_floats].reshape((4, height, width))
    # gbrapf32le plane order: 0=G, 1=B, 2=R, 3=A
    rgb = np.stack([planes[2], planes[0], planes[1]], axis=-1).astype(np.float32, copy=True)
    alpha = np.clip(np.nan_to_num(planes[3], nan=1.0), 0.0, 1.0).astype(np.float32, copy=True)
    return rgb, alpha


def list_sequence_frames(folder_path: str, expected_ext: str = "") -> List[Tuple[int, str]]:
    """Return sorted `(frame_number, full_path)` pairs for an image sequence folder."""
    frames: List[Tuple[int, str]] = []
    if not folder_path or not os.path.isdir(folder_path):
        return frames
    seq_exts = frozenset(SEQUENCE_EXTENSIONS)
    ext_filter = (expected_ext or "").lower()
    try:
        with os.scandir(folder_path) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                fname = entry.name
                _, ext = os.path.splitext(fname)
                ext_low = ext.lower()
                if ext_low not in seq_exts:
                    continue
                if ext_filter and ext_low != ext_filter:
                    continue
                m = _SEQ_FRAME_RE.match(fname)
                if m:
                    fnum = int(m.group(3))
                    frames.append((fnum, os.path.normpath(entry.path)))
    except OSError:
        return frames
    frames.sort(key=lambda pair: (pair[0], pair[1].lower()))
    return frames


def _select_frame_indices(
    frame_numbers: List[int],
    frame_mode: str,
    start_frame: int,
    end_frame: int,
    frame_step: int,
    max_frames: int,
) -> List[int]:
    """Filter indices into `frame_numbers` based on mode, range, step, and cap."""
    if not frame_numbers:
        return []
    step = max(1, int(frame_step or 1))
    mode = (frame_mode or "All Frames").strip()

    if mode == "Single Frame":
        target = int(start_frame) if int(start_frame or 0) > 0 else frame_numbers[0]
        # Pick exact match or nearest frame
        best_idx = min(range(len(frame_numbers)), key=lambda i: abs(frame_numbers[i] - target))
        return [best_idx]

    if mode == "Frame Range":
        sf = int(start_frame) if int(start_frame or 0) > 0 else frame_numbers[0]
        ef = int(end_frame) if int(end_frame or 0) > 0 else frame_numbers[-1]
        if ef < sf:
            ef = sf
        indices = [i for i, fn in enumerate(frame_numbers) if sf <= fn <= ef]
        indices = indices[::step]
    else:
        indices = list(range(0, len(frame_numbers), step))

    cap = int(max_frames or 0)
    if cap > 0:
        indices = indices[:cap]
    return indices


def _load_movie_numpy(
    movie_path: str,
    shot_start_frame: int,
    frame_mode: str,
    start_frame: int,
    end_frame: int,
    frame_step: int,
    max_frames: int,
) -> Tuple[np.ndarray, np.ndarray, float, int]:
    """
    Decode movie frames via PyAV (`av`) with FFmpeg raw-pipe fallback.
    Returns `(rgb_batch, alpha_batch, fps, resolved_start_frame)`.
    """
    step = max(1, int(frame_step or 1))
    cap = max(0, int(max_frames or 0))
    mode = (frame_mode or "All Frames").strip()

    # Convert shot timeline frames (e.g. 1001..1065) to 0-based movie frame indices
    base_sf = int(shot_start_frame or 1001)
    if mode == "Single Frame":
        target_f = int(start_frame) if int(start_frame or 0) > 0 else base_sf
        idx_start = max(0, target_f - base_sf) if target_f >= base_sf else max(0, target_f - 1)
        idx_end = idx_start
        resolved_sf = target_f
    elif mode == "Frame Range":
        sf = int(start_frame) if int(start_frame or 0) > 0 else base_sf
        ef = int(end_frame) if int(end_frame or 0) > 0 else 0
        idx_start = max(0, sf - base_sf) if sf >= base_sf else max(0, sf - 1)
        idx_end = (max(idx_start, ef - base_sf) if ef >= base_sf else max(idx_start, ef - 1)) if ef > 0 else -1
        resolved_sf = sf
    else:
        idx_start = 0
        idx_end = -1
        resolved_sf = base_sf

    try:
        import av  # type: ignore

        rgb_list: List[np.ndarray] = []
        alpha_list: List[np.ndarray] = []
        fps = 24.0
        with av.open(movie_path) as container:
            vstream = container.streams.video[0]
            if vstream.average_rate:
                fps = float(vstream.average_rate)
            elif vstream.base_rate:
                fps = float(vstream.base_rate)
            pix_fmt_name = (vstream.format.name if vstream.format else "").lower()
            has_alpha = "a" in pix_fmt_name and ("rgba" in pix_fmt_name or "yuva" in pix_fmt_name or "gbrap" in pix_fmt_name)

            for f_idx, frame in enumerate(container.decode(vstream)):
                if f_idx < idx_start:
                    continue
                if idx_end >= 0 and f_idx > idx_end:
                    break
                if (f_idx - idx_start) % step != 0:
                    continue
                if has_alpha:
                    arr = frame.to_ndarray(format="rgba").astype(np.float32) / 255.0
                    rgb_list.append(arr[..., :3])
                    alpha_list.append(arr[..., 3])
                else:
                    arr = frame.to_ndarray(format="rgb24").astype(np.float32) / 255.0
                    rgb_list.append(arr)
                    alpha_list.append(np.ones((arr.shape[0], arr.shape[1]), dtype=np.float32))
                if cap > 0 and len(rgb_list) >= cap:
                    break

        if not rgb_list:
            raise RuntimeError(f"No video frames decoded from {movie_path} for requested range.")
        return np.stack(rgb_list, axis=0), np.stack(alpha_list, axis=0), fps, resolved_sf
    except ImportError:
        pass

    # Fallback via bundled FFmpeg
    ffmpeg_exe = _require_ffmpeg()
    info = probe_media_stream(movie_path)
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    fps = float(info.get("fps") or 24.0)
    if w <= 0 or h <= 0:
        raise RuntimeError(f"Could not probe video dimensions for {movie_path}")

    cmd = [
        ffmpeg_exe, "-hide_banner", "-loglevel", "error",
        "-i", movie_path,
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, **_subprocess_kwargs(timeout=120))
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg failed decoding movie: {res.stderr.decode('utf-8', errors='replace')}")
    frame_bytes = w * h * 3
    total = len(res.stdout) // frame_bytes
    rgb_list = []
    for f_idx in range(total):
        if f_idx < idx_start:
            continue
        if idx_end >= 0 and f_idx > idx_end:
            break
        if (f_idx - idx_start) % step != 0:
            continue
        chunk = res.stdout[f_idx * frame_bytes:(f_idx + 1) * frame_bytes]
        arr = np.frombuffer(chunk, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32) / 255.0
        rgb_list.append(arr)
        if cap > 0 and len(rgb_list) >= cap:
            break
    if not rgb_list:
        raise RuntimeError(f"No frames decoded from {movie_path}.")
    rgb_batch = np.stack(rgb_list, axis=0)
    alpha_batch = np.ones((rgb_batch.shape[0], h, w), dtype=np.float32)
    return rgb_batch, alpha_batch, fps, resolved_sf


def load_media_item(
    vfx_root: str,
    item: MediaItem,
    frame_mode: str = "All Frames",
    start_frame: int = 0,
    end_frame: int = 0,
    frame_step: int = 1,
    max_frames: int = 0,
    color_transform: str = "Auto (Linear EXR -> sRGB)",
    exposure: float = 0.0,
) -> Dict[str, Any]:
    """
    Load a resolved MediaItem (sequence, still, or movie) into ComfyUI-ready tensors & metadata.

    Returns dict with:
        images: torch.Tensor `[B, H, W, 3]` float32
        mask: torch.Tensor `[B, H, W]` float32 (ComfyUI convention: 1.0 = transparent/masked)
        video: optional ComfyUI Video object (VideoFromFile / VideoFromComponents)
        fps: float
        start_frame: int
        frame_count: int
        width: int
        height: int
        shot_id: str
        file_path: str
    """
    import torch  # type: ignore

    specs = get_shot_specs(vfx_root, item.shot_id)
    shot_fps = float(specs["fps"] or 24.0)
    shot_sf = int(specs["start_frame"] or 1001)
    ext = (item.ext or "").lower()
    video_obj = None

    if item.is_sequence:
        folder = item.folder_path or item.version_dir
        frames = list_sequence_frames(folder, expected_ext=ext)
        if not frames:
            raise FileNotFoundError(f"No sequence frames found in {folder}")
        frame_nums = [fn for fn, _ in frames]
        indices = _select_frame_indices(frame_nums, frame_mode, start_frame, end_frame, frame_step, max_frames)
        if not indices:
            raise ValueError(
                f"No frames matched range in {folder} (available: {frame_nums[0]}-{frame_nums[-1]})."
            )

        rgb_list: List[np.ndarray] = []
        alpha_list: List[np.ndarray] = []
        is_exr_any = False
        target_hw: Optional[Tuple[int, int]] = None
        for idx in indices:
            _, fpath = frames[idx]
            rgb, alpha, is_exr = read_image_file_numpy(fpath)
            is_exr_any = is_exr_any or is_exr
            if target_hw is None:
                target_hw = (rgb.shape[0], rgb.shape[1])
            elif (rgb.shape[0], rgb.shape[1]) != target_hw:
                # Resize mismatched frame defensively to match first frame
                pil_rgb = Image.fromarray(np.clip(rgb * 255.0, 0, 255).astype(np.uint8)).resize(
                    (target_hw[1], target_hw[0]), Image.Resampling.LANCZOS
                )
                rgb = np.asarray(pil_rgb, dtype=np.float32) / 255.0
                alpha = np.ones(target_hw, dtype=np.float32)
            rgb = apply_color_transform(rgb, color_transform, is_exr=is_exr, direction="load", exposure=exposure)
            rgb_list.append(rgb)
            alpha_list.append(alpha)

        rgb_batch = np.stack(rgb_list, axis=0)
        alpha_batch = np.stack(alpha_list, axis=0)
        resolved_sf = frame_nums[indices[0]]
        fps = shot_fps
        resolved_path = item.nuke_pattern or item.first_file_path
    elif ext in MOVIE_EXTENSIONS:
        fpath = item.first_file_path
        if not fpath or not os.path.isfile(fpath):
            raise FileNotFoundError(f"Movie file not found: {fpath}")
        rgb_batch, alpha_batch, movie_fps, resolved_sf = _load_movie_numpy(
            fpath,
            shot_start_frame=shot_sf,
            frame_mode=frame_mode,
            start_frame=start_frame,
            end_frame=end_frame,
            frame_step=frame_step,
            max_frames=max_frames,
        )
        rgb_batch = apply_color_transform(rgb_batch, color_transform, is_exr=False, direction="load", exposure=exposure)
        fps = movie_fps if movie_fps > 0 else shot_fps
        resolved_path = fpath.replace("\\", "/")
        try:
            from comfy_api.latest import InputImpl  # type: ignore

            video_obj = InputImpl.VideoFromFile(fpath)
        except Exception:
            video_obj = None
    else:
        fpath = item.first_file_path
        if not fpath or not os.path.isfile(fpath):
            raise FileNotFoundError(f"Image file not found: {fpath}")
        rgb, alpha, is_exr = read_image_file_numpy(fpath)
        rgb = apply_color_transform(rgb, color_transform, is_exr=is_exr, direction="load", exposure=exposure)
        rgb_batch = rgb[None, ...]
        alpha_batch = alpha[None, ...]
        resolved_sf = shot_sf
        fps = shot_fps
        resolved_path = fpath.replace("\\", "/")

    images_tensor = torch.from_numpy(np.ascontiguousarray(rgb_batch, dtype=np.float32))
    mask_tensor = torch.from_numpy(np.ascontiguousarray(1.0 - np.clip(alpha_batch, 0.0, 1.0), dtype=np.float32))

    # Build a native ComfyUI VIDEO wrapper for image sequences / stills when available
    if video_obj is None:
        try:
            from comfy_api.latest import InputImpl, Types  # type: ignore

            video_obj = InputImpl.VideoFromComponents(
                Types.VideoComponents(
                    images=images_tensor,
                    audio=None,
                    frame_rate=Fraction(fps).limit_denominator(10000),
                )
            )
        except Exception:
            video_obj = None

    b, h, w, _ = images_tensor.shape
    return {
        "images": images_tensor,
        "mask": mask_tensor,
        "video": video_obj,
        "fps": float(fps),
        "start_frame": int(resolved_sf),
        "frame_count": int(b),
        "width": int(w),
        "height": int(h),
        "shot_id": item.shot_id,
        "file_path": resolved_path,
    }


# =============================================================================
# IMAGE / EXR / VIDEO WRITERS
# =============================================================================

def _write_png8_frame(
    rgb: np.ndarray,
    alpha: Optional[np.ndarray],
    out_path: str,
    prompt: Any = None,
    extra_pnginfo: Optional[Dict[str, Any]] = None,
) -> None:
    rgb_u8 = np.round(np.clip(rgb, 0.0, 1.0) * 255.0).astype(np.uint8)
    if alpha is not None:
        a_u8 = np.round(np.clip(alpha, 0.0, 1.0) * 255.0).astype(np.uint8)
        img = Image.fromarray(np.concatenate([rgb_u8, a_u8[..., None]], axis=-1), mode="RGBA")
    else:
        img = Image.fromarray(rgb_u8, mode="RGB")

    pnginfo = PngInfo()
    if prompt is not None:
        try:
            pnginfo.add_text("prompt", json.dumps(prompt))
        except Exception:
            pass
    if isinstance(extra_pnginfo, dict):
        for k, v in extra_pnginfo.items():
            try:
                pnginfo.add_text(str(k), json.dumps(v))
            except Exception:
                pass
    img.save(out_path, format="PNG", pnginfo=pnginfo, compress_level=4)


def _write_png16_frame(rgb: np.ndarray, alpha: Optional[np.ndarray], out_path: str) -> None:
    ffmpeg_exe = _require_ffmpeg()
    h, w = rgb.shape[:2]
    rgb16 = np.round(np.clip(rgb, 0.0, 1.0) * 65535.0).astype("<u2")
    if alpha is not None:
        a16 = np.round(np.clip(alpha, 0.0, 1.0) * 65535.0).astype("<u2")
        payload = np.concatenate([rgb16, a16[..., None]], axis=-1).tobytes()
        pix_fmt = "rgba64le"
    else:
        payload = rgb16.tobytes()
        pix_fmt = "rgb48le"

    cmd = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", pix_fmt, "-s", f"{w}x{h}",
        "-i", "pipe:0",
        "-frames:v", "1",
        "-c:v", "png",
        out_path,
    ]
    res = subprocess.run(cmd, input=payload, capture_output=True, **_subprocess_kwargs(timeout=30))
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg 16-bit PNG write failed: {res.stderr.decode('utf-8', errors='replace')}")


def _write_exr_frame(
    rgb: np.ndarray,
    alpha: Optional[np.ndarray],
    out_path: str,
    bit_depth: int = 16,
) -> None:
    ffmpeg_exe = _require_ffmpeg()
    h, w = rgb.shape[:2]
    # gbrpf32le / gbrapf32le planar channel order: G, B, R (, A)
    if alpha is not None:
        planar = np.stack([rgb[..., 1], rgb[..., 2], rgb[..., 0], alpha], axis=0).astype("<f4", copy=False)
        pix_fmt = "gbrapf32le"
    else:
        planar = np.stack([rgb[..., 1], rgb[..., 2], rgb[..., 0]], axis=0).astype("<f4", copy=False)
        pix_fmt = "gbrpf32le"

    payload = planar.tobytes()
    base_pre = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", pix_fmt, "-s", f"{w}x{h}",
        "-i", "pipe:0",
    ]
    base_post = [
        "-frames:v", "1",
        "-c:v", "exr",
        "-format", "half" if bit_depth == 16 else "float",
        "-compression", "zip1",
        out_path,
    ]

    # FFmpeg 8+ auto-premultiplies straight RGBA when encoding EXR unless alpha_mode=premultiplied is declared;
    # fall back cleanly if an older external FFmpeg build doesn't recognize setparams=alpha_mode.
    cmd = base_pre + (["-vf", "setparams=alpha_mode=premultiplied"] if alpha is not None else []) + base_post
    res = subprocess.run(cmd, input=payload, capture_output=True, **_subprocess_kwargs(timeout=30))
    if res.returncode != 0 and alpha is not None:
        res = subprocess.run(base_pre + base_post, input=payload, capture_output=True, **_subprocess_kwargs(timeout=30))
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg EXR write failed: {res.stderr.decode('utf-8', errors='replace')}")


def _write_movie_ffmpeg(
    rgb_batch: np.ndarray,
    alpha_batch: Optional[np.ndarray],
    out_path: str,
    codec_key: str,
    fps: float,
) -> None:
    ffmpeg_exe = _require_ffmpeg()
    n_frames, h, w, _ = rgb_batch.shape
    fps_str = f"{max(1.0, float(fps or 24.0)):.6g}"

    if codec_key == "mp4_h264":
        in_pix = "rgb24"
        vf = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
        enc_args = ["-vf", vf, "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    elif codec_key == "mov_prores422hq":
        in_pix = "rgb48le"
        enc_args = ["-c:v", "prores_ks", "-profile:v", "3", "-pix_fmt", "yuv422p10le", "-vendor", "apl0"]
    elif codec_key == "mov_prores4444":
        in_pix = "rgba64le" if alpha_batch is not None else "rgb48le"
        out_pix = "yuva444p10le" if alpha_batch is not None else "yuv444p10le"
        enc_args = ["-c:v", "prores_ks", "-profile:v", "4", "-pix_fmt", out_pix, "-vendor", "apl0"]
    else:
        raise ValueError(f"Unsupported movie codec key: {codec_key}")

    cmd = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", in_pix, "-s", f"{w}x{h}", "-r", fps_str,
        "-i", "pipe:0",
        *enc_args,
        out_path,
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_subprocess_kwargs(),
    )
    assert proc.stdin is not None
    try:
        for i in range(n_frames):
            frame_rgb = np.clip(rgb_batch[i], 0.0, 1.0)
            if in_pix == "rgb24":
                proc.stdin.write(np.round(frame_rgb * 255.0).astype(np.uint8).tobytes())
            elif in_pix == "rgb48le":
                proc.stdin.write(np.round(frame_rgb * 65535.0).astype("<u2").tobytes())
            else:
                rgb16 = np.round(frame_rgb * 65535.0).astype("<u2")
                a16 = np.round(np.clip(alpha_batch[i], 0.0, 1.0) * 65535.0).astype("<u2")
                proc.stdin.write(np.concatenate([rgb16, a16[..., None]], axis=-1).tobytes())
        proc.stdin.close()
    except Exception:
        proc.kill()
        proc.wait()
        raise

    _, stderr = proc.communicate(timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg movie encode failed ({codec_key}): {stderr.decode('utf-8', errors='replace')}")


def _write_workflow_provenance_copy(
    out_dir: str,
    base_name: str,
    prompt: Any = None,
    extra_pnginfo: Optional[Dict[str, Any]] = None,
) -> str:
    """Save companion `<base_name>.workflow.json` sidecar inside the rendered version folder."""
    wf_path = os.path.join(out_dir, f"{base_name}.workflow.json")
    workflow_obj = extra_pnginfo.get("workflow") if isinstance(extra_pnginfo, dict) else None
    payload: Any
    if isinstance(workflow_obj, dict):
        payload = workflow_obj
    else:
        payload = {"prompt": prompt, "extra_pnginfo": extra_pnginfo or {}}
    try:
        with open(wf_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        return wf_path
    except Exception:
        return ""


def _create_comfy_temp_previews(
    rgb_batch: np.ndarray,
    max_preview_frames: int = 8,
) -> List[Dict[str, str]]:
    """Save lightweight PNG preview(s) into ComfyUI temp/ so the Save node shows an in-canvas preview."""
    try:
        import folder_paths  # type: ignore

        temp_dir = folder_paths.get_temp_directory()
    except Exception:
        return []
    if not temp_dir:
        return []
    os.makedirs(temp_dir, exist_ok=True)
    n = rgb_batch.shape[0]
    if n <= max_preview_frames:
        pick_indices = list(range(n))
    else:
        pick_indices = sorted({int(round(i * (n - 1) / (max_preview_frames - 1))) for i in range(max_preview_frames)})

    tag = uuid.uuid4().hex[:10]
    previews: List[Dict[str, str]] = []
    for k, idx in enumerate(pick_indices):
        fname = f"vfx_pipe_preview_{tag}_{k:03d}.png"
        fpath = os.path.join(temp_dir, fname)
        arr_u8 = np.round(np.clip(rgb_batch[idx], 0.0, 1.0) * 255.0).astype(np.uint8)
        Image.fromarray(arr_u8, mode="RGB").save(fpath, format="PNG", compress_level=1)
        previews.append({"filename": fname, "subfolder": "", "type": "temp"})
    return previews


def _prepare_alpha_batch(
    n_frames: int,
    h: int,
    w: int,
    images_np: np.ndarray,
    mask_tensor: Any = None,
    invert_mask: bool = True,
) -> Optional[np.ndarray]:
    """Extract alpha channel from optional ComfyUI MASK tensor or 4-channel RGBA image tensor."""
    if mask_tensor is not None:
        m = mask_tensor.detach().cpu().numpy().astype(np.float32)
        if m.ndim == 2:
            m = m[None, ...]
        if m.shape[0] == 1 and n_frames > 1:
            m = np.repeat(m, n_frames, axis=0)
        elif m.shape[0] < n_frames:
            pad = np.repeat(m[-1:], n_frames - m.shape[0], axis=0)
            m = np.concatenate([m, pad], axis=0)
        elif m.shape[0] > n_frames:
            m = m[:n_frames]
        if m.shape[1] != h or m.shape[2] != w:
            resized = []
            for i in range(n_frames):
                pm = Image.fromarray(np.round(np.clip(m[i], 0.0, 1.0) * 255.0).astype(np.uint8), mode="L")
                pm = pm.resize((w, h), Image.Resampling.BILINEAR)
                resized.append(np.asarray(pm, dtype=np.float32) / 255.0)
            m = np.stack(resized, axis=0)
        alpha = (1.0 - np.clip(m, 0.0, 1.0)) if invert_mask else np.clip(m, 0.0, 1.0)
        return alpha.astype(np.float32, copy=False)

    if images_np.ndim == 4 and images_np.shape[-1] >= 4:
        return np.clip(images_np[..., 3], 0.0, 1.0).astype(np.float32, copy=False)
    return None


def save_media_to_shot(
    vfx_root: str,
    shot_id: str,
    identifier: str,
    version_mode: str,
    manual_version: int,
    file_format: str,
    color_transform: str,
    start_frame: int,
    fps: float,
    single_frame_naming: str = "Frame Numbered",
    images_tensor: Any = None,
    video_input: Any = None,
    mask_tensor: Any = None,
    invert_mask: bool = True,
    update_thumbnail: bool = True,
    save_workflow_copy: bool = True,
    workflow_version: str = "",
    prompt: Any = None,
    extra_pnginfo: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Export IMAGE tensor batch (and optional MASK) or VIDEO object directly into
    `<vfx_root>/<SEQ>/<SHOT>/media/<identifier>/<v####>/`.
    """
    if images_tensor is None and video_input is None:
        raise ValueError("Connect either 'images' or 'video' to VFX Save Media.")

    resolved_fps = float(fps or 24.0)
    if images_tensor is None and video_input is not None:
        components = video_input.get_components()
        images_tensor = components.images
        if components.frame_rate and float(components.frame_rate) > 0:
            resolved_fps = float(components.frame_rate)

    images_np = images_tensor.detach().cpu().numpy().astype(np.float32)
    if images_np.ndim == 3:
        images_np = images_np[None, ...]

    n_frames, h, w = images_np.shape[:3]
    rgb_display = np.clip(np.nan_to_num(images_np[..., :3], nan=0.0), 0.0, 1.0)
    alpha_batch = _prepare_alpha_batch(n_frames, h, w, images_np, mask_tensor=mask_tensor, invert_mask=invert_mask)

    spec = build_media_output_spec(
        vfx_root=vfx_root,
        shot_id=shot_id,
        identifier=identifier,
        version_mode=version_mode,
        manual_version=manual_version,
        workflow_version=workflow_version,
        file_format=file_format,
        single_frame_naming=single_frame_naming,
        frame_count=n_frames,
        start_frame=start_frame,
    )
    if not spec:
        raise ValueError(f"Invalid project root ({vfx_root!r}) or Shot ID ({shot_id!r}).")

    out_dir = spec["out_dir"]
    base_name = spec["base_name"]
    ext = spec["ext"]
    is_movie = spec["is_movie"]
    is_exr = spec["is_exr"]
    bit_depth = spec["bit_depth"]
    codec_key = spec["codec_key"]
    resolved_ver = spec["resolved_version"]

    os.makedirs(out_dir, exist_ok=True)

    rgb_out = apply_color_transform(
        images_np[..., :3],
        mode=color_transform,
        is_exr=is_exr,
        direction="save",
    )

    written_files: List[str] = []
    if is_movie:
        out_path = os.path.join(out_dir, f"{base_name}.{ext}")
        _write_movie_ffmpeg(rgb_out, alpha_batch, out_path, codec_key=codec_key, fps=resolved_fps)
        written_files.append(out_path)
    else:
        use_seq = spec["is_sequence"]
        sf = int(start_frame)
        for i in range(n_frames):
            if use_seq:
                fname = f"{base_name}.{sf + i:04d}.{ext}"
            else:
                fname = f"{base_name}.{ext}"
            out_path = os.path.join(out_dir, fname)
            a_frame = alpha_batch[i] if alpha_batch is not None else None
            if codec_key == "png8":
                _write_png8_frame(rgb_out[i], a_frame, out_path, prompt=prompt, extra_pnginfo=extra_pnginfo)
            elif codec_key == "png16":
                _write_png16_frame(rgb_out[i], a_frame, out_path)
            elif codec_key in ("exr16", "exr32"):
                _write_exr_frame(rgb_out[i], a_frame, out_path, bit_depth=bit_depth)
            else:
                _write_png8_frame(rgb_out[i], a_frame, out_path, prompt=prompt, extra_pnginfo=extra_pnginfo)
            written_files.append(out_path)

    if save_workflow_copy:
        _write_workflow_provenance_copy(out_dir, base_name, prompt=prompt, extra_pnginfo=extra_pnginfo)

    thumb_path = ""
    if update_thumbnail:
        try:
            repo = ProjectRepository()
            project = repo.load(spec["vfx_root"])
            inspected = repo.inspect_media_folder(out_dir)
            if inspected:
                media_dict = {
                    "shot_id": spec["shot_id"],
                    "category": "media",
                    "identifier": spec["identifier"],
                    "version": resolved_ver,
                    "version_dir": out_dir,
                    **inspected,
                }
                thumb_path = generate_media_thumbnail(project, media_dict, force=True) or ""
        except Exception as exc:
            print(f"[VFX Pipeline ComfyUI] Thumbnail update skipped: {exc}")

    previews = _create_comfy_temp_previews(rgb_display)

    return {
        "output_path": spec["output_pattern"],
        "out_dir": out_dir,
        "resolved_version": resolved_ver,
        "written_files": written_files,
        "thumb_path": thumb_path,
        "previews": previews,
    }

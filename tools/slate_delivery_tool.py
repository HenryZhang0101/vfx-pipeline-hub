from dataclasses import dataclass, field
import datetime
import fractions
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import (
    DEFAULT_EXPORT_FOLDER,
    DEFAULT_SLATE_DISCLAIMER,
    FOLDER_EXPORTS,
    PIPELINE_ASSETS_DIR,
    SEQUENCE_EXTENSIONS,
    get_default_artist_name,
    get_ffmpeg_bin,
    get_ffprobe_bin,
    get_slate_logo_path,
    load_user_settings,
)
from core.color import (
    ColorTransformSpec,
    build_ffmpeg_color_filters,
    inspect_ocio_config,
)
from core.storage import MEDIA_META_FILENAME, ProjectRepository
from core.thumbnails import generate_media_thumbnail
from core.timecode import format_shot_id, split_shot_id
from tools.base_tool import BaseToolPlugin
from tools.media_ingester import normalize_version_str, sanitize_filename_stem, sanitize_path_token


# ---------------------------------------------------------------------------
# Color & Typography Constants (Exact 1080p calibration from vfx_slate/renderer.py
# matching Xin_Studio_VFX_Review_Effect_v7.2_Logo.setting)
# ---------------------------------------------------------------------------

# 11-step neutral grayscale patches calibrated to Fusion display output
GRAY_BARS: List[Tuple[float, Tuple[int, int, int]]] = [
    (0.090909, (12, 12, 12)),
    (0.172727, (28, 28, 28)),
    (0.254545, (48, 48, 48)),
    (0.336364, (72, 72, 72)),
    (0.418182, (100, 100, 100)),
    (0.500000, (132, 132, 132)),
    (0.581818, (166, 166, 166)),
    (0.663636, (198, 198, 198)),
    (0.745455, (224, 224, 224)),
    (0.827273, (242, 242, 242)),
    (0.909091, (254, 254, 254)),
]

# 7-step SMPTE/QC color reference bars calibrated to Fusion display output
COLOR_BARS: List[Tuple[float, Tuple[int, int, int]]] = [
    (0.114286, (235, 235, 235)),  # White / Gray
    (0.242857, (243, 248, 0)),    # Yellow
    (0.371429, (0, 238, 235)),    # Cyan
    (0.500000, (0, 245, 0)),      # Green
    (0.628571, (248, 0, 245)),    # Magenta
    (0.757143, (248, 8, 18)),     # Red
    (0.885714, (12, 8, 246)),     # Blue
]


def _subprocess_flags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _float_rgb(r: float, g: float, b: float) -> Tuple[int, int, int]:
    return (
        max(0, min(255, int(round(r * 255)))),
        max(0, min(255, int(round(g * 255)))),
        max(0, min(255, int(round(b * 255)))),
    )


def _norm_to_px(nx: float, ny: float, width: int, height: int) -> Tuple[int, int]:
    """Convert Fusion bottom-left normalized (0..1) coords to Pillow top-left pixel coords."""
    px = int(round(nx * width))
    py = int(round((1.0 - ny) * height))
    return px, py


def _rect_from_center(
    cx: float, cy: float, w_norm: float, h_norm: float, width: int, height: int
) -> Tuple[int, int, int, int]:
    """Convert Fusion RectangleMask (Center, Width, Height) to Pillow (x0, y0, x1, y1)."""
    x0 = int(round((cx - w_norm / 2.0) * width))
    x1 = int(round((cx + w_norm / 2.0) * width))
    y_center = (1.0 - cy) * height
    half_h = (h_norm * height) / 2.0
    y0 = int(round(y_center - half_h))
    y1 = max(y0 + 1, int(round(y_center + half_h)))
    return (x0, y0, x1, y1)


def _get_bold_font_path() -> Optional[str]:
    """Resolve Bold grotesque font matching 'Helvetica Neue Bold' across Windows & macOS."""
    fonts_dir = os.path.join(PIPELINE_ASSETS_DIR, "fonts")
    if os.path.isdir(fonts_dir):
        for fn in sorted(os.listdir(fonts_dir)):
            if fn.lower().endswith((".ttf", ".otf", ".ttc")):
                return os.path.join(fonts_dir, fn)

    if sys.platform == "win32":
        win_fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        for cand in ("HelveticaNeue-Bold.ttf", "arialbd.ttf", "segoeuib.ttf", "calibrib.ttf"):
            p = os.path.join(win_fonts, cand)
            if os.path.isfile(p):
                return p
    elif sys.platform == "darwin":
        for cand in (
            "/System/Library/Fonts/HelveticaNeue.ttc",
            "/System/Library/Fonts/Helvetica.ttc",
            "/Library/Fonts/Arial Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        ):
            if os.path.isfile(cand):
                return cand
    else:
        for cand in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        ):
            if os.path.isfile(cand):
                return cand
    return None


def _load_font(size_px: int):
    from PIL import ImageFont

    font_path = _get_bold_font_path()
    size_px = max(10, int(size_px))
    if font_path:
        try:
            if font_path.lower().endswith(".ttc"):
                try:
                    return ImageFont.truetype(font_path, size=size_px, index=1)
                except Exception:
                    return ImageFont.truetype(font_path, size=size_px, index=0)
            return ImageFont.truetype(font_path, size=size_px)
        except Exception:
            pass
    return ImageFont.load_default()


def frame_to_smpte_timecode(frame_num: int, fps_float: float) -> str:
    """Converts a frame number (e.g. 1000 or 1001) to non-drop SMPTE timecode HH:MM:SS:FF."""
    timebase = max(1, int(round(fps_float)))
    total_frames = max(0, int(frame_num))
    ff = total_frames % timebase
    total_seconds = total_frames // timebase
    ss = total_seconds % 60
    total_minutes = total_seconds // 60
    mm = total_minutes % 60
    hh = total_minutes // 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def render_slate_image(
    first_frame_image_path: str,
    output_slate_png: str,
    metadata: Dict[str, str],
    width: int = 1920,
    height: int = 1080,
    logo_path: Optional[str] = None,
    studio_name: str = "",
    disclaimer: Optional[str] = None,
) -> str:
    r"""
    Render the 1-frame VFX Review Slate card (Frame 1000) matching the calibrated
    1080p normalized Fusion slate layout.
    """
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

    W = int(width)
    H = int(height)

    if first_frame_image_path and os.path.isfile(first_frame_image_path):
        source_frame = Image.open(first_frame_image_path).convert("RGB")
        if source_frame.size != (W, H):
            source_frame = source_frame.resize((W, H), Image.Resampling.LANCZOS)
    else:
        source_frame = Image.new("RGB", (W, H), (28, 30, 34))

    # 1. BlurBG (XBlurSize=24, YBlurSize=24) & DarkBG (Gain=0.82, Saturation=0.88)
    blur_radius = max(8.0, (W / 1920.0) * 28.0)
    bg = source_frame.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    bg = ImageEnhance.Color(bg).enhance(0.88)
    bg = ImageEnhance.Brightness(bg).enhance(0.82)

    canvas = bg.convert("RGBA")

    # 2. Thumb (Center={0.26, 0.505}, Size=0.42)
    thumb_w = int(round(W * 0.42))
    thumb_h = int(round(H * 0.42))
    thumb_img = source_frame.resize((thumb_w, thumb_h), Image.Resampling.LANCZOS).convert("RGBA")
    thumb_cx, thumb_cy = _norm_to_px(0.26, 0.505, W, H)
    thumb_x0 = thumb_cx - thumb_w // 2
    thumb_y0 = thumb_cy - thumb_h // 2
    canvas.paste(thumb_img, (thumb_x0, thumb_y0))

    draw = ImageDraw.Draw(canvas)

    # 3. QC Reference Bars: 11 Neutral Grayscale Patches (Y=0.255, W=0.082418, H=0.026)
    for cx, rgb_gray in GRAY_BARS:
        box = _rect_from_center(cx, 0.255, 0.082418, 0.026, W, H)
        draw.rectangle(box, fill=rgb_gray)

    # 4. QC Reference Bars: 7 Color Reference Bars (Y=0.205, W=0.129171, H=0.026)
    for cx, rgb_col in COLOR_BARS:
        box = _rect_from_center(cx, 0.205, 0.129171, 0.026, W, H)
        draw.rectangle(box, fill=rgb_col)

    # 5. Divider Line (Center={0.5, 0.165}, Width=0.90, Height=0.0018, RGB=0.92)
    div_box = _rect_from_center(0.5, 0.165, 0.90, 0.0018, W, H)
    draw.rectangle(div_box, fill=_float_rgb(0.92, 0.92, 0.92))

    # 6. Typography Helper
    # In Fusion TextPlus, Size is normalized to image WIDTH (W), where W * fusion_size * 0.686
    # (= H * fusion_size * 1.22 on 16:9) produces the exact cap-height of Fusion's 1080p render.
    def draw_fusion_text(
        text: str,
        nx: float,
        ny: float,
        fusion_size: float,
        rgb_float: Tuple[float, float, float],
        left_aligned: bool = False,
    ) -> None:
        px, py = _norm_to_px(nx, ny, W, H)
        font_px = max(12, int(round(W * fusion_size * 0.686)))
        font = _load_font(font_px)
        color = _float_rgb(*rgb_float)
        anchor = "lm" if left_aligned else "mm"
        draw.text((px, py), str(text), font=font, fill=color, anchor=anchor)

    # Header: "VFX REVIEW" (Size=0.052, Center={0.155, 0.855}, RGB=0.96)
    draw_fusion_text("VFX REVIEW", 0.155, 0.855, 0.052, (0.96, 0.96, 0.96), left_aligned=False)

    # Right Metadata Column (Left-aligned at X=0.565, matching HorizontalLeftCenterRight=-1)
    label_rgb = (0.72, 0.72, 0.72)
    value_rgb = (0.97, 0.97, 0.97)

    # SHOT ID
    draw_fusion_text("SHOT ID", 0.565, 0.705, 0.022, label_rgb, left_aligned=True)
    draw_fusion_text(metadata.get("shot_id", "SHOT_0010"), 0.565, 0.665, 0.027, value_rgb, left_aligned=True)

    # VERSION
    draw_fusion_text("VERSION", 0.565, 0.585, 0.022, label_rgb, left_aligned=True)
    draw_fusion_text(metadata.get("version", "V001"), 0.565, 0.545, 0.027, value_rgb, left_aligned=True)

    # DATE
    draw_fusion_text("DATE", 0.565, 0.465, 0.022, label_rgb, left_aligned=True)
    draw_fusion_text(metadata.get("date", "----"), 0.565, 0.425, 0.027, value_rgb, left_aligned=True)

    # FRAMES
    draw_fusion_text("FRAMES", 0.565, 0.345, 0.022, label_rgb, left_aligned=True)
    draw_fusion_text(metadata.get("frames", "1001 - 1001 (1)"), 0.565, 0.305, 0.027, value_rgb, left_aligned=True)

    # Bottom Technical Row (Centered at respective X coords)
    bot_label_rgb = (0.62, 0.62, 0.62)
    bot_value_rgb = (0.92, 0.92, 0.92)

    # RESOLUTION
    draw_fusion_text("RESOLUTION", 0.089, 0.125, 0.0185, bot_label_rgb, left_aligned=False)
    draw_fusion_text(metadata.get("resolution", f"{W}x{H}"), 0.089, 0.088, 0.0215, bot_value_rgb, left_aligned=False)

    # FRAME RATE
    draw_fusion_text("FRAME RATE", 0.255, 0.125, 0.0185, bot_label_rgb, left_aligned=False)
    draw_fusion_text(metadata.get("fps", "24 fps"), 0.255, 0.088, 0.0215, bot_value_rgb, left_aligned=False)

    # COLOR SPACE / GAMMA
    draw_fusion_text("COLOR SPACE / GAMMA", 0.425, 0.125, 0.0185, bot_label_rgb, left_aligned=False)
    draw_fusion_text(metadata.get("color_space", "Rec.709 / 2.4"), 0.425, 0.088, 0.0215, bot_value_rgb, left_aligned=False)

    # Footer Disclaimer
    footer_text = DEFAULT_SLATE_DISCLAIMER if disclaimer is None else disclaimer.strip()
    if footer_text:
        draw_fusion_text(
            footer_text,
            0.705,
            0.125,
            0.015,
            (0.68, 0.68, 0.68),
            left_aligned=False,
        )

    # 7. Studio Logo Overlay (1080p Fusion Loader calibration: width ~0.266*W, Center={0.805, 0.865})
    if logo_path is None:
        logo_path = get_slate_logo_path()

    if logo_path and os.path.isfile(logo_path):
        try:
            logo_img = Image.open(logo_path).convert("RGBA")
            target_logo_w = max(16, int(round(W * 0.266)))
            aspect = logo_img.height / float(max(1, logo_img.width))
            target_logo_h = max(16, int(round(target_logo_w * aspect)))
            logo_resized = logo_img.resize((target_logo_w, target_logo_h), Image.Resampling.LANCZOS)
            logo_cx, logo_cy = _norm_to_px(0.805, 0.865, W, H)
            lx = logo_cx - target_logo_w // 2
            ly = logo_cy - target_logo_h // 2
            canvas.alpha_composite(logo_resized, dest=(lx, ly))
        except Exception:
            pass
    elif (studio_name or "").strip():
        draw_fusion_text(
            studio_name.strip().upper(),
            0.805,
            0.865,
            0.032,
            (0.95, 0.95, 0.95),
            left_aligned=False,
        )

    final_rgb = canvas.convert("RGB")
    if output_slate_png:
        os.makedirs(os.path.dirname(os.path.abspath(output_slate_png)), exist_ok=True)
        final_rgb.save(output_slate_png, format="PNG")
    return output_slate_png


# ---------------------------------------------------------------------------
# Media Converter Specifications: Codecs, Resolution Scaling & Built-in Presets
# ---------------------------------------------------------------------------

CODEC_PROFILES: List[Dict[str, Any]] = [
    # Video Codecs
    {
        "id": "h264",
        "label": "H.264 (AVC)",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mp4"],
        "default_ext": ".mov",
        "supports_crf": True,
        "default_crf": 16,
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv420p",
    },
    {
        "id": "h265",
        "label": "H.265 (HEVC)",
        "group": "Video",
        "kind": "video",
        "containers": [".mp4", ".mov"],
        "default_ext": ".mp4",
        "supports_crf": True,
        "default_crf": 18,
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv420p",
    },
    {
        "id": "prores_proxy",
        "label": "Apple ProRes 422 Proxy",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "0",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p10le",
    },
    {
        "id": "prores_lt",
        "label": "Apple ProRes 422 LT",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "1",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p10le",
    },
    {
        "id": "prores_422",
        "label": "Apple ProRes 422",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "2",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p10le",
    },
    {
        "id": "prores_hq",
        "label": "Apple ProRes 422 HQ",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "3",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p10le",
    },
    {
        "id": "prores_4444",
        "label": "Apple ProRes 4444",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "4",
        "requires_even": True,
        "supports_alpha": True,
        "pix_fmt": "yuv444p10le",
        "alpha_pix_fmt": "yuva444p10le",
    },
    {
        "id": "prores_4444xq",
        "label": "Apple ProRes 4444 XQ",
        "group": "Video",
        "kind": "video",
        "containers": [".mov"],
        "default_ext": ".mov",
        "prores_profile": "5",
        "requires_even": True,
        "supports_alpha": True,
        "pix_fmt": "yuv444p10le",
        "alpha_pix_fmt": "yuva444p10le",
    },
    {
        "id": "dnxhr_lb",
        "label": "Avid DNxHR LB",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mxf"],
        "default_ext": ".mov",
        "dnx_profile": "dnxhr_lb",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p",
    },
    {
        "id": "dnxhr_sq",
        "label": "Avid DNxHR SQ",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mxf"],
        "default_ext": ".mov",
        "dnx_profile": "dnxhr_sq",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p",
    },
    {
        "id": "dnxhr_hq",
        "label": "Avid DNxHR HQ",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mxf"],
        "default_ext": ".mov",
        "dnx_profile": "dnxhr_hq",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p",
    },
    {
        "id": "dnxhr_hqx",
        "label": "Avid DNxHR HQX (10-bit)",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mxf"],
        "default_ext": ".mov",
        "dnx_profile": "dnxhr_hqx",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv422p10le",
    },
    {
        "id": "dnxhr_444",
        "label": "Avid DNxHR 444 (10-bit)",
        "group": "Video",
        "kind": "video",
        "containers": [".mov", ".mxf"],
        "default_ext": ".mov",
        "dnx_profile": "dnxhr_444",
        "requires_even": True,
        "supports_alpha": False,
        "pix_fmt": "yuv444p10le",
    },
    # Image Sequences
    {
        "id": "exr_half",
        "label": "OpenEXR 16-bit Half (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".exr"],
        "default_ext": ".exr",
        "exr_format": "half",
        "supports_exr_comp": True,
        "supports_alpha": True,
        "requires_even": False,
        "is_linear_default": True,
        "pix_fmt": "gbrpf32le",
        "alpha_pix_fmt": "gbrapf32le",
    },
    {
        "id": "exr_float",
        "label": "OpenEXR 32-bit Float (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".exr"],
        "default_ext": ".exr",
        "exr_format": "float",
        "supports_exr_comp": True,
        "supports_alpha": True,
        "requires_even": False,
        "is_linear_default": True,
        "pix_fmt": "gbrpf32le",
        "alpha_pix_fmt": "gbrapf32le",
    },
    {
        "id": "dpx_10",
        "label": "DPX 10-bit (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".dpx"],
        "default_ext": ".dpx",
        "requires_even": False,
        "supports_alpha": False,
        "pix_fmt": "gbrp10be",
    },
    {
        "id": "png_8",
        "label": "PNG 8-bit (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".png"],
        "default_ext": ".png",
        "requires_even": False,
        "supports_alpha": True,
        "pix_fmt": "rgb24",
        "alpha_pix_fmt": "rgba",
    },
    {
        "id": "png_16",
        "label": "PNG 16-bit (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".png"],
        "default_ext": ".png",
        "requires_even": False,
        "supports_alpha": True,
        "pix_fmt": "rgb48be",
        "alpha_pix_fmt": "rgba64be",
    },
    {
        "id": "tiff_16",
        "label": "TIFF 16-bit (Sequence)",
        "group": "Image Sequence",
        "kind": "sequence",
        "containers": [".tif"],
        "default_ext": ".tif",
        "requires_even": False,
        "supports_alpha": False,
        "pix_fmt": "rgb48le",
    },
]

_CODEC_BY_ID: Dict[str, Dict[str, Any]] = {p["id"]: p for p in CODEC_PROFILES}

EXR_COMPRESSIONS: List[Tuple[str, str]] = [
    ("zip16", "ZIP16 (16-line)"),
    ("zip1", "ZIP1 (Scanline)"),
    ("rle", "RLE"),
    ("none", "Uncompressed"),
]

SCALE_FIT_MODES: List[Tuple[str, str]] = [
    ("fit_pad", "Fit / Letterbox"),
    ("fill_crop", "Fill / Center Crop"),
    ("fit_width", "Fit Width (Auto Height)"),
    ("stretch", "Stretch"),
]

COMMON_CONVERTER_VARIATIONS: List[str] = [
    "slated",
    "qc",
    "delivery",
    "review_hq",
    "proxy",
    "dnxhr",
    "exr",
]


def get_codec_profile(codec_id: str) -> Dict[str, Any]:
    return _CODEC_BY_ID.get(str(codec_id or "").strip().lower(), _CODEC_BY_ID["h264"])


@dataclass
class ResolutionSpec:
    """Output resolution and aspect-ratio scaling settings."""

    mode: str = "source"  # source | percent | custom
    width: int = 1920
    height: int = 1080
    percent: int = 100
    scale_fit: str = "fit_pad"  # fit_pad | fill_crop | fit_width | stretch

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "width": int(self.width),
            "height": int(self.height),
            "percent": int(self.percent),
            "scale_fit": self.scale_fit,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ResolutionSpec":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            mode=str(data.get("mode") or "source"),
            width=max(16, int(data.get("width") or 1920)),
            height=max(16, int(data.get("height") or 1080)),
            percent=max(10, min(400, int(data.get("percent") or 100))),
            scale_fit=str(data.get("scale_fit") or "fit_pad"),
        )


def resolve_output_resolution(
    src_w: int,
    src_h: int,
    res_spec: Optional[ResolutionSpec] = None,
    require_even: bool = True,
) -> Tuple[int, int]:
    """Compute final integer (width, height) given source dimensions and ResolutionSpec."""
    sw = max(2, int(src_w or 1920))
    sh = max(2, int(src_h or 1080))
    spec = res_spec or ResolutionSpec()
    mode = (spec.mode or "source").lower()

    if mode == "percent":
        factor = max(0.1, float(spec.percent or 100) / 100.0)
        w = max(2, int(round(sw * factor)))
        h = max(2, int(round(sh * factor)))
    elif mode in ("custom", "preset"):
        w = max(2, int(spec.width or sw))
        if (spec.scale_fit or "fit_pad").lower() == "fit_width":
            h = max(2, int(round(sh * (w / float(sw)))))
        else:
            h = max(2, int(spec.height or sh))
    else:
        w, h = sw, sh

    if require_even:
        w = max(2, (w // 2) * 2)
        h = max(2, (h // 2) * 2)
    return w, h


def build_scale_filter(
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    scale_fit: str = "fit_pad",
) -> str:
    """Return FFmpeg video scale/pad/crop filter expression targeting (out_w, out_h)."""
    if int(src_w) == int(out_w) and int(src_h) == int(out_h):
        return "setsar=1"
    fit = (scale_fit or "fit_pad").lower()
    if fit == "fit_pad":
        return (
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
        )
    if fit == "fill_crop":
        return (
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={out_w}:{out_h},setsar=1"
        )
    return f"scale={out_w}:{out_h}:flags=lanczos,setsar=1"


@dataclass
class ConversionSpec:
    """Complete Media Converter settings applied to a conversion job."""

    variation: str = "slated"
    include_slate: bool = True
    codec_id: str = "h264"
    container: str = ".mov"
    crf: int = 16
    exr_compression: str = "zip16"
    preserve_alpha: bool = False
    color: ColorTransformSpec = field(default_factory=ColorTransformSpec)
    resolution: ResolutionSpec = field(default_factory=ResolutionSpec)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "variation": self.variation,
            "include_slate": bool(self.include_slate),
            "codec_id": self.codec_id,
            "container": self.container,
            "crf": int(self.crf),
            "exr_compression": self.exr_compression,
            "preserve_alpha": bool(self.preserve_alpha),
            "color": self.color.to_dict(),
            "resolution": self.resolution.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ConversionSpec":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            variation=str(data.get("variation") or "slated"),
            include_slate=bool(data.get("include_slate", True)),
            codec_id=str(data.get("codec_id") or "h264"),
            container=str(data.get("container") or ".mov"),
            crf=int(data.get("crf", 16)),
            exr_compression=str(data.get("exr_compression") or "zip16"),
            preserve_alpha=bool(data.get("preserve_alpha", False)),
            color=ColorTransformSpec.from_dict(data.get("color")),
            resolution=ResolutionSpec.from_dict(data.get("resolution")),
        )


def build_builtin_converter_presets(ocio_config_path: str = "") -> Dict[str, Dict[str, Any]]:
    """Build standard VFX studio Media Converter presets using the active OCIO config defaults."""
    ocio_info = inspect_ocio_config(ocio_config_path)
    if ocio_info.get("available"):
        review_color = ColorTransformSpec(
            mode="ocio_display",
            ocio_config_path=ocio_config_path,
            input_colorspace="Auto",
            display=ocio_info.get("default_display", ""),
            view=ocio_info.get("default_view", ""),
        ).to_dict()
    else:
        review_color = ColorTransformSpec(
            mode="ffmpeg_preset",
            ffmpeg_preset="linear_to_rec709",
        ).to_dict()
    passthrough_color = ColorTransformSpec(mode="none", ocio_config_path=ocio_config_path).to_dict()
    source_res = ResolutionSpec(mode="source").to_dict()

    return {
        "QC Review (Slate + H.264)": {
            "variation": "slated",
            "include_slate": True,
            "codec_id": "h264",
            "container": ".mov",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": False,
            "color": review_color,
            "resolution": source_res,
        },
        "Clean QC (H.264)": {
            "variation": "qc",
            "include_slate": False,
            "codec_id": "h264",
            "container": ".mov",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": False,
            "color": review_color,
            "resolution": source_res,
        },
        "Client Delivery (ProRes 4444)": {
            "variation": "delivery",
            "include_slate": False,
            "codec_id": "prores_4444",
            "container": ".mov",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": True,
            "color": passthrough_color,
            "resolution": source_res,
        },
        "ProRes 422 HQ Review": {
            "variation": "review_hq",
            "include_slate": True,
            "codec_id": "prores_hq",
            "container": ".mov",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": False,
            "color": review_color,
            "resolution": source_res,
        },
        "DNxHR HQX 10-bit": {
            "variation": "dnxhr",
            "include_slate": False,
            "codec_id": "dnxhr_hqx",
            "container": ".mov",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": False,
            "color": review_color,
            "resolution": source_res,
        },
        "OpenEXR 16-bit Half (ZIP16)": {
            "variation": "exr",
            "include_slate": False,
            "codec_id": "exr_half",
            "container": ".exr",
            "crf": 16,
            "exr_compression": "zip16",
            "preserve_alpha": True,
            "color": passthrough_color,
            "resolution": source_res,
        },
    }


class SlateDeliveryTool(BaseToolPlugin):
    r"""
    Modular Pipeline Tool for VFX Review Slates (Frame 1000 + H.264) and
    Final Client Deliveries (Apple ProRes 4444), powered by bundled FFmpeg (`h:\_pipeline\bin\ffmpeg.exe`).
    Supports both Movie files (.mov/.mp4/.mxf) and Image Sequences (.exr/.dpx/.png/.tif).
    """

    tool_id = "slate_delivery"
    display_name = "VFX Slate, Review QT & ProRes 4444 Delivery"
    category = "Review & Delivery"
    description = (
        "Generates Frame 1000 VFX Review Slates + H.264 QuickTimes and ProRes 4444 Deliveries "
        "using bundled FFmpeg, with multi-clip batch rename support."
    )
    requires_executable = True

    def auto_detect_executables(self) -> List[str]:
        found = []
        ffmpeg_bin = get_ffmpeg_bin()
        if os.path.isfile(ffmpeg_bin):
            found.append(ffmpeg_bin)
        which_ff = shutil.which("ffmpeg")
        if which_ff and os.path.isfile(which_ff) and os.path.normpath(which_ff) not in [os.path.normpath(p) for p in found]:
            found.append(which_ff)
        return found

    def get_ffmpeg(self) -> str:
        exe = self.get_executable()
        if exe and os.path.isfile(exe):
            return exe
        ffmpeg_bin = get_ffmpeg_bin()
        if os.path.isfile(ffmpeg_bin):
            return ffmpeg_bin
        return shutil.which("ffmpeg") or "ffmpeg"

    def get_ffprobe(self) -> str:
        ffprobe_bin = get_ffprobe_bin()
        if os.path.isfile(ffprobe_bin):
            return ffprobe_bin
        ffmpeg_exe = self.get_ffmpeg()
        if ffmpeg_exe:
            cand = os.path.join(os.path.dirname(ffmpeg_exe), "ffprobe.exe" if sys.platform == "win32" else "ffprobe")
            if os.path.isfile(cand):
                return cand
        return shutil.which("ffprobe") or "ffprobe"

    # ------------------------------------------------------------------
    # Media & Image Sequence Inspection
    # ------------------------------------------------------------------
    def inspect_clip_source(
        self,
        source_path: str,
        shot_id: str = "",
        identifier: str = "",
        version: str = "",
        shot_info: Optional[Dict] = None,
    ) -> Dict:
        r"""
        Inspects either a movie file (.mov/.mp4) OR an image sequence folder/file (.exr/.png/.dpx)
        and returns a unified clip descriptor dictionary ready for `BatchQTExportDialog`.
        """
        shot_info = shot_info or {}
        norm_path = os.path.normpath(source_path)

        is_sequence = False
        seq_pattern = ""
        first_frame_file = norm_path
        start_frame = int(shot_info.get("startFrame", 1001) or 1001)
        end_frame = int(shot_info.get("endFrame", 1001) or 1001)
        frame_count = 1
        ext = os.path.splitext(norm_path)[1].lower()

        # Check if directory or sequence frame file
        if os.path.isdir(norm_path):
            seq_info = self._scan_sequence_directory(norm_path)
            if seq_info:
                is_sequence = True
                seq_pattern = seq_info["pattern_path"]
                first_frame_file = seq_info["first_file"]
                start_frame = seq_info["start_frame"]
                end_frame = seq_info["end_frame"]
                frame_count = seq_info["frame_count"]
                ext = seq_info["ext"]
            else:
                # Directory containing a movie file (.mov / .mp4 / .mxf)
                mov_files = sorted(
                    f for f in os.listdir(norm_path)
                    if os.path.splitext(f)[1].lower() in (".mov", ".mp4", ".mxf") and not f.startswith(".")
                )
                if mov_files:
                    norm_path = os.path.join(norm_path, mov_files[0])
                    first_frame_file = norm_path
                    ext = os.path.splitext(norm_path)[1].lower()
        elif os.path.isfile(norm_path) and ext in SEQUENCE_EXTENSIONS:
            parent_dir = os.path.dirname(norm_path)
            seq_info = self._scan_sequence_directory(parent_dir, target_file=norm_path)
            if seq_info:
                is_sequence = True
                seq_pattern = seq_info["pattern_path"]
                first_frame_file = seq_info["first_file"]
                start_frame = seq_info["start_frame"]
                end_frame = seq_info["end_frame"]
                frame_count = seq_info["frame_count"]
                ext = seq_info["ext"]

        # Probe dimensions, fps, audio
        width = 1920
        height = 1080
        fps_float = float(shot_info.get("fps", 24.0) or 24.0)
        fps_rational = f"{int(round(fps_float))}/1" if abs(fps_float - round(fps_float)) < 0.01 else f"{fps_float:.3f}"
        fps_display = f"{int(round(fps_float))} fps" if abs(fps_float - round(fps_float)) < 0.01 else f"{fps_float:.2f} fps"
        has_audio = False
        detected_color = "ACEScg / Linear" if ext == ".exr" else "Rec.709 / 2.4"

        probe_target = first_frame_file if is_sequence else norm_path
        if os.path.isfile(probe_target):
            probed = self._probe_file(probe_target, is_sequence=is_sequence)
            width = probed.get("width", width)
            height = probed.get("height", height)
            if not is_sequence:
                fps_float = probed.get("fps_float", fps_float)
                fps_rational = probed.get("fps_rational", fps_rational)
                fps_display = probed.get("fps_display", fps_display)
                frame_count = probed.get("nb_frames", frame_count)
                end_frame = start_frame + max(1, frame_count) - 1
                has_audio = probed.get("has_audio", False)
                if probed.get("color_space") and probed["color_space"] != "Unknown":
                    detected_color = probed["color_space"]

        # Parse shot_id, version, identifier from filename if not explicitly passed
        parsed = self._parse_filename_tokens(first_frame_file if is_sequence else norm_path)
        final_shot_id = shot_id or parsed.get("shot_id") or "SHOT_0010"
        final_ver_raw = version or parsed.get("version") or "v0001"
        # Format slate version display (e.g. V002) while keeping pipeline stem (e.g. v0002)
        ver_digits = re.sub(r"[^0-9]", "", final_ver_raw)
        slate_version = f"V{int(ver_digits):03d}" if ver_digits else final_ver_raw.upper()
        stem_version = f"v{int(ver_digits):04d}" if ver_digits else final_ver_raw

        final_ident = identifier or parsed.get("identifier") or "comp"
        date_str = parsed.get("date") or datetime.date.today().strftime("%Y-%m-%d")

        # Default clean output filename stem (without extension)
        default_output_name = f"{final_shot_id}_{final_ident}_{stem_version}"

        return {
            "source_path": norm_path,
            "is_sequence": is_sequence,
            "sequence_pattern": seq_pattern,
            "first_frame_file": first_frame_file,
            "ext": ext,
            "shot_id": final_shot_id,
            "identifier": final_ident,
            "version": slate_version,
            "stem_version": stem_version,
            "output_name": default_output_name,
            "date": date_str,
            "start_frame": start_frame,
            "end_frame": end_frame,
            "frame_count": frame_count,
            "frames_display": f"{start_frame} - {end_frame} ({frame_count})",
            "width": width,
            "height": height,
            "resolution": f"{width}x{height}",
            "fps_float": fps_float,
            "fps_rational": fps_rational,
            "fps_display": fps_display,
            "color_space": detected_color,
            "has_audio": has_audio,
        }

    def _scan_sequence_directory(self, folder: str, target_file: str = "") -> Optional[Dict]:
        """Detects frame sequence pattern (`prefix.%04d.ext`), start_frame, end_frame, and count."""
        if not os.path.isdir(folder):
            return None

        files = sorted(
            f for f in os.listdir(folder)
            if os.path.splitext(f)[1].lower() in SEQUENCE_EXTENSIONS and not f.startswith(".")
        )
        if not files:
            return None

        # Match trailing frame number before extension: e.g. R01-0010_comp_v0002.1001.exr or name_1001.png
        frame_re = re.compile(r"^(?P<prefix>.*?)(?P<sep>[._])(?P<frame>\d{3,6})(?P<ext>\.[^.]+)$", re.IGNORECASE)

        groups: Dict[Tuple[str, str, int, str], List[Tuple[int, str]]] = {}
        for fn in files:
            m = frame_re.match(fn)
            if m:
                prefix = m.group("prefix")
                sep = m.group("sep")
                f_str = m.group("frame")
                ext = m.group("ext")
                key = (prefix, sep, len(f_str), ext.lower())
                groups.setdefault(key, []).append((int(f_str), fn))

        if not groups:
            first_full = os.path.join(folder, files[0])
            return {
                "pattern_path": first_full,
                "first_file": first_full,
                "start_frame": 1001,
                "end_frame": 1001,
                "frame_count": 1,
                "ext": os.path.splitext(files[0])[1].lower(),
            }

        # Pick group matching target_file or largest group
        chosen_key = max(groups.keys(), key=lambda k: len(groups[k]))
        if target_file:
            target_name = os.path.basename(target_file)
            for k, items in groups.items():
                if any(fn == target_name for _, fn in items):
                    chosen_key = k
                    break

        prefix, sep, pad_len, ext = chosen_key
        frames_list = sorted(groups[chosen_key], key=lambda x: x[0])
        start_f = frames_list[0][0]
        end_f = frames_list[-1][0]
        first_fn = frames_list[0][1]

        pattern_name = f"{prefix}{sep}%0{pad_len}d{ext}"
        return {
            "pattern_path": os.path.join(folder, pattern_name),
            "first_file": os.path.join(folder, first_fn),
            "start_frame": start_f,
            "end_frame": end_f,
            "frame_count": len(frames_list),
            "ext": ext,
        }

    def _probe_file(self, file_path: str, is_sequence: bool = False) -> Dict:
        cmd = [
            self.get_ffprobe(),
            "-v", "error",
            "-print_format", "json",
            "-show_streams",
            "-show_format",
            file_path,
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=_subprocess_flags(),
                timeout=15,
            )
            if proc.returncode != 0:
                return {}
            data = json.loads(proc.stdout or "{}")
        except Exception:
            return {}

        streams = data.get("streams", [])
        fmt = data.get("format", {})
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if not video_stream:
            return {}

        width = int(video_stream.get("width", 1920))
        height = int(video_stream.get("height", 1080))

        r_frame_rate = video_stream.get("r_frame_rate") or video_stream.get("avg_frame_rate") or "24/1"
        try:
            fps_frac = fractions.Fraction(r_frame_rate)
            fps_float = float(fps_frac)
        except Exception:
            fps_float = 24.0
            r_frame_rate = "24/1"

        if abs(fps_float - round(fps_float)) < 0.01:
            fps_display = f"{int(round(fps_float))} fps"
        else:
            fps_display = f"{fps_float:.2f} fps"

        nb_frames = 0
        if not is_sequence:
            if video_stream.get("nb_frames") and str(video_stream.get("nb_frames")).isdigit():
                nb_frames = int(video_stream["nb_frames"])
            else:
                dur_str = video_stream.get("duration") or fmt.get("duration")
                if dur_str:
                    try:
                        nb_frames = max(1, int(round(float(dur_str) * fps_float)))
                    except ValueError:
                        nb_frames = 1
            nb_frames = max(1, nb_frames)

        color_trc = video_stream.get("color_transfer", "")
        color_space = video_stream.get("color_space", "")
        color_label = "Unknown"
        if color_trc in ("bt709", "iec61966-2-4") or color_space == "bt709":
            color_label = "Rec.709 / 2.4"
        elif "smpte2084" in color_trc:
            color_label = "Rec.2020 / PQ"
        elif "iec61966-2-1" in color_trc:
            color_label = "sRGB"
        elif "linear" in color_trc:
            color_label = "Linear"

        return {
            "width": width,
            "height": height,
            "fps_float": fps_float,
            "fps_rational": r_frame_rate,
            "fps_display": fps_display,
            "nb_frames": nb_frames,
            "has_audio": audio_stream is not None,
            "color_space": color_label,
        }

    def _parse_filename_tokens(self, filepath: str) -> Dict[str, str]:
        stem = os.path.splitext(os.path.basename(filepath))[0]
        # Strip trailing .1001 frame number if sequence frame
        stem = re.sub(r"[._]\d{4,6}$", "", stem)

        ver_match = re.search(r"(?:^|[_\-\.])([vV]\d{1,4})(?=$|[_\-\.])", stem)
        version = ver_match.group(1) if ver_match else ""

        shot_match = re.match(r"^([A-Za-z0-9]+[-_]\d{3,5})", stem)
        shot_id = shot_match.group(1) if shot_match else ""

        ident = "comp"
        for cand in ("comp", "plate", "denoise", "roto", "prep", "slapcomp", "beauty", "fx", "lgt"):
            if re.search(rf"(?:^|[_\-\.]){cand}(?=$|[_\-\.])", stem, re.IGNORECASE):
                ident = cand
                break

        try:
            mtime = os.path.getmtime(filepath)
            date_str = datetime.date.fromtimestamp(mtime).strftime("%Y-%m-%d")
        except Exception:
            date_str = datetime.date.today().strftime("%Y-%m-%d")

        return {
            "shot_id": shot_id,
            "version": version,
            "identifier": ident,
            "date": date_str,
        }

    # ------------------------------------------------------------------
    # Frame 1001 Thumbnail & Color-Managed Preview Slate Generation
    # ------------------------------------------------------------------
    def extract_first_frame_png(
        self,
        clip_info: Dict,
        output_png: str,
        color_spec: Optional[ColorTransformSpec] = None,
        res_spec: Optional[ResolutionSpec] = None,
    ) -> str:
        """
        Extracts Frame 1001 from an image sequence or movie as an 8-bit PNG,
        optionally applying the active Color Space Transform and Target Resolution so
        Frame 1000 Slate thumbnails match the converted output color accurately.
        """
        first_src = clip_info.get("first_frame_file") or clip_info.get("source_path", "")
        src_ext = str(clip_info.get("ext") or os.path.splitext(first_src)[1]).lower()

        vf_parts: List[str] = []
        if color_spec is not None and (color_spec.mode or "none").lower() != "none":
            c_filters, _nclc, _lbl = build_ffmpeg_color_filters(
                color_spec,
                source_ext=src_ext,
                output_is_linear=False,
                lut_size=33,
            )
            vf_parts.extend(c_filters)

        if res_spec is not None and (res_spec.mode or "source").lower() != "source":
            src_w = int(clip_info.get("width", 1920))
            src_h = int(clip_info.get("height", 1080))
            out_w, out_h = resolve_output_resolution(src_w, src_h, res_spec, require_even=True)
            vf_parts.append(build_scale_filter(src_w, src_h, out_w, out_h, res_spec.scale_fit))

        cmd = [self.get_ffmpeg(), "-y", "-i", first_src]
        if vf_parts:
            cmd.extend(["-vf", ",".join(vf_parts)])
        cmd.extend(["-frames:v", "1", "-q:v", "2", output_png])

        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=_subprocess_flags(),
        )
        if proc.returncode != 0 or not os.path.isfile(output_png):
            raise RuntimeError(f"Failed to extract thumbnail frame:\n{proc.stderr}")
        return output_png

    def generate_slate_preview_png(
        self,
        clip_info: Dict,
        output_slate_png: str,
        color_spec: Optional[ColorTransformSpec] = None,
        res_spec: Optional[ResolutionSpec] = None,
    ) -> str:
        """Generates a color-managed preview PNG of Frame 1000 Slate at target resolution."""
        src_w = int(clip_info.get("width", 1920))
        src_h = int(clip_info.get("height", 1080))
        out_w, out_h = resolve_output_resolution(src_w, src_h, res_spec, require_even=True)
        resolved_color_label = clip_info.get("color_space", "Rec.709 / 2.4")
        if color_spec is not None and (color_spec.mode or "none").lower() != "none":
            resolved_color_label = color_spec.resolve_display_label(resolved_color_label)

        with tempfile.TemporaryDirectory(prefix="vfx_slate_prev_") as tmpdir:
            frame1_png = os.path.join(tmpdir, "frame_1001.png")
            self.extract_first_frame_png(
                clip_info,
                frame1_png,
                color_spec=color_spec,
                res_spec=res_spec,
            )
            slate_meta = {
                "shot_id": clip_info.get("shot_id", "SHOT_0010"),
                "version": clip_info.get("version", "V001"),
                "date": clip_info.get("date", ""),
                "frames": clip_info.get("frames_display", "1001 - 1001 (1)"),
                "resolution": f"{out_w}x{out_h}",
                "fps": clip_info.get("fps_display", "24 fps"),
                "color_space": resolved_color_label,
            }
            settings = load_user_settings()
            return render_slate_image(
                first_frame_image_path=frame1_png,
                output_slate_png=output_slate_png,
                metadata=slate_meta,
                width=out_w,
                height=out_h,
                logo_path=clip_info.get("logo_path", None),
                studio_name=str(clip_info.get("studio_name", settings.get("studio_name", "")) or ""),
                disclaimer=clip_info.get("disclaimer", settings.get("slate_disclaimer", DEFAULT_SLATE_DISCLAIMER)),
            )

    # ------------------------------------------------------------------
    # Nested Media Variation Target Resolution & Complete Media Conversion
    # ------------------------------------------------------------------
    @staticmethod
    def resolve_variation_output_dir(
        project: Any,
        clip_info: Dict[str, Any],
        variation: str,
    ) -> str:
        """
        Resolve `<vfx_root>/<SEQ>/<SHOT>/<cat>/<ident>/<source_ver>/<variation>/`.
        Falls back to `<source_parent>/<variation>/` when no project or shot ID is available.
        """
        var_clean = sanitize_path_token(variation) or "converted"
        shot_id = str(clip_info.get("shot_id") or "").strip()
        category = "assets" if str(clip_info.get("category") or "media").lower() == "assets" else "media"
        ident = sanitize_path_token(str(clip_info.get("identifier") or "comp")) or "comp"
        src_ver = normalize_version_str(
            str(clip_info.get("source_version") or clip_info.get("stem_version") or clip_info.get("version") or "v0001")
        )

        if project and getattr(project, "vfx_root", "") and shot_id:
            seq, shot = split_shot_id(shot_id)
            seq = sanitize_path_token(seq)
            shot = sanitize_path_token(shot)
            if seq and shot:
                return os.path.normpath(
                    os.path.join(project.vfx_root, seq, shot, category, ident, src_ver, var_clean)
                )

        src_path = str(clip_info.get("source_path") or clip_info.get("first_frame_file") or "")
        parent = src_path if (src_path and os.path.isdir(src_path)) else os.path.dirname(src_path)
        base = parent if (parent and os.path.isdir(parent)) else os.path.expanduser("~")
        return os.path.normpath(os.path.join(base, var_clean))

    @staticmethod
    def _clean_variation_dir_files(target_dir: str, src_dir: str) -> None:
        """Remove stale direct media files in `target_dir` before overwrite (preserves media.meta.json & subdirs)."""
        if not target_dir or not os.path.isdir(target_dir):
            return
        try:
            if src_dir and os.path.isdir(src_dir) and os.path.samefile(target_dir, src_dir):
                return
        except OSError:
            pass
        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    if entry.name.lower() == MEDIA_META_FILENAME.lower():
                        continue
                    try:
                        if entry.is_file():
                            os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    @staticmethod
    def _build_codec_ffmpeg_args(
        profile: Dict[str, Any],
        container: str,
        spec: ConversionSpec,
        nclc_tags: Dict[str, str],
        has_audio: bool,
    ) -> Tuple[List[str], str]:
        """Returns (ffmpeg_codec_args, concat_pix_fmt)."""
        cid = profile["id"]
        kind = profile["kind"]
        use_alpha = bool(spec.preserve_alpha and profile.get("supports_alpha"))
        pix_fmt = profile.get("alpha_pix_fmt", profile["pix_fmt"]) if use_alpha else profile["pix_fmt"]
        args: List[str] = []

        if kind == "sequence":
            if cid in ("exr_half", "exr_float"):
                comp = spec.exr_compression if spec.exr_compression in ("none", "rle", "zip1", "zip16") else "zip16"
                args.extend([
                    "-c:v", "exr",
                    "-compression", comp,
                    "-format", profile["exr_format"],
                    "-pix_fmt", pix_fmt,
                ])
                return args, pix_fmt
            if cid == "dpx_10":
                args.extend(["-c:v", "dpx", "-pix_fmt", pix_fmt])
                return args, pix_fmt
            if cid in ("png_8", "png_16"):
                args.extend(["-c:v", "png", "-pix_fmt", pix_fmt])
                return args, pix_fmt
            if cid == "tiff_16":
                args.extend(["-c:v", "tiff", "-pix_fmt", pix_fmt])
                return args, pix_fmt

        # Video codecs
        if cid == "h264":
            args.extend([
                "-c:v", "libx264",
                "-crf", str(max(0, min(51, int(spec.crf)))),
                "-preset", "fast",
                "-pix_fmt", pix_fmt,
            ])
            if has_audio:
                args.extend(["-c:a", "aac", "-b:a", "192k"])
            concat_fmt = "yuv444p10le"
        elif cid == "h265":
            args.extend([
                "-c:v", "libx265",
                "-crf", str(max(0, min(51, int(spec.crf)))),
                "-preset", "fast",
                "-tag:v", "hvc1",
                "-pix_fmt", pix_fmt,
            ])
            if has_audio:
                args.extend(["-c:a", "aac", "-b:a", "192k"])
            concat_fmt = "yuv444p10le"
        elif "prores_profile" in profile:
            args.extend([
                "-c:v", "prores_ks",
                "-profile:v", str(profile["prores_profile"]),
                "-vendor", "apl0",
                "-pix_fmt", pix_fmt,
            ])
            if profile["prores_profile"] in ("4", "5"):
                args.extend(["-bits_per_mb", "8000"])
            if has_audio:
                args.extend(["-c:a", "pcm_s24le"])
            concat_fmt = pix_fmt if use_alpha else "yuv444p10le"
        elif "dnx_profile" in profile:
            args.extend([
                "-c:v", "dnxhd",
                "-profile:v", str(profile["dnx_profile"]),
                "-pix_fmt", pix_fmt,
            ])
            if has_audio:
                args.extend(["-c:a", "pcm_s24le"])
            concat_fmt = "yuv444p10le"
        else:
            args.extend(["-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p"])
            concat_fmt = "yuv444p10le"

        for tag_k in ("color_primaries", "color_trc", "colorspace"):
            if nclc_tags.get(tag_k):
                args.extend([f"-{tag_k}", nclc_tags[tag_k]])
        if nclc_tags:
            args.extend(["-color_range", "tv"])
        if container.lower() in (".mov", ".mp4"):
            args.extend(["-movflags", "+faststart"])

        return args, concat_fmt

    def convert_clip(
        self,
        clip_info: Dict[str, Any],
        output_dir: str,
        output_stem: str,
        spec: ConversionSpec,
        project: Any = None,
        repo: Optional[ProjectRepository] = None,
        write_metadata: bool = True,
        generate_thumb: bool = True,
        clean_target_dir: bool = True,
        cancel_check: Optional[Callable[[], bool]] = None,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> Tuple[bool, str, str]:
        """
        Complete Media Converter execution for a single clip (Movie or Image Sequence).
        Supports optional Frame 1000 Slate, OCIO/LUT/FFmpeg Color Space Transform,
        all Video & Image Sequence Codecs, Resolution & Scaling, Dropbox-safe media.meta.json,
        and automatic thumbnail generation.

        Returns (ok, output_path_or_error, target_dir).
        """
        if cancel_check and cancel_check():
            return False, "Cancelled", output_dir

        ffmpeg_exe = self.get_ffmpeg()
        profile = get_codec_profile(spec.codec_id)
        is_out_seq = profile["kind"] == "sequence"
        ext = spec.container if spec.container in profile["containers"] else profile["default_ext"]

        is_in_seq = bool(clip_info.get("is_sequence", False))
        src_w = int(clip_info.get("width", 1920))
        src_h = int(clip_info.get("height", 1080))
        src_ext = str(clip_info.get("ext") or "").lower()
        out_w, out_h = resolve_output_resolution(
            src_w, src_h, spec.resolution, require_even=bool(profile.get("requires_even", True))
        )
        fps_float = float(clip_info.get("fps_float", 24.0) or 24.0)
        fps_rational = str(clip_info.get("fps_rational", "24/1") or "24/1")
        start_frame = int(clip_info.get("start_frame", 1001) or 1001)
        has_audio = bool(clip_info.get("has_audio", False)) and not is_in_seq and not is_out_seq
        include_slate = bool(spec.include_slate)
        base_frames = int(clip_info.get("frame_count", 0) or 0)
        total_frames = max(0, base_frames + (1 if include_slate and base_frames > 0 else 0))

        clean_stem = sanitize_filename_stem(output_stem, ext=ext) or "output_clip"
        norm_out_dir = os.path.normpath(output_dir)
        os.makedirs(norm_out_dir, exist_ok=True)

        src_path = str(clip_info.get("source_path") or clip_info.get("first_frame_file") or "")
        src_dir = src_path if os.path.isdir(src_path) else os.path.dirname(src_path)
        if clean_target_dir:
            self._clean_variation_dir_files(norm_out_dir, src_dir)

        if is_out_seq:
            out_target = os.path.join(norm_out_dir, f"{clean_stem}.%04d{ext}")
            delivery_display = f"{clean_stem}.####{ext}"
        else:
            out_target = os.path.join(norm_out_dir, f"{clean_stem}{ext}")
            delivery_display = f"{clean_stem}{ext}"

        tc_start_frame = (start_frame - 1) if include_slate else start_frame
        tc_str = frame_to_smpte_timecode(tc_start_frame, fps_float)

        # Build Color Space Transform filter chain + accurate NCLC color tags
        use_alpha = bool(spec.preserve_alpha and profile.get("supports_alpha"))
        color_filters, nclc_tags, resolved_color_label = build_ffmpeg_color_filters(
            spec.color,
            source_ext=src_ext,
            output_is_linear=bool(profile.get("is_linear_default", False)),
            preserve_alpha=use_alpha,
        )
        scale_filter = build_scale_filter(src_w, src_h, out_w, out_h, spec.resolution.scale_fit)
        codec_args, concat_fmt = self._build_codec_ffmpeg_args(
            profile=profile,
            container=ext,
            spec=spec,
            nclc_tags=nclc_tags,
            has_audio=has_audio,
        )

        # For video codecs with known NCLC tags, enforce accurate RGB->YUV matrix & frame color metadata
        out_matrix = ""
        setparams_filter = ""
        if not is_out_seq and nclc_tags:
            cs_tag = nclc_tags.get("colorspace", "")
            if cs_tag == "bt2020nc":
                out_matrix = "bt2020"
            elif cs_tag:
                out_matrix = cs_tag
            sp_parts = []
            if nclc_tags.get("color_primaries"):
                sp_parts.append(f"color_primaries={nclc_tags['color_primaries']}")
            if nclc_tags.get("color_trc"):
                sp_parts.append(f"color_trc={nclc_tags['color_trc']}")
            if cs_tag:
                sp_parts.append(f"colorspace={cs_tag}")
            sp_parts.append("range=tv")
            setparams_filter = "setparams=" + ":".join(sp_parts)

        # Main clip filter chain: Color Space Transform -> Resolution/Scale
        main_chain_parts = list(color_filters)
        if scale_filter:
            main_chain_parts.append(scale_filter)

        with tempfile.TemporaryDirectory(prefix="vfx_convert_") as tmpdir:
            cmd = [ffmpeg_exe, "-y", "-nostats", "-progress", "pipe:1"]

            # Input 0: Optional color-managed Frame 1000 Slate PNG at target output resolution
            if include_slate:
                if progress_callback:
                    progress_callback(0, total_frames, "Rendering slate...")
                slate_png = os.path.join(tmpdir, "slate_1000.png")
                self.generate_slate_preview_png(
                    clip_info,
                    slate_png,
                    color_spec=spec.color,
                    res_spec=spec.resolution,
                )
                if cancel_check and cancel_check():
                    return False, "Cancelled", norm_out_dir
                cmd.extend([
                    "-loop", "1",
                    "-framerate", fps_rational,
                    "-t", f"{1.0 / fps_float:.8f}",
                    "-i", slate_png,
                ])

            # Main Input: Image Sequence or Movie
            if is_in_seq:
                cmd.extend([
                    "-framerate", fps_rational,
                    "-start_number", str(start_frame),
                    "-i", clip_info["sequence_pattern"],
                ])
            else:
                cmd.extend(["-i", clip_info["source_path"]])

            if include_slate:
                main_tail = []
                if out_matrix:
                    main_tail.append(f"scale=out_color_matrix={out_matrix}:out_range=tv")
                main_tail.extend([f"fps={fps_rational}", f"format={concat_fmt}"])
                if setparams_filter:
                    main_tail.append(setparams_filter)
                main_vf = ",".join(main_chain_parts + main_tail)

                slate_scale = (
                    f"scale={out_w}:{out_h}:out_color_matrix={out_matrix}:out_range=tv"
                    if out_matrix
                    else f"scale={out_w}:{out_h}"
                )
                slate_parts = [slate_scale, "setsar=1", f"fps={fps_rational}", f"format={concat_fmt}"]
                if setparams_filter:
                    slate_parts.append(setparams_filter)
                slate_vf = ",".join(slate_parts)

                concat_post = f",{setparams_filter}" if setparams_filter else ""
                if has_audio:
                    delay_ms = int(round(1000.0 / fps_float))
                    filter_complex = (
                        f"[0:v]{slate_vf}[slate];"
                        f"[1:v]{main_vf}[main];"
                        f"[slate][main]concat=n=2:v=1:a=0{concat_post}[outv];"
                        f"[1:a]aformat=channel_layouts=stereo,adelay={delay_ms}:all=1[outa]"
                    )
                    cmd.extend(["-filter_complex", filter_complex, "-map", "[outv]", "-map", "[outa]"])
                else:
                    filter_complex = (
                        f"[0:v]{slate_vf}[slate];"
                        f"[1:v]{main_vf}[main];"
                        f"[slate][main]concat=n=2:v=1:a=0{concat_post}[outv]"
                    )
                    cmd.extend(["-filter_complex", filter_complex, "-map", "[outv]"])
            else:
                if not is_out_seq:
                    if out_matrix:
                        main_chain_parts.append(f"scale=out_color_matrix={out_matrix}:out_range=tv")
                    main_chain_parts.append(f"fps={fps_rational}")
                    if setparams_filter:
                        main_chain_parts.append(setparams_filter)
                if main_chain_parts:
                    cmd.extend(["-vf", ",".join(main_chain_parts)])

            cmd.extend(codec_args)

            if is_out_seq:
                cmd.extend(["-start_number", str(tc_start_frame)])
            else:
                cmd.extend(["-timecode", tc_str])

            cmd.append(out_target)

            if progress_callback:
                progress_callback(0, total_frames, "Converting...")

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                creationflags=_subprocess_flags(),
            )

            stderr_chunks: List[str] = []

            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                try:
                    for line in proc.stderr:
                        stderr_chunks.append(line)
                except Exception:
                    pass

            def _read_progress() -> None:
                if proc.stdout is None:
                    return
                try:
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if line.startswith("frame="):
                            val = line.split("=", 1)[1].strip()
                            if val.isdigit() and progress_callback:
                                done_f = int(val)
                                if total_frames > 0:
                                    pct = min(99, int(round((done_f / total_frames) * 100)))
                                    progress_callback(done_f, total_frames, f"Converting {pct}% ({done_f}/{total_frames})")
                                else:
                                    progress_callback(done_f, 0, f"Converting frame {done_f}...")
                except Exception:
                    pass

            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_out = threading.Thread(target=_read_progress, daemon=True)
            t_err.start()
            t_out.start()

            cancelled = False
            while proc.poll() is None:
                if cancel_check and cancel_check():
                    cancelled = True
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            pass
                    break
                time.sleep(0.1)

            t_err.join(timeout=2.0)
            t_out.join(timeout=2.0)

            if cancelled:
                if not is_out_seq and os.path.isfile(out_target):
                    try:
                        os.remove(out_target)
                    except OSError:
                        pass
                return False, "Cancelled", norm_out_dir

            if proc.returncode != 0:
                err_text = "".join(stderr_chunks)[-900:]
                return False, f"FFmpeg exited with code {proc.returncode}:\n{err_text}", norm_out_dir

        # Write Dropbox-safe sidecar media.meta.json (zero machine-specific paths)
        var_clean = sanitize_path_token(spec.variation)
        shot_id = str(clip_info.get("shot_id") or "").strip()
        category = "assets" if str(clip_info.get("category") or "media").lower() == "assets" else "media"
        ident = sanitize_path_token(str(clip_info.get("identifier") or "comp")) or "comp"
        src_ver = normalize_version_str(
            str(clip_info.get("source_version") or clip_info.get("stem_version") or clip_info.get("version") or "v0001")
        )
        client_ver_raw = str(clip_info.get("client_version") or "").strip()
        client_ver = normalize_version_str(client_ver_raw) if client_ver_raw else ""

        storage_repo = repo or ProjectRepository()
        if write_metadata:
            settings = load_user_settings()
            orig_disp = os.path.basename(clip_info.get("sequence_pattern") or clip_info.get("source_path") or "")
            meta_payload: Dict[str, Any] = {
                "shot_id": shot_id,
                "category": category,
                "identifier": ident,
                "version": src_ver,
                "variation": var_clean,
                "source_version": src_ver,
                "client_version": client_ver,
                "delivery_name": delivery_display,
                "original_name": orig_disp,
                "codec": profile["label"],
                "color_space": resolved_color_label,
                "resolution": f"{out_w}x{out_h}",
                "fps": round(fps_float, 3),
                "include_slate": include_slate,
                "artist": str(settings.get("artist_name") or get_default_artist_name()).strip(),
            }
            if clip_info.get("notes"):
                meta_payload["notes"] = str(clip_info["notes"]).strip()
            storage_repo.update_media_metadata(norm_out_dir, **meta_payload)

        # Immediately generate media thumbnail for the newly created variation
        if generate_thumb and project is not None:
            try:
                inspected = storage_repo.inspect_media_folder(norm_out_dir)
                if inspected and inspected.get("is_playable"):
                    v_dir = os.path.dirname(norm_out_dir) if var_clean else norm_out_dir
                    media_rec = {
                        "shot_id": shot_id,
                        "category": category,
                        "identifier": ident,
                        "version": src_ver,
                        "variation": var_clean,
                        "version_dir": os.path.normpath(v_dir),
                        "folder_path": norm_out_dir,
                        **inspected,
                    }
                    generate_media_thumbnail(project, media_rec, force=True)
            except Exception as e:
                print(f"Warning generating variation thumbnail: {e}")

        if progress_callback:
            progress_callback(total_frames, total_frames, "Done")

        return True, out_target, norm_out_dir

    # ------------------------------------------------------------------
    # Backwards-Compatible QuickTime Encoding Wrapper
    # ------------------------------------------------------------------
    def export_clip_qt(
        self,
        clip_info: Dict,
        output_path: str,
        mode: str = "qt_review",
        include_slate: bool = True,
        crf: int = 16,
        cancel_check: Optional[Callable[[], bool]] = None,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
    ) -> Tuple[bool, str]:
        """Backwards-compatible wrapper around `convert_clip()` for legacy callers."""
        out_dir = os.path.dirname(os.path.abspath(output_path))
        stem, ext = os.path.splitext(os.path.basename(output_path))
        spec = ConversionSpec(
            variation="delivery" if mode == "qt_delivery" else "slated",
            include_slate=include_slate,
            codec_id="prores_4444" if mode == "qt_delivery" else "h264",
            container=ext.lower() or ".mov",
            crf=crf,
            preserve_alpha=(mode == "qt_delivery"),
            color=ColorTransformSpec(mode="none"),
            resolution=ResolutionSpec(mode="source"),
        )
        ok, res, _ = self.convert_clip(
            clip_info=clip_info,
            output_dir=out_dir,
            output_stem=stem,
            spec=spec,
            write_metadata=False,
            generate_thumb=False,
            clean_target_dir=False,
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
        return ok, res

    def get_default_export_dir(
        self,
        project_root: str,
        mode: str = "qt_review",
        shot_id: str = "",
        export_folder: str = DEFAULT_EXPORT_FOLDER,
    ) -> str:
        """Returns `<vfx_root>/<export_folder>` (or `<vfx_root>/<export_folder>/<shot_id>` if shot_id is given)."""
        if not project_root:
            return os.path.expanduser("~")
        folder = (export_folder or FOLDER_EXPORTS or DEFAULT_EXPORT_FOLDER).strip()
        if os.path.isabs(folder):
            out_dir = os.path.normpath(folder)
        else:
            out_dir = os.path.join(project_root, folder)
        if shot_id:
            out_dir = os.path.join(out_dir, shot_id)
        return out_dir

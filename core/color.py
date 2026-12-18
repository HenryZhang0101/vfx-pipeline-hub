"""
Pure-Python OCIO v2.4 & FFmpeg Color Space Transform engine for Media Converter and Slates.

Supports:
  - True OpenColorIO v2.4 Display + View transforms (e.g. ACEScg -> Rec.1886 Rec.709 / ACES 1.0 - SDR Video)
  - True OpenColorIO Color Space -> Color Space transforms (e.g. ACEScg <-> ARRI LogC3/4, S-Log3, ACEScct)
  - Optional OCIO Looks and custom .cube / .3dl LUT files
  - HDR-safe ST 2084 (PQ) float32 shaper + tetrahedral 3D LUT baking for linear EXR inputs/outputs
  - Zero-dependency FFmpeg zscale fallback when PyOpenColorIO is not installed
"""

from dataclasses import dataclass
import hashlib
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

from config import get_ocio_config

_OCIO_UNLOADED = object()
_OCIO = _OCIO_UNLOADED
_OCIO_IMPORT_LOCK = threading.Lock()


def _get_ocio():
    """Lazily import PyOpenColorIO on first use so app startup pays zero OCIO DLL load cost."""
    global _OCIO
    if _OCIO is not _OCIO_UNLOADED:
        return _OCIO
    with _OCIO_IMPORT_LOCK:
        if _OCIO is _OCIO_UNLOADED:
            try:
                import PyOpenColorIO as mod
                _OCIO = mod
            except Exception:
                _OCIO = None
        return _OCIO


# SMPTE ST 2084 (PQ) constants matching zimg/FFmpeg zscale (npl=100 -> 1.0 linear = 100 nits)
_PQ_M1 = 2610.0 / 16384.0
_PQ_M2 = 2523.0 / 4096.0 * 128.0
_PQ_C1 = 3424.0 / 4096.0
_PQ_C2 = 2413.0 / 4096.0 * 32.0
_PQ_C3 = 2392.0 / 4096.0 * 32.0
_PQ_NPL = 100.0
_PQ_MAX_NITS = 10000.0
_PQ_SCALE = _PQ_NPL / _PQ_MAX_NITS  # 0.01

COLOR_TRANSFORM_MODES = [
    ("none", "None (Passthrough)"),
    ("ocio_display", "OCIO Display / View"),
    ("ocio_colorspace", "OCIO Color Space"),
    ("lut", "Custom LUT (.cube / .3dl)"),
    ("ffmpeg_preset", "FFmpeg Built-in Preset"),
]

FFMPEG_COLOR_PRESETS = [
    ("linear_to_rec709", "Linear -> Rec.709 (SDR)"),
    ("linear_to_rec709_tonemap", "Linear HDR -> Rec.709 (Hable Tonemap)"),
    ("linear_to_srgb", "Linear -> sRGB"),
    ("rec709_to_srgb", "Rec.709 -> sRGB"),
    ("srgb_to_rec709", "sRGB -> Rec.709"),
    ("pq_to_rec709", "Rec.2020 PQ HDR -> Rec.709 (Hable Tonemap)"),
]

# Curated high-frequency VFX spaces prioritized at the top of dropdowns
_PRIORITY_COLORSPACES = (
    "ACEScg",
    "ACES2065-1",
    "ACEScct",
    "ACEScc",
    "Linear Rec.709 (sRGB)",
    "ARRI LogC3 (EI800)",
    "ARRI LogC4",
    "Sony S-Log3 S-Gamut3.Cine",
    "RED Log3G10 REDWideGamutRGB",
    "BMDFilm WideGamut Gen5",
    "sRGB Encoded Rec.709 (sRGB)",
    "Rec.1886 Rec.709 - Display",
    "sRGB - Display",
    "Display P3 - Display",
    "Raw",
)

_LINEAR_HINT_TOKENS = (
    "linear",
    "acescg",
    "aces2065",
    "scene_linear",
    "lin_",
    "lin ",
    "xyz",
)

_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_INFO_CACHE: Dict[Tuple[str, int], Dict[str, Any]] = {}
_OCIO_OBJ_CACHE: Dict[Tuple[str, int], Any] = {}
_BAKED_LUT_CACHE: Dict[str, str] = {}
_BAKED_LUT_DIR: Optional[str] = None


def is_ocio_available() -> bool:
    """Return True if PyOpenColorIO is importable in the current Python runtime."""
    return _get_ocio() is not None


def get_ocio_version() -> str:
    ocio = _get_ocio()
    if ocio is None:
        return ""
    return str(getattr(ocio, "__version__", "") or "")


def _pq_forward(lin: float) -> float:
    """Convert scene-linear value (1.0 = 100 nits) to ST 2084 PQ [0.0 .. 1.0]."""
    y = lin * _PQ_SCALE
    if y <= 0.0:
        return 0.0
    if y >= 1.0:
        return 1.0
    ym1 = y ** _PQ_M1
    return ((_PQ_C1 + _PQ_C2 * ym1) / (1.0 + _PQ_C3 * ym1)) ** _PQ_M2


def _pq_inverse(e: float) -> float:
    """Convert ST 2084 PQ signal [0.0 .. 1.0] to scene-linear value (1.0 = 100 nits)."""
    if e <= 0.0:
        return 0.0
    if e >= 1.0:
        return _PQ_MAX_NITS / _PQ_NPL
    e_inv_m2 = e ** (1.0 / _PQ_M2)
    num = e_inv_m2 - _PQ_C1
    if num <= 0.0:
        return 0.0
    den = _PQ_C2 - _PQ_C3 * e_inv_m2
    if den <= 1e-12:
        return _PQ_MAX_NITS / _PQ_NPL
    return ((num / den) ** (1.0 / _PQ_M1)) * (_PQ_MAX_NITS / _PQ_NPL)


def escape_ffmpeg_filter_path(path: str) -> str:
    """Escape a local file path for FFmpeg filter options like lut3d=file='...' on Windows & POSIX."""
    norm = os.path.abspath(path).replace("\\", "/")
    norm = norm.replace(":", r"\:").replace("'", r"\'")
    return norm


def _get_baked_lut_dir() -> str:
    global _BAKED_LUT_DIR
    if not _BAKED_LUT_DIR or not os.path.isdir(_BAKED_LUT_DIR):
        _BAKED_LUT_DIR = tempfile.mkdtemp(prefix="vfx_ocio_luts_")
    return _BAKED_LUT_DIR


def _load_ocio_config(config_path: str = ""):
    ocio = _get_ocio()
    if ocio is None:
        return None, ""
    resolved = get_ocio_config(config_path)
    if not resolved or not os.path.isfile(resolved):
        return None, ""
    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError:
        mtime_ns = 0
    key = (os.path.normcase(os.path.normpath(resolved)), mtime_ns)
    with _CONFIG_CACHE_LOCK:
        cfg = _OCIO_OBJ_CACHE.get(key)
        if cfg is None:
            cfg = ocio.Config.CreateFromFile(resolved)
            _OCIO_OBJ_CACHE[key] = cfg
    return cfg, resolved


def inspect_ocio_config(config_path: str = "") -> Dict[str, Any]:
    """
    Introspect an OCIO config file and return its available colorspaces, displays, views,
    looks, and roles. Safely returns available=False if PyOpenColorIO or config is missing.
    """
    ocio = _get_ocio()
    resolved = get_ocio_config(config_path)
    if ocio is None or not resolved or not os.path.isfile(resolved):
        return {
            "available": False,
            "ocio_version": get_ocio_version(),
            "config_path": resolved,
            "config_name": os.path.basename(resolved) if resolved else "",
            "colorspaces": [],
            "displays": [],
            "views_by_display": {},
            "looks": [],
            "roles": {},
            "default_display": "",
            "default_view": "",
        }

    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError:
        mtime_ns = 0
    key = (os.path.normcase(os.path.normpath(resolved)), mtime_ns)
    with _CONFIG_CACHE_LOCK:
        cached = _CONFIG_INFO_CACHE.get(key)
        if cached is not None:
            return cached

    try:
        cfg, resolved = _load_ocio_config(resolved)
        all_spaces = list(cfg.getColorSpaceNames())
        # Surface curated VFX spaces first while preserving full config coverage
        lower_lookup = {s.lower(): s for s in all_spaces}
        ordered_spaces: List[str] = []
        seen = set()
        for prio in _PRIORITY_COLORSPACES:
            actual = lower_lookup.get(prio.lower())
            if actual and actual not in seen:
                ordered_spaces.append(actual)
                seen.add(actual)
        for sp in all_spaces:
            if sp not in seen:
                ordered_spaces.append(sp)
                seen.add(sp)

        displays = list(cfg.getDisplays())
        views_by_display: Dict[str, List[str]] = {}
        for disp in displays:
            views_by_display[disp] = list(cfg.getViews(disp))

        looks = list(cfg.getLookNames())
        roles: Dict[str, str] = {}
        for rname in ("scene_linear", "compositing_log", "color_picking", "data", "aces_interchange"):
            try:
                cs = cfg.getColorSpace(rname)
                if cs is not None:
                    roles[rname] = cs.getName()
            except Exception:
                pass

        # Choose sensible VFX review default display & view (prefer Rec.709 + ACES 1.0 SDR Video)
        def_disp = next(
            (d for d in displays if "709" in d.lower()),
            displays[0] if displays else "",
        )
        disp_views = views_by_display.get(def_disp, [])
        def_view = next(
            (v for v in disp_views if "aces 1.0 - sdr video" in v.lower() and "d60" not in v.lower()),
            next((v for v in disp_views if "sdr video" in v.lower()), disp_views[0] if disp_views else ""),
        )

        info = {
            "available": True,
            "ocio_version": get_ocio_version(),
            "config_path": resolved,
            "config_name": str(cfg.getName() or os.path.basename(resolved)),
            "colorspaces": ordered_spaces,
            "displays": displays,
            "views_by_display": views_by_display,
            "looks": looks,
            "roles": roles,
            "default_display": def_disp,
            "default_view": def_view,
        }
        with _CONFIG_CACHE_LOCK:
            _CONFIG_INFO_CACHE[key] = info
        return info
    except Exception as e:
        print(f"Warning inspecting OCIO config ({resolved}): {e}")
        return {
            "available": False,
            "ocio_version": get_ocio_version(),
            "config_path": resolved,
            "config_name": os.path.basename(resolved) if resolved else "",
            "colorspaces": [],
            "displays": [],
            "views_by_display": {},
            "looks": [],
            "roles": {},
            "default_display": "",
            "default_view": "",
        }


def is_linear_colorspace_name(cs_name: str, cfg_info: Optional[Dict[str, Any]] = None) -> bool:
    """Heuristic check for whether a colorspace is scene-linear (requiring HDR PQ shaper)."""
    low = (cs_name or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in ("log", "cct", "cc", "srgb", "1886", "gamma", "pq", "hlg", "2084", "display")):
        # Note: 'Linear Rec.709 (sRGB)' contains 'linear' AND 'srgb' -> check explicit linear prefix first
        if low.startswith("linear") or "lin_" in low or "scene_linear" in low:
            return True
        return False
    if any(tok in low for tok in _LINEAR_HINT_TOKENS):
        return True
    if cfg_info:
        sl = (cfg_info.get("roles") or {}).get("scene_linear", "").lower()
        if sl and low == sl:
            return True
    return False


def infer_default_input_colorspace(ext: str, cfg_info: Optional[Dict[str, Any]] = None) -> str:
    """Pick the default OCIO input colorspace for a media extension (.exr -> ACEScg, video -> Rec.709)."""
    e = (ext or "").strip().lower()
    spaces = (cfg_info or {}).get("colorspaces") or []
    roles = (cfg_info or {}).get("roles") or {}
    if e == ".exr":
        if roles.get("scene_linear"):
            return roles["scene_linear"]
        for s in spaces:
            if s.lower() == "acescg":
                return s
        return "ACEScg"
    if e == ".dpx":
        if roles.get("compositing_log"):
            return roles["compositing_log"]
        return "ACEScct"
    # 8-bit images & standard video containers
    for cand in ("Rec.1886 Rec.709 - Display", "sRGB Encoded Rec.709 (sRGB)", "sRGB - Display"):
        for s in spaces:
            if s.lower() == cand.lower():
                return s
    return spaces[0] if spaces else "Rec.709"


def infer_output_nclc_tags(
    output_label: str,
    is_linear_out: bool = False,
) -> Dict[str, str]:
    """Return FFmpeg NCLC color metadata tags (color_primaries, color_trc, colorspace) for video containers."""
    if is_linear_out:
        return {}
    low = (output_label or "").lower()
    if "2020" in low and ("pq" in low or "2084" in low or "2100" in low):
        return {"color_primaries": "bt2020", "color_trc": "smpte2084", "colorspace": "bt2020nc"}
    if "hlg" in low:
        return {"color_primaries": "bt2020", "color_trc": "arib-std-b67", "colorspace": "bt2020nc"}
    if "709" in low or "1886" in low:
        return {"color_primaries": "bt709", "color_trc": "bt709", "colorspace": "bt709"}
    if "p3" in low:
        return {"color_primaries": "smpte432", "color_trc": "iec61966-2-1", "colorspace": "bt709"}
    if "srgb" in low:
        return {"color_primaries": "bt709", "color_trc": "iec61966-2-1", "colorspace": "bt709"}
    if any(tok in low for tok in ("log", "acescg", "acescct", "acescc", "aces2065", "raw")):
        return {}
    return {"color_primaries": "bt709", "color_trc": "bt709", "colorspace": "bt709"}


@dataclass
class ColorTransformSpec:
    """Serializable specification for a Media Converter color space transform."""

    mode: str = "none"  # none | ocio_display | ocio_colorspace | lut | ffmpeg_preset
    ocio_config_path: str = ""
    input_colorspace: str = "Auto"
    display: str = ""
    view: str = ""
    output_colorspace: str = ""
    look: str = ""
    lut_path: str = ""
    ffmpeg_preset: str = "linear_to_rec709"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "ocio_config_path": self.ocio_config_path,
            "input_colorspace": self.input_colorspace,
            "display": self.display,
            "view": self.view,
            "output_colorspace": self.output_colorspace,
            "look": self.look,
            "lut_path": self.lut_path,
            "ffmpeg_preset": self.ffmpeg_preset,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ColorTransformSpec":
        if isinstance(data, cls):
            return data
        if not isinstance(data, dict):
            return cls()
        return cls(
            mode=str(data.get("mode") or "none"),
            ocio_config_path=str(data.get("ocio_config_path") or ""),
            input_colorspace=str(data.get("input_colorspace") or "Auto"),
            display=str(data.get("display") or ""),
            view=str(data.get("view") or ""),
            output_colorspace=str(data.get("output_colorspace") or ""),
            look=str(data.get("look") or ""),
            lut_path=str(data.get("lut_path") or ""),
            ffmpeg_preset=str(data.get("ffmpeg_preset") or "linear_to_rec709"),
        )

    def resolve_display_label(self, fallback_label: str = "Rec.709 / 2.4") -> str:
        """Compact label for Slate 'COLOR SPACE / GAMMA' field and media.meta.json."""
        m = (self.mode or "none").lower()
        if m == "none":
            return fallback_label
        if m == "ocio_display":
            disp_short = (self.display or "Rec.709").replace(" - Display", "").replace("Rec.1886 ", "").strip()
            view_short = (self.view or "").replace("ACES 1.0 - ", "ACES ").replace("ACES 1.1 - ", "ACES ").strip()
            if view_short and view_short.lower() not in ("raw", "un-tone-mapped"):
                return f"{disp_short} ({view_short})"
            return disp_short or fallback_label
        if m == "ocio_colorspace":
            return (self.output_colorspace or fallback_label).replace(" - Display", "").strip()
        if m == "lut":
            if self.lut_path:
                return f"LUT: {os.path.splitext(os.path.basename(self.lut_path))[0]}"
            return fallback_label
        if m == "ffmpeg_preset":
            for key, lbl in FFMPEG_COLOR_PRESETS:
                if key == self.ffmpeg_preset:
                    return lbl
        return fallback_label


def _bake_ocio_cube_lut(
    cfg,
    config_path: str,
    input_cs: str,
    mode: str,
    display: str,
    view: str,
    output_cs: str,
    look: str,
    shaper_in_pq: bool,
    shaper_out_pq: bool,
    lut_size: int = 49,
) -> str:
    """
    Bake a high-precision tetrahedral 3D .cube LUT using PyOpenColorIO's C++ CPUProcessor.
    When `shaper_in_pq=True`, samples grid coordinates through inverse ST 2084 PQ (npl=100)
    so linear HDR inputs up to 100x diffuse white (+6.6 stops) convert without highlight clipping.
    Caches baked .cube files for the session so batch conversions pay baking cost only once.
    """
    try:
        cfg_mtime = os.stat(config_path).st_mtime_ns
    except OSError:
        cfg_mtime = 0

    sig_raw = f"{config_path}|{cfg_mtime}|{input_cs}|{mode}|{display}|{view}|{output_cs}|{look}|{shaper_in_pq}|{shaper_out_pq}|{lut_size}"
    digest = hashlib.sha1(sig_raw.encode("utf-8")).hexdigest()[:16]

    with _CONFIG_CACHE_LOCK:
        cached = _BAKED_LUT_CACHE.get(digest)
        if cached and os.path.isfile(cached):
            return cached

    ocio = _get_ocio()
    if mode == "ocio_display":
        if look:
            dvt = ocio.DisplayViewTransform()
            dvt.setSrc(input_cs)
            dvt.setDisplay(display)
            dvt.setView(view)
            # Apply OCIO look cleanly via LookTransform or GroupTransform
            gt = ocio.GroupTransform()
            lt = ocio.LookTransform()
            lt.setSrc(input_cs)
            lt.setDst(input_cs)
            lt.setLooks(look)
            gt.appendTransform(lt)
            gt.appendTransform(dvt)
            proc = cfg.getProcessor(gt)
        else:
            proc = cfg.getProcessor(input_cs, display, view, ocio.TRANSFORM_DIR_FORWARD)
    else:
        if look:
            proc = cfg.getProcessor(input_cs, output_cs, look, ocio.TRANSFORM_DIR_FORWARD)
        else:
            proc = cfg.getProcessor(input_cs, output_cs)

    cpu = proc.getDefaultCPUProcessor()

    n = int(lut_size)
    denom = float(max(1, n - 1))
    coords = [_pq_inverse(i / denom) if shaper_in_pq else (i / denom) for i in range(n)]

    # Build flat RGB list in .cube order (R fastest, then G, then B) and apply in one C++ call (no numpy needed)
    rgb_list: List[float] = []
    extend = rgb_list.extend
    for b_val in coords:
        for g_val in coords:
            for r_val in coords:
                extend((r_val, g_val, b_val))

    out_rgb = cpu.applyRGB(rgb_list)

    out_path = os.path.join(_get_baked_lut_dir(), f"ocio_{digest}_{n}.cube")
    lines: List[str] = [
        "# Generated by VFX Pipeline Hub OCIO Color Engine",
        f"LUT_3D_SIZE {n}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    if shaper_out_pq:
        for i in range(0, len(out_rgb), 3):
            lines.append(
                f"{_pq_forward(out_rgb[i]):.6f} {_pq_forward(out_rgb[i + 1]):.6f} {_pq_forward(out_rgb[i + 2]):.6f}"
            )
    else:
        for i in range(0, len(out_rgb), 3):
            lines.append(f"{out_rgb[i]:.6f} {out_rgb[i + 1]:.6f} {out_rgb[i + 2]:.6f}")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    with _CONFIG_CACHE_LOCK:
        _BAKED_LUT_CACHE[digest] = out_path
    return out_path


def build_ffmpeg_color_filters(
    spec: Optional[ColorTransformSpec],
    source_ext: str = ".exr",
    output_is_linear: bool = False,
    lut_size: int = 49,
    preserve_alpha: bool = False,
) -> Tuple[List[str], Dict[str, str], str]:
    """
    Build the FFmpeg video filter list and NCLC output metadata tags for `spec`.
    Returns: (filter_parts, nclc_tags, resolved_color_label).
    """
    if spec is None or (spec.mode or "none").lower() == "none":
        default_lbl = "ACEScg / Linear" if (source_ext or "").lower() == ".exr" else "Rec.709 / 2.4"
        return [], infer_output_nclc_tags(default_lbl, is_linear_out=output_is_linear), default_lbl

    mode = spec.mode.lower()
    filters: List[str] = []
    label = spec.resolve_display_label()
    float_fmt = "format=gbrapf32le" if preserve_alpha else "format=gbrpf32le"

    # 1. OCIO Display/View or ColorSpace -> ColorSpace
    if mode in ("ocio_display", "ocio_colorspace"):
        cfg, cfg_path = _load_ocio_config(spec.ocio_config_path)
        cfg_info = inspect_ocio_config(spec.ocio_config_path)
        if cfg is not None and cfg_info.get("available"):
            in_cs = spec.input_colorspace
            if not in_cs or in_cs.lower() == "auto":
                in_cs = infer_default_input_colorspace(source_ext, cfg_info)

            disp = spec.display or cfg_info.get("default_display", "")
            view = spec.view or cfg_info.get("default_view", "")
            out_cs = spec.output_colorspace or in_cs

            # No-op check when input == output with no look
            is_noop = (
                mode == "ocio_colorspace"
                and in_cs.lower() == out_cs.lower()
                and not (spec.look or "").strip()
            )
            if not is_noop:
                shaper_in_pq = is_linear_colorspace_name(in_cs, cfg_info) or (source_ext or "").lower() == ".exr"
                target_is_linear = (
                    mode == "ocio_colorspace" and is_linear_colorspace_name(out_cs, cfg_info)
                ) or (mode == "ocio_display" and view.lower() == "raw" and shaper_in_pq)

                cube_path = _bake_ocio_cube_lut(
                    cfg=cfg,
                    config_path=cfg_path,
                    input_cs=in_cs,
                    mode=mode,
                    display=disp,
                    view=view,
                    output_cs=out_cs,
                    look=(spec.look or "").strip(),
                    shaper_in_pq=shaper_in_pq,
                    shaper_out_pq=target_is_linear,
                    lut_size=lut_size,
                )
                filters.append(float_fmt)
                if shaper_in_pq:
                    filters.append("zscale=tin=linear:t=smpte2084:npl=100")
                filters.append(f"lut3d=file='{escape_ffmpeg_filter_path(cube_path)}':interp=tetrahedral")
                if target_is_linear:
                    filters.append("zscale=tin=smpte2084:t=linear:npl=100")
                output_is_linear = target_is_linear
        else:
            # Graceful fallback to FFmpeg built-in transform when PyOpenColorIO is unavailable
            mode = "ffmpeg_preset"

    # 2. FFmpeg built-in zscale fallback presets
    if mode == "ffmpeg_preset":
        preset = (spec.ffmpeg_preset or "linear_to_rec709").lower()
        if preset == "linear_to_rec709":
            filters.extend([float_fmt, "zscale=tin=linear:t=bt709:npl=100"])
            label = "Rec.709 / 2.4"
        elif preset == "linear_to_rec709_tonemap":
            filters.extend([
                float_fmt,
                "tonemap=hable:desat=0",
                "zscale=tin=linear:t=bt709:npl=100",
            ])
            label = "Rec.709 (Tonemapped)"
        elif preset == "linear_to_srgb":
            filters.extend([float_fmt, "zscale=tin=linear:t=iec61966-2-1:npl=100"])
            label = "sRGB"
        elif preset == "rec709_to_srgb":
            filters.extend([float_fmt, "zscale=tin=bt709:t=iec61966-2-1"])
            label = "sRGB"
        elif preset == "srgb_to_rec709":
            filters.extend([float_fmt, "zscale=tin=iec61966-2-1:t=bt709"])
            label = "Rec.709 / 2.4"
        elif preset == "pq_to_rec709":
            filters.extend([
                float_fmt,
                "zscale=t=linear:npl=100",
                "tonemap=hable:desat=0",
                "zscale=p=bt709:t=bt709:m=bt709",
            ])
            label = "Rec.709 (HDR Tonemapped)"

    # 3. Optional extra / standalone custom .cube or .3dl LUT
    lut_p = (spec.lut_path or "").strip()
    if lut_p and os.path.isfile(lut_p):
        if not filters:
            filters.append(float_fmt)
        filters.append(f"lut3d=file='{escape_ffmpeg_filter_path(lut_p)}':interp=tetrahedral")

    nclc = infer_output_nclc_tags(label, is_linear_out=output_is_linear)
    return filters, nclc, label

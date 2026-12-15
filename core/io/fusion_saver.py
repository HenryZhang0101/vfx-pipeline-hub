r"""
UI-free DaVinci Resolve / Fusion Saver creation, wiring, and isolated rendering engine
for the VFX Pipeline Workstation Hub.
"""

import builtins
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import DEFAULT_COMP_IDENTIFIER, DEFAULT_START_FRAME, DEFAULT_VERSION
from core.io.resolve import get_playhead_clip_info, normalize_plate_render_files
from core.models import Project
from core.storage import ProjectRepository
from core.thumbnails import (
    find_existing_shot_thumbnail,
    generate_media_thumbnail,
    generate_shot_thumbnail,
)
from core.timecode import format_shot_id, parse_clip_seq_shot, split_shot_id, timecode_to_frame


# Supported image sequence formats in DaVinci Resolve's embedded Fusion Saver
FUSION_SAVER_FORMATS: List[Tuple[str, str, str]] = [
    ("exr", "OpenEXRFormat", "OpenEXR (.exr)"),
    ("png", "PNGFormat", "PNG (.png)"),
    ("tif", "TiffFormat", "TIFF (.tif)"),
    ("dpx", "DPXFormat", "DPX (.dpx)"),
    ("jpg", "JpegFormat", "JPEG (.jpg)"),
]

FORMAT_EXT_TO_ID: Dict[str, str] = {ext: fmt_id for ext, fmt_id, _ in FUSION_SAVER_FORMATS}

EXR_DEPTH_OPTIONS: List[Tuple[str, str]] = [
    ("half", "Float 16-bit (Half)"),
    ("float", "Float 32-bit (Full)"),
    ("auto", "Auto (Comp Depth)"),
]

EXR_COMPRESSION_OPTIONS: List[Tuple[str, str]] = [
    ("zips", "Zip (1 scanline)"),
    ("zip", "Zip (16 scanlines)"),
    ("piz", "PIZ"),
    ("dwaa", "DWAA"),
    ("rle", "RLE"),
    ("none", "None"),
]

COMMON_FUSION_IDENTIFIERS: Dict[str, List[str]] = {
    "media": ["comp", "cleanplate", "plate", "matte", "roto", "fg", "bg", "fx", "precomp", "ref"],
    "assets": ["cam", "geo", "lut", "matte", "texture", "element"],
}

_FALLBACK_EXR_DEPTH_INDEX: Dict[str, int] = {
    "auto": 0,
    "half": 1,
    "float": 2,
}

_FALLBACK_EXR_COMPRESSION_INDEX: Dict[str, int] = {
    "none": 0,
    "rle": 1,
    "zips": 2,
    "zip": 3,
    "piz": 4,
    "dwaa": 8,
}

_EXR_DEPTH_ALIASES: Dict[str, Tuple[str, ...]] = {
    "auto": ("auto", "default"),
    "half": ("float16", "float 16", "half", "16"),
    "float": ("float32", "float 32", "full", "32"),
}

_EXR_COMPRESSION_ALIASES: Dict[str, Tuple[str, ...]] = {
    "none": ("none", "uncompressed"),
    "rle": ("rle",),
    "zips": ("zips", "1 line", "1 scanline", "single"),
    "zip": ("16 line", "16 scanline", "zip (16", "zip"),
    "piz": ("piz",),
    "dwaa": ("dwaa",),
}


@dataclass
class FusionCompInfo:
    """Snapshot of the currently active DaVinci Resolve Fusion composition."""

    connected: bool = False
    comp_name: str = ""
    global_start: int = 0
    global_end: int = 0
    render_start: int = 0
    render_end: int = 0
    current_time: int = 0
    active_tool_name: str = ""
    recommended_source_name: str = ""
    available_tools: List[Tuple[str, str]] = field(default_factory=list)
    error: str = ""


@dataclass
class FusionSaverPlan:
    """Fully resolved export plan for creating and optionally rendering a Fusion Saver node."""

    project_name: str
    vfx_root: str
    seq: str
    shot: str
    shot_id: str
    category: str
    identifier: str
    version: str
    ext: str
    format_id: str
    exr_depth: str
    exr_compression: str
    out_dir: str
    base_name: str
    fusion_clip_path: str
    display_pattern: str
    render_start: int
    render_end: int
    renumber_sequence: bool
    sequence_start_frame: int
    has_existing_files: bool
    existing_file_count: int
    saver_node_name: str

    @property
    def frame_count(self) -> int:
        return max(1, int(self.render_end) - int(self.render_start) + 1)

    @property
    def output_start_frame(self) -> int:
        return int(self.sequence_start_frame) if self.renumber_sequence else int(self.render_start)

    @property
    def output_end_frame(self) -> int:
        return self.output_start_frame + self.frame_count - 1


@dataclass
class FusionExportResult:
    """Outcome returned by Saver creation and/or isolated Fusion rendering."""

    ok: bool
    message: str
    saver_name: str = ""
    out_dir: str = ""
    rendered: bool = False
    frame_count: int = 0
    display_file: str = ""
    thumb_path: str = ""


# =============================================================================
# SANITIZATION & VERSION HELPERS
# =============================================================================


def sanitize_identifier(identifier: str, default: str = DEFAULT_COMP_IDENTIFIER) -> str:
    """Sanitize a media/asset identifier for safe pipeline folder & file naming."""
    raw = str(identifier or "").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]+", "_", raw).strip("_")
    return cleaned or default


def format_version(version_num: int) -> str:
    """Format an integer version number as v#### (clamped >= 1)."""
    return f"v{max(1, int(version_num)):04d}"


def normalize_version_string(raw_version: str, fallback: str = DEFAULT_VERSION) -> str:
    """Normalize a version token like '3', 'v3', or 'v0003' to 'v0003'."""
    m = re.search(r"(\d+)", str(raw_version or "").strip())
    if m:
        return format_version(int(m.group(1)))
    return fallback


def sanitize_fusion_node_name(raw_name: str, fallback: str = "Saver_Pipeline") -> str:
    """Convert an arbitrary label into a valid Fusion tool name (alphanumeric + underscore)."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw_name or "").strip()).strip("_")
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"S_{cleaned}"
    return cleaned


# =============================================================================
# FUSION OBJECT & FLOW INSPECTION HELPERS
# =============================================================================


def _iter_fusion_collection(obj: Any) -> List[Any]:
    """Normalize Fusion Lua-style 1-indexed dicts or Python lists into a plain list."""
    if obj is None:
        return []
    if isinstance(obj, dict):
        try:
            keys = sorted(obj.keys(), key=lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k)))
            return [obj[k] for k in keys if obj[k] is not None]
        except Exception:
            return [v for v in obj.values() if v is not None]
    if isinstance(obj, (list, tuple)):
        return [v for v in obj if v is not None]
    return []


def _get_tool_attrs(tool: Any) -> Dict[str, Any]:
    if tool is None:
        return {}
    try:
        attrs = tool.GetAttrs()
        return attrs if isinstance(attrs, dict) else {}
    except Exception:
        return {}


def _get_tool_name(tool: Any) -> str:
    if tool is None:
        return ""
    attrs = _get_tool_attrs(tool)
    name = attrs.get("TOOLS_Name") or getattr(tool, "Name", "")
    return str(name or "").strip()


def _get_tool_reg_id(tool: Any) -> str:
    if tool is None:
        return ""
    attrs = _get_tool_attrs(tool)
    reg_id = attrs.get("TOOLS_RegID") or getattr(tool, "ID", "")
    return str(reg_id or "").strip()


def _get_upstream_tool(tool: Any) -> Any:
    """Return the tool connected to `tool`'s main input (slot 1), or None."""
    if tool is None or not hasattr(tool, "FindMainInput"):
        return None
    try:
        main_in = tool.FindMainInput(1)
        if not main_in or not hasattr(main_in, "GetConnectedOutput"):
            return None
        conn_out = main_in.GetConnectedOutput()
        if not conn_out or not hasattr(conn_out, "GetTool"):
            return None
        return conn_out.GetTool()
    except Exception:
        return None


def _has_main_output(tool: Any) -> bool:
    """Return True if `tool` exposes a primary image output that can feed a Saver."""
    if tool is None:
        return False
    reg_id = _get_tool_reg_id(tool)
    if reg_id in ("MediaOut", "Saver", "Underlay", "Note"):
        return False
    if hasattr(tool, "FindMainOutput"):
        try:
            return tool.FindMainOutput(1) is not None
        except Exception:
            pass
    return True


def _resolve_valid_comp(cand: Any) -> Any:
    if cand is not None and hasattr(cand, "AddTool") and hasattr(cand, "GetAttrs"):
        return cand
    return None


def get_active_fusion_comp(
    fu: Any = None,
    resolve: Any = None,
    explicit_comp: Any = None,
) -> Tuple[Any, str]:
    """
    Locate the active DaVinci Resolve / Fusion composition object.
    Returns (comp, error_message).
    """
    comp = _resolve_valid_comp(explicit_comp)
    if comp is not None:
        return comp, ""

    main_mod = sys.modules.get("__main__")
    for scope in (main_mod.__dict__ if main_mod else {}, builtins.__dict__, globals()):
        comp = _resolve_valid_comp(scope.get("comp"))
        if comp is not None:
            return comp, ""

    if fu is not None:
        for getter in (
            lambda: fu.GetCurrentComp() if hasattr(fu, "GetCurrentComp") else None,
            lambda: getattr(fu, "CurrentComp", None),
        ):
            try:
                comp = _resolve_valid_comp(getter())
                if comp is not None:
                    return comp, ""
            except Exception:
                pass

    if resolve is not None and hasattr(resolve, "Fusion"):
        try:
            res_fu = resolve.Fusion()
            if res_fu is not None:
                comp = _resolve_valid_comp(
                    res_fu.GetCurrentComp() if hasattr(res_fu, "GetCurrentComp") else getattr(res_fu, "CurrentComp", None)
                )
                if comp is not None:
                    return comp, ""
        except Exception:
            pass

    return (
        None,
        "No active Fusion composition found. Open a clip on DaVinci Resolve's Fusion page and click Refresh Comp.",
    )


def _trace_connectable_source(tool: Any, max_hops: int = 6) -> Any:
    """Walk upstream if `tool` is a terminal node (MediaOut / Saver) to find a connectable source."""
    cur = tool
    seen = set()
    for _ in range(max_hops):
        if cur is None:
            return None
        name = _get_tool_name(cur)
        if name in seen:
            return None
        seen.add(name)
        if _has_main_output(cur):
            return cur
        cur = _get_upstream_tool(cur)
    return None


def inspect_fusion_comp(comp: Any) -> FusionCompInfo:
    """Inspect comp frame range, active tool, connectable flow tools, and recommended Saver source."""
    if _resolve_valid_comp(comp) is None:
        return FusionCompInfo(
            connected=False,
            error="No active Fusion composition found. Open a clip on the Fusion page and click Refresh Comp.",
        )

    attrs: Dict[str, Any] = {}
    try:
        raw_attrs = comp.GetAttrs()
        if isinstance(raw_attrs, dict):
            attrs = raw_attrs
    except Exception:
        pass

    comp_name = str(attrs.get("COMPS_Name") or "").strip()
    if not comp_name and hasattr(comp, "GetName"):
        try:
            comp_name = str(comp.GetName() or "").strip()
        except Exception:
            comp_name = ""
    if not comp_name:
        comp_name = "Active Fusion Comp"

    def _int_attr(key: str, default: int) -> int:
        try:
            val = attrs.get(key)
            return int(round(float(val))) if val is not None else default
        except (TypeError, ValueError):
            return default

    global_start = _int_attr("COMPN_GlobalStart", 0)
    global_end = _int_attr("COMPN_GlobalEnd", global_start)
    render_start = _int_attr("COMPN_RenderStart", global_start)
    render_end = _int_attr("COMPN_RenderEnd", global_end)
    current_time = _int_attr("COMPN_CurrentTime", render_start)

    all_tools: List[Any] = []
    try:
        all_tools = _iter_fusion_collection(comp.GetToolList(False))
    except Exception:
        all_tools = []

    available_tools: List[Tuple[str, str]] = []
    media_outs: List[Any] = []
    media_ins: List[Any] = []
    for t in all_tools:
        t_name = _get_tool_name(t)
        t_reg = _get_tool_reg_id(t)
        if not t_name:
            continue
        if t_reg == "MediaOut":
            media_outs.append(t)
        elif t_reg == "MediaIn":
            media_ins.append(t)
        if _has_main_output(t):
            available_tools.append((t_name, t_reg))

    available_tools.sort(key=lambda item: item[0].lower())

    active_tool = None
    try:
        active_tool = getattr(comp, "ActiveTool", None)
    except Exception:
        active_tool = None
    active_tool_name = _get_tool_name(active_tool)

    # Determine recommended source tool: ActiveTool (tracing upstream from MediaOut/Saver) -> MediaOut1 upstream -> MediaIn1
    rec_tool = _trace_connectable_source(active_tool) if active_tool is not None else None
    if rec_tool is None and media_outs:
        media_outs.sort(key=lambda t: (0 if _get_tool_name(t) == "MediaOut1" else 1, _get_tool_name(t).lower()))
        for mo in media_outs:
            rec_tool = _trace_connectable_source(mo)
            if rec_tool is not None:
                break
    if rec_tool is None and media_ins:
        media_ins.sort(key=lambda t: (0 if _get_tool_name(t) == "MediaIn1" else 1, _get_tool_name(t).lower()))
        rec_tool = media_ins[0]

    rec_name = _get_tool_name(rec_tool)
    if rec_name and not any(n == rec_name for n, _ in available_tools):
        available_tools.insert(0, (rec_name, _get_tool_reg_id(rec_tool)))

    return FusionCompInfo(
        connected=True,
        comp_name=comp_name,
        global_start=global_start,
        global_end=global_end,
        render_start=render_start,
        render_end=render_end,
        current_time=current_time,
        active_tool_name=active_tool_name,
        recommended_source_name=rec_name,
        available_tools=available_tools,
        error="",
    )


# =============================================================================
# PROJECT / SEQUENCE / SHOT DISCOVERY & AUTO-MATCHING
# =============================================================================


def list_project_sequences_and_shots(
    project: Optional[Project],
    repo: ProjectRepository,
) -> Dict[str, List[str]]:
    """
    Merge sequences and shots from `project.json` with disk folders under `<vfx_root>/<SEQ>/<SHOT>/`
    (excluding ignored shots). Returns `{seq: [sorted shot codes]}`.
    """
    seq_map: Dict[str, set] = {}
    if not project:
        return {}

    for seq_name, seq_obj in project.sequences.items():
        seq_clean = str(seq_name or "").strip()
        if not seq_clean:
            continue
        bucket = seq_map.setdefault(seq_clean, set())
        for sh in seq_obj.list_shots():
            if sh.shot and not project.is_shot_ignored(sh.shot_id):
                bucket.add(sh.shot)

    for disk_seq, disk_shot in repo.discover_disk_shots(project):
        seq_map.setdefault(disk_seq, set()).add(disk_shot)

    return {seq: sorted(shots) for seq, shots in sorted(seq_map.items())}


def list_shot_identifiers(
    project: Optional[Project],
    repo: ProjectRepository,
    shot_id: str,
    category: str = "media",
) -> List[str]:
    """List existing identifier directories inside `<vfx_root>/<SEQ>/<SHOT>/<category>/`."""
    if not project or not project.vfx_root or not shot_id:
        return []
    cat_folder = "assets" if category == "assets" else "media"
    cat_dir = os.path.join(repo.get_shot_dir(project, shot_id), cat_folder)
    if not os.path.isdir(cat_dir):
        return []
    found: List[str] = []
    try:
        with os.scandir(cat_dir) as it:
            for entry in it:
                if entry.name.startswith(".") or entry.name.startswith("_"):
                    continue
                try:
                    if entry.is_dir():
                        found.append(entry.name)
                except OSError:
                    continue
    except OSError:
        return []
    found.sort(key=str.lower)
    return found


def list_existing_versions(
    project: Optional[Project],
    repo: ProjectRepository,
    shot_id: str,
    category: str,
    identifier: str,
) -> List[str]:
    """List existing `v####` version directories for an identifier, newest first."""
    if not project or not project.vfx_root or not shot_id or not identifier:
        return []
    cat_folder = "assets" if category == "assets" else "media"
    clean_id = sanitize_identifier(identifier, default="")
    if not clean_id:
        return []
    id_dir = os.path.join(repo.get_shot_dir(project, shot_id), cat_folder, clean_id)
    if not os.path.isdir(id_dir):
        return []
    versions: List[Tuple[int, str]] = []
    try:
        with os.scandir(id_dir) as it:
            for entry in it:
                m = re.match(r"^v(\d+)$", entry.name, re.IGNORECASE)
                if m:
                    try:
                        if entry.is_dir():
                            versions.append((int(m.group(1)), entry.name))
                    except OSError:
                        continue
    except OSError:
        return []
    versions.sort(key=lambda pair: pair[0], reverse=True)
    return [name for _, name in versions]


def detect_active_shot_context(
    resolve: Any,
    comp: Any,
    project: Optional[Project],
) -> Tuple[str, str, str]:
    """
    Attempt to auto-match the currently active Resolve playhead clip or Fusion comp to a Shot
    in `project`. Returns `(seq, shot, match_reason)`.
    """
    if not project:
        return "", "", ""

    all_shots = project.all_shots()
    if not all_shots:
        return "", "", ""

    # 1. Match active Resolve timeline playhead clip by timeline + start frame or clip name
    if resolve is not None:
        try:
            clip_info, _err = get_playhead_clip_info(resolve)
            if clip_info:
                tl_name = str(clip_info.get("timeline") or "").strip()
                clip_name = str(clip_info.get("clip_name") or "").strip()
                clip_start = int(clip_info.get("start_frame", -1))
                tl_fps = float(clip_info.get("timeline_fps") or clip_info.get("fps") or project.fps or 24.0)

                if clip_start >= 0:
                    for sh in all_shots:
                        if sh.timeline and tl_name and sh.timeline != tl_name:
                            continue
                        if sh.start_tc:
                            sh_start = timecode_to_frame(sh.start_tc, tl_fps)
                            if abs(sh_start - clip_start) <= 2:
                                return sh.seq, sh.shot, f"Matched from Resolve playhead ({sh.shot_id})"

                if clip_name:
                    name_matches = [sh for sh in all_shots if sh.name and sh.name == clip_name]
                    if len(name_matches) == 1:
                        sh = name_matches[0]
                        return sh.seq, sh.shot, f"Matched from clip '{clip_name}' ({sh.shot_id})"

                    parsed_seq, parsed_shot = parse_clip_seq_shot(clip_name, default_seq="", default_shot_num=0)
                    if parsed_seq and parsed_shot:
                        cand = project.get_shot(format_shot_id(parsed_seq, parsed_shot))
                        if cand:
                            return cand.seq, cand.shot, f"Parsed from clip name ({cand.shot_id})"
        except Exception:
            pass

    # 2. Fallback: match from Fusion comp name or MediaIn1 clip name
    if _resolve_valid_comp(comp) is not None:
        candidate_strings: List[str] = []
        try:
            attrs = comp.GetAttrs() or {}
            cname = str(attrs.get("COMPS_Name") or "").strip()
            if cname:
                candidate_strings.append(cname)
        except Exception:
            pass
        try:
            media_ins = _iter_fusion_collection(comp.GetToolList(False, "MediaIn"))
            for mi in media_ins[:3]:
                mi_name = _get_tool_name(mi)
                if mi_name:
                    candidate_strings.append(mi_name)
                if hasattr(mi, "GetInput"):
                    clip_prop = mi.GetInput("ClipName") or mi.GetInput("MediaSource")
                    if clip_prop:
                        candidate_strings.append(os.path.basename(str(clip_prop)))
        except Exception:
            pass

        for text in candidate_strings:
            parsed_seq, parsed_shot = parse_clip_seq_shot(text, default_seq="", default_shot_num=0)
            if parsed_seq and parsed_shot:
                cand = project.get_shot(format_shot_id(parsed_seq, parsed_shot))
                if cand:
                    return cand.seq, cand.shot, f"Matched from Fusion comp ({cand.shot_id})"

    return "", "", ""


# =============================================================================
# PLAN BUILDER
# =============================================================================


def build_fusion_saver_plan(
    project: Project,
    repo: ProjectRepository,
    seq: str,
    shot: str,
    identifier: str,
    category: str = "media",
    version: str = "",
    ext: str = "exr",
    exr_depth: str = "half",
    exr_compression: str = "zips",
    render_start: int = 0,
    render_end: int = 0,
    renumber_sequence: bool = True,
    sequence_start_frame: int = DEFAULT_START_FRAME,
) -> Tuple[Optional[FusionSaverPlan], str]:
    """
    Build a validated `FusionSaverPlan` for `<vfx_root>/<SEQ>/<SHOT>/<media|assets>/<id>/<ver>/`.
    Returns `(plan, error_message)`.
    """
    if not project or not project.vfx_root:
        return None, "Please select a valid VFX Project first."

    clean_seq = str(seq or "").strip()
    clean_shot = str(shot or "").strip()
    if not clean_seq or not clean_shot:
        return None, "Please select or create a Sequence and Shot."

    shot_id = format_shot_id(clean_seq, clean_shot)
    norm_seq, norm_shot = split_shot_id(shot_id)

    clean_id = sanitize_identifier(identifier, default="")
    if not clean_id:
        return None, "Please enter a valid Identifier (letters, numbers, underscores, or hyphens)."

    cat_folder = "assets" if str(category or "").strip().lower() == "assets" else "media"

    raw_ver = str(version or "").strip()
    if not raw_ver or raw_ver.lower().startswith("auto"):
        resolved_ver = repo.get_next_media_version(project, shot_id, cat_folder, clean_id)
    else:
        resolved_ver = normalize_version_string(raw_ver, fallback=DEFAULT_VERSION)

    clean_ext = str(ext or "exr").strip().lstrip(".").lower()
    if clean_ext not in FORMAT_EXT_TO_ID:
        clean_ext = "exr"
    format_id = FORMAT_EXT_TO_ID[clean_ext]

    out_dir = os.path.normpath(
        os.path.join(repo.get_shot_dir(project, shot_id), cat_folder, clean_id, resolved_ver)
    )
    base_name = f"{shot_id}_{clean_id}_{resolved_ver}"
    # Fusion infers 4-digit zero padding and '.' separator directly from '.0000.<ext>'
    fusion_clip_path = os.path.normpath(os.path.join(out_dir, f"{base_name}.0000.{clean_ext}"))
    display_pattern = f"{out_dir.replace(os.sep, '/')}/{base_name}.####.{clean_ext}"

    existing_count = 0
    if os.path.isdir(out_dir):
        try:
            existing_count = sum(
                1
                for entry in os.scandir(out_dir)
                if entry.is_file() and not entry.name.startswith(".")
            )
        except OSError:
            existing_count = 0

    r_start = int(render_start)
    r_end = max(r_start, int(render_end))
    node_name = sanitize_fusion_node_name(f"Saver_{clean_id}_{resolved_ver}")

    plan = FusionSaverPlan(
        project_name=project.name,
        vfx_root=project.vfx_root,
        seq=norm_seq,
        shot=norm_shot,
        shot_id=shot_id,
        category=cat_folder,
        identifier=clean_id,
        version=resolved_ver,
        ext=clean_ext,
        format_id=format_id,
        exr_depth=exr_depth if exr_depth in _FALLBACK_EXR_DEPTH_INDEX else "half",
        exr_compression=exr_compression if exr_compression in _FALLBACK_EXR_COMPRESSION_INDEX else "zips",
        out_dir=out_dir,
        base_name=base_name,
        fusion_clip_path=fusion_clip_path,
        display_pattern=display_pattern,
        render_start=r_start,
        render_end=r_end,
        renumber_sequence=bool(renumber_sequence),
        sequence_start_frame=int(sequence_start_frame),
        has_existing_files=existing_count > 0,
        existing_file_count=existing_count,
        saver_node_name=node_name,
    )
    return plan, ""


# =============================================================================
# SAVER CREATION, CONFIGURATION & ISOLATED RENDERING
# =============================================================================


def _match_combo_option_index(inp: Any, aliases: Tuple[str, ...], fallback_index: int) -> int:
    """
    Resolve a Fusion ComboControl index dynamically from input attributes when exposed,
    falling back cleanly to standard Fusion indices.
    """
    try:
        attrs = inp.GetAttrs() if hasattr(inp, "GetAttrs") else {}
        if isinstance(attrs, dict):
            combo_items = attrs.get("INPIDT_ComboControl_ID") or attrs.get("CCS_AddString")
            ordered_labels: List[Tuple[int, str]] = []
            if isinstance(combo_items, dict):
                # Fusion Lua arrays are 1-based -> map to 0-based combo index
                int_keys = sorted(
                    (int(k), str(v))
                    for k, v in combo_items.items()
                    if str(k).lstrip("-").isdigit()
                )
                min_k = int_keys[0][0] if int_keys else 0
                offset = 1 if min_k == 1 else 0
                ordered_labels = [(k - offset, lbl) for k, lbl in int_keys]
            elif isinstance(combo_items, (list, tuple)):
                ordered_labels = [(idx, str(lbl)) for idx, lbl in enumerate(combo_items)]

            for alias in aliases:
                alias_low = alias.lower()
                for idx, lbl in ordered_labels:
                    if alias_low in lbl.lower():
                        return idx
    except Exception:
        pass
    return fallback_index


def _apply_exr_options(saver: Any, depth_key: str, compression_key: str) -> None:
    """Apply OpenEXR bit depth and compression settings safely across Resolve/Fusion builds."""
    depth_idx = _FALLBACK_EXR_DEPTH_INDEX.get(depth_key, 1)
    comp_idx = _FALLBACK_EXR_COMPRESSION_INDEX.get(compression_key, 2)

    try:
        inputs = _iter_fusion_collection(saver.GetInputList()) if hasattr(saver, "GetInputList") else []
        for inp in inputs:
            in_attrs = inp.GetAttrs() if hasattr(inp, "GetAttrs") else {}
            in_id = str((in_attrs or {}).get("INPS_ID") or "")
            if in_id == "OpenEXRFormat.Depth":
                depth_idx = _match_combo_option_index(inp, _EXR_DEPTH_ALIASES.get(depth_key, ()), depth_idx)
            elif in_id == "OpenEXRFormat.Compression":
                comp_idx = _match_combo_option_index(inp, _EXR_COMPRESSION_ALIASES.get(compression_key, ()), comp_idx)
    except Exception:
        pass

    for inp_id, val in (
        ("OpenEXRFormat.Depth", depth_idx),
        ("OpenEXRFormat.Compression", comp_idx),
    ):
        try:
            saver.SetInput(inp_id, val)
        except Exception:
            pass


def _unique_tool_name(comp: Any, desired_name: str) -> str:
    """Ensure `desired_name` does not collide with an existing tool name in `comp`."""
    if not hasattr(comp, "FindTool"):
        return desired_name
    try:
        if comp.FindTool(desired_name) is None:
            return desired_name
        for suffix in range(2, 100):
            cand = f"{desired_name}_{suffix}"
            if comp.FindTool(cand) is None:
                return cand
    except Exception:
        pass
    return desired_name


def _position_saver_near_source(comp: Any, saver: Any, source_tool: Any) -> None:
    """Place `saver` neatly to the right and slightly below `source_tool` in FlowView."""
    if comp is None or saver is None or source_tool is None:
        return
    try:
        cur_frame = getattr(comp, "CurrentFrame", None)
        flow = getattr(cur_frame, "FlowView", None) if cur_frame is not None else None
        if flow is None or not hasattr(flow, "GetPosTable") or not hasattr(flow, "SetPos"):
            return
        pos = flow.GetPosTable(source_tool)
        x = y = None
        if isinstance(pos, dict):
            x = pos.get(1, pos.get(1.0, pos.get("1")))
            y = pos.get(2, pos.get(2.0, pos.get("2")))
        elif isinstance(pos, (list, tuple)) and len(pos) >= 2:
            x, y = pos[0], pos[1]
        if x is not None and y is not None:
            flow.SetPos(saver, float(x) + 2.0, float(y) + 1.0)
    except Exception:
        pass


def create_fusion_saver(
    comp: Any,
    plan: FusionSaverPlan,
    source_tool_name: str = "",
) -> Tuple[Any, str, str]:
    """
    Create, configure, wire, and position a Fusion `Saver` node according to `plan`.
    Returns `(saver_tool, actual_saver_name, error_message)`.
    """
    if _resolve_valid_comp(comp) is None:
        return None, "", "No active Fusion composition found."

    try:
        os.makedirs(plan.out_dir, exist_ok=True)
    except OSError as exc:
        return None, "", f"Could not create output directory:\n{plan.out_dir}\n\n{exc}"

    source_tool = None
    if source_tool_name and hasattr(comp, "FindTool"):
        try:
            source_tool = comp.FindTool(source_tool_name)
        except Exception:
            source_tool = None

    started_undo = False
    locked = False
    try:
        if hasattr(comp, "StartUndo"):
            try:
                comp.StartUndo(f"VFX Pipeline Saver ({plan.shot_id} {plan.identifier})")
                started_undo = True
            except Exception:
                pass
        if hasattr(comp, "Lock"):
            try:
                comp.Lock()
                locked = True
            except Exception:
                pass

        saver = comp.AddTool("Saver")
        if saver is None:
            return None, "", "Fusion returned None when creating the Saver node."

        # Configure Clip path, format, directory creation, and sequence start frame
        saver.SetInput("Clip", plan.fusion_clip_path)
        try:
            saver.SetInput("OutputFormat", plan.format_id)
        except Exception:
            pass
        try:
            saver.SetInput("CreateDir", 1)
        except Exception:
            pass

        if plan.renumber_sequence:
            try:
                saver.SetInput("SetSequenceStart", 1)
                saver.SetInput("SequenceStartFrame", int(plan.sequence_start_frame))
            except Exception:
                pass
        else:
            try:
                saver.SetInput("SetSequenceStart", 0)
            except Exception:
                pass

        if plan.ext == "exr":
            _apply_exr_options(saver, plan.exr_depth, plan.exr_compression)

        # Name & metadata comment
        unique_name = _unique_tool_name(comp, plan.saver_node_name)
        try:
            saver.SetAttrs({"TOOLS_Name": unique_name, "TOOLB_NameSet": True})
        except Exception:
            pass

        comment_text = (
            f"VFX Pipeline Hub Saver\n"
            f"Project: {plan.project_name}\n"
            f"Shot: {plan.shot_id}\n"
            f"Target: {plan.category}/{plan.identifier}/{plan.version}"
        )
        try:
            saver.SetInput("Comments", comment_text)
        except Exception:
            pass

        # Connect upstream node & position cleanly in FlowView
        if source_tool is not None:
            connected = False
            try:
                connected = bool(saver.ConnectInput("Input", source_tool))
            except Exception:
                connected = False
            if not connected:
                try:
                    main_in = saver.FindMainInput(1)
                    main_out = source_tool.FindMainOutput(1)
                    if main_in is not None and main_out is not None:
                        main_in.ConnectTo(main_out)
                except Exception:
                    pass
            _position_saver_near_source(comp, saver, source_tool)

        actual_name = _get_tool_name(saver) or unique_name
        return saver, actual_name, ""
    except Exception as exc:
        return None, "", f"Failed to create Fusion Saver node: {exc}"
    finally:
        if locked and hasattr(comp, "Unlock"):
            try:
                comp.Unlock()
            except Exception:
                pass
        if started_undo and hasattr(comp, "EndUndo"):
            try:
                comp.EndUndo(True)
            except Exception:
                pass


def render_fusion_saver(
    comp: Any,
    saver: Any,
    plan: FusionSaverPlan,
    repo: ProjectRepository,
    project: Project,
    update_thumbnail: bool = True,
    passthrough_after_export: bool = False,
    on_status: Optional[Callable[[str], None]] = None,
) -> FusionExportResult:
    """
    Isolate `saver` (temporarily bypassing all other Saver nodes in `comp`), execute
    `comp.Render(...)`, restore all other Saver states, verify rendered files, and
    refresh Project Manager media thumbnails.
    """
    if _resolve_valid_comp(comp) is None or saver is None:
        return FusionExportResult(ok=False, message="Missing Fusion composition or Saver node.")

    saver_name = _get_tool_name(saver) or plan.saver_node_name

    # Snapshot PassThrough state for every Saver in the comp so we never overwrite unrelated Savers
    all_savers: List[Any] = []
    try:
        all_savers = _iter_fusion_collection(comp.GetToolList(False, "Saver"))
    except Exception:
        all_savers = []

    other_savers_state: List[Tuple[Any, bool]] = []
    for s_tool in all_savers:
        s_name = _get_tool_name(s_tool)
        is_target = (s_tool is saver) or (s_name and s_name == saver_name)
        if not is_target:
            orig_pt = bool(_get_tool_attrs(s_tool).get("TOOLB_PassThrough", False))
            other_savers_state.append((s_tool, orig_pt))

    if on_status:
        on_status(
            f"Rendering {saver_name} (comp frames {plan.render_start}-{plan.render_end})..."
        )

    render_ok = False
    render_err = ""
    try:
        # Bypass all other Savers, ensure target Saver is active
        for s_tool, _ in other_savers_state:
            try:
                s_tool.SetAttrs({"TOOLB_PassThrough": True})
            except Exception:
                pass
        try:
            saver.SetAttrs({"TOOLB_PassThrough": False})
        except Exception:
            pass

        render_opts: Dict[str, Any] = {
            "Start": int(plan.render_start),
            "End": int(plan.render_end),
            "Wait": True,
            "Tool": saver,
            "HiQ": True,
            "MotionBlur": True,
        }
        try:
            render_ok = bool(comp.Render(render_opts))
        except Exception as first_exc:
            # Fallback if this Fusion build rejects the "Tool" key (other Savers remain bypassed)
            fallback_opts = {k: v for k, v in render_opts.items() if k != "Tool"}
            try:
                render_ok = bool(comp.Render(fallback_opts))
            except Exception as second_exc:
                render_ok = False
                render_err = f"{first_exc} (fallback failed: {second_exc})"
    finally:
        # Always restore every other Saver's original PassThrough state
        for s_tool, orig_pt in other_savers_state:
            try:
                s_tool.SetAttrs({"TOOLB_PassThrough": orig_pt})
            except Exception:
                pass
        if passthrough_after_export:
            try:
                saver.SetAttrs({"TOOLB_PassThrough": True})
            except Exception:
                pass

    if not render_ok:
        detail = f": {render_err}" if render_err else " (cancelled or failed in Fusion)"
        return FusionExportResult(
            ok=False,
            message=f"Created Saver '{saver_name}', but Fusion render did not complete{detail}.",
            saver_name=saver_name,
            out_dir=plan.out_dir,
            rendered=False,
        )

    # Normalize sequence '.' separator (safety net for Fusion naming quirks)
    try:
        normalize_plate_render_files(plan.out_dir, plan.base_name)
    except Exception:
        pass

    repo.invalidate_media_cache(plan.shot_id, project)
    inspected = repo.inspect_media_folder(plan.out_dir)
    if not inspected:
        return FusionExportResult(
            ok=False,
            message=(
                f"Fusion reported render complete for '{saver_name}', but no output files were found in:\n"
                f"{plan.out_dir}\n\n"
                "Check that the Saver node is connected to a valid upstream image stream."
            ),
            saver_name=saver_name,
            out_dir=plan.out_dir,
            rendered=False,
        )

    thumb_path = ""
    if update_thumbnail and inspected.get("is_playable"):
        if on_status:
            on_status("Updating Project Manager thumbnail...")
        try:
            media_dict = {
                "shot_id": plan.shot_id,
                "category": plan.category,
                "identifier": plan.identifier,
                "version": plan.version,
                "version_dir": plan.out_dir,
                **inspected,
            }
            thumb_path = generate_media_thumbnail(project, media_dict, force=True) or ""

            # Backfill shot thumbnail if missing
            shot_obj = project.get_shot(plan.shot_id)
            if shot_obj is not None and not find_existing_shot_thumbnail(project, plan.shot_id):
                shot_thumb = generate_shot_thumbnail(
                    project, repo, shot_obj, force=False, media_dict=media_dict
                )
                if shot_thumb:
                    repo.save(project)
        except Exception:
            pass

    frame_count = int(inspected.get("frame_count") or 1)
    display_file = str(inspected.get("display_file") or "")
    frame_label = "frame" if frame_count == 1 else "frames"
    return FusionExportResult(
        ok=True,
        message=(
            f"Exported {frame_count} {frame_label} via '{saver_name}' "
            f"to {plan.shot_id}/{plan.category}/{plan.identifier}/{plan.version}/"
        ),
        saver_name=saver_name,
        out_dir=plan.out_dir,
        rendered=True,
        frame_count=frame_count,
        display_file=display_file,
        thumb_path=thumb_path,
    )

"""Pure-Python project/shot/workflow context detection and output path builders for ComfyUI."""

from dataclasses import asdict, dataclass
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from config import (
    DEFAULT_AI_IDENTIFIER,
    DEFAULT_START_FRAME,
    DEFAULT_VERSION,
    load_user_settings,
)
from core.models import MediaItem, Project
from core.storage import ProjectRepository
from core.timecode import format_shot_id, split_shot_id


VERSION_MODE_AUTO_NEXT = "Auto Next"
VERSION_MODE_MATCH_WORKFLOW = "Match Workflow"
VERSION_MODE_MANUAL = "Manual"
VERSION_MODES = (
    VERSION_MODE_AUTO_NEXT,
    VERSION_MODE_MATCH_WORKFLOW,
    VERSION_MODE_MANUAL,
)

# Output media format registry: label -> (ext, is_movie, bit_depth, is_exr, codec_key)
MEDIA_FORMAT_SPECS: Dict[str, Tuple[str, bool, int, bool, str]] = {
    "PNG (8-bit)": ("png", False, 8, False, "png8"),
    "PNG (16-bit)": ("png", False, 16, False, "png16"),
    "EXR (16-bit half, ZIP1)": ("exr", False, 16, True, "exr16"),
    "EXR (32-bit float, ZIP1)": ("exr", False, 32, True, "exr32"),
    "MP4 (H.264)": ("mp4", True, 8, False, "mp4_h264"),
    "MOV (ProRes 422 HQ)": ("mov", True, 10, False, "mov_prores422hq"),
    "MOV (ProRes 4444)": ("mov", True, 10, False, "mov_prores4444"),
}
MEDIA_FORMAT_OPTIONS: Tuple[str, ...] = tuple(MEDIA_FORMAT_SPECS.keys())

ASSET_IMAGE_FORMAT_OPTIONS: Tuple[str, ...] = (
    "PNG (8-bit)",
    "PNG (16-bit)",
    "EXR (16-bit half, ZIP1)",
)

MOVIE_EXTENSIONS = {".mov", ".mp4", ".mxf", ".avi", ".mkv", ".webm"}
EXR_LIKE_EXTENSIONS = {".exr", ".dpx"}
STILL_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".exr", ".dpx"}
SUPPORTED_3D_EXTENSIONS = {
    ".glb", ".gltf", ".obj", ".fbx", ".stl", ".ply", ".usdz", ".splat", ".spz", ".ksplat",
}

_CONTEXT_LOCK = threading.Lock()
_ACTIVE_CONTEXT: Optional["ComfyPipelineContext"] = None


@dataclass
class ComfyPipelineContext:
    """Resolved VFX Pipeline context for the active ComfyUI server session."""

    vfx_root: str = ""
    project_name: str = ""
    seq: str = ""
    shot: str = ""
    shot_id: str = ""
    task: str = ""
    workflow_version: str = ""
    workflow_path: str = ""
    source: str = "none"  # "session", "workflow", "env", "settings", "none"

    @property
    def is_valid_project(self) -> bool:
        return bool(self.vfx_root and os.path.isdir(self.vfx_root))

    @property
    def is_valid_shot(self) -> bool:
        return bool(self.is_valid_project and self.seq and self.shot)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["is_valid_project"] = self.is_valid_project
        data["is_valid_shot"] = self.is_valid_shot
        return data


def sanitize_identifier(identifier: str, default: str = DEFAULT_AI_IDENTIFIER) -> str:
    """Sanitize a media or asset identifier for safe folder/file naming."""
    raw = (identifier or "").strip()
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]+", "_", raw).strip("_")
    return cleaned or default


def format_version(version_num: int) -> str:
    """Format an integer version number as v#### (clamped to >= 1)."""
    return f"v{max(1, int(version_num)):04d}"


def parse_version_number(version_str: str, default: int = 1) -> int:
    """Extract integer version number from a string like 'v0003'."""
    m = re.search(r"(\d+)", str(version_str or ""))
    return max(1, int(m.group(1))) if m else default


def find_project_root_for_path(path: str) -> str:
    """Walk up parent directories from `path` to locate the VFX project root containing `project.json`."""
    if not path:
        return ""
    cur = os.path.normpath(os.path.abspath(path))
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        if os.path.isfile(os.path.join(cur, "project.json")):
            return cur
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return ""


def resolve_context_from_workflow_path(workflow_path: str) -> Optional[ComfyPipelineContext]:
    """
    Resolve Project, Sequence, Shot, Task, and Workflow Version from a ComfyUI workflow path
    following `<vfx_root>/<SEQ>/<SHOT>/scenes/<task>/<file>_v####.json`.
    """
    if not workflow_path:
        return None
    norm_path = os.path.normpath(os.path.abspath(workflow_path))
    vfx_root = find_project_root_for_path(norm_path)
    if not vfx_root:
        return None

    rel = os.path.relpath(norm_path, vfx_root)
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]

    seq = ""
    shot = ""
    shot_id = ""
    task = ""
    wf_version = ""

    if len(parts) >= 2 and not parts[0].startswith("_"):
        seq = parts[0]
        shot = parts[1]
        shot_id = format_shot_id(seq, shot)
    if len(parts) >= 4 and parts[2].lower() == "scenes":
        task = parts[3]

    fname = os.path.basename(norm_path)
    m_ver = re.search(r"_(v\d{3,5})(?:\.[^.]+)?$", fname, re.IGNORECASE)
    if m_ver:
        wf_version = format_version(parse_version_number(m_ver.group(1)))

    repo = ProjectRepository()
    project = repo.load(vfx_root)

    return ComfyPipelineContext(
        vfx_root=vfx_root,
        project_name=project.name,
        seq=seq,
        shot=shot,
        shot_id=shot_id,
        task=task,
        workflow_version=wf_version,
        workflow_path=norm_path,
        source="workflow",
    )


def _resolve_context_from_env_or_settings() -> ComfyPipelineContext:
    """Fallback context resolution from environment variables or user_settings.json."""
    env_wf = (os.environ.get("VFX_COMFY_WORKFLOW") or "").strip()
    if env_wf:
        from_wf = resolve_context_from_workflow_path(env_wf)
        if from_wf and from_wf.is_valid_project:
            return from_wf

    env_root = (
        os.environ.get("VFX_PROJECT_ROOT")
        or os.environ.get("VFX_VFX_ROOT")
        or os.environ.get("VFX_PRISM_ROOT")
        or ""
    ).strip()
    if env_root and os.path.isdir(env_root):
        resolved_root = ProjectRepository.resolve_vfx_root(env_root)
        repo = ProjectRepository()
        project = repo.load(resolved_root)
        env_shot_id = os.environ.get("VFX_SHOT_ID", "").strip()
        env_seq = os.environ.get("VFX_SEQ", "").strip()
        env_shot = os.environ.get("VFX_SHOT", "").strip()
        if env_shot_id and not (env_seq and env_shot):
            env_seq, env_shot = split_shot_id(env_shot_id)
        shot_id = format_shot_id(env_seq, env_shot) if (env_seq and env_shot) else env_shot_id
        return ComfyPipelineContext(
            vfx_root=resolved_root,
            project_name=project.name or os.environ.get("VFX_PROJECT_NAME", ""),
            seq=env_seq,
            shot=env_shot,
            shot_id=shot_id,
            task=os.environ.get("VFX_DEPARTMENT", "").strip() or "ai",
            workflow_version=os.environ.get("VFX_SCENE_VERSION", "").strip(),
            workflow_path=env_wf,
            source="env",
        )

    settings = load_user_settings()
    last_root = (settings.get("last_project_root") or "").strip()
    if last_root and os.path.isdir(last_root):
        resolved_root = ProjectRepository.resolve_vfx_root(last_root)
        repo = ProjectRepository()
        project = repo.load(resolved_root)
        return ComfyPipelineContext(
            vfx_root=resolved_root,
            project_name=project.name,
            source="settings",
        )

    return ComfyPipelineContext(source="none")


def get_active_context() -> ComfyPipelineContext:
    """Return the active ComfyUI pipeline context (session override -> env -> user_settings)."""
    with _CONTEXT_LOCK:
        if _ACTIVE_CONTEXT is not None and _ACTIVE_CONTEXT.is_valid_project:
            return _ACTIVE_CONTEXT
    return _resolve_context_from_env_or_settings()


def set_active_context(
    vfx_root: str = "",
    shot_id: str = "",
    task: str = "",
    workflow_version: str = "",
    workflow_path: str = "",
    source: str = "session",
) -> ComfyPipelineContext:
    """Update the in-process active pipeline context for the ComfyUI server session."""
    global _ACTIVE_CONTEXT

    ctx: Optional[ComfyPipelineContext] = None
    if workflow_path:
        parsed = resolve_context_from_workflow_path(workflow_path)
        if parsed and parsed.is_valid_project:
            ctx = parsed
            ctx.source = source

    if ctx is None:
        resolved_root = ProjectRepository.resolve_vfx_root(vfx_root) if vfx_root else ""
        project_name = ""
        if resolved_root and os.path.isdir(resolved_root):
            repo = ProjectRepository()
            project = repo.load(resolved_root)
            project_name = project.name
        seq, shot = split_shot_id(shot_id) if shot_id else ("", "")
        norm_sid = format_shot_id(seq, shot) if (seq and shot) else (shot_id or "").strip()
        ctx = ComfyPipelineContext(
            vfx_root=resolved_root,
            project_name=project_name,
            seq=seq,
            shot=shot,
            shot_id=norm_sid,
            task=(task or "").strip(),
            workflow_version=(workflow_version or "").strip(),
            workflow_path=os.path.normpath(workflow_path) if workflow_path else "",
            source=source,
        )
    else:
        if vfx_root and os.path.isdir(vfx_root):
            ctx.vfx_root = ProjectRepository.resolve_vfx_root(vfx_root)
        if shot_id:
            seq, shot = split_shot_id(shot_id)
            if seq and shot:
                ctx.seq = seq
                ctx.shot = shot
                ctx.shot_id = format_shot_id(seq, shot)
        if task:
            ctx.task = task.strip()
        if workflow_version:
            ctx.workflow_version = format_version(parse_version_number(workflow_version))

    with _CONTEXT_LOCK:
        _ACTIVE_CONTEXT = ctx
    return ctx


def reset_active_context() -> None:
    """Clear any session override (mainly for testing)."""
    global _ACTIVE_CONTEXT
    with _CONTEXT_LOCK:
        _ACTIVE_CONTEXT = None


# =============================================================================
# PROJECT / SHOT / MEDIA / ASSET DISCOVERY HELPERS
# =============================================================================

def list_project_roots(active_root: str = "") -> List[str]:
    """Return deduplicated existing VFX project roots (active + recent_projects + last_project_root)."""
    roots: List[str] = []
    seen = set()

    def _add(raw_path: str) -> None:
        raw = (raw_path or "").strip()
        if not raw or not os.path.isdir(raw):
            return
        resolved = ProjectRepository.resolve_vfx_root(raw)
        if not os.path.isdir(resolved):
            return
        key = os.path.normcase(os.path.normpath(resolved))
        if key not in seen:
            seen.add(key)
            roots.append(os.path.normpath(resolved))

    _add(active_root)
    ctx = get_active_context()
    _add(ctx.vfx_root)

    settings = load_user_settings()
    _add(settings.get("last_project_root", ""))
    for p in settings.get("recent_projects", []):
        _add(p)

    return roots


def list_project_shots(vfx_root: str) -> List[str]:
    """Return sorted Shot IDs registered in project.json or discovered on disk."""
    if not vfx_root or not os.path.isdir(vfx_root):
        return []
    repo = ProjectRepository()
    project = repo.load(vfx_root)
    seen = set()
    shot_ids: List[str] = []
    for sh in project.all_shots():
        sid = sh.shot_id
        if sid and sid.lower() not in seen:
            seen.add(sid.lower())
            shot_ids.append(sid)
    for seq, sh_code in repo.discover_disk_shots(project):
        sid = format_shot_id(seq, sh_code)
        if sid and sid.lower() not in seen:
            seen.add(sid.lower())
            shot_ids.append(sid)
    shot_ids.sort()
    return shot_ids


def list_shot_identifiers(vfx_root: str, shot_id: str, category: str = "media") -> List[str]:
    """Return sorted media or asset identifier folders present inside a shot."""
    if not vfx_root or not os.path.isdir(vfx_root) or not shot_id:
        return []
    repo = ProjectRepository()
    project = repo.load(vfx_root)
    cat = "assets" if (category or "").strip().lower() == "assets" else "media"
    items = repo.scan_all_shot_media(project, shot_id, use_cache=False, categories=(cat,), check_thumbs=False)
    idents = sorted({m.identifier for m in items if m.identifier}, key=lambda s: (s.lower() != "plate", s.lower()))
    return idents


def list_shot_versions(
    vfx_root: str,
    shot_id: str,
    category: str = "media",
    identifier: str = "plate",
    include_latest: bool = True,
) -> List[str]:
    """Return sorted version strings (newest first), optionally prefixed with 'latest'."""
    versions: List[str] = ["latest"] if include_latest else []
    if not vfx_root or not os.path.isdir(vfx_root) or not shot_id or not identifier:
        return versions
    repo = ProjectRepository()
    project = repo.load(vfx_root)
    cat = "assets" if (category or "").strip().lower() == "assets" else "media"
    items = [
        m for m in repo.scan_all_shot_media(project, shot_id, use_cache=False, categories=(cat,), check_thumbs=False)
        if m.identifier.lower() == identifier.strip().lower()
    ]
    items.sort(key=lambda m: (m.version_num, m.version.lower()), reverse=True)
    for m in items:
        if m.version not in versions:
            versions.append(m.version)
    return versions


def resolve_media_item(
    vfx_root: str,
    shot_id: str,
    category: str = "media",
    identifier: str = "plate",
    version: str = "latest",
) -> Optional[MediaItem]:
    """Resolve a specific or 'latest' MediaItem for a shot."""
    if not vfx_root or not os.path.isdir(vfx_root) or not shot_id or not identifier:
        return None
    repo = ProjectRepository()
    project = repo.load(vfx_root)
    cat = "assets" if (category or "").strip().lower() == "assets" else "media"
    items = [
        m for m in repo.scan_all_shot_media(project, shot_id, use_cache=False, categories=(cat,), check_thumbs=False)
        if m.identifier.lower() == identifier.strip().lower()
    ]
    if not items:
        return None
    ver_clean = (version or "latest").strip().lower()
    if not ver_clean or ver_clean == "latest":
        return max(items, key=lambda m: (m.version_num, m.version.lower()))
    for m in items:
        if m.version.lower() == ver_clean:
            return m
    return None


def list_version_files(
    vfx_root: str,
    shot_id: str,
    category: str = "assets",
    identifier: str = "",
    version: str = "latest",
) -> List[str]:
    """List selectable non-sidecar files inside a resolved version directory."""
    options = ["auto (first file)"]
    item = resolve_media_item(vfx_root, shot_id, category=category, identifier=identifier, version=version)
    if not item:
        return options
    folder = item.folder_path or item.version_dir
    if not folder or not os.path.isdir(folder):
        return options
    files: List[str] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                low = entry.name.lower()
                if low.endswith(".workflow.json") or low.endswith(".meta.json") or low in ("thumbs.db", ".ds_store"):
                    continue
                files.append(entry.name)
    except OSError:
        pass
    files.sort(key=str.lower)
    options.extend(files)
    return options


def get_shot_specs(vfx_root: str, shot_id: str) -> Dict[str, Any]:
    """Return normalized shot specs (start_frame, end_frame, fps, width, height) from project.json."""
    specs: Dict[str, Any] = {
        "start_frame": DEFAULT_START_FRAME,
        "end_frame": DEFAULT_START_FRAME + 64,
        "fps": 24.0,
        "width": 1920,
        "height": 1080,
    }
    if not vfx_root or not os.path.isdir(vfx_root):
        return specs
    repo = ProjectRepository()
    project = repo.load(vfx_root)
    sh = project.get_shot(shot_id) if shot_id else None
    w, h = project.resolution
    if sh:
        specs["start_frame"] = int(sh.start_frame or project.default_start_frame or DEFAULT_START_FRAME)
        specs["end_frame"] = int(sh.end_frame or specs["start_frame"])
        specs["fps"] = float(project.effective_shot_fps(sh))
        if sh.resolution:
            w, h = sh.resolution
    else:
        specs["start_frame"] = int(project.default_start_frame or DEFAULT_START_FRAME)
        specs["fps"] = float(project.fps or 24.0)
    specs["width"] = int(round(float(w)))
    specs["height"] = int(round(float(h)))
    return specs


# =============================================================================
# OUTPUT PATH BUILDERS
# =============================================================================

def resolve_output_version(
    project: Project,
    repo: ProjectRepository,
    shot_id: str,
    category: str,
    identifier: str,
    version_mode: str = VERSION_MODE_AUTO_NEXT,
    manual_version: int = 1,
    workflow_version: str = "",
) -> str:
    """Resolve output version string (v####) according to version_mode."""
    mode = (version_mode or VERSION_MODE_AUTO_NEXT).strip()
    if mode == VERSION_MODE_MANUAL:
        return format_version(manual_version)
    if mode == VERSION_MODE_MATCH_WORKFLOW:
        wf_ver = workflow_version or get_active_context().workflow_version
        if wf_ver:
            return format_version(parse_version_number(wf_ver))
        return DEFAULT_VERSION
    return repo.get_next_media_version(project, shot_id, category, identifier)


def build_media_output_spec(
    vfx_root: str,
    shot_id: str,
    identifier: str = DEFAULT_AI_IDENTIFIER,
    version_mode: str = VERSION_MODE_AUTO_NEXT,
    manual_version: int = 1,
    workflow_version: str = "",
    file_format: str = "PNG (8-bit)",
    single_frame_naming: str = "Frame Numbered",
    frame_count: int = 1,
    start_frame: int = DEFAULT_START_FRAME,
) -> Dict[str, Any]:
    """
    Build standardized ComfyUI media export specification under
    `<vfx_root>/<SEQ>/<SHOT>/media/<identifier>/<v####>/`.
    """
    seq, shot = split_shot_id(shot_id)
    if not vfx_root or not os.path.isdir(vfx_root) or not seq or not shot:
        return {}

    repo = ProjectRepository()
    project = repo.load(vfx_root)
    norm_shot_id = format_shot_id(seq, shot)
    clean_id = sanitize_identifier(identifier, default=DEFAULT_AI_IDENTIFIER)
    ext, is_movie, bit_depth, is_exr, codec_key = MEDIA_FORMAT_SPECS.get(
        file_format, MEDIA_FORMAT_SPECS["PNG (8-bit)"]
    )
    resolved_ver = resolve_output_version(
        project=project,
        repo=repo,
        shot_id=norm_shot_id,
        category="media",
        identifier=clean_id,
        version_mode=version_mode,
        manual_version=manual_version,
        workflow_version=workflow_version,
    )

    out_dir = os.path.normpath(
        os.path.join(repo.get_shot_dir(project, norm_shot_id), "media", clean_id, resolved_ver)
    )
    base_name = f"{norm_shot_id}_{clean_id}_{resolved_ver}"

    use_sequence_numbering = (not is_movie) and (
        frame_count > 1 or (single_frame_naming or "").strip().lower() != "single file"
    )
    if is_movie:
        pattern = os.path.join(out_dir, f"{base_name}.{ext}")
    elif use_sequence_numbering:
        pattern = os.path.join(out_dir, f"{base_name}.%04d.{ext}")
    else:
        pattern = os.path.join(out_dir, f"{base_name}.{ext}")

    return {
        "vfx_root": project.vfx_root,
        "shot_id": norm_shot_id,
        "category": "media",
        "identifier": clean_id,
        "resolved_version": resolved_ver,
        "out_dir": out_dir,
        "base_name": base_name,
        "ext": ext,
        "is_movie": is_movie,
        "is_sequence": use_sequence_numbering,
        "bit_depth": bit_depth,
        "is_exr": is_exr,
        "codec_key": codec_key,
        "start_frame": int(start_frame),
        "output_pattern": pattern.replace("\\", "/"),
    }


def build_asset_output_spec(
    vfx_root: str,
    shot_id: str,
    identifier: str = "ai_asset",
    version_mode: str = VERSION_MODE_AUTO_NEXT,
    manual_version: int = 1,
    workflow_version: str = "",
    ext: str = "glb",
) -> Dict[str, Any]:
    """
    Build standardized ComfyUI asset export specification under
    `<vfx_root>/<SEQ>/<SHOT>/assets/<identifier>/<v####>/`.
    """
    seq, shot = split_shot_id(shot_id)
    if not vfx_root or not os.path.isdir(vfx_root) or not seq or not shot:
        return {}

    repo = ProjectRepository()
    project = repo.load(vfx_root)
    norm_shot_id = format_shot_id(seq, shot)
    clean_id = sanitize_identifier(identifier, default="ai_asset")
    clean_ext = (ext or "glb").strip().lstrip(".").lower() or "glb"
    resolved_ver = resolve_output_version(
        project=project,
        repo=repo,
        shot_id=norm_shot_id,
        category="assets",
        identifier=clean_id,
        version_mode=version_mode,
        manual_version=manual_version,
        workflow_version=workflow_version,
    )

    out_dir = os.path.normpath(
        os.path.join(repo.get_shot_dir(project, norm_shot_id), "assets", clean_id, resolved_ver)
    )
    base_name = f"{norm_shot_id}_{clean_id}_{resolved_ver}"
    filepath = os.path.normpath(os.path.join(out_dir, f"{base_name}.{clean_ext}"))

    return {
        "vfx_root": project.vfx_root,
        "shot_id": norm_shot_id,
        "category": "assets",
        "identifier": clean_id,
        "resolved_version": resolved_ver,
        "out_dir": out_dir,
        "base_name": base_name,
        "ext": clean_ext,
        "filepath": filepath,
        "output_pattern": filepath.replace("\\", "/"),
    }

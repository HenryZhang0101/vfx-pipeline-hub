"""Shared UI controllers & workflow helpers reused across Project Manager, DCC Launcher, and Resolve UI."""

import os
import re
import shutil
import struct
import sys
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from qtpy.QtCore import QByteArray, QEventLoop, QMimeData, Qt, QThread, QUrl, Signal
from qtpy.QtWidgets import QApplication, QMessageBox, QProgressDialog, QWidget

from config import (
    get_ocio_config,
    is_network_path,
    load_user_settings,
    open_path_in_os,
    save_user_settings,
)
from core.models import Project, Shot
from core.storage import ProjectRepository, sanitize_task_name
from core.timecode import format_shot_id, split_shot_id

if TYPE_CHECKING:
    from dccs import DCCRegistry


def get_recorded_recent_projects() -> List[str]:
    """Return all recorded recent VFX project paths from user_settings.json without blocking on network I/O."""
    settings = load_user_settings()
    recents: List[str] = []
    seen = set()
    for p in settings.get("recent_projects", []):
        raw = str(p or "").strip()
        if not raw:
            continue
        norm = os.path.normpath(raw)
        key = os.path.normcase(norm)
        if key not in seen:
            seen.add(key)
            recents.append(norm)
    return recents


def get_saved_recent_projects(initial_root: str = "") -> List[str]:
    """
    Fast startup helper: returns deduplicated recent projects from user_settings.json.
    Local directories are verified cheaply via os.path.isdir(); UNC/network paths are kept
    without synchronous SMB probing so offline shares never stall app launch.
    """
    settings = load_user_settings()
    recents: List[str] = []
    seen = set()
    for p in settings.get("recent_projects", []):
        raw = str(p or "").strip()
        if not raw:
            continue
        if is_network_path(raw):
            resolved = os.path.normpath(raw)
            key = os.path.normcase(resolved)
            if key not in seen:
                seen.add(key)
                recents.append(resolved)
            continue
        if os.path.isdir(raw):
            resolved = ProjectRepository.resolve_vfx_root(raw)
            key = os.path.normcase(resolved)
            if os.path.isdir(resolved) and key not in seen:
                seen.add(key)
                recents.append(resolved)

    if initial_root:
        init_raw = str(initial_root).strip()
        if init_raw and (is_network_path(init_raw) or os.path.isdir(init_raw)):
            norm_init = (
                os.path.normpath(init_raw)
                if is_network_path(init_raw)
                else ProjectRepository.resolve_vfx_root(init_raw)
            )
            key_init = os.path.normcase(norm_init)
            recents = [r for r in recents if os.path.normcase(r) != key_init]
            recents.insert(0, norm_init)

    return recents


def scan_drive_for_projects(existing: Optional[List[str]] = None) -> List[str]:
    """Scans the configured default_projects_root for VFX projects (safe to call from a background thread)."""
    known = set(existing or [])
    found: List[str] = []
    scan_root = (load_user_settings().get("default_projects_root") or "").strip()
    if not scan_root or not os.path.isdir(scan_root):
        return found
    try:
        top_entries = sorted(os.scandir(scan_root), key=lambda e: e.name, reverse=True)
    except OSError:
        return found
    for entry in top_entries:
        name = entry.name
        if name.startswith("_") or name.startswith("."):
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        full_p = entry.path
        if os.path.isfile(os.path.join(full_p, "project.json")):
            norm_p = os.path.normpath(full_p)
            if norm_p not in known:
                known.add(norm_p)
                found.append(norm_p)
            continue
        try:
            sub_entries = sorted(os.scandir(full_p), key=lambda e: e.name)
        except OSError:
            continue
        for sub_entry in sub_entries:
            try:
                if not sub_entry.is_dir():
                    continue
            except OSError:
                continue
            sub_p = sub_entry.path
            if os.path.isfile(os.path.join(sub_p, "project.json")) or sub_entry.name.lower() in ("04_vfx", "05_vfx"):
                norm_sub = os.path.normpath(sub_p)
                if norm_sub not in known:
                    known.add(norm_sub)
                    found.append(norm_sub)
    return found


def discover_recent_projects(initial_root: str = "") -> List[str]:
    """Return deduplicated recent VFX project root directories, scanning default_projects_root if configured."""
    recents = get_saved_recent_projects(initial_root)
    recents.extend(scan_drive_for_projects(recents))
    return recents


def register_recent_project(root_dir: str, project_name: str = "") -> None:
    """Persist a VFX project root directory (and optional cached display name) at the top of recent_projects."""
    if not root_dir:
        return
    norm_root = (
        os.path.normpath(root_dir)
        if is_network_path(root_dir)
        else ProjectRepository.resolve_vfx_root(root_dir)
    )
    key_root = os.path.normcase(norm_root)
    settings = load_user_settings()
    existing_raw = settings.get("recent_projects", [])
    recents = [r for r in get_recorded_recent_projects() if os.path.normcase(r) != key_root]
    recents.insert(0, norm_root)
    recents = recents[:50]

    names_cache = dict(settings.get("recent_project_names") or {})
    clean_name = (project_name or "").strip()
    name_changed = False
    if clean_name and names_cache.get(key_root) != clean_name:
        names_cache[key_root] = clean_name
        name_changed = True

    already_current = (
        not name_changed
        and settings.get("last_project_root") == norm_root
        and isinstance(existing_raw, list)
        and existing_raw == recents
    )
    if already_current:
        return

    payload: Dict[str, Any] = {"recent_projects": recents, "last_project_root": norm_root}
    if name_changed:
        payload["recent_project_names"] = names_cache
    save_user_settings(payload)


def set_recent_projects(paths: List[str]) -> List[str]:
    """Replace the persisted recent_projects list in user_settings.json and sync last_project_root."""
    cleaned: List[str] = []
    seen = set()
    for p in paths or []:
        raw = str(p or "").strip()
        if not raw:
            continue
        if is_network_path(raw):
            resolved = os.path.normpath(raw)
        else:
            resolved = ProjectRepository.resolve_vfx_root(raw) if os.path.isdir(raw) else os.path.normpath(raw)
        key = os.path.normcase(resolved)
        if key not in seen:
            seen.add(key)
            cleaned.append(resolved)

    settings = load_user_settings()
    last_root = str(settings.get("last_project_root") or "").strip()
    if last_root:
        last_key = os.path.normcase(os.path.normpath(last_root))
        if last_key not in seen:
            last_root = cleaned[0] if cleaned else ""
    elif cleaned:
        last_root = cleaned[0]

    old_names = settings.get("recent_project_names")
    pruned_names = (
        {k: v for k, v in old_names.items() if k in seen}
        if isinstance(old_names, dict)
        else {}
    )
    save_user_settings(
        {
            "recent_projects": cleaned,
            "last_project_root": last_root,
            "recent_project_names": pruned_names,
        }
    )
    return cleaned


def remove_recent_project(root_dir: str) -> List[str]:
    """Remove a VFX project root directory from user_settings.json recent_projects."""
    if not root_dir:
        return get_recorded_recent_projects()
    if is_network_path(root_dir):
        norm_target = os.path.normcase(os.path.normpath(root_dir))
    else:
        norm_target = os.path.normcase(
            ProjectRepository.resolve_vfx_root(root_dir) if os.path.isdir(root_dir) else os.path.normpath(root_dir)
        )
    remaining = [r for r in get_recorded_recent_projects() if os.path.normcase(r) != norm_target]
    return set_recent_projects(remaining)


def load_excel_into_project(
    project: Project,
    repo: ProjectRepository,
    file_path: str,
) -> Tuple[bool, str, int, int]:
    """
    Merge shots from an Excel (.xlsx) file into `project` and persist `project.json`.
    Returns (ok, message, updated_count, added_count).
    """
    if not project:
        return False, "No active project.", 0, 0
    if not file_path or not os.path.isfile(file_path):
        return False, f"Excel file not found:\n{file_path}", 0, 0
    from core.io.excel import merge_shots_from_excel
    from core.io.google_sheets import format_iso_timestamp

    total, updated, added = merge_shots_from_excel(project, file_path)
    if total == 0:
        return False, f"No shots found in Excel file:\n{os.path.basename(file_path)}", 0, 0
    now_ts = format_iso_timestamp()
    project.last_modified = now_ts
    repo.save(project)
    return (
        True,
        f"Loaded {os.path.basename(file_path)}: {updated} updated, {added} added ({len(project.all_shots())} total)",
        updated,
        added,
    )


def toggle_always_on_top(window: QWidget, checked: bool) -> None:
    """Toggle Qt.WindowStaysOnTopHint on any QMainWindow/QDialog."""
    flags = window.windowFlags()
    if checked:
        window.setWindowFlags(flags | Qt.WindowStaysOnTopHint)
    else:
        window.setWindowFlags(flags & ~Qt.WindowStaysOnTopHint)
    window.show()


def build_shot_dcc_context(
    project: Optional[Project],
    repo: Optional[ProjectRepository],
    shot_obj: Optional[Shot],
    seq: str,
    shot_code: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build normalized shot context dict for DCC scene creation/launch, respecting per-shot overrides."""
    shot_id = shot_obj.shot_id if shot_obj else format_shot_id(seq, shot_code)
    sf = shot_obj.start_frame if shot_obj else 1001
    ef = shot_obj.end_frame if shot_obj else 1065
    fps = (
        project.effective_shot_fps(shot_obj)
        if project
        else (shot_obj.fps if (shot_obj and shot_obj.fps > 0) else 24.0)
    )
    w, h = project.resolution if project else (1920.0, 1080.0)
    if shot_obj and shot_obj.resolution:
        w, h = shot_obj.resolution
    w_int, h_int = int(round(float(w))), int(round(float(h)))

    all_media = repo.scan_all_shot_media(project, shot_id) if (project and repo) else []
    _review_vars = {"slated", "qc", "delivery"}
    plates = [
        m.to_dict() if hasattr(m, "to_dict") else dict(m)
        for m in all_media
        if m.get("category") == "media"
        and m.get("identifier", "").lower() != "comp"
        and (m.get("variation") or m.get("aov") or "").strip().lower() not in _review_vars
    ]
    ctx: Dict[str, Any] = {
        "project_name": project.name if project else "",
        "vfx_root": project.vfx_root if project else "",
        "seq": seq,
        "shot": shot_code,
        "start_frame": sf,
        "end_frame": ef,
        "fps": fps,
        "width": w_int,
        "height": h_int,
        "plates": plates,
        "ocio_config": project.effective_ocio_config if project else get_ocio_config(),
    }
    if extra:
        ctx.update(extra)
    return ctx


def create_dcc_scene(
    plugin,
    project: Project,
    repo: ProjectRepository,
    shot_obj: Shot,
    task_name: str,
    version: str = "",
    comment: str = "",
    bootstrap: bool = True,
) -> Tuple[bool, str, str]:
    """
    Creates a new DCC scene under <vfx_root>/<SEQ>/<SHOT>/scenes/<task>/,
    writes its .meta.json sidecar, and preserves existing shot metadata.
    Returns (ok, message, target_filepath).
    """
    if not project or not repo or not shot_obj:
        return False, "Select a project and shot first.", ""
    if not plugin:
        return False, "No DCC plugin selected.", ""

    raw_task = sanitize_task_name(task_name) or sanitize_task_name(plugin.default_task) or "comp"
    ok_task, task_msg, task_dir = repo.create_shot_task(project, shot_obj.shot_id, raw_task)
    if not ok_task:
        return False, task_msg, ""

    final_task = os.path.basename(task_dir) or raw_task
    raw_ver = (version or "").strip()
    if not raw_ver:
        raw_ver = repo.get_next_scene_version(project, shot_obj.shot_id, final_task)
    m_v = re.search(r"(\d+)", raw_ver)
    norm_ver = f"v{max(1, int(m_v.group(1))):04d}" if m_v else "v0001"

    target_path = repo.build_scene_filepath(
        project,
        shot_obj.shot_id,
        final_task,
        norm_ver,
        plugin.primary_extension,
        task_label=final_task.lower(),
    )
    if os.path.exists(target_path):
        return False, f"Scene already exists:\n{target_path}", ""

    seq, shot_code = split_shot_id(shot_obj.shot_id)
    ctx = build_shot_dcc_context(
        project,
        repo,
        shot_obj,
        seq,
        shot_code,
        extra={
            "department": final_task,
            "task": final_task,
            "version": norm_ver,
        },
    )
    ok, msg = plugin.create_scene(target_path, shot_context=ctx, bootstrap=bootstrap)
    if not ok:
        return False, msg, ""

    settings = load_user_settings()
    repo.write_scene_metadata(
        target_path,
        comment=(comment or "").strip() or f"Created {plugin.display_name} scene",
        artist=settings.get("artist_name", ""),
    )
    return True, msg, target_path


def launch_dcc_scene_path(
    plugin,
    project: Optional[Project],
    repo: Optional[ProjectRepository],
    shot_obj: Optional[Shot],
    scene_filepath: str,
    task_name: str = "",
    version: str = "",
) -> Tuple[bool, str]:
    """Launch a scene file path in the specified DCC plugin (or OS default if plugin is None)."""
    if not scene_filepath or not os.path.isfile(scene_filepath):
        return False, f"Scene file does not exist:\n{scene_filepath}"
    if not plugin:
        open_path_in_os(scene_filepath)
        return True, f"Opened {os.path.basename(scene_filepath)}"
    seq, shot_code = split_shot_id(shot_obj.shot_id) if shot_obj else ("", "")
    ctx = build_shot_dcc_context(
        project,
        repo,
        shot_obj,
        seq,
        shot_code,
        extra={"version": version, "department": task_name, "task": task_name},
    )
    return plugin.launch_scene(scene_filepath, shot_context=ctx)


def launch_dcc_scene(
    dcc_registry: "DCCRegistry",
    project: Optional[Project],
    repo: Optional[ProjectRepository],
    shot_obj: Optional[Shot],
    scene_dict: Dict[str, Any],
) -> Tuple[bool, str]:
    """Launch a scanned scene record in its registered DCC plugin (or OS default)."""
    plugin = dcc_registry.get_plugin(scene_dict["dcc_id"]) or dcc_registry.get_plugin_for_extension(scene_dict["ext"])
    if not plugin:
        open_path_in_os(scene_dict["filepath"])
        return True, f"Opened {scene_dict['filename']}"
    task_name = scene_dict.get("task") or scene_dict.get("department", "")
    ctx = build_shot_dcc_context(
        project,
        repo,
        shot_obj,
        scene_dict["seq"],
        scene_dict["shot"],
        extra={"version": scene_dict["version"], "department": task_name, "task": task_name},
    )
    return plugin.launch_scene(scene_dict["filepath"], shot_context=ctx)


def version_up_dcc_scene(
    dcc_registry: "DCCRegistry",
    project: Project,
    repo: ProjectRepository,
    shot_obj: Optional[Shot],
    scene_dict: Dict[str, Any],
) -> Tuple[bool, str, str]:
    """Increment scene version (+v####) and write metadata sidecar. Returns (ok, msg, new_path)."""
    task_name = scene_dict.get("task") or scene_dict["department"]
    next_ver = repo.get_next_scene_version(project, scene_dict["shot_id"], task_name)
    new_path = repo.build_scene_filepath(
        project,
        scene_dict["shot_id"],
        task_name,
        next_ver,
        scene_dict["ext"],
        task_label=task_name.lower(),
    )
    plugin = dcc_registry.get_plugin(scene_dict["dcc_id"]) or dcc_registry.get_plugin_for_extension(scene_dict["ext"])
    ctx = build_shot_dcc_context(
        project,
        repo,
        shot_obj,
        scene_dict["seq"],
        scene_dict["shot"],
        extra={"version": next_ver, "department": task_name, "task": task_name},
    )

    if plugin:
        ok, msg = plugin.version_up_scene(scene_dict["filepath"], new_path, shot_context=ctx)
    else:
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        shutil.copy2(scene_dict["filepath"], new_path)
        ok, msg = True, f"Copied to {os.path.basename(new_path)}"

    if ok:
        settings = load_user_settings()
        repo.write_scene_metadata(
            new_path,
            comment=f"Versioned up from {scene_dict['version']}",
            artist=settings.get("artist_name", ""),
        )
    return ok, msg, new_path


def build_qt_clip_info(
    project: Project,
    slate_tool,
    shot_id: str,
    media_record: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Convert a scanned shot media dict into a BatchQTExportDialog clip_info dict."""
    if not slate_tool or not project:
        return None
    sh_obj = project.get_shot(shot_id)
    sf = sh_obj.start_frame if sh_obj else 1001
    ef = sh_obj.end_frame if sh_obj else 1065
    eff_fps = project.effective_shot_fps(sh_obj)
    shot_info = {"startFrame": sf, "endFrame": ef, "fps": eff_fps}

    src_path = (
        (media_record.get("folder_path") or media_record.get("version_dir"))
        if media_record.get("is_sequence")
        else media_record.get("first_file_path", "")
    )
    if not src_path or not os.path.exists(src_path):
        src_path = media_record.get("first_file_path", "")
    if not src_path or not os.path.exists(src_path):
        return None

    info = slate_tool.inspect_clip_source(
        source_path=src_path,
        shot_id=shot_id,
        identifier=media_record.get("identifier", "comp"),
        version=media_record.get("version", "v0001"),
        shot_info=shot_info,
    )
    if info:
        info["category"] = media_record.get("category", "media")
        info["source_version"] = media_record.get("version", info.get("stem_version", "v0001"))
        info["source_variation"] = media_record.get("variation") or media_record.get("aov", "")
        if media_record.get("client_version"):
            info["client_version"] = media_record.get("client_version")
        if media_record.get("notes"):
            info["notes"] = media_record.get("notes")
    return info


def collect_latest_shot_media(
    project: Project,
    repo: ProjectRepository,
    shots: List[Shot],
) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[str]]:
    """For each shot, pick the latest comp (or latest playable media). Returns (found_pairs, missing_shot_ids)."""
    found: List[Tuple[str, Dict[str, Any]]] = []
    missing: List[str] = []
    for s_rec in shots:
        all_media = repo.scan_all_shot_media(project, s_rec.shot_id)
        playable = [m for m in all_media if m.get("is_playable")]
        if not playable:
            missing.append(s_rec.shot_id)
            continue
        primaries = [m for m in playable if not (m.get("variation") or m.get("aov"))]
        pool = primaries or playable
        comp_versions = [m for m in pool if m.get("identifier", "").lower() == "comp"]
        chosen = comp_versions[0] if comp_versions else pool[0]
        found.append((s_rec.shot_id, chosen))
    return found, missing


def open_send_to_client_dialog(
    parent: QWidget,
    project: Optional[Project],
    slate_tool,
    clips: List[Dict[str, Any]],
    initial_mode: str = "qt_review",
    repo: Optional[ProjectRepository] = None,
    on_completed: Optional[Callable[[List[str]], None]] = None,
) -> Any:
    """Open the unified Media Converter (MediaConverterDialog / BatchQTExportDialog) non-modally."""
    from config import DEFAULT_EXPORT_FOLDER
    from ui.dialogs.media_converter_dialog import MediaConverterDialog

    proj_root = project.vfx_root if project else ""
    exp_folder = project.export_folder if project else DEFAULT_EXPORT_FOLDER
    dlg = MediaConverterDialog(
        parent,
        slate_tool,
        clips,
        project_root=proj_root,
        initial_mode=initial_mode,
        export_folder=exp_folder,
        project=project,
        repo=repo,
    )
    if on_completed is not None:
        dlg.conversion_completed.connect(on_completed)
    dlg.setWindowModality(Qt.NonModal)
    dlg.setAttribute(Qt.WA_DeleteOnClose, True)
    if parent is not None:
        open_dialogs = getattr(parent, "_open_tool_dialogs", None)
        if open_dialogs is None:
            open_dialogs = []
            setattr(parent, "_open_tool_dialogs", open_dialogs)
        open_dialogs.append(dlg)
        dlg.destroyed.connect(lambda _=None, d=dlg: open_dialogs.remove(d) if d in open_dialogs else None)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    return dlg


open_media_converter_dialog = open_send_to_client_dialog


def save_project_session(
    project: Project,
    repo: ProjectRepository,
    write_excel: bool = True,
    timestamp: Optional[str] = None,
) -> str:
    """Persist project.json and optionally <Project>_ShotList.xlsx. Returns ISO timestamp."""
    from core.io.google_sheets import format_iso_timestamp

    now_ts = timestamp or format_iso_timestamp()
    project.last_modified = now_ts
    repo.save(project)
    if write_excel:
        from core.io.excel import save_shots_to_excel

        save_shots_to_excel(
            project.default_excel_path,
            project.all_shots(),
            thumb_dir=project.thumbnails_dir,
            project_name=project.name,
            last_modified=now_ts,
            custom_field_names=project.shot_custom_fields,
            status_colors=project.get_status_property().color_map(),
            default_fps=project.fps,
        )
    return now_ts


class _CloudSyncWorker(QThread):
    """Background worker for Google Sheet HTTP calls so the Qt UI stays responsive."""

    progress = Signal(str)

    def __init__(self, fn: Callable[[Callable[[str], None]], Any]):
        super().__init__()
        self._fn = fn
        self.result: Any = None
        self.error: Optional[Exception] = None

    def run(self) -> None:
        try:
            self.result = self._fn(self.progress.emit)
        except Exception as exc:
            self.error = exc


def _run_cloud_task_with_progress(
    parent: Optional[QWidget],
    title: str,
    initial_text: str,
    fn: Callable[[Callable[[str], None]], Any],
) -> Any:
    """Execute a blocking cloud sync callable on a worker thread with a modal progress dialog."""
    dlg = QProgressDialog(initial_text, None, 0, 0, parent)
    dlg.setWindowTitle(title)
    dlg.setWindowModality(Qt.WindowModal)
    dlg.setWindowFlags(dlg.windowFlags() & ~Qt.WindowCloseButtonHint)
    dlg.setMinimumDuration(0)
    dlg.setCancelButton(None)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    dlg.setMinimumWidth(360)
    try:
        from ui.theme import get_active_stylesheet
        dlg.setStyleSheet(get_active_stylesheet())
    except Exception:
        pass
    dlg.show()

    worker = _CloudSyncWorker(fn)
    loop = QEventLoop()
    worker.progress.connect(dlg.setLabelText, Qt.QueuedConnection)
    worker.finished.connect(loop.quit, Qt.QueuedConnection)
    try:
        worker.start()
        if not worker.isFinished():
            loop.exec_()
    finally:
        worker.wait()
        dlg.close()
        dlg.deleteLater()

    if worker.error is not None:
        raise worker.error
    return worker.result


def sync_google_sheet_interactive(
    parent: QWidget,
    project: Project,
    repo: ProjectRepository,
    on_pulled: Optional[Callable[[], None]] = None,
    include_thumbnails: bool = False,
) -> Tuple[bool, str]:
    """Run two-way timestamp-aware Google Sheet sync with user prompts."""
    url = project.google_sheet_url
    if not url:
        return False, "NO_URL"

    from core.io.excel import save_shots_to_excel
    from core.io.google_sheets import (
        PRESERVE_THUMBS_SCRIPT_VERSION,
        GoogleSheetSyncClient,
        build_column_schema,
        compare_timestamps,
        format_iso_timestamp,
        smart_merge,
    )

    client = GoogleSheetSyncClient(url)
    ok, msg, remote_meta = _run_cloud_task_with_progress(
        parent,
        "Google Sheet Sync",
        "Checking Google Sheet status...",
        lambda _prog: client.get_remote_meta(),
    )
    if not ok:
        QMessageBox.warning(parent, "Cloud Connection Error", msg)
        return False, msg

    remote_ts = remote_meta.get("last_modified", "")
    remote_script_version = int(remote_meta.get("script_version") or 1)
    local_ts = project.last_modified or format_iso_timestamp()
    comp = compare_timestamps(local_ts, remote_ts)

    if comp == "IN_SYNC" and remote_ts:
        if include_thumbnails:
            prompt_msg = (
                f"Local and Google Sheet are in sync ({local_ts}).\n\n"
                "Force Push local shot data and thumbnails anyway?"
            )
        else:
            prompt_msg = (
                f"Local and Google Sheet are in sync ({local_ts}).\n\n"
                "Force Push local shot data anyway?\n"
                "(Existing thumbnails on the Google Sheet will be preserved.)"
            )
        reply = QMessageBox.question(
            parent,
            "Already In Sync",
            prompt_msg,
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return True, "Cancelled"
        comp = "LOCAL_NEWER"

    if comp == "LOCAL_NEWER" or not remote_ts:
        if not include_thumbnails and remote_ts and remote_script_version < PRESERVE_THUMBS_SCRIPT_VERSION:
            warn_box = QMessageBox(parent)
            warn_box.setIcon(QMessageBox.Warning)
            warn_box.setWindowTitle("Apps Script Update Recommended")
            warn_box.setText(
                f"Your Google Sheet is using Apps Script v{remote_script_version} "
                f"(v{PRESERVE_THUMBS_SCRIPT_VERSION} is required to preserve existing thumbnails during a Data-Only push)."
            )
            warn_box.setInformativeText(
                "Pushing Data Only now will clear existing thumbnails on the sheet until you update the Apps Script "
                "in Project Settings > Cloud Sync (Deploy > Manage deployments > Edit > New version) "
                "or sync with Data & Thumbnails."
            )
            btn_with_thumbs = warn_box.addButton("Push Data & Thumbnails", QMessageBox.AcceptRole)
            warn_box.addButton("Push Data Only Anyway", QMessageBox.DestructiveRole)
            btn_cancel = warn_box.addButton(QMessageBox.Cancel)
            warn_box.setDefaultButton(btn_with_thumbs)
            warn_box.exec_()
            clicked = warn_box.clickedButton()
            if clicked == btn_cancel or clicked is None:
                return True, "Cancelled"
            if clicked == btn_with_thumbs:
                include_thumbnails = True

        now_ts = format_iso_timestamp()
        shots_snapshot = list(project.all_shots())
        custom_fields_snapshot = list(project.shot_custom_fields)
        column_schema_snapshot = build_column_schema(
            project.shot_properties,
            project.list_artists(),
            shots_snapshot,
        )
        initial_push_msg = (
            f"Pushing {len(shots_snapshot)} shots & thumbnails to Google Sheet..."
            if include_thumbnails
            else f"Pushing {len(shots_snapshot)} shots to Google Sheet (data only)..."
        )
        push_ok, push_msg, payload = _run_cloud_task_with_progress(
            parent,
            "Google Sheet Sync",
            initial_push_msg,
            lambda prog: client.push_shots(
                project_name=project.name,
                shots=shots_snapshot,
                last_modified=now_ts,
                thumb_dir=project.thumbnails_dir,
                custom_field_names=custom_fields_snapshot,
                column_schema=column_schema_snapshot,
                remote_script_version=remote_script_version,
                on_progress=prog,
                default_fps=project.fps,
                include_thumbnails=include_thumbnails,
            ),
        )
        if push_ok:
            project.last_modified = now_ts
            project.last_sync_time = now_ts
            save_project_session(project, repo, write_excel=True, timestamp=now_ts)
            drive_err = payload.get("drive_error") if isinstance(payload, dict) else None
            if drive_err:
                QMessageBox.warning(parent, "Drive Permission Needed", f"Shots synced, but Drive reported:\n{drive_err}")
            else:
                QMessageBox.information(parent, "Cloud Push Complete", push_msg)
            return True, push_msg
        QMessageBox.warning(parent, "Cloud Push Failed", push_msg)
        return False, push_msg

    if comp == "REMOTE_NEWER":
        pull_ok, pull_msg, r_shots, r_meta = _run_cloud_task_with_progress(
            parent,
            "Google Sheet Sync",
            "Pulling updates from Google Sheet...",
            lambda _prog: client.pull_all_shots(),
        )
        if pull_ok:
            merged = smart_merge(
                project.all_shots(),
                r_shots,
                custom_field_names=project.shot_custom_fields,
                default_fps=project.fps,
            )
            project.replace_shots(merged)
            r_ts = r_meta.get("last_modified") or format_iso_timestamp()
            project.last_modified = r_ts
            project.last_sync_time = r_ts
            repo.save(project)
            save_shots_to_excel(
                project.default_excel_path,
                merged,
                thumb_dir=project.thumbnails_dir,
                project_name=project.name,
                last_modified=r_ts,
                custom_field_names=project.shot_custom_fields,
                status_colors=project.get_status_property().color_map(),
                default_fps=project.fps,
            )
            if on_pulled:
                on_pulled()
            QMessageBox.information(parent, "Cloud Pull Complete", f"Merged updates from Google Sheet ({r_ts}).")
            return True, pull_msg
        QMessageBox.warning(parent, "Cloud Pull Failed", pull_msg)
        return False, pull_msg

    return True, "OK"


def _get_media_attr(item: Any, key: str, default: Any = "") -> Any:
    if hasattr(item, "get"):
        return item.get(key, default)
    return getattr(item, key, default)


def collect_media_clipboard_paths(media_items: List[Any], copy_folders: bool = False) -> List[str]:
    """Resolve existing absolute file or version-folder paths for selected media items."""
    paths: List[str] = []
    seen = set()

    def _add_path(raw_path: str) -> None:
        if not raw_path:
            return
        abs_path = os.path.abspath(raw_path)
        key = os.path.normcase(abs_path)
        if key not in seen:
            seen.add(key)
            paths.append(abs_path)

    for item in media_items or []:
        folder_path = _get_media_attr(item, "folder_path", "")
        version_dir = _get_media_attr(item, "version_dir", "")
        if copy_folders:
            target_folder = version_dir or folder_path
            if target_folder and os.path.isdir(target_folder):
                _add_path(target_folder)
            continue

        folder = folder_path or version_dir
        if _get_media_attr(item, "is_sequence", False):
            display_file = _get_media_attr(item, "display_file", "")
            matched_frames: List[str] = []
            m = re.match(r"^(.*?)(#+)(\.[^.]+)$", display_file) or re.match(r"^(.*?)(#+)(.*)$", display_file)
            if m and folder and os.path.isdir(folder):
                prefix, hashes, suffix = m.groups()
                flags = re.IGNORECASE if sys.platform == "win32" else 0
                pattern = re.compile(
                    f"^{re.escape(prefix)}\\d{{{len(hashes)}}}{re.escape(suffix)}$",
                    flags=flags,
                )
                try:
                    with os.scandir(folder) as it:
                        matched_entries = [
                            entry
                            for entry in it
                            if entry.is_file() and pattern.match(entry.name)
                        ]
                    matched_entries.sort(key=lambda e: e.name.lower())
                    for entry in matched_entries:
                        _add_path(entry.path)
                        matched_frames.append(entry.path)
                except OSError:
                    pass

            if not matched_frames:
                first_file = _get_media_attr(item, "first_file_path", "")
                if first_file and os.path.isfile(first_file):
                    _add_path(first_file)
                elif folder and os.path.isdir(folder):
                    _add_path(folder)
        else:
            first_file = _get_media_attr(item, "first_file_path", "")
            if first_file and os.path.isfile(first_file):
                _add_path(first_file)
            elif folder and os.path.isdir(folder):
                _add_path(folder)

    return paths


def copy_paths_to_clipboard(paths: List[str]) -> Tuple[bool, str]:
    """Copy existing local file/folder paths to the OS clipboard as file URLs."""
    existing: List[str] = []
    seen = set()
    for p in paths or []:
        if not p:
            continue
        abs_path = os.path.abspath(p)
        if not os.path.exists(abs_path):
            continue
        key = os.path.normcase(abs_path)
        if key not in seen:
            seen.add(key)
            existing.append(abs_path)

    if not existing:
        return False, "No existing media files or folders found to copy."

    clipboard = QApplication.clipboard()
    if clipboard is None:
        return False, "System clipboard is unavailable."

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(p) for p in existing])
    if sys.platform == "win32":
        mime.setData(
            'application/x-qt-windows-mime;value="Preferred DropEffect"',
            QByteArray(struct.pack("<I", 1)),
        )
    clipboard.setMimeData(mime)
    return True, f"Copied {len(existing)} path(s) to clipboard."

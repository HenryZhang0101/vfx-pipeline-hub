"""ComfyUI PromptServer aiohttp REST routes for live shot context, cascading dropdowns, and workflow sync."""

import json
import os
import threading
from typing import Any, Dict, List, Optional

from config import APP_VERSION, DEFAULT_AI_IDENTIFIER, load_user_settings, open_path_in_os
from core.storage import ProjectRepository, sanitize_task_name
from core.timecode import format_shot_id, split_shot_id
from dccs.comfyui.context import (
    build_asset_output_spec,
    build_media_output_spec,
    get_active_context,
    get_shot_specs,
    list_project_roots,
    list_project_shots,
    list_shot_identifiers,
    list_shot_versions,
    list_version_files,
    resolve_context_from_workflow_path,
    resolve_media_item,
    set_active_context,
)
from dccs.comfyui.workflow_template import update_workflow_version

_ROUTES_REGISTERED = False
_PENDING_LOCK = threading.Lock()
_PENDING_WORKFLOW: Optional[Dict[str, Any]] = None


def _read_workflow_file(workflow_path: str) -> Optional[Dict[str, Any]]:
    if not workflow_path or not os.path.isfile(workflow_path):
        return None
    try:
        with open(workflow_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _set_pending_workflow(payload: Optional[Dict[str, Any]]) -> None:
    global _PENDING_WORKFLOW
    with _PENDING_LOCK:
        _PENDING_WORKFLOW = payload


def _pop_pending_workflow() -> Optional[Dict[str, Any]]:
    global _PENDING_WORKFLOW
    with _PENDING_LOCK:
        payload = _PENDING_WORKFLOW
        _PENDING_WORKFLOW = None
        return payload


def prime_startup_workflow() -> None:
    """If ComfyUI was launched with VFX_COMFY_WORKFLOW env var, queue it for auto-load on first browser connect."""
    env_wf = (os.environ.get("VFX_COMFY_WORKFLOW") or "").strip()
    if not env_wf or not os.path.isfile(env_wf):
        return
    wf_data = _read_workflow_file(env_wf)
    if wf_data is None:
        return
    ctx = set_active_context(workflow_path=env_wf, source="workflow")
    _set_pending_workflow({
        "workflow_path": os.path.normpath(env_wf),
        "filename": os.path.basename(env_wf),
        "workflow": wf_data,
        "context": ctx.to_dict(),
    })


def _connected_client_count(prompt_server: Any) -> int:
    try:
        sockets = getattr(prompt_server, "sockets", None)
        return len(sockets) if sockets is not None else 0
    except Exception:
        return 0


def _stamp_workflow_extra(
    workflow: Dict[str, Any],
    vfx_root: str,
    shot_id: str,
    task: str,
    version: str,
    workflow_path: str,
    project_name: str = "",
) -> Dict[str, Any]:
    seq, shot = split_shot_id(shot_id) if shot_id else ("", "")
    extra = workflow.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        workflow["extra"] = extra
    extra["vfx_pipeline"] = {
        "project_root": os.path.normpath(vfx_root) if vfx_root else "",
        "project_name": project_name,
        "seq": seq,
        "shot": shot,
        "shot_id": format_shot_id(seq, shot) if (seq and shot) else shot_id,
        "task": task,
        "version": version,
        "workflow_path": os.path.normpath(workflow_path) if workflow_path else "",
    }
    return workflow


def register_routes() -> bool:
    """Register `/vfx_pipeline/*` REST endpoints onto ComfyUI's PromptServer (idempotent)."""
    global _ROUTES_REGISTERED
    if _ROUTES_REGISTERED:
        return True

    try:
        from aiohttp import web  # type: ignore
        from server import PromptServer  # type: ignore
    except Exception as exc:
        print(f"[VFX Pipeline ComfyUI] Skipping route registration (PromptServer unavailable): {exc}")
        return False

    ps = getattr(PromptServer, "instance", None)
    if ps is None or not hasattr(ps, "routes"):
        return False

    routes = ps.routes

    @routes.get("/vfx_pipeline/ping")
    async def vfx_ping(_request):
        ctx = get_active_context()
        return web.json_response({
            "ok": True,
            "app_version": APP_VERSION,
            "clients": _connected_client_count(ps),
            "context": ctx.to_dict(),
        })

    @routes.get("/vfx_pipeline/context")
    async def vfx_get_context(_request):
        ctx = get_active_context()
        projects = list_project_roots(ctx.vfx_root)
        active_root = ctx.vfx_root or (projects[0] if projects else "")
        shots = list_project_shots(active_root) if active_root else []
        shot_specs = get_shot_specs(active_root, ctx.shot_id) if (active_root and ctx.shot_id) else {}
        return web.json_response({
            "ok": True,
            "context": ctx.to_dict(),
            "projects": projects,
            "shots": shots,
            "shot_specs": shot_specs,
        })

    @routes.post("/vfx_pipeline/set_context")
    async def vfx_set_context(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        ctx = set_active_context(
            vfx_root=str(body.get("project_root") or body.get("vfx_root") or ""),
            shot_id=str(body.get("shot_id") or ""),
            task=str(body.get("task") or ""),
            workflow_version=str(body.get("version") or body.get("workflow_version") or ""),
            workflow_path=str(body.get("workflow_path") or ""),
            source="session",
        )
        return web.json_response({"ok": True, "context": ctx.to_dict()})

    @routes.get("/vfx_pipeline/media_options")
    async def vfx_media_options(request):
        q = request.rel_url.query
        ctx = get_active_context()
        req_proj = (q.get("project_root") or "").strip()
        req_shot = (q.get("shot_id") or "").strip()
        req_cat = (q.get("category") or "media").strip().lower()
        req_ident = (q.get("identifier") or "").strip()
        req_ver = (q.get("version") or "latest").strip()

        projects = list_project_roots(req_proj or ctx.vfx_root)
        active_proj = req_proj if (req_proj and os.path.isdir(req_proj)) else (ctx.vfx_root or (projects[0] if projects else ""))
        shots = list_project_shots(active_proj) if active_proj else []
        active_shot = req_shot if req_shot in shots else (ctx.shot_id if ctx.shot_id in shots else (shots[0] if shots else req_shot))

        identifiers = list_shot_identifiers(active_proj, active_shot, category=req_cat) if (active_proj and active_shot) else []
        if not identifiers:
            identifiers = ["plate"] if req_cat == "media" else ["ai_asset"]
        active_ident = req_ident if req_ident in identifiers else identifiers[0]

        versions = list_shot_versions(active_proj, active_shot, category=req_cat, identifier=active_ident, include_latest=True)
        active_ver = req_ver if req_ver in versions else "latest"

        files = (
            list_version_files(active_proj, active_shot, category=req_cat, identifier=active_ident, version=active_ver)
            if req_cat == "assets"
            else []
        )

        item = resolve_media_item(active_proj, active_shot, category=req_cat, identifier=active_ident, version=active_ver)
        resolved_info: Dict[str, Any] = {}
        if item:
            resolved_info = {
                "version": item.version,
                "display_file": item.display_file,
                "range_display": item.range_display,
                "folder_path": item.folder_path or item.version_dir,
                "first_file_path": item.first_file_path,
                "ext": item.ext,
                "is_sequence": item.is_sequence,
                "start_frame": item.start_frame,
                "end_frame": item.end_frame,
            }

        shot_specs = get_shot_specs(active_proj, active_shot) if (active_proj and active_shot) else {}
        return web.json_response({
            "ok": True,
            "projects": projects or [""],
            "shots": shots or [""],
            "identifiers": identifiers,
            "versions": versions,
            "files": files,
            "active": {
                "project_root": active_proj,
                "shot_id": active_shot,
                "identifier": active_ident,
                "version": active_ver,
            },
            "resolved_info": resolved_info,
            "shot_specs": shot_specs,
        })

    @routes.post("/vfx_pipeline/resolve_save_path")
    async def vfx_resolve_save_path(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        ctx = get_active_context()
        vfx_root = str(body.get("project_root") or ctx.vfx_root or "").strip()
        shot_id = str(body.get("shot_id") or ctx.shot_id or "").strip()
        category = str(body.get("category") or "media").strip().lower()
        identifier = str(body.get("identifier") or (DEFAULT_AI_IDENTIFIER if category == "media" else "ai_asset"))
        version_mode = str(body.get("version_mode") or "Auto Next")
        try:
            manual_version = int(body.get("manual_version") or 1)
        except (TypeError, ValueError):
            manual_version = 1

        if category == "assets":
            ext = str(body.get("ext") or "glb")
            spec = build_asset_output_spec(
                vfx_root=vfx_root,
                shot_id=shot_id,
                identifier=identifier,
                version_mode=version_mode,
                manual_version=manual_version,
                workflow_version=ctx.workflow_version,
                ext=ext,
            )
        else:
            file_format = str(body.get("file_format") or "PNG (8-bit)")
            single_naming = str(body.get("single_frame_naming") or "Frame Numbered")
            try:
                sf = int(body.get("start_frame") or 1001)
            except (TypeError, ValueError):
                sf = 1001
            spec = build_media_output_spec(
                vfx_root=vfx_root,
                shot_id=shot_id,
                identifier=identifier,
                version_mode=version_mode,
                manual_version=manual_version,
                workflow_version=ctx.workflow_version,
                file_format=file_format,
                single_frame_naming=single_naming,
                start_frame=sf,
            )

        if not spec:
            return web.json_response({"ok": False, "error": "Select a valid Project and Shot ID."})
        return web.json_response({
            "ok": True,
            "resolved_version": spec.get("resolved_version", ""),
            "out_dir": spec.get("out_dir", ""),
            "output_pattern": spec.get("output_pattern", ""),
        })

    @routes.post("/vfx_pipeline/load_workflow")
    async def vfx_load_workflow(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

        workflow_path = str(body.get("workflow_path") or "").strip()
        if not workflow_path or not os.path.isfile(workflow_path):
            return web.json_response({"ok": False, "error": f"Workflow file not found: {workflow_path}"}, status=404)

        wf_data = _read_workflow_file(workflow_path)
        if wf_data is None:
            return web.json_response({"ok": False, "error": f"Invalid workflow JSON: {workflow_path}"}, status=400)

        shot_ctx = body.get("shot_context") or {}
        ctx = set_active_context(
            vfx_root=str(shot_ctx.get("vfx_root") or ""),
            shot_id=str(shot_ctx.get("shot_id") or ""),
            task=str(shot_ctx.get("task") or shot_ctx.get("department") or ""),
            workflow_version=str(shot_ctx.get("version") or ""),
            workflow_path=workflow_path,
            source="session",
        )

        payload = {
            "workflow_path": os.path.normpath(workflow_path),
            "filename": os.path.basename(workflow_path),
            "workflow": wf_data,
            "context": ctx.to_dict(),
        }
        clients = _connected_client_count(ps)
        if clients > 0:
            _set_pending_workflow(None)
            ps.send_sync("vfx_pipeline.load_workflow", payload)
        else:
            _set_pending_workflow(payload)

        return web.json_response({
            "ok": True,
            "clients": clients,
            "context": ctx.to_dict(),
            "message": f"Loaded {os.path.basename(workflow_path)} in ComfyUI",
        })

    @routes.get("/vfx_pipeline/pending_workflow")
    async def vfx_pending_workflow(_request):
        pending = _pop_pending_workflow()
        if pending is None:
            return web.json_response({"ok": True, "has_pending": False})
        return web.json_response({"ok": True, "has_pending": True, **pending})

    @routes.post("/vfx_pipeline/save_workflow")
    async def vfx_save_workflow(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

        workflow = body.get("workflow")
        if not isinstance(workflow, dict):
            return web.json_response({"ok": False, "error": "Missing workflow graph object."}, status=400)

        ctx = get_active_context()
        target_path = str(body.get("workflow_path") or ctx.workflow_path or "").strip()
        comment = str(body.get("comment") or "").strip()

        repo = ProjectRepository()
        vfx_root = str(body.get("project_root") or ctx.vfx_root or "").strip()
        shot_id = str(body.get("shot_id") or ctx.shot_id or "").strip()
        task = sanitize_task_name(str(body.get("task") or ctx.task or DEFAULT_AI_IDENTIFIER)) or DEFAULT_AI_IDENTIFIER

        if not target_path:
            if not vfx_root or not os.path.isdir(vfx_root) or not shot_id:
                return web.json_response(
                    {"ok": False, "error": "No active Shot Workflow context. Open or create a shot workflow first."},
                    status=400,
                )
            project = repo.load(vfx_root)
            ok_task, err_task, task_dir = repo.create_shot_task(project, shot_id, task)
            if not ok_task:
                return web.json_response({"ok": False, "error": err_task}, status=400)
            final_task = os.path.basename(task_dir) or task
            next_ver = repo.get_next_scene_version(project, shot_id, final_task)
            target_path = repo.build_scene_filepath(project, shot_id, final_task, next_ver, ".json", task_label=final_task.lower())
        else:
            parsed = resolve_context_from_workflow_path(target_path)
            if parsed and parsed.is_valid_project:
                vfx_root = parsed.vfx_root
                shot_id = parsed.shot_id or shot_id
                task = parsed.task or task

        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        new_ctx = set_active_context(
            vfx_root=vfx_root,
            shot_id=shot_id,
            task=task,
            workflow_path=target_path,
            source="session",
        )
        _stamp_workflow_extra(
            workflow,
            vfx_root=new_ctx.vfx_root,
            shot_id=new_ctx.shot_id,
            task=new_ctx.task or task,
            version=new_ctx.workflow_version or "v0001",
            workflow_path=target_path,
            project_name=new_ctx.project_name,
        )

        with open(target_path, "w", encoding="utf-8") as f:
            json.dump(workflow, f, indent=2)

        artist = load_user_settings().get("artist_name", "")
        repo.update_scene_metadata(
            target_path,
            comment=comment if comment else None,
            artist=artist or None,
        )

        return web.json_response({
            "ok": True,
            "workflow_path": os.path.normpath(target_path),
            "filename": os.path.basename(target_path),
            "context": new_ctx.to_dict(),
            "message": f"Saved {os.path.basename(target_path)}",
        })

    @routes.post("/vfx_pipeline/version_up_workflow")
    async def vfx_version_up_workflow(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

        workflow = body.get("workflow")
        if not isinstance(workflow, dict):
            return web.json_response({"ok": False, "error": "Missing workflow graph object."}, status=400)

        ctx = get_active_context()
        vfx_root = str(body.get("project_root") or ctx.vfx_root or "").strip()
        shot_id = str(body.get("shot_id") or ctx.shot_id or "").strip()
        task = sanitize_task_name(str(body.get("task") or ctx.task or DEFAULT_AI_IDENTIFIER)) or DEFAULT_AI_IDENTIFIER
        comment = str(body.get("comment") or "").strip()

        if not vfx_root or not os.path.isdir(vfx_root) or not shot_id:
            return web.json_response(
                {"ok": False, "error": "No active VFX project/shot context to version up."},
                status=400,
            )

        repo = ProjectRepository()
        project = repo.load(vfx_root)
        ok_task, err_task, task_dir = repo.create_shot_task(project, shot_id, task)
        if not ok_task:
            return web.json_response({"ok": False, "error": err_task}, status=400)

        final_task = os.path.basename(task_dir) or task
        old_ver = ctx.workflow_version
        next_ver = repo.get_next_scene_version(project, shot_id, final_task)
        new_path = repo.build_scene_filepath(project, shot_id, final_task, next_ver, ".json", task_label=final_task.lower())

        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        update_workflow_version(workflow, old_ver=old_ver, new_ver=next_ver, new_filepath=new_path)
        _stamp_workflow_extra(
            workflow,
            vfx_root=project.vfx_root,
            shot_id=shot_id,
            task=final_task,
            version=next_ver,
            workflow_path=new_path,
            project_name=project.name,
        )

        with open(new_path, "w", encoding="utf-8") as f:
            json.dump(workflow, f, indent=2)

        artist = load_user_settings().get("artist_name", "")
        repo.write_scene_metadata(
            new_path,
            comment=comment or (f"Versioned up from {old_ver}" if old_ver else "Saved from ComfyUI"),
            artist=artist,
        )

        new_ctx = set_active_context(
            vfx_root=project.vfx_root,
            shot_id=shot_id,
            task=final_task,
            workflow_version=next_ver,
            workflow_path=new_path,
            source="session",
        )

        return web.json_response({
            "ok": True,
            "workflow_path": os.path.normpath(new_path),
            "filename": os.path.basename(new_path),
            "version": next_ver,
            "workflow": workflow,
            "context": new_ctx.to_dict(),
            "message": f"Versioned up to {os.path.basename(new_path)}",
        })

    @routes.get("/vfx_pipeline/list_workflows")
    async def vfx_list_workflows(request):
        q = request.rel_url.query
        ctx = get_active_context()
        req_proj = (q.get("project_root") or ctx.vfx_root or "").strip()
        req_shot = (q.get("shot_id") or ctx.shot_id or "").strip()

        projects = list_project_roots(req_proj)
        active_proj = req_proj if (req_proj and os.path.isdir(req_proj)) else (projects[0] if projects else "")
        shots = list_project_shots(active_proj) if active_proj else []
        active_shot = req_shot if req_shot in shots else (shots[0] if shots else "")

        workflows: List[Dict[str, Any]] = []
        if active_proj and active_shot:
            repo = ProjectRepository()
            project = repo.load(active_proj)
            scenes = repo.scan_shot_scenefiles(project, active_shot, task_filter="all")
            for sc in scenes:
                if sc.get("dcc_id") == "comfyui" or sc.get("ext") == ".json":
                    workflows.append({
                        "task": sc.get("task", ""),
                        "version": sc.get("version", ""),
                        "filename": sc.get("filename", ""),
                        "filepath": sc.get("filepath", ""),
                        "comment": sc.get("comment", ""),
                        "user": sc.get("user", ""),
                        "mtime_str": sc.get("mtime_str", ""),
                    })

        return web.json_response({
            "ok": True,
            "projects": projects,
            "shots": shots,
            "active_project": active_proj,
            "active_shot": active_shot,
            "workflows": workflows,
        })

    @routes.post("/vfx_pipeline/open_folder")
    async def vfx_open_folder(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            ctx = get_active_context()
            if ctx.is_valid_shot:
                repo = ProjectRepository()
                project = repo.load(ctx.vfx_root)
                raw_path = repo.get_shot_dir(project, ctx.shot_id)
            elif ctx.is_valid_project:
                raw_path = ctx.vfx_root

        if not raw_path:
            return web.json_response({"ok": False, "error": "No folder path available."}, status=400)

        target = os.path.normpath(raw_path)
        if os.path.isfile(target):
            target = os.path.dirname(target)
        while target and not os.path.isdir(target):
            parent = os.path.dirname(target)
            if not parent or parent == target:
                break
            target = parent

        if not target or not os.path.isdir(target):
            return web.json_response({"ok": False, "error": f"Folder does not exist: {raw_path}"}, status=404)

        open_path_in_os(target)
        return web.json_response({"ok": True, "opened": target})

    _ROUTES_REGISTERED = True
    return True

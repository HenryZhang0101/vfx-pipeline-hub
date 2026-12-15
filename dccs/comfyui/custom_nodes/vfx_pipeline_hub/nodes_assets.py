"""ComfyUI V3 Custom Nodes for 3D & File Asset Import & Export (VFXPipelineLoadAsset, VFXPipelineSaveAsset)."""

import hashlib
import os
from typing import Any, List, Optional

from comfy_api.latest import IO, UI, Input

from core.storage import ProjectRepository
from dccs.comfyui.asset_io import load_asset_from_shot, resolve_asset_filepath, save_asset_to_shot
from dccs.comfyui.context import (
    ASSET_IMAGE_FORMAT_OPTIONS,
    VERSION_MODES,
    get_active_context,
    list_project_roots,
    list_project_shots,
    list_shot_identifiers,
    list_shot_versions,
    list_version_files,
    resolve_media_item,
)


def _available_file3d_types() -> List[Any]:
    """Collect all File3D IO types supported by the running ComfyUI version cleanly."""
    names = (
        "File3DAny",
        "File3DGLB",
        "File3DGLTF",
        "File3DFBX",
        "File3DOBJ",
        "File3DSTL",
        "File3DUSDZ",
        "File3DPLY",
        "File3DSPLAT",
        "File3DSPZ",
        "File3DKSPLAT",
        "File3DSplatAny",
        "File3DPointCloudAny",
    )
    found: List[Any] = []
    for name in names:
        t = getattr(IO, name, None)
        if t is not None and t not in found:
            found.append(t)
    return found


def _initial_asset_defaults():
    ctx = get_active_context()
    projects = list_project_roots(ctx.vfx_root)
    active_proj = ctx.vfx_root or (projects[0] if projects else "")
    shots = list_project_shots(active_proj) if active_proj else []
    active_shot = ctx.shot_id if (ctx.shot_id and ctx.shot_id in shots) else (shots[0] if shots else "")
    identifiers = list_shot_identifiers(active_proj, active_shot, category="assets") if (active_proj and active_shot) else []
    if not identifiers:
        identifiers = ["ai_asset"]
    versions = (
        list_shot_versions(active_proj, active_shot, category="assets", identifier=identifiers[0], include_latest=True)
        if (active_proj and active_shot)
        else ["latest"]
    )
    files = (
        list_version_files(active_proj, active_shot, category="assets", identifier=identifiers[0], version="latest")
        if (active_proj and active_shot)
        else ["auto (first file)"]
    )
    return (
        projects or [""],
        shots or [""],
        identifiers,
        versions or ["latest"],
        files or ["auto (first file)"],
    )


class VFXPipelineLoadAsset(IO.ComfyNode):
    """Load 3D models (GLB/OBJ/FBX/PLY/USD), textures/maps, or files from a shot's assets/ folder."""

    @classmethod
    def define_schema(cls) -> IO.Schema:
        projects, shots, identifiers, versions, files = _initial_asset_defaults()
        return IO.Schema(
            node_id="VFXPipelineLoadAsset",
            display_name="VFX Load Asset (Shot)",
            search_aliases=["vfx load 3d", "shot asset", "load glb", "load mesh", "pipeline asset"],
            category="VFX Pipeline",
            description="Imports 3D models (GLB/GLTF/OBJ/FBX/STL/PLY/USDZ), textures/maps, or generic files from <vfx_root>/<SEQ>/<SHOT>/assets/<identifier>/<version>/.",
            inputs=[
                IO.Combo.Input("project_root", options=projects, default=projects[0], tooltip="VFX project root containing project.json."),
                IO.Combo.Input("shot_id", options=shots, default=shots[0], tooltip="Shot ID (e.g. R01_0010)."),
                IO.Combo.Input("identifier", options=identifiers, default=identifiers[0], tooltip="Asset identifier subfolder under assets/."),
                IO.Combo.Input("version", options=versions, default="latest", tooltip="Version folder (or 'latest')."),
                IO.Combo.Input("filename", options=files, default="auto (first file)", tooltip="Specific file inside the asset version folder (or auto)."),
            ],
            outputs=[
                IO.String.Output(display_name="file_path"),
                IO.String.Output(display_name="folder_path"),
                IO.File3DAny.Output(display_name="model_3d"),
                IO.Image.Output(display_name="image"),
                IO.String.Output(display_name="shot_id"),
                IO.String.Output(display_name="version"),
            ],
        )

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id") or "").strip()
        identifier = str(kwargs.get("identifier") or "").strip()
        version = str(kwargs.get("version") or "latest").strip()
        if not project_root or not os.path.isdir(project_root):
            return f"Invalid VFX project root: '{project_root}'."
        if not shot_id:
            return "Shot ID is empty."
        if not identifier:
            return "Asset identifier is empty."
        item = resolve_media_item(project_root, shot_id, category="assets", identifier=identifier, version=version)
        if item is None:
            return f"No asset found for {shot_id} / {identifier} / {version} in {project_root}."
        return True

    @classmethod
    def fingerprint_inputs(cls, **kwargs) -> str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id") or "").strip()
        identifier = str(kwargs.get("identifier") or "").strip()
        version = str(kwargs.get("version") or "latest").strip()
        filename = str(kwargs.get("filename") or "auto (first file)").strip()
        item = resolve_media_item(project_root, shot_id, category="assets", identifier=identifier, version=version)

        h = hashlib.sha256()
        h.update(f"{filename}|".encode("utf-8"))
        if item is None:
            h.update(b"missing")
            return h.hexdigest()
        fpath = resolve_asset_filepath(item, filename_selection=filename)
        h.update(f"{item.version_dir}|{item.version}|{fpath}".encode("utf-8"))
        if fpath and os.path.isfile(fpath):
            try:
                st = os.stat(fpath)
                h.update(f":{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
            except OSError:
                pass
        return h.hexdigest()

    @classmethod
    def execute(
        cls,
        project_root: str,
        shot_id: str,
        identifier: str,
        version: str,
        filename: str,
    ) -> IO.NodeOutput:
        item = resolve_media_item(project_root, shot_id, category="assets", identifier=identifier, version=version)
        if item is None:
            raise FileNotFoundError(f"No asset found for {shot_id}/{identifier}/{version} under {project_root}")

        res = load_asset_from_shot(item, filename_selection=filename)
        return IO.NodeOutput(
            res["file_path"],
            res["folder_path"],
            res["model_3d"],
            res["image"],
            res["shot_id"],
            res["version"],
        )


class VFXPipelineSaveAsset(IO.ComfyNode):
    """Export 3D models (File3D / MESH -> GLB), arbitrary file paths, or texture maps into a shot's assets/ folder."""

    @classmethod
    def define_schema(cls) -> IO.Schema:
        projects, shots, _, _, _ = _initial_asset_defaults()
        file3d_types = _available_file3d_types()
        model_input = (
            IO.MultiType.Input(
                "model_3d",
                types=file3d_types,
                optional=True,
                tooltip="3D model file (GLB/GLTF/OBJ/FBX/STL/PLY/USDZ/Splat) from an upstream 3D node.",
            )
            if file3d_types
            else IO.File3DAny.Input("model_3d", optional=True)
        )
        return IO.Schema(
            node_id="VFXPipelineSaveAsset",
            display_name="VFX Save Asset (Shot)",
            search_aliases=["vfx save 3d", "save glb", "export mesh", "save asset", "pipeline asset"],
            category="VFX Pipeline",
            description="Saves 3D files (File3D), MESH tensors (as .glb), external file paths, or texture/map images into <vfx_root>/<SEQ>/<SHOT>/assets/<identifier>/<v####>/.",
            is_output_node=True,
            inputs=[
                model_input,
                IO.Mesh.Input("mesh", optional=True, tooltip="ComfyUI MESH tensor object (serialized to .glb)."),
                IO.Image.Input("image", optional=True, tooltip="Optional texture/depth/normal map image to save into assets/."),
                IO.String.Input("shot_id_override", default="", force_input=True, optional=True, tooltip="Optional Shot ID wire (overrides the Shot dropdown when connected)."),
                IO.Combo.Input("project_root", options=projects, default=projects[0], tooltip="VFX project root containing project.json."),
                IO.Combo.Input("shot_id", options=shots, default=shots[0], tooltip="Target Shot ID (e.g. R01_0010)."),
                IO.String.Input("identifier", default="ai_asset", tooltip="Asset subfolder name under assets/ (e.g. hero_mesh, depth, texture)."),
                IO.Combo.Input("version_mode", options=list(VERSION_MODES), default="Auto Next", tooltip="Auto Next, Match Workflow, or Manual versioning."),
                IO.Int.Input("manual_version", default=1, min=1, max=9999, step=1, tooltip="Version number used when Version Mode is Manual."),
                IO.String.Input("source_file_path", default="", tooltip="Optional absolute path to any file on disk (copied into the shot's assets/ folder)."),
                IO.Combo.Input("image_format", options=list(ASSET_IMAGE_FORMAT_OPTIONS), default="PNG (8-bit)", tooltip="Format used when exporting an IMAGE texture/map asset."),
                IO.Boolean.Input("save_workflow_copy", default=True, tooltip="Save a companion .workflow.json sidecar inside the version folder."),
            ],
            hidden=[IO.Hidden.prompt, IO.Hidden.extra_pnginfo],
            outputs=[
                IO.String.Output(display_name="asset_path"),
                IO.String.Output(display_name="folder_path"),
                IO.String.Output(display_name="resolved_version"),
                IO.File3DAny.Output(display_name="model_3d"),
            ],
        )

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id_override") or kwargs.get("shot_id") or "").strip()
        if not project_root or not os.path.isdir(project_root):
            return f"Invalid VFX project root: '{project_root}'."
        if not shot_id:
            return "Target Shot ID is empty."
        return True

    @classmethod
    def execute(
        cls,
        project_root: str,
        shot_id: str,
        identifier: str,
        version_mode: str,
        manual_version: int,
        source_file_path: str,
        image_format: str,
        save_workflow_copy: bool,
        model_3d: Optional[Any] = None,
        mesh: Optional[Any] = None,
        image: Optional[Input.Image] = None,
        shot_id_override: Optional[str] = None,
    ) -> IO.NodeOutput:
        target_shot = (shot_id_override or "").strip() or shot_id
        ctx = get_active_context()
        prompt = cls.hidden.prompt if cls.hidden else None
        extra_pnginfo = cls.hidden.extra_pnginfo if cls.hidden else None

        res = save_asset_to_shot(
            vfx_root=project_root,
            shot_id=target_shot,
            identifier=identifier,
            version_mode=version_mode,
            manual_version=manual_version,
            image_format=image_format,
            model_3d=model_3d,
            mesh=mesh,
            source_file_path=source_file_path,
            image_tensor=image,
            save_workflow_copy=save_workflow_copy,
            workflow_version=ctx.workflow_version,
            prompt=prompt,
            extra_pnginfo=extra_pnginfo,
        )

        ProjectRepository().invalidate_media_cache(target_shot)

        previews: List[UI.SavedResult] = [
            UI.SavedResult(p["filename"], p.get("subfolder", ""), IO.FolderType.temp)
            for p in (res.get("previews") or [])
        ]
        ui_out = UI.SavedImages(previews) if previews else None
        return IO.NodeOutput(
            res["asset_path"],
            res["folder_path"],
            res["resolved_version"],
            res["model_3d"],
            ui=ui_out,
        )

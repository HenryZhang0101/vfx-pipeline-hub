"""ComfyUI V3 Custom Nodes for 2D Shot Media Import & Export (VFXPipelineLoadMedia, VFXPipelineSaveMedia)."""

import hashlib
import os
from typing import Any, List, Optional

from comfy_api.latest import IO, UI, Input

from config import DEFAULT_AI_IDENTIFIER, DEFAULT_START_FRAME
from core.storage import ProjectRepository
from dccs.comfyui.context import (
    MEDIA_FORMAT_OPTIONS,
    VERSION_MODES,
    get_active_context,
    list_project_roots,
    list_project_shots,
    list_shot_identifiers,
    list_shot_versions,
    resolve_media_item,
)
from dccs.comfyui.media_io import (
    COLOR_LOAD_MODES,
    COLOR_SAVE_MODES,
    FRAME_MODES,
    SINGLE_FRAME_NAMING_MODES,
    list_sequence_frames,
    load_media_item,
    save_media_to_shot,
)


def _initial_combo_defaults(category: str = "media"):
    ctx = get_active_context()
    projects = list_project_roots(ctx.vfx_root)
    active_proj = ctx.vfx_root or (projects[0] if projects else "")
    shots = list_project_shots(active_proj) if active_proj else []
    active_shot = ctx.shot_id if (ctx.shot_id and ctx.shot_id in shots) else (shots[0] if shots else "")
    identifiers = list_shot_identifiers(active_proj, active_shot, category=category) if (active_proj and active_shot) else []
    if not identifiers:
        identifiers = ["plate"] if category == "media" else ["ai_asset"]
    versions = (
        list_shot_versions(active_proj, active_shot, category=category, identifier=identifiers[0], include_latest=True)
        if (active_proj and active_shot)
        else ["latest"]
    )
    return (
        projects or [""],
        shots or [""],
        identifiers,
        versions or ["latest"],
    )


class VFXPipelineLoadMedia(IO.ComfyNode):
    """Load stills, EXR/PNG image sequences, or MOV/MP4 video directly from a VFX shot's media/ folder."""

    @classmethod
    def define_schema(cls) -> IO.Schema:
        projects, shots, identifiers, versions = _initial_combo_defaults("media")
        return IO.Schema(
            node_id="VFXPipelineLoadMedia",
            display_name="VFX Load Media (Shot)",
            search_aliases=["vfx load plate", "shot media", "read exr", "pipeline load"],
            category="VFX Pipeline",
            description="Imports stills, image sequences (EXR/PNG/JPG/TIF/DPX), or movies (MOV/MP4) directly from <vfx_root>/<SEQ>/<SHOT>/media/<identifier>/<version>/.",
            inputs=[
                IO.Combo.Input("project_root", options=projects, default=projects[0], tooltip="VFX project root containing project.json."),
                IO.Combo.Input("shot_id", options=shots, default=shots[0], tooltip="Shot ID (e.g. R01_0010)."),
                IO.Combo.Input("identifier", options=identifiers, default=identifiers[0], tooltip="Media subfolder (e.g. plate, comp, bg, ai)."),
                IO.Combo.Input("version", options=versions, default="latest", tooltip="Version folder (or 'latest' for highest v#### on disk)."),
                IO.Combo.Input("frame_mode", options=list(FRAME_MODES), default="All Frames", tooltip="Load all frames, a single frame, or a specific VFX frame range."),
                IO.Int.Input("start_frame", default=0, min=0, max=999999, step=1, tooltip="Start frame (or target frame for Single Frame). 0 = auto."),
                IO.Int.Input("end_frame", default=0, min=0, max=999999, step=1, tooltip="End frame for Frame Range mode. 0 = auto."),
                IO.Int.Input("frame_step", default=1, min=1, max=100, step=1, tooltip="Load every Nth frame."),
                IO.Int.Input("max_frames", default=0, min=0, max=10000, step=1, tooltip="Optional frame count cap (0 = unlimited)."),
                IO.Combo.Input("color_transform", options=list(COLOR_LOAD_MODES), default="Auto (Linear EXR -> sRGB)", tooltip="Auto converts linear EXR plates to sRGB [0..1] for AI models."),
                IO.Float.Input("exposure", default=0.0, min=-10.0, max=10.0, step=0.1, tooltip="Exposure offset in stops applied before color transform."),
            ],
            outputs=[
                IO.Image.Output(display_name="image"),
                IO.Mask.Output(display_name="mask"),
                IO.Video.Output(display_name="video"),
                IO.Float.Output(display_name="fps"),
                IO.Int.Output(display_name="start_frame"),
                IO.Int.Output(display_name="frame_count"),
                IO.Int.Output(display_name="width"),
                IO.Int.Output(display_name="height"),
                IO.String.Output(display_name="shot_id"),
                IO.String.Output(display_name="file_path"),
            ],
        )

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id") or "").strip()
        identifier = str(kwargs.get("identifier") or "").strip()
        version = str(kwargs.get("version") or "latest").strip()
        if not project_root or not os.path.isdir(project_root):
            return f"Invalid VFX project root: '{project_root}'. Click Refresh or select a project."
        if not shot_id:
            return "Shot ID is empty. Select a shot."
        if not identifier:
            return "Media identifier is empty (e.g. 'plate')."
        item = resolve_media_item(project_root, shot_id, category="media", identifier=identifier, version=version)
        if item is None:
            return f"No media found for {shot_id} / {identifier} / {version} in {project_root}."
        return True

    @classmethod
    def fingerprint_inputs(cls, **kwargs) -> str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id") or "").strip()
        identifier = str(kwargs.get("identifier") or "").strip()
        version = str(kwargs.get("version") or "latest").strip()
        item = resolve_media_item(project_root, shot_id, category="media", identifier=identifier, version=version)

        h = hashlib.sha256()
        for k in ("frame_mode", "start_frame", "end_frame", "frame_step", "max_frames", "color_transform", "exposure"):
            h.update(f"{k}={kwargs.get(k)};".encode("utf-8"))

        if item is None:
            h.update(b"missing")
            return h.hexdigest()

        h.update(f"{item.version_dir}|{item.version}|{item.mtime}|{item.frame_count}".encode("utf-8"))
        if item.is_sequence:
            frames = list_sequence_frames(item.folder_path or item.version_dir, expected_ext=item.ext)
            h.update(f"seq_len={len(frames)}".encode("utf-8"))
            if frames:
                for _, fp in (frames[0], frames[-1]):
                    try:
                        st = os.stat(fp)
                        h.update(f"{fp}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                    except OSError:
                        pass
        elif item.first_file_path and os.path.isfile(item.first_file_path):
            try:
                st = os.stat(item.first_file_path)
                h.update(f"{item.first_file_path}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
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
        frame_mode: str,
        start_frame: int,
        end_frame: int,
        frame_step: int,
        max_frames: int,
        color_transform: str,
        exposure: float,
    ) -> IO.NodeOutput:
        item = resolve_media_item(project_root, shot_id, category="media", identifier=identifier, version=version)
        if item is None:
            raise FileNotFoundError(f"No media found for {shot_id}/{identifier}/{version} under {project_root}")

        res = load_media_item(
            vfx_root=project_root,
            item=item,
            frame_mode=frame_mode,
            start_frame=start_frame,
            end_frame=end_frame,
            frame_step=frame_step,
            max_frames=max_frames,
            color_transform=color_transform,
            exposure=exposure,
        )
        return IO.NodeOutput(
            res["images"],
            res["mask"],
            res["video"],
            res["fps"],
            res["start_frame"],
            res["frame_count"],
            res["width"],
            res["height"],
            res["shot_id"],
            res["file_path"],
        )


class VFXPipelineSaveMedia(IO.ComfyNode):
    """Export versioned PNG/EXR sequences or MP4/ProRes movies directly into a VFX shot's media/ folder."""

    @classmethod
    def define_schema(cls) -> IO.Schema:
        projects, shots, _, _ = _initial_combo_defaults("media")
        return IO.Schema(
            node_id="VFXPipelineSaveMedia",
            display_name="VFX Save Media (Shot)",
            search_aliases=["vfx write", "save exr", "save prores", "shot export", "pipeline write"],
            category="VFX Pipeline",
            description="Saves images, image sequences (PNG 8/16-bit, EXR 16-bit half / 32-bit float ZIP1), or movies (H.264 MP4, ProRes 422 HQ / 4444 MOV) directly into <vfx_root>/<SEQ>/<SHOT>/media/<identifier>/<v####>/.",
            is_output_node=True,
            inputs=[
                IO.Image.Input("images", optional=True, tooltip="Image or frame batch tensor [B, H, W, C] to export."),
                IO.Video.Input("video", optional=True, tooltip="Optional ComfyUI VIDEO object (used if 'images' is not connected)."),
                IO.Mask.Input("mask", optional=True, tooltip="Optional alpha mask (merged as Alpha channel for PNG, EXR, and ProRes 4444)."),
                IO.String.Input("shot_id_override", default="", force_input=True, optional=True, tooltip="Optional Shot ID wire (overrides the Shot dropdown when connected)."),
                IO.Combo.Input("project_root", options=projects, default=projects[0], tooltip="VFX project root containing project.json."),
                IO.Combo.Input("shot_id", options=shots, default=shots[0], tooltip="Target Shot ID (e.g. R01_0010)."),
                IO.String.Input("identifier", default=DEFAULT_AI_IDENTIFIER, tooltip="Media subfolder name (e.g. ai, ai_cleanup, ai_roto, comp)."),
                IO.Combo.Input("version_mode", options=list(VERSION_MODES), default="Auto Next", tooltip="Auto Next: next unused v#### on disk. Match Workflow: matches open workflow version. Manual: uses Manual Version."),
                IO.Int.Input("manual_version", default=1, min=1, max=9999, step=1, tooltip="Version number used when Version Mode is Manual."),
                IO.Combo.Input("file_format", options=list(MEDIA_FORMAT_OPTIONS), default="PNG (8-bit)", tooltip="Output container/bit-depth format."),
                IO.Combo.Input("color_transform", options=list(COLOR_SAVE_MODES), default="Auto (sRGB -> Linear EXR)", tooltip="Auto converts sRGB tensors to scene-linear when exporting EXR."),
                IO.Int.Input("start_frame", default=DEFAULT_START_FRAME, min=0, max=999999, step=1, tooltip="First frame number for exported image sequences (e.g. 1001)."),
                IO.Float.Input("fps", default=24.0, min=1.0, max=240.0, step=0.01, tooltip="Frame rate for exported MP4 / ProRes MOV files."),
                IO.Combo.Input("single_frame_naming", options=list(SINGLE_FRAME_NAMING_MODES), default="Frame Numbered", tooltip="Naming when exporting a single still frame (e.g. .1001.png vs .png)."),
                IO.Boolean.Input("invert_mask", default=True, tooltip="Invert ComfyUI MASK (1=masked -> alpha 0) when packing RGBA alpha."),
                IO.Boolean.Input("update_thumbnail", default=True, tooltip="Auto-generate/update the Project Manager media thumbnail after saving."),
                IO.Boolean.Input("save_workflow_copy", default=True, tooltip="Save a companion .workflow.json sidecar inside the version folder for provenance."),
            ],
            hidden=[IO.Hidden.prompt, IO.Hidden.extra_pnginfo],
            outputs=[
                IO.String.Output(display_name="output_path"),
                IO.String.Output(display_name="resolved_version"),
            ],
        )

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool | str:
        project_root = str(kwargs.get("project_root") or "").strip()
        shot_id = str(kwargs.get("shot_id_override") or kwargs.get("shot_id") or "").strip()
        if not project_root or not os.path.isdir(project_root):
            return f"Invalid VFX project root: '{project_root}'."
        if not shot_id:
            return "Target Shot ID is empty. Select a shot or wire shot_id_override."
        return True

    @classmethod
    def execute(
        cls,
        project_root: str,
        shot_id: str,
        identifier: str,
        version_mode: str,
        manual_version: int,
        file_format: str,
        color_transform: str,
        start_frame: int,
        fps: float,
        single_frame_naming: str,
        invert_mask: bool,
        update_thumbnail: bool,
        save_workflow_copy: bool,
        images: Optional[Input.Image] = None,
        video: Optional[Input.Video] = None,
        mask: Optional[Input.Mask] = None,
        shot_id_override: Optional[str] = None,
    ) -> IO.NodeOutput:
        target_shot = (shot_id_override or "").strip() or shot_id
        ctx = get_active_context()
        prompt = cls.hidden.prompt if cls.hidden else None
        extra_pnginfo = cls.hidden.extra_pnginfo if cls.hidden else None

        res = save_media_to_shot(
            vfx_root=project_root,
            shot_id=target_shot,
            identifier=identifier,
            version_mode=version_mode,
            manual_version=manual_version,
            file_format=file_format,
            color_transform=color_transform,
            start_frame=start_frame,
            fps=fps,
            single_frame_naming=single_frame_naming,
            images_tensor=images,
            video_input=video,
            mask_tensor=mask,
            invert_mask=invert_mask,
            update_thumbnail=update_thumbnail,
            save_workflow_copy=save_workflow_copy,
            workflow_version=ctx.workflow_version,
            prompt=prompt,
            extra_pnginfo=extra_pnginfo,
        )

        # Invalidate media scan cache so subsequent loads see the new version immediately
        ProjectRepository().invalidate_media_cache(target_shot)

        previews: List[UI.SavedResult] = [
            UI.SavedResult(p["filename"], p.get("subfolder", ""), IO.FolderType.temp)
            for p in (res.get("previews") or [])
        ]
        ui_out = UI.SavedImages(previews) if previews else None
        return IO.NodeOutput(res["output_path"], res["resolved_version"], ui=ui_out)

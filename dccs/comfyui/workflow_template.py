"""Bootstrapped ComfyUI UI-format (.json) workflow generator and version-up updater."""

import os
import uuid
from typing import Any, Dict, List

from config import DEFAULT_AI_IDENTIFIER, DEFAULT_START_FRAME
from core.timecode import format_shot_id


def _pick_primary_plate(plates: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not plates:
        return {}
    for p in plates:
        if (p.get("identifier") or "").strip().lower() == "plate":
            return p
    return plates[0]


def generate_bootstrapped_workflow(
    scene_filepath: str,
    shot_context: Dict[str, Any],
    include_nodes: bool = True,
) -> Dict[str, Any]:
    """
    Generate a valid ComfyUI LiteGraph UI-format (.json) workflow for a shot.

    When `include_nodes=True`, creates:
      - Node 1: VFXPipelineLoadMedia pointing to the shot's primary plate (version='latest')
      - Node 2: VFXPipelineSaveMedia configured for `<shot>/media/ai/<v####>/` (Match Workflow)
      - Node 3: Note node summarizing shot specs & VFX Pipeline save/version instructions
    """
    seq = str(shot_context.get("seq", "R01"))
    shot = str(shot_context.get("shot", "0010"))
    shot_id = str(shot_context.get("shot_id") or format_shot_id(seq, shot))
    version = str(shot_context.get("version") or "v0001")
    task = str(shot_context.get("task") or shot_context.get("department") or DEFAULT_AI_IDENTIFIER)
    start_f = int(shot_context.get("start_frame", DEFAULT_START_FRAME))
    end_f = int(shot_context.get("end_frame", start_f + 64))
    fps = float(shot_context.get("fps", 24.0))
    width = int(shot_context.get("width", 1920))
    height = int(shot_context.get("height", 1080))
    vfx_root = os.path.normpath(str(shot_context.get("vfx_root") or shot_context.get("prism_root") or ""))
    norm_scene = os.path.normpath(scene_filepath) if scene_filepath else ""

    plates = shot_context.get("plates") or []
    primary_plate = _pick_primary_plate(plates)
    plate_ident = str(primary_plate.get("identifier") or "plate")
    plate_ext = str(primary_plate.get("ext") or "").lower()
    default_save_fmt = "EXR (16-bit half, ZIP1)" if plate_ext == ".exr" else "PNG (8-bit)"

    pipeline_meta = {
        "project_root": vfx_root,
        "project_name": str(shot_context.get("project_name") or ""),
        "seq": seq,
        "shot": shot,
        "shot_id": shot_id,
        "task": task,
        "version": version,
        "workflow_path": norm_scene,
    }

    if not include_nodes:
        return {
            "id": str(uuid.uuid4()),
            "revision": 0,
            "last_node_id": 0,
            "last_link_id": 0,
            "nodes": [],
            "links": [],
            "groups": [],
            "config": {},
            "extra": {
                "ds": {"scale": 1.0, "offset": [0, 0]},
                "vfx_pipeline": pipeline_meta,
            },
            "version": 0.4,
        }

    note_text = (
        f"Shot: {shot_id}  |  Task: {task} ({version})\n"
        f"Range: {start_f}-{end_f} ({max(1, end_f - start_f + 1)}f)  |  {fps:g} fps  |  {width}x{height}\n\n"
        "Workflow:\n"
        "1. Insert your AI / Video / 3D nodes between 'VFX Load Media' and 'VFX Save Media'.\n"
        "2. Queue Prompt to export directly into this shot's media/ (or assets/) directory.\n"
        "3. Use Topbar -> VFX Pipeline -> Save Workflow to Shot (or Ctrl+Shift+S) to save this .json."
    )

    nodes = [
        {
            "id": 1,
            "type": "VFXPipelineLoadMedia",
            "pos": [80, 180],
            "size": [360, 390],
            "flags": {},
            "order": 0,
            "mode": 0,
            "inputs": [],
            "outputs": [
                {"name": "image", "type": "IMAGE", "links": [1], "slot_index": 0},
                {"name": "mask", "type": "MASK", "links": None, "slot_index": 1},
                {"name": "video", "type": "VIDEO", "links": None, "slot_index": 2},
                {"name": "fps", "type": "FLOAT", "links": None, "slot_index": 3},
                {"name": "start_frame", "type": "INT", "links": None, "slot_index": 4},
                {"name": "frame_count", "type": "INT", "links": None, "slot_index": 5},
                {"name": "width", "type": "INT", "links": None, "slot_index": 6},
                {"name": "height", "type": "INT", "links": None, "slot_index": 7},
                {"name": "shot_id", "type": "STRING", "links": None, "slot_index": 8},
                {"name": "file_path", "type": "STRING", "links": None, "slot_index": 9},
            ],
            "title": f"VFX Load Media ({shot_id})",
            "properties": {"Node name for S&R": "VFXPipelineLoadMedia"},
            "widgets_values": [
                vfx_root,
                shot_id,
                plate_ident,
                "latest",
                "All Frames",
                0,
                0,
                1,
                0,
                "Auto (Linear EXR -> sRGB)",
                0.0,
            ],
            "color": "#1e3a2f",
            "bgcolor": "#162620",
        },
        {
            "id": 2,
            "type": "VFXPipelineSaveMedia",
            "pos": [760, 180],
            "size": [380, 440],
            "flags": {},
            "order": 1,
            "mode": 0,
            "inputs": [
                {"name": "images", "type": "IMAGE", "link": 1},
                {"name": "video", "type": "VIDEO", "link": None},
                {"name": "mask", "type": "MASK", "link": None},
                {"name": "shot_id_override", "type": "STRING", "link": None},
            ],
            "outputs": [
                {"name": "output_path", "type": "STRING", "links": None, "slot_index": 0},
                {"name": "resolved_version", "type": "STRING", "links": None, "slot_index": 1},
            ],
            "title": f"VFX Save Media ({shot_id} / {DEFAULT_AI_IDENTIFIER})",
            "properties": {"Node name for S&R": "VFXPipelineSaveMedia"},
            "widgets_values": [
                vfx_root,
                shot_id,
                DEFAULT_AI_IDENTIFIER,
                "Match Workflow",
                1,
                default_save_fmt,
                "Auto (sRGB -> Linear EXR)",
                start_f,
                fps,
                "Frame Numbered",
                True,
                True,
                True,
            ],
            "color": "#1f2e42",
            "bgcolor": "#172130",
        },
        {
            "id": 3,
            "type": "Note",
            "pos": [80, 10],
            "size": [1060, 130],
            "flags": {},
            "order": 2,
            "mode": 0,
            "inputs": [],
            "outputs": [],
            "title": f"VFX Pipeline — {shot_id} ({task} {version})",
            "properties": {},
            "widgets_values": [note_text],
            "color": "#262626",
            "bgcolor": "#202020",
        },
    ]

    links = [
        # [link_id, origin_node_id, origin_slot, target_node_id, target_slot, type]
        [1, 1, 0, 2, 0, "IMAGE"],
    ]

    return {
        "id": str(uuid.uuid4()),
        "revision": 0,
        "last_node_id": 3,
        "last_link_id": 1,
        "nodes": nodes,
        "links": links,
        "groups": [],
        "config": {},
        "extra": {
            "ds": {"scale": 0.9, "offset": [40, 40]},
            "vfx_pipeline": pipeline_meta,
        },
        "version": 0.4,
    }


def update_workflow_version(
    workflow_data: Dict[str, Any],
    old_ver: str,
    new_ver: str,
    new_filepath: str,
) -> Dict[str, Any]:
    """Update embedded `extra.vfx_pipeline` version/path metadata when versioning up a ComfyUI workflow."""
    if not isinstance(workflow_data, dict):
        return workflow_data

    extra = workflow_data.setdefault("extra", {})
    if not isinstance(extra, dict):
        extra = {}
        workflow_data["extra"] = extra

    meta = extra.setdefault("vfx_pipeline", {})
    if not isinstance(meta, dict):
        meta = {}
        extra["vfx_pipeline"] = meta

    if new_ver:
        meta["version"] = new_ver
    if new_filepath:
        meta["workflow_path"] = os.path.normpath(new_filepath)

    # Update header Note title/body if it references the previous version
    if old_ver and new_ver and old_ver != new_ver:
        for node in workflow_data.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            if node.get("type") == "Note" and str(node.get("title") or "").startswith("VFX Pipeline"):
                node["title"] = str(node["title"]).replace(old_ver, new_ver)
                wv = node.get("widgets_values")
                if isinstance(wv, list) and wv and isinstance(wv[0], str):
                    wv[0] = wv[0].replace(f"({old_ver})", f"({new_ver})")

    return workflow_data

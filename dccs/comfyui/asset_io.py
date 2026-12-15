"""3D & File Asset I/O for ComfyUI custom nodes (`<vfx_root>/<SEQ>/<SHOT>/assets/<identifier>/<v####>/`)."""

import os
import shutil
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image

from core.models import MediaItem
from core.storage import ProjectRepository
from core.thumbnails import generate_media_thumbnail
from dccs.comfyui.context import (
    MEDIA_FORMAT_SPECS,
    STILL_IMAGE_EXTENSIONS,
    SUPPORTED_3D_EXTENSIONS,
    build_asset_output_spec,
)
from dccs.comfyui.media_io import (
    _create_comfy_temp_previews,
    _write_exr_frame,
    _write_png16_frame,
    _write_png8_frame,
    _write_workflow_provenance_copy,
    apply_color_transform,
    read_image_file_numpy,
)


def resolve_asset_filepath(item: MediaItem, filename_selection: str = "auto (first file)") -> str:
    """Pick the requested file (or first non-sidecar file) inside an asset version folder."""
    folder = item.folder_path or item.version_dir
    if not folder or not os.path.isdir(folder):
        return item.first_file_path or ""

    sel = (filename_selection or "").strip()
    if sel and not sel.lower().startswith("auto"):
        candidate = os.path.join(folder, sel)
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)

    if item.first_file_path and os.path.isfile(item.first_file_path):
        return os.path.normpath(item.first_file_path)

    candidates: List[str] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                low = entry.name.lower()
                if low.endswith(".workflow.json") or low.endswith(".meta.json") or low in ("thumbs.db", ".ds_store"):
                    continue
                candidates.append(entry.path)
    except OSError:
        return ""
    candidates.sort(key=str.lower)
    return os.path.normpath(candidates[0]) if candidates else ""


def _make_file3d(filepath: str) -> Any:
    """Wrap a 3D file path in ComfyUI's native Types.File3D if supported."""
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in SUPPORTED_3D_EXTENSIONS or not os.path.isfile(filepath):
        return None
    try:
        from comfy_api.latest import Types  # type: ignore

        return Types.File3D(filepath)
    except Exception:
        return None


def load_asset_from_shot(
    item: MediaItem,
    filename_selection: str = "auto (first file)",
) -> Dict[str, Any]:
    """
    Load an asset version from `<shot>/assets/<identifier>/<v####>/`.
    Returns:
        file_path: str
        folder_path: str
        model_3d: Optional[Types.File3D]
        image: torch.Tensor `[1, H, W, 3]` (loaded image texture/map, or 1x1 black placeholder)
        shot_id: str
        version: str
    """
    import torch  # type: ignore

    fpath = resolve_asset_filepath(item, filename_selection=filename_selection)
    if not fpath or not os.path.isfile(fpath):
        raise FileNotFoundError(f"Asset file not found in {item.folder_path or item.version_dir}")

    folder = os.path.normpath(os.path.dirname(fpath))
    ext = os.path.splitext(fpath)[1].lower()
    model_3d = _make_file3d(fpath)

    if ext in STILL_IMAGE_EXTENSIONS:
        rgb, _, is_exr = read_image_file_numpy(fpath)
        rgb = apply_color_transform(rgb, "Auto (Linear EXR -> sRGB)", is_exr=is_exr, direction="load")
        image_tensor = torch.from_numpy(np.ascontiguousarray(rgb[None, ...], dtype=np.float32))
    else:
        image_tensor = torch.zeros((1, 1, 1, 3), dtype=torch.float32)

    return {
        "file_path": fpath.replace("\\", "/"),
        "folder_path": folder.replace("\\", "/"),
        "model_3d": model_3d,
        "image": image_tensor,
        "shot_id": item.shot_id,
        "version": item.version,
    }


def _tensor_to_pil_optional(tensor: Any) -> Optional[Image.Image]:
    if tensor is None:
        return None
    arr = tensor.detach().cpu().numpy().astype(np.float32)
    if arr.ndim == 4:
        arr = arr[0]
    arr_u8 = np.round(np.clip(arr, 0.0, 1.0) * 255.0).astype(np.uint8)
    if arr_u8.ndim == 3 and arr_u8.shape[-1] == 4:
        return Image.fromarray(arr_u8, mode="RGBA")
    if arr_u8.ndim == 3 and arr_u8.shape[-1] >= 3:
        return Image.fromarray(arr_u8[..., :3], mode="RGB")
    return Image.fromarray(arr_u8)


def _save_comfy_mesh_as_glb(mesh_obj: Any, out_path: str) -> None:
    """Serialize a ComfyUI Types.MESH object to a .glb file using ComfyUI's built-in writer."""
    from comfy_extras.nodes_save_3d import get_mesh_batch_item, save_glb  # type: ignore

    vertices, faces, colors, uvs, normals = get_mesh_batch_item(mesh_obj, 0)
    tangents = getattr(mesh_obj, "tangents", None)
    if tangents is not None and tangents.ndim >= 3:
        vc = getattr(mesh_obj, "vertex_counts", None)
        tangents = tangents[0, : int(vc[0].item())] if vc is not None else tangents[0]

    save_glb(
        vertices=vertices,
        faces=faces,
        filepath=out_path,
        uvs=uvs,
        vertex_colors=colors,
        texture_image=_tensor_to_pil_optional(getattr(mesh_obj, "texture", None)),
        metallic_roughness_image=_tensor_to_pil_optional(getattr(mesh_obj, "metallic_roughness", None)),
        unlit=bool(getattr(mesh_obj, "unlit", False)),
        normals=normals,
        normal_map_image=_tensor_to_pil_optional(getattr(mesh_obj, "normal_map", None)),
        tangents=tangents,
        occlusion_in_mr=bool(getattr(mesh_obj, "occlusion_in_mr", False)),
        material=getattr(mesh_obj, "material", None),
        emissive_image=_tensor_to_pil_optional(getattr(mesh_obj, "emissive", None)),
    )


def save_asset_to_shot(
    vfx_root: str,
    shot_id: str,
    identifier: str,
    version_mode: str,
    manual_version: int,
    image_format: str = "PNG (8-bit)",
    model_3d: Any = None,
    mesh: Any = None,
    source_file_path: str = "",
    image_tensor: Any = None,
    save_workflow_copy: bool = True,
    workflow_version: str = "",
    prompt: Any = None,
    extra_pnginfo: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Export a 3D File3D, MESH, arbitrary file path, or texture/map IMAGE into
    `<vfx_root>/<SEQ>/<SHOT>/assets/<identifier>/<v####>/<shot_id>_<identifier>_<v####>.<ext>`.
    """
    src_path = (source_file_path or "").strip()
    previews: List[Dict[str, str]] = []
    out_model_3d: Any = None

    # Determine output extension based on highest-priority connected input
    if model_3d is not None:
        ext = (getattr(model_3d, "format", "") or "glb").lstrip(".").lower()
        mode = "file3d"
    elif mesh is not None:
        ext = "glb"
        mode = "mesh"
    elif src_path:
        if not os.path.isfile(src_path):
            raise FileNotFoundError(f"Source asset file does not exist: {src_path}")
        ext = os.path.splitext(src_path)[1].lstrip(".").lower() or "bin"
        mode = "copy"
    elif image_tensor is not None:
        ext, _, bit_depth, is_exr, codec_key = MEDIA_FORMAT_SPECS.get(
            image_format, MEDIA_FORMAT_SPECS["PNG (8-bit)"]
        )
        mode = "image"
    else:
        raise ValueError(
            "Connect at least one input ('model_3d', 'mesh', 'image') or provide a valid 'source_file_path'."
        )

    spec = build_asset_output_spec(
        vfx_root=vfx_root,
        shot_id=shot_id,
        identifier=identifier,
        version_mode=version_mode,
        manual_version=manual_version,
        workflow_version=workflow_version,
        ext=ext,
    )
    if not spec:
        raise ValueError(f"Invalid project root ({vfx_root!r}) or Shot ID ({shot_id!r}).")

    out_dir = spec["out_dir"]
    base_name = spec["base_name"]
    dest_path = spec["filepath"]
    resolved_ver = spec["resolved_version"]
    os.makedirs(out_dir, exist_ok=True)

    if mode == "file3d":
        model_3d.save_to(dest_path)
        out_model_3d = _make_file3d(dest_path) or model_3d
    elif mode == "mesh":
        _save_comfy_mesh_as_glb(mesh, dest_path)
        out_model_3d = _make_file3d(dest_path)
    elif mode == "copy":
        shutil.copy2(src_path, dest_path)
        out_model_3d = _make_file3d(dest_path)
    elif mode == "image":
        arr = image_tensor.detach().cpu().numpy().astype(np.float32)
        if arr.ndim == 3:
            arr = arr[None, ...]
        rgb_display = np.clip(np.nan_to_num(arr[..., :3], nan=0.0), 0.0, 1.0)
        rgb_out = apply_color_transform(arr[..., :3], "Auto (sRGB -> Linear EXR)", is_exr=is_exr, direction="save")
        alpha = np.clip(arr[0, ..., 3], 0.0, 1.0) if arr.shape[-1] >= 4 else None
        if codec_key == "png8":
            _write_png8_frame(rgb_out[0], alpha, dest_path, prompt=prompt, extra_pnginfo=extra_pnginfo)
        elif codec_key == "png16":
            _write_png16_frame(rgb_out[0], alpha, dest_path)
        else:
            _write_exr_frame(rgb_out[0], alpha, dest_path, bit_depth=bit_depth)
        previews = _create_comfy_temp_previews(rgb_display[:1])

        try:
            repo = ProjectRepository()
            project = repo.load(spec["vfx_root"])
            inspected = repo.inspect_media_folder(out_dir)
            if inspected and inspected.get("is_playable"):
                media_dict = {
                    "shot_id": spec["shot_id"],
                    "category": "assets",
                    "identifier": spec["identifier"],
                    "version": resolved_ver,
                    "version_dir": out_dir,
                    **inspected,
                }
                generate_media_thumbnail(project, media_dict, force=True)
        except Exception:
            pass

    if save_workflow_copy:
        _write_workflow_provenance_copy(out_dir, base_name, prompt=prompt, extra_pnginfo=extra_pnginfo)

    return {
        "asset_path": dest_path.replace("\\", "/"),
        "folder_path": out_dir.replace("\\", "/"),
        "resolved_version": resolved_ver,
        "model_3d": out_model_3d,
        "previews": previews,
    }

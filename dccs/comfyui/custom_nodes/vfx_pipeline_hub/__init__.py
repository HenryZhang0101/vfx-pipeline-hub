"""
VFX Pipeline Workstation Hub — ComfyUI Custom Node Pack & Workflow Bridge.

Loaded automatically by ComfyUI via `--extra-model-paths-config` (from DCC Launcher)
or an optional `extra_model_paths.yaml` entry in ComfyUI Portable.
"""

import os
import sys

# CRITICAL: Set host DCC flag BEFORE importing config.py so h:\_pipeline\lib (Python 3.14)
# is never prepended onto ComfyUI Portable's embedded Python 3.13 sys.path.
os.environ.setdefault("VFX_PIPELINE_HOST_DCC", "comfyui")

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
# Layout: <PIPELINE_ROOT>/dccs/comfyui/custom_nodes/vfx_pipeline_hub/__init__.py
_PIPELINE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(_THIS_DIR))))
if _PIPELINE_ROOT not in sys.path:
    sys.path.append(_PIPELINE_ROOT)

from typing_extensions import override
from comfy_api.latest import ComfyExtension, IO

from .nodes_media import VFXPipelineLoadMedia, VFXPipelineSaveMedia
from .nodes_assets import VFXPipelineLoadAsset, VFXPipelineSaveAsset
from .routes import prime_startup_workflow, register_routes

WEB_DIRECTORY = "./web"


class VFXPipelineExtension(ComfyExtension):
    @override
    async def on_load(self) -> None:
        prime_startup_workflow()
        register_routes()

    @override
    async def get_node_list(self) -> list[type[IO.ComfyNode]]:
        return [
            VFXPipelineLoadMedia,
            VFXPipelineSaveMedia,
            VFXPipelineLoadAsset,
            VFXPipelineSaveAsset,
        ]


async def comfy_entrypoint() -> VFXPipelineExtension:
    return VFXPipelineExtension()


__all__ = ["WEB_DIRECTORY", "comfy_entrypoint", "VFXPipelineExtension"]

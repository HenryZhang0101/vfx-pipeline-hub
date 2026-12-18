import glob
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from dccs.base_dcc import BaseDCCPlugin


def _iter_fixed_windows_drives() -> List[str]:
    """Return existing local fixed drive roots (e.g. ['C:\\', 'F:\\', 'H:\\']) without touching network mounts."""
    if sys.platform != "win32":
        return []
    drives: List[str] = []
    try:
        import ctypes

        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        DRIVE_FIXED = 3
        for code in range(ord("C"), ord("Z") + 1):
            root = f"{chr(code)}:\\"
            if get_drive_type(root) == DRIVE_FIXED and os.path.isdir(root):
                drives.append(root)
    except Exception:
        for letter in ("C", "D", "E", "F", "G", "H"):
            root = f"{letter}:\\"
            if os.path.isdir(root):
                drives.append(root)
    return drives


def resolve_comfyui_portable_paths(exe_path: str) -> Tuple[str, str, str]:
    """
    Resolve `(python_exe, main_py, working_dir)` from a user-configured ComfyUI Portable path.
    Accepts any of:
      - `<root>/python_embeded/python.exe` (or `.venv/Scripts/python.exe` / `bin/python3`)
      - `<root>/run_nvidia_gpu.bat` (or another `.bat` launcher in the portable root)
      - `<root>/ComfyUI/main.py` (or `<root>/main.py`)
    """
    raw = (exe_path or "").strip()
    if not raw or not os.path.isfile(raw):
        return ("", "", "")

    norm = os.path.normpath(os.path.abspath(raw))
    fname_low = os.path.basename(norm).lower()
    parent_dir = os.path.dirname(norm)

    # Case 1: main.py directly selected
    if fname_low == "main.py":
        comfy_root = parent_dir
        outer_dir = os.path.dirname(comfy_root)
        py_candidates = [
            os.path.join(outer_dir, "python_embeded", "python.exe"),
            os.path.join(comfy_root, "venv", "Scripts", "python.exe"),
            os.path.join(comfy_root, ".venv", "Scripts", "python.exe"),
            os.path.join(comfy_root, ".venv", "bin", "python3"),
            os.path.join(comfy_root, "venv", "bin", "python3"),
        ]
        for py in py_candidates:
            if os.path.isfile(py):
                cwd = outer_dir if "python_embeded" in py else comfy_root
                return (os.path.normpath(py), norm, os.path.normpath(cwd))
        return ("", norm, os.path.normpath(comfy_root))

    # Case 2: .bat launcher (e.g. run_nvidia_gpu.bat) in portable root
    if fname_low.endswith(".bat"):
        py_emb = os.path.join(parent_dir, "python_embeded", "python.exe")
        main_py = os.path.join(parent_dir, "ComfyUI", "main.py")
        if os.path.isfile(py_emb) and os.path.isfile(main_py):
            return (os.path.normpath(py_emb), os.path.normpath(main_py), os.path.normpath(parent_dir))
        return ("", "", os.path.normpath(parent_dir))

    # Case 3: python.exe / python3 inside python_embeded or venv
    if fname_low.startswith("python"):
        # Portable: <root>/python_embeded/python.exe -> <root>/ComfyUI/main.py
        grandparent = os.path.dirname(parent_dir)
        for main_cand, cwd_cand in (
            (os.path.join(grandparent, "ComfyUI", "main.py"), grandparent),
            (os.path.join(grandparent, "main.py"), grandparent),
            # venv/Scripts/python.exe -> <root>/main.py
            (os.path.join(os.path.dirname(grandparent), "main.py"), os.path.dirname(grandparent)),
            (os.path.join(os.path.dirname(grandparent), "ComfyUI", "main.py"), os.path.dirname(grandparent)),
        ):
            if os.path.isfile(main_cand):
                return (norm, os.path.normpath(main_cand), os.path.normpath(cwd_cand))

    return (norm, "", os.path.normpath(parent_dir))


class ComfyUIDCCPlugin(BaseDCCPlugin):
    r"""
    Modular ComfyUI Portable DCC Plugin (.json workflows).
    Bootstraps shot-aware ComfyUI workflows with VFX Pipeline Load/Save nodes,
    injects custom nodes via `--extra-model-paths-config` without modifying the
    ComfyUI install, and pushes workflows live into an already-running ComfyUI
    session over HTTP/WebSocket.
    """

    dcc_id = "comfyui"
    display_name = "ComfyUI"
    badge_color = "#10b981"
    extensions = (".json",)
    default_department = "ai"
    default_task = "ai"

    def auto_detect_executables(self) -> List[str]:
        found: List[str] = []
        seen = set()

        def _add_if_valid(py_candidate: str) -> None:
            if not py_candidate or not os.path.isfile(py_candidate):
                return
            py_exe, main_py, _ = resolve_comfyui_portable_paths(py_candidate)
            if not (py_exe and main_py and os.path.isfile(main_py)):
                return
            norm = os.path.normpath(py_exe)
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                found.append(norm)

        if sys.platform == "win32":
            roots = _iter_fixed_windows_drives()
            user_home = os.path.expanduser("~")
            search_bases: List[str] = []
            for drv in roots:
                search_bases.extend([
                    os.path.join(drv, "ComfyUI_windows_portable*"),
                    os.path.join(drv, "ComfyUI*"),
                    os.path.join(drv, "AI", "ComfyUI*"),
                ])
            search_bases.extend([
                os.path.join(user_home, "ComfyUI*"),
                os.path.join(user_home, "Documents", "ComfyUI*"),
            ])
            for pattern in search_bases:
                for base_dir in sorted(glob.glob(pattern)):
                    if not os.path.isdir(base_dir):
                        continue
                    _add_if_valid(os.path.join(base_dir, "python_embeded", "python.exe"))
                    _add_if_valid(os.path.join(base_dir, "venv", "Scripts", "python.exe"))
                    _add_if_valid(os.path.join(base_dir, ".venv", "Scripts", "python.exe"))
        elif sys.platform == "darwin":
            home = os.path.expanduser("~")
            for pattern in (
                os.path.join(home, "ComfyUI*"),
                os.path.join(home, "Documents", "ComfyUI*"),
                "/Applications/ComfyUI*",
            ):
                for base_dir in sorted(glob.glob(pattern)):
                    if not os.path.isdir(base_dir):
                        continue
                    _add_if_valid(os.path.join(base_dir, ".venv", "bin", "python3"))
                    _add_if_valid(os.path.join(base_dir, "venv", "bin", "python3"))
        else:
            home = os.path.expanduser("~")
            for base_dir in sorted(glob.glob(os.path.join(home, "ComfyUI*"))):
                if not os.path.isdir(base_dir):
                    continue
                _add_if_valid(os.path.join(base_dir, ".venv", "bin", "python3"))
                _add_if_valid(os.path.join(base_dir, "venv", "bin", "python3"))

        return found

    def build_environment(self, shot_context: Dict[str, Any]) -> Dict[str, str]:
        env = super().build_environment(shot_context)
        env["VFX_PIPELINE_HOST_DCC"] = "comfyui"
        wf_path = str(shot_context.get("workflow_path") or "").strip()
        if wf_path:
            env["VFX_COMFY_WORKFLOW"] = os.path.normpath(wf_path)
        return env

    def create_scene(
        self,
        scene_filepath: str,
        shot_context: Dict[str, Any],
        bootstrap: bool = True,
    ) -> Tuple[bool, str]:
        """Creates a bootstrapped ComfyUI UI-format (.json) workflow inside `<shot>/scenes/<task>/`."""
        try:
            from dccs.comfyui.workflow_template import generate_bootstrapped_workflow

            os.makedirs(os.path.dirname(scene_filepath), exist_ok=True)
            wf = generate_bootstrapped_workflow(
                scene_filepath=scene_filepath,
                shot_context=shot_context,
                include_nodes=bootstrap,
            )
            with open(scene_filepath, "w", encoding="utf-8") as f:
                json.dump(wf, f, indent=2)
            suffix = " (bootstrapped with VFX Load Media -> VFX Save Media)" if bootstrap else ""
            return True, f"Created ComfyUI workflow {os.path.basename(scene_filepath)}{suffix}"
        except Exception as e:
            return False, f"Failed to create ComfyUI workflow: {e}"

    def version_up_scene(
        self,
        source_filepath: str,
        new_filepath: str,
        shot_context: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """Copies a ComfyUI workflow .json to the next version and updates embedded pipeline version metadata."""
        if not os.path.isfile(source_filepath):
            return False, f"Source ComfyUI workflow not found: {source_filepath}"
        try:
            os.makedirs(os.path.dirname(new_filepath), exist_ok=True)
            with open(source_filepath, "r", encoding="utf-8") as f:
                wf_data = json.load(f)

            new_ver = str(shot_context.get("version") or "")
            m_old = re.search(r"_(v\d{3,5})\.json$", os.path.basename(source_filepath), re.IGNORECASE)
            old_ver = m_old.group(1) if m_old else ""

            if isinstance(wf_data, dict):
                from dccs.comfyui.workflow_template import update_workflow_version

                update_workflow_version(wf_data, old_ver=old_ver, new_ver=new_ver, new_filepath=new_filepath)
                with open(new_filepath, "w", encoding="utf-8") as f:
                    json.dump(wf_data, f, indent=2)
            else:
                shutil.copy2(source_filepath, new_filepath)

            return True, f"Versioned up ComfyUI workflow to {os.path.basename(new_filepath)}"
        except Exception as e:
            return False, f"Failed to version up ComfyUI workflow: {e}"

    def _custom_nodes_parent_dir(self) -> str:
        from config import PIPELINE_ROOT

        return os.path.normpath(os.path.join(PIPELINE_ROOT, "dccs", "comfyui", "custom_nodes"))

    def build_launch_command(
        self,
        exe: str,
        scene_filepath: str,
        shot_context: Dict[str, Any],
    ) -> List[str]:
        from dccs.comfyui.server_client import write_extra_paths_yaml

        py_exe, main_py, _ = resolve_comfyui_portable_paths(exe)
        yaml_path = write_extra_paths_yaml(self._custom_nodes_parent_dir())
        extra_lower = {str(a).strip().lower() for a in self._extra_args}

        if py_exe and main_py:
            cmd = [py_exe, "-s", main_py, "--extra-model-paths-config", yaml_path]
            if sys.platform == "win32":
                if "--disable-auto-launch" not in extra_lower and "--windows-standalone-build" not in extra_lower:
                    cmd.append("--windows-standalone-build")
            else:
                if "--disable-auto-launch" not in extra_lower and "--auto-launch" not in extra_lower:
                    cmd.append("--auto-launch")
            if self._extra_args:
                cmd.extend(self._extra_args)
            return cmd

        # Fallback if a custom wrapper script was provided
        cmd = [exe]
        if self._extra_args:
            cmd.extend(self._extra_args)
        return cmd

    def launch_scene(
        self,
        scene_filepath: str,
        shot_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """
        Launch ComfyUI Portable or push `scene_filepath` straight into an already-running ComfyUI server.
        """
        if not os.path.isfile(scene_filepath):
            return False, f"Workflow file does not exist: {scene_filepath}"

        import webbrowser
        from dccs.comfyui.server_client import (
            ping_comfyui,
            ping_pipeline_extension,
            push_workflow_to_server,
            resolve_server_url,
        )

        ctx = dict(shot_context or {})
        ctx["workflow_path"] = os.path.normpath(scene_filepath)
        base_url = resolve_server_url(self._extra_args)

        # 1. Fast path: ComfyUI is already running WITH our VFX Pipeline extension loaded
        if ping_pipeline_extension(base_url, timeout=1.0) is not None:
            ok, msg, clients = push_workflow_to_server(base_url, scene_filepath, shot_context=ctx)
            if not ok:
                return False, f"Running ComfyUI ({base_url}) failed to load workflow: {msg}"
            if clients == 0:
                try:
                    webbrowser.open(base_url)
                except Exception:
                    pass
                return True, f"Loaded {os.path.basename(scene_filepath)} and opened {base_url}"
            return True, f"Loaded {os.path.basename(scene_filepath)} in running ComfyUI ({base_url})"

        # 2. ComfyUI is running on this port WITHOUT our extension
        if ping_comfyui(base_url, timeout=1.0):
            return (
                False,
                f"ComfyUI is already running at {base_url}, but the VFX Pipeline extension is not loaded.\n\n"
                "Close the running ComfyUI window and relaunch from DCC Launcher, or run Setup_Windows.bat "
                "to register VFX Pipeline in ComfyUI's extra_model_paths.yaml.",
            )

        # 3. Cold start ComfyUI Portable with --extra-model-paths-config & VFX_COMFY_WORKFLOW
        exe = self.get_executable()
        if not exe or not os.path.isfile(exe):
            return (
                False,
                "ComfyUI Portable executable not found. Configure path to python_embeded/python.exe "
                "(or run_nvidia_gpu.bat) in DCC Settings.",
            )

        py_exe, main_py, comfy_cwd = resolve_comfyui_portable_paths(exe)
        if not (py_exe and main_py):
            return (
                False,
                f"Could not locate ComfyUI/main.py relative to:\n{exe}\n\n"
                "Point ComfyUI in DCC Settings to python_embeded\\python.exe, run_nvidia_gpu.bat, or ComfyUI\\main.py.",
            )

        env = self.build_environment(ctx)
        cmd = self.build_launch_command(exe, scene_filepath, ctx)
        try:
            subprocess.Popen(cmd, cwd=comfy_cwd or os.path.dirname(exe), env=env)
            return True, f"Launching ComfyUI ({base_url}) with {os.path.basename(scene_filepath)}..."
        except Exception as e:
            return False, f"Failed to launch ComfyUI: {e}"

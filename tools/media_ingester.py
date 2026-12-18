import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from config import (
    ASSET_3D_EXTENSIONS,
    DEFAULT_START_FRAME,
    MEDIA_EXTENSIONS,
    SEQUENCE_EXTENSIONS,
    get_default_artist_name,
    get_ffprobe_bin,
)
from core.storage import MEDIA_META_FILENAME, ProjectRepository
from core.timecode import format_shot_id, get_png_dimensions, split_shot_id
from tools.base_tool import BaseToolPlugin


SEQUENCE_ASSET_EXTENSIONS: Tuple[str, ...] = (
    ".vdb",
    ".bgeo",
    ".bgeo.sc",
    ".obj",
    ".usd",
    ".usdc",
    ".usda",
)

_ALL_MEDIA_ASSET_EXTS: Set[str] = {e.lower() for e in MEDIA_EXTENSIONS} | {e.lower() for e in ASSET_3D_EXTENSIONS}
_ALL_SEQUENCE_EXTS: Set[str] = {e.lower() for e in SEQUENCE_EXTENSIONS} | {e.lower() for e in SEQUENCE_ASSET_EXTENSIONS}

_SKIP_DIR_NAMES = frozenset({
    ".git",
    ".svn",
    "__pycache__",
    "_thumbnails",
    "@eadir",
    "$recycle.bin",
    "system volume information",
})
_SKIP_FILE_NAMES = frozenset({
    "thumbs.db",
    ".ds_store",
    "desktop.ini",
    MEDIA_META_FILENAME.lower(),
})

_BGEO_SC_SEQ_RE = re.compile(r"^(.*?)([._])(\d{3,6})\.(bgeo\.sc)$", re.IGNORECASE)
_STD_SEQ_RE = re.compile(r"^(.*?)([._])(\d{3,6})\.([a-zA-Z0-9]+)$")
_VERSION_TOKEN_RE = re.compile(r"(?:^|[._\-\s])(?:v|ver)(\d{1,5})(?:$|[._\-\s])", re.IGNORECASE)
_PURE_SEQ_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,7}$")
_DATE_PREFIX_RE = re.compile(r"^(?:20)?\d{6}[._\-]+")
_SH_TOKEN_SHOT_RE = re.compile(
    r"(?:^|[._\-\s])([A-Za-z][A-Za-z0-9]{0,7})[-_]((?:SH|SHOT)\d{2,5}[A-Za-z]?)(?:$|[._\-\s])",
    re.IGNORECASE,
)
_GENERIC_SHOT_RE = re.compile(
    r"(?:^|[._\-\s])([A-Za-z][A-Za-z0-9]{0,7})[-_](\d{3,4}[A-Za-z]?)(?:$|[._\-\s])"
)
_FOLDER_SHOT_RE = re.compile(r"^(?:(?:SH|SHOT)\d{2,5}[A-Za-z]?|\d{3,4}[A-Za-z]?)$", re.IGNORECASE)
_VERSION_ONLY_RE = re.compile(r"^(?:v|ver)\d{1,5}$", re.IGNORECASE)
_ILLEGAL_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# Known identifier & variation vocabularies for smart auto-detection
_MEDIA_IDENTIFIER_ALIASES: Dict[str, str] = {
    "cleanplate": "cleanplate",
    "clean_plate": "cleanplate",
    "cp": "cleanplate",
    "playblast": "playblast",
    "pb": "playblast",
    "precomp": "precomp",
    "slapcomp": "slapcomp",
    "plate": "plate",
    "plt": "plate",
    "comp": "comp",
    "cmp": "comp",
    "lgt": "lgt",
    "lighting": "lgt",
    "light": "lgt",
    "fx": "fx",
    "efx": "fx",
    "cfx": "cfx",
    "roto": "roto",
    "paint": "paint",
    "prep": "prep",
    "bg": "bg",
    "fg": "fg",
    "mg": "mg",
    "elem": "elem",
    "element": "elem",
    "render": "render",
    "ref": "ref",
    "reference": "ref",
    "animatic": "animatic",
    "proxy": "proxy",
    "grade": "grade",
    "graded": "graded",
    "denoise": "denoise",
    "denoised": "denoise",
    "ai": "ai",
    "matte": "matte",
}

_ASSET_IDENTIFIER_ALIASES: Dict[str, str] = {
    "cam": "cam",
    "camera": "cam",
    "track": "cam",
    "matchmove": "cam",
    "mm": "cam",
    "geo": "geo",
    "geometry": "geo",
    "mesh": "geo",
    "rig": "rig",
    "anim": "anim",
    "abc": "abc",
    "alembic": "abc",
    "usd": "usd",
    "fbx": "fbx",
    "vdb": "vdb",
    "vol": "vdb",
    "volume": "vdb",
    "lut": "lut",
    "lidar": "lidar",
    "hdri": "hdri",
}

_VARIATION_ROOT_TOKENS = frozenset({
    "matte",
    "mat",
    "alpha",
    "mask",
    "holdout",
    "crypto",
    "cryptomatte",
    "idmatte",
    "id",
    "qc",
    "slated",
    "slate",
    "beauty",
    "depth",
    "zdepth",
    "aov",
    "shadow",
    "spec",
    "specular",
    "diffuse",
    "emission",
    "normal",
    "normals",
    "motion",
    "vector",
})

_NOISE_TOKENS = frozenset({
    "aces",
    "acescg",
    "acescct",
    "acescc",
    "linear",
    "lin",
    "srgb",
    "rec709",
    "logc",
    "logc3",
    "logc4",
    "slog3",
    "raw",
    "exr",
    "dpx",
    "mov",
    "mp4",
    "mxf",
    "png",
    "jpg",
    "jpeg",
    "tif",
    "tiff",
    "prores",
    "prores4444",
    "prores422",
    "prores422hq",
    "dnxhd",
    "dnxhr",
    "h264",
    "h265",
    "hevc",
    "hd",
    "uhd",
    "fhd",
    "2k",
    "4k",
    "6k",
    "8k",
    "720p",
    "1080p",
    "2160p",
    "10bit",
    "12bit",
    "16bit",
    "32bit",
    "half",
    "float",
    "full",
    "final",
    "wip",
    "temp",
})

_NOISE_TOKEN_RE = re.compile(
    r"^(?:\d{3,4}x\d{3,4}|\d+(?:\.\d+)?fps|\d{6,8}|[0-9]+bit)$",
    re.IGNORECASE,
)
_GENERIC_STEM_NOISE = frozenset({
    "frame",
    "frames",
    "img",
    "image",
    "clip",
    "seq",
    "file",
    "out",
    "output",
    "untitled",
    "export",
})
_CAMERA_REEL_TOKEN_RE = re.compile(r"^(?:[A-Za-z]\d{2,5}|[A-Za-z]\d{3,4}[A-Za-z]\d{2,4})$")

_CONTAINER_FOLDER_NAMES = frozenset({
    "media",
    "assets",
    "asset",
    "caches",
    "cache",
    "scenes",
    "3d",
    "renders",
    "render",
    "plates",
    "comps",
    "mattes",
    "shots",
    "footage",
    "dailies",
    "elements",
    "movies",
    "stills",
    "raw",
    "outputs",
    "output",
    "exports",
    "export",
    "deliveries",
    "delivery",
    "turnover",
    "turnovers",
    "ingest",
    "vfx",
    "04_vfx",
    "01_client_raw",
})


def sanitize_path_token(raw: str) -> str:
    """Sanitize a folder/token segment (Seq, Shot, Identifier, Variation) for Windows & macOS."""
    txt = str(raw or "").strip()
    if not txt:
        return ""
    txt = _ILLEGAL_PATH_CHARS_RE.sub("_", txt)
    txt = re.sub(r"\s+", "_", txt)
    txt = txt.strip("._ ")
    if txt in ("", ".", ".."):
        return ""
    return txt


def sanitize_filename_stem(raw: str, ext: str = "") -> str:
    """
    Sanitize a custom output filename stem.
    Strips illegal path characters, accidental trailing extension, and accidental frame placeholders (.####).
    """
    txt = str(raw or "").strip()
    if not txt:
        return ""
    # Strip directory separators if user pasted a path
    txt = txt.replace("\\", "/").split("/")[-1].strip()
    if ext and txt.lower().endswith(ext.lower()):
        txt = txt[: -len(ext)]
    elif txt.lower().endswith(".bgeo.sc"):
        txt = txt[:-8]
    else:
        base_try, ext_try = os.path.splitext(txt)
        if ext_try.lower() in _ALL_MEDIA_ASSET_EXTS:
            txt = base_try
    # Strip trailing .#### / _#### / .%04d frame token if user typed full display pattern
    txt = re.sub(r"[._](?:#+|%0?\d*d)$", "", txt, flags=re.IGNORECASE)
    txt = _ILLEGAL_PATH_CHARS_RE.sub("_", txt)
    txt = re.sub(r"\s+", "_", txt)
    txt = txt.strip(". ")
    if txt in ("", ".", ".."):
        return ""
    return txt


def normalize_version_str(raw: str, default: str = "v0001") -> str:
    """Normalize a version token ('2', 'v2', 'ver003', 'v0004') to canonical 'v####'."""
    txt = str(raw or "").strip()
    if not txt:
        return default
    m = re.search(r"(\d+)", txt)
    if m:
        num = max(1, int(m.group(1)))
        return f"v{num:04d}"
    clean = sanitize_path_token(txt)
    if not clean:
        return default
    return clean if clean.lower().startswith("v") else f"v{clean}"


def format_file_size(num_bytes: int) -> str:
    """Format byte size as a compact human-readable string."""
    size = max(0, int(num_bytes or 0))
    if size == 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(size)
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    if val >= 100:
        return f"{val:.0f} {units[idx]}"
    if val >= 10:
        return f"{val:.1f} {units[idx]}"
    return f"{val:.2f} {units[idx]}"


def _split_media_ext(filename: str) -> Tuple[str, str]:
    """Split filename into (stem, lower_ext), properly handling compound '.bgeo.sc'."""
    low = filename.lower()
    if low.endswith(".bgeo.sc"):
        return filename[:-8], ".bgeo.sc"
    stem, ext = os.path.splitext(filename)
    return stem, ext.lower()


def _is_supported_media_file(filename: str) -> bool:
    low = filename.lower()
    if not low or low in _SKIP_FILE_NAMES or low.startswith("._"):
        return False
    _, ext = _split_media_ext(filename)
    return ext in _ALL_MEDIA_ASSET_EXTS


def _match_sequence_filename(filename: str) -> Optional[Tuple[str, str, str, str]]:
    """
    If `filename` has a sequence-eligible extension and trailing frame digits,
    returns (base, sep, frame_str, ext_with_dot_lower). Otherwise None.
    """
    m_bgeo = _BGEO_SC_SEQ_RE.match(filename)
    if m_bgeo:
        base, sep, frame_str, ext_no_dot = m_bgeo.groups()
        if base:
            return base, sep, frame_str, f".{ext_no_dot.lower()}"
        return None
    m = _STD_SEQ_RE.match(filename)
    if not m:
        return None
    base, sep, frame_str, ext_no_dot = m.groups()
    ext_low = f".{ext_no_dot.lower()}"
    if not base or ext_low not in _ALL_SEQUENCE_EXTS:
        return None
    return base, sep, frame_str, ext_low


def _looks_like_pure_seq_code(base: str) -> bool:
    """True when `base` looks like a standalone sequence code (e.g. 'R01', 'UHC', 'SQ010') without a shot number."""
    b = (base or "").strip()
    if not b:
        return False
    return bool(_PURE_SEQ_CODE_RE.match(b))


def _is_same_file(path_a: str, path_b: str) -> bool:
    """Safe cross-platform os.path.samefile check (returns False if either path does not exist)."""
    if not path_a or not path_b:
        return False
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return os.path.normcase(os.path.abspath(path_a)) == os.path.normcase(os.path.abspath(path_b))


def _nearest_existing_dir(path: str) -> str:
    """Walk up from `path` until an existing filesystem directory/path is found."""
    cur = os.path.abspath(path) if path else ""
    while cur:
        if os.path.exists(cur):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


class MediaIngesterTool(BaseToolPlugin):
    """
    Modular Standalone Media, Plate & 3D Asset Ingestion Tool.
    Supports single or recursive multi-media discovery, sequence grouping (images & 3D caches),
    auto-detection of Sequence / Shot / Category / Identifier / Variation / Version,
    same-volume Hardlink or chunked Copy with Dropbox-safe media.meta.json sidecar writing.
    """

    tool_id = "media_ingester"
    display_name = "Media & Plate Ingester"
    category = "Ingestion"
    description = "Ingest plates, image sequences, reference movies, or 3D caches into shots with Copy or Zero-Space Hardlink."
    requires_executable = False

    CATEGORIES = [
        ("media", "Media (Plates, Renders, Playblasts, Ref)"),
        ("assets", "3D Assets & Caches (Cam, Geo, USD, VDB, LUT)"),
    ]

    COMMON_IDENTIFIERS = {
        "media": ["plate", "bg", "fg", "cleanplate", "comp", "matte", "roto", "lgt", "fx", "playblast", "ref"],
        "assets": ["cam", "geo", "abc", "usd", "fbx", "vdb", "lut"],
    }

    COMMON_VARIATIONS = ["", "matte", "alpha", "roto", "qc", "slated", "beauty", "crypto"]

    METHODS = [
        ("hardlink", "Hardlink"),
        ("copy", "Copy"),
    ]

    NAMING_MODES = [
        ("pipeline", "Pipeline Convention"),
        ("original", "Keep Original Name"),
    ]

    INGEST_MODES = [
        ("hardlink", "Hardlink & Rename (Instant, 0 Extra Disk Space)"),
        ("copy_rename", "Copy & Rename to Pipeline Convention"),
        ("hardlink_original", "Hardlink (Keep Original Filenames)"),
        ("copy_original", "Copy (Keep Original Filenames)"),
    ]

    # ------------------------------------------------------------------
    # VOLUME / HARDLINK & MODE HELPERS
    # ------------------------------------------------------------------

    @staticmethod
    def can_hardlink(src_path: str, dst_dir: str) -> bool:
        """Returns True if `src_path` and `dst_dir` reside on the same filesystem/volume."""
        if not src_path or not dst_dir:
            return False
        src_existing = _nearest_existing_dir(src_path)
        dst_existing = _nearest_existing_dir(dst_dir)
        if not src_existing or not dst_existing:
            return False

        if sys.platform == "win32":
            src_drv = os.path.splitdrive(src_existing)[0].lower()
            dst_drv = os.path.splitdrive(dst_existing)[0].lower()
            if src_drv and dst_drv and src_drv != dst_drv:
                return False
        try:
            st_src = os.stat(src_existing)
            st_dst = os.stat(dst_existing)
            if st_src.st_dev and st_dst.st_dev:
                return st_src.st_dev == st_dst.st_dev
            if sys.platform == "win32":
                return (
                    os.path.splitdrive(src_existing)[0].lower()
                    == os.path.splitdrive(dst_existing)[0].lower()
                )
        except OSError:
            return False
        return False

    @classmethod
    def recommend_ingest_method(
        cls,
        src_path: str,
        dst_root: str,
        preferred_method: str = "",
    ) -> str:
        """
        Choose default ingest method ('hardlink' or 'copy'):
          - Respects user's saved manual choice when compatible.
          - Falls back from 'hardlink' to 'copy' when source and destination are cross-drive.
          - When preferred_method is '' (auto), prefers 'hardlink' on same drive, 'copy' cross-drive.
        """
        pref = str(preferred_method or "").strip().lower()
        if pref in ("copy", "copy_rename", "copy_original"):
            return "copy"
        hl_ok = cls.can_hardlink(src_path, dst_root) if dst_root else False
        if pref in ("hardlink", "hardlink_original"):
            return "hardlink" if hl_ok else "copy"
        return "hardlink" if hl_ok else "copy"

    @staticmethod
    def resolve_mode_key(method: str, naming_mode: str = "pipeline") -> str:
        """Combine crisp UI `method` ('hardlink'|'copy') and `naming_mode` ('pipeline'|'original') into ingest mode."""
        m = str(method or "copy").strip().lower()
        n = str(naming_mode or "pipeline").strip().lower()
        is_hl = m in ("hardlink", "hardlink_original")
        keep_orig = n in ("original", "keep_original")
        if is_hl:
            return "hardlink_original" if keep_orig else "hardlink"
        return "copy_original" if keep_orig else "copy_rename"

    # ------------------------------------------------------------------
    # FFPROBE / METADATA INSPECTION
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_fps(rate_str: str) -> float:
        if not rate_str or rate_str == "0/0":
            return 0.0
        if "/" in rate_str:
            parts = rate_str.split("/", 1)
            try:
                num, den = float(parts[0]), float(parts[1])
                return round(num / den, 3) if den > 0 else 0.0
            except ValueError:
                return 0.0
        try:
            return round(float(rate_str), 3)
        except ValueError:
            return 0.0

    def _probe_media_metadata(self, file_path: str, is_sequence: bool = False) -> Dict[str, Any]:
        """Probe width, height, fps, frame_count, and duration via ffprobe (with PNG header fallback)."""
        meta: Dict[str, Any] = {
            "width": 0,
            "height": 0,
            "resolution": "",
            "fps": 0.0,
            "duration_sec": 0.0,
            "probed_frames": 0,
        }
        if not file_path or not os.path.isfile(file_path):
            return meta

        _, ext = _split_media_ext(os.path.basename(file_path))
        if ext in {e.lower() for e in ASSET_3D_EXTENSIONS}:
            return meta

        # Instant PNG dimension fast-path (avoids spawning ffprobe for PNG sequences/stills)
        if ext == ".png":
            w, h = get_png_dimensions(file_path)
            if w > 0 and h > 0:
                meta["width"] = w
                meta["height"] = h
                meta["resolution"] = f"{w}x{h}"
                return meta

        ffprobe_bin = get_ffprobe_bin()
        ffprobe_exe = ffprobe_bin if os.path.isfile(ffprobe_bin) else (shutil.which("ffprobe") or "")
        if ffprobe_exe:
            cmd = [
                ffprobe_exe,
                "-v", "quiet",
                "-print_format", "json",
                "-show_streams",
                "-show_format",
                file_path,
            ]
            kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 8}
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                res = subprocess.run(cmd, **kwargs)
                if res.returncode == 0 and res.stdout:
                    data = json.loads(res.stdout)
                    streams = data.get("streams") or []
                    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
                    if vstream:
                        w = int(vstream.get("width") or 0)
                        h = int(vstream.get("height") or 0)
                        if w > 0 and h > 0:
                            meta["width"] = w
                            meta["height"] = h
                            meta["resolution"] = f"{w}x{h}"

                        if not is_sequence:
                            fps = self._parse_fps(vstream.get("r_frame_rate") or "") or self._parse_fps(
                                vstream.get("avg_frame_rate") or ""
                            )
                            if fps > 0:
                                meta["fps"] = fps
                            dur_raw = vstream.get("duration") or (data.get("format") or {}).get("duration")
                            if dur_raw:
                                try:
                                    meta["duration_sec"] = round(float(dur_raw), 2)
                                except (TypeError, ValueError):
                                    pass
                            nb_frames = vstream.get("nb_frames")
                            if nb_frames and str(nb_frames).isdigit():
                                meta["probed_frames"] = int(nb_frames)
                            elif meta["duration_sec"] > 0 and meta["fps"] > 0:
                                meta["probed_frames"] = max(1, int(round(meta["duration_sec"] * meta["fps"])))
            except Exception:
                pass

        return meta

    def probe_source_item(self, source_info: Dict[str, Any]) -> Dict[str, Any]:
        """Probe resolution, FPS, and movie frame count for a discovered source item (safe on worker threads)."""
        files = source_info.get("files") or []
        if not files:
            return {}
        is_seq = bool(source_info.get("is_sequence", False))
        meta = self._probe_media_metadata(files[0], is_sequence=is_seq)
        out = dict(meta)
        if not is_seq and meta.get("probed_frames", 0) > 0:
            probed_frames = int(meta["probed_frames"])
            start_f = int(source_info.get("start_frame", DEFAULT_START_FRAME))
            out["frame_count"] = probed_frames
            out["end_frame"] = start_f + probed_frames - 1
        return out

    # ------------------------------------------------------------------
    # DIRECTORY GROUPING & RECURSIVE DISCOVERY
    # ------------------------------------------------------------------

    @staticmethod
    def _build_single_item(
        dir_path: str,
        fname: str,
        full_path: str,
        file_size: int,
    ) -> Dict[str, Any]:
        _, ext = _split_media_ext(fname)
        suggested_cat = "assets" if ext in {e.lower() for e in ASSET_3D_EXTENSIONS} else "media"
        norm_full = os.path.normpath(full_path)
        return {
            "valid": True,
            "is_sequence": False,
            "source_dir": os.path.normpath(dir_path),
            "display_name": fname,
            "files": [norm_full],
            "frames": [DEFAULT_START_FRAME],
            "start_frame": DEFAULT_START_FRAME,
            "end_frame": DEFAULT_START_FRAME,
            "frame_count": 1,
            "missing_frames": 0,
            "padding": 4,
            "ext": ext,
            "total_size": max(0, int(file_size)),
            "suggested_category": suggested_cat,
            "source_key": (os.path.normcase(norm_full), ""),
            "width": 0,
            "height": 0,
            "resolution": "",
            "fps": 0.0,
            "duration_sec": 0.0,
            "probed_frames": 0,
        }

    @classmethod
    def _group_directory_media(cls, dir_path: str) -> List[Dict[str, Any]]:
        """
        Inspect a single directory and group image/3D-cache sequences vs standalone files.
        Includes an anti-false-sequence guard so distinct still shots (e.g. R01_0010.png,
        R01_0020.png, R01_0030.png) are NOT merged into a single broken sequence.
        """
        norm_dir = os.path.normpath(dir_path)
        seq_groups: Dict[Tuple[str, str, str], List[Tuple[int, str, str, str, int]]] = {}
        singles: List[Tuple[str, str, int]] = []

        try:
            with os.scandir(norm_dir) as it:
                entries = list(it)
        except OSError:
            return []

        for entry in entries:
            fname = entry.name
            if not _is_supported_media_file(fname):
                continue
            try:
                if not entry.is_file():
                    continue
                fsize = entry.stat().st_size
            except OSError:
                continue

            m_seq = _match_sequence_filename(fname)
            if m_seq is not None:
                base, sep, frame_str, ext_low = m_seq
                key = (base, sep, ext_low)
                seq_groups.setdefault(key, []).append(
                    (int(frame_str), frame_str, fname, entry.path, fsize)
                )
            else:
                singles.append((fname, entry.path, fsize))

        results: List[Dict[str, Any]] = []
        asset_ext_set = {e.lower() for e in ASSET_3D_EXTENSIONS}

        for (base, sep, ext_low), members in sorted(seq_groups.items(), key=lambda kv: (kv[0][0].lower(), kv[0][2])):
            members.sort(key=lambda t: (t[0], t[2].lower()))
            frames = [t[0] for t in members]

            # Anti-false-sequence guard for underscore-separated shot stills (e.g. R01_0010.png, R01_0020.png)
            treat_as_singles = False
            if sep == "_" and _looks_like_pure_seq_code(base):
                if len(frames) == 1:
                    treat_as_singles = True
                else:
                    deltas = [frames[i + 1] - frames[i] for i in range(len(frames) - 1)]
                    if deltas and all(d >= 5 for d in deltas):
                        treat_as_singles = True

            if treat_as_singles:
                for _fnum, _fstr, fname, full_p, fsize in members:
                    singles.append((fname, full_p, fsize))
                continue

            padding = max(1, len(members[0][1]))
            files = [os.path.normpath(t[3]) for t in members]
            total_size = sum(max(0, t[4]) for t in members)
            start_f = frames[0]
            end_f = frames[-1]
            frame_count = len(frames)
            missing_frames = max(0, (end_f - start_f + 1) - frame_count)
            display_name = f"{base}{sep}{'#' * padding}{ext_low}"
            suggested_cat = "assets" if ext_low in asset_ext_set else "media"

            results.append({
                "valid": True,
                "is_sequence": True,
                "source_dir": norm_dir,
                "display_name": display_name,
                "files": files,
                "frames": frames,
                "start_frame": start_f,
                "end_frame": end_f,
                "frame_count": frame_count,
                "missing_frames": missing_frames,
                "padding": padding,
                "ext": ext_low,
                "total_size": total_size,
                "suggested_category": suggested_cat,
                "source_key": (os.path.normcase(norm_dir), display_name.lower()),
                "width": 0,
                "height": 0,
                "resolution": "",
                "fps": 0.0,
                "duration_sec": 0.0,
                "probed_frames": 0,
            })

        singles.sort(key=lambda t: t[0].lower())
        for fname, full_p, fsize in singles:
            results.append(cls._build_single_item(norm_dir, fname, full_p, fsize))

        return results

    def discover_media_sources(
        self,
        input_paths: Sequence[str],
        recursive: bool = True,
        probe_metadata: bool = False,
        existing_shot_ids: Optional[Sequence[str]] = None,
        existing_sequences: Optional[Sequence[str]] = None,
        default_shot_id: str = "",
        vfx_root: str = "",
        preferred_method: str = "",
        cancel_check: Optional[Callable[[], bool]] = None,
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Recursively discover all supported media sequences, movies, stills, and 3D assets
        from a mixed list of file and folder paths. Deduplicates multi-frame and overlapping drops
        and enriches every item with auto-detected routing & hardlink compatibility.
        """
        discovered: List[Dict[str, Any]] = []
        seen_keys: Set[Tuple[str, str]] = set()
        dir_group_cache: Dict[str, List[Dict[str, Any]]] = {}

        norm_inputs: List[str] = []
        for p in input_paths or []:
            raw = str(p or "").strip()
            if raw and os.path.exists(raw):
                norm_inputs.append(os.path.normpath(raw))

        def _append_item(item: Dict[str, Any]) -> None:
            skey = item.get("source_key")
            if skey in seen_keys:
                return
            seen_keys.add(skey)
            if probe_metadata:
                probed = self.probe_source_item(item)
                item.update(probed)
            detected = self.detect_ingest_metadata(
                item,
                existing_shot_ids=existing_shot_ids,
                existing_sequences=existing_sequences,
                default_shot_id=default_shot_id,
            )
            item["detected"] = detected
            first_file = (item.get("files") or [""])[0]
            hl_ok = self.can_hardlink(first_file, vfx_root) if (first_file and vfx_root) else False
            item["hardlink_supported"] = hl_ok
            item["recommended_method"] = self.recommend_ingest_method(
                first_file, vfx_root, preferred_method=preferred_method
            )
            discovered.append(item)

        # 1. Process directories first so overlapping dropped files are naturally deduplicated
        dir_inputs = [p for p in norm_inputs if os.path.isdir(p)]
        file_inputs = [p for p in norm_inputs if os.path.isfile(p)]

        for root_dir in dir_inputs:
            if cancel_check and cancel_check():
                break
            if recursive:
                for cur_root, dirnames, _filenames in os.walk(root_dir, topdown=True, followlinks=False):
                    if cancel_check and cancel_check():
                        break
                    # Prune hidden/system directories in-place
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if d.lower() not in _SKIP_DIR_NAMES and not d.startswith(".")
                    )
                    if progress_callback:
                        progress_callback(len(discovered), cur_root)
                    norm_cur = os.path.normcase(os.path.normpath(cur_root))
                    grouped = dir_group_cache.get(norm_cur)
                    if grouped is None:
                        grouped = self._group_directory_media(cur_root)
                        dir_group_cache[norm_cur] = grouped
                    for item in grouped:
                        if cancel_check and cancel_check():
                            break
                        _append_item(item)
            else:
                if progress_callback:
                    progress_callback(len(discovered), root_dir)
                norm_cur = os.path.normcase(os.path.normpath(root_dir))
                grouped = dir_group_cache.get(norm_cur)
                if grouped is None:
                    grouped = self._group_directory_media(root_dir)
                    dir_group_cache[norm_cur] = grouped
                for item in grouped:
                    if cancel_check and cancel_check():
                        break
                    _append_item(item)

        # 2. Process individual dropped/selected files
        for fpath in file_inputs:
            if cancel_check and cancel_check():
                break
            fname = os.path.basename(fpath)
            if not _is_supported_media_file(fname):
                continue
            parent_dir = os.path.dirname(fpath)
            norm_parent = os.path.normcase(os.path.normpath(parent_dir))
            norm_fpath = os.path.normcase(os.path.normpath(fpath))

            if _match_sequence_filename(fname) is not None:
                grouped = dir_group_cache.get(norm_parent)
                if grouped is None:
                    grouped = self._group_directory_media(parent_dir)
                    dir_group_cache[norm_parent] = grouped
                matched_item = None
                for cand in grouped:
                    if any(os.path.normcase(cf) == norm_fpath for cf in cand.get("files") or []):
                        matched_item = cand
                        break
                if matched_item is not None:
                    _append_item(matched_item)
                    continue

            try:
                fsize = os.path.getsize(fpath)
            except OSError:
                fsize = 0
            _append_item(self._build_single_item(parent_dir, fname, fpath, fsize))

        if progress_callback:
            progress_callback(len(discovered), "")
        return discovered

    def analyze_source(self, source_path: str) -> Dict[str, Any]:
        """
        Backwards-compatible single-source inspection for a selected file or directory.
        If a single frame of an image sequence is selected, discovers the full sequence in that folder.
        """
        if not source_path or not os.path.exists(source_path):
            return {"valid": False, "error": "Source path does not exist."}

        items = self.discover_media_sources([source_path], recursive=False, probe_metadata=True)
        if not items:
            return {"valid": False, "error": "No supported media or 3D asset files found."}
        return items[0]

    # ------------------------------------------------------------------
    # SMART AUTO-DETECTION (SEQ, SHOT, CATEGORY, IDENTIFIER, VARIATION, VERSION)
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_source_stem(source_info: Dict[str, Any]) -> str:
        """Return filename stem stripped of extension and sequence frame pattern."""
        display = str(source_info.get("display_name") or "").strip()
        if not display:
            files = source_info.get("files") or []
            display = os.path.basename(files[0]) if files else ""
        stem, _ = _split_media_ext(display)
        if source_info.get("is_sequence"):
            stem = re.sub(r"[._](?:#+|\d{3,6})$", "", stem)
        return stem.strip("._- ")

    @staticmethod
    def _ancestor_folder_names(source_dir: str, max_depth: int = 4) -> List[str]:
        """Return up to `max_depth` parent folder basenames starting from closest folder."""
        out: List[str] = []
        cur = os.path.normpath(source_dir) if source_dir else ""
        for _ in range(max_depth):
            if not cur:
                break
            base = os.path.basename(cur)
            if not base or base.endswith(":"):
                break
            out.append(base)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return out

    @staticmethod
    def _extract_version_from_text(text: str) -> str:
        """Extract the last version token (v### / ver###) from `text` and normalize to 'v####'."""
        if not text:
            return ""
        matches = list(_VERSION_TOKEN_RE.finditer(text))
        if not matches:
            return ""
        return normalize_version_str(matches[-1].group(1))

    @classmethod
    def _match_existing_shot_in_text(
        cls,
        text: str,
        existing_shot_specs: List[Tuple[str, str, str, re.Pattern]],
    ) -> Optional[Tuple[str, str]]:
        if not text:
            return None
        for seq_canon, shot_canon, _sid_canon, pat in existing_shot_specs:
            if pat.search(text):
                return seq_canon, shot_canon
        return None

    @classmethod
    def _match_existing_seq_in_text(
        cls,
        text: str,
        existing_seq_pats: List[Tuple[str, re.Pattern]],
    ) -> Optional[Tuple[str, str]]:
        if not text:
            return None
        for seq_canon, pat in existing_seq_pats:
            m = pat.search(text)
            if m:
                shot_raw = m.group(1)
                return seq_canon, format_shot_id("", shot_raw)
        return None

    @classmethod
    def _match_generic_seq_shot(cls, text: str) -> Optional[Tuple[str, str]]:
        if not text:
            return None
        cleaned = _DATE_PREFIX_RE.sub("", text.strip())
        # Priority 1: explicit SH / SHOT token (e.g. EP01_SH020)
        for m in _SH_TOKEN_SHOT_RE.finditer(cleaned):
            seq_tok, shot_tok = m.group(1), m.group(2)
            if _VERSION_ONLY_RE.match(seq_tok):
                continue
            if seq_tok.lower() in _NOISE_TOKENS or seq_tok.lower() in _CONTAINER_FOLDER_NAMES:
                continue
            return seq_tok, shot_tok

        # Priority 2: standard SEQ_0010 / SEQ-0010A
        for m in _GENERIC_SHOT_RE.finditer(cleaned):
            seq_tok, shot_tok = m.group(1), m.group(2)
            if _VERSION_ONLY_RE.match(seq_tok):
                continue
            low_seq = seq_tok.lower()
            if low_seq in _NOISE_TOKENS or low_seq in _CONTAINER_FOLDER_NAMES:
                continue
            if low_seq in _MEDIA_IDENTIFIER_ALIASES or low_seq in _ASSET_IDENTIFIER_ALIASES or low_seq in _VARIATION_ROOT_TOKENS:
                continue
            return seq_tok, format_shot_id("", shot_tok)
        return None

    @classmethod
    def _extract_identifier_and_variation(
        cls,
        stem: str,
        folders: List[str],
        seq: str,
        shot: str,
        category: str,
        ext: str,
    ) -> Tuple[str, str]:
        """
        Extract (identifier, variation) from filename stem and ancestor folder names.
        Handles comp + matte deliveries (e.g. R01_0010_comp_v0003_matte, R01_0010_comp_matte_v0003,
        R01_0010_comp_v0003_matte_hair, comp_v0003/matte/frame.1001.exr, standalone matte).
        """
        alias_map = _ASSET_IDENTIFIER_ALIASES if category == "assets" else _MEDIA_IDENTIFIER_ALIASES

        def _strip_matched_seq_shot_and_ver(raw_text: str) -> List[str]:
            work = raw_text or ""
            # Remove leading date prefix
            work = _DATE_PREFIX_RE.sub("", work)
            # Remove matched seq + shot span (and any show prefix right before seq)
            if seq and shot:
                shot_digits = shot.lstrip("0") or "0"
                shot_alt = f"(?:0*{re.escape(shot_digits)}|{re.escape(shot)})"
                span_pat = re.compile(
                    rf"(?:^|[._\-\s]){re.escape(seq)}[-_]{shot_alt}(?=$|[._\-\s])",
                    re.IGNORECASE,
                )
                m_span = span_pat.search(work)
                if m_span:
                    # Keep only tokens AFTER the shot code (leading tokens are show/date prefixes)
                    work = work[m_span.end():]
            # Remove version tokens anywhere
            work = _VERSION_TOKEN_RE.sub("_", work)
            raw_tokens = [t for t in re.split(r"[._\-\s]+", work) if t]
            out_toks: List[str] = []
            for t in raw_tokens:
                tl = t.lower()
                if tl in _NOISE_TOKENS or _NOISE_TOKEN_RE.match(tl):
                    continue
                if seq and tl == seq.lower():
                    continue
                if shot and (tl == shot.lower() or (shot.isdigit() and tl.isdigit() and int(tl) == int(shot))):
                    continue
                if _VERSION_ONLY_RE.match(tl):
                    continue
                out_toks.append(t)
            return out_toks

        def _split_ident_and_var(tokens: List[str], allow_unknown_fallback: bool = True) -> Tuple[str, str]:
            if not tokens:
                return "", ""
            lows = [t.lower() for t in tokens]

            # Check if a compound alias like clean_plate appears
            if len(lows) >= 2 and f"{lows[0]}_{lows[1]}" in alias_map:
                ident_cand = alias_map[f"{lows[0]}_{lows[1]}"]
                rest = tokens[2:]
                if rest and rest[0].lower() in _VARIATION_ROOT_TOKENS:
                    return ident_cand, sanitize_path_token("_".join(r.lower() for r in rest[:3]))
                return ident_cand, ""

            # Locate first variation root token (e.g. 'matte', 'alpha', 'qc', 'slated', 'crypto', 'beauty')
            var_idx = -1
            for i, tl in enumerate(lows):
                if tl in _VARIATION_ROOT_TOKENS or tl.startswith("matte"):
                    var_idx = i
                    break

            if var_idx > 0:
                # Parent identifier precedes variation (e.g. ['comp', 'matte', 'hair'] -> ident='comp', var='matte_hair')
                parent_toks = tokens[:var_idx]
                var_toks = tokens[var_idx:]
                first_low = parent_toks[0].lower()
                if first_low in alias_map:
                    parent_ident = alias_map[first_low]
                    if len(parent_toks) > 1:
                        extra = "_".join(p.lower() for p in parent_toks[1:2])
                        parent_ident = sanitize_path_token(f"{parent_ident}_{extra}")
                elif allow_unknown_fallback:
                    parent_ident = sanitize_path_token("_".join(p.lower() for p in parent_toks[:2]))
                else:
                    parent_ident = ""
                var_name = sanitize_path_token("_".join(v.lower() for v in var_toks[:3]))
                # Normalize 'slate' -> 'slated', 'mat' -> 'matte'
                if var_name == "slate":
                    var_name = "slated"
                elif var_name == "mat":
                    var_name = "matte"
                return parent_ident, var_name

            if var_idx == 0:
                # Variation token appears FIRST (e.g. standalone 'matte' or 'matte_hair' in filename)
                var_name = sanitize_path_token("_".join(v.lower() for v in tokens[:3]))
                if var_name == "slate":
                    var_name = "slated"
                elif var_name == "mat":
                    var_name = "matte"
                return "", var_name

            # No variation token: map first known alias or clean remainder
            for i, tl in enumerate(lows):
                if tl in alias_map:
                    mapped = alias_map[tl]
                    if i + 1 < len(tokens) and len(tokens[i + 1]) <= 16 and not tokens[i + 1].isdigit():
                        nxt_low = lows[i + 1]
                        if nxt_low not in _NOISE_TOKENS and nxt_low not in alias_map:
                            return sanitize_path_token(f"{mapped}_{nxt_low}"), ""
                    return mapped, ""

            if not allow_unknown_fallback:
                return "", ""

            # Fallback: descriptive remainder token if concise and alphabetic (skip camera reel / generic frame names)
            first = tokens[0]
            if (
                re.match(r"^[A-Za-z][A-Za-z0-9]{1,14}$", first)
                and first.lower() not in _GENERIC_STEM_NOISE
                and not _CAMERA_REEL_TOKEN_RE.match(first)
            ):
                if (
                    len(tokens) >= 2
                    and re.match(r"^[A-Za-z][A-Za-z0-9]{1,12}$", tokens[1])
                    and tokens[1].lower() not in _GENERIC_STEM_NOISE
                    and not _CAMERA_REEL_TOKEN_RE.match(tokens[1])
                ):
                    return sanitize_path_token(f"{first.lower()}_{tokens[1].lower()}"), ""
                return sanitize_path_token(first.lower()), ""
            return "", ""

        # Step 1: Parse filename stem
        stem_tokens = _strip_matched_seq_shot_and_ver(stem)
        ident, var = _split_ident_and_var(stem_tokens, allow_unknown_fallback=True)

        # Step 2: Inspect parent folders (closest first) for missing identifier or variation (known aliases only)
        folder_ident = ""
        folder_var = ""
        for idx, fld in enumerate(folders):
            fl = fld.lower()
            if fl in _CONTAINER_FOLDER_NAMES or _VERSION_ONLY_RE.match(fl):
                continue
            if seq and fl == seq.lower():
                continue
            if shot and (fl == shot.lower() or (shot.isdigit() and fl.isdigit() and int(fl) == int(shot))):
                continue
            f_tokens = _strip_matched_seq_shot_and_ver(fld)
            fi, fv = _split_ident_and_var(f_tokens, allow_unknown_fallback=False)
            # Closest folder literally matching a variation (e.g. comp_v0003/matte/frame.1001.exr)
            if idx == 0 and not folder_var and fv:
                folder_var = fv
                if fi and not folder_ident:
                    folder_ident = fi
                continue
            if not folder_ident and fi:
                folder_ident = fi
            elif not folder_ident and idx <= 1 and fl in alias_map:
                folder_ident = alias_map[fl]

        # Combine stem and folder detections
        if not ident and var:
            # e.g. filename had 'matte' and parent folder had 'comp_v0003' -> ident='comp', var='matte'
            if folder_ident and folder_ident != var:
                ident = folder_ident
            else:
                # Truly standalone matte (e.g. R01_0010_matte_v0001.exr)
                ident = var
                var = ""
        else:
            if not ident and folder_ident:
                ident = folder_ident
            if not var and folder_var:
                if ident and ident.lower() != folder_var.lower():
                    var = folder_var
                elif not ident:
                    ident = folder_var

        # Step 3: Default fallback by category & extension
        if not ident:
            if category == "assets":
                ext_defaults = {
                    ".cube": "lut",
                    ".3dl": "lut",
                    ".vdb": "vdb",
                    ".abc": "abc",
                    ".usd": "usd",
                    ".usda": "usd",
                    ".usdc": "usd",
                    ".usdz": "usd",
                    ".fbx": "fbx",
                }
                ident = ext_defaults.get(ext.lower(), "geo")
            else:
                ident = "plate"

        return sanitize_path_token(ident) or "plate", sanitize_path_token(var)

    def detect_ingest_metadata(
        self,
        source_info: Dict[str, Any],
        existing_shot_ids: Optional[Sequence[str]] = None,
        existing_sequences: Optional[Sequence[str]] = None,
        default_shot_id: str = "",
    ) -> Dict[str, Any]:
        """
        Auto-detect Seq, Shot, Category, Identifier, Variation, and Version from
        filename stem, ancestor folders, and current project's known shots & sequences.
        """
        stem = self._clean_source_stem(source_info)
        source_dir = str(source_info.get("source_dir") or "")
        ext = str(source_info.get("ext") or "").lower()
        folders = self._ancestor_folder_names(source_dir, max_depth=6)

        # 1. Category
        asset_exts = {e.lower() for e in ASSET_3D_EXTENSIONS}
        if ext in asset_exts or source_info.get("suggested_category") == "assets":
            category = "assets"
        elif any(f.lower() in ("assets", "caches", "3d") for f in folders):
            category = "assets"
        else:
            category = "media"

        # 2. Version (stem first, then closest parent folders)
        version = self._extract_version_from_text(stem)
        if not version:
            for fld in folders[:3]:
                version = self._extract_version_from_text(fld)
                if version:
                    break
        version_detected = bool(version)

        # Build lookup structures for existing project shots and sequences
        existing_shot_set: Set[str] = set()
        existing_shot_specs: List[Tuple[str, str, str, re.Pattern]] = []
        seq_set_from_shots: Dict[str, str] = {}

        for raw_sid in sorted(set(existing_shot_ids or []), key=len, reverse=True):
            s_seq, s_shot = split_shot_id(raw_sid)
            if not s_seq or not s_shot:
                continue
            canon_sid = format_shot_id(s_seq, s_shot)
            existing_shot_set.add(canon_sid.lower())
            seq_set_from_shots.setdefault(s_seq.lower(), s_seq)
            if s_shot.isdigit():
                stripped = s_shot.lstrip("0") or "0"
                shot_pat = rf"0*{re.escape(stripped)}"
            else:
                shot_pat = re.escape(s_shot)
            pat = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(s_seq)}[-_]{shot_pat}(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
            existing_shot_specs.append((s_seq, format_shot_id("", s_shot), canon_sid, pat))

        for raw_seq in (existing_sequences or []):
            sq = str(raw_seq or "").strip()
            if sq:
                seq_set_from_shots.setdefault(sq.lower(), sq)

        existing_seq_pats: List[Tuple[str, re.Pattern]] = []
        for sq_canon in sorted(seq_set_from_shots.values(), key=len, reverse=True):
            pat = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(sq_canon)}[-_]((?:SH|SHOT)\d{{2,5}}[A-Za-z]?|\d{{2,5}}[A-Za-z]?)(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
            existing_seq_pats.append((sq_canon, pat))

        # 3. Seq & Shot detection cascade
        seq = ""
        shot = ""
        detection_source = "none"

        # Tier 1: Exact match against existing project shots (filename first, then parent folders)
        hit = self._match_existing_shot_in_text(stem, existing_shot_specs)
        if hit:
            seq, shot = hit
            detection_source = "existing_shot"
        else:
            for fld in folders:
                hit = self._match_existing_shot_in_text(fld, existing_shot_specs)
                if hit:
                    seq, shot = hit
                    detection_source = "existing_shot"
                    break

        # Tier 1b: Folder hierarchy <known_seq>/<known_shot>
        if not seq and len(folders) >= 2:
            for idx in range(len(folders) - 1):
                child_f = folders[idx]
                parent_f = folders[idx + 1]
                if parent_f.lower() in seq_set_from_shots and _FOLDER_SHOT_RE.match(child_f):
                    seq = seq_set_from_shots[parent_f.lower()]
                    shot = format_shot_id("", child_f)
                    cand_sid = format_shot_id(seq, shot)
                    detection_source = "existing_shot" if cand_sid.lower() in existing_shot_set else "existing_seq"
                    break

        # Tier 2: Existing project sequence prefix in filename or folders
        if not seq and existing_seq_pats:
            hit = self._match_existing_seq_in_text(stem, existing_seq_pats)
            if hit:
                seq, shot = hit
                detection_source = "existing_seq"
            else:
                for fld in folders:
                    hit = self._match_existing_seq_in_text(fld, existing_seq_pats)
                    if hit:
                        seq, shot = hit
                        detection_source = "existing_seq"
                        break

        # Tier 3: Generic VFX SEQ_SHOT pattern in filename stem
        if not seq:
            hit = self._match_generic_seq_shot(stem)
            if hit:
                seq, shot = hit
                detection_source = "filename"

        # Tier 4: Generic VFX pattern or <SEQ>/<SHOT> folder hierarchy in parent directories
        if not seq:
            for fld in folders:
                hit = self._match_generic_seq_shot(fld)
                if hit:
                    seq, shot = hit
                    detection_source = "folder"
                    break
        if not seq and len(folders) >= 2:
            for idx in range(len(folders) - 1):
                child_f = folders[idx]
                parent_f = folders[idx + 1]
                if (
                    _FOLDER_SHOT_RE.match(child_f)
                    and _looks_like_pure_seq_code(parent_f)
                    and parent_f.lower() not in _CONTAINER_FOLDER_NAMES
                    and parent_f.lower() not in _MEDIA_IDENTIFIER_ALIASES
                    and parent_f.lower() not in _VARIATION_ROOT_TOKENS
                    and not _VERSION_ONLY_RE.match(parent_f)
                ):
                    seq = parent_f
                    shot = format_shot_id("", child_f)
                    detection_source = "folder"
                    break

        shot_detected = bool(seq and shot)

        # Tier 5: Fallback shot ID (e.g. hovered row or selected shot)
        if not shot_detected and default_shot_id:
            fb_seq, fb_shot = split_shot_id(default_shot_id)
            if fb_seq and fb_shot:
                seq = fb_seq
                shot = format_shot_id("", fb_shot)
                detection_source = "fallback"

        seq = sanitize_path_token(seq)
        shot = sanitize_path_token(shot)
        shot_id = format_shot_id(seq, shot) if (seq and shot) else ""
        is_new_shot = bool(shot_id) and (shot_id.lower() not in existing_shot_set)

        # 4. Identifier & Variation
        identifier, variation = self._extract_identifier_and_variation(
            stem=stem,
            folders=folders,
            seq=seq,
            shot=shot,
            category=category,
            ext=ext,
        )

        return {
            "seq": seq,
            "shot": shot,
            "shot_id": shot_id,
            "category": category,
            "identifier": identifier,
            "variation": variation,
            "version": version,
            "version_detected": version_detected,
            "shot_detected": shot_detected,
            "is_new_shot": is_new_shot,
            "detection_source": detection_source,
        }

    # ------------------------------------------------------------------
    # OUTPUT PATH & FILENAME PREVIEW HELPER
    # ------------------------------------------------------------------

    @staticmethod
    def build_target_dir(
        vfx_root: str,
        seq: str,
        shot: str,
        category: str = "media",
        identifier: str = "plate",
        version: str = "v0001",
        variation: str = "",
    ) -> str:
        """Compute canonical destination folder <vfx_root>/<seq>/<shot>/<cat>/<ident>/<ver>[/<variation>]."""
        s_seq = sanitize_path_token(seq)
        s_shot = sanitize_path_token(shot)
        s_ident = sanitize_path_token(identifier) or "plate"
        s_ver = normalize_version_str(version)
        s_var = sanitize_path_token(variation)
        cat_folder = "assets" if category == "assets" else "media"
        parts = [vfx_root, s_seq, s_shot, cat_folder, s_ident, s_ver]
        if s_var:
            parts.append(s_var)
        return os.path.normpath(os.path.join(*parts))

    @staticmethod
    def build_output_stem(
        seq: str,
        shot: str,
        identifier: str,
        version: str,
        variation: str = "",
        source_info: Optional[Dict[str, Any]] = None,
        naming_mode: str = "pipeline",
        custom_base_name: str = "",
    ) -> str:
        """Return the base output filename stem (without frame pattern or extension)."""
        ext = str((source_info or {}).get("ext") or "")
        if custom_base_name:
            cleaned = sanitize_filename_stem(custom_base_name, ext=ext)
            if cleaned:
                return cleaned
        if naming_mode in ("original", "keep_original") and source_info:
            display = str(source_info.get("display_name") or "")
            stem, _ = _split_media_ext(display)
            if source_info.get("is_sequence"):
                stem = re.sub(r"[._](?:#+|\d{3,6})$", "", stem)
            if stem:
                return stem
        norm_id = format_shot_id(sanitize_path_token(seq), sanitize_path_token(shot))
        s_ident = sanitize_path_token(identifier) or "plate"
        s_ver = normalize_version_str(version)
        s_var = sanitize_path_token(variation)
        if s_var:
            return f"{norm_id}_{s_ident}_{s_var}_{s_ver}" if norm_id else f"{s_ident}_{s_var}_{s_ver}"
        return f"{norm_id}_{s_ident}_{s_ver}" if norm_id else f"{s_ident}_{s_ver}"

    @classmethod
    def build_output_display_name(
        cls,
        seq: str,
        shot: str,
        identifier: str,
        version: str,
        variation: str = "",
        source_info: Optional[Dict[str, Any]] = None,
        naming_mode: str = "pipeline",
        custom_base_name: str = "",
    ) -> str:
        """Return human-readable preview of the target filename/pattern (e.g. R01_0010_comp_v0001.####.exr)."""
        info = source_info or {}
        ext = str(info.get("ext") or "")
        is_seq = bool(info.get("is_sequence", False))
        if naming_mode in ("original", "keep_original") and not custom_base_name and info.get("display_name"):
            return str(info["display_name"])
        stem = cls.build_output_stem(
            seq=seq,
            shot=shot,
            identifier=identifier,
            version=version,
            variation=variation,
            source_info=info,
            naming_mode=naming_mode,
            custom_base_name=custom_base_name,
        )
        if is_seq:
            pad = max(4, int(info.get("padding") or 4))
            return f"{stem}.{'#' * pad}{ext}"
        return f"{stem}{ext}"

    # ------------------------------------------------------------------
    # FILE COPY & SAFE INGEST EXECUTION
    # ------------------------------------------------------------------

    @staticmethod
    def _copy_file_chunked(
        src_path: str,
        dst_path: str,
        cancel_check: Optional[Callable[[], bool]] = None,
        on_chunk: Optional[Callable[[int], None]] = None,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> bool:
        """
        Copy a file in chunks so progress can be reported mid-file and large copies can be
        cancelled immediately without leaving partial destination files behind.
        Returns False if cancelled, True on completion.
        """
        try:
            with open(src_path, "rb") as fsrc, open(dst_path, "wb") as fdst:
                while True:
                    if cancel_check and cancel_check():
                        break
                    buf = fsrc.read(chunk_size)
                    if not buf:
                        break
                    fdst.write(buf)
                    if on_chunk:
                        on_chunk(len(buf))
            if cancel_check and cancel_check():
                try:
                    if os.path.exists(dst_path):
                        os.remove(dst_path)
                except OSError:
                    pass
                return False
            try:
                shutil.copystat(src_path, dst_path)
            except OSError:
                pass
            return True
        except Exception:
            try:
                if os.path.exists(dst_path):
                    os.remove(dst_path)
            except OSError:
                pass
            raise

    @staticmethod
    def _clean_stale_target_files(target_dir: str) -> None:
        """
        Remove stale direct files inside `target_dir` before an explicit overwrite.
        NEVER removes child variation subdirectories (e.g. matte/, qc/, slated/) or media.meta.json.
        """
        if not target_dir or not os.path.isdir(target_dir):
            return
        try:
            with os.scandir(target_dir) as it:
                for entry in it:
                    try:
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    if entry.name.lower() == MEDIA_META_FILENAME.lower():
                        continue
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    @staticmethod
    def _cleanup_cancelled_files(written_paths: List[str], target_dir: str, created_dir: bool) -> None:
        for p in written_paths:
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        if created_dir and target_dir and os.path.isdir(target_dir):
            try:
                if not os.listdir(target_dir):
                    os.rmdir(target_dir)
            except OSError:
                pass

    def ingest_to_shot(
        self,
        vfx_root: str,
        seq: str,
        shot: str,
        source_info: Dict[str, Any],
        category: str = "media",
        identifier: str = "plate",
        version: str = "v0001",
        mode: str = "copy_rename",
        renumber_to_start_frame: bool = True,
        target_start_frame: int = DEFAULT_START_FRAME,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        variation: str = "",
        custom_base_name: str = "",
        clean_target_on_overwrite: bool = False,
        write_metadata: bool = True,
        artist: str = "",
    ) -> Tuple[bool, str, str]:
        """
        Executes media/asset ingestion into the target shot folder (or nested variation subfolder).
        Returns (success, message, target_dir).
        """
        if not source_info.get("valid"):
            return False, source_info.get("error", "Invalid source media."), ""

        seq = sanitize_path_token(seq)
        shot = sanitize_path_token(shot)
        if not seq or not shot:
            return False, "Valid Sequence and Shot are required.", ""

        identifier = sanitize_path_token(identifier) or "plate"
        version = normalize_version_str(version)
        variation = sanitize_path_token(variation)
        cat_folder = "assets" if category == "assets" else "media"
        target_dir = self.build_target_dir(
            vfx_root=vfx_root,
            seq=seq,
            shot=shot,
            category=cat_folder,
            identifier=identifier,
            version=version,
            variation=variation,
        )

        written_paths: List[str] = []
        created_dir = not os.path.isdir(target_dir)

        try:
            files: List[str] = list(source_info.get("files") or [])
            frames: List[int] = list(source_info.get("frames") or [])
            is_seq: bool = bool(source_info.get("is_sequence", False))
            ext: str = str(source_info.get("ext") or ".exr")
            pad: int = max(4, int(source_info.get("padding") or 4))

            existing_pairs: List[Tuple[int, str]] = [
                (idx, f) for idx, f in enumerate(files) if os.path.isfile(f)
            ]
            if not existing_pairs:
                return False, "No existing source files to ingest.", ""
            if cancel_check and cancel_check():
                return False, "Ingestion cancelled.", ""

            # Guard against cleaning target_dir if source files already live directly inside target_dir
            src_dir = str(source_info.get("source_dir") or os.path.dirname(existing_pairs[0][1]))
            same_dir = os.path.isdir(target_dir) and _is_same_file(src_dir, target_dir)

            os.makedirs(target_dir, exist_ok=True)
            if clean_target_on_overwrite and not same_dir:
                self._clean_stale_target_files(target_dir)

            total = len(existing_pairs)
            total_bytes = 0
            for _, f in existing_pairs:
                try:
                    total_bytes += os.path.getsize(f)
                except OSError:
                    pass
            copied_bytes = 0
            last_permille = -1

            def _emit_byte_progress(dst_name: str, file_idx: int) -> None:
                nonlocal last_permille
                if not progress_callback:
                    return
                if total_bytes > 0:
                    permille = min(1000, int((copied_bytes * 1000) // total_bytes))
                    if permille != last_permille:
                        last_permille = permille
                        pct = permille // 10
                        if total > 1:
                            label = f"Copying {file_idx + 1}/{total}: {dst_name} ({pct}%)"
                        else:
                            label = f"Copying {dst_name} ({pct}%)"
                        progress_callback(permille, 1000, label)
                elif file_idx % 5 == 0 or file_idx == total - 1:
                    progress_callback(file_idx + 1, max(1, total), dst_name)

            norm_id = format_shot_id(seq, shot)
            keep_original = mode in ("copy_original", "hardlink_original") and not custom_base_name
            try_hardlink = mode in ("hardlink", "hardlink_original")
            base_name = self.build_output_stem(
                seq=seq,
                shot=shot,
                identifier=identifier,
                version=version,
                variation=variation,
                source_info=source_info,
                naming_mode="original" if keep_original else "pipeline",
                custom_base_name=custom_base_name,
            )

            first_orig_frame = frames[0] if frames else target_start_frame
            hardlinked_files = 0
            copied_files = 0
            skipped_same_files = 0

            for seq_pos, (orig_idx, src_file) in enumerate(existing_pairs):
                if cancel_check and cancel_check():
                    self._cleanup_cancelled_files(written_paths, target_dir, created_dir)
                    return False, "Ingestion cancelled.", os.path.normpath(target_dir)

                if keep_original:
                    dst_name = os.path.basename(src_file)
                elif is_seq:
                    orig_frame = frames[orig_idx] if orig_idx < len(frames) else (first_orig_frame + orig_idx)
                    if renumber_to_start_frame:
                        # Preserve missing-frame timing offsets!
                        frame_num = int(target_start_frame) + (orig_frame - first_orig_frame)
                    else:
                        frame_num = orig_frame
                    dst_name = f"{base_name}.{frame_num:0{pad}d}{ext}"
                else:
                    dst_name = f"{base_name}{ext}"

                dst_path = os.path.join(target_dir, dst_name)

                # Safety guard: NEVER delete/overwrite when source and destination are the same file!
                if os.path.exists(dst_path):
                    if _is_same_file(src_file, dst_path):
                        skipped_same_files += 1
                        try:
                            copied_bytes += os.path.getsize(src_file)
                        except OSError:
                            pass
                        continue
                    os.remove(dst_path)

                used_hardlink = False
                if try_hardlink:
                    try:
                        os.link(src_file, dst_path)
                        used_hardlink = True
                    except OSError:
                        used_hardlink = False

                if used_hardlink:
                    hardlinked_files += 1
                    written_paths.append(dst_path)
                    try:
                        copied_bytes += os.path.getsize(src_file)
                    except OSError:
                        pass
                    if progress_callback and (seq_pos % 5 == 0 or seq_pos == total - 1):
                        if total_bytes > 0:
                            permille = min(1000, int((copied_bytes * 1000) // total_bytes))
                            progress_callback(permille, 1000, f"Hardlinking {seq_pos + 1}/{total}: {dst_name}")
                        else:
                            progress_callback(seq_pos + 1, max(1, total), dst_name)
                else:
                    def _on_chunk(n_bytes: int, _name: str = dst_name, _idx: int = seq_pos) -> None:
                        nonlocal copied_bytes
                        copied_bytes += n_bytes
                        _emit_byte_progress(_name, _idx)

                    ok_copy = self._copy_file_chunked(
                        src_file,
                        dst_path,
                        cancel_check=cancel_check,
                        on_chunk=_on_chunk,
                    )
                    if not ok_copy:
                        self._cleanup_cancelled_files(written_paths, target_dir, created_dir)
                        return False, "Ingestion cancelled.", os.path.normpath(target_dir)
                    copied_files += 1
                    written_paths.append(dst_path)
                    _emit_byte_progress(dst_name, seq_pos)

            # Write Dropbox-safe portable media.meta.json (no source_path / local drive paths)
            if write_metadata:
                effective_method = (
                    "hardlink"
                    if (hardlinked_files > 0 and copied_files == 0)
                    else ("copy" if copied_files > 0 else ("hardlink" if try_hardlink else "copy"))
                )
                meta_updates: Dict[str, Any] = {
                    "shot_id": norm_id,
                    "category": cat_folder,
                    "identifier": identifier,
                    "version": version,
                    "variation": variation,
                    "original_name": str(source_info.get("display_name") or ""),
                    "ingest_method": effective_method,
                    "artist": (artist or get_default_artist_name()).strip(),
                }
                if source_info.get("resolution"):
                    meta_updates["resolution"] = str(source_info["resolution"])
                if float(source_info.get("fps") or 0.0) > 0.0:
                    meta_updates["fps"] = float(source_info["fps"])
                ProjectRepository().update_media_metadata(target_dir, **meta_updates)

            # Build accurate completion summary
            loc_tag = f"{cat_folder}/{identifier}/{version}" + (f"/{variation}" if variation else "")
            if skipped_same_files == total:
                return True, f"Already at destination ({total} file(s)) in {norm_id} [{loc_tag}]", os.path.normpath(target_dir)
            if try_hardlink and copied_files > 0 and hardlinked_files == 0:
                method_label = "Copied (cross-drive hardlink fallback)"
            elif try_hardlink and copied_files > 0:
                method_label = f"Hardlinked {hardlinked_files} + Copied {copied_files}"
            elif hardlinked_files > 0:
                method_label = "Hardlinked"
            else:
                method_label = "Copied"
            return (
                True,
                f"{method_label} {total} file(s) into {norm_id} [{loc_tag}]",
                os.path.normpath(target_dir),
            )
        except Exception as e:
            return False, f"Ingestion error: {e}", target_dir

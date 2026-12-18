import base64
import hashlib
import io
import json
import os
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import COMMON_FPS_PRESETS
from core.models import Artist, PropertyType, Shot, ShotProperty, format_fps_value, parse_fps_value
from core.timecode import normalize_shot_id

META_TIMEOUT = 30
PULL_TIMEOUT = 60
PUSH_TIMEOUT = 180
THUMB_BATCH_TIMEOUT = 90
THUMB_BATCH_SIZE = 8
THUMB_MAX_WIDTH = 240
PRESERVE_THUMBS_SCRIPT_VERSION = 5


def format_iso_timestamp(dt: Optional[datetime] = None) -> str:
    if dt is None:
        dt = datetime.now()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_timestamp(ts_str: str) -> Optional[datetime]:
    if not ts_str:
        return None
    ts_str = str(ts_str).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
    ):
        try:
            return datetime.strptime(ts_str, fmt)
        except ValueError:
            pass
    return None


def compare_timestamps(local_ts: str, remote_ts: str) -> str:
    dt_local = parse_timestamp(local_ts)
    dt_remote = parse_timestamp(remote_ts)

    if not dt_local and not dt_remote:
        return "IN_SYNC"
    if not dt_remote and dt_local:
        return "LOCAL_NEWER"
    if not dt_local and dt_remote:
        return "REMOTE_NEWER"

    diff_seconds = (dt_local - dt_remote).total_seconds()
    if abs(diff_seconds) <= 3:
        return "IN_SYNC"
    return "LOCAL_NEWER" if diff_seconds > 0 else "REMOTE_NEWER"


def build_column_schema(
    shot_properties: Optional[List[ShotProperty]] = None,
    artists: Optional[List[Artist]] = None,
    shots: Optional[List[Shot]] = None,
) -> Dict[str, Any]:
    """
    Build Google Sheets interactive table schema keyed by Sheet column header name
    ('Status', 'Assign', and custom ShotProperty display names) with dropdown options
    and badge colors derived from project Shot Properties & Artists.
    """
    schema: Dict[str, Any] = {}
    all_shots = list(shots or [])
    all_artists = list(artists or [])
    active_artists = [a for a in all_artists if a.active] or all_artists

    def _dedup_options(raw_opts: List[Dict[str, str]]) -> List[Dict[str, str]]:
        seen = set()
        out: List[Dict[str, str]] = []
        for item in raw_opts:
            nm = str(item.get("name") or "").strip()
            if not nm or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            out.append({"name": nm, "color": str(item.get("color") or "").strip()})
        return out

    for prop in shot_properties or []:
        if prop.builtin and prop.key == "status":
            col_name = "Status"
        elif prop.builtin and prop.key == "assign":
            col_name = "Assign"
        elif prop.builtin and prop.key == "fps":
            col_name = "FPS"
        else:
            col_name = (prop.name or "").strip()
        if not col_name:
            continue

        ptype = PropertyType.normalize(prop.prop_type)
        if ptype == PropertyType.FPS:
            opts = [{"name": format_fps_value(val), "color": ""} for _, val in COMMON_FPS_PRESETS]
            for s in all_shots:
                if s.fps > 0:
                    opts.append({"name": format_fps_value(s.fps), "color": ""})
            clean_opts = _dedup_options(opts)
            if clean_opts:
                schema[col_name] = {
                    "type": "select",
                    "options": clean_opts,
                    "allow_invalid": True,
                }
            continue

        if ptype == PropertyType.CHECKBOX:
            schema[col_name] = {"type": "checkbox"}
            continue

        if ptype == PropertyType.PEOPLE:
            opts = [{"name": a.name, "color": a.color or ""} for a in active_artists if a.name]
            for s in all_shots:
                raw_val = s.assign if col_name == "Assign" else s.custom_fields.get(col_name, "")
                for part in str(raw_val or "").split(","):
                    part_clean = part.strip()
                    if part_clean:
                        opts.append({"name": part_clean, "color": ""})
            clean_opts = _dedup_options(opts)
            if clean_opts:
                schema[col_name] = {
                    "type": "people",
                    "options": clean_opts,
                    "allow_invalid": True,
                }
            continue

        if ptype in PropertyType.OPTION_BASED:
            opts = [{"name": o.name, "color": o.color or ""} for o in prop.options if o.name]
            for s in all_shots:
                raw_val = s.status if col_name == "Status" else s.custom_fields.get(col_name, "")
                if ptype == PropertyType.MULTI_SELECT:
                    parts = [p.strip() for p in str(raw_val or "").split(",") if p.strip()]
                else:
                    val_clean = str(raw_val or "").strip()
                    parts = [val_clean] if val_clean else []
                for part in parts:
                    opts.append({"name": part, "color": ""})
            clean_opts = _dedup_options(opts)
            if clean_opts:
                schema[col_name] = {
                    "type": ptype,
                    "options": clean_opts,
                    "allow_invalid": True,
                }

    return schema


def get_status_counts(shots: List[Shot]) -> Dict[str, int]:
    counts = {
        "total": len(shots),
        "approved": 0,
        "wip": 0,
        "review": 0,
        "pending": 0,
        "omit": 0,
    }
    for s in shots:
        st = (s.status or "").strip().lower()
        if "appr" in st:
            counts["approved"] += 1
        elif "wip" in st:
            counts["wip"] += 1
        elif "rev" in st:
            counts["review"] += 1
        elif "omit" in st:
            counts["omit"] += 1
        else:
            counts["pending"] += 1
    return counts


def _encode_thumbnail_for_sheet(path: str, max_width: int = THUMB_MAX_WIDTH) -> Tuple[str, str]:
    """
    Resize & optimize a shot thumbnail to a compact PNG for fast Apps Script upload.
    Returns (base64_str, sha1_12_hash). Falls back to raw file bytes if Pillow is unavailable.
    """
    raw_bytes = b""
    try:
        from PIL import Image

        with Image.open(path) as img:
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            elif img.mode == "RGBA":
                bg = Image.new("RGB", img.size, (25, 25, 25))
                bg.paste(img, mask=img.split()[-1])
                img = bg

            w, h = img.size
            if w > max_width and max_width > 0:
                new_h = max(1, int(round(h * (max_width / float(w)))))
                resample = getattr(Image, "Resampling", Image).LANCZOS
                img = img.resize((max_width, new_h), resample)

            try:
                pal = img.quantize(colors=256)
            except Exception:
                pal = img

            buf = io.BytesIO()
            pal.save(buf, format="PNG", optimize=True)
            raw_bytes = buf.getvalue()
    except Exception:
        with open(path, "rb") as f:
            raw_bytes = f.read()

    thumb_hash = hashlib.sha1(raw_bytes).hexdigest()[:12]
    return base64.b64encode(raw_bytes).decode("utf-8"), thumb_hash


def _parse_json_response(raw_bytes: bytes) -> Dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if text.startswith("<"):
        raise ValueError(
            "Google Sheet returned an HTML page instead of JSON. "
            "Verify the Web App is deployed with 'Who has access: Anyone' and the URL ends in /exec."
        )
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Unexpected non-object JSON response from Google Sheet.")
    return data


def _format_network_error(prefix: str, exc: Exception) -> str:
    import socket
    import urllib.error

    msg = str(exc)
    is_timeout = (
        isinstance(exc, (TimeoutError, socket.timeout))
        or (isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)))
        or "timed out" in msg.lower()
    )
    if is_timeout:
        return (
            f"{prefix}: {msg}\n\n"
            "Google Apps Script took too long to respond. "
            "If you have many shots/thumbnails, update your sheet's Apps Script to the latest version "
            "in Project Settings > Cloud Sync (Deploy > Manage deployments > Edit > New version) "
            "for fast batched uploads and thumbnail caching."
        )
    return f"{prefix}: {msg}"


class GoogleSheetSyncClient:
    """Client for communicating with the deployed Google Sheets Apps Script Webhook."""

    def __init__(self, webhook_url: str):
        self.webhook_url = (webhook_url or "").strip()

    def is_configured(self) -> bool:
        return bool(self.webhook_url and self.webhook_url.startswith("http"))

    def _post_json(self, body: Dict[str, Any], timeout: int) -> Dict[str, Any]:
        import urllib.request

        req = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "VFXPipelineHub/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return _parse_json_response(response.read())

    def get_remote_meta(self, timeout: int = META_TIMEOUT) -> Tuple[bool, str, Dict[str, Any]]:
        if not self.is_configured():
            return False, "Google Sheet Webhook URL is not configured.", {}
        import urllib.request

        sep = "&" if "?" in self.webhook_url else "?"
        query_url = f"{self.webhook_url}{sep}action=get_meta"
        try:
            req = urllib.request.Request(
                query_url,
                headers={"User-Agent": "VFXPipelineHub/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = _parse_json_response(response.read())
                if payload.get("success"):
                    return True, "Metadata retrieved successfully.", payload
                return False, payload.get("error", "Error response from Google Sheet."), payload
        except Exception as e:
            return False, _format_network_error("Connection error", e), {}

    def pull_all_shots(self, timeout: int = PULL_TIMEOUT) -> Tuple[bool, str, List[Dict[str, Any]], Dict[str, Any]]:
        if not self.is_configured():
            return False, "Google Sheet Webhook URL is not configured.", [], {}
        import urllib.request

        sep = "&" if "?" in self.webhook_url else "?"
        query_url = f"{self.webhook_url}{sep}action=get_all"
        try:
            req = urllib.request.Request(
                query_url,
                headers={"User-Agent": "VFXPipelineHub/1.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = _parse_json_response(response.read())
                if payload.get("success"):
                    shots_data = payload.get("shots", [])
                    meta = {
                        "last_modified": payload.get("last_modified", ""),
                        "project": payload.get("project", ""),
                        "summary": payload.get("summary", {}),
                        "script_version": int(payload.get("script_version") or 1),
                    }
                    return True, f"Successfully pulled {len(shots_data)} shots from Google Sheet.", shots_data, meta
                return False, payload.get("error", "Failed to pull data from Google Sheet."), [], {}
        except Exception as e:
            return False, _format_network_error("Failed to connect to Google Sheet", e), [], {}

    def push_shots(
        self,
        project_name: str,
        shots: List[Shot],
        last_modified: Optional[str] = None,
        thumb_dir: Optional[str] = None,
        custom_field_names: Optional[List[str]] = None,
        column_schema: Optional[Dict[str, Any]] = None,
        remote_script_version: int = 1,
        on_progress: Optional[Callable[[str], None]] = None,
        timeout: int = PUSH_TIMEOUT,
        default_fps: float = 0.0,
        include_thumbnails: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        if not self.is_configured():
            return False, "Google Sheet Webhook URL is not configured.", {}
        if not last_modified:
            last_modified = format_iso_timestamp()

        builtin_lower = {h.lower() for h in Shot.EXCEL_HEADERS}
        if custom_field_names is not None:
            extra_cols: List[str] = [
                str(c).strip()
                for c in custom_field_names
                if str(c).strip() and str(c).strip().lower() not in builtin_lower
            ]
        else:
            extra_cols = []
            for s in shots:
                for k in s.custom_fields.keys():
                    if k not in extra_cols and str(k).strip().lower() not in builtin_lower:
                        extra_cols.append(k)

        summary = get_status_counts(shots)
        if on_progress:
            if include_thumbnails:
                on_progress(f"Preparing {len(shots)} shots & thumbnails...")
            else:
                on_progress(f"Preparing {len(shots)} shots...")

        shot_dicts: List[Dict[str, Any]] = []
        thumb_items: List[Dict[str, Any]] = []

        for s in shots:
            d = s.to_dict()
            eff_fps_str = format_fps_value(s.fps if s.fps > 0 else default_fps)
            d["fps"] = eff_fps_str
            d["FPS"] = eff_fps_str
            for col_name in extra_cols:
                d[col_name] = s.custom_fields.get(col_name, "")

            if include_thumbnails:
                t_file = s.thumb if (s.thumb and os.path.isfile(s.thumb)) else ""
                if not t_file and thumb_dir and s.shot_id:
                    candidate = os.path.join(thumb_dir, f"{s.shot_id}.png")
                    if os.path.isfile(candidate):
                        t_file = candidate

                if t_file and os.path.isfile(t_file):
                    try:
                        b64_data, thumb_hash = _encode_thumbnail_for_sheet(t_file)
                        thumb_items.append({
                            "shot_id": s.shot_id,
                            "thumb_b64": b64_data,
                            "thumb_hash": thumb_hash,
                        })
                    except Exception as e:
                        print(f"Warning: could not encode thumbnail for {s.shot_id}: {e}")

            shot_dicts.append(d)

        use_batched_thumbs = bool(include_thumbnails and remote_script_version >= 2 and thumb_items)
        preserve_thumbnails = not include_thumbnails

        if not use_batched_thumbs and thumb_items:
            thumb_by_id = {item["shot_id"]: item for item in thumb_items}
            for d in shot_dicts:
                item = thumb_by_id.get(d.get("shot_id", ""))
                if item:
                    d["thumb_b64"] = item["thumb_b64"]
                    d["thumb_hash"] = item["thumb_hash"]

        body: Dict[str, Any] = {
            "action": "push",
            "project_name": project_name,
            "last_modified": last_modified,
            "summary": summary,
            "headers": list(Shot.EXCEL_HEADERS) + extra_cols,
            "column_schema": column_schema or {},
            "shots": shot_dicts,
            "has_thumbnails": bool(thumb_items),
            "defer_thumbnails": use_batched_thumbs,
            "preserve_thumbnails": preserve_thumbnails,
        }

        if on_progress:
            if not include_thumbnails:
                on_progress(f"Pushing {len(shots)} shot rows to Google Sheet (data only)...")
            elif use_batched_thumbs:
                on_progress(f"Pushing {len(shots)} shot rows to Google Sheet...")
            else:
                on_progress(f"Pushing {len(shots)} shots to Google Sheet (this may take a moment)...")

        try:
            payload = self._post_json(body, timeout=timeout)
            if not payload.get("success"):
                return False, payload.get("error", "Push failed on Google Sheet."), payload
        except Exception as e:
            return False, _format_network_error("Failed to push to Google Sheet", e), {}

        # Follow up with chunked thumbnail batches when Apps Script v2+ is deployed
        if use_batched_thumbs:
            total_thumbs = len(thumb_items)
            uploaded_total = 0
            reused_total = 0
            drive_error = None

            for start in range(0, total_thumbs, THUMB_BATCH_SIZE):
                batch = thumb_items[start : start + THUMB_BATCH_SIZE]
                end = min(start + len(batch), total_thumbs)
                if on_progress:
                    on_progress(f"Syncing thumbnails ({start + 1}–{end} of {total_thumbs})...")

                batch_body = {
                    "action": "push_thumbs",
                    "project_name": project_name,
                    "thumbs": batch,
                }
                try:
                    t_payload = self._post_json(batch_body, timeout=THUMB_BATCH_TIMEOUT)
                    if not t_payload.get("success"):
                        drive_error = t_payload.get("error", "Thumbnail batch failed.")
                        break
                    uploaded_total += int(t_payload.get("thumbnails_uploaded") or 0)
                    reused_total += int(t_payload.get("thumbnails_reused") or 0)
                    if t_payload.get("drive_error"):
                        drive_error = t_payload.get("drive_error")
                        break
                except Exception as e:
                    drive_error = _format_network_error(
                        f"Thumbnail batch {start + 1}–{end} failed", e
                    )
                    break

            payload["thumbnails_uploaded"] = uploaded_total
            payload["thumbnails_reused"] = reused_total
            if drive_error:
                payload["drive_error"] = drive_error
            summary_parts = [f"Pushed {len(shots)} shots to Google Sheet."]
            if uploaded_total or reused_total:
                summary_parts.append(f"Thumbnails: {uploaded_total} uploaded, {reused_total} cached.")
            if drive_error:
                summary_parts.append("Thumbnail sync stopped early due to a Drive error.")
            return True, " ".join(summary_parts), payload

        if not include_thumbnails:
            preserved = int(payload.get("thumbnails_preserved") or 0)
            if preserved > 0:
                noun = "thumbnail" if preserved == 1 else "thumbnails"
                return (
                    True,
                    f"Pushed {len(shots)} shots to Google Sheet (data only; {preserved} {noun} preserved).",
                    payload,
                )
            return True, f"Pushed {len(shots)} shots to Google Sheet (data only).", payload

        return True, f"Pushed {len(shots)} shots to Google Sheet successfully.", payload


def smart_merge(
    local_shots: List[Shot],
    remote_shot_dicts: List[Dict[str, Any]],
    custom_field_names: Optional[List[str]] = None,
    default_fps: float = 0.0,
) -> List[Shot]:
    local_map = {normalize_shot_id(s.shot_id): s for s in local_shots}
    merged_list: List[Shot] = list(local_shots)
    known_custom = [str(c).strip() for c in (custom_field_names or []) if str(c).strip()]

    for r_data in remote_shot_dicts:
        raw_sid = r_data.get("shot_id") or r_data.get("Shot ID") or ""
        sid = normalize_shot_id(raw_sid)
        if not sid:
            continue
        r_cf = r_data.get("custom_fields")
        raw_r_fps = (
            r_data.get("fps")
            if r_data.get("fps") not in (None, "")
            else (
                r_data.get("FPS")
                if r_data.get("FPS") not in (None, "")
                else (r_cf.get("FPS") if isinstance(r_cf, dict) else "")
            )
        )
        r_fps = parse_fps_value(raw_r_fps)
        if sid in local_map:
            local_shot = local_map[sid]
            r_status = r_data.get("status") or r_data.get("Status")
            r_assign = r_data.get("assign") if "assign" in r_data else r_data.get("Assign")
            r_notes = r_data.get("notes") if "notes" in r_data else r_data.get("Notes")

            if r_status:
                local_shot.status = r_status
            if r_assign is not None:
                local_shot.assign = r_assign
            if r_notes is not None:
                local_shot.notes = r_notes
            if r_fps > 0.0:
                if local_shot.fps > 0.0 or default_fps <= 0.0 or abs(r_fps - float(default_fps)) > 1e-3:
                    local_shot.fps = r_fps
            if isinstance(r_cf, dict):
                for k, v in r_cf.items():
                    key = str(k).strip()
                    if key and key.lower() != "fps":
                        local_shot.custom_fields[key] = str(v)
            for cf_name in known_custom:
                if cf_name.lower() != "fps" and cf_name in r_data and r_data[cf_name] is not None:
                    local_shot.custom_fields[cf_name] = str(r_data[cf_name])
        else:
            new_shot = Shot.from_dict(r_data)
            for k in [ck for ck in new_shot.custom_fields.keys() if ck.strip().lower() == "fps"]:
                new_shot.custom_fields.pop(k, None)
            if r_fps > 0.0:
                if default_fps <= 0.0 or abs(r_fps - float(default_fps)) > 1e-3:
                    new_shot.fps = r_fps
                else:
                    new_shot.fps = 0.0
            if isinstance(r_cf, dict):
                for k, v in r_cf.items():
                    key = str(k).strip()
                    if key and key.lower() != "fps":
                        new_shot.custom_fields[key] = str(v)
            for cf_name in known_custom:
                if cf_name.lower() != "fps" and cf_name in r_data and r_data[cf_name] is not None:
                    new_shot.custom_fields[cf_name] = str(r_data[cf_name])
            local_map[normalize_shot_id(new_shot.shot_id) or sid] = new_shot
            merged_list.append(new_shot)

    return merged_list

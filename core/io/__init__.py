"""Lazy package exports for core.io (avoids importing Excel/HTTP stacks until actually used)."""

import importlib

_LAZY_EXPORTS = {
    "parse_edl_markers": ("core.io.edl", "parse_edl_markers"),
    "load_shots_from_csv": ("core.io.excel", "load_shots_from_csv"),
    "load_shots_from_excel": ("core.io.excel", "load_shots_from_excel"),
    "save_shots_to_excel": ("core.io.excel", "save_shots_to_excel"),
    "GoogleSheetSyncClient": ("core.io.google_sheets", "GoogleSheetSyncClient"),
    "compare_timestamps": ("core.io.google_sheets", "compare_timestamps"),
    "format_iso_timestamp": ("core.io.google_sheets", "format_iso_timestamp"),
    "get_status_counts": ("core.io.google_sheets", "get_status_counts"),
    "parse_timestamp": ("core.io.google_sheets", "parse_timestamp"),
    "smart_merge": ("core.io.google_sheets", "smart_merge"),
}

__all__ = [
    "GoogleSheetSyncClient",
    "compare_timestamps",
    "format_iso_timestamp",
    "get_status_counts",
    "load_shots_from_csv",
    "load_shots_from_excel",
    "parse_edl_markers",
    "parse_timestamp",
    "save_shots_to_excel",
    "smart_merge",
]


def __getattr__(name: str):
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val


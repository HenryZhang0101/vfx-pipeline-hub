"""Modular embeddable widgets shared across standalone apps and DaVinci Resolve UI (lazy-loaded)."""

import importlib

_LAZY_EXPORTS = {
    "DropOverlayWidget": ("ui.widgets.drop_overlay", "DropOverlayWidget"),
    "event_pos_point": ("ui.widgets.drop_overlay", "event_pos_point"),
    "extract_local_drop_paths": ("ui.widgets.drop_overlay", "extract_local_drop_paths"),
    "has_local_drop_paths": ("ui.widgets.drop_overlay", "has_local_drop_paths"),
    "MediaIngestWidget": ("ui.widgets.media_ingest_widget", "MediaIngestWidget"),
    "ExcelExportWorker": ("ui.widgets.media_scan_worker", "ExcelExportWorker"),
    "MediaScanWorker": ("ui.widgets.media_scan_worker", "MediaScanWorker"),
    "ProjectSelectorBar": ("ui.widgets.project_selector_bar", "ProjectSelectorBar"),
    "PropertyPillDelegate": ("ui.widgets.property_delegate", "PropertyPillDelegate"),
    "ColorSwatchButton": ("ui.widgets.property_widgets", "ColorSwatchButton"),
    "ColoredPillCombo": ("ui.widgets.property_widgets", "ColoredPillCombo"),
    "DatePickerButton": ("ui.widgets.property_widgets", "DatePickerButton"),
    "MultiTagPicker": ("ui.widgets.property_widgets", "MultiTagPicker"),
    "build_options_for_property": ("ui.widgets.property_widgets", "build_options_for_property"),
    "create_property_editor": ("ui.widgets.property_widgets", "create_property_editor"),
    "make_color_dot_icon": ("ui.widgets.property_widgets", "make_color_dot_icon"),
    "FpsComboBox": ("ui.widgets.spec_widgets", "FpsComboBox"),
    "ResolutionPickerWidget": ("ui.widgets.spec_widgets", "ResolutionPickerWidget"),
    "SegmentedProgressBar": ("ui.widgets.status_kpi_bar", "SegmentedProgressBar"),
    "StatusKPIBar": ("ui.widgets.status_kpi_bar", "StatusKPIBar"),
    "ThumbnailService": ("ui.widgets.thumbnail_worker", "ThumbnailService"),
    "clear_thumbnail_pixmap_cache": ("ui.widgets.thumbnail_worker", "clear_thumbnail_pixmap_cache"),
    "render_thumbnail_icon": ("ui.widgets.thumbnail_worker", "render_thumbnail_icon"),
    "render_thumbnail_pixmap": ("ui.widgets.thumbnail_worker", "render_thumbnail_pixmap"),
}

__all__ = [
    "ColorSwatchButton",
    "ColoredPillCombo",
    "DatePickerButton",
    "DropOverlayWidget",
    "ExcelExportWorker",
    "FpsComboBox",
    "MediaIngestWidget",
    "MediaScanWorker",
    "MultiTagPicker",
    "ProjectSelectorBar",
    "PropertyPillDelegate",
    "ResolutionPickerWidget",
    "SegmentedProgressBar",
    "StatusKPIBar",
    "ThumbnailService",
    "build_options_for_property",
    "clear_thumbnail_pixmap_cache",
    "create_property_editor",
    "event_pos_point",
    "extract_local_drop_paths",
    "has_local_drop_paths",
    "make_color_dot_icon",
    "render_thumbnail_icon",
    "render_thumbnail_pixmap",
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


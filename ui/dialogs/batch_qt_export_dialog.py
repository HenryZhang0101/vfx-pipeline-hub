"""Compatibility shim re-exporting MediaConverterDialog as BatchQTExportDialog."""

from ui.dialogs.media_converter_dialog import (
    MediaConverterDialog,
    _BatchMediaConvertWorker,
    _ExternalClipInspectWorker,
    _SlatePreviewWorker,
)


class BatchQTExportDialog(MediaConverterDialog):
    """Backwards-compatible alias for MediaConverterDialog."""


__all__ = [
    "BatchQTExportDialog",
    "MediaConverterDialog",
    "_BatchMediaConvertWorker",
    "_ExternalClipInspectWorker",
    "_SlatePreviewWorker",
]

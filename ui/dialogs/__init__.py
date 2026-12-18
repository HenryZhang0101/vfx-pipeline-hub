"""Modular dialog components for the VFX Pipeline Standalone Hub (lazy-loaded on first access)."""

import importlib

_LAZY_EXPORTS = {
    "AddTaskDialog": ("ui.dialogs.add_task_dialog", "AddTaskDialog"),
    "AppSettingsDialog": ("ui.dialogs.app_settings_dialog", "AppSettingsDialog"),
    "BatchQTExportDialog": ("ui.dialogs.batch_qt_export_dialog", "BatchQTExportDialog"),
    "CreateDCCSceneDialog": ("ui.dialogs.create_dcc_scene_dialog", "CreateDCCSceneDialog"),
    "DCCSettingsDialog": ("ui.dialogs.dcc_settings_dialog", "DCCSettingsDialog"),
    "MediaConverterDialog": ("ui.dialogs.media_converter_dialog", "MediaConverterDialog"),
    "MediaIngestDialog": ("ui.dialogs.media_ingest_dialog", "MediaIngestDialog"),
    "ModuleSettingsDialog": ("ui.dialogs.module_settings_dialog", "ModuleSettingsDialog"),
    "NewShotDialog": ("ui.dialogs.new_shot_dialog", "NewShotDialog"),
    "ProjectInitDialog": ("ui.dialogs.project_init_dialog", "ProjectInitDialog"),
    "ProjectSettingsDialog": ("ui.dialogs.project_settings_dialog", "ProjectSettingsDialog"),
    "RemoveShotsDialog": ("ui.dialogs.remove_shots_dialog", "RemoveShotsDialog"),
    "ShotPropertiesDialog": ("ui.dialogs.shot_properties_dialog", "ShotPropertiesDialog"),
    "UpdateDialog": ("ui.dialogs.update_dialog", "UpdateDialog"),
}

__all__ = [
    "AddTaskDialog",
    "AppSettingsDialog",
    "BatchQTExportDialog",
    "CreateDCCSceneDialog",
    "DCCSettingsDialog",
    "MediaConverterDialog",
    "MediaIngestDialog",
    "ModuleSettingsDialog",
    "NewShotDialog",
    "ProjectInitDialog",
    "ProjectSettingsDialog",
    "RemoveShotsDialog",
    "ShotPropertiesDialog",
    "UpdateDialog",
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


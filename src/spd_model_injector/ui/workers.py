from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from spd_model_injector.core.resistance import Measurement
from spd_model_injector.core.spd import (
    DcSetting,
    DiffChannelRecord,
    PartialCktBlock,
    PortRequest,
    RefDesRecord,
    SpdInventory,
    VrmSinkSetting,
    scan_spd_inventory,
    write_spd_with_replacements,
)


class ScanWorker(QObject):
    progress = Signal(str, object, object)
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, path: str | Path) -> None:
        super().__init__()
        self.path = Path(path)

    @Slot()
    def run(self) -> None:
        try:
            self.finished.emit(scan_spd_inventory(self.path, progress_callback=self.progress.emit))
        except Exception as exc:  # pragma: no cover - surfaced to UI
            self.failed.emit(str(exc))


class ExportWorker(QObject):
    progress = Signal(str, object, object)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        source_path: str | Path,
        output_path: str | Path,
        blocks: list[PartialCktBlock],
        replacements: dict[str, str],
        refdes_component_changes: dict[str, str] | None = None,
        refdes_activation_status_changes: dict[str, str] | None = None,
        refdes_records: list[RefDesRecord] | None = None,
        component_renames: dict[str, str] | None = None,
        component_clones: dict[str, str] | None = None,
        port_requests: list[PortRequest] | None = None,
        port_deletions: list[str] | None = None,
        port_enabled_changes: dict[str, bool] | None = None,
        dc_settings: list[DcSetting] | None = None,
        vrm_sink_settings: list[VrmSinkSetting] | None = None,
        channel_activation_changes: dict[str, bool] | None = None,
        channel_group_changes: dict[str, str] | None = None,
        diff_channels: list[DiffChannelRecord] | None = None,
        inventory: SpdInventory | None = None,
        resistance_changes: dict[int, Measurement | None] | None = None,
        enable_resistance_mode: bool = False,
    ) -> None:
        super().__init__()
        self.source_path = Path(source_path)
        self.output_path = Path(output_path)
        self.blocks = blocks
        self.replacements = replacements
        self.refdes_component_changes = refdes_component_changes or {}
        self.refdes_activation_status_changes = refdes_activation_status_changes or {}
        self.refdes_records = refdes_records
        self.component_renames = component_renames or {}
        self.component_clones = component_clones or {}
        self.port_requests = list(port_requests or [])
        self.port_deletions = list(port_deletions or [])
        self.port_enabled_changes = dict(port_enabled_changes or {})
        self.dc_settings = list(dc_settings or [])
        self.vrm_sink_settings = list(vrm_sink_settings or [])
        self.channel_activation_changes = dict(channel_activation_changes or {})
        self.channel_group_changes = dict(channel_group_changes or {})
        self.diff_channels = None if diff_channels is None else list(diff_channels)
        self.inventory = inventory
        self.resistance_changes = dict(resistance_changes or {})
        self.enable_resistance_mode = enable_resistance_mode

    @Slot()
    def run(self) -> None:
        try:
            write_spd_with_replacements(
                self.source_path,
                self.output_path,
                self.blocks,
                self.replacements,
                refdes_component_changes=self.refdes_component_changes,
                refdes_activation_status_changes=self.refdes_activation_status_changes,
                refdes_records=self.refdes_records,
                component_renames=self.component_renames,
                component_clones=self.component_clones,
                port_requests=self.port_requests,
                port_deletions=self.port_deletions,
                port_enabled_changes=self.port_enabled_changes,
                dc_settings=self.dc_settings,
                vrm_sink_settings=self.vrm_sink_settings,
                channel_activation_changes=self.channel_activation_changes,
                channel_group_changes=self.channel_group_changes,
                diff_channels=self.diff_channels,
                inventory=self.inventory,
                resistance_changes=self.resistance_changes,
                enable_resistance_mode=self.enable_resistance_mode,
                progress_callback=self.progress.emit,
            )
            self.finished.emit(str(self.output_path))
        except Exception as exc:  # pragma: no cover - surfaced to UI
            self.failed.emit(str(exc))

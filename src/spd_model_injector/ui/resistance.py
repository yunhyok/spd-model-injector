from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from spd_model_injector.core.resistance import (
    MODELS,
    Measurement,
    Terminal,
    build_resistance_edits,
    terminal_nodes,
)
from spd_model_injector.core.spd import SpdInventory
from spd_model_injector.ui.theme import NumericAwareItem, section_title


class TerminalEditor:
    def __init__(self, grid: QGridLayout, row: int, side: str, nets: dict[str, tuple[str, ...]],
                 terminal: Terminal | None, tab: ResistanceTab) -> None:
        self.refdes = QComboBox()
        self.net = QComboBox()
        self.pins = QLineEdit()
        self.pins.setMaxLength(2**31 - 1)
        self.pins.setPlaceholderText("All pins")
        self.pins.setToolTip("Leave blank for all pins on this NET or enter pin names separated by spaces or commas.")
        self.pick = QPushButton("Select…")
        self.pick.setAccessibleName(f"Select {side} pins")
        self.pick.setAutoDefault(False)
        self.pick.setEnabled(False)
        self.pick.clicked.connect(lambda: self.choose_pins(tab))
        grid.addWidget(self.pick, row, 4)
        grid.addWidget(QLabel(side), row, 0)
        for col, (widget, label) in enumerate(((self.refdes, "RefDes"), (self.net, "NET"), (self.pins, "Pins")), 1):
            widget.setAccessibleName(f"{side} {label}")
            grid.addWidget(widget, row, col)
        for combo in (self.refdes, self.net):
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(10)
            combo.completer().setFilterMode(Qt.MatchFlag.MatchContains)
        self.refdes.addItems(list(nets))
        self.refdes.setCurrentIndex(-1)
        self.refdes.lineEdit().setPlaceholderText("Choose RefDes")
        self.net.lineEdit().setPlaceholderText("Choose NET")

        def populate_net(refdes: str) -> None:
            self.net.clear()
            self.net.addItems(nets.get(refdes, ()))
            if self.net.count() != 1:
                self.net.setCurrentIndex(-1)
            self.pins.clear()

        self.refdes.currentTextChanged.connect(populate_net)
        self.net.currentTextChanged.connect(self.pins.clear)
        self.net.currentTextChanged.connect(lambda net: self.pick.setEnabled(bool(net)))
        if terminal:
            self.refdes.setCurrentText(terminal.refdes)
            self.net.setCurrentText(terminal.net)
            self.pins.setText(", ".join(terminal.pins))
            self.pins.setCursorPosition(0)

    def value(self) -> Terminal:
        pins = tuple(re.split(r"[,\s]+", self.pins.text().strip())) if self.pins.text().strip() else ()
        return Terminal(self.refdes.currentText().strip(), self.net.currentText().strip(), pins)

    def choose_pins(self, tab: ResistanceTab) -> None:
        terminal = self.value()
        try:
            nodes = terminal_nodes(tab.path, tab.inventory, terminal)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self.pins, "Select Pins", str(exc))
            return
        dialog = QDialog(self.pins)
        dialog.setWindowTitle(f"Select pins · {terminal.refdes} / {terminal.net}")
        dialog.resize(380, 420)
        layout = QVBoxLayout(dialog)
        search = QLineEdit()
        search.setPlaceholderText("Filter pin names…")
        search.setClearButtonEnabled(True)
        layout.addWidget(search)
        pins = QListWidget()
        pins.setAccessibleName("Available pins on this NET")
        pins.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        pins.addItems([node.pin for node in nodes])
        wanted = set(terminal.pins)
        for row, node in enumerate(nodes):
            pins.item(row).setSelected(node.pin in wanted)
        layout.addWidget(pins)
        count = QLabel()
        layout.addWidget(count)

        def filter_pins(text):
            needle = text.casefold()
            for row, node in enumerate(nodes):
                pins.item(row).setHidden(needle not in node.pin.casefold())

        def update_count():
            total = len(pins.selectionModel().selectedIndexes())
            count.setText(f"{total} of {len(nodes)} selected" if total else f"Using all {len(nodes)} pins")

        search.textChanged.connect(filter_pins)
        pins.itemSelectionChanged.connect(update_count)
        update_count()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("Use all pins", QDialogButtonBox.ButtonRole.ResetRole).clicked.connect(pins.clearSelection)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            self.pins.setText(", ".join(node.pin for row, node in enumerate(nodes) if pins.item(row).isSelected()))
        dialog.deleteLater()


class MeasurementDialog(QDialog):
    def __init__(self, tab: ResistanceTab, selected: list[int]) -> None:
        super().__init__(tab)
        self.tab = tab
        self.selected = selected
        batch = len(selected) > 1
        initial = tab.value(selected[0]) if selected else Measurement("", None, None)
        self.setWindowTitle(f"Edit {len(selected)} measurements" if batch else
                            "Edit measurement" if selected else "Add measurement")
        self.resize(700, 320)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(section_title("POWERDC · RESISTANCE MEASUREMENT"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        layout.addLayout(grid)
        self.name = QLineEdit(initial.name)
        self.name.setAccessibleName("Resistance name")
        if not batch:
            grid.addWidget(QLabel("Resistance name"), 0, 0)
            grid.addWidget(self.name, 0, 1, 1, 3)
            if not selected:
                self.name.setPlaceholderText("Leave blank to generate a name from the terminals")
        else:
            layout.addWidget(QLabel("Names and pin mappings stay unchanged. Only the fields you set will be applied."))

        def choice(label, items, current, row, column):
            combo = QComboBox()
            combo.setAccessibleName(label)
            if batch:
                combo.addItem("Keep each", None)
            for value, text in items.items():
                combo.addItem(text, value)
            if not batch:
                combo.setCurrentIndex(combo.findData(current))
            grid.addWidget(QLabel(label), row, column)
            grid.addWidget(combo, row, column + 1)
            return combo

        models = dict(MODELS)
        if initial.model not in models and not batch:
            models[initial.model] = f"Original ({initial.model})"
        flags = {True: "Yes", False: "No"}
        self.mode = choice("Type", {"Partial": "Partial", "Loop": "Loop"}, initial.mode, 1, 0)
        self.model = choice("Model", models, initial.model, 1, 2)
        self.enabled = choice("Enabled", flags, initial.enabled, 2, 0)
        self.short_vrm = choice("Short VRM", flags, initial.short_vrm, 2, 2)
        self.other_ckt = choice("Other Component", flags, initial.other_ckt, 3, 0)
        if not selected:
            self.mode.currentTextChanged.connect(
                lambda mode: self.short_vrm.setCurrentIndex(self.short_vrm.findData(mode == "Loop"))
            )
        self.spec = QLineEdit("" if batch else initial.max_resistance)
        self.spec.setAccessibleName("DC-R Spec (Ohm)")
        self.spec.setPlaceholderText("Blank keeps each limit" if batch else "No limit")
        grid.addWidget(QLabel("DC-R Spec (Ω)"), 3, 2)
        grid.addWidget(self.spec, 3, 3)
        self.clear_spec = QCheckBox("Remove DC-R limits", self)
        self.clear_spec.setVisible(batch)
        if batch:
            self.clear_spec.toggled.connect(self.spec.setDisabled)
            grid.addWidget(self.clear_spec, 4, 3)

        self.terminals = []
        if not batch:
            layout.addSpacing(4)
            layout.addWidget(section_title("TERMINALS"))
            if selected and (not initial.positive or not initial.negative):
                layout.addWidget(QLabel("Custom pin mappings will be preserved. Only measurement settings are editable."))
            else:
                nets = {r.refdes_name: r.net_names for r in tab.inventory.refdes_records if r.net_names}
                pins = QGridLayout()
                layout.addLayout(pins)
                for column, text in enumerate(("RefDes", "NET", "Pins (optional)"), 1):
                    pins.addWidget(QLabel(text), 0, column)
                    pins.setColumnStretch(column, 1)
                self.terminals = [
                    TerminalEditor(pins, 1, "Positive (+)", nets, initial.positive, tab),
                    TerminalEditor(pins, 2, "Negative (−)", nets, initial.negative, tab),
                ]
                note = QLabel("Leave Pins blank to use all pins on the NET, or enter pin names such as A1, A2.")
                note.setProperty("muted", True)
                note.setWordWrap(True)
                layout.addWidget(note)
        layout.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Apply" if selected else "Add")
        ok.setProperty("primary", True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self) -> None:
        fields = {key: combo.currentData() for key, combo in (
            ("mode", self.mode), ("model", self.model), ("enabled", self.enabled),
            ("short_vrm", self.short_vrm), ("other_ckt", self.other_ckt)
        ) if combo.currentData() is not None}
        if len(self.selected) < 2:
            fields["name"] = self.name.text().strip()
            if self.terminals:
                positive, negative = (editor.value() for editor in self.terminals)
                fields.update(positive=positive, negative=negative)
                if not self.selected and not fields["name"]:
                    prefix = positive.refdes if positive.refdes == negative.refdes else f"{positive.refdes}_{negative.refdes}"
                    suffix = positive.net if positive.net == negative.net else f"{positive.net}_{negative.net}"
                    fields["name"] = f"RESI_{prefix}_{suffix}"
        spec = self.spec.text().strip()
        if self.clear_spec.isChecked() or spec or len(self.selected) < 2:
            fields["max_resistance"] = "" if self.clear_spec.isChecked() else spec
        try:
            self.tab.apply(self.selected, fields)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Resistance Measurements", str(exc))
            return
        super().accept()


class ResistanceTab(QFrame):
    export_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setProperty("panel", True)
        self.changes: dict[int, Measurement | None] = {}
        self.inactive_nets: set[str] = set()
        self.path: Path | None = None
        self.inventory = SpdInventory([], [])
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        heading.addWidget(section_title("POWERDC · RESISTANCE MEASUREMENTS"))
        heading.addStretch()
        self.mode_check = QCheckBox("Enable Resistance Measurement mode on export")
        self.mode_check.setToolTip("Switch PowerDC to SimulationType = 3. Unchecked keeps the current simulation mode.")
        self.mode_check.toggled.connect(self._update_state)
        heading.addWidget(self.mode_check)
        layout.addLayout(heading)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search name, RefDes, NET, type or model… (Ctrl+F)")
        self.search.setAccessibleName("Search resistance measurements")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.summary = QLabel()
        search_bar = QHBoxLayout()
        search_bar.addWidget(self.search, 1)
        search_bar.addWidget(self.summary)
        layout.addLayout(search_bar)
        headers = ("Status", "Resistance Name", "Type", "Model", "DC-R Spec (Ω)", "Enabled",
                   "Short VRM", "Other Component", "Positive (+)", "Negative (−)")
        self.table = QTableWidget(0, len(headers))
        self.table.setObjectName("resistance_table")
        self.table.setAccessibleName("Resistance measurements")
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        for col, width in enumerate((86, 280, 76, 160, 124, 82, 94, 150, 220, 220)):
            self.table.setColumnWidth(col, width)
        self.table.itemSelectionChanged.connect(self._update_state)
        self.table.cellDoubleClicked.connect(self.edit_selected)
        layout.addWidget(self.table, 1)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setProperty("muted", True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        self.add_button = QPushButton("Add…")
        self.edit_button = QPushButton("Edit Selected…")
        self.delete_button = QPushButton("Delete Selected")
        self.revert_button = QPushButton("Revert Selected")
        self.clear_button = QPushButton("Clear Pending")
        for button, callback in ((self.add_button, self.add), (self.edit_button, self.edit_selected),
                                 (self.delete_button, self.delete_selected), (self.revert_button, self.revert_selected),
                                 (self.clear_button, self.clear)):
            button.clicked.connect(callback)
            actions.addWidget(button)
        actions.addStretch()
        self.export_button = QPushButton("Export New SPD")
        self.export_button.setProperty("primary", True)
        self.export_button.clicked.connect(self.export_requested)
        actions.addWidget(self.export_button)
        layout.addLayout(actions)
        self.clear()

    @property
    def enable_mode(self) -> bool:
        return self.mode_check.isChecked() and not self.inventory.resistance.active

    def load(self, path: Path | None, inventory: SpdInventory) -> None:
        self.path, self.inventory = path, inventory
        self.inactive_nets = {r.net_name for r in inventory.net_records if not r.selected}
        with QSignalBlocker(self.search):
            self.search.clear()
        self.clear()

    def set_inactive_nets(self, names: set[str]) -> None:
        self.inactive_nets = names
        self._update_state()

    def clear(self) -> None:
        self.changes.clear()
        section = self.inventory.resistance
        self.mode_check.setVisible(section.start is not None)
        self.mode_check.setEnabled(not section.active)
        with QSignalBlocker(self.mode_check):
            self.mode_check.setChecked(section.active)
        self._refresh()

    def value(self, index: int) -> Measurement:
        return self.changes.get(index) or self.inventory.resistance.records[index].value

    def selected(self) -> list[int]:
        return [i.data(Qt.ItemDataRole.UserRole) for i in self.table.selectionModel().selectedRows()
                if not self.table.isRowHidden(i.row())]

    def _refresh(self, selected=()) -> None:
        records = self.inventory.resistance.records
        indexes = [*range(len(records)), *(i for i in self.changes if i >= len(records))]
        with QSignalBlocker(self.table):
            self.table.setSortingEnabled(False)
            self.table.clearContents()
            self.table.setRowCount(len(indexes))
            for row, index in enumerate(indexes):
                value = self.value(index)
                status = ""
                if index in self.changes:
                    status = "Delete" if self.changes[index] is None else "Added" if index >= len(records) else "Edited"
                data = (status, value.name, value.mode, MODELS.get(value.model, f"Original ({value.model})"),
                        value.max_resistance, "Yes" if value.enabled else "No", "Yes" if value.short_vrm else "No",
                        "Yes" if value.other_ckt else "No", _label(value.positive), _label(value.negative))
                for col, text in enumerate(data):
                    item = NumericAwareItem(text) if col == 4 else QTableWidgetItem(text)
                    item.setToolTip(text)
                    if col == 0:
                        item.setData(Qt.ItemDataRole.UserRole, index)
                        item.setForeground(QColor("#ffada5" if status == "Delete" else "#8fc1ff"))
                    self.table.setItem(row, col, item)
            self.table.setSortingEnabled(True)
            self._filter()
            selection = self.table.selectionModel()
            flags = QItemSelectionModel.SelectionFlag
            for row in range(self.table.rowCount()):
                if self.table.item(row, 0).data(Qt.ItemDataRole.UserRole) in selected and not self.table.isRowHidden(row):
                    selection.select(self.table.model().index(row, 0), flags.Select | flags.Rows)
            if selection.hasSelection():
                self.table.scrollTo(selection.selectedRows()[0])
        self._update_state()

    def _filter(self) -> None:
        needle = self.search.text().strip().casefold()
        with QSignalBlocker(self.table):
            self.table.clearSelection()
            for row in range(self.table.rowCount()):
                self.table.setRowHidden(row, bool(needle) and not any(
                    needle in self.table.item(row, col).text().casefold() for col in (1, 2, 3, 8, 9)
                ))
        self._update_state()

    def _update_state(self) -> None:
        section = self.inventory.resistance
        selected = self.selected()
        visible = sum(not self.table.isRowHidden(i) for i in range(self.table.rowCount()))
        self.summary.setText(f"{visible}/{self.table.rowCount()} shown · {len(selected)} selected · {len(self.changes)} pending")
        can_edit = bool(selected) and all(i not in self.changes or self.changes[i] is not None for i in selected)
        can_add = self.path is not None and section.insertion is not None and any(
            r.net_names for r in self.inventory.refdes_records
        )
        self.add_button.setEnabled(can_add)
        self.edit_button.setEnabled(can_edit)
        self.delete_button.setEnabled(can_edit)
        self.revert_button.setEnabled(any(i in self.changes for i in selected))
        self.clear_button.setEnabled(bool(self.changes) or self.enable_mode)
        self.export_button.setEnabled(self.path is not None)
        if self.path is None:
            hint = "Load an SPD to inspect or add PowerDC resistance measurements."
        elif section.error or section.insertion is None:
            hint = section.error or "No safe PowerDC or NetList section was found in this SPD."
        elif not self.table.rowCount():
            hint = ("Add a measurement using the positive and negative RefDes and NET."
                    if can_add else "No component pins with NET names were found for a new measurement.")
        else:
            hint = "Double-click to edit. Use Ctrl or Shift to select multiple rows. Export New SPD saves pending changes."
            review = {i: self.value(i) for i in selected}
            review.update(self.changes)
            affected = {t.net for m in review.values() if m and m.enabled
                        for t in (m.positive, m.negative) if t and t.net in self.inactive_nets}
            if affected:
                names = ", ".join(sorted(affected)[:3]) + ("…" if len(affected) > 3 else "")
                hint = f"Inactive NETs in selected or pending measurements: {names}. Check the Channel List."
            elif self.changes and section.start is not None and not self.mode_check.isChecked():
                hint = "Export keeps the current PowerDC mode. Check the box above to switch to Resistance Measurement."
        self.hint.setText(hint)

    def add(self) -> None:
        self._edit([])

    def edit_selected(self) -> None:
        if self.edit_button.isEnabled():
            self._edit(self.selected())

    def _edit(self, selected: list[int]) -> None:
        dialog = MeasurementDialog(self, selected)
        dialog.exec()
        dialog.deleteLater()

    def apply(self, selected: list[int], fields: dict) -> None:
        records = self.inventory.resistance.records
        proposed = self.changes.copy()
        if selected:
            for index in selected:
                value = replace(self.value(index), **fields)
                if index < len(records) and value == records[index].value:
                    proposed.pop(index, None)
                else:
                    proposed[index] = value
        else:
            index = max(len(records), max(proposed, default=-1) + 1)
            proposed[index] = Measurement(**fields)
        build_resistance_edits(self.path, self.inventory, proposed)
        self.changes = proposed
        if not selected:
            self.search.clear()
            selected = [index]
        self._refresh(set(selected))

    def delete_selected(self) -> None:
        selected = self.selected()
        for index in selected:
            if index < len(self.inventory.resistance.records):
                self.changes[index] = None
            else:
                self.changes.pop(index)
        self._refresh(set(selected))

    def revert_selected(self) -> None:
        selected = self.selected()
        for index in selected:
            self.changes.pop(index, None)
        self._refresh(set(selected))


def _label(terminal: Terminal | None) -> str:
    if not terminal:
        return "Custom mapping"
    count = len(terminal.pins) or "all"
    return f"{terminal.refdes} / {terminal.net} ({count})"

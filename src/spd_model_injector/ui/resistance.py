from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QSignalBlocker,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from spd_model_injector.core.resistance import (
    MODELS,
    Measurement,
    PowerChannel,
    Terminal,
    build_resistance_edits,
    measurement_name,
    plan_power_channels,
    power_measurements,
    terminal_nodes,
)
from spd_model_injector.core.spd import RefDesRecord, SpdInventory, is_number
from spd_model_injector.ui.theme import section_title


def _restore_selection(view: QAbstractItemView, rows, selected) -> None:
    if not selected:
        return
    # Submit contiguous ranges once. Selecting individual rows is quadratic in Qt.
    model = view.model()
    ranges = QItemSelection()
    start = None
    for row in range(len(rows) + 1):
        if row < len(rows) and rows[row] in selected:
            if start is None:
                start = row
        elif start is not None:
            ranges.select(model.index(start, 0), model.index(row - 1, 0))
            start = None
    if ranges:
        selection = view.selectionModel()
        flags = QItemSelectionModel.SelectionFlag
        selection.select(ranges, flags.Select | flags.Rows)
        first = ranges.first().topLeft()
        selection.setCurrentIndex(first, flags.NoUpdate)
        view.scrollTo(first)


def _search_combo() -> QComboBox:
    combo = QComboBox()
    combo.setEditable(True)
    combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    combo.setMinimumContentsLength(10)
    combo.completer().setFilterMode(Qt.MatchFlag.MatchContains)
    return combo


class TerminalEditor:
    def __init__(self, grid: QGridLayout, row: int, side: str, nets: dict[str, tuple[str, ...]],
                 terminal: Terminal | None, tab: ResistanceTab) -> None:
        self.refdes = _search_combo()
        self.net = _search_combo()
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
        names = [node.pin for node in nodes]
        pins.addItems(names)
        _restore_selection(pins, names, set(terminal.pins))
        layout.addWidget(pins)
        count = QLabel()
        layout.addWidget(count)

        def filter_pins(text):
            needle = text.casefold()
            for row, name in enumerate(names):
                pins.item(row).setHidden(needle not in name.casefold())

        def update_count():
            total = sum(span.height() for span in pins.selectionModel().selection())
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
            selected = sorted(index.row() for index in pins.selectionModel().selectedIndexes())
            self.pins.setText(", ".join(names[row] for row in selected))
        dialog.deleteLater()


class PowerConnections(QFrame):
    count_changed = Signal(int)
    ALL = "All connected"

    def __init__(self, tab: ResistanceTab, active_nets: tuple[str, ...], groups: dict[str, list[RefDesRecord]]) -> None:
        super().__init__(tab)
        self.tab = tab
        self.nets = active_nets
        active = set(active_nets)
        self.groups = {
            name: [r for r in records if not active.isdisjoint(r.net_names)]
            for name, records in groups.items()
        }
        self.channels: list[PowerChannel] = []
        self.total = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(section_title("ACTIVE PWR · CONNECTIONS"))
        grid = QGridLayout()
        grid.addWidget(QLabel("Component"), 0, 1)
        grid.addWidget(QLabel("RefDes"), 0, 2)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 2)
        layout.addLayout(grid)
        self.source, self.source_ref = self._endpoint(grid, 1, "Source (+)")
        self.destination, self.destination_ref = self._endpoint(grid, 2, "Destination (−)")
        note = QLabel("Each RefDes pair uses all pins on the same active PWR channel. Missing connections are skipped.")
        note.setWordWrap(True)
        note.setProperty("muted", True)
        layout.addWidget(note)
        self.preview = QTableWidget(0, 4)
        self.preview.setAccessibleName("Active PWR connections")
        self.preview.setHorizontalHeaderLabels(["PWR channel", "Source (pins)", "Destination (pins)", "Result"])
        self.preview.verticalHeader().hide()
        self.preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preview.setAlternatingRowColors(True)
        self.preview.setWordWrap(False)
        layout.addWidget(self.preview, 1)
        self.summary = QLabel(f"{len(active_nets)} active PWR channels · Choose both components to preview connections.")
        if not self.source.count():
            self.summary.setText("No component pins are connected to the active PWR channels.")
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.include_existing = QCheckBox("Include existing connections with new names")
        self.include_existing.setEnabled(False)
        self.include_existing.toggled.connect(self._render)
        layout.addWidget(self.include_existing)

    def _endpoint(self, grid: QGridLayout, row: int, label: str):
        component, refdes = _search_combo(), _search_combo()
        component.setAccessibleName(f"{label} component")
        refdes.setAccessibleName(f"{label} RefDes")
        grid.addWidget(QLabel(label), row, 0)
        grid.addWidget(component, row, 1)
        grid.addWidget(refdes, row, 2)
        component.addItems(sorted(name for name, records in self.groups.items() if records))
        component.setCurrentIndex(-1)
        component.lineEdit().setPlaceholderText("Choose component")
        refdes.setEnabled(False)

        def populate(name):
            records = self.groups.get(name, ())
            with QSignalBlocker(refdes):
                refdes.clear()
                if records:
                    refdes.addItem(self.ALL)
                    refdes.addItems([r.refdes_name for r in records])
                refdes.setEnabled(bool(records))
            self._refresh()

        component.currentTextChanged.connect(populate)
        refdes.currentTextChanged.connect(self._refresh)
        return component, refdes

    def _records(self, component, refdes):
        records = self.groups.get(component.currentText(), ())
        name = refdes.currentText()
        return records if name == self.ALL else [r for r in records if r.refdes_name == name]

    def _refresh(self):
        sources = self._records(self.source, self.source_ref)
        destinations = self._records(self.destination, self.destination_ref)
        self.channels = []
        try:
            if sources and destinations:
                self.channels = plan_power_channels(
                    self.tab.path, self.tab.inventory, self.tab.changes, self.nets, sources, destinations
                )
            self._render()
        except (ValueError, OSError) as exc:
            self._render()
            self.summary.setText(str(exc))

    def _render(self):
        def pins(side):
            return ", ".join(f"{name} ({count})" for name, count in side.items()) or "—"

        linked = existing = total = 0
        self.preview.setRowCount(len(self.channels))
        for row, channel in enumerate(self.channels):
            pairs = channel.pair_count
            skipped = 0 if self.include_existing.isChecked() else len(channel.existing)
            linked += bool(pairs)
            existing += len(channel.existing)
            total += pairs - skipped
            if not pairs:
                result = "Same RefDes" if channel.sources and channel.destinations else "Not connected"
            else:
                result = f"Add {pairs - skipped}" if pairs > skipped else "Already measured"
            for col, text in enumerate((channel.net, pins(channel.sources), pins(channel.destinations), result)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.preview.setItem(row, col, item)
        self.summary.setText(
            f"{len(self.nets)} active PWR · {linked} connected · {existing} existing pairs · {total} to add"
            if self.channels else "Choose a valid source and destination component and RefDes."
        )
        self.total = total
        self.include_existing.setEnabled(bool(existing))
        self.count_changed.emit(total)

    def confirm_size(self) -> bool:
        pins = sum(c.pin_count(self.include_existing.isChecked()) for c in self.channels)
        if self.total < 10_000 and pins < 500_000:
            return True
        return QMessageBox.question(
            self, "Large measurement batch",
            f"Add {self.total:,} measurements with {pins:,} pin mappings?\n\n"
            "This can take significant time and memory. Choose a specific RefDes on either side to reduce the count.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Yes


class MeasurementDialog(QDialog):
    def __init__(self, tab: ResistanceTab, selected: list[int], power: PowerConnections | None = None) -> None:
        super().__init__(tab)
        self.tab = tab
        self.selected = selected
        self.power = power
        batch = len(selected) > 1
        initial = tab.value(selected[0]) if selected else Measurement("", None, None)
        self.setWindowTitle("Add by active PWR" if power else f"Edit {len(selected)} measurements" if batch else
                            "Edit measurement" if selected else "Add measurement")
        if power:
            screen = tab.screen().availableGeometry()
            self.resize(min(790, screen.width() - 24), min(640, screen.height() - 48))
        else:
            self.resize(700, 320)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        if power:
            layout.addWidget(power, 1)
        layout.addWidget(section_title("POWERDC · RESISTANCE MEASUREMENT"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        layout.addLayout(grid)
        self.name = QLineEdit(initial.name)
        self.name.setAccessibleName("Resistance name")
        if not batch and not power:
            grid.addWidget(QLabel("Resistance name"), 0, 0)
            grid.addWidget(self.name, 0, 1, 1, 3)
            if not selected:
                self.name.setPlaceholderText("Leave blank to generate a name from the terminals")
        elif batch:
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
        if power:
            self.mode.setEnabled(False)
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
        if not batch and not power:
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
        if not power:
            layout.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Apply" if selected else "Add")
        ok.setProperty("primary", True)
        if power:
            def show_count(count):
                ok.setEnabled(count > 0)
                ok.setText(f"Add {count}" if count else "Add")

            power.count_changed.connect(show_count)
            show_count(0)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def keyPressEvent(self, event) -> None:
        # Enter in a searchable endpoint should only confirm the text, not the whole batch.
        if self.power and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.power.isAncestorOf(self.focusWidget()):
            event.accept()
            return
        super().keyPressEvent(event)

    def accept(self) -> None:
        fields = {key: combo.currentData() for key, combo in (
            ("mode", self.mode), ("model", self.model), ("enabled", self.enabled),
            ("short_vrm", self.short_vrm), ("other_ckt", self.other_ckt)
        ) if combo.currentData() is not None}
        if len(self.selected) < 2 and not self.power:
            fields["name"] = self.name.text().strip()
            if self.terminals:
                positive, negative = (editor.value() for editor in self.terminals)
                fields.update(positive=positive, negative=negative)
                if not self.selected and not fields["name"]:
                    fields["name"] = measurement_name(positive, negative)
        spec = self.spec.text().strip()
        if self.clear_spec.isChecked() or spec or len(self.selected) < 2:
            fields["max_resistance"] = "" if self.clear_spec.isChecked() else spec
        try:
            if self.power:
                if not self.power.total or not self.power.confirm_size():
                    return
                rows = power_measurements(
                    self.power.channels, self.tab.inventory.resistance, self.tab.changes,
                    include_existing=self.power.include_existing.isChecked(), **fields,
                )
                self.tab.add_measurements(rows)
            else:
                self.tab.apply(self.selected, fields)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Resistance Measurements", str(exc))
            return
        super().accept()


class _MeasurementModel(QAbstractTableModel):
    """Only visible rows need Qt indexes. Source indexes also identify duplicate names."""

    headers = ("Status", "Resistance Name", "Type", "Model", "DC-R Spec (Ω)", "Enabled",
               "Short VRM", "Other Component", "Positive (+)", "Negative (−)")

    def __init__(self, tab: ResistanceTab) -> None:
        super().__init__(tab)
        self.tab = tab
        self.rows: list[int] = []
        self.order: list[int] = []
        self.search_text: dict[int, str] = {}
        self.sort_column = -1
        self.descending = False

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def _cells(self, index: int) -> tuple[str, ...]:
        value = self.tab.value(index)
        status = ""
        if index in self.tab.changes:
            status = ("Delete" if self.tab.changes[index] is None else
                      "Added" if index >= len(self.tab.inventory.resistance.records) else "Edited")
        return (status, value.name, value.mode, MODELS.get(value.model, f"Original ({value.model})"),
                value.max_resistance, "Yes" if value.enabled else "No", "Yes" if value.short_vrm else "No",
                "Yes" if value.other_ckt else "No", _label(value.positive), _label(value.negative))

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        source = self.rows[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return source
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return self._cells(source)[index.column()]
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 0:
            return QColor("#ffada5" if self._cells(source)[0] == "Delete" else "#8fc1ff")
        return None

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        descending = order == Qt.SortOrder.DescendingOrder
        if (column, descending) == (self.sort_column, self.descending):
            return
        self.sort_column = column
        self.descending = descending
        self.tab._refresh(set(self.tab.selected()))

    def _sort_key(self, index):
        text = self._cells(index)[self.sort_column]
        if self.sort_column == 4:
            return (1, float(text)) if is_number(text) else (2 if text else 0, text)
        return text

    def rebuild(self) -> None:
        count = len(self.tab.inventory.resistance.records)
        self.order = [*range(count), *(i for i in self.tab.changes if i >= count)]
        self.search_text.clear()
        if self.sort_column >= 0:
            self.order.sort(key=self._sort_key, reverse=self.descending)

    def filter(self, needle: str) -> None:
        rows = self.order
        if needle:
            if not self.search_text:
                for i in rows:
                    cells = self._cells(i)
                    self.search_text[i] = "\0".join(cells[1:4] + cells[8:]).casefold()
            rows = [i for i in rows if needle in self.search_text[i]]
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()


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
        self.table = QTableView()
        self.model = _MeasurementModel(self)
        self.table.setModel(self.model)
        self.table.setObjectName("resistance_table")
        self.table.setAccessibleName("Resistance measurements")
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        # A shared selection makes the header inspect every selected cell on each repaint.
        header.setSelectionModel(QItemSelectionModel(self.model, header))
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        for col, width in enumerate((86, 280, 76, 160, 124, 82, 94, 150, 220, 220)):
            self.table.setColumnWidth(col, width)
        self.table.selectionModel().selectionChanged.connect(self._update_state)
        self.table.doubleClicked.connect(self.edit_selected)
        layout.addWidget(self.table, 1)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setProperty("muted", True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        self.add_button = QPushButton("Add…")
        self.power_button = QPushButton("Add by PWR…")
        self.power_button.setToolTip("Create measurements for all active PWR channels shared by two components")
        self.edit_button = QPushButton("Edit Selected…")
        self.delete_button = QPushButton("Delete Selected")
        self.revert_button = QPushButton("Revert Selected")
        self.clear_button = QPushButton("Clear Pending")
        actions.addWidget(self.add_button)
        self.add_button.clicked.connect(self.add)
        actions.addWidget(self.power_button)
        for button, callback in ((self.edit_button, self.edit_selected),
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
        self.table.setSortingEnabled(True)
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
        return [index for span in self.table.selectionModel().selection()
                for index in self.model.rows[span.top():span.bottom() + 1]]

    def _refresh(self, selected=()) -> None:
        self.model.rebuild()
        self._filter()
        _restore_selection(self.table, self.model.rows, selected)

    def _filter(self) -> None:
        self.model.filter(self.search.text().strip().casefold())
        self._update_state()

    def _update_state(self) -> None:
        section = self.inventory.resistance
        selected = self.selected()
        visible = self.model.rowCount()
        self.summary.setText(f"{visible}/{len(self.model.order)} shown · {len(selected)} selected · {len(self.changes)} pending")
        can_edit = bool(selected) and all(i not in self.changes or self.changes[i] is not None for i in selected)
        can_add = self.path is not None and section.insertion is not None and any(
            r.net_names for r in self.inventory.refdes_records
        )
        self.add_button.setEnabled(can_add)
        self.power_button.setEnabled(can_add)
        self.edit_button.setEnabled(can_edit)
        self.delete_button.setEnabled(can_edit)
        self.revert_button.setEnabled(any(i in self.changes for i in selected))
        self.clear_button.setEnabled(bool(self.changes) or self.enable_mode)
        self.export_button.setEnabled(self.path is not None)
        if self.path is None:
            hint = "Load an SPD to inspect or add PowerDC resistance measurements."
        elif section.error or section.insertion is None:
            hint = section.error or "No safe PowerDC or NetList section was found in this SPD."
        elif not self.model.order:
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

    def add_power(self, active_nets: tuple[str, ...], groups: dict[str, list[RefDesRecord]]) -> None:
        self._edit([], PowerConnections(self, active_nets, groups))

    def edit_selected(self) -> None:
        if self.edit_button.isEnabled():
            self._edit(self.selected())

    def _edit(self, selected: list[int], power: PowerConnections | None = None) -> None:
        dialog = MeasurementDialog(self, selected, power)
        dialog.exec()
        dialog.deleteLater()

    def apply(self, selected: list[int], fields: dict) -> None:
        if not selected:
            self.add_measurements([Measurement(**fields)])
            return
        records = self.inventory.resistance.records
        proposed = self.changes.copy()
        for index in selected:
            value = replace(self.value(index), **fields)
            if index < len(records) and value == records[index].value:
                proposed.pop(index, None)
            else:
                proposed[index] = value
        build_resistance_edits(self.path, self.inventory, proposed, validate_only=True)
        self.changes = proposed
        self._refresh(set(selected))

    def add_measurements(self, rows: list[Measurement]) -> None:
        start = max(len(self.inventory.resistance.records), max(self.changes, default=-1) + 1)
        proposed = self.changes.copy()
        proposed.update(enumerate(rows, start))
        build_resistance_edits(self.path, self.inventory, proposed, validate_only=True)
        self.changes = proposed
        with QSignalBlocker(self.search):
            self.search.clear()
        self._refresh(set(range(start, start + len(rows))))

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

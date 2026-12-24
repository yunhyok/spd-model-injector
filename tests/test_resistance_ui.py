import os
import time
from dataclasses import replace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
)

from spd_model_injector.core.resistance import Measurement, Terminal
from spd_model_injector.core.spd import (
    ConnectNode,
    scan_spd_inventory,
    write_spd_with_replacements,
)
from spd_model_injector.ui.main_window import MainWindow
from spd_model_injector.ui.resistance import MeasurementDialog, PowerConnections
from spd_model_injector.ui.workers import ScanWorker


def _wait(window):
    deadline = time.monotonic() + 10
    while window._busy or window._scan_thread is not None or window._export_thread is not None:
        assert time.monotonic() < deadline
        QApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture
def window(tmp_path):
    app = QApplication.instance() or QApplication([])
    blank = tmp_path / "blank.spd"
    blank.write_bytes(
        b".Connect U1 CPU\nA $Package.Node1!!A::VCC\nB $Package.Node2!!B::GND\nC $Package.Node5!!C::VCC\n.EndC\n"
        b".Connect U2 DIP\n1 $Package.Node3!!1::VCC\n2 $Package.Node4!!2::GND\n.EndC\n"
        b".PowerDC SimulationType = 1\n.EndPowerDC\n.NetList\nVCC -> PowerNets\nGND -> GroundNets\n.EndNetList\n"
    )
    source = tmp_path / "input.spd"
    write_spd_with_replacements(blank, source, [], {}, resistance_changes={
        0: Measurement("P-A", Terminal("U1", "VCC"), Terminal("U2", "VCC"), max_resistance="0.2"),
        1: Measurement("P-B", Terminal("U1", "GND"), Terminal("U2", "GND"), model=4, enabled=False),
        2: Measurement("Loop", Terminal("U2", "VCC"), Terminal("U2", "GND"), mode="Loop", short_vrm=True),
    })
    win = MainWindow(restore_model_library=False)
    win.load_spd(source)
    _wait(win)
    win.resistance_workspace_action.trigger()
    app.processEvents()
    yield win
    _wait(win)
    win.close()


def test_power_button_uses_staged_channels_and_component_assignments(window, tmp_path, monkeypatch):
    source = tmp_path / "channels.spd"
    source.write_bytes(
        b".PartialCkt SRC ExtNode = 1 2\n.EndPartialCkt\n"
        b".Connect VR1 OLD\n1 $Package.Node1::A\n2 $Package.Node2::B\n3 $Package.Node3::GND\n.EndC\n"
        b".Connect VR2 SRC\n1 $Package.Node4::C\n2 $Package.Node5::D\n3 $Package.Node6::E\n.EndC\n"
        b".Connect U1 CPU\n1 $Package.Node7::A\n2 $Package.Node8::B\n3 $Package.Node9::C\n"
        b"4 $Package.Node10::D\n5 $Package.Node11::GND\n6 $Package.Node12::E\n.EndC\n"
        b".NetList\nC Color = BLUE\nGND -> GroundNets\nA -> PowerNets\nB::Unselected\nD\nE::Unselected\n.EndNetList\n"
    )
    window.load_spd(source)
    _wait(window)
    tab = window.resistance_tab
    window.apply_refdes_component_changes(["VR1"], "SRC")
    window.set_channels_active(["A"], False)
    window._queue_dc_settings(["B"], lambda _: 1.25)
    window.move_channels_to_group(["C"], "PowerNets")
    window.channel_filter.setText("no visible rows")
    tab.search.setText("hidden")
    tab.table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    assert set(window._effective_power_nets()) == {"B", "C", "D"}

    def fill(dialog):
        panel = dialog.power
        ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled() and not dialog.mode.isEnabled() and not dialog.terminals
        assert panel.source.findText("OLD") == -1
        panel.source.setCurrentText("SRC")
        panel.destination.setCurrentText("CPU")
        assert panel.preview.rowCount() == 3 and ok.text() == "Add 3"
        panel.source_ref.setCurrentText("VR2")
        assert ok.text() == "Add 2" and panel.preview.item(0, 3).text() == "Not connected"
        panel.source_ref.setCurrentText("invalid")
        assert not ok.isEnabled()
        panel.source_ref.setCurrentIndex(0)
        assert ok.text() == "Add 3"
        dialog.spec.setText("0.003")
        dialog.model.setCurrentText("Multiple to Lumped")
        ok.click()
        return dialog.result()

    monkeypatch.setattr(MeasurementDialog, "exec", fill)
    tab.power_button.click()
    assert not tab.search.text() and set(tab.selected()) == {0, 1, 2}
    assert len(tab.changes) == 3
    output = tmp_path / "staged.spd"
    window.export_spd(output)
    _wait(window)
    saved = scan_spd_inventory(output)
    assert saved.resistance.active
    assert {r.net_name for r in saved.net_records if r.selected and r.group == "PowerNets"} == {"B", "C", "D"}
    assert saved.refdes_records[0].component_name == "SRC"
    rows = [r.value for r in saved.resistance.records]
    assert [(m.positive.refdes, m.positive.net, m.negative.refdes) for m in rows] == [
        ("VR1", "B", "U1"), ("VR2", "C", "U1"), ("VR2", "D", "U1")
    ]
    assert all(m.positive.net == m.negative.net and m.max_resistance == "0.003" and m.model == 3 for m in rows)
    tab.revert_selected()
    assert not tab.changes and window.dc_settings


def test_power_preview_handles_existing_pending_cancel_and_invalid_input(window, monkeypatch):
    tab = window.resistance_tab
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: messages.append(args[2]))
    window.set_channels_active(["VCC"], False)
    tab.power_button.click()
    assert "Channel List" in messages[-1] and not tab.changes
    window.set_channels_active(["VCC"], True)
    tab.search.setText("Loop")
    panel = PowerConnections(tab, window._effective_power_nets(), window.refdes_by_component)
    dialog = MeasurementDialog(tab, [], panel)
    panel.source.setCurrentText("CPU")
    panel.destination.setCurrentText("DIP")
    ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
    assert not ok.isEnabled() and panel.preview.item(0, 3).text() == "Already measured"
    panel.include_existing.click()
    assert ok.isEnabled() and ok.text() == "Add 1"
    dialog.spec.setText("-1")
    ok.click()
    assert not dialog.result() and not tab.changes and "DC-R Spec" in messages[-1]
    assert tab.search.text() == "Loop"
    dialog.spec.clear()
    ok.click()
    assert tab.selected() == [3] and tab.changes[3].positive.pins == ()
    panel = PowerConnections(tab, window._effective_power_nets(), window.refdes_by_component)
    dialog = MeasurementDialog(tab, [], panel)
    panel.source.setCurrentText("CPU")
    panel.destination.setCurrentText("DIP")
    assert panel.channels[0].existing == {("U1", "U2")}
    panel.include_existing.click()
    dialog.reject()
    assert list(tab.changes) == [3]


def test_power_batch_is_atomic_when_later_connection_overlaps(window):
    tab = window.resistance_tab
    tab.apply([0], {"name": "Pending"})
    before = tab.changes.copy()
    rows = [Measurement("Good", Terminal("U2", "VCC"), Terminal("U1", "VCC")),
            Measurement("Bad", Terminal("U1", "VCC"), Terminal("U1", "VCC"))]
    with pytest.raises(ValueError, match="overlapping"):
        tab.add_measurements(rows)
    assert tab.changes == before and tab.selected() == [0]


def test_power_enter_confirms_search_without_adding_and_large_preview_can_cancel(window, monkeypatch):
    tab = window.resistance_tab
    source, destination = tab.inventory.refdes_records
    groups = {"SRC": [replace(source, refdes_name=f"A{i}") for i in range(100)],
              "DST": [replace(destination, refdes_name=f"B{i}") for i in range(100)]}
    panel = PowerConnections(tab, ("VCC",), groups)
    dialog = MeasurementDialog(tab, [], panel)
    dialog.show()
    dialog.activateWindow()
    QApplication.processEvents()
    panel.source.setCurrentText("SRC")
    panel.destination.lineEdit().setFocus()
    QTest.keyClicks(panel.destination.lineEdit(), "DST")
    QTest.keyClick(panel.destination.lineEdit(), Qt.Key.Key_Return)
    QApplication.processEvents()
    assert dialog.isVisible() and not tab.changes
    assert panel.total == 10_000 and panel.preview.rowCount() == 1
    messages = []

    def cancel(*args):
        messages.append(args[2])
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "question", cancel)
    monkeypatch.setattr("spd_model_injector.ui.resistance.power_measurements",
                        lambda *a, **kw: pytest.fail("must not generate a cancelled batch"))
    dialog.accept()
    assert "10,000 measurements" in messages[0] and "30,000 pin mappings" in messages[0]
    assert not tab.changes and dialog.isVisible()
    panel.source_ref.setCurrentText("A1")
    assert panel.total == 100 and panel.confirm_size()
    dialog.reject()


def test_measurements_batch_filter_sort_delete_revert_and_clear(window):
    tab = window.resistance_tab
    tab.table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    tab.search.setText("p-")
    tab.table.sortByColumn(1, Qt.SortOrder.AscendingOrder)
    tab.table.selectAll()
    assert set(tab.selected()) == {0, 1}
    dialog = MeasurementDialog(tab, tab.selected())
    dialog.spec.setText("0.012")
    dialog.other_ckt.setCurrentText("No")
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert tab.value(0).enabled and not tab.value(1).enabled
    assert tab.value(1).model == 4 and tab.value(0).model == 1
    assert all(not tab.value(i).other_ckt and tab.value(i).max_resistance == "0.012" for i in (0, 1))
    assert window._has_staged_spd_changes()
    dialog = MeasurementDialog(tab, tab.selected())
    dialog.clear_spec.setChecked(True)
    dialog.accept()
    assert not tab.value(0).max_resistance and not tab.value(1).max_resistance
    tab.search.setText("U1 / VCC")
    tab.table.selectAll()
    tab.delete_button.click()
    assert tab.changes[0] is None and 2 not in tab.changes
    assert not tab.edit_button.isEnabled()
    tab.revert_button.click()
    assert set(tab.changes) == {1} and tab.value(0).max_resistance == "0.2"
    tab.clear_button.click()
    assert not window._has_staged_spd_changes()
    tab.mode_check.setChecked(True)
    assert window._has_staged_spd_changes()
    tab.clear_button.click()
    assert not tab.enable_mode


def test_large_batch_keeps_duplicate_names_distinct_through_sort_and_revert(window):
    tab = window.resistance_tab
    section = tab.inventory.resistance
    records = (section.records[0], section.records[2]) * 2048
    tab.load(tab.path, replace(tab.inventory, resistance=replace(section, records=records)))
    tab.table.selectAll()
    tab.table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    assert set(tab.selected()) == set(range(len(records)))
    dialog = MeasurementDialog(tab, tab.selected())
    dialog.enabled.setCurrentText("No")
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert len(tab.changes) == len(records) and all(not value.enabled for value in tab.changes.values())
    assert len(tab.selected()) == len(records) and len(tab.table.selectionModel().selection()) == 1
    tab.search.setText("P-A")
    tab.table.selectAll()
    tab.table.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    assert set(tab.selected()) == set(range(0, len(records), 2))
    tab.revert_selected()
    assert set(tab.changes) == set(range(1, len(records), 2))
    assert tab.summary.text() == "2048/4096 shown · 2048 selected · 2048 pending"


def test_unicode_filter_refreshes_after_rename_and_preserves_hidden_drafts(window):
    tab = window.resistance_tab
    tab.apply([0], {"name": "Straße 저항"})
    tab.search.setText("STRASSE")
    tab.table.selectAll()
    assert tab.selected() == [0]
    tab.apply(tab.selected(), {"name": "변경 저항"})
    assert not tab.selected() and tab.table.model().rowCount() == 0
    tab.search.setText("변경")
    assert tab.table.model().index(0, 1).data() == "변경 저항"
    tab.search.setText("Loop")
    tab.table.selectAll()
    tab.delete_selected()
    assert tab.changes[0].name == "변경 저항" and tab.changes[2] is None
    tab.search.clear()
    tab.table.selectRow(0)
    tab.table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    assert tab.selected() == [0] and tab.table.currentIndex().data(Qt.ItemDataRole.UserRole) == 0


def test_add_edit_delete_export_and_reload(window, tmp_path, monkeypatch):
    tab = window.resistance_tab
    initial = window.spd_path.read_bytes()
    tab.mode_check.setChecked(True)
    tab.table.selectRow(0)
    dialog = MeasurementDialog(tab, tab.selected())
    dialog.name.setText("Updated")
    dialog.spec.setText("0")
    dialog.accept()
    assert tab.changes[0].positive == window.inventory.resistance.records[0].value.positive
    tab.table.selectRow(1)
    tab.delete_button.click()
    tab.search.setText("Updated")
    dialog = MeasurementDialog(tab, [])
    dialog.mode.setCurrentText("Loop")
    assert dialog.short_vrm.currentData() is True
    dialog.model.setCurrentText("Multiple to Lumped")
    for editor, net in zip(dialog.terminals, ("VCC", "GND"), strict=True):
        editor.refdes.setCurrentText("U1")
        assert editor.net.count() == 2
        editor.net.setCurrentText(net)
    dialog.terminals[0].pins.setText("A")
    dialog.accept()
    assert tab.changes[3].name == "RESI_U1_VCC_GND"
    assert tab.selected() == [3] and not tab.search.text()
    assert tab.table.model().rowCount() == 4
    window._set_busy(True)
    assert not tab.table.isEnabled() and not tab.export_button.isEnabled()
    window._set_busy(False)
    out = tmp_path / "out.spd"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(out), ""))
    tab.export_button.click()
    _wait(window)
    assert window.spd_path.read_bytes() == initial
    result = scan_spd_inventory(out).resistance
    assert result.active and [r.value.name for r in result.records] == ["Updated", "Loop", "RESI_U1_VCC_GND"]
    assert result.records[0].value.max_resistance == "0"
    assert result.records[2].value.model == 3 and result.records[2].value.short_vrm
    assert len(tab.changes) == 3
    tab.search.setText("Loop")
    window.load_spd(out)
    _wait(window)
    assert not tab.changes and not tab.search.text() and tab.table.model().rowCount() == 3
    assert not window._has_staged_spd_changes()


def test_pin_picker_filter_preserves_hidden_selection_and_reset_uses_all(window, monkeypatch):
    dialog = MeasurementDialog(window.resistance_tab, [])
    editor = dialog.terminals[0]
    assert not editor.pick.isEnabled()
    editor.refdes.setCurrentText("U1")
    editor.net.setCurrentText("VCC")
    assert editor.pick.isEnabled()

    def select(picker):
        pins = picker.findChild(QListWidget)
        assert [pins.item(i).text() for i in range(pins.count())] == ["A", "C"]
        pins.item(0).setSelected(True)
        picker.findChild(QLineEdit).setText("C")
        assert pins.item(0).isHidden()
        pins.item(1).setSelected(True)
        assert picker.findChild(QLabel).text() == "2 of 2 selected"
        pins.item(1).setSelected(False)
        return QDialog.DialogCode.Accepted

    def reset(picker):
        assert picker.findChild(QListWidget).item(0).isSelected()
        buttons = picker.findChild(QDialogButtonBox)
        next(b for b in buttons.buttons() if b.text() == "Use all pins").click()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", select)
    editor.choose_pins(window.resistance_tab)
    assert editor.value().pins == ("A",)
    monkeypatch.setattr(QDialog, "exec", reset)
    editor.choose_pins(window.resistance_tab)
    assert editor.value().pins == ()


def test_bulk_pin_picker_restores_ranges_and_keeps_filtered_pins(window, monkeypatch):
    tab = window.resistance_tab
    dialog = MeasurementDialog(tab, [])
    editor = dialog.terminals[0]
    editor.refdes.setCurrentText("U1")
    editor.net.setCurrentText("VCC")
    nodes = [ConnectNode(f"A{i:04}", f"$Package.Node{i}::VCC", "VCC") for i in range(4096)]
    chosen = tuple(node.pin for node in nodes if node.pin != "A2000")
    editor.pins.setText(", ".join(chosen))
    monkeypatch.setattr("spd_model_injector.ui.resistance.terminal_nodes", lambda *_: nodes)

    def check(picker):
        pins = picker.findChild(QListWidget)
        assert len(pins.selectionModel().selection()) == 2
        picker.findChild(QLineEdit).setText("A2000")
        assert picker.findChild(QLabel).text() == "4095 of 4096 selected"
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", check)
    editor.choose_pins(tab)
    assert editor.value().pins == chosen


def test_spec_sort_handles_scientific_notation_and_keeps_row_identity(window):
    tab = window.resistance_tab
    tab.apply([0], {"max_resistance": "1e-3"})
    tab.apply([1], {"max_resistance": "0.12"})
    tab.table.sortByColumn(4, Qt.SortOrder.AscendingOrder)
    assert [tab.table.model().index(i, 4).data() for i in range(3)] == ["", "1e-3", "0.12"]
    tab.table.selectRow(1)
    assert tab.selected() == [0]


def test_inactive_net_warning_follows_channel_changes_and_selection(window):
    tab = window.resistance_tab
    tab.table.selectRow(0)
    window.set_channels_active(["VCC"], False)
    assert "Inactive NETs" in tab.hint.text() and "VCC" in tab.hint.text()
    tab.apply([0], {"model": 3})
    tab.table.clearSelection()
    assert "VCC" in tab.hint.text() and not window._effective_channel_active("VCC")
    window.set_channels_active(["VCC"], True)
    assert "Inactive NETs" not in tab.hint.text() and "current PowerDC mode" in tab.hint.text()
    tab.mode_check.click()
    assert "current PowerDC mode" not in tab.hint.text()


def test_bad_input_keeps_dialog_open_and_changes_unmodified(window, monkeypatch):
    tab = window.resistance_tab
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    dialog = MeasurementDialog(tab, [0])
    dialog.spec.setText("NaN")
    dialog.accept()
    assert "DC-R Spec" in warnings[-1] and not tab.changes
    dialog.spec.clear()
    dialog.name.setText("P-B")
    dialog.accept()
    assert "Duplicate" in warnings[-1] and not tab.changes
    dialog.name.setText("Fixed")
    dialog.terminals[0].pins.setText("missing")
    dialog.accept()
    assert "pins" in warnings[-1] and not tab.changes
    assert not dialog.result()
    tab.mode_check.click()
    window.copy_settings_dialog()
    assert "Export New SPD" in warnings[-1]


def test_scan_progress_accepts_large_spd_sizes(tmp_path):
    worker = ScanWorker(tmp_path / "board.spd")
    messages = []
    worker.progress.connect(lambda *args: messages.append(args))
    worker.progress.emit("Reading", 2**31 + 12, 2**32)
    assert messages == [("Reading", 2**31 + 12, 2**32)]

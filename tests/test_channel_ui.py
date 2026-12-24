import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QSplitter, QStyle, QStyleOptionViewItem
from openpyxl import load_workbook

from spd_model_injector.core.spd import DiffChannelRecord, PortRequest, scan_spd_inventory
from spd_model_injector.ui.main_window import MainWindow
from spd_model_injector.ui.workers import ExportWorker


_BOARD = (
    ".PartialCkt CAP ExtNode = 1 2\n"
    "C1 1 2 1u\n"
    ".EndPartialCkt\n"
    ".Connect C1 CAP Checked = 1\n"
    "1 $Package.Node1!!1::SIG_A\n"
    "2 $Package.Node2!!2::DGND\n"
    ".EndC\n"
    ".Port\n"
    ".EndPort\n"
    "* Net description lines\n"
    ".NetList\n"
    "\t::Unselected||DropShape RiseTime = 0ps %Coupling = 0\n"
    "\tSIG_A::Unselected Color = BLUE\n"
    "\tSIG_B::Unselected Color = BLUE\n"
    "\tCLK_P::Unselected Color = GREEN\n"
    "\tCLK_N Color = GREEN\n"
    "\tDGND -> GroundNets Color = BLUE Voltage = 0\n"
    "\tVDD_1 -> PowerNets::Unselected Color = RED\n"
    "\tVDD_2 Color = RED Voltage = 1.2 GroundNet = DGND\n"
    ".EndNetList\n"
    "* DiffChannel description lines\n"
    ".DiffChannels\n"
    'Diff_Channel_CLK_P_$_CLK_N "CLK_P" "CLK_N"\n'
    ".EndDiffChannels\n"
)


def _spin(app: QApplication, window: MainWindow) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and (window._busy or window._scan_thread is not None or window._export_thread is not None):
        app.processEvents()
        time.sleep(0.005)


def _load_window(tmp_path: Path, text: str = _BOARD) -> tuple[QApplication, MainWindow, Path]:
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "board.spd"
    source.write_text(text, encoding="utf-8", newline="\n")
    window = MainWindow(restore_model_library=False)
    window.load_spd(source)
    _spin(app, window)
    return app, window, source


def test_channel_panel_sits_right_of_refdes_and_groups_pwr_gnd_signal_and_diff(tmp_path: Path) -> None:
    _app, window, _source = _load_window(tmp_path)
    splitter = window.findChild(QSplitter, "work_splitter")
    assert splitter is not None and splitter.count() == 3
    assert splitter.widget(1) is window.refdes_panel
    assert splitter.widget(2) is window.channel_panel

    groups = [window.channel_tree.topLevelItem(i).text(0) for i in range(window.channel_tree.topLevelItemCount())]
    assert groups == ["PWR (1/2)", "GND (1/1)", "Signal (1/4)"]
    assert window._channel_group_items["PowerNets"].checkState(0) == Qt.CheckState.PartiallyChecked
    assert window._channel_group_items["GroundNets"].checkState(0) == Qt.CheckState.Checked
    assert window._channel_group_items[""].checkState(0) == Qt.CheckState.PartiallyChecked
    # Mixed diff pair (CLK_P inactive, CLK_N active) starts PartiallyChecked.
    pair_item = window._channel_diff_items["Diff_Channel_CLK_P_$_CLK_N"]
    assert pair_item.text(0) == "[Diff] CLK_P / CLK_N"
    assert pair_item.checkState(0) == Qt.CheckState.PartiallyChecked
    assert "7 channels (3 active, 1 diff)" in window.channel_summary.text()
    window.close()


def test_pending_dc_activation_matches_channel_tree_ports_and_revert(tmp_path, monkeypatch):
    _, window, _ = _load_window(tmp_path)
    window._queue_dc_settings(["VDD_1"], lambda _: 1.65)
    assert window._channel_net_items["VDD_1"].checkState(0) == Qt.CheckState.Checked
    assert "VDD_1" in window._effective_power_nets()
    warnings = []
    monkeypatch.setattr("spd_model_injector.ui.main_window.QMessageBox.warning", lambda *a: warnings.append(a[2]))
    window.set_channels_active(["VDD_1"], False)
    assert "DC settings" in warnings[-1] and "VDD_1" in window.dc_settings
    window.clear_dc_settings()
    assert not window._effective_channel_active("VDD_1")
    assert window._channel_net_items["VDD_1"].checkState(0) == Qt.CheckState.Unchecked
    window.close()


def test_channel_edits_preserve_pending_dc_and_port_dependencies(tmp_path, monkeypatch):
    _, window, _ = _load_window(tmp_path)
    warnings = []
    monkeypatch.setattr("spd_model_injector.ui.main_window.QMessageBox.warning", lambda *a: warnings.append(a[2]))
    window._queue_dc_settings(["VDD_1"], lambda _: 1.65)
    window.move_channels_to_group(["VDD_1"], "")
    window.set_channels_active(["DGND"], False)
    assert len(warnings) == 2 and all("DC settings" in warning for warning in warnings)
    assert window.dc_settings["VDD_1"].ground_net == "DGND"
    assert window._effective_channel_group("VDD_1") == "PowerNets"
    for name in ("DGND", "VDD_1"):
        assert window._effective_channel_active(name)
        assert window._channel_net_items[name].checkState(0) == Qt.CheckState.Checked
    window.clear_dc_settings()
    window.move_channels_to_group(["SIG_A"], "PowerNets")
    window.set_channels_active(["SIG_A"], True)
    window.pending_port_requests.append(PortRequest("C1", "SIG_A", "DGND"))
    window.revert_channel_changes()
    assert "Ports" in warnings[-1] and "SIG_A" in window._effective_power_nets()
    window.clear_pending_ports()
    window.revert_channel_changes()
    assert not window._has_channel_changes()
    window.close()


def test_dc_edit_keeps_port_candidates_until_a_required_net_changes(tmp_path):
    _, window, _ = _load_window(tmp_path, _BOARD.replace("!!1::SIG_A", "!!1::VDD_2"))
    window.power_net_list.item(0).setCheckState(Qt.CheckState.Checked)
    window.port_refdes_table.expandAll()
    candidate = window.port_refdes_table.topLevelItem(0).child(0)
    window.port_refdes_table.setCurrentItem(candidate)
    window._queue_dc_settings(["VDD_1"], lambda _: 1.65)
    assert window._selected_port_refdes_names() == ["C1"]
    assert window.generate_port_action.isEnabled()
    assert window.port_refdes_table.topLevelItem(0).isExpanded()
    window.set_channels_active(["VDD_2"], False)
    assert not window.generate_port_action.isEnabled()
    assert window.port_refdes_table.topLevelItemCount() == 0
    window.close()


def test_port_readiness_uses_effective_dgnd_without_rebuilding_active_nets(tmp_path, monkeypatch):
    _, window, _ = _load_window(tmp_path)
    window.set_channels_active(["VDD_1"], True)
    calls = []
    monkeypatch.setattr(window, "_effective_active_net_names", lambda: calls.append(True) or ("DGND",))
    for row in range(window.power_net_list.count()):
        window.power_net_list.item(row).setCheckState(Qt.CheckState.Checked)
    window._update_generate_port_state()
    assert window._auto_reference_net() == "DGND" and not calls
    window.channel_activation_changes["DGND"] = False
    assert window._auto_reference_net() is None
    window.close()


def test_excel_uses_staged_power_net_and_original_pin_order(tmp_path):
    _, window, _ = _load_window(tmp_path, _BOARD.replace("!!1::SIG_A", "!!1::SIG_B").replace("!!2::DGND", "!!2::SIG_A"))
    window.move_channels_to_group(["SIG_A"], "PowerNets")
    window.set_channels_active(["SIG_A"], True)
    out = tmp_path / "refs.xlsx"
    window.export_refdes_excel(out)
    book = load_workbook(out)
    assert book.active["D2"].value == "SIG_A"
    book.close()
    window.move_channels_to_group(["SIG_B"], "PowerNets")
    window.set_channels_active(["SIG_B"], True)
    window.export_refdes_excel(out)
    book = load_workbook(out)
    assert book.active["D2"].value == "SIG_B"
    book.close()
    window.close()


def test_channel_filter_checkboxes_and_diff_pair_sync(tmp_path: Path) -> None:
    _app, window, _source = _load_window(tmp_path)

    # Filtering by one diff leg shows the pair and both legs, hiding non-matching groups.
    window.channel_filter.setText("clk_p")
    assert window._channel_group_items["PowerNets"].isHidden()
    assert window._channel_group_items["GroundNets"].isHidden()
    assert not window._channel_group_items[""].isHidden()
    assert not window._channel_diff_items["Diff_Channel_CLK_P_$_CLK_N"].isHidden()
    assert window._channel_net_items["SIG_A"].isHidden()
    assert window._visible_channel_names() == ["CLK_P", "CLK_N"]

    # Checking the diff pair activates both legs together.
    pair_item = window._channel_diff_items["Diff_Channel_CLK_P_$_CLK_N"]
    pair_item.setCheckState(0, Qt.CheckState.Checked)
    assert window.channel_activation_changes == {"CLK_P": True}
    assert window._channel_net_items["CLK_P"].checkState(0) == Qt.CheckState.Checked
    assert window._channel_net_items["CLK_N"].checkState(0) == Qt.CheckState.Checked

    # Unchecking Signal group while filtered only deactivates visible nets (CLK_P, CLK_N).
    window._channel_group_items[""].setCheckState(0, Qt.CheckState.Unchecked)
    assert window.channel_activation_changes == {"CLK_N": False}
    assert window._effective_channel_active("CLK_P") is False
    assert window._effective_channel_active("CLK_N") is False
    assert window._effective_channel_active("VDD_2") is True

    window.channel_filter.clear()
    assert not window._channel_group_items["PowerNets"].isHidden()
    assert not window._channel_net_items["SIG_A"].isHidden()
    window.close()


def test_context_menu_select_all_deselect_all_group_move_and_diff_pair_ungroup(tmp_path: Path, monkeypatch) -> None:
    _app, window, _source = _load_window(tmp_path)

    class FakeAction:
        def __init__(self, text: str) -> None:
            self.text = text
            self.enabled = True

        def setEnabled(self, value: bool) -> None:
            self.enabled = value

    chosen_label = {"prefix": ""}
    seen_menus: list[list[tuple[str, bool]]] = []

    class FakeMenu:
        def __init__(self, _parent) -> None:
            self.actions: list[FakeAction] = []

        def addAction(self, text: str) -> FakeAction:
            action = FakeAction(text)
            self.actions.append(action)
            return action

        def addSeparator(self) -> None:
            return None

        def exec(self, _pos):
            seen_menus.append([(a.text, a.enabled) for a in self.actions])
            return next((a for a in self.actions if a.text.startswith(chosen_label["prefix"]) and a.enabled), None)

    monkeypatch.setattr("spd_model_injector.ui.main_window.QMenu", FakeMenu)

    # Activate All via context menu.
    chosen_label["prefix"] = "Activate All"
    window._show_channel_context_menu(window.channel_tree.rect().center())
    assert all(window._effective_channel_active(r.net_name) for r in window.inventory.net_records)

    # Deactivate All via context menu.
    chosen_label["prefix"] = "Deactivate All"
    window._show_channel_context_menu(window.channel_tree.rect().center())
    assert all(not window._effective_channel_active(r.net_name) for r in window.inventory.net_records)

    # Select SIG_A and SIG_B -> Pair as Differential via context menu.
    window.channel_tree.clearSelection()
    window._channel_net_items["SIG_A"].setSelected(True)
    window._channel_net_items["SIG_B"].setSelected(True)
    chosen_label["prefix"] = "Pair as Differential"
    pos = window.channel_tree.visualItemRect(window._channel_net_items["SIG_A"]).center()
    window._show_channel_context_menu(pos)
    assert any(p.net_a == "SIG_A" and p.net_b == "SIG_B" for p in window.diff_channels)
    assert "Diff_Channel_SIG_A_$_SIG_B" in window._channel_diff_items

    # Ungroup Differential on the pair item.
    window.channel_tree.clearSelection()
    pair_item = window._channel_diff_items["Diff_Channel_SIG_A_$_SIG_B"]
    pair_item.setSelected(True)
    chosen_label["prefix"] = "Ungroup Differential"
    window._show_channel_context_menu(window.channel_tree.visualItemRect(pair_item).center())
    assert all(p.name != "Diff_Channel_SIG_A_$_SIG_B" for p in window.diff_channels)

    # Move CLK_P (diff member) to PWR -> moves CLK_P to PWR and automatically ungroups its diff pair.
    window._channel_diff_items["Diff_Channel_CLK_P_$_CLK_N"].setExpanded(True)
    window.channel_tree.clearSelection()
    clk_item = window._channel_net_items["CLK_P"]
    clk_item.setSelected(True)
    chosen_label["prefix"] = "Move to PWR"
    window._show_channel_context_menu(window.channel_tree.visualItemRect(clk_item).center())
    assert window.channel_group_changes["CLK_P"] == "PowerNets"
    assert window.diff_channels == []

    # Move VDD_2 to Signal -> removes it from DC Setting table as well.
    window.channel_tree.clearSelection()
    vdd2_item = window._channel_net_items["VDD_2"]
    vdd2_item.setSelected(True)
    chosen_label["prefix"] = "Move to Signal"
    window._show_channel_context_menu(window.channel_tree.visualItemRect(vdd2_item).center())
    assert window.channel_group_changes["VDD_2"] == ""
    dc_nets = [window.dc_table.item(r, 0).text() for r in range(window.dc_table.rowCount())]
    assert "VDD_2" not in dc_nets and "CLK_P" in dc_nets

    # Revert restores original activation, groups, and diff pairs.
    chosen_label["prefix"] = "Revert Channel Changes"
    window._show_channel_context_menu(window.channel_tree.rect().center())
    assert not window._has_channel_changes()
    assert len(window.diff_channels) == 1
    window.close()


def test_channel_edits_end_to_end_export_and_reload(tmp_path: Path) -> None:
    app, window, source = _load_window(tmp_path)
    output = tmp_path / "exported.spd"

    window.set_channels_active(["SIG_A", "SIG_B", "VDD_1"], True)
    window.pair_channels_as_differential("SIG_A", "SIG_B")
    window.move_channels_to_group(["VDD_2"], "")
    assert window._has_staged_spd_changes()

    window._set_busy(True)
    assert not window.channel_tree.isEnabled() and not window.channel_filter.isEnabled()
    window._set_busy(False)
    assert window.channel_tree.isEnabled() and window.channel_filter.isEnabled()

    worker = ExportWorker(
        source, output, window.blocks, {},
        channel_activation_changes=dict(window.channel_activation_changes),
        channel_group_changes=dict(window.channel_group_changes),
        diff_channels=list(window.diff_channels),
        inventory=window.inventory,
    )
    assert worker.channel_activation_changes == {"SIG_A": True, "SIG_B": True, "VDD_1": True}
    assert worker.channel_group_changes == {"VDD_2": ""}
    assert len(worker.diff_channels) == 2

    window.export_spd(output)
    _spin(app, window)

    reloaded_inv = scan_spd_inventory(output)
    by_name = {r.net_name: r for r in reloaded_inv.net_records}
    assert by_name["SIG_A"].selected is True and by_name["SIG_B"].selected is True
    assert by_name["VDD_1"].selected is True and by_name["VDD_1"].group == "PowerNets"
    assert by_name["VDD_2"].group == "" and by_name["VDD_2"].voltage == ""
    assert reloaded_inv.diff_channels == (
        DiffChannelRecord("Diff_Channel_CLK_P_$_CLK_N", "CLK_P", "CLK_N"),
        DiffChannelRecord("Diff_Channel_SIG_A_$_SIG_B", "SIG_A", "SIG_B"),
    )

    # Reload into UI clears pending flags and renders the exported state.
    window.load_spd(output)
    _spin(app, window)
    assert not window._has_channel_changes()
    assert "Diff_Channel_SIG_A_$_SIG_B" in window._channel_diff_items
    assert window._effective_channel_group("VDD_2") == ""
    window.close()


def test_channel_multiselect_checkbox_click_toggles_all_selected_rows(tmp_path: Path) -> None:
    app, window, _source = _load_window(tmp_path)
    window.resize(1200, 800)
    window.show()
    app.processEvents()
    tree = window.channel_tree

    def checkbox_center(item):
        idx = tree.indexFromItem(item, 0)
        opt = QStyleOptionViewItem()
        tree.initViewItemOption(opt)
        opt.rect = tree.visualRect(idx)
        opt.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        return tree.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, opt, tree).center()

    vdd1 = window._channel_net_items["VDD_1"]
    vdd2 = window._channel_net_items["VDD_2"]
    sig_a = window._channel_net_items["SIG_A"]
    sig_b = window._channel_net_items["SIG_B"]
    diff_clk = window._channel_diff_items["Diff_Channel_CLK_P_$_CLK_N"]

    # Multi-select across PWR, Signal, and a Differential Pair, then click SIG_A's checkbox.
    for item in (vdd1, sig_a, sig_b, diff_clk):
        item.setSelected(True)
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, checkbox_center(sig_a))
    for name in ("VDD_1", "SIG_A", "SIG_B", "CLK_P", "CLK_N"):
        assert window._effective_channel_active(name) is True
    assert set(tree.selectedItems()) == {vdd1, sig_a, sig_b, diff_clk}

    # Clicking again immediately deactivates all selected rows together.
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, checkbox_center(sig_a))
    for name in ("VDD_1", "SIG_A", "SIG_B", "CLK_P", "CLK_N"):
        assert window._effective_channel_active(name) is False
    assert set(tree.selectedItems()) == {vdd1, sig_a, sig_b, diff_clk}

    # Clicking an unselected row's checkbox only toggles that row (leaves selected rows untouched).
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, checkbox_center(vdd2))
    assert window._effective_channel_active("VDD_2") is False
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, checkbox_center(vdd2))
    assert window._effective_channel_active("VDD_2") is True
    assert window._effective_channel_active("SIG_A") is False
    assert window._effective_channel_active("VDD_1") is False

    # Filtering hides non-matching selected rows; toggling visible selected row leaves hidden ones untouched.
    window.channel_filter.setText("SIG_A")
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, checkbox_center(sig_a))
    assert window._effective_channel_active("SIG_A") is True
    assert window._effective_channel_active("SIG_B") is False
    assert window._effective_channel_active("VDD_1") is False

    # Clicking row text (not checkbox) collapses selection normally.
    window.channel_filter.clear()
    tree.clearSelection()
    sig_a.setSelected(True)
    sig_b.setSelected(True)
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, tree.visualItemRect(sig_b).center())
    assert tree.selectedItems() == [sig_b]
    assert window._effective_channel_active("SIG_B") is False
    window.close()

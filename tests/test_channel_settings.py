from pathlib import Path

import pytest

from spd_model_injector.core.spd import (
    DcSetting,
    DiffChannelRecord,
    PortRequest,
    VrmSinkSetting,
    format_diff_channel_name,
    scan_spd_inventory,
    write_spd_with_replacements,
)


@pytest.mark.parametrize("suffix, changes, expected", [
    ('.VRM Name = "V1" OutputCurrent = 1\n.EndVRM\n',
     {"vrm_sink_settings": [VrmSinkSetting("VRM", "V1", (("OutputCurrent", "3"),))]}, "OutputCurrent = 3"),
    (".Connect C1 CAP Checked = 1\n.EndC\n", {"refdes_activation_status_changes": {"C1": "Disabled"}},
     ".Connect C1 CAP Usage = 0b111000"),
    (".PowerDC SimulationType = 1\n.EndPowerDC\n", {"enable_resistance_mode": True}, ".PowerDC SimulationType = 3"),
])
def test_diff_insertion_preserves_adjacent_edits(tmp_path, suffix, changes, expected):
    source = tmp_path / "board.spd"
    source.write_bytes((".NetList\nA\nB\n.EndNetList\n" + suffix).encode())
    out = tmp_path / "out.spd"
    pair = DiffChannelRecord("AB", "A", "B")
    write_spd_with_replacements(source, out, [], {}, diff_channels=[pair], **changes)
    assert scan_spd_inventory(out).diff_channels == (pair,)
    assert expected in out.read_text()


@pytest.mark.parametrize("section", [
    '.DiffChannels\nCD "C" "D" Delay = 0ps\n.EndDiffChannels\n',
    '.diffchannels\nCD "C" "D"\n.enddiffchannels\n',
    '.DiffChannels\nPAIR "A" "B"\nPAIR "C" "D"\n.EndDiffChannels\n',
])
def test_unsupported_pairs_prevent_ambiguous_group_and_pair_edits(tmp_path, section):
    source = tmp_path / "board.spd"
    source.write_bytes((".NetList\nA\nB\nC\nD\n.EndNetList\n" + section).encode())
    out = tmp_path / "out.spd"
    inv = scan_spd_inventory(source)
    assert inv.diff_error and not inv.diff_channels
    with pytest.raises(ValueError, match="DiffChannels"):
        write_spd_with_replacements(source, out, [], {}, channel_group_changes={"C": "PowerNets"})
    with pytest.raises(ValueError, match="DiffChannels"):
        write_spd_with_replacements(source, out, [], {}, diff_channels=[DiffChannelRecord("AB", "A", "B")])
    assert not out.exists()


def test_group_rebuild_and_activation_reject_ambiguous_netlist(tmp_path):
    source = tmp_path / "board.spd"
    out = tmp_path / "out.spd"
    original = ".NetList\nMOVE\nDUP Color = BLUE\nDUP::Unselected Color = RED\n.EndNetList\n"
    source.write_bytes(original.encode())
    with pytest.raises(ValueError, match="Duplicate .NetList"):
        write_spd_with_replacements(source, out, [], {}, channel_group_changes={"MOVE": "PowerNets"})
    source.write_bytes((original + "  .NetList\nX\n  .EndNetList\n").encode())
    with pytest.raises(ValueError, match="Unknown NET"):
        write_spd_with_replacements(source, out, [], {}, channel_activation_changes={"MOVE": False})
    assert not out.exists()


def test_diff_ungroup_preserves_comments(tmp_path):
    source = tmp_path / "pairs.spd"
    source.write_bytes(b'.NetList\nA\nB\n.EndNetList\n.DiffChannels\n* keep this note\nAB "A" "B"\n.EndDiffChannels\n')
    out = tmp_path / "out.spd"
    write_spd_with_replacements(source, out, [], {}, diff_channels=[])
    assert "* keep this note\n" in out.read_text() and not scan_spd_inventory(out).diff_channels


_SAMPLE_SPD = (
    ".PartialCkt CAP ExtNode = 1 2\n"
    "C1 1 2 1u\n"
    ".EndPartialCkt\n"
    ".Connect C1 CAP Checked = 1\n"
    "1 $Package.Node1!!1::SIG_PWR\n"
    "2 $Package.Node2!!2::DGND\n"
    ".EndC\n"
    ".Port\n"
    ".EndPort\n"
    "* Net description lines\n"
    ".NetList\n"
    "\t::Unselected||DropShape RiseTime = 0ps %Coupling = 0\n"
    "\tSIG_A::Unselected||DropShape Color = BLUE\n"
    "\tGroundNets Color = LIME\n"
    "\tSIG_B Color = YELLOW\n"
    "\tPowerNets Color = RED\n"
    "\tSIG_PWR::Unselected Color = 0xFF79CB\n"
    "\tCLK_P::Unselected Color = GREEN\n"
    "\tCLK_N::Unselected Color = GREEN\n"
    "\tDGND -> GroundNets Color = BLUE Voltage = 0\n"
    "\tAGND::Unselected Color = OLIVE\n"
    "\tVDD_1 -> PowerNets::Unselected||DropShape Color = RED Voltage = 0.9 GroundNet = DGND\n"
    "\tVDD_2 Color = 0x00FF6A Voltage = 1.2\n"
    "\tVDD_3::Unselected Color = RED\n"
    ".EndNetList\n"
    "NetListFlag = 11111111-22222222-33333333-44444444\n"
    "\n"
    "* DiffChannel description lines\n"
    ".DiffChannels\n"
    'Diff_Channel_CLK_P_$_CLK_N "CLK_P" "CLK_N"\n'
    ".EndDiffChannels\n"
    "\n"
    "* NetAlias description lines\n"
)


def test_scan_parses_all_net_groups_and_diff_channels(tmp_path: Path) -> None:
    source = tmp_path / "board.spd"
    source.write_text(_SAMPLE_SPD, encoding="utf-8", newline="\n")

    inv = scan_spd_inventory(source)

    assert [(r.net_name, r.group, r.selected) for r in inv.net_records] == [
        ("SIG_A", "", False),
        ("SIG_B", "", True),
        ("SIG_PWR", "", False),
        ("CLK_P", "", False),
        ("CLK_N", "", False),
        ("DGND", "GroundNets", True),
        ("AGND", "GroundNets", False),
        ("VDD_1", "PowerNets", False),
        ("VDD_2", "PowerNets", True),
        ("VDD_3", "PowerNets", False),
    ]
    assert inv.diff_channels == (
        DiffChannelRecord("Diff_Channel_CLK_P_$_CLK_N", "CLK_P", "CLK_N"),
    )
    assert inv.netlist_section_start_offset is not None
    assert inv.netlist_section_end_offset is not None
    assert inv.diff_section_start_offset is not None
    assert inv.diff_section_end_offset is not None


def test_write_activation_changes_updates_only_changed_lines_preserving_flags(tmp_path: Path) -> None:
    source = tmp_path / "board.spd"
    output = tmp_path / "out.spd"
    source.write_text(_SAMPLE_SPD, encoding="utf-8", newline="\n")
    inv = scan_spd_inventory(source)

    write_spd_with_replacements(
        source, output, inv.blocks, {},
        channel_activation_changes={
            "SIG_A": True,
            "SIG_B": False,
            "AGND": True,
            "VDD_1": True,
            "VDD_2": False,
        },
        inventory=inv,
    )

    text = output.read_text(encoding="utf-8")
    assert "\tSIG_A||DropShape Color = BLUE\n" in text
    assert "\tSIG_B::Unselected Color = YELLOW\n" in text
    assert "\tAGND Color = OLIVE\n" in text
    assert "\tVDD_1 -> PowerNets||DropShape Color = RED Voltage = 0.9 GroundNet = DGND\n" in text
    assert "\tVDD_2::Unselected Color = 0x00FF6A Voltage = 1.2\n" in text
    # Untouched lines remain byte-identical.
    assert "\tVDD_3::Unselected Color = RED\n" in text
    assert "NetListFlag = 11111111-22222222-33333333-44444444\n" in text

    fresh = scan_spd_inventory(output)
    states = {r.net_name: r.selected for r in fresh.net_records}
    assert states["SIG_A"] is True and states["SIG_B"] is False
    assert states["AGND"] is True and states["VDD_1"] is True and states["VDD_2"] is False


def test_move_between_pwr_and_signal_promotes_new_group_leader_and_combines_dc_and_port(tmp_path: Path) -> None:
    source = tmp_path / "board.spd"
    output = tmp_path / "out.spd"
    source.write_text(_SAMPLE_SPD, encoding="utf-8", newline="\n")
    inv = scan_spd_inventory(source)

    write_spd_with_replacements(
        source, output, inv.blocks, {},
        refdes_records=inv.refdes_records,
        channel_activation_changes={"SIG_PWR": True, "VDD_1": True},
        channel_group_changes={"VDD_1": "", "SIG_PWR": "PowerNets"},
        dc_settings=[DcSetting("SIG_PWR", 1.8, "DGND")],
        port_requests=[PortRequest("C1", "SIG_PWR", "DGND")],
        inventory=inv,
    )

    text = output.read_text(encoding="utf-8")
    # VDD_1 moved to Signal without -> PowerNets and without DC Voltage/GroundNet.
    assert "\tVDD_1||DropShape Color = RED\n" in text
    # VDD_2 became the new PowerNets leader with -> PowerNets.
    assert "\tVDD_2 -> PowerNets Color = 0x00FF6A Voltage = 1.2\n" in text
    # SIG_PWR moved into PowerNets with DC setting applied and activated.
    assert "\tSIG_PWR Color = 0xFF79CB Voltage = 1.8 GroundNet = DGND\n" in text
    assert 'Port1_C1_1::SIG_PWR Auto GenFromCktInstance="C1" GenFromCktModel="CAP"\n' in text

    fresh = scan_spd_inventory(output)
    by_name = {r.net_name: r for r in fresh.net_records}
    assert by_name["VDD_1"].group == "" and by_name["VDD_1"].selected is True
    assert by_name["VDD_2"].group == "PowerNets" and by_name["VDD_2"].selected is True
    assert by_name["SIG_PWR"].group == "PowerNets" and by_name["SIG_PWR"].selected is True
    assert by_name["SIG_PWR"].voltage == "1.8" and by_name["SIG_PWR"].ground_net == "DGND"
    assert fresh.existing_port_keys == (("C1", "SIG_PWR"),)


def test_move_signal_to_pwr_when_powernets_was_absent_and_remove_all_powernets(tmp_path: Path) -> None:
    source = tmp_path / "no_pwr.spd"
    step1 = tmp_path / "with_pwr.spd"
    step2 = tmp_path / "back_to_sig.spd"
    source.write_text(
        ".NetList\n"
        "\tSIG_1::Unselected Color = BLUE\n"
        "\tDGND -> GroundNets Color = BLUE Voltage = 0\n"
        ".EndNetList\n",
        encoding="utf-8", newline="\n",
    )
    inv = scan_spd_inventory(source)
    write_spd_with_replacements(
        source, step1, inv.blocks, {},
        channel_group_changes={"SIG_1": "PowerNets"},
        inventory=inv,
    )
    assert "\tSIG_1 -> PowerNets::Unselected Color = BLUE\n" in step1.read_text(encoding="utf-8")

    inv2 = scan_spd_inventory(step1)
    assert {r.net_name: r.group for r in inv2.net_records} == {"DGND": "GroundNets", "SIG_1": "PowerNets"}
    write_spd_with_replacements(
        step1, step2, inv2.blocks, {},
        channel_group_changes={"SIG_1": ""},
        inventory=inv2,
    )
    inv3 = scan_spd_inventory(step2)
    assert {r.net_name: r.group for r in inv3.net_records} == {"SIG_1": "", "DGND": "GroundNets"}


def test_diff_channels_add_remove_and_insert_when_section_missing(tmp_path: Path) -> None:
    source = tmp_path / "board.spd"
    added = tmp_path / "added.spd"
    cleared = tmp_path / "cleared.spd"
    source.write_text(_SAMPLE_SPD, encoding="utf-8", newline="\n")
    inv = scan_spd_inventory(source)

    new_pair = DiffChannelRecord(format_diff_channel_name("SIG_A", "SIG_B"), "SIG_A", "SIG_B")
    write_spd_with_replacements(
        source, added, inv.blocks, {},
        diff_channels=[*inv.diff_channels, new_pair],
        inventory=inv,
    )
    inv_added = scan_spd_inventory(added)
    assert inv_added.diff_channels == (*inv.diff_channels, new_pair)
    assert 'Diff_Channel_SIG_A_$_SIG_B "SIG_A" "SIG_B"\n' in added.read_text(encoding="utf-8")

    # Removing all diff pairs removes the .DiffChannels wrapper while preserving the comment header.
    write_spd_with_replacements(added, cleared, inv_added.blocks, {}, diff_channels=[], inventory=inv_added)
    cleared_text = cleared.read_text(encoding="utf-8")
    assert ".DiffChannels" not in cleared_text
    assert "* DiffChannel description lines\n" in cleared_text
    inv_cleared = scan_spd_inventory(cleared)
    assert inv_cleared.diff_channels == ()

    # Re-adding into an SPD without .DiffChannels inserts right after "* DiffChannel description lines".
    readded = tmp_path / "readded.spd"
    write_spd_with_replacements(cleared, readded, inv_cleared.blocks, {}, diff_channels=[new_pair], inventory=inv_cleared)
    readded_text = readded.read_text(encoding="utf-8")
    assert "* DiffChannel description lines\n.DiffChannels\nDiff_Channel_SIG_A_$_SIG_B \"SIG_A\" \"SIG_B\"\n.EndDiffChannels\n" in readded_text

    # Minimal SPD without "* DiffChannel description lines" keeps NetListFlag attached to .EndNetList.
    minimal = tmp_path / "minimal.spd"
    minimal_out = tmp_path / "minimal_out.spd"
    minimal.write_text(
        ".NetList\n\tA Color = BLUE\n\tB Color = BLUE\n.EndNetList\nNetListFlag = AAAA\n",
        encoding="utf-8", newline="\n",
    )
    inv_min = scan_spd_inventory(minimal)
    pair_ab = DiffChannelRecord(format_diff_channel_name("A", "B"), "A", "B")
    write_spd_with_replacements(minimal, minimal_out, inv_min.blocks, {}, diff_channels=[pair_ab], inventory=inv_min)
    min_text = minimal_out.read_text(encoding="utf-8")
    assert ".EndNetList\nNetListFlag = AAAA\n\n* DiffChannel description lines\n.DiffChannels\n" in min_text
    assert scan_spd_inventory(minimal_out).diff_channels == (pair_ab,)


@pytest.mark.parametrize("kwargs, match", [
    ({"channel_activation_changes": {"NO_NET": True}}, "Unknown NET"),
    ({"channel_activation_changes": {"SIG_A": 1}}, "boolean"),
    ({"channel_group_changes": {"DGND": "PowerNets"}}, "Only Signal and PowerNets"),
    ({"channel_group_changes": {"SIG_A": "GroundNets"}}, "Unsupported channel group"),
    ({"channel_group_changes": {"CLK_P": "PowerNets"}}, "Differential pair members must be Signal"),
    ({"diff_channels": [DiffChannelRecord("Diff_X", "SIG_A", "VDD_2")]}, "must be Signal"),
    ({"diff_channels": [DiffChannelRecord("Diff_X", "SIG_A", "SIG_A")]}, "two distinct NETs"),
    (
        {"diff_channels": [
            DiffChannelRecord("Diff_1", "SIG_A", "SIG_B"),
            DiffChannelRecord("Diff_2", "SIG_B", "CLK_P"),
        ]},
        "more than one differential pair",
    ),
])
def test_channel_and_diff_validation_rejects_invalid_requests_without_touching_output(tmp_path: Path, kwargs, match) -> None:
    source = tmp_path / "board.spd"
    output = tmp_path / "out.spd"
    source.write_text(_SAMPLE_SPD, encoding="utf-8", newline="\n")
    output.write_text("sentinel", encoding="utf-8")
    inv = scan_spd_inventory(source)

    with pytest.raises(ValueError, match=match):
        write_spd_with_replacements(source, output, inv.blocks, {}, inventory=inv, **kwargs)
    assert output.read_text(encoding="utf-8") == "sentinel"

from dataclasses import replace
from pathlib import Path

import pytest

from spd_model_injector.core import spd
from spd_model_injector.core.resistance import (
    Measurement,
    Terminal,
    build_resistance_edits,
    plan_power_channels,
    power_measurements,
)
from spd_model_injector.core.spd import (
    DcSetting,
    PortRequest,
    VrmSinkSetting,
    scan_spd_inventory,
    write_spd_with_replacements,
)

PARTS = """\
.Connect U1 FPGA
A1 $Package.Node11!!A1::+3_3V
A2 $Package.Node12!!A2::+3_3V
B1 $Package.Node13!!B1::GND
.EndC
.Connect U2 LOAD
1 $Package.Node21!!1::+3_3V
2 $Package.Node22!!2::GND
.EndC
"""
NETS = """\
.NetList
+3_3V -> PowerNets Voltage = 3.3 GroundNet = GND
GND -> GroundNets
SIG -> SignalNets
.EndNetList
"""
PINS = """\
.Pin Name = "Positive Pin"
.Map CircuitName = U1 CircuitPinName = A1
.Node Name = Node11!!A1::+3_3V
.EndMap
.EndPin
.Pin Name = "Negative Pin"
.Map CircuitName = U2 CircuitPinName = 1
.Node Name = Node21!!1::+3_3V
.EndMap
.EndPin
"""
FIRST = '.Resistance Mode = 0 Model = 4 ShortVRM = 0 Name = "R1" Extra = "Model = 1"\n' + PINS + ".EndResistance\n"
SECOND = '.Resistance Model = 2 OtherCKT = 0 MaxResistance = 0 Name = "R2" Checked = 0\n' + PINS + ".EndResistance\n"
POWERDC = ('.PowerDC MeshX = 200 SimulationType = 3\n.VRM OutputCurrent = 1 Name = "VR"\n.EndVRM\n'
           + FIRST + SECOND + '* ConstraintDisc description lines\n.EndPowerDC\n')
BOARD = PARTS + POWERDC + NETS
NEW = Measurement("R3", Terminal("U1", "+3_3V"), Terminal("U1", "GND"),
                  mode="Loop", model=3, short_vrm=True, max_resistance="2.5e-3")


def _write(path: Path, text: str) -> Path:
    path.write_bytes(text.replace("\n", "\r\n").encode())
    return path


def test_power_connections_match_on_net_before_pairing_and_use_all_pins(tmp_path, monkeypatch):
    source = _write(tmp_path / "in.spd", PARTS +
                    ".Connect U3 FPGA\n1 $Package.Node31::B\n2 $Package.Node32::+3_3V\n.EndC\n"
                    ".Connect U4 LOAD\n1 $Package.Node41::B\n2 $Package.Node42::C\n.EndC\n" +
                    NETS.replace("GND ->", "B\nC\nD\nGND ->"))
    inv = scan_spd_inventory(source)
    groups = inv.refdes_by_component
    channels = plan_power_channels(source, inv, {}, inv.power_nets, groups["FPGA"], groups["LOAD"])
    assert [(c.net, c.pair_count) for c in channels] == [("+3_3V", 2), ("B", 1), ("C", 0), ("D", 0)]
    assert channels[0].sources == {"U1": 2, "U3": 1}
    assert channels[0].pin_count(False) == 5
    rows = power_measurements(channels, inv.resistance, {}, model=3, max_resistance="0.005")
    assert [(m.positive.refdes, m.negative.refdes, m.positive.net) for m in rows] == [
        ("U1", "U2", "+3_3V"), ("U3", "U2", "+3_3V"), ("U3", "U4", "B")
    ]
    assert all(m.positive.net == m.negative.net and m.mode == "Partial" for m in rows)
    reads = []
    read = spd.read_connect_nodes

    def counted(path, record):
        reads.append(record.refdes_name)
        return read(path, record)

    monkeypatch.setattr(spd, "read_connect_nodes", counted)
    output = tmp_path / "out.spd"
    write_spd_with_replacements(source, output, [], {}, inventory=inv, resistance_changes=dict(enumerate(rows)))
    assert sorted(reads) == ["U1", "U2", "U3", "U4"]
    saved = scan_spd_inventory(output)
    assert saved.resistance.records[0].value.positive.pins == ("A1", "A2")
    assert all(r.value.model == 3 and r.value.max_resistance == "0.005" for r in saved.resistance.records)
    again = plan_power_channels(output, saved, {}, saved.power_nets,
                                saved.refdes_by_component["FPGA"], saved.refdes_by_component["LOAD"])
    assert power_measurements(again, saved.resistance, {}) == []
    assert again[0].pin_count(False) == 0 and again[0].pin_count(True) == 5


def test_power_connections_match_effective_rows_direction_and_pin_scope(tmp_path):
    source = _write(tmp_path / "in.spd", BOARD)
    inv = scan_spd_inventory(source)
    a, b = inv.refdes_records

    def plan(changes, left=a, right=b):
        return plan_power_channels(source, inv, changes, inv.power_nets, [left], [right])

    assert plan({}, a, a)[0].pair_count == 0
    assert plan({}, a, a)[0].pin_count(True) == 0
    # The saved Partial uses only A1. The Loop uses a different measurement type.
    added, = power_measurements(plan({}), inv.resistance, {})
    assert added.name == "RESI_U1_U2_+3_3V"
    changes = {2: added}
    assert power_measurements(plan(changes), inv.resistance, changes) == []
    assert plan(changes, b, a)[0].existing == set()
    assert plan({2: replace(added, negative=Terminal("U2", "GND"))})[0].existing == set()
    assert plan({2: replace(added, positive=Terminal("U1", "+3_3V", ("A1", "bad")))})[0].existing == set()
    extra, = power_measurements(plan(changes), inv.resistance, changes, include_existing=True)
    assert extra.name == added.name + "_2"
    changes = {0: added, 1: None}
    assert plan(changes)[0].existing == {("U1", "U2")}
    assert not plan({0: None})[0].existing


def test_power_names_reserve_deleted_and_staged_names_case_insensitively(tmp_path):
    source = _write(tmp_path / "in.spd", BOARD.replace('"R1"', '"resi_u1_u2_+3_3v"'))
    inv = scan_spd_inventory(source)
    changes = {0: None, 2: replace(NEW, name="RESI_U1_U2_+3_3V_2")}
    channels = plan_power_channels(source, inv, changes, inv.power_nets, inv.refdes_records[:1], inv.refdes_records[1:])
    added, = power_measurements(channels, inv.resistance, changes)
    assert added.name == "RESI_U1_U2_+3_3V_3"
    assert build_resistance_edits(source, inv, {2: changes[2], 3: added}, validate_only=True) == []


def test_edit_and_delete_by_index_then_add_and_reload(tmp_path):
    source = _write(tmp_path / "source.spd", BOARD.replace(FIRST, FIRST * 2))
    before = source.read_bytes()
    inv = scan_spd_inventory(source)
    a, duplicate, b = inv.resistance.records
    assert inv.resistance.active and a.value == duplicate.value
    assert a.value == Measurement("R1", Terminal("U1", "+3_3V", ("A1",)), Terminal("U2", "+3_3V", ("1",)), model=4)
    assert b.value == replace(a.value, name="R2", mode="Loop", model=2, enabled=False,
                              other_ckt=False, short_vrm=True, max_resistance="0")
    changed = replace(duplicate.value, name="Edited row", model=1, mode="Loop", enabled=False, other_ckt=False,
                      max_resistance="0.05", short_vrm=True)
    out = tmp_path / "new.spd"
    write_spd_with_replacements(source, out, [], {}, inventory=inv, resistance_changes={1: changed, 2: None, 3: NEW})
    assert source.read_bytes() == before
    raw = out.read_bytes()
    assert b"\r" not in raw
    text = raw.decode()
    assert FIRST in text and SECOND not in text and text.count(PINS) == 2
    assert text.count('Extra = "Model = 1"') == 2
    assert text.startswith(BOARD.split(FIRST)[0]) and text.endswith(BOARD.split(SECOND)[1])
    assert ".Map CircuitName = U1 CircuitPinName = A2\n.Node Name = Node12!!A2::+3_3V\n" in text
    assert [r.value for r in scan_spd_inventory(out).resistance.records] == [
        a.value, changed, replace(NEW, positive=Terminal("U1", "+3_3V", ("A1", "A2")),
                                  negative=Terminal("U1", "GND", ("B1",))),
    ]


def test_measurement_only_export_preserves_duplicate_unrelated_ports(tmp_path):
    ports = ".Port\nPort1_X::VDD Auto\nPort1_X::VDD Auto\n.EndPort\n"
    source = _write(tmp_path / "in.spd", ports + BOARD)
    out = tmp_path / "out.spd"
    write_spd_with_replacements(source, out, [], {}, resistance_changes={0: None})
    assert out.read_text() == ports + BOARD.replace(FIRST, "")


def test_rewire_select_pins_and_clear_limit_without_affecting_neighbors(tmp_path):
    source = _write(tmp_path / "source.spd", BOARD)
    out = tmp_path / "out.spd"
    inv = scan_spd_inventory(source)
    changed = replace(inv.resistance.records[1].value, positive=Terminal("U1", "+3_3V", ("A2",)),
                      negative=Terminal("U1", "+3_3V", ("A1",)), max_resistance="", enabled=True)
    write_spd_with_replacements(source, out, [], {}, resistance_changes={1: changed})
    assert scan_spd_inventory(out).resistance.records[1].value == changed
    assert "MaxResistance" not in out.read_text() and FIRST in out.read_text()


def test_repeated_terminal_lookups_reuse_only_the_current_operation(tmp_path, monkeypatch):
    source = _write(tmp_path / "source.spd", BOARD)
    inv = scan_spd_inventory(source)
    reads = []
    read = spd.read_connect_nodes

    def counted(path, record):
        reads.append(record.refdes_name)
        return read(path, record)

    monkeypatch.setattr(spd, "read_connect_nodes", counted)
    changes = {i: replace(NEW, name=f"Batch {i}", positive=Terminal("U1", "+3_3V", ("A1" if i % 2 else "A2",)))
               for i in range(2, 102)}
    assert build_resistance_edits(source, inv, changes, validate_only=True) == []
    assert reads == ["U1"]
    edits = build_resistance_edits(source, inv, changes)
    assert reads == ["U1", "U1"]
    assert len(edits) == 1 and edits[0][2].count(".EndResistance") == 100
    assert edits[0][2].count("CircuitPinName = A1") == edits[0][2].count("CircuitPinName = A2") == 50
    changes[102] = replace(NEW, positive=Terminal("U1", "+3_3V", ("A3",)))
    with pytest.raises(ValueError, match="Missing or duplicate pins"):
        build_resistance_edits(source, inv, changes, validate_only=True)
    assert reads == ["U1", "U1", "U1"]


def test_manual_nodes_are_preserved_when_editing_properties(tmp_path):
    custom = '.Pin Name = "Positive Pin"\n.Node Name = Node1::VCC\n.EndPin\n'
    source = _write(tmp_path / "in.spd", BOARD.replace(PINS, custom))
    out = tmp_path / "out.spd"
    record = scan_spd_inventory(source).resistance.records[0]
    assert record.value.positive is None
    write_spd_with_replacements(source, out, [], {}, resistance_changes={0: replace(record.value, enabled=False)})
    assert out.read_text().count(custom) == 2
    with pytest.raises(ValueError, match="Custom pin mappings"):
        write_spd_with_replacements(source, out, [], {}, resistance_changes={0: NEW})


def test_create_powerdc_and_port_at_same_boundary_and_apply_channel_and_dc(tmp_path):
    source = _write(tmp_path / "old.spd", PARTS + NETS)
    out = tmp_path / "new.spd"
    write_spd_with_replacements(source, out, [], {}, resistance_changes={0: NEW},
                                port_requests=[PortRequest("U1", "+3_3V", "GND")],
                                dc_settings=[DcSetting("+3_3V", 3.2, "GND")],
                                channel_activation_changes={"SIG": False})
    reread = scan_spd_inventory(out)
    assert len(reread.port_records) == 1
    assert reread.resistance.active and reread.resistance.records[0].value.name == NEW.name
    assert reread.power_net_records[0].voltage == "3.2"
    assert "SIG" not in reread.net_names


@pytest.mark.parametrize("enable", [False, True])
def test_preserve_other_powerdc_setup_unless_switching_mode_explicitly(tmp_path, enable):
    source = _write(tmp_path / "in.spd", BOARD.replace(FIRST + SECOND, "").replace("SimulationType = 3", "SimulationType = 1"))
    out = tmp_path / "out.spd"
    write_spd_with_replacements(source, out, [], {}, resistance_changes={0: NEW}, enable_resistance_mode=enable,
                                vrm_sink_settings=[VrmSinkSetting("VRM", "VR", (("OutputCurrent", "3"),))])
    assert scan_spd_inventory(out).resistance.active == enable
    assert '.VRM OutputCurrent = 3 Name = "VR"' in out.read_text()
    assert f".PowerDC MeshX = 200 SimulationType = {3 if enable else 1}" in out.read_text()


def test_partialckt_resistance_text_ignored_and_other_sections_untouched(tmp_path):
    embedded = ".PartialCkt cap ExtNode = 1 2\n" + POWERDC + ".EndPartialCkt\n"
    source = _write(tmp_path / "in.spd", embedded + BOARD)
    out = tmp_path / "out.spd"
    inv = scan_spd_inventory(source)
    assert len(inv.resistance.records) == 2
    write_spd_with_replacements(source, out, inv.blocks, {}, inventory=inv, resistance_changes={0: None, 1: None})
    assert out.read_text() == embedded + BOARD.replace(FIRST + SECOND, "")


@pytest.mark.parametrize("changes", [
    {"name": ""}, {"name": 'broken"'}, {"name": "bad\n.EndPowerDC"}, {"name": "r1"},
    {"mode": "X"}, {"model": True}, {"model": 5}, {"enabled": 2}, {"other_ckt": "1"},
    {"max_resistance": "nan"}, {"max_resistance": "-0.1"}, {"max_resistance": "1e500"},
    {"max_resistance": "1_0"}, {"positive": Terminal("NOPE", "GND")},
    {"positive": Terminal("U2", "ABSENT")}, {"positive": Terminal("U1", "+3_3V", ("A2", "A2"))},
    {"positive": Terminal("U1", "+3_3V", ("A3",))}, {"positive": NEW.negative},
])
def test_invalid_values_never_replace_output(tmp_path, changes):
    source = _write(tmp_path / "in.spd", BOARD)
    out = _write(tmp_path / "out.spd", "previous output")
    with pytest.raises(ValueError):
        write_spd_with_replacements(source, out, [], {}, resistance_changes={2: replace(NEW, **changes)})
    assert out.read_bytes() == b"previous output"


@pytest.mark.parametrize("bad", [
    POWERDC + POWERDC, POWERDC.replace(".EndResistance", "", 1), POWERDC.replace(".EndPowerDC", ""),
    POWERDC.replace(".EndResistance", ".Sink\n.EndSink\n.EndResistance", 1), POWERDC.replace("Mode = 0", "Mode = 0 Mode = 1"),
    POWERDC.replace('Name = "R1"', 'Name = "R1'),
    POWERDC.replace(".EndResistance", ".EndResistance .Sink", 1),
    POWERDC.replace(PINS, "+ Checked = 0\n" + PINS), FIRST,
])
def test_unsafe_boundaries_disable_only_measurement_changes(tmp_path, bad):
    source = _write(tmp_path / "bad.spd", PARTS + bad + NETS)
    out = tmp_path / "out.spd"
    inv = scan_spd_inventory(source)
    assert inv.resistance.error
    with pytest.raises(ValueError):
        write_spd_with_replacements(source, out, [], {}, inventory=inv, resistance_changes={0: None})
    assert not out.exists()
    write_spd_with_replacements(source, out, [], {}, inventory=inv)
    assert out.read_text() == source.read_text()


def test_recheck_offsets_and_pin_identifiers(tmp_path):
    source = _write(tmp_path / "in.spd", BOARD)
    out = tmp_path / "out.spd"
    inv = scan_spd_inventory(source)
    stale = replace(inv, resistance=replace(inv.resistance, insertion=0))
    with pytest.raises(ValueError, match="metadata changed"):
        write_spd_with_replacements(source, out, [], {}, inventory=stale, resistance_changes={2: NEW})
    _write(source, BOARD.replace("Node13!!B1", "Node11!!B1"))
    with pytest.raises(ValueError, match="overlapping"):
        write_spd_with_replacements(source, out, [], {}, resistance_changes={2: NEW})
    _write(source, PARTS + BOARD)
    with pytest.raises(ValueError, match="duplicate RefDes"):
        write_spd_with_replacements(source, out, [], {}, resistance_changes={2: NEW})
    assert not out.exists()

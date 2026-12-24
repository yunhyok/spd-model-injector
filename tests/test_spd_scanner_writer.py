from pathlib import Path

import pytest

from spd_model_injector.core import spd
from spd_model_injector.core.spd import PortRequest, read_block_body, read_connect_nodes, scan_spd, scan_spd_inventory, write_spd_with_replacements


def test_export_preserves_existing_output_on_write_failure(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.spd"
    output = tmp_path / "output.spd"
    source.write_bytes(b"Title\n.PartialCkt CAP ExtNode = 1 2\nR1 1 2 1\n.EndPartialCkt\n")
    output.write_bytes(b"previous successful export")
    inventory = scan_spd_inventory(source)

    def fail_copy(src, dst, start, end, pending_cr, **kwargs):
        dst.write(b"incomplete")
        raise OSError("disk full")

    monkeypatch.setattr(spd, "_copy_range", fail_copy)
    with pytest.raises(OSError, match="disk full"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, inventory=inventory)
    assert output.read_bytes() == b"previous successful export"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["output.spd", "source.spd"]


@pytest.mark.parametrize("with_inventory", [False, True])
def test_export_rejects_source_changed_since_scan(tmp_path: Path, with_inventory: bool) -> None:
    source = tmp_path / "source.spd"
    output = tmp_path / "output.spd"
    source.write_bytes(b"Title\n.PartialCkt CAP ExtNode = 1 2\nR1 1 2 1\n.EndPartialCkt\n")
    inventory = scan_spd_inventory(source)
    source.write_bytes(b"Added line\n" + source.read_bytes())
    with pytest.raises(ValueError, match="changed since scan"):
        write_spd_with_replacements(source, output, inventory.blocks, {"CAP": "C1 1 2 1u\n"},
                                    inventory=inventory if with_inventory else None)
    assert not output.exists()


@pytest.mark.parametrize("body", ["R1 1 2 1\n", ".PartialCkt OTHER ExtNode = 1 2\n.EndPartialCkt\n"])
def test_scan_rejects_unterminated_or_nested_partialckt(tmp_path: Path, body: str) -> None:
    source = tmp_path / "bad.spd"
    source.write_text(".PartialCkt CAP ExtNode = 1 2\n" + body, encoding="utf-8")
    with pytest.raises(ValueError, match="PartialCkt"):
        scan_spd_inventory(source)


def test_writer_converts_pasted_subckt_and_rejects_structural_markers(tmp_path: Path) -> None:
    source = tmp_path / "source.spd"
    output = tmp_path / "output.spd"
    source.write_bytes(b".PartialCkt CAP ExtNode = A B\nR1 A B 1\n.EndPartialCkt\n")
    inventory = scan_spd_inventory(source)
    write_spd_with_replacements(source, output, inventory.blocks,
                                {"CAP": ".SUBCKT CAP P N\nC1 P N 1u\n.ENDS CAP\n"})
    expected = b".PartialCkt CAP ExtNode = A B\nC1 A B 1u\n.EndPartialCkt\n"
    assert output.read_bytes() == expected
    with pytest.raises(ValueError, match="PartialCkt"):
        write_spd_with_replacements(source, output, inventory.blocks,
                                    {"CAP": ".EndPartialCkt\n.PartialCkt OTHER ExtNode = A B\n"})
    assert output.read_bytes() == expected


def test_scan_spd_reads_partialckt_blocks_and_extnode_continuations(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        "Title Example\n"
        ".PartialCkt C1 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
        ".PartialCkt U1 ExtNode =  LGA_A1 LGA_A2\n"
        "+ LGA_A3 LGA_A4\n"
        "R LGA_A1 LGA_A2 1\n"
        ".EndPartialCkt\n"
        "Tail\n",
        encoding="utf-8",
        newline="\n",
    )

    blocks = scan_spd(spd_path)

    assert [block.component_name for block in blocks] == ["C1", "U1"]
    assert blocks[0].ext_nodes == ["1", "2"]
    assert blocks[1].ext_nodes == ["LGA_A1", "LGA_A2", "LGA_A3", "LGA_A4"]
    assert read_block_body(spd_path, blocks[1]) == "R LGA_A1 LGA_A2 1\n"


def test_scan_spd_reports_progress_while_searching_large_files(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        "Title\n"
        + ("* filler line\n" * 2000)
        + ".PartialCkt C1 ExtNode =  1 2\n"
        + "C 1 2 1u\n"
        + ".EndPartialCkt\n",
        encoding="utf-8",
        newline="\n",
    )
    events: list[tuple[str, int, int]] = []

    blocks = scan_spd(spd_path, progress_callback=lambda message, current, total: events.append((message, current, total)))

    assert [block.component_name for block in blocks] == ["C1"]
    assert events[0][0] == "Opening SPD file"
    assert any(message.startswith("Found C1") for message, _, _ in events)
    assert events[-1][0] == "Scan complete: 1 PartialCkt blocks, 0 RefDes records"
    assert events[-1][1] == events[-1][2] == spd_path.stat().st_size


@pytest.mark.parametrize("window", [13, 32, 64])
def test_scan_windows_keep_offsets_and_skip_geometry(tmp_path, monkeypatch, window):
    monkeypatch.setattr(spd, "_SCAN_WINDOW", window)
    source = tmp_path / "windows.spd"
    raw = (
        b".partialckt IC ExtNode = a\r\n+ b\r\n.Connect IGNORE ME\r\n.NetList\r\n.EndPartialCkt\r\n"
        + b"geometry\r\n" * 100 + b"geometry" * 100 + b"\r\n"
        b".PartialCkt C ExtNode = 1 2\r\nC 1 2 10p\r\n.EndPartialCkt\r\n"
        b".Connect U1 IC\r\n+ Usage = 0b1000\r\n+ $Package.Node1::VDD\r\n- $Package.Node2::GND\r\n.EndC\r\n"
        b".NetList\r\nVDD -> PowerNets\r\nGND -> GroundNets\r\n.EndNetList"
    )
    source.write_bytes(raw)
    decode = spd._decode_line

    def decode_header(line):
        assert b"geometry" not in line
        return decode(line)

    monkeypatch.setattr(spd, "_decode_line", decode_header)
    events = []
    inv = scan_spd_inventory(source, lambda *args: events.append(args))
    first, second = inv.blocks
    assert first.block_start_offset == 0 and first.ext_nodes == ["a", "b"]
    assert (first.start_line, first.end_line, second.start_line, second.end_line) == (1, 5, 107, 109)
    assert raw[second.body_start_offset:second.body_end_offset] == b"C 1 2 10p\r\n"
    record, = inv.refdes_records
    assert record.activation_status == "Enabled" and record.package_node_count == 2
    assert raw[record.connect_line_end_offset:].startswith(b"+ $Package.")
    assert inv.power_nets == ("VDD",) and inv.ground_nets == ("GND",)
    offsets = [pos for message, pos, _ in events if message == "Locating SPD sections"]
    assert offsets == sorted(set(offsets)) and len(offsets) > 5
    assert events[-1][0].startswith("Scan complete") and events[-1][1:] == (len(raw), len(raw))


def test_scan_and_export_detect_changes_during_progress(tmp_path, monkeypatch):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_bytes(b"geometry\n" * 100)
    output.write_bytes(b"previous")
    monkeypatch.setattr(spd, "_SCAN_WINDOW", 64)
    monkeypatch.setattr(spd, "_CHUNK_SIZE", 32)

    def change_file(message, current, total):
        if message == "Reading simulation settings" or (message == "Writing new SPD" and current == 64):
            with source.open("ab") as handle:
                handle.write(b"changed\n")

    with pytest.raises(ValueError, match="changed during scan"):
        scan_spd_inventory(source, change_file)
    inv = scan_spd_inventory(source)
    monkeypatch.setattr(spd, "_scan_port_and_netlist", lambda *a, **k: pytest.fail("unnecessary re-scan"))
    with pytest.raises(ValueError, match="changed during export"):
        write_spd_with_replacements(source, output, [], {}, inventory=inv, progress_callback=change_file)
    assert output.read_bytes() == b"previous"
    assert not list(tmp_path.glob("*.tmp"))


def test_port_batch_reads_each_instance_once_and_preserves_terminal_roles(tmp_path, monkeypatch):
    source = tmp_path / "ports.spd"
    source.write_bytes(
        b".Connect U1 IC\n1 $Package.Node1::A\n2 $Package.Node2::B\n"
        b"3 $Package.Node12::GND\n4 $Package.Node3::GND\n.EndC\n"
        b".Port\nPort1_U2::A Auto\n+ PositiveTerminal $Package.Node5::A\n"
        b"+ $Package.Node6::NegativeTerminal\n+ NegativeTerminal $Package.Node7::GND\n.EndPort\n"
        b".NetList\nA -> PowerNets\nB\nGND -> GroundNets\n.EndNetList\n"
    )
    inv = scan_spd_inventory(source)
    port, = inv.port_records
    assert (port.positive_node_count, port.negative_node_count) == (2, 1)
    calls = []

    def read(path, record):
        calls.append(record.refdes_name)
        return read_connect_nodes(path, record)

    monkeypatch.setattr(spd, "read_connect_nodes", read)
    batch = [PortRequest("U1", net, "GND") for net in ("A", "B")]
    first, second = spd.validate_port_requests(source, batch, inventory=inv)
    assert calls == ["U1"]
    assert first[3] == second[3] == ("$Package.Node3::GND", "$Package.Node12::GND")


def test_scan_spd_handles_non_utf8_partialckt_body_lines(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_bytes(
        b"Title\n"
        b".PartialCkt C1 ExtNode =  1 2\n"
        b"\xff\xfe body bytes only need offset scanning\n"
        b".EndPartialCkt\n"
        b"Tail\n"
    )

    blocks = scan_spd(spd_path)

    assert [block.component_name for block in blocks] == ["C1"]
    assert blocks[0].body_end_offset > blocks[0].body_start_offset


def test_scan_spd_inventory_reads_refdes_activation_statuses(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        "Title Example\n"
        ".PartialCkt CAP_0402 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
        ".PartialCkt RES_0402 ExtNode =  A B\n"
        "R A B 1\n"
        ".EndPartialCkt\n"
        ".Connect C100_0 CAP_0402 Checked = 1\n"
        ".Connect C285_0 CAP_0402 Usage = 0b1000 Checked = 1\n"
        ".Connect C104_14 CAP_0402 Usage = 0b111000 Checked = 1\n"
        ".Connect R1 RES_0402 Usage = 0b1010 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert [block.component_name for block in inventory.blocks] == ["CAP_0402", "RES_0402"]
    assert [(record.component_name, record.refdes_name, record.activation_status) for record in inventory.refdes_records] == [
        ("CAP_0402", "C100_0", "Automatic"),
        ("CAP_0402", "C285_0", "Enabled"),
        ("CAP_0402", "C104_14", "Disabled"),
        ("RES_0402", "R1", "Unknown"),
    ]
    assert [record.refdes_name for record in inventory.refdes_by_component["CAP_0402"]] == [
        "C100_0",
        "C285_0",
        "C104_14",
    ]
    assert [record.refdes_name for record in inventory.refdes_by_component["RES_0402"]] == ["R1"]


def test_scan_spd_inventory_records_connect_line_locations(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        "Title\n"
        ".Connect C100_0 CAP_0402 Usage = 0b1000 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    record = inventory.refdes_records[0]
    assert record.connect_line_start_offset == len("Title\n")
    assert record.connect_line_end_offset == spd_path.stat().st_size
    assert record.connect_line == ".Connect C100_0 CAP_0402 Usage = 0b1000 Checked = 1\n"


def test_scan_spd_inventory_reads_primary_net_name_from_connect_node_lines(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        ".Connect C100_0 CAP_0402 Checked = 1\n"
        "1 $Package.Node6430!!1::5V_A\n"
        "2 $Package.Node13541!!2::GND\n"
        ".EndC\n"
        ".Connect C101_0 CAP_0402 Checked = 1\n"
        "1 $Package.Node7!!1\n"
        ".EndC\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert [(record.refdes_name, record.net_name) for record in inventory.refdes_records] == [
        ("C100_0", "5V_A"),
        ("C101_0", ""),
    ]


def test_scan_spd_inventory_uses_first_net_bearing_pin_after_unannotated_pin(tmp_path: Path) -> None:
    spd_path = tmp_path / "late-net.spd"
    spd_path.write_text(
        ".Connect U1 DUT Checked = 1\n"
        "A1 $Package.Node1!!A1\n"
        "A2 $Package.Node2!!A2::VDD\n"
        "A3 $Package.Node3!!A3::GND\n"
        ".EndC\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert inventory.refdes_records[0].net_name == "VDD"


def test_scan_spd_inventory_reads_primary_net_name_from_alphanumeric_pin(tmp_path: Path) -> None:
    spd_path = tmp_path / "lga.spd"
    spd_path.write_text(
        ".Connect LGA LGA-ALL Usage = 0b1000 Checked = 1\n"
        "A10 $Package.Node20666!!A10::DGND\n"
        "AA1 $Package.Node20667!!AA1::VDD\n"
        ".EndC\n"
        ".Connect LGA_GND LGA-GND Usage = 0b1000 Checked = 1\n"
        "A10 $Package.Node20668!!A10::DGND\n"
        ".EndC\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert [(record.refdes_name, record.net_name) for record in inventory.refdes_records] == [
        ("LGA", "VDD"),
        ("LGA_GND", "DGND"),
    ]


def test_scan_spd_inventory_prefers_power_net_for_swapped_decap_pins(tmp_path: Path) -> None:
    spd_path = tmp_path / "decaps.spd"
    spd_path.write_text(
        ".Connect C_NORM CAP_0402 Checked = 1\n"
        "1 $Package.Node1!!1::5V_A\n"
        "2 $Package.Node2!!2::DGND\n"
        ".EndC\n"
        ".Connect C_SWAP CAP_0402 Checked = 1\n"
        "1 $Package.Node3!!1::DGND\n"
        "2 $Package.Node4!!2::5V_A\n"
        ".EndC\n"
        ".Connect C_SWAP_OFF CAP_0402 Checked = 1\n"
        "1 $Package.Node5!!1::DGND\n"
        "2 $Package.Node6!!2::VDD_OFF\n"
        ".EndC\n"
        ".Connect C_CUSTOM_GND CAP_0402 Checked = 1\n"
        "1 $Package.Node7!!1::MY_REF\n"
        "2 $Package.Node8!!2::3V3_AUX\n"
        ".EndC\n"
        ".Connect C_SIGNED CAP_0402 Checked = 1\n"
        "1 $Package.Node9!!1::DGND\n"
        "2 $Package.Node10!!2::+3_3V\n"
        ".EndC\n"
        ".Connect C_BOTH_GND CAP_0402 Checked = 1\n"
        "1 $Package.Node11!!1::DGND\n"
        "2 $Package.Node12!!2::AGND\n"
        ".EndC\n"
        ".Connect C_BOTH_PWR CAP_0402 Checked = 1\n"
        "1 $Package.Node13!!1::5V_A\n"
        "2 $Package.Node14!!2::+3_3V\n"
        ".EndC\n"
        ".Connect C_3PIN CAP_3T Checked = 1\n"
        "1 $Package.Node15!!1::DGND\n"
        "2 $Package.Node16!!2::VDD_CORE\n"
        "3 $Package.Node17!!3::DGND\n"
        ".EndC\n"
        ".Connect C_TRAILING CAP_0402 Checked = 1\n"
        "1 $Package.Node18!!1::DGND * inline note\n"
        "2 $Package.Node19!!2::5V_A * inline note\n"
        ".EndC\n"
        ".NetList\n"
        "\tDGND -> GroundNets Color = YELLOW Voltage = 0\n"
        "\tAGND Color = YELLOW\n"
        "\tMY_REF::Unselected Color = GRAY\n"
        "\t5V_A -> PowerNets Color = RED\n"
        "\t+3_3V Color = RED\n"
        "\tVDD_CORE Color = RED\n"
        "\tVDD_OFF::Unselected Color = BLUE\n"
        ".EndNetList\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert [(record.refdes_name, record.net_name) for record in inventory.refdes_records] == [
        ("C_NORM", "5V_A"),
        ("C_SWAP", "5V_A"),
        ("C_SWAP_OFF", "VDD_OFF"),
        ("C_CUSTOM_GND", "3V3_AUX"),
        ("C_SIGNED", "+3_3V"),
        ("C_BOTH_GND", "DGND"),
        ("C_BOTH_PWR", "5V_A"),
        ("C_3PIN", "VDD_CORE"),
        ("C_TRAILING", "5V_A"),
    ]


def test_scan_spd_inventory_prefers_non_ground_net_without_netlist(tmp_path: Path) -> None:
    spd_path = tmp_path / "no-netlist-decaps.spd"
    spd_path.write_text(
        ".Connect C1 CAP_0402 Checked = 1\n"
        "1 $Package.Node1!!1::DGND\n"
        "2 $Package.Node2!!2::5V_A\n"
        ".EndC\n"
        ".Connect C2 CAP_0402 Checked = 1\n"
        "1 $Package.Node3!!1::VSS_CORE\n"
        "2 $Package.Node4!!2::VDD_1V8\n"
        ".EndC\n"
        ".Connect C3 CAP_0402 Checked = 1\n"
        "1 $Package.Node5!!1::DGND/0\n"
        "2 $Package.Node6!!2::VDD_GND_SENSE\n"
        ".EndC\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert [(record.refdes_name, record.net_name) for record in inventory.refdes_records] == [
        ("C1", "5V_A"),
        ("C2", "VDD_1V8"),
        ("C3", "VDD_GND_SENSE"),
    ]


def test_scan_spd_inventory_ignores_comments_inside_netlist(tmp_path: Path) -> None:
    spd_path = tmp_path / "comment-netlist.spd"
    spd_path.write_text(
        ".Port\n.EndPort\n"
        ".NetList\n"
        "\t* Top comment\n"
        "\tDGND -> GroundNets Color = YELLOW\n"
        "\t* Ground section comment\n"
        "\tVDD_A -> PowerNets Color = RED\n"
        "\t* Power section comment\n"
        "\tVDD_B Color = RED\n"
        ".EndNetList\n",
        encoding="utf-8",
        newline="\n",
    )

    inventory = scan_spd_inventory(spd_path)

    assert inventory.ground_nets == ("DGND",)
    assert inventory.power_nets == ("VDD_A", "VDD_B")
    assert inventory.net_names == ("DGND", "VDD_A", "VDD_B")
    assert [record.net_name for record in inventory.power_net_records] == ["VDD_A", "VDD_B"]


def test_write_spd_replaces_only_changed_partialckt_bodies_and_keeps_lf(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_text(
        "Title Example\n"
        ".PartialCkt C1 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
        ".PartialCkt U1 ExtNode =  A B C\n"
        "+ D\n"
        "R A B 1\n"
        ".EndPartialCkt\n",
        encoding="utf-8",
        newline="\n",
    )
    blocks = scan_spd(spd_path)

    write_spd_with_replacements(
        spd_path,
        output_path,
        blocks,
        {"C1": "* source preserved\nC01 1 N01 3.3e-11\nR01 N01 2 0.1\n"},
    )

    output_bytes = output_path.read_bytes()
    assert b"\r\n" not in output_bytes
    assert output_path.read_text(encoding="utf-8") == (
        "Title Example\n"
        ".PartialCkt C1 ExtNode =  1 2\n"
        "* source preserved\n"
        "C01 1 N01 3.3e-11\n"
        "R01 N01 2 0.1\n"
        ".EndPartialCkt\n"
        ".PartialCkt U1 ExtNode =  A B C\n"
        "+ D\n"
        "R A B 1\n"
        ".EndPartialCkt\n"
    )


def test_write_spd_replaces_refdes_component_and_preserves_connect_attributes(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_text(
        "Title Example\n"
        ".PartialCkt CAP_0402 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
        ".PartialCkt CAP_0603 ExtNode =  1 2\n"
        "C 1 2 2u\n"
        ".EndPartialCkt\n"
        ".Connect C100_0 CAP_0402 Usage = 0b1000 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )
    inventory = scan_spd_inventory(spd_path)

    write_spd_with_replacements(
        spd_path,
        output_path,
        inventory.blocks,
        {},
        refdes_component_changes={"C100_0": "CAP_0603"},
        refdes_records=inventory.refdes_records,
    )

    assert ".Connect C100_0 CAP_0603 Usage = 0b1000 Checked = 1\n" in output_path.read_text(encoding="utf-8")


def test_write_spd_replaces_refdes_activation_status_and_preserves_connect_attributes(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_text(
        "Title Example\n"
        ".Connect C100_0 CAP_0402 Checked = 1\n"
        ".Connect C285_0 CAP_0402 Usage = 0b1000 Checked = 1\n"
        ".Connect C104_14 CAP_0402 Usage = 0b111000 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )
    inventory = scan_spd_inventory(spd_path)

    write_spd_with_replacements(
        spd_path,
        output_path,
        inventory.blocks,
        {},
        refdes_activation_status_changes={
            "C100_0": "Enabled",
            "C285_0": "Disabled",
            "C104_14": "Automatic",
        },
        refdes_records=inventory.refdes_records,
    )

    assert output_path.read_text(encoding="utf-8") == (
        "Title Example\n"
        ".Connect C100_0 CAP_0402 Usage = 0b1000 Checked = 1\n"
        ".Connect C285_0 CAP_0402 Usage = 0b111000 Checked = 1\n"
        ".Connect C104_14 CAP_0402 Checked = 1\n"
    )


@pytest.mark.parametrize("status, expected", [("Enabled", "+ Usage = 0b1000\n"), ("Automatic", "")])
def test_uses_connect_header_continuations_for_activation(tmp_path, status, expected):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    header = '.Connect X1 CAP Note = "Keep Usage = untouched"\n'
    tail = "+ Checked = 1\n1 $Package.Node1!!1::VDD\n.EndC\n"
    source.write_bytes((header + "+ Usage = 0b111000\n" + tail).replace("\n", "\r\n").encode())
    inv = scan_spd_inventory(source)
    record, = inv.refdes_records
    assert record.activation_status == "Disabled"
    assert read_connect_nodes(source, record)[0].pin == "1"
    write_spd_with_replacements(source, output, [], {}, inventory=inv,
                                refdes_component_changes={"X1": "NEW"},
                                refdes_activation_status_changes={"X1": status})
    assert output.read_text() == header.replace("CAP", "NEW") + expected + tail
    assert scan_spd_inventory(output).refdes_records[0].activation_status == status


def test_removing_usage_preserves_other_continuation_fields_and_quoted_text(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    text = '.Connect X1 CAP\n+ Note = "Usage = 0b111000" Usage = 0b1000 Checked = 1\n.EndC\n'
    source.write_text(text)
    write_spd_with_replacements(source, output, [], {}, refdes_activation_status_changes={"X1": "Automatic"})
    assert output.read_text() == text.replace(" Usage = 0b1000", "")
    assert scan_spd_inventory(output).refdes_records[0].activation_status == "Automatic"


def test_activation_changes_retain_independent_usage_flag(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_bytes(
        b".Connect X1 CAP Usage = 0b1000000000 Checked = 1\n.EndC\n"
        b".Connect X2 CAP\n+ Usage = 0b1000001000 Checked = 1\n.EndC\n"
        b".Connect X3 CAP Usage = 0b1000111000 Checked = 1\n.EndC\n"
    )
    inv = scan_spd_inventory(source)
    assert [r.activation_status for r in inv.refdes_records] == ["Automatic", "Enabled", "Disabled"]
    changes = {"X1": "Enabled", "X2": "Disabled", "X3": "Automatic"}
    write_spd_with_replacements(source, output, [], {}, inventory=inv, refdes_activation_status_changes=changes)
    saved = scan_spd_inventory(output)
    assert {r.refdes_name: r.activation_status for r in saved.refdes_records} == changes
    assert output.read_text().count("Usage = 0b100") == 3
    assert "+ Usage = 0b1000111000 Checked = 1\n" in output.read_text()


def test_unknown_usage_cannot_be_erased_by_status_import(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_bytes(b".Connect X1 CAP Usage = 0b1010\n.EndC\n")
    with pytest.raises(ValueError, match="unsupported .Connect Usage"):
        write_spd_with_replacements(source, output, [], {}, refdes_activation_status_changes={"X1": "Enabled"})
    assert not output.exists()


def test_duplicate_usage_fields_do_not_write_ambiguous_changes(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_text(".Connect X1 CAP Usage = 0b1000\n+ Usage = 0b111000\n.EndC\n")
    assert scan_spd_inventory(source).refdes_records[0].activation_status == "Unknown"
    with pytest.raises(ValueError, match="Duplicate Usage"):
        write_spd_with_replacements(source, output, [], {}, refdes_activation_status_changes={"X1": "Enabled"})
    assert not output.exists()


def test_write_spd_combines_partialckt_body_and_refdes_component_changes(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_text(
        "Title Example\n"
        ".PartialCkt CAP_0402 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
        ".PartialCkt CAP_0603 ExtNode =  1 2\n"
        "C 1 2 2u\n"
        ".EndPartialCkt\n"
        ".Connect C100_0 CAP_0402 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )
    inventory = scan_spd_inventory(spd_path)

    write_spd_with_replacements(
        spd_path,
        output_path,
        inventory.blocks,
        {"CAP_0402": "* replaced body\n"},
        refdes_component_changes={"C100_0": "CAP_0603"},
        refdes_records=inventory.refdes_records,
    )

    assert output_path.read_text(encoding="utf-8") == (
        "Title Example\n"
        ".PartialCkt CAP_0402 ExtNode =  1 2\n"
        "* replaced body\n"
        ".EndPartialCkt\n"
        ".PartialCkt CAP_0603 ExtNode =  1 2\n"
        "C 1 2 2u\n"
        ".EndPartialCkt\n"
        ".Connect C100_0 CAP_0603 Checked = 1\n"
    )


def test_write_spd_combines_refdes_component_and_activation_status_changes(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_text(
        "Title Example\n"
        ".Connect C100_0 CAP_0402 Checked = 1\n",
        encoding="utf-8",
        newline="\n",
    )
    inventory = scan_spd_inventory(spd_path)

    write_spd_with_replacements(
        spd_path,
        output_path,
        inventory.blocks,
        {},
        refdes_component_changes={"C100_0": "CAP_0603"},
        refdes_activation_status_changes={"C100_0": "Disabled"},
        refdes_records=inventory.refdes_records,
    )

    assert output_path.read_text(encoding="utf-8") == (
        "Title Example\n"
        ".Connect C100_0 CAP_0603 Usage = 0b111000 Checked = 1\n"
    )


def test_write_spd_refuses_to_overwrite_source(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    original = (
        "Title Example\n"
        ".PartialCkt C1 ExtNode =  1 2\n"
        "C 1 2 1u\n"
        ".EndPartialCkt\n"
    )
    spd_path.write_text(original, encoding="utf-8", newline="\n")
    blocks = scan_spd(spd_path)

    with pytest.raises(ValueError, match="differ from the source"):
        write_spd_with_replacements(spd_path, spd_path, blocks, {"C1": "C01 1 2 1p\n"})

    with pytest.raises(ValueError, match="differ from the source"):
        write_spd_with_replacements(spd_path, tmp_path / "." / "board.spd", blocks, {"C1": "C01 1 2 1p\n"})

    assert spd_path.read_text(encoding="utf-8") == original


def test_write_spd_normalizes_crlf_source_to_lf(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_bytes(
        b"Title Example\r\n"
        b".PartialCkt C1 ExtNode =  1 2\r\n"
        b"C 1 2 1u\r\n"
        b".EndPartialCkt\r\n"
        b".PartialCkt U1 ExtNode =  A B C\r\n"
        b"+ D\r\n"
        b"R A B 1\r\n"
        b".EndPartialCkt\r\n"
    )
    blocks = scan_spd(spd_path)

    write_spd_with_replacements(spd_path, output_path, blocks, {"C1": "* new\r\nC01 1 2 1p\r\n"})

    output_bytes = output_path.read_bytes()
    assert b"\r" not in output_bytes
    assert output_path.read_text(encoding="utf-8") == (
        "Title Example\n"
        ".PartialCkt C1 ExtNode =  1 2\n"
        "* new\n"
        "C01 1 2 1p\n"
        ".EndPartialCkt\n"
        ".PartialCkt U1 ExtNode =  A B C\n"
        "+ D\n"
        "R A B 1\n"
        ".EndPartialCkt\n"
    )


def test_write_spd_normalizes_crlf_across_chunk_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spd_path = tmp_path / "board.spd"
    output_path = tmp_path / "board_out.spd"
    spd_path.write_bytes(b"ABC\r\nDEF\r\nGHI\r\n")
    monkeypatch.setattr(spd, "_CHUNK_SIZE", 4)

    write_spd_with_replacements(spd_path, output_path, [], {})

    assert output_path.read_bytes() == b"ABC\nDEF\nGHI\n"


def test_scan_spd_tolerates_non_utf8_bytes(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_bytes(
        b"* vendor \xff comment\n"
        b".PartialCkt C1 ExtNode =  1 2\n"
        b"C 1 \xff 2 1u\n"
        b".EndPartialCkt\n"
    )

    blocks = scan_spd(spd_path)

    assert [block.component_name for block in blocks] == ["C1"]
    assert blocks[0].ext_nodes == ["1", "2"]
    assert read_block_body(spd_path, blocks[0]).startswith("C 1 ")


def test_scan_spd_handles_mixed_case_markers_and_word_boundaries(tmp_path: Path) -> None:
    spd_path = tmp_path / "board.spd"
    spd_path.write_text(
        ".PARTIALCKT C1 EXTNODE =  1 2\n"
        ".EndPartialCktExtra keep-me\n"
        "C 1 2 1u\n"
        ".endpartialckt\n"
        ".PartialCktX NOTABLOCK\n"
        "Tail\n",
        encoding="utf-8",
        newline="\n",
    )

    blocks = scan_spd(spd_path)

    assert [block.component_name for block in blocks] == ["C1"]
    assert blocks[0].ext_nodes == ["1", "2"]
    body = read_block_body(spd_path, blocks[0])
    assert ".EndPartialCktExtra keep-me" in body
    assert "C 1 2 1u" in body


def test_generate_port_resolves_selected_connect_and_inserts_before_endport(tmp_path: Path) -> None:
    source = tmp_path / "ports.spd"
    output = tmp_path / "ports_out.spd"
    source.write_text(
        ".PartialCkt CAP ExtNode = 1 2\n.Port\nC 1 2 1u\n.EndPartialCkt\n"
        ".Connect C2 CAP Checked = 1\n"
        "1 $Package.Node10!!1::VDD\n2 $Package.Node11!!2::DGND\n.EndC\n"
        ".Connect C3 CAP Checked = 1\n"
        "1 $Package.Node12!!1::VDD\n2 $Package.Node13!!2::DGND\n.EndC\n"
        ".Port\nPort7_C2_1::VDD Auto GenFromCktInstance=\"C2\" GenFromCktModel=\"DUT\"\n"
        "+            PositiveTerminal $Package.Node1!!1::VDD\n"
        "+            NegativeTerminal $Package.Node2!!2::DGND\n.EndPort\n"
        ".NetList\n VDD -> PowerNets Color = RED\n VDD_AUX Color = RED\n VDD_OFF::Unselected||DropShape Color = BLUE\n DGND -> GroundNets Color = BLUE Voltage = 0\n.EndNetList\n",
        encoding="utf-8",
        newline="\n",
    )
    inventory = scan_spd_inventory(source)
    record = inventory.refdes_records[0]
    assert record.connect_block_end_offset is not None
    assert record.unique_net_names == ("DGND", "VDD")
    assert record.net_node_counts == (("DGND", 1), ("VDD", 1))
    assert record.package_node_count == record.annotated_node_count == 2
    assert [(node.pin, node.net_name) for node in read_connect_nodes(source, record)] == [("1", "VDD"), ("2", "DGND")]
    assert inventory.max_port_number == 7
    assert inventory.existing_port_keys == (("C2", "VDD"),)
    assert inventory.power_nets == ("VDD", "VDD_AUX")
    assert "VDD_OFF" not in inventory.net_names
    write_spd_with_replacements(source, output, inventory.blocks, {}, refdes_records=inventory.refdes_records,
                                port_requests=[PortRequest("C3", "VDD", "DGND")], inventory=inventory)
    text = output.read_text(encoding="utf-8")
    assert "Port8_C3_1::VDD Auto GenFromCktInstance=\"C3\" GenFromCktModel=\"CAP\"" in text
    assert text.index("Port8_C3_1") < text.index(".EndPort")
    assert text.count(".EndPort") == 1


def test_existing_ports_can_be_inspected_disabled_enabled_and_deleted(tmp_path: Path) -> None:
    source = tmp_path / "manage-ports.spd"
    output = tmp_path / "manage-ports-out.spd"
    source.write_text(
        ".Connect U3 DUT Checked = 1\n"
        "A1 $Package.Node5!!A1::VDD\nG1 $Package.Node6!!G1::DGND\n.EndC\n"
        ".Port\n"
        "Port1_U1::VDD Auto GenFromCktInstance=\"U1\" GenFromCktModel=\"DUT\"\n"
        "+ PositiveTerminal $Package.Node1!!A1::VDD $Package.Node2!!A2::VDD\n"
        "+ NegativeTerminal $Package.Node3!!G1::DGND\n"
        "Port2_U2::VDD Disabled Auto GenFromCktInstance=\"U2\" GenFromCktModel=\"LGA\"\n"
        "+ PositiveTerminal $Package.Node4!!A1::VDD\n"
        "+ NegativeTerminal $Package.Node7!!G1::DGND $Package.Node8!!G2::DGND\n"
        ".EndPort\n"
        ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)

    assert [(port.name, port.enabled, port.positive_node_count, port.negative_node_count)
            for port in inventory.port_records] == [
        ("Port1_U1::VDD", True, 2, 1),
        ("Port2_U2::VDD", False, 1, 2),
    ]
    write_spd_with_replacements(
        source,
        output,
        inventory.blocks,
        {},
        refdes_records=inventory.refdes_records,
        port_requests=[PortRequest("U3", "VDD", "DGND", enabled=False)],
        port_deletions=["Port1_U1::VDD"],
        port_enabled_changes={"Port2_U2::VDD": True},
        inventory=inventory,
    )

    text = output.read_text(encoding="utf-8")
    assert "Port1_U1::VDD" not in text
    assert "Port2_U2::VDD Auto" in text and "Port2_U2::VDD Disabled" not in text
    assert "Port3_U3_A1::VDD Disabled Auto" in text
    assert text.count(".EndPort") == 1


def test_port_disabled_state_does_not_touch_quoted_attributes(tmp_path: Path) -> None:
    source = tmp_path / "quoted-disabled.spd"
    disabled_output = tmp_path / "quoted-disabled-out.spd"
    enabled_output = tmp_path / "quoted-enabled-out.spd"
    source.write_text(
        ".Port\nPort1_FooDisabled::VDD Auto GenFromCktModel=\"Disabled\" Note=\"Disabled\"\n.EndPort\n"
        ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    assert inventory.port_records[0].enabled
    write_spd_with_replacements(source, disabled_output, inventory.blocks, {}, port_enabled_changes={"Port1_FooDisabled::VDD": False}, inventory=inventory)
    disabled_inventory = scan_spd_inventory(disabled_output)
    assert not disabled_inventory.port_records[0].enabled
    write_spd_with_replacements(disabled_output, enabled_output, disabled_inventory.blocks, {}, port_enabled_changes={"Port1_FooDisabled::VDD": True}, inventory=disabled_inventory)
    enabled_inventory = scan_spd_inventory(enabled_output)
    assert enabled_inventory.port_records[0].enabled
    text = enabled_output.read_text(encoding="utf-8")
    assert "Port1_FooDisabled::VDD Auto" in text
    assert 'GenFromCktModel="Disabled"' in text and 'Note="Disabled"' in text


def test_duplicate_port_names_reject_mutation_without_touching_output(tmp_path: Path) -> None:
    source = tmp_path / "duplicate-ports.spd"
    output = tmp_path / "duplicate-ports-out.spd"
    source.write_text(
        ".Port\nPort1_X::VDD Auto\nPort1_X::VDD Auto\n.EndPort\n"
        ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    output.write_text("sentinel", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate Port names"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, port_enabled_changes={"Port1_X::VDD": False}, inventory=inventory)
    assert output.read_text(encoding="utf-8") == "sentinel"


def test_generate_port_merges_all_matching_dut_pins(tmp_path: Path) -> None:
    source = tmp_path / "dut.spd"
    output = tmp_path / "dut-out.spd"
    source.write_text(
        ".Connect U1 DUT Checked = 1\n"
        "A1 $Package.Node10!!A1::VDD\nA2 $Package.Node2!!A2::VDD\n"
        "A3 $Package.Node7!!A3::VDD\nA4 $Package.Node5!!A4::VDD\nA5 $Package.Node12!!A5::VDD\n"
        "G1 $Package.Node11!!G1::DGND\nG2 $Package.Node4!!G2::DGND\n"
        "G3 $Package.Node8!!G3::DGND\nG4 $Package.Node1!!G4::DGND\n"
        "G5 $Package.Node9!!G5::DGND\nG6 $Package.Node6!!G6::DGND\n"
        "X1 $Package.Node3!!X1::AUX\n.EndC\n"
        ".Port\n.EndPort\n"
        ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\nAUX Color = BLUE\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)

    assert inventory.refdes_records[0].net_node_counts == (("AUX", 1), ("DGND", 6), ("VDD", 5))
    write_spd_with_replacements(
        source,
        output,
        inventory.blocks,
        {},
        refdes_records=inventory.refdes_records,
        port_requests=[PortRequest("U1", "VDD", "DGND")],
        inventory=inventory,
    )

    text = output.read_text(encoding="utf-8")
    assert 'Port1_U1::VDD Auto GenFromCktInstance="U1" GenFromCktModel="DUT"' in text
    assert (
        "+            PositiveTerminal $Package.Node2!!A2::VDD $Package.Node5!!A4::VDD "
        "$Package.Node7!!A3::VDD $Package.Node10!!A1::VDD\n"
        "+                             $Package.Node12!!A5::VDD\n"
        "+            NegativeTerminal $Package.Node1!!G4::DGND $Package.Node4!!G2::DGND "
        "$Package.Node6!!G6::DGND $Package.Node8!!G3::DGND\n"
        "+                             $Package.Node9!!G5::DGND $Package.Node11!!G1::DGND\n"
    ) in text


def test_generate_port_batch_rejects_invalid_mapping_before_output_creation(tmp_path: Path) -> None:
    source = tmp_path / "invalid.spd"
    output = tmp_path / "invalid_out.spd"
    source.write_text(
        ".Connect C1 CAP Checked = 1\n1 $Package.Node1!!1::VDD\n.EndC\n"
        ".Port\nPort1_OLD::VDD Auto\n.EndPort\n"
        ".NetList\nVDD -> PowerNets Color = RED\nDGND -> GroundNets Color = BLUE\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    with pytest.raises(ValueError, match="does not map both selected NETs"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, refdes_records=inventory.refdes_records,
                                    port_requests=[PortRequest("C1", "VDD", "DGND")], inventory=inventory)
    assert not output.exists()


@pytest.mark.parametrize("section", [
    ".Port\n.EndPort\n.Port\n.EndPort\n",
    ".Port\n",
    ".EndPort\n",
    ".EndPort\n.Port\n",
    ".port\n.endport\n",
    "  .Port\n  .EndPort\n",
    ".Port\n.EndPort\n.port\n.endport\n",
    ".Port\n.EndPort\n  .Port\n  .EndPort\n",
])
def test_generate_port_rejects_malformed_or_multiple_port_sections(tmp_path: Path, section: str) -> None:
    source = tmp_path / "multi.spd"
    output = tmp_path / "multi_out.spd"
    source.write_text(
        ".Connect C1 CAP Checked = 1\n1 $Package.Node1!!1::VDD\n2 $Package.Node2!!2::DGND\n.EndC\n"
        + section + ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    assert inventory.port_insertion_offset is None
    with pytest.raises(ValueError, match="safe .Port"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, refdes_records=inventory.refdes_records,
                                    port_requests=[PortRequest("C1", "VDD", "DGND")], inventory=inventory)
    assert not output.exists()


@pytest.mark.parametrize("prefix", ["", "* Port description lines\n\n* Other settings\n",
    ".PartialCkt CAP ExtNode = 1 2\n* Model text\n.Port\n.EndPort\n.EndPartialCkt\n"])
def test_generate_port_creates_missing_section_and_can_append_after_reload(tmp_path: Path, prefix: str) -> None:
    source = tmp_path / "noport.spd"
    output = tmp_path / "ports.spd"
    second = tmp_path / "more_ports.spd"
    original = (
        ".Connect SITE0 DUT Checked = 1\nA1 $Package.Node1!!A1::VDD/0\nG1 $Package.Node2!!G1::DGND\n.EndC\n"
        ".Connect SITE1 DUT Checked = 1\nA1 $Package.Node3!!A1::VDD/1\nG1 $Package.Node4!!G1::DGND\n.EndC\n"
        + prefix + ".NetList\nVDD/0 -> PowerNets\nVDD/1 -> PowerNets\nDGND -> GroundNets\n.EndNetList\n.End"
    ).encode()
    source.write_bytes(original)
    inventory = scan_spd_inventory(source)
    assert inventory.port_section_start_offset is None
    assert inventory.port_insertion_offset is not None
    write_spd_with_replacements(source, output, inventory.blocks, {}, inventory=inventory,
                                port_requests=[PortRequest("SITE0", "VDD/0", "DGND")])
    text = output.read_text(encoding="utf-8")
    expected_marker_count = 2 if prefix.startswith(".PartialCkt") else 1
    assert text.count(".Port\n") == text.count(".EndPort\n") == expected_marker_count
    assert text.endswith(".End")
    expected_offset = original.index(b"\n\n") + 1 if prefix.startswith("* Port") else original.index(b".NetList")
    fresh = scan_spd_inventory(output)
    assert fresh.port_section_start_offset == expected_offset
    assert fresh.existing_port_keys == (("SITE0", "VDD/0"),)
    write_spd_with_replacements(output, second, fresh.blocks, {}, inventory=fresh,
                                port_requests=[PortRequest("SITE1", "VDD/1", "DGND")])
    assert scan_spd_inventory(second).existing_port_keys == (("SITE0", "VDD/0"), ("SITE1", "VDD/1"))
    assert source.read_bytes() == original


def test_generate_port_rejects_stale_port_metadata_without_touching_output(tmp_path: Path) -> None:
    source = tmp_path / "stale.spd"
    output = tmp_path / "stale_out.spd"
    source.write_text(
        ".Connect C1 CAP Checked = 1\n1 $Package.Node1!!1::VDD\n2 $Package.Node2!!2::DGND\n.EndC\n"
        ".Connect C2 CAP Checked = 1\n1 $Package.Node3!!1::VDD\n2 $Package.Node4!!2::DGND\n.EndC\n"
        ".Port\nPort7_C1_1::VDD Auto GenFromCktInstance=\"C1\"\n"
        "+ PositiveTerminal $Package.Node1!!1::VDD\n+ NegativeTerminal $Package.Node2!!2::DGND\n.EndPort\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    source.write_text(source.read_text(encoding="utf-8").replace("Port7_C1_1", "Port8_C1_1"), encoding="utf-8")
    output.write_text("sentinel", encoding="utf-8")
    with pytest.raises(ValueError, match="metadata changed"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, refdes_records=inventory.refdes_records,
                                    port_requests=[PortRequest("C2", "VDD", "DGND")], inventory=inventory)
    assert output.read_text(encoding="utf-8") == "sentinel"


@pytest.mark.parametrize("netlist", ["", ".NetList\nVDD -> PowerNets\n",
    ".NetList\n.EndNetList\n.NetList\n.EndNetList\n", ".EndNetList\n.NetList\n"])
def test_missing_ports_require_one_complete_netlist(tmp_path: Path, netlist: str) -> None:
    source = tmp_path / "unsafe.spd"
    output = tmp_path / "output.spd"
    source.write_text(
        ".Connect SITE0 DUT\n1 $Package.Node1!!1::VDD\n2 $Package.Node2!!2::DGND\n.EndC\n" + netlist,
        encoding="utf-8",
    )
    output.write_bytes(b"previous output")
    inventory = scan_spd_inventory(source)
    assert inventory.port_insertion_offset is None
    with pytest.raises(ValueError, match="safe .Port"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, inventory=inventory,
                                    port_requests=[PortRequest("SITE0", "VDD", "DGND")])
    assert output.read_bytes() == b"previous output"


@pytest.mark.parametrize("nodes", [
    "1 $Package.Node1!!1::VDD\n2 $Package.Node1!!2::DGND\n",
    "1 $Package.Node1::VDD\n2 $Package.Node1::DGND\n",
    "1 $Package.Node1!!1::VDD\n2 $PACKAGE.NODE1!!2::DGND\n",
])
def test_generate_port_rejects_duplicate_package_node_base(tmp_path: Path, nodes: str) -> None:
    source = tmp_path / "duplicate-node.spd"
    output = tmp_path / "duplicate-node-out.spd"
    source.write_text(
        f".Connect C1 CAP Checked = 1\n{nodes}.EndC\n"
        ".Port\nPort1_OLD::VDD Auto\n.EndPort\n"
        ".NetList\nVDD -> PowerNets\nDGND -> GroundNets\n.EndNetList\n",
        encoding="utf-8",
    )
    inventory = scan_spd_inventory(source)
    output.write_text("sentinel", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate Package.Node"):
        write_spd_with_replacements(source, output, inventory.blocks, {}, refdes_records=inventory.refdes_records,
                                    port_requests=[PortRequest("C1", "VDD", "DGND")], inventory=inventory)
    assert output.read_text(encoding="utf-8") == "sentinel"


def test_generate_port_rejects_ambiguous_refdes(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    connect = ".Connect X1 CAP\n1 $Package.Node1!!1::VDD\n2 $Package.Node2!!2::GND\n.EndC\n"
    source.write_text(connect * 2 + ".NetList\nVDD -> PowerNets\nGND -> GroundNets\n.EndNetList\n")
    with pytest.raises(ValueError, match="Duplicate RefDes"):
        write_spd_with_replacements(source, output, [], {}, port_requests=[PortRequest("X1", "VDD", "GND")])
    assert not output.exists()


@pytest.mark.parametrize("header", ["Sense_VDD", "  Port2::VDD"])
def test_port_deletion_rejects_ambiguous_boundary(tmp_path, header):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_text(".Port\nPort1 Auto\n+ PositiveTerminal $Package.Node1!!1::VDD\n"
                      f"{header} Auto\n+ PositiveTerminal $Package.Node2!!2::GND\n.EndPort\n")
    output.write_bytes(b"previous output")
    with pytest.raises(ValueError, match="Port"):
        write_spd_with_replacements(source, output, [], {}, port_deletions=["Port1"])
    assert output.read_bytes() == b"previous output"


def test_existing_linked_ports_follow_rename_reassignment_and_pending_edits(tmp_path):
    source, output = tmp_path / "in.spd", tmp_path / "out.spd"
    source.write_text(
        ".PartialCkt CAP ExtNode = 1 2\n.EndPartialCkt\n"
        ".Connect X1 CAP\n.EndC\n.Connect X2 CAP\n.EndC\n.Port\n"
        'Port1 Auto GenFromCktInstance="X1" GenFromCktModel="CAP"\n'
        'Port2 Auto GenFromCktInstance="X2" GenFromCktModel = "CAP"\n'
        'Port3 Auto GenFromCktInstance="X1" GenFromCktModel="CAP"\n'
        'Port4_X1::VDD Auto Note="CAP" GenFromCktModel="CAP"\n.EndPort\n'
    )
    inv = scan_spd_inventory(source)
    write_spd_with_replacements(source, output, inv.blocks, {}, inventory=inv, component_renames={"CAP": "NEW"},
                                refdes_component_changes={"X2": "OTHER"}, port_enabled_changes={"Port1": False},
                                port_deletions=["Port3"])
    text = output.read_text()
    assert 'Port1 Disabled Auto GenFromCktInstance="X1" GenFromCktModel="NEW"\n' in text
    assert 'Port2 Auto GenFromCktInstance="X2" GenFromCktModel = "OTHER"\n' in text
    assert 'Port3' not in text
    assert 'Port4_X1::VDD Auto Note="CAP" GenFromCktModel="CAP"\n' in text

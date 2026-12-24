from __future__ import annotations

import math
import mmap
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from spd_model_injector.core.resistance import Measurement, ResistanceSection, build_resistance_edits, scan_resistance
from spd_model_injector.core.spice import prepare_model_for_partialckt

_PARTIAL_RE = re.compile(r"^\.PartialCkt\s+(.+?)\s+ExtNode\s*=\s*(.*)$", re.IGNORECASE)
_PARTIAL_START_RE = re.compile(r"^\.PartialCkt(?:\s|$)", re.IGNORECASE)
_CONNECT_RE = re.compile(r"^\.Connect\s+(\S+)\s+(\S+)(?:\s+(.*))?$", re.IGNORECASE)
_END_CONNECT_RE = re.compile(r"^\.EndC(?:\s|$)", re.IGNORECASE)
# Connection entries use numeric pins for discrete parts and alphanumeric pins
# (for example ``A10`` or ``LGA_A10``) for DUT/LGA packages.  Requiring the
# package-node token avoids mistaking ``Usage = ...`` or ``.EndC`` for a pin.
_CONNECT_NODE_RE = re.compile(r"^\s*[A-Za-z0-9_./+-]+\s+(\$Package\.Node\S*)(?:\s|$)", re.IGNORECASE)
_PORT_HEADER_RE = re.compile(rb"\n(Port([0-9]+)\S*)(?=\s|$)", re.IGNORECASE)
_PORT_TERMINAL_RE = re.compile(r"^\+\s*(PositiveTerminal|NegativeTerminal)\b", re.IGNORECASE)
_PORT_NODE_RE = re.compile(r"\$Package\.Node\S+", re.IGNORECASE)
_GROUND_TOKEN_RE = re.compile(r"^(?:[A-Z]?GND[A-Z0-9]*|[A-Z]?VSS[A-Z0-9]*|[A-Z]?GROUND[A-Z0-9]*)$")
_POWER_TOKEN_RE = re.compile(
    r"^(?:VDD[A-Z0-9]*|VCC[A-Z0-9]*|VPP[A-Z0-9]*|VNN[A-Z0-9]*|VEE[A-Z0-9]*|"
    r"PWR[A-Z0-9]*|VREF[A-Z0-9]*|VOUT[A-Z0-9]*|VIN[A-Z0-9]*|VBAT[A-Z0-9]*|"
    r"VSYS[A-Z0-9]*|VBUS[A-Z0-9]*|VREG[A-Z0-9]*|VLDO[A-Z0-9]*|VSW[A-Z0-9]*)$"
)

_CHUNK_SIZE = 1024 * 1024
ProgressCallback = Callable[[str, int, int], None]


@dataclass(frozen=True)
class PortRequest:
    """Logical request queued by the UI; node tokens are resolved at export."""

    instance: str
    target_net: str
    reference_net: str
    enabled: bool = True


@dataclass(frozen=True)
class ConnectNode:
    pin: str
    token: str
    net_name: str


@dataclass(frozen=True)
class PartialCktBlock:
    component_name: str
    ext_nodes: list[str]
    start_line: int
    end_line: int
    block_start_offset: int
    body_start_offset: int
    body_end_offset: int
    block_end_offset: int
    header_lines: list[str]
    source_component_name: str | None = None
    clone_source_name: str | None = None
    source_signature: tuple[int, int, int, int] | None = None

    @property
    def port_count(self) -> int:
        return len(self.ext_nodes)


@dataclass(frozen=True)
class RefDesRecord:
    component_name: str
    refdes_name: str
    activation_status: str
    connect_line_start_offset: int | None = None
    connect_line_end_offset: int | None = None
    connect_line: str | None = None
    net_name: str = ""
    # Compact metadata collected from the .Connect block.  Node tokens are
    # deliberately not retained; read_connect_nodes() seeks the block on
    # demand for selected instances.
    connect_block_end_offset: int | None = None
    unique_net_names: tuple[str, ...] = ()
    net_node_counts: tuple[tuple[str, int], ...] = ()
    package_node_count: int = 0
    annotated_node_count: int = 0
    source_signature: tuple[int, int, int, int] | None = None
    ordered_net_names: tuple[str, ...] = ()

    @property
    def net_names(self) -> tuple[str, ...]:
        return self.unique_net_names

    def node_count_for_net(self, net_name: str) -> int:
        return next((count for name, count in self.net_node_counts if name == net_name), 0)


@dataclass(frozen=True)
class PortRecord:
    name: str
    number: int
    instance: str
    target_net: str
    component_name: str
    enabled: bool
    positive_node_count: int
    negative_node_count: int
    header_start_offset: int
    header_end_offset: int
    record_end_offset: int | None
    header_line: str


@dataclass(frozen=True)
class PowerNetRecord:
    """One PowerNets member line of .NetList, selected or not."""

    net_name: str
    selected: bool
    voltage: str
    ground_net: str
    line_start_offset: int
    line_end_offset: int
    line: str


@dataclass(frozen=True)
class NetRecord:
    """One named NET line in .NetList (Signal ``""``, ``GroundNets``, ``PowerNets``, or other group)."""

    net_name: str
    group: str
    selected: bool
    voltage: str
    ground_net: str
    line_start_offset: int
    line_end_offset: int
    line: str


@dataclass(frozen=True)
class DiffChannelRecord:
    """One differential pair entry in ``.DiffChannels``."""

    name: str
    net_a: str
    net_b: str


def format_diff_channel_name(net_a: str, net_b: str) -> str:
    return f"Diff_Channel_{net_a}_$_{net_b}"


@dataclass(frozen=True)
class DcSetting:
    """PowerDC pairing queued by the UI: ``Voltage = V GroundNet = G`` on one power NET."""

    net_name: str
    voltage: float
    ground_net: str


@dataclass(frozen=True)
class VrmSinkRecord:
    """One ``.VRM`` / ``.Sink`` header line and its ``Key = Value`` properties (``Name`` excluded)."""

    kind: str
    name: str
    properties: tuple[tuple[str, str], ...]
    line_start_offset: int
    line_end_offset: int
    line: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.name)


@dataclass(frozen=True)
class VrmSinkSetting:
    """New values queued by the UI for properties already present on one ``.VRM`` / ``.Sink`` header."""

    kind: str
    name: str
    changes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SpdInventory:
    blocks: list[PartialCktBlock]
    refdes_records: list[RefDesRecord]
    port_section_start_offset: int | None = None
    port_section_end_offset: int | None = None
    port_insertion_offset: int | None = None
    existing_port_keys: tuple[tuple[str, str], ...] = ()
    port_records: tuple[PortRecord, ...] = ()
    max_port_number: int = 0
    ground_nets: tuple[str, ...] = ()
    net_names: tuple[str, ...] = ()
    power_nets: tuple[str, ...] = ()
    power_net_records: tuple[PowerNetRecord, ...] = ()
    net_records: tuple[NetRecord, ...] = ()
    netlist_section_start_offset: int | None = None
    netlist_section_end_offset: int | None = None
    diff_channels: tuple[DiffChannelRecord, ...] = ()
    diff_section_start_offset: int | None = None
    diff_section_end_offset: int | None = None
    diff_insertion_offset: int | None = None
    vrm_sink_records: tuple[VrmSinkRecord, ...] = ()
    source_signature: tuple[int, int, int, int] | None = None
    resistance: ResistanceSection = field(default_factory=ResistanceSection)
    diff_error: str = ""
    refdes_by_component: dict[str, list[RefDesRecord]] = field(init=False)

    def __post_init__(self) -> None:
        grouped: dict[str, list[RefDesRecord]] = {}
        for record in self.refdes_records:
            grouped.setdefault(record.component_name, []).append(record)
        object.__setattr__(self, "refdes_by_component", grouped)


def scan_spd(path: str | Path, progress_callback: ProgressCallback | None = None) -> list[PartialCktBlock]:
    return scan_spd_inventory(path, progress_callback).blocks


_SCAN_WINDOW = 8 * _CHUNK_SIZE
_MARKERS = re.compile(
    rb"[ \t]*(\.(?:(?:End)?(?:PartialCkt|Port|NetList|DiffChannels|PowerDC|Resistance)|Connect|VRM|Sink)"
    rb"|\* (?:Port|DiffChannel) description lines)(?=[ \t\r\n]|$)", re.IGNORECASE
)


def _iter_marker_matches(data: mmap.mmap, pattern: re.Pattern[bytes], progress_callback: ProgressCallback | None = None):
    """Anchor at real line starts, giving the UI a turn between bounded regex searches."""
    first = pattern.match(data)
    if first:
        yield 0, first
    # A literal newline prefix lets the regex engine skip geometry in native code.
    after_lf = re.compile(rb"\n" + pattern.pattern, pattern.flags)
    start = 0
    while start < len(data):
        end = min(start + _SCAN_WINDOW, len(data))
        if end < len(data):
            boundary = data.rfind(b"\n", start + 1, end)
            if boundary < 0:  # One line is longer than a window.
                boundary = data.find(b"\n", end)
            end = boundary if boundary >= 0 else len(data)
        for match in after_lf.finditer(data, start, end):
            yield match.start() + 1, match
        if progress_callback and end < len(data):
            progress_callback("Locating SPD sections", end, len(data))
        start = end


def _count_lines(data: mmap.mmap, begin: int, end: int) -> int:
    return sum(data[pos:min(pos + _SCAN_WINDOW, end)].count(b"\n") for pos in range(begin, end, _SCAN_WINDOW))


def _section_offsets(
    data: mmap.mmap, progress_callback: ProgressCallback | None = None, *, pattern: re.Pattern[bytes] = _MARKERS,
) -> tuple[dict[bytes, list[int]], list[tuple[str, int]]]:
    offsets: dict[bytes, list[int]] = {}
    powerdc: list[tuple[str, int]] = []
    partial = None
    for start, match in _iter_marker_matches(data, pattern, progress_callback):
        key = match[1].lower()
        if key in (b".partialckt", b".endpartialckt", b".connect") and match.start(1) != start:
            continue
        if key == b".partialckt":
            if partial is not None:
                line = 1 + _count_lines(data, 0, partial)
                raise ValueError(f"Nested .PartialCkt before closing block at line {line}.")
            partial = start
        elif key == b".endpartialckt":
            if partial is None:
                continue
            partial = None
        elif partial is not None:
            continue  # Never interpret simulation settings embedded in a SPICE body.
        if key.endswith((b"powerdc", b"resistance")):
            powerdc.append((key[1:].decode("ascii"), start))
        else:
            offsets.setdefault(key, []).append(start)
    if partial is not None:
        line = 1 + _count_lines(data, 0, partial)
        raise ValueError(f"Missing .EndPartialCkt for block at line {line}.")
    return offsets, powerdc


def _header_lines(data: mmap.mmap, start: int, *, connection: bool = False) -> tuple[list[str], int]:
    data.seek(start)
    lines = [_decode_line(data.readline())]
    while True:
        end = data.tell()
        if data[end:end + 1] not in (b"+", b" ", b"\t"):
            return lines, end
        line = _decode_line(data.readline())
        if not line.lstrip().startswith("+") or (connection and _CONNECT_NODE_RE.match(line)):
            return lines, end
        lines.append(line)


def _scan_connection(data: mmap.mmap, start: int) -> RefDesRecord | None:
    lines, end = _header_lines(data, start, connection=True)
    record = _parse_connect_line(lines[0], start_offset=start, end_offset=end)
    if record is None:
        return None
    header = "".join(lines)
    counts: dict[str, int] = {}
    package_nodes = 0
    data.seek(end)
    while data.tell() < len(data):
        pos = data.tell()
        line = _decode_line(data.readline())
        if _END_CONNECT_RE.match(line):
            break
        if _CONNECT_RE.match(_strip_newline(line)) or _PARTIAL_START_RE.match(line):
            data.seek(pos)  # Preserve the boundary of a connection missing its .EndC.
            break
        match = _CONNECT_NODE_RE.match(line)
        if match:
            package_nodes += 1
            net = match[1].partition("::")[2]
            if net:
                counts[net] = counts.get(net, 0) + 1
    return replace(
        record, connect_line=header, activation_status=_activation_status(header),
        connect_block_end_offset=data.tell(), ordered_net_names=tuple(counts),
        unique_net_names=tuple(sorted(counts)), net_node_counts=tuple(sorted(counts.items())),
        package_node_count=package_nodes, annotated_node_count=sum(counts.values()),
    )


def scan_spd_inventory(path: str | Path, progress_callback: ProgressCallback | None = None) -> SpdInventory:
    """Locate sections once and decode only model headers, connections and simulation settings."""
    spd_path = Path(path)
    blocks: list[PartialCktBlock] = []
    refdes_records: list[RefDesRecord] = []
    source_signature = _source_signature(spd_path)
    file_size = source_signature[2]
    _report_progress(progress_callback, "Opening SPD file", 0, file_size)
    sections = None
    if file_size:
        with spd_path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            sections = _section_offsets(data, progress_callback)
            offsets, _ = sections
            previous, line = 0, 1
            for start, closing in zip(offsets.get(b".partialckt", ()), offsets.get(b".endpartialckt", ()), strict=True):
                start_line = line + _count_lines(data, previous, start)
                line = start_line + _count_lines(data, start, closing)
                previous = closing
                header, body_start = _header_lines(data, start)
                header = [_strip_newline(text) for text in header]
                data.seek(closing)
                data.readline()
                name = _parse_component_name(header[0])
                blocks.append(PartialCktBlock(
                    component_name=name, ext_nodes=_parse_ext_nodes(header), start_line=start_line, end_line=line,
                    block_start_offset=start, body_start_offset=body_start, body_end_offset=closing,
                    block_end_offset=data.tell(), header_lines=header, source_signature=source_signature,
                ))
                if len(blocks) <= 10:
                    _report_progress(progress_callback, f"Found {name} at line {start_line}", 0, 0)
            _report_progress(progress_callback, "Reading component connections", 0, 0)
            for start in offsets.get(b".connect", ()):
                record = _scan_connection(data, start)
                if record is not None:
                    refdes_records.append(record)

    _report_progress(progress_callback, "Reading simulation settings", 0, 0)
    if _source_signature(spd_path) != source_signature:
        raise ValueError("SPD changed during scan; reload before editing.")
    port_meta = _scan_port_and_netlist(spd_path, sections)
    if _source_signature(spd_path) != source_signature:
        raise ValueError("SPD changed during scan; reload before editing.")
    all_ground_nets = frozenset(port_meta.pop("all_ground_nets", ()))
    active_power_nets = frozenset(port_meta["power_nets"])
    all_power_nets = frozenset(record.net_name for record in port_meta["power_net_records"])
    refdes_records = [
        replace(
            record,
            net_name=select_primary_net_name(
                record.ordered_net_names,
                active_power_nets=active_power_nets,
                all_power_nets=all_power_nets,
                all_ground_nets=all_ground_nets,
            ),
            source_signature=source_signature,
        )
        for record in refdes_records
    ]
    inventory = SpdInventory(blocks=blocks, refdes_records=refdes_records, source_signature=source_signature, **port_meta)
    _report_progress(progress_callback, f"Scan complete: {len(blocks)} PartialCkt blocks, {len(refdes_records)} RefDes records",
                     file_size, file_size)
    return inventory


def read_connect_nodes(path: str | Path, record: RefDesRecord) -> list[ConnectNode]:
    """Read only one selected .Connect range and return its Package.Node entries."""
    if record.connect_line_start_offset is None or record.connect_line_end_offset is None or record.connect_block_end_offset is None:
        raise ValueError(f"Malformed .Connect metadata for {record.refdes_name}.")
    if record.connect_block_end_offset < record.connect_line_end_offset:
        raise ValueError(f"Malformed .Connect range for {record.refdes_name}.")
    nodes: list[ConnectNode] = []
    with Path(path).open("rb") as handle:
        handle.seek(record.connect_line_start_offset)
        block_raw = handle.read(record.connect_block_end_offset - record.connect_line_start_offset)
    block_lines = _normalize_newlines(block_raw.decode("utf-8", errors="replace")).splitlines()
    if not block_lines or _parse_connect_line(block_lines[0]) is None:
        raise ValueError(f"Stale or malformed .Connect header for {record.refdes_name}.")
    header = _parse_connect_line(block_lines[0])
    if header is None or header.refdes_name != record.refdes_name or header.component_name != record.component_name:
        raise ValueError(f"Stale .Connect metadata for {record.refdes_name}.")
    if not block_lines or not _END_CONNECT_RE.match(block_lines[-1]):
        raise ValueError(f"Malformed .Connect end marker for {record.refdes_name}.")
    for line in block_lines[1:-1]:
        match = re.match(r"^\s*(\S+)\s+(\$Package\.Node\S+)", line, re.IGNORECASE)
        if not match:
            continue
        token = match.group(2)
        net_name = token.split("::", 1)[1] if "::" in token else ""
        nodes.append(ConnectNode(pin=match.group(1), token=token, net_name=net_name))
    return nodes


def validate_port_requests(
    source_path: str | Path,
    requests: Sequence[PortRequest],
    *,
    refdes_records: Sequence[RefDesRecord] | None = None,
    inventory: SpdInventory | None = None,
    revalidate_metadata: bool = True,
    effective_power_nets: Sequence[str] | None = None,
    effective_net_names: Sequence[str] | None = None,
) -> list[tuple[PortRequest, RefDesRecord, tuple[str, ...], tuple[str, ...]]]:
    """Validate and resolve requests without touching the output file."""
    inv = inventory or scan_spd_inventory(source_path)
    if revalidate_metadata:
        _validate_port_metadata(Path(source_path), inv)
    requested = {request.instance for request in requests}
    records = {}
    for record in refdes_records or inv.refdes_records:
        if record.refdes_name in requested:
            if record.refdes_name in records:
                raise ValueError(f"Duplicate RefDes makes Port generation ambiguous: {record.refdes_name}")
            records[record.refdes_name] = record
    existing = set(inv.existing_port_keys)
    seen: set[tuple[str, str]] = set()
    resolved: list[tuple[PortRequest, RefDesRecord, tuple[str, ...], tuple[str, ...]]] = []
    if inv.port_insertion_offset is None:
        raise ValueError("SPD has no safe .Port/.EndPort section.")
    if inv.port_section_start_offset is not None:
        with Path(source_path).open("rb") as handle:
            handle.seek(inv.port_section_start_offset)
            port_start = _strip_newline(_decode_line(handle.readline()))
            handle.seek(inv.port_insertion_offset)
            port_end = _strip_newline(_decode_line(handle.readline()))
        if not re.match(r"^\.Port(?:\s|$)", port_start, re.IGNORECASE) or not re.match(
            r"^\.EndPort(?:\s|$)", port_end, re.IGNORECASE
        ):
            raise ValueError("Stale or malformed .Port section metadata.")
    active_power = set(inv.power_nets if effective_power_nets is None else effective_power_nets)
    known_nets = set(inv.net_names if effective_net_names is None else effective_net_names)
    nodes_by_instance: dict[str, dict[str, tuple[str, ...]]] = {}
    for request in requests:
        key = (request.instance, request.target_net)
        if key in existing or key in seen:
            raise ValueError(f"Duplicate or existing Port request: {request.instance}/{request.target_net}")
        if not request.target_net or not request.reference_net:
            raise ValueError("Target and reference NET are required.")
        if request.target_net == request.reference_net:
            raise ValueError("Target and reference NET must differ.")
        if request.target_net not in active_power:
            raise ValueError("Target NET is not an active PowerNets member.")
        if request.reference_net not in known_nets:
            raise ValueError("Reference NET is not present in .NetList.")
        record = records.get(request.instance)
        if record is None:
            raise ValueError(f"Unknown RefDes instance: {request.instance}")
        if request.instance not in nodes_by_instance:
            by_net: dict[str, list[str]] = {}
            seen_nodes: set[str] = set()
            for node in read_connect_nodes(source_path, record):
                base = _package_node_base(node.token)
                if base in seen_nodes:
                    raise ValueError(f"RefDes {request.instance} contains duplicate Package.Node identifiers.")
                seen_nodes.add(base)
                by_net.setdefault(node.net_name, []).append(node.token)
            nodes_by_instance[request.instance] = {
                net: tuple(sorted(tokens, key=_package_node_sort_key)) for net, tokens in by_net.items()
            }
        nodes = nodes_by_instance[request.instance]
        target = nodes.get(request.target_net, ())
        reference = nodes.get(request.reference_net, ())
        if not target or not reference:
            raise ValueError(f"RefDes {request.instance} does not map both selected NETs to Package.Node terminals.")
        seen.add(key)
        resolved.append((request, record, target, reference))
    return sorted(resolved, key=lambda item: item[0].instance)


def _package_node_base(token: str) -> str:
    return re.split(r"!!|::", token, maxsplit=1)[0].casefold()


def _package_node_sort_key(token: str) -> tuple[int, int | str]:
    match = re.match(r"^\$Package\.Node(\d+)", token, re.IGNORECASE)
    return (0, int(match.group(1))) if match else (1, token.casefold())


def _format_port_terminal(name: str, tokens: Sequence[str]) -> list[str]:
    lines: list[str] = []
    for start in range(0, len(tokens), 4):
        prefix = f"+            {name} " if start == 0 else "+                             "
        lines.append(prefix + " ".join(tokens[start : start + 4]) + "\n")
    return lines


def _scan_port_and_netlist(
    path: Path, sections=None, progress_callback: ProgressCallback | None = None, *, include_resistance: bool = True,
) -> dict[str, object]:
    """Parse only bounded Port/NetList sections; marker lookup is mmap based."""
    if path.stat().st_size == 0:
        return {"port_section_start_offset": None, "port_section_end_offset": None,
                "port_insertion_offset": None, "existing_port_keys": (), "max_port_number": 0,
                "port_records": (), "ground_nets": (), "all_ground_nets": (), "net_names": (),
                "power_nets": (), "power_net_records": (), "net_records": (),
                "netlist_section_start_offset": None, "netlist_section_end_offset": None,
                "diff_channels": (), "diff_section_start_offset": None,
                "diff_section_end_offset": None, "diff_insertion_offset": None,
                "vrm_sink_records": (), "resistance": ResistanceSection(), "diff_error": ""}
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        offsets, powerdc_markers = sections if sections is not None else _section_offsets(data, progress_callback)
        _report_progress(progress_callback, "Checking simulation settings", 0, 0)

        def canonical(marker: bytes) -> list[int]:
            return [p for p in offsets.get(marker.lower(), ()) if data[p:p + len(marker)] == marker]

        ports = canonical(b".Port")
        end_ports = canonical(b".EndPort")
        nets = canonical(b".NetList")
        end_nets = canonical(b".EndNetList")
        diff_starts = canonical(b".DiffChannels")
        diff_ends = canonical(b".EndDiffChannels")
        net_candidates = set(offsets.get(b".netlist", ())) | set(offsets.get(b".endnetlist", ()))
        noncanonical_markers = (
            net_candidates != set(nets + end_nets)
            or len(ports) != len(offsets.get(b".port", ()))
            or len(end_ports) != len(offsets.get(b".endport", ()))
        )
        diff_noncanonical = (
            len(diff_starts) != len(offsets.get(b".diffchannels", ()))
            or len(diff_ends) != len(offsets.get(b".enddiffchannels", ()))
        )
        vrm_sink_records: list[VrmSinkRecord] = []
        for kind in ("VRM", "Sink"):
            for line_start in offsets.get(b"." + kind.lower().encode(), ()):
                data.seek(line_start)
                line = _strip_newline(_decode_line(data.readline()))
                properties = _header_properties(line)
                name = next((value.strip('"') for key, value in properties if key.lower() == "name"), "")
                if name:
                    vrm_sink_records.append(VrmSinkRecord(
                        kind=kind, name=name,
                        properties=tuple((key, value) for key, value in properties if key.lower() != "name"),
                        line_start_offset=line_start, line_end_offset=data.tell(), line=line,
                    ))
        invalid = noncanonical_markers or len(ports) != 1 or len(end_ports) != 1 or end_ports[0] <= ports[0]
        start = ports[0] if ports else None
        end_marker = end_ports[0] if end_ports else None
        line_end = data.find(b"\n", end_marker) if end_marker is not None else -1
        end = (len(data) if line_end < 0 else line_end + 1) if end_marker is not None else None
        keys: list[tuple[str, str]] = []
        port_records: list[PortRecord] = []
        max_number = 0
        if not invalid:
            headers = list(_PORT_HEADER_RE.finditer(data, start, end_marker))
            for index, match in enumerate(headers):
                header_start = match.start(1)
                data.seek(header_start)
                header = _strip_newline(_decode_line(data.readline()))
                header_end = data.tell()
                record_end = headers[index + 1].start(1) if index + 1 < len(headers) else end_marker
                body = _decode_line(data[header_end:record_end])
                terminal = ""
                positive_tokens: list[str] = []
                negative_count = 0
                for line in body.splitlines():
                    line = line.lstrip()
                    if not line or line.startswith("*"):
                        terminal = ""
                        continue
                    if not line.startswith("+"):
                        record_end = None  # An unrecognized header could belong to another Port.
                        break
                    side = _PORT_TERMINAL_RE.match(line)
                    if side:
                        terminal = side[1].lower()
                    if terminal == "positiveterminal":
                        positive_tokens.extend(_PORT_NODE_RE.findall(line))
                    elif terminal == "negativeterminal":
                        negative_count += len(_PORT_NODE_RE.findall(line))
                name = _decode_line(match[1])
                number = int(match[2])
                max_number = max(max_number, number)
                instance_attr = re.search(r'GenFromCktInstance\s*=\s*"([^"]+)"', header, re.IGNORECASE)
                component_attr = re.search(r'GenFromCktModel\s*=\s*"([^"]+)"', header, re.IGNORECASE)
                fallback = name.split("_", 1)[1].split("::", 1)[0] if "_" in name else ""
                instance = instance_attr.group(1) if instance_attr else fallback
                positive_nets = tuple(dict.fromkeys(
                    token.split("::", 1)[1] for token in positive_tokens if "::" in token
                ))
                target_net = positive_nets[0] if positive_nets else (name.rsplit("::", 1)[1] if "::" in name else "")
                keys.extend((instance, net) for net in positive_nets or ((target_net,) if target_net else ()))
                port_records.append(PortRecord(
                    name=name,
                    number=number,
                    instance=instance,
                    target_net=target_net,
                    component_name=component_attr.group(1) if component_attr else "",
                    enabled=_port_enabled_from_header(header),
                    positive_node_count=len(positive_tokens),
                    negative_node_count=negative_count,
                    header_start_offset=header_start,
                    header_end_offset=header_end,
                    record_end_offset=record_end,
                    header_line=header + "\n",
                ))

        net_names: list[str] = []
        power_nets: list[str] = []
        ground_nets: list[str] = []
        all_ground_nets: list[str] = []
        power_net_records: list[PowerNetRecord] = []
        net_records: list[NetRecord] = []
        netlist_start: int | None = None
        netlist_end: int | None = None
        diff_channels: list[DiffChannelRecord] = []
        diff_start: int | None = None
        diff_end: int | None = None
        diff_insertion: int | None = None
        insertion = None if invalid else end_marker
        if net_candidates == set(nets + end_nets) and len(nets) == len(end_nets) == 1 and end_nets[0] > nets[0]:
            if not ports and not end_ports and not noncanonical_markers:
                # Use the reserved Port location when present, otherwise the NetList boundary.
                comments = canonical(b"* Port description lines")
                insertion = nets[0]
                if len(comments) == 1 and comments[0] < nets[0]:
                    comment_end = data.find(b"\n", comments[0], nets[0])
                    if comment_end >= 0:
                        insertion = comment_end + 1
            # Walk NetList lines by byte offset so DC / channel edits can rewrite cleanly.
            group: str | None = None
            header_end = data.find(b"\n", nets[0], end_nets[0])
            cursor = end_nets[0] if header_end < 0 else header_end + 1
            netlist_start, netlist_end = cursor, end_nets[0]
            while cursor < end_nets[0]:
                next_line = data.find(b"\n", cursor, end_nets[0])
                line_end = end_nets[0] if next_line < 0 else next_line + 1
                line = _strip_newline(bytes(data[cursor:line_end]).decode("utf-8", errors="replace"))
                line_start, cursor = cursor, line_end
                stripped = line.strip()
                if not stripped or stripped.startswith("*"):
                    continue
                first_token = stripped.split(None, 1)[0]
                if first_token.startswith(("::", "||")) or re.match(
                    r"^(?:RiseTime|%Coupling)\s*=", stripped, re.IGNORECASE
                ):
                    continue
                selected = "::unselected" not in line.casefold()
                arrow = re.match(r"^\s*(\S+)\s*->\s*(\S+)", line)
                if arrow:
                    raw_net, group = _net_token_name(arrow.group(1)), _net_token_name(arrow.group(2))
                    if raw_net and selected:
                        net_names.append(raw_net)
                        if group.lower() == "powernets":
                            power_nets.append(raw_net)
                        if group.lower() == "groundnets":
                            ground_nets.append(raw_net)
                else:
                    raw_net = _net_token_name(first_token)
                    # Standalone PowerNets/GroundNets color declarations precede all -> groups.
                    if group is None and raw_net.lower() in {"powernets", "groundnets"}:
                        continue
                    if group and group.lower() in {"powernets", "groundnets"} and raw_net and selected:
                        net_names.append(raw_net)
                        target_group = power_nets if group.lower() == "powernets" else ground_nets
                        target_group.append(raw_net)
                if not raw_net:
                    continue
                effective_group = group or ""
                voltage = _net_attribute(line, "Voltage")
                ground_net = _net_attribute(line, "GroundNet")
                net_records.append(NetRecord(
                    net_name=raw_net, group=effective_group, selected=selected,
                    voltage=voltage, ground_net=ground_net,
                    line_start_offset=line_start, line_end_offset=line_end, line=line,
                ))
                if effective_group.lower() == "groundnets":
                    all_ground_nets.append(raw_net)
                if effective_group.lower() == "powernets":
                    power_net_records.append(PowerNetRecord(
                        net_name=raw_net, selected=selected,
                        voltage=voltage, ground_net=ground_net,
                        line_start_offset=line_start, line_end_offset=line_end, line=line,
                    ))

        diff_error = ""
        if not diff_noncanonical and len(diff_starts) == 1 and len(diff_ends) == 1 and diff_ends[0] > diff_starts[0]:
            diff_start = diff_starts[0]
            diff_end_nl = data.find(b"\n", diff_ends[0])
            diff_end = len(data) if diff_end_nl < 0 else diff_end_nl + 1
            diff_hdr_nl = data.find(b"\n", diff_start, diff_ends[0])
            cursor = diff_ends[0] if diff_hdr_nl < 0 else diff_hdr_nl + 1
            while cursor < diff_ends[0]:
                next_line = data.find(b"\n", cursor, diff_ends[0])
                line_end = diff_ends[0] if next_line < 0 else next_line + 1
                stripped = _strip_newline(bytes(data[cursor:line_end]).decode("utf-8", errors="replace")).strip()
                cursor = line_end
                if not stripped or stripped.startswith("*"):
                    continue
                pair_match = re.fullmatch(r'(\S+)\s+"([^"]+)"\s+"([^"]+)"', stripped)
                if pair_match:
                    diff_channels.append(DiffChannelRecord(
                        name=pair_match.group(1), net_a=pair_match.group(2), net_b=pair_match.group(3),
                    ))
                else:
                    diff_error = "Unsupported entry in .DiffChannels. Check differential pairs in PowerSI."
            if (len({pair.name for pair in diff_channels}) != len(diff_channels)
                    or len({n for pair in diff_channels for n in (pair.net_a, pair.net_b)}) != 2 * len(diff_channels)):
                diff_error = "Duplicate differential pair name or NET in .DiffChannels."
            if diff_error:
                diff_channels.clear()
        elif not diff_noncanonical and not diff_starts and not diff_ends:
            diff_comments = canonical(b"* DiffChannel description lines")
            if len(diff_comments) == 1:
                comment_nl = data.find(b"\n", diff_comments[0])
                diff_insertion = len(data) if comment_nl < 0 else comment_nl + 1
            elif len(end_nets) == 1:
                end_net_nl = data.find(b"\n", end_nets[0])
                after_net = len(data) if end_net_nl < 0 else end_net_nl + 1
                # Keep NetListFlag attached directly below .EndNetList when present.
                if after_net < len(data) and data[after_net:after_net + 11].lower() == b"netlistflag":
                    flag_nl = data.find(b"\n", after_net)
                    after_net = len(data) if flag_nl < 0 else flag_nl + 1
                diff_insertion = after_net
        else:
            diff_error = "Ambiguous or incomplete .DiffChannels section."
        anchor = nets[0] if netlist_start is not None and not noncanonical_markers else None
        resistance = scan_resistance(data, powerdc_markers, anchor) if include_resistance else ResistanceSection()
    return {"port_section_start_offset": start, "port_section_end_offset": end,
            "port_insertion_offset": insertion,
            "existing_port_keys": tuple(dict.fromkeys(keys)), "max_port_number": max_number,
            "port_records": tuple(port_records),
            "ground_nets": tuple(dict.fromkeys(ground_nets)), "all_ground_nets": tuple(dict.fromkeys(all_ground_nets)),
            "net_names": tuple(dict.fromkeys(net_names)),
            "power_nets": tuple(dict.fromkeys(power_nets)), "power_net_records": tuple(power_net_records),
            "net_records": tuple(net_records),
            "netlist_section_start_offset": netlist_start, "netlist_section_end_offset": netlist_end,
            "diff_channels": tuple(diff_channels), "diff_error": diff_error,
            "diff_section_start_offset": diff_start, "diff_section_end_offset": diff_end,
            "diff_insertion_offset": diff_insertion,
            "vrm_sink_records": tuple(vrm_sink_records), "resistance": resistance}


def _net_token_name(token: str) -> str:
    """Strip ``::Unselected`` / ``||DropShape`` style flags from a NetList name or group token."""
    return token.split("::", 1)[0].split("||", 1)[0]


def _net_attribute(line: str, key: str) -> str:
    match = re.search(rf"\b{key}\s*=\s*(\S+)", line, re.IGNORECASE)
    return match.group(1) if match else ""


def _validate_port_metadata(
    path: Path, inventory: SpdInventory, *, editing_ports: bool = True, editing_resistance: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> None:
    fresh = _scan_port_and_netlist(path, progress_callback=progress_callback, include_resistance=editing_resistance)
    names = [record.name for record in fresh["port_records"]]
    if editing_ports and len(names) != len(set(names)):
        raise ValueError("Duplicate Port names make Port mutation ambiguous.")
    for name in ("port_section_start_offset", "port_section_end_offset", "port_insertion_offset",
                 "existing_port_keys", "port_records", "max_port_number", "ground_nets", "net_names", "power_nets",
                 "power_net_records", "net_records", "netlist_section_start_offset", "netlist_section_end_offset",
                 "diff_channels", "diff_section_start_offset", "diff_section_end_offset", "diff_insertion_offset",
                 "vrm_sink_records", "diff_error"):
        if getattr(inventory, name) != fresh[name]:
            raise ValueError("SPD metadata changed since scan; reload before exporting.")
    if editing_resistance and inventory.resistance != fresh["resistance"]:
        raise ValueError("Resistance metadata changed since scan; reload before exporting.")


_VOLTAGE_NAME_PATTERNS = (
    re.compile(r"(?<![0-9.])([+-]?\d+)[VP](\d+)(?![0-9])", re.IGNORECASE),  # 1V8, 0P75, 3V3, 1P8V
    re.compile(r"(?<![0-9.])([+-]?\d+)(?:\.|_(?=\d+V(?![0-9A-Z])))(\d+)(?![0-9])", re.IGNORECASE),  # 1.2, +3_3V
    re.compile(r"(?<![0-9.])([+-]?\d+)V(?![0-9A-Z])", re.IGNORECASE),  # 5V, -12V
    re.compile(r"(?<![0-9])(\d{2,3})(?![0-9])"),  # VDD085 -> 0.85, VDD18 -> 1.8, VDD105 -> 1.05
)


def infer_voltage(net_name: str) -> float | None:
    """Guess a rail voltage from a NET name; None when nothing looks like a voltage."""
    name = re.sub(r"/\d+$", "", net_name)
    for index, pattern in enumerate(_VOLTAGE_NAME_PATTERNS):
        match = pattern.search(name)
        if not match:
            continue
        groups = match.groups()
        if index == 2:
            value = float(groups[0])
        elif index == 3:
            digits = groups[0]
            value = float(f"0.{digits[1:]}") if digits[0] == "0" else float(f"{digits[0]}.{digits[1:]}")
        else:
            value = float(f"{groups[0]}.{groups[1]}")
        return value if value != 0 and math.isfinite(value) else None
    return None


def format_voltage(voltage: float) -> str:
    return f"{float(voltage):g}"


def _apply_dc_setting(line: str, voltage: float, ground_net: str) -> str:
    """Select the NET and set ``Voltage``/``GroundNet`` the way PowerDC writes them."""
    line = re.sub(r"::Unselected(?=\|\||\s|$)", "", line, flags=re.IGNORECASE)
    line = re.sub(r"\s+(?:Voltage|GroundNet)\s*=\s*\S+", "", line, flags=re.IGNORECASE)
    return f"{line.rstrip()} Voltage = {format_voltage(voltage)} GroundNet = {ground_net}"


def _parse_net_line_parts(line: str) -> tuple[str, str, str, bool]:
    """Extract ``(indent, pipe_flags, rest_attributes, was_arrow)`` from a .NetList member line."""
    arrow = re.match(r"^(\s*)(\S+)\s*->\s*(\S+)(.*)$", line)
    if arrow:
        indent, net_tok, group_tok, rest = arrow.groups()
        flags = ""
        for tok in (net_tok, group_tok):
            cleaned = re.sub(r"::Unselected(?=::|\|\||$)", "", tok, flags=re.IGNORECASE)
            _, sep, tail = cleaned.partition("||")
            if sep and f"||{tail}" not in flags:
                flags += f"||{tail}"
        return indent, flags, rest, True
    match = re.match(r"^(\s*)(\S+)(.*)$", line)
    if not match:
        raise ValueError(f"Malformed .NetList line: {line}")
    indent, net_tok, rest = match.groups()
    cleaned = re.sub(r"::Unselected(?=::|\|\||$)", "", net_tok, flags=re.IGNORECASE)
    _, sep, tail = cleaned.partition("||")
    return indent, (f"||{tail}" if sep else ""), rest, False


def _format_net_line(
    indent: str,
    net_name: str,
    group: str,
    *,
    is_group_first: bool,
    selected: bool,
    flags: str,
    rest: str,
) -> str:
    unselected = "" if selected else "::Unselected"
    if group and is_group_first:
        return f"{indent}{net_name} -> {group}{unselected}{flags}{rest}"
    return f"{indent}{net_name}{unselected}{flags}{rest}"


def _set_net_line_selected(line: str, selected: bool) -> str:
    """Toggle ``::Unselected`` on one .NetList line without altering its group or attributes."""
    if selected:
        return re.sub(r"::Unselected(?=\|\||::|\s|$)", "", line, flags=re.IGNORECASE)
    if "::unselected" in line.casefold():
        return line
    arrow = re.match(r"^(\s*\S+\s*->\s*)(\S+)(.*)$", line)
    if arrow:
        prefix, group_tok, rest = arrow.groups()
        base, sep, flags = group_tok.partition("||")
        return f"{prefix}{base}::Unselected{sep}{flags}{rest}"
    match = re.match(r"^(\s*)(\S+)(.*)$", line)
    if not match:
        raise ValueError(f"Malformed .NetList line: {line}")
    indent, net_tok, rest = match.groups()
    base, sep, flags = net_tok.partition("||")
    return f"{indent}{base}::Unselected{sep}{flags}{rest}"


def _rebuild_netlist_section(
    source: Path,
    inv: SpdInventory,
    activation_changes: Mapping[str, bool],
    group_changes: Mapping[str, str],
    dc_by_net: Mapping[str, DcSetting],
) -> str:
    """Rebuild the .NetList body when any NET moves between Signal and PowerNets."""
    assert inv.netlist_section_start_offset is not None and inv.netlist_section_end_offset is not None
    with source.open("rb") as handle:
        handle.seek(inv.netlist_section_start_offset)
        body = _normalize_newlines(handle.read(inv.netlist_section_end_offset - inv.netlist_section_start_offset).decode("utf-8", errors="replace"))
    records_by_name = {record.net_name: record for record in inv.net_records}
    if len(records_by_name) != len(inv.net_records):
        raise ValueError("Duplicate .NetList entries prevent safe channel grouping.")
    preamble: list[str] = []
    group_order: list[str] = [""]
    buckets: dict[str, list[tuple[str, object, bool]]] = {"": []}
    current_group: str | None = None

    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("*"):
            if current_group is None:
                preamble.append(line)
            else:
                buckets[current_group].append(("raw", line, False))
            continue
        first_token = stripped.split(None, 1)[0]
        if first_token.startswith(("::", "||")) or re.match(r"^(?:RiseTime|%Coupling)\s*=", stripped, re.IGNORECASE):
            if current_group is None:
                preamble.append(line)
            else:
                buckets[current_group].append(("raw", line, False))
            continue
        arrow = re.match(r"^\s*(\S+)\s*->\s*(\S+)", line)
        if arrow:
            raw_net, grp = _net_token_name(arrow.group(1)), _net_token_name(arrow.group(2))
            current_group = grp
        else:
            raw_net = _net_token_name(first_token)
            if not current_group and raw_net.lower() in {"powernets", "groundnets"}:
                if current_group is None:
                    preamble.append(line)
                else:
                    buckets[""].append(("raw", line, False))
                continue
            current_group = current_group or ""
        if current_group not in buckets:
            group_order.append(current_group)
            buckets[current_group] = []
        buckets[current_group].append(("net", records_by_name[raw_net], bool(arrow)))

    # Relocate moved nets in original order into their target group buckets.
    moved_entries: dict[str, list[tuple[str, object, bool]]] = {}
    for grp in group_order:
        kept: list[tuple[str, object, bool]] = []
        for entry in buckets[grp]:
            if entry[0] == "net" and entry[1].net_name in group_changes:
                target_grp = group_changes[entry[1].net_name]
                moved_entries.setdefault(target_grp, []).append(entry)
            else:
                kept.append(entry)
        buckets[grp] = kept
    for target_grp, entries in moved_entries.items():
        if target_grp not in buckets:
            group_order.append(target_grp)
            buckets[target_grp] = []
        buckets[target_grp].extend(entries)

    output_lines = list(preamble)
    for grp in group_order:
        seen_first_net = False
        for kind, payload, was_arrow in buckets[grp]:
            if kind == "raw":
                output_lines.append(str(payload))
                continue
            record = payload
            assert isinstance(record, NetRecord)
            is_first = not seen_first_net
            seen_first_net = True
            moved = record.net_name in group_changes
            dc = dc_by_net.get(record.net_name)
            act_changed = record.net_name in activation_changes
            effective_selected = True if dc is not None else activation_changes.get(record.net_name, record.selected)
            arrow_changed = (bool(grp) and is_first) != was_arrow
            if not moved and not act_changed and dc is None and not arrow_changed:
                output_lines.append(record.line)
                continue
            indent, flags, rest, _ = _parse_net_line_parts(record.line)
            if moved and grp == "":
                rest = re.sub(r"\s+(?:Voltage|GroundNet)\s*=\s*\S+", "", rest, flags=re.IGNORECASE)
            rendered = _format_net_line(
                indent, record.net_name, grp,
                is_group_first=is_first, selected=effective_selected, flags=flags, rest=rest,
            )
            if dc is not None:
                rendered = _apply_dc_setting(rendered, float(dc.voltage), dc.ground_net)
            output_lines.append(rendered)
    return ("\n".join(output_lines) + "\n") if output_lines else ""


_PROPERTY_RE = re.compile(r'(\w+)\s*=\s*("[^"]*"|\S+)')
_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _header_properties(line: str) -> list[tuple[str, str]]:
    """``Key = Value`` pairs of a ``.VRM``/``.Sink`` header in file order; quoted values keep their quotes."""
    return _PROPERTY_RE.findall(line)


def is_number(text: str) -> bool:
    """Plain decimal or scientific token as PowerDC writes it; rejects Python-only spellings such as ``1_0``."""
    return _NUMBER_RE.fullmatch(text) is not None and math.isfinite(float(text))


def _apply_vrm_sink_setting(line: str, changes: Mapping[str, str]) -> str:
    """Replace only the value token of each changed ``Key = Value`` pair; everything else stays byte-identical."""
    pieces: list[str] = []
    cursor = 0
    for match in _PROPERTY_RE.finditer(line):  # walks the pairs in order, so keys inside quoted values are skipped
        if match.group(1) in changes:
            pieces.append(line[cursor:match.start(2)] + changes[match.group(1)])
            cursor = match.end(2)
    pieces.append(line[cursor:])
    return "".join(pieces)


def _port_enabled_from_header(header: str) -> bool:
    """Read only the independent Disabled state token after the Port name."""
    match = re.match(r"^\s*\S+(?:\s+(Disabled)(?=\s|$))?", header, re.IGNORECASE)
    return not bool(match and match.group(1))


def _replace_port_enabled(header: str, enabled: bool) -> str:
    match = re.match(r"^(\s*\S+)(\s+Disabled)?(.*)$", header, re.IGNORECASE | re.DOTALL)
    if not match:
        raise ValueError("Invalid Port header.")
    prefix, state, suffix = match.groups()
    if enabled:
        return prefix + suffix
    return prefix + (state or " Disabled") + suffix


def _update_linked_port_model(header: str, components: Mapping[str, str]) -> str:
    fields = {match[1].lower(): match for match in _PROPERTY_RE.finditer(header)}
    instance, model = fields.get("genfromcktinstance"), fields.get("genfromcktmodel")
    if not instance or not model:
        return header
    component = components.get(instance[2].strip('"'))
    if component is None:
        return header
    if '"' in component:
        raise ValueError("Port model names cannot contain quotes.")
    return header[:model.start(2)] + f'"{component}"' + header[model.end(2):]


def read_block_body(path: str | Path, block: PartialCktBlock) -> str:
    with Path(path).open("rb") as handle:
        handle.seek(block.body_start_offset)
        raw = handle.read(block.body_end_offset - block.body_start_offset)
    return _normalize_newlines(raw.decode("utf-8", errors="replace"))


def read_spice_model(source_path: str | Path, block: PartialCktBlock) -> str:
    """Read and validate an original PartialCkt as a standalone SPICE subcircuit."""
    source = Path(source_path)
    source_signature = _source_signature(source)
    if block.source_signature is None or block.source_signature != source_signature:
        raise ValueError("SPD file or metadata changed since scan; reload before exporting.")
    if block.clone_source_name is not None or block.source_component_name is not None:
        raise ValueError("Export requires an original scanned PartialCkt block.")
    if not (0 <= block.block_start_offset < block.body_start_offset <= block.body_end_offset
            < block.block_end_offset <= source_signature[2]):
        raise ValueError("Malformed PartialCkt offsets; reload before exporting.")

    with source.open("rb") as handle:
        handle.seek(block.block_start_offset)
        raw = handle.read(block.block_end_offset - block.block_start_offset)
    if len(raw) != block.block_end_offset - block.block_start_offset:
        raise ValueError("SPD ended before the scanned block; reload before exporting.")
    header_end = block.body_start_offset - block.block_start_offset
    body_end = block.body_end_offset - block.block_start_offset
    header_lines = _normalize_newlines(raw[:header_end].decode("utf-8")).splitlines()
    body = _normalize_newlines(raw[header_end:body_end].decode("utf-8"))
    end_marker = _normalize_newlines(raw[body_end:].decode("utf-8"))
    if _source_signature(source) != source_signature:
        raise ValueError("SPD changed during export; reload before exporting.")

    if (not header_lines or header_lines != block.header_lines
            or not _PARTIAL_RE.fullmatch(header_lines[0])
            or any(not line.lstrip().startswith("+") for line in header_lines[1:])
            or _parse_component_name(header_lines[0]) != block.component_name
            or not block.component_name or not block.component_name.isprintable()
            or not re.fullmatch(r"\.EndPartialCkt[ \t]*\n?", end_marker, re.IGNORECASE)):
        raise ValueError("Malformed or stale PartialCkt header/end marker.")
    ext_nodes = _parse_ext_nodes(header_lines)
    if (not ext_nodes or ext_nodes != block.ext_nodes
            or len({node.casefold() for node in ext_nodes}) != len(ext_nodes)
            or any(not node.isprintable() or node.startswith(("*", "$"))
                   or re.search(r"[\s,();=\"']", node) for node in ext_nodes)):
        raise ValueError("PartialCkt ExtNode values must be distinct valid SPICE node tokens.")
    if re.search(r"(?im)^\s*\.(?:SUBCKT|ENDS|END|(?:End)?PartialCkt)(?:\s|[;$]|$)", body):
        raise ValueError("PartialCkt body contains a structural SPICE or PartialCkt marker.")
    if not any(line.strip() and not line.lstrip().startswith(("*", ";", "$")) for line in body.splitlines()):
        raise ValueError("PartialCkt model body is empty or contains only comments.")

    safe_name = re.sub(r"[^A-Za-z0-9_]", "_", block.component_name)
    if safe_name[0].isdigit():
        safe_name = "SPD_" + safe_name
    return (f".SUBCKT {safe_name} {' '.join(ext_nodes)}\n"
            + _normalize_model_text(body) + f".ENDS {safe_name}\n")


def export_spice_model(source_path: str | Path, output_path: str | Path, block: PartialCktBlock) -> None:
    """Export one original scanned PartialCkt body with a SPICE subcircuit wrapper."""
    source, output = Path(source_path), Path(output_path)
    _ensure_output_is_not_source(source, output)
    model = f"* Original SPD component: {block.component_name}\n" + read_spice_model(source, block)
    source_signature = block.source_signature
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", buffering=_CHUNK_SIZE, dir=output.parent, prefix=f".{output.name}.", suffix=".tmp", delete=False
        ) as dst:
            temporary_path = Path(dst.name)
            dst.write(model.encode("utf-8"))
            dst.flush()
            os.fsync(dst.fileno())
        if _source_signature(source) != source_signature:
            raise ValueError("SPD changed during export; reload before exporting.")
        _ensure_output_is_not_source(source, output)
        os.replace(temporary_path, output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def write_spd_with_replacements(
    source_path: str | Path,
    output_path: str | Path,
    blocks: Sequence[PartialCktBlock],
    replacements: Mapping[str, str],
    *,
    refdes_component_changes: Mapping[str, str] | None = None,
    refdes_activation_status_changes: Mapping[str, str] | None = None,
    refdes_records: Sequence[RefDesRecord] | None = None,
    component_renames: Mapping[str, str] | None = None,
    component_clones: Mapping[str, str] | None = None,
    port_requests: Sequence[PortRequest] | None = None,
    port_deletions: Sequence[str] | None = None,
    port_enabled_changes: Mapping[str, bool] | None = None,
    dc_settings: Sequence[DcSetting] | None = None,
    vrm_sink_settings: Sequence[VrmSinkSetting] | None = None,
    channel_activation_changes: Mapping[str, bool] | None = None,
    channel_group_changes: Mapping[str, str] | None = None,
    diff_channels: Sequence[DiffChannelRecord] | None = None,
    inventory: SpdInventory | None = None,
    resistance_changes: Mapping[int, Measurement | None] | None = None,
    enable_resistance_mode: bool = False,
    progress_callback: ProgressCallback | None = None,
) -> None:
    """Write a new SPD, replacing selected bodies and component identities."""
    source = Path(source_path)
    output = Path(output_path)
    _ensure_output_is_not_source(source, output)
    source_signature = _source_signature(source)
    _report_progress(progress_callback, "Checking SPD changes", 0, 0)
    if inventory is not None and inventory.source_signature is not None and inventory.source_signature != source_signature:
        raise ValueError("SPD file or metadata changed since scan; reload before exporting.")
    if any(record.source_signature is not None and record.source_signature != source_signature
           for record in (*blocks, *(refdes_records or ()))):
        raise ValueError("SPD file or metadata changed since scan; reload before exporting.")
    replacement_by_offset: dict[int, tuple[str, int]] = {
        block.body_start_offset: (_prepare_replacement_body(replacements[block.component_name], block.ext_nodes), block.body_end_offset)
        for block in blocks
        if block.component_name in replacements and block.clone_source_name is None
    }

    renames = dict(component_renames or {})
    clones = dict(component_clones or {})
    originals = [block for block in blocks if block.clone_source_name is None]
    by_name = {block.component_name: block for block in originals}
    by_name.update({block.source_component_name: block for block in originals if block.source_component_name})
    reserved_names = {name.casefold() for name in by_name}
    synthetic = {block.component_name: block.clone_source_name for block in blocks if block.clone_source_name is not None}
    identity_names = (*renames, *renames.values(), *clones, *clones.values())
    if any(not name or any(char.isspace() for char in name) for name in identity_names):
        raise ValueError("Component names must be non-empty single tokens.")
    if any(source not in by_name for source in renames):
        raise ValueError("Unknown component rename source.")
    rename_targets = {name.casefold() for name in renames.values()}
    untouched = {
        block.component_name.casefold()
        for block in originals
        if (block.source_component_name or block.component_name) not in renames
    }
    if len(rename_targets) != len(renames) or rename_targets & untouched:
        raise ValueError("Component rename collision.")
    clone_targets = {name.casefold() for name in clones}
    if len(clone_targets) != len(clones) or rename_targets & clone_targets:
        raise ValueError("Component clone/rename collision.")
    part_entries = _find_part_entries(source, {name.casefold() for name in identity_names}, progress_callback)
    remaining_parts = part_entries.keys() - {name.casefold() for name in renames}
    if rename_targets & remaining_parts or clone_targets & part_entries.keys():
        raise ValueError("Component name collision with an existing .Part definition.")
    insertions: dict[int, list[str]] = {}
    for new_name, source_name in clones.items():
        source_block = by_name.get(source_name)
        if source_block is None:
            raise ValueError(f"Unknown clone source: {source_name}")
        if new_name.casefold() in reserved_names or synthetic.get(new_name, source_name) != source_name:
            raise ValueError(f"Component already exists: {new_name}")
        part = part_entries.get(source_name.casefold())
        if part is None:
            raise ValueError(f"Clone source lacks a .Part definition: {source_name}")
        _, part_end, part_lines = part
        insertions.setdefault(part_end, []).append(_rename_part_lines(part_lines, new_name))
        body = replacements.get(new_name)
        if body is None and new_name not in synthetic:
            body = replacements.get(source_block.component_name)
        if body is None:
            body = read_block_body(source_path, source_block)
        header = _rename_partial_header(source_block.header_lines, new_name)
        clone_text = "\n".join(header) + "\n" + _prepare_replacement_body(body, source_block.ext_nodes) + ".EndPartialCkt\n"
        insertions.setdefault(source_block.block_end_offset, []).append(clone_text)

    # Rename the header range for each identity-bearing PartialCkt block.
    for block in originals:
        old_name = block.source_component_name or block.component_name
        new_name = renames.get(old_name)
        if new_name and old_name != new_name:
            header_text = "\n".join(_rename_partial_header(block.header_lines, new_name)) + "\n"
            replacement_by_offset[block.block_start_offset] = (header_text, block.body_start_offset)

    # Part definitions (including + continuation lines) are edited in-place.
    for old_name, new_name in renames.items():
        part = part_entries.get(old_name.casefold())
        if part is None:
            continue
        start, end, lines = part
        renamed_part = _rename_part_lines(lines, new_name)
        if start in replacement_by_offset:
            raise ValueError("Overlapping component definition edits.")
        replacement_by_offset[start] = (renamed_part, end)

    deletion_names = set(port_deletions or ())
    enabled_changes = dict(port_enabled_changes or {})
    dc_list = list(dc_settings or ())
    vrm_list = list(vrm_sink_settings or ())
    act_changes = dict(channel_activation_changes or {})
    grp_changes = dict(channel_group_changes or {})
    diff_list = None if diff_channels is None else tuple(diff_channels)
    inv = inventory
    needs_sections = bool(port_requests or deletion_names or enabled_changes or dc_list or vrm_list
                          or resistance_changes or enable_resistance_mode or act_changes or grp_changes
                          or diff_list is not None or refdes_component_changes or renames)
    if inv is None and needs_sections:
        inv = scan_spd_inventory(source, progress_callback)
    changed_components = {}
    if refdes_component_changes or refdes_activation_status_changes or renames:
        component_changes = refdes_component_changes or {}
        status_changes = refdes_activation_status_changes or {}
        records = refdes_records if refdes_records is not None else (inv or scan_spd_inventory(source)).refdes_records
        for record in records:
            new_component = component_changes.get(record.refdes_name) or renames.get(record.component_name)
            new_status = status_changes.get(record.refdes_name)
            if new_component is None and new_status is None:
                continue
            if record.connect_line_start_offset is None or record.connect_line_end_offset is None or record.connect_line is None:
                raise ValueError(f"RefDes {record.refdes_name} does not include .Connect line metadata.")
            connect_line = record.connect_line
            if new_component is not None:
                connect_line = _replace_connect_component(connect_line, new_component)
                changed_components[record.refdes_name] = new_component
            if new_status is not None:
                connect_line = _replace_connect_activation_status(connect_line, new_status)
            replacement_by_offset[record.connect_line_start_offset] = (
                _normalize_newlines(connect_line),
                record.connect_line_end_offset,
            )

    if inv is not None and needs_sections:
        editing_ports = bool(port_requests or deletion_names or enabled_changes or changed_components)
        if inventory is not None:
            _validate_port_metadata(source, inv, editing_ports=editing_ports,
                                    editing_resistance=bool(resistance_changes or enable_resistance_mode),
                                    progress_callback=progress_callback)
        records = {record.name: record for record in inv.port_records}
        if editing_ports and len(records) != len(inv.port_records):
            raise ValueError("Duplicate Port names make Port mutation ambiguous.")
        unknown = (deletion_names | set(enabled_changes)) - set(records)
        if unknown:
            raise ValueError(f"Unknown Port: {', '.join(sorted(unknown))}")
        overlap = deletion_names & set(enabled_changes)
        if overlap:
            raise ValueError(f"Cannot delete and change activation for the same Port: {', '.join(sorted(overlap))}")
        if any(type(enabled) is not bool for enabled in enabled_changes.values()):
            raise ValueError("Port activation values must be boolean.")
        for name, record in records.items():
            if name in deletion_names:
                if record.record_end_offset is None:
                    raise ValueError(f"Cannot safely determine the end of Port {name}.")
                replacement_by_offset[record.header_start_offset] = ("", record.record_end_offset)
                continue
            header = record.header_line
            if changed_components:
                header = _update_linked_port_model(header, changed_components)
            if name in enabled_changes:
                header = _replace_port_enabled(header, enabled_changes[name])
            if header != record.header_line:
                replacement_by_offset[record.header_start_offset] = (header, record.header_end_offset)

    nets_by_name: dict[str, list[NetRecord]] = {}
    if inv is not None:
        for record in inv.net_records:
            nets_by_name.setdefault(record.net_name, []).append(record)
    for net_name, selected in act_changes.items():
        if type(selected) is not bool:
            raise ValueError(f"Channel activation value must be boolean: {net_name}")
        matches = nets_by_name.get(net_name, [])
        if not matches:
            raise ValueError(f"Unknown NET in .NetList: {net_name}")
        if len(matches) > 1:
            raise ValueError(f"Duplicate .NetList entries make channel activation ambiguous: {net_name}")
    for net_name, new_group in grp_changes.items():
        if new_group not in {"", "PowerNets"}:
            raise ValueError(f"Unsupported channel group target for {net_name}: {new_group}")
        matches = nets_by_name.get(net_name, [])
        if not matches:
            raise ValueError(f"Unknown NET in .NetList: {net_name}")
        if len(matches) > 1:
            raise ValueError(f"Duplicate .NetList entries make group change ambiguous: {net_name}")
        if matches[0].group.lower() not in {"", "powernets"}:
            raise ValueError(f"Only Signal and PowerNets channels can change group: {net_name}")
    act_changes = {name: selected for name, selected in act_changes.items() if nets_by_name[name][0].selected != selected}
    grp_changes = {name: grp for name, grp in grp_changes.items() if nets_by_name[name][0].group != grp}
    if inv is not None and inv.diff_error and (grp_changes or diff_list is not None):
        raise ValueError(inv.diff_error)
    if inv is not None and grp_changes and diff_list is None:
        promoted = {name for name, grp in grp_changes.items() if grp != ""}
        for pair in inv.diff_channels:
            if pair.net_a in promoted or pair.net_b in promoted:
                raise ValueError(f"Differential pair members must be Signal NETs: {pair.name}")

    dc_by_net: dict[str, DcSetting] = {}
    effective_power_nets: tuple[str, ...] | None = None
    effective_active_nets: tuple[str, ...] | None = None
    if inv is not None and (act_changes or grp_changes or dc_list or diff_list is not None):
        dc_target_names = {setting.net_name for setting in dc_list}
        eff_group = {r.net_name: grp_changes.get(r.net_name, r.group) for r in inv.net_records}
        eff_selected = {
            r.net_name: (True if r.net_name in dc_target_names else act_changes.get(r.net_name, r.selected))
            for r in inv.net_records
        }
        effective_power_nets = tuple(dict.fromkeys(
            r.net_name for r in inv.net_records
            if eff_group[r.net_name].lower() == "powernets" and eff_selected[r.net_name]
        ))
        active_set = set(inv.net_names)
        for r in inv.net_records:
            if eff_selected[r.net_name] and eff_group[r.net_name]:
                active_set.add(r.net_name)
            else:
                active_set.discard(r.net_name)
        effective_active_nets = tuple(sorted(active_set))

    if port_requests:
        assert inv is not None
        resolved = validate_port_requests(
            source, port_requests, refdes_records=refdes_records, inventory=inv, revalidate_metadata=False,
            effective_power_nets=effective_power_nets, effective_net_names=effective_active_nets,
        )
        port_lines: list[str] = []
        for index, (request, record, target_tokens, reference_tokens) in enumerate(resolved, start=inv.max_port_number + 1):
            component = (refdes_component_changes or {}).get(
                record.refdes_name,
                renames.get(record.component_name, record.component_name),
            )
            target_token = target_tokens[0]
            pin = target_token.split("!!", 1)[1].split("::", 1)[0] if len(target_tokens) == 1 and "!!" in target_token else ""
            suffix = f"_{pin}" if pin else ""
            disabled = "" if request.enabled else " Disabled"
            port_lines.append(
                f'Port{index}_{request.instance}{suffix}::{request.target_net}{disabled} Auto GenFromCktInstance="{request.instance}" GenFromCktModel="{component}"\n'
            )
            port_lines.extend(_format_port_terminal("PositiveTerminal", target_tokens))
            port_lines.extend(_format_port_terminal("NegativeTerminal", reference_tokens))
        if inv.port_insertion_offset is None:
            raise ValueError("SPD has no safe .Port/.EndPort section.")
        port_text = "".join(port_lines)
        if inv.port_section_start_offset is None:
            port_text = ".Port\n" + port_text + ".EndPort\n\n"
        insertions.setdefault(inv.port_insertion_offset, []).append(port_text)

    if dc_list:
        assert inv is not None
        known_nets = set(inv.net_names if effective_active_nets is None else effective_active_nets)
        for setting in dc_list:
            matches = [r for r in nets_by_name.get(setting.net_name, []) if grp_changes.get(r.net_name, r.group).lower() == "powernets"]
            if not matches:
                raise ValueError(f"Unknown power NET: {setting.net_name}")
            if len(matches) > 1 or len(nets_by_name.get(setting.net_name, [])) > 1:
                raise ValueError(f"Duplicate .NetList entries make DC setting ambiguous: {setting.net_name}")
            if setting.net_name in dc_by_net:
                raise ValueError(f"Duplicate DC setting: {setting.net_name}")
            if not setting.ground_net or any(char.isspace() for char in setting.ground_net):
                raise ValueError("Pairing P/G NET is required.")
            if setting.ground_net == setting.net_name:
                raise ValueError("Pairing P/G NET must differ from the power NET.")
            if setting.ground_net not in known_nets:
                raise ValueError(f"Pairing P/G NET is not present in .NetList: {setting.ground_net}")
            if isinstance(setting.voltage, bool) or not math.isfinite(float(setting.voltage)):
                raise ValueError(f"Voltage must be a finite number: {setting.net_name}")
            dc_by_net[setting.net_name] = setting

    if grp_changes:
        assert inv is not None
        if inv.netlist_section_start_offset is None or inv.netlist_section_end_offset is None:
            raise ValueError("SPD has no safe .NetList/.EndNetList section.")
        rebuilt_netlist = _rebuild_netlist_section(source, inv, act_changes, grp_changes, dc_by_net)
        replacement_by_offset[inv.netlist_section_start_offset] = (rebuilt_netlist, inv.netlist_section_end_offset)
    elif act_changes or dc_by_net:
        for net_name in dict.fromkeys((*act_changes, *dc_by_net)):
            record = nets_by_name[net_name][0]
            if net_name in dc_by_net:
                setting = dc_by_net[net_name]
                updated = _apply_dc_setting(record.line, float(setting.voltage), setting.ground_net)
            else:
                updated = _set_net_line_selected(record.line, act_changes[net_name])
            replacement_by_offset[record.line_start_offset] = (updated + "\n", record.line_end_offset)

    if diff_list is not None:
        assert inv is not None
        seen_diff_names: set[str] = set()
        seen_diff_nets: set[str] = set()
        for pair in diff_list:
            for token in (pair.name, pair.net_a, pair.net_b):
                if not token or any(char.isspace() for char in token) or '"' in token:
                    raise ValueError(f"Invalid differential pair token: {token or '(empty)'}")
            if pair.net_a == pair.net_b:
                raise ValueError(f"Differential pair must reference two distinct NETs: {pair.net_a}")
            if pair.name in seen_diff_names:
                raise ValueError(f"Duplicate differential pair name: {pair.name}")
            seen_diff_names.add(pair.name)
            for net_name in (pair.net_a, pair.net_b):
                matches = nets_by_name.get(net_name, [])
                if not matches:
                    raise ValueError(f"Differential pair references unknown NET: {net_name}")
                if len(matches) > 1:
                    raise ValueError(f"Duplicate .NetList entries make differential pair ambiguous: {net_name}")
                if grp_changes.get(net_name, matches[0].group) != "":
                    raise ValueError(f"Differential pair members must be Signal NETs: {net_name}")
                if net_name in seen_diff_nets:
                    raise ValueError(f"NET belongs to more than one differential pair: {net_name}")
                seen_diff_nets.add(net_name)
        if diff_list != inv.diff_channels:
            diff_body = "".join(f'{pair.name} "{pair.net_a}" "{pair.net_b}"\n' for pair in diff_list)
            if inv.diff_section_start_offset is not None and inv.diff_section_end_offset is not None:
                with source.open("rb") as handle:
                    handle.seek(inv.diff_section_start_offset)
                    raw = handle.read(inv.diff_section_end_offset - inv.diff_section_start_offset).decode("utf-8")
                lines = _normalize_newlines(raw).splitlines(keepends=True)
                # Comments are not part of a pair and survive even after ungrouping the last pair.
                notes = "".join(line for line in lines[1:-1] if not line.strip() or line.lstrip().startswith("*"))
                diff_text = lines[0] + notes + diff_body + lines[-1] if diff_list else notes
                replacement_by_offset[inv.diff_section_start_offset] = (diff_text, inv.diff_section_end_offset)
            elif diff_list:
                if inv.diff_insertion_offset is None:
                    raise ValueError("SPD has no safe .DiffChannels location.")
                with source.open("rb") as handle:
                    peek_start = max(0, inv.diff_insertion_offset - 64)
                    handle.seek(peek_start)
                    before = handle.read(inv.diff_insertion_offset - peek_start)
                last_line = _normalize_newlines(before.decode("utf-8", errors="replace")).rstrip("\n").rsplit("\n", 1)[-1].strip()
                header = "" if last_line == "* DiffChannel description lines" else "\n* DiffChannel description lines\n"
                diff_text = f"{header}.DiffChannels\n{diff_body}.EndDiffChannels\n"
                insertions.setdefault(inv.diff_insertion_offset, []).append(diff_text)

    if vrm_list:
        assert inv is not None
        vrm_records: dict[tuple[str, str], list[VrmSinkRecord]] = {}
        for record in inv.vrm_sink_records:
            vrm_records.setdefault(record.key, []).append(record)
        seen_keys: set[tuple[str, str]] = set()
        for setting in vrm_list:
            key = (setting.kind, setting.name)
            matches = vrm_records.get(key, [])
            if not matches:
                raise ValueError(f"Unknown {setting.kind}: {setting.name}")
            if len(matches) > 1:
                raise ValueError(f"Duplicate {setting.kind} names make the setting ambiguous: {setting.name}")
            if key in seen_keys:
                raise ValueError(f"Duplicate {setting.kind} setting: {setting.name}")
            seen_keys.add(key)
            record = matches[0]
            existing = dict(record.properties)
            changes = dict(setting.changes)
            if not changes:
                raise ValueError(f"No property change queued for {setting.kind} {setting.name}.")
            for prop, value in changes.items():
                if prop not in existing:
                    raise ValueError(f"{setting.kind} {setting.name} has no {prop} property.")
                if not value or any(char.isspace() for char in value) or '"' in value:
                    raise ValueError(f"{prop} must be a single unquoted token: {value or '(empty)'}")
                if is_number(existing[prop]) and not is_number(value):
                    raise ValueError(f"{prop} must be a finite number: {value}")
            replacement_by_offset[record.line_start_offset] = (
                _apply_vrm_sink_setting(record.line, changes) + "\n",
                record.line_end_offset,
            )

    if resistance_changes or enable_resistance_mode:
        assert inv is not None
        _report_progress(progress_callback, "Preparing resistance measurements", 0, 0)
        for start, end, text in build_resistance_edits(source, inv, resistance_changes or {}, enable_resistance_mode):
            if start == end:
                insertions.setdefault(start, []).append(text)
            elif start in replacement_by_offset:
                raise ValueError("Overlapping PowerDC edits. Check the SPD section boundaries.")
            else:
                replacement_by_offset[start] = (text, end)

    # An insertion can share its offset with a replacement of the following record.
    for offset, additions in insertions.items():
        if offset == source_signature[2]:
            with source.open("rb") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in (b"\n", b"\r"):
                    additions.insert(0, "\n")
        following, end = replacement_by_offset.get(offset, ("", offset))
        replacement_by_offset[offset] = ("".join(additions) + following, end)

    cursor = 0
    for start_offset, (_, end_offset) in sorted(replacement_by_offset.items()):
        if not cursor <= start_offset <= end_offset <= source_signature[2]:
            raise ValueError("Overlapping or stale SPD edit ranges; reload before exporting.")
        cursor = end_offset

    temporary_path: Path | None = None
    try:
        _report_progress(progress_callback, "Writing new SPD", 0, source_signature[2])
        with source.open("rb", buffering=_CHUNK_SIZE) as src, NamedTemporaryFile(
            mode="wb", buffering=_CHUNK_SIZE, dir=output.parent, prefix=f".{output.name}.", suffix=".tmp", delete=False
        ) as dst:
            temporary_path = Path(dst.name)
            cursor = 0
            pending_cr = False
            for start_offset in sorted(replacement_by_offset):
                replacement, end_offset = replacement_by_offset[start_offset]
                pending_cr = _copy_range(src, dst, cursor, start_offset, pending_cr,
                                         progress_callback=progress_callback, total=source_signature[2])
                if pending_cr:
                    dst.write(b"\n")
                    pending_cr = False
                dst.write(replacement.encode("utf-8"))
                cursor = end_offset
            pending_cr = _copy_range(src, dst, cursor, None, pending_cr,
                                     progress_callback=progress_callback, total=source_signature[2])
            if pending_cr:
                dst.write(b"\n")
            _report_progress(progress_callback, "Finalizing new SPD", 0, 0)
            dst.flush()
            os.fsync(dst.fileno())
        if _source_signature(source) != source_signature:
            raise ValueError("SPD changed during export; reload before exporting.")
        _ensure_output_is_not_source(source, output)
        os.replace(temporary_path, output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _source_signature(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _ensure_output_is_not_source(source: Path, output: Path) -> None:
    if source.exists() and output.exists() and os.path.samefile(source, output):
        raise ValueError("Output path must differ from the source SPD path; writing would destroy the source.")
    if source.resolve() == output.resolve():
        raise ValueError("Output path must differ from the source SPD path; writing would destroy the source.")


def _copy_range(
    src, dst, start: int, end: int | None, pending_cr: bool, *,
    progress_callback: ProgressCallback | None = None, total: int = 0,
) -> bool:
    """Copy [start, end) (or to EOF when end is None), LF-normalizing while streaming."""
    src.seek(start)
    remaining = None if end is None else end - start
    while remaining is None or remaining > 0:
        size = _CHUNK_SIZE if remaining is None else min(_CHUNK_SIZE, remaining)
        chunk = src.read(size)
        if not chunk:
            if remaining:
                raise ValueError("SPD ended before the scanned edit range; reload before exporting.")
            break
        if remaining is not None:
            remaining -= len(chunk)
        normalized, pending_cr = _normalize_chunk(chunk, pending_cr)
        dst.write(normalized)
        if progress_callback and start // _SCAN_WINDOW != (start + len(chunk)) // _SCAN_WINDOW:
            progress_callback("Writing new SPD", start + len(chunk), total)
        start += len(chunk)
    return pending_cr


def _normalize_chunk(chunk: bytes, pending_cr: bool) -> tuple[bytes, bool]:
    if not pending_cr and b"\r" not in chunk:
        return chunk, False
    prefix = b""
    if pending_cr:
        if chunk[:1] == b"\n":
            chunk = chunk[1:]
        prefix = b"\n"
    trailing_cr = chunk.endswith(b"\r")
    if trailing_cr:
        chunk = chunk[:-1]
    normalized = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return prefix + normalized, trailing_cr


def _parse_component_name(first_header_line: str) -> str:
    match = _PARTIAL_RE.match(first_header_line)
    if not match:
        return first_header_line.split(maxsplit=1)[1].strip() if " " in first_header_line else first_header_line
    return match.group(1).strip()


_PART_RE = re.compile(r"^\.Part\s+(\S+)(.*)$", re.IGNORECASE)


def _rename_partial_header(header_lines: Sequence[str], name: str) -> list[str]:
    first = header_lines[0]
    match = _PARTIAL_RE.match(first)
    if match:
        first = f".PartialCkt {name} ExtNode = {match.group(2)}"
    else:
        parts = first.split(maxsplit=1)
        first = f"{parts[0]} {name}"
    return [first, *header_lines[1:]]


def _rename_part_lines(lines: Sequence[str], name: str) -> str:
    match = _PART_RE.match(lines[0])
    if not match:
        raise ValueError(f"Invalid .Part line: {lines[0]}")
    return "\n".join([f".Part {name}{match.group(2)}", *lines[1:]]) + "\n"


def _find_part_entries(
    path: Path, names: set[str], progress_callback: ProgressCallback | None,
) -> dict[str, tuple[int, int, list[str]]]:
    """Index only component definitions outside model bodies, keyed by folded name."""
    found: dict[str, tuple[int, int, list[str]]] = {}
    if not names or not path.stat().st_size:
        return found
    pattern = re.compile(rb"(\.(?:Part|(?:End)?PartialCkt))(?=[ \t\r\n]|$)", re.IGNORECASE)
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        offsets, _ = _section_offsets(data, progress_callback, pattern=pattern)
        for start in offsets.get(b".part", ()):
            lines, end = _header_lines(data, start)
            match = _PART_RE.match(lines[0])
            if not match or match[1].casefold() not in names:
                continue
            key = match[1].casefold()
            if key in found:
                raise ValueError(f"Duplicate .Part definitions for {match[1]}.")
            found[key] = (start, end, [_strip_newline(line) for line in lines])
    return found


def _parse_ext_nodes(header_lines: Sequence[str]) -> list[str]:
    match = _PARTIAL_RE.match(header_lines[0])
    if not match:
        return []
    ext_text = [match.group(2)]
    for continuation in header_lines[1:]:
        stripped = continuation.lstrip()
        ext_text.append(stripped.removeprefix("+"))
    return [token for token in " ".join(ext_text).split() if token]


def _parse_connect_line(
    line: str,
    *,
    start_offset: int | None = None,
    end_offset: int | None = None,
) -> RefDesRecord | None:
    match = _CONNECT_RE.match(_strip_newline(line))
    if not match:
        return None
    return RefDesRecord(
        component_name=match.group(2),
        refdes_name=match.group(1),
        activation_status=_activation_status(match.group(3) or ""),
        connect_line_start_offset=start_offset,
        connect_line_end_offset=end_offset,
        connect_line=line,
    )


def _is_ground_net_name(net_name: str) -> bool:
    """Heuristically detect common ground NET names when .NetList does not classify them."""
    base = re.sub(r"/\d+$", "", net_name.strip()).upper()
    if not base:
        return False
    tokens = [token for token in re.split(r"[^A-Z0-9]+", base) if token]
    if not tokens:
        return False
    if any(_POWER_TOKEN_RE.fullmatch(token) for token in tokens):
        return False
    return any(_GROUND_TOKEN_RE.fullmatch(token) for token in tokens)


def select_primary_net_name(
    ordered_nets: Sequence[str],
    *,
    active_power_nets: frozenset[str],
    all_power_nets: frozenset[str],
    all_ground_nets: frozenset[str],
) -> str:
    """Pick the representative NET for a RefDes, preferring power/non-ground NETs over ground."""
    if not ordered_nets:
        return ""
    if len(ordered_nets) == 1:
        return ordered_nets[0]
    for net in ordered_nets:
        if net in active_power_nets:
            return net
    for net in ordered_nets:
        if net in all_power_nets:
            return net
    for net in ordered_nets:
        if net not in all_ground_nets and not _is_ground_net_name(net):
            return net
    for net in ordered_nets:
        if net not in all_ground_nets:
            return net
    return ordered_nets[0]


def _replace_connect_component(line: str, component_name: str) -> str:
    match = re.match(r"^(\.Connect\s+\S+\s+)(\S+)(.*)$", line, re.IGNORECASE | re.DOTALL)
    if not match:
        raise ValueError(f"Invalid .Connect line: {_strip_newline(line)}")
    return f"{match.group(1)}{component_name}{match.group(3)}"


def _usage_fields(text: str) -> list[re.Match[str]]:
    return [match for match in _PROPERTY_RE.finditer(text) if match[1].lower() == "usage"]


# Cadence can add bit 9 on save without changing the existing activation triplet.
_USAGE_AUTO_FLAG = 1 << 9
_ACTIVATION_BITS = {"Automatic": 0, "Enabled": 0b1000, "Disabled": 0b111000}


def _known_usage(text: str) -> int | None:
    if re.fullmatch(r"0[bB][01]{1,32}", text):
        flags = int(text, 2)
        if (flags & ~_USAGE_AUTO_FLAG) in _ACTIVATION_BITS.values():
            return flags
    return None


def _replace_connect_activation_status(line: str, activation_status: str) -> str:
    if activation_status not in _ACTIVATION_BITS:
        raise ValueError(f"Unknown activation status: {activation_status}")
    bits = _ACTIVATION_BITS[activation_status]
    fields = _usage_fields(line)
    if len(fields) > 1:
        raise ValueError("Duplicate Usage properties in .Connect header.")
    if fields:
        field = fields[0]
        original = _known_usage(field[2])
        if original is None:
            raise ValueError(f"Cannot safely change unsupported .Connect Usage: {field[2]}.")
        bits |= original & _USAGE_AUTO_FLAG
        if bits:
            return line[:field.start(2)] + bin(bits) + line[field.end(2):]
        before, after = line[:field.start()].rstrip(" \t"), line[field.end():]
        if before.rpartition("\n")[2].strip() == "+" and not after.partition("\n")[0].strip():
            return before[:before.rfind("\n") + 1] + after.partition("\n")[2]
        return before + after
    if not bits:
        return line
    match = re.match(r"^(\.Connect\s+\S+\s+\S+)(.*)$", line, re.IGNORECASE | re.DOTALL)
    if not match:
        raise ValueError(f"Invalid .Connect line: {_strip_newline(line)}")
    return f"{match.group(1)} Usage = {bin(bits)}{match.group(2)}"


def _activation_status(attributes: str) -> str:
    fields = _usage_fields(attributes)
    if not fields:
        return "Automatic"
    if len(fields) > 1:
        return "Unknown"
    flags = _known_usage(fields[0][2])
    if flags is None:
        return "Unknown"
    return next(status for status, bits in _ACTIVATION_BITS.items() if bits == flags & ~_USAGE_AUTO_FLAG)


def _decode_line(raw_line: bytes) -> str:
    return raw_line.decode("utf-8", errors="replace")


def _report_progress(callback: ProgressCallback | None, message: str, current: int, total: int) -> None:
    if callback is not None:
        callback(message, current, total)


def _strip_newline(line: str) -> str:
    return line.rstrip("\r\n")


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_model_text(text: str) -> str:
    normalized = _normalize_newlines(text)
    return normalized if not normalized or normalized.endswith("\n") else normalized + "\n"


def _prepare_replacement_body(text: str, ext_nodes: Sequence[str]) -> str:
    if re.search(r"(?im)^\s*\.(?:End)?PartialCkt(?:\s|$)", text):
        raise ValueError("Replacement body must not contain .PartialCkt or .EndPartialCkt markers.")
    if re.search(r"(?im)^\s*\.SUBCKT(?:\s|$)", text):
        text = prepare_model_for_partialckt(text, ext_nodes)
    return _normalize_model_text(text)

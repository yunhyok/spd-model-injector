"""PowerDC resistance measurements, indexed by source order (names can repeat)."""

from __future__ import annotations

import mmap
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from spd_model_injector.core.spd import ConnectNode, SpdInventory


MODELS = {
    1: "Lumped to Lumped",
    2: "Lumped to Multiple",
    3: "Multiple to Lumped",
    4: "Multiple to Multiple",
}


@dataclass(frozen=True)
class Terminal:
    refdes: str
    net: str
    pins: tuple[str, ...] = ()  # Empty selects every pin on this NET.


@dataclass(frozen=True)
class Measurement:
    name: str
    positive: Terminal | None
    negative: Terminal | None
    mode: str = "Partial"
    model: int = 1
    short_vrm: bool = False
    other_ckt: bool = True
    enabled: bool = True
    max_resistance: str = ""


@dataclass(frozen=True)
class ResistanceRecord:
    value: Measurement
    start: int
    header_end: int
    end: int
    header: str


@dataclass(frozen=True)
class ResistanceSection:
    records: tuple[ResistanceRecord, ...] = ()
    insertion: int | None = None
    start: int | None = None
    header_end: int | None = None
    header: str = ""
    active: bool = False
    error: str = ""


_PIN = re.compile(r'\.Pin\s+Name\s*=\s*"(Positive|Negative) Pin"\s*\n(.*?)^\.EndPin[ \t]*$', re.I | re.M | re.S)
_MAP = re.compile(
    r'\.Map\s+CircuitName\s*=\s*(\S+)\s+CircuitPinName\s*=\s*(\S+)\s+'
    r'\.Node\s+Name\s*=\s*Node\S*?::(\S+)\s+\.EndMap\s*', re.I
)


def _terminals(body: str) -> tuple[Terminal | None, Terminal | None]:
    # Only offer to rebuild plain component mappings. Manual nodes and extra pin
    # attributes remain available for header edits without rewriting their body.
    pins = list(_PIN.finditer(body))
    if len(pins) != 2 or _PIN.sub("", body).strip():
        return None, None
    result = {}
    for pin in pins:
        mappings = pin[2].strip()
        entries = _MAP.findall(mappings)
        if not entries or _MAP.sub("", mappings).strip() or len({(r, n) for r, _, n in entries}) != 1:
            return None, None
        result[pin[1].lower()] = Terminal(entries[0][0], entries[0][2], tuple(p for _, p, _ in entries))
    return result.get("positive"), result.get("negative")


def _fields(header: str) -> dict[str, str]:
    from spd_model_injector.core.spd import _PROPERTY_RE

    fields = {}
    for match in _PROPERTY_RE.finditer(header):
        key, value = match.groups()
        key = key.lower()
        if key in fields:
            raise ValueError(f"Duplicate PowerDC property: {key}.")
        if ('"' in value and (value.count('"') != 2 or not value.startswith('"') or not value.endswith('"'))
                or header[match.end():match.end() + 1].strip()):
            raise ValueError(f"Malformed PowerDC property: {key}.")
        fields[key] = value.strip('"')
    return fields


def scan_resistance(
    data: mmap.mmap, markers: list[tuple[str, int]], netlist: int | None
) -> ResistanceSection:
    if not markers:
        return ResistanceSection(insertion=netlist)
    try:
        if markers[0][0] != "powerdc" or markers[-1][0] != "endpowerdc" or len(markers) % 2:
            raise ValueError("Expected one complete .PowerDC section with paired resistance markers.")
        start, end = markers[0][1], markers[-1][1]
        header_end = data.find(b"\n", start, end) + 1
        header = data[start:header_end].decode("utf-8").rstrip("\r\n")
        active = _fields(header).get("simulationtype") == "3"
        records = []
        for (left, offset), (right, closing) in zip(markers[1:-1:2], markers[2:-1:2], strict=True):
            if (left, right) != ("resistance", "endresistance"):
                raise ValueError("Overlapping or unpaired PowerDC resistance blocks.")
            line_end = data.find(b"\n", offset, closing) + 1
            block_end = data.find(b"\n", closing, end) + 1
            line = data[offset:line_end].decode("utf-8").rstrip("\r\n")
            fields = _fields(line)
            body = data[line_end:closing].decode("utf-8").replace("\r\n", "\n")
            if (not fields.get("name") or not block_end or not line_end or body.lstrip().startswith("+")
                    or data[closing:block_end].strip().lower() != b".endresistance"
                    or re.search(r"(?im)^[ \t]*\.(?!(?:End)?(?:Pin|Map|Node)\b)", body)):
                raise ValueError("Unsupported or incomplete .Resistance block.")
            for flag in ("mode", "shortvrm", "otherckt", "checked"):
                if fields.get(flag, "1") not in ("0", "1"):
                    raise ValueError(f"Unsupported {flag} in {fields['name']}.")
            value = Measurement(
                fields["name"], *_terminals(body),
                mode="Partial" if fields.get("mode") == "0" else "Loop",
                model=int(fields.get("model", "0")),
                short_vrm=fields.get("shortvrm") != "0",
                other_ckt=fields.get("otherckt") != "0",
                enabled=fields.get("checked") != "0",
                max_resistance=fields.get("maxresistance", ""),
            )
            records.append(ResistanceRecord(value, offset, line_end, block_end, line))
        insertion = records[-1].end if records else end
        return ResistanceSection(tuple(records), insertion, start, header_end, header, active)
    except ValueError as exc:
        # An unsupported PowerDC section must not prevent unrelated SPD edits.
        return ResistanceSection(error=str(exc))


def _rewrite(header: str, changes: dict[str, str]) -> str:
    from spd_model_injector.core.spd import _PROPERTY_RE

    pending = {k.lower(): (k, v) for k, v in changes.items()}

    def update(match: re.Match[str]) -> str:
        prop = pending.pop(match[1].lower(), None)
        if prop is None:
            return match[0]
        return match[0][:match.start(2) - match.start()] + prop[1] if prop[1] else ""

    text = _PROPERTY_RE.sub(update, header).rstrip()
    return text + "".join(f" {k} = {v}" for k, v in pending.values() if v) + "\n"


def _properties(value: Measurement) -> dict[str, str]:
    return {
        "Mode": "0" if value.mode == "Partial" else "1",
        "Model": str(value.model),
        "ShortVRM": str(int(value.short_vrm)),
        "OtherCKT": str(int(value.other_ckt)),
        "MaxResistance": value.max_resistance,
        "Name": f'"{value.name}"',
        "Checked": str(int(value.enabled)),
    }


def _validate(value: Measurement, old: Measurement | None) -> None:
    from spd_model_injector.core.spd import is_number

    if not value.name.strip() or not value.name.isprintable() or '"' in value.name:
        raise ValueError("Enter a resistance name without quotes or control characters.")
    if value.mode not in ("Partial", "Loop"):
        raise ValueError("Choose Partial or Loop.")
    if type(value.model) is not int or (value.model not in MODELS and (not old or value.model != old.model)):
        raise ValueError("Choose a resistance model.")
    if any(type(flag) is not bool for flag in (value.short_vrm, value.other_ckt, value.enabled)):
        raise ValueError("Resistance switches must be boolean.")
    spec = value.max_resistance
    if spec and (not is_number(spec) or float(spec) < 0):
        raise ValueError("DC-R Spec must be a finite, non-negative number in ohms or blank.")


def terminal_nodes(path: Path, inventory: SpdInventory, terminal: Terminal) -> list[ConnectNode]:
    from spd_model_injector.core.spd import read_connect_nodes

    records = [r for r in inventory.refdes_records if r.refdes_name == terminal.refdes]
    if len(records) != 1:
        raise ValueError(f"Unknown or duplicate RefDes: {terminal.refdes}.")
    nodes = [n for n in read_connect_nodes(path, records[0]) if n.net_name == terminal.net]
    if not nodes:
        raise ValueError(f"No pins found on {terminal.refdes} / {terminal.net}.")
    return sorted(nodes, key=lambda n: n.pin)


def _pin_text(path: Path, inventory: SpdInventory, value: Measurement) -> str:
    from spd_model_injector.core.spd import _package_node_base

    lines = []
    used = set()
    for side, terminal in (("Positive", value.positive), ("Negative", value.negative)):
        if terminal is None or not terminal.net:
            raise ValueError(f"Select the {side} RefDes and NET.")
        nodes = terminal_nodes(path, inventory, terminal)
        wanted = set(terminal.pins)
        selected = [n for n in nodes if n.pin in wanted] if wanted else nodes
        found = {n.pin for n in selected}
        if (not selected or len(found) != len(selected) or len(wanted) != len(terminal.pins)
                or (wanted and wanted != found)):
            raise ValueError(f"Missing or duplicate pins on {terminal.refdes} / {terminal.net}.")
        lines.append(f'.Pin Name = "{side} Pin"\n')
        for node in selected:
            base = _package_node_base(node.token)
            if base in used:
                raise ValueError(f"Repeated node or overlapping terminals: {node.token}.")
            used.add(base)
            token = node.token[len("$Package."):]
            if any(not t.isprintable() or '"' in t or "=" in t for t in (terminal.refdes, node.pin, token)):
                raise ValueError("Unsupported characters in a resistance pin mapping.")
            lines.append(f".Map CircuitName = {terminal.refdes} CircuitPinName = {node.pin}\n"
                         f".Node Name = {token}\n.EndMap\n")
        lines.append(".EndPin\n")
    return "".join(lines)


def build_resistance_edits(
    path: Path, inventory: SpdInventory, changes: Mapping[int, Measurement | None], enable_mode: bool = False
) -> list[tuple[int, int, str]]:
    """Resolve the same staged edits during dialog validation and atomic export."""
    section = inventory.resistance
    if section.error or section.insertion is None:
        raise ValueError(section.error or "No safe location for PowerDC measurements in this SPD.")
    records = section.records
    names = Counter(record.value.name.casefold() for i, record in enumerate(records) if i not in changes)
    names.update(value.name.casefold() for value in changes.values() if value is not None)
    edits, additions = [], []
    for index, value in sorted(changes.items()):
        if type(index) is not int or index < 0:
            raise ValueError("Invalid resistance row.")
        record = records[index] if index < len(records) else None
        if value is None:
            if record is None:
                raise ValueError("Cannot delete an unknown measurement.")
            edits.append((record.start, record.end, ""))
            continue
        old = record.value if record else None
        _validate(value, old)
        if (not old or old.name != value.name) and names[value.name.casefold()] > 1:
            raise ValueError(f"Duplicate resistance name: {value.name}.")
        props = _properties(value)
        if record is None:
            additions.append(_rewrite(".Resistance", props) + _pin_text(path, inventory, value) + ".EndResistance\n")
            continue
        previous = _properties(old)
        header = _rewrite(record.header, {k: v for k, v in props.items() if previous[k] != v})
        if (value.positive, value.negative) == (old.positive, old.negative):
            edits.append((record.start, record.header_end, header))
        else:
            if old.positive is None or old.negative is None:
                raise ValueError("Custom pin mappings cannot be rebuilt. Edit the measurement settings only.")
            edits.append((record.start, record.end, header + _pin_text(path, inventory, value) + ".EndResistance\n"))
    if additions:
        text = "".join(additions)
        if section.start is None:
            text = ".PowerDC SimulationType = 3\n" + text + ".EndPowerDC\n\n"
        edits.append((section.insertion, section.insertion, text))
    if enable_mode and not section.active and section.start is not None:
        edits.append((section.start, section.header_end, _rewrite(section.header, {"SimulationType": "3"})))
    return edits

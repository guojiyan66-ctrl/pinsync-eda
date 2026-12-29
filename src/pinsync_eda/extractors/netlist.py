"""Parser for JLCEDA / EasyEDA Pro Protel 2.0 netlist exports (.net).

Validated directly against real netlists exported by JLCEDA Pro v4.1.148
(`eda.sch_ManufactureData.getNetlistFile(..., 'Protel2')`).
"""

from __future__ import annotations

from pathlib import Path
import re

from pinsync_eda.ir import ComponentIR, DiagnosticIR, HardwareIR, NetIR, PinRef

_ELECTRICAL_TYPES = {
    "Passive",
    "Input",
    "Output",
    "Power",
    "Bidirectional",
    "Undefined",
    "OpenCollector",
    "OpenEmitter",
    "HiZ",
    "Unspecified",
}

_GROUND_NET_RE = re.compile(r"^(A|D|P)?GND\d*$|^VSS\d*$|^GROUND$", re.IGNORECASE)
_POWER_NET_RE = re.compile(
    r"^(VBUS|VBAT|VCC|VDD|AVDD|DVDD|VOUT|VIN|3V3|3\.3V|5V|12V|24V|V3P3|V5P0|\+\d+(\.\d+)?V)([_-].*)?$",
    re.IGNORECASE,
)
_NON_POWER_SUFFIX_RE = re.compile(
    r"[_-](ADC\d*|SENSE|SNS|MON|DET|DIV|EN|CTRL|PG|STAT|FB|SW|MEAS)$",
    re.IGNORECASE,
)
_GPIO_PATTERNS = [
    re.compile(r"\b(GPIO\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\bIO(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\bGP(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\b(P[A-G]\d{1,2})\b", re.IGNORECASE),  # STM32 PA0..PG15
]


def normalize_gpio(text: str) -> str:
    """Extract canonical GPIO token (e.g., GPIO21, PA9, GP4) from a pin/net label."""
    if not text:
        return ""
    for idx, pat in enumerate(_GPIO_PATTERNS):
        m = pat.search(text)
        if not m:
            continue
        if idx == 0:
            return m.group(1).upper()
        if idx == 1:
            return f"GPIO{m.group(1)}"
        if idx == 2:
            return f"GPIO{m.group(1)}"
        return m.group(1).upper()
    return ""


def _infer_component_role(designator: str, props: dict[str, str]) -> str:
    des = designator.upper()
    blob = " ".join(
        props.get(k, "")
        for k in ("PARTTYPE", "Device", "Symbol", "LCSC Part Name", "DESCRIPTION", "Name", "Type")
    ).upper()

    if any(tok in blob for tok in ("ESP32", "STM32", "RP2040", "ATMEGA", "CH32", "NRF52", "GD32")):
        return "mcu"
    if des.startswith("LED") or "LED" in blob and ("发光" in blob or "DIODE" in blob or "LED0" in blob):
        return "led"
    if des.startswith(("R", "C", "L", "FB")) and not des.startswith("RL"):
        return "passive"
    if des.startswith(("SW", "KEY", "K", "BTN")):
        return "switch"
    if des.startswith(("Q", "M", "MOS")):
        return "transistor"
    if des.startswith(("J", "P", "CN", "H", "USB", "CON")):
        return "connector"
    if des.startswith("U"):
        return "ic"
    return "unknown"


def _is_ground_net(name: str) -> bool:
    return bool(_GROUND_NET_RE.match(name.strip()))


def _is_power_net(name: str) -> bool:
    clean = name.strip()
    if _NON_POWER_SUFFIX_RE.search(clean):
        return False
    return bool(_POWER_NET_RE.match(clean))


def _parse_component_block(lines: list[str], diagnostics: list[DiagnosticIR]) -> ComponentIR | None:
    props: dict[str, str] = {}
    i = 0
    while i < len(lines):
        key = lines[i].strip()
        if not key or key == "*":
            i += 1
            continue
        val = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if key not in props or (not props[key] and val):
            props[key] = val
        i += 2

    designator = props.get("DESIGNATOR") or props.get("Designator") or ""
    if not designator:
        diagnostics.append(
            DiagnosticIR(
                code="EXTRACT_MISSING_DESIGNATOR",
                severity="WARNING",
                message="Component block in netlist is missing DESIGNATOR and was skipped",
                location="netlist:component",
                suggestion="Ensure every schematic component has a valid designator before export.",
            )
        )
        return None

    device = props.get("Device") or props.get("PARTTYPE") or props.get("Name") or ""
    value = props.get("Value") or props.get("Name") or device
    footprint = props.get("FOOTPRINT") or props.get("Supplier Footprint") or ""
    role = _infer_component_role(designator, props)

    if not device:
        diagnostics.append(
            DiagnosticIR(
                code="EXTRACT_MISSING_DEVICE",
                severity="WARNING",
                message=f"Component {designator} has no Device/PARTTYPE attribute",
                location=f"COMP:{designator}",
                suggestion="Bind a valid device/model to this symbol in JLCEDA Pro.",
            )
        )

    keep_keys = (
        "PARTTYPE",
        "Device",
        "Symbol",
        "Value",
        "Supplier Part",
        "Manufacturer",
        "Manufacturer Part",
        "Datasheet",
        "LCSC Part Name",
        "DESCRIPTION",
        "Unique ID",
    )
    filtered_props = {k: props[k] for k in keep_keys if props.get(k)}

    return ComponentIR(
        designator=designator,
        name=props.get("Name") or device or designator,
        device=device,
        value=value,
        footprint=footprint,
        role=role,
        properties=filtered_props,
    )


def _extract_pin_name(middle: str, comp: ComponentIR | None) -> str:
    if not middle:
        return ""
    candidates: list[str] = []
    if comp:
        for candidate in (comp.properties.get("PARTTYPE", ""), comp.device, comp.name):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    for prefix in candidates:
        marker = prefix + "-"
        if middle.startswith(marker):
            return middle[len(marker) :]
    if "-" in middle:
        return middle.rsplit("-", 1)[-1]
    return middle


def _parse_net_block(
    lines: list[str],
    comp_map: dict[str, ComponentIR],
    diagnostics: list[DiagnosticIR],
) -> NetIR | None:
    clean = [ln.strip() for ln in lines if ln.strip()]
    if not clean:
        return None
    net_name = clean[0]
    endpoints: list[PinRef] = []

    for entry in clean[1:]:
        parts = entry.split()
        if not parts or "-" not in parts[0]:
            diagnostics.append(
                DiagnosticIR(
                    code="EXTRACT_MALFORMED_PIN_ENTRY",
                    severity="WARNING",
                    message=f"Skipping malformed net endpoint '{entry}' in net '{net_name}'",
                    location=f"NET:{net_name}",
                )
            )
            continue

        designator, pin_number = parts[0].split("-", 1)
        rest_tokens = parts[1:]
        if rest_tokens and rest_tokens[-1] in _ELECTRICAL_TYPES:
            rest_tokens = rest_tokens[:-1]
        middle = " ".join(rest_tokens)

        comp = comp_map.get(designator)
        pin_name = _extract_pin_name(middle, comp)
        gpio = normalize_gpio(pin_name) if (comp and comp.role == "mcu") else ""
        if not gpio and comp and comp.role == "connector":
            gpio = normalize_gpio(pin_name)

        pin_ref = PinRef(
            designator=designator,
            pin_number=pin_number,
            pin_name=pin_name,
            gpio=gpio,
        )
        endpoints.append(pin_ref)

        if comp is not None:
            if not any(p.pin_number == pin_number for p in comp.pins):
                comp.pins.append(pin_ref)
        else:
            diagnostics.append(
                DiagnosticIR(
                    code="EXTRACT_UNKNOWN_COMPONENT_REF",
                    severity="WARNING",
                    message=f"Net '{net_name}' references unknown component '{designator}'",
                    location=f"NET:{net_name}",
                )
            )

    return NetIR(
        name=net_name,
        is_power=_is_power_net(net_name),
        is_ground=_is_ground_net(net_name),
        endpoints=endpoints,
    )


def parse_protel2_text(
    text: str,
    *,
    project_name: str,
    source_path: str = "",
    source_kind: str = "netlist",
    eda_version: str = "",
) -> HardwareIR:
    """Parse Protel 2.0 netlist content into canonical HardwareIR."""
    diagnostics: list[DiagnosticIR] = []
    components: list[ComponentIR] = []
    comp_map: dict[str, ComponentIR] = {}
    nets: list[NetIR] = []

    # Normalize Windows double-CR (\r\r\n) or raw CR line endings emitted by JLCEDA exports
    normalized_text = text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = normalized_text.splitlines()
    if not raw_lines or "PROTEL NETLIST" not in raw_lines[0].upper():
        diagnostics.append(
            DiagnosticIR(
                code="EXTRACT_UNEXPECTED_HEADER",
                severity="WARNING",
                message="File does not start with 'PROTEL NETLIST 2.0'; attempting best-effort parse",
                location=source_path or "netlist",
            )
        )

    mode: str | None = None
    buf: list[str] = []

    for line in raw_lines:
        stripped = line.strip()
        if mode is None:
            if stripped == "[":
                mode = "comp"
                buf = []
            elif stripped == "(":
                mode = "net"
                buf = []
        elif mode == "comp":
            if stripped == "]":
                comp = _parse_component_block(buf, diagnostics)
                if comp is not None:
                    components.append(comp)
                    comp_map[comp.designator] = comp
                mode = None
                buf = []
            else:
                buf.append(line)
        elif mode == "net":
            if stripped == ")":
                net = _parse_net_block(buf, comp_map, diagnostics)
                if net is not None:
                    nets.append(net)
                mode = None
                buf = []
            else:
                buf.append(line)

    if mode is not None:
        diagnostics.append(
            DiagnosticIR(
                code="EXTRACT_TRUNCATED_BLOCK",
                severity="ERROR",
                message=f"Netlist ended unexpectedly inside an unclosed '{mode}' block",
                location=source_path or "netlist",
                suggestion="Re-export the netlist from JLCEDA Pro.",
            )
        )

    # Flag suspicious unnamed / auto-generated nets if present alongside missing attributes
    for net in nets:
        if len(net.endpoints) <= 1:
            diagnostics.append(
                DiagnosticIR(
                    code="EXTRACT_SINGLE_ENDPOINT_NET",
                    severity="WARNING",
                    message=f"Net '{net.name}' only connects {len(net.endpoints)} pin(s) (possible floating stub)",
                    location=f"NET:{net.name}",
                    suggestion="Verify whether this pin should be connected or explicitly marked No-Connect.",
                )
            )

    return HardwareIR(
        project_name=project_name,
        source_kind=source_kind,
        source_path=source_path,
        eda_version=eda_version,
        components=components,
        nets=nets,
        diagnostics=diagnostics,
        metadata={
            "componentCount": len(components),
            "netCount": len(nets),
            "format": "protel2",
        },
    )


def parse_protel2_netlist(path: str | Path, *, project_name: str | None = None) -> HardwareIR:
    """Read a Protel 2.0 .net file from disk and return canonical HardwareIR."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8", errors="replace")
    return parse_protel2_text(
        text,
        project_name=project_name or file_path.stem,
        source_path=str(file_path).replace("\\", "/"),
        source_kind="netlist",
    )

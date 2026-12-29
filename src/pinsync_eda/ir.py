"""Canonical Hardware Intermediate Representation (IR) for PinSync-EDA.

Both the offline `.eprj3` parser and the live `lceda-pro` CLI extractor emit
this schema so downstream linters, firmware diff checkers, BSP generators,
and AI agents operate on a single deterministic contract.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "0.1.0"


@dataclass
class PinRef:
    designator: str
    pin_number: str
    pin_name: str = ""
    gpio: str = ""


@dataclass
class ComponentIR:
    designator: str
    name: str
    device: str = ""
    value: str = ""
    footprint: str = ""
    role: str = "unknown"  # mcu | passive | connector | ic | module | unknown
    properties: dict[str, str] = field(default_factory=dict)
    pins: list[PinRef] = field(default_factory=list)


@dataclass
class NetIR:
    name: str
    is_power: bool = False
    is_ground: bool = False
    endpoints: list[PinRef] = field(default_factory=list)


@dataclass
class DiagnosticIR:
    code: str
    severity: str  # ERROR | WARNING | INFO
    message: str
    location: str = ""
    suggestion: str = ""


@dataclass
class HardwareIR:
    project_name: str
    source_kind: str  # eprj3 | lceda-cli | netlist
    source_path: str
    eda_version: str = ""
    schema_version: str = SCHEMA_VERSION
    components: list[ComponentIR] = field(default_factory=list)
    nets: list[NetIR] = field(default_factory=list)
    diagnostics: list[DiagnosticIR] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HardwareIR":
        components = [
            ComponentIR(
                designator=c["designator"],
                name=c.get("name", ""),
                device=c.get("device", ""),
                value=c.get("value", ""),
                footprint=c.get("footprint", ""),
                role=c.get("role", "unknown"),
                properties=dict(c.get("properties", {})),
                pins=[PinRef(**p) for p in c.get("pins", [])],
            )
            for c in data.get("components", [])
        ]
        nets = [
            NetIR(
                name=n["name"],
                is_power=bool(n.get("is_power", False)),
                is_ground=bool(n.get("is_ground", False)),
                endpoints=[PinRef(**p) for p in n.get("endpoints", [])],
            )
            for n in data.get("nets", [])
        ]
        diagnostics = [DiagnosticIR(**d) for d in data.get("diagnostics", [])]
        return cls(
            project_name=data["project_name"],
            source_kind=data.get("source_kind", "unknown"),
            source_path=data.get("source_path", ""),
            eda_version=data.get("eda_version", ""),
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            components=components,
            nets=nets,
            diagnostics=diagnostics,
            metadata=dict(data.get("metadata", {})),
        )

    @classmethod
    def load(cls, path: str | Path) -> "HardwareIR":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

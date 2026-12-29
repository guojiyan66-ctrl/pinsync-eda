"""Command-line interface for PinSync-EDA."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from typing import Any, Sequence

from pinsync_eda import __version__


def _detect_eda_binary() -> str | None:
    for candidate in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _parse_last_json_line(output: str) -> Any:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            return json.loads(stripped)
    return output.strip()


def _run_eda_json(binary: str, args: list[str], timeout: int = 15) -> Any:
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return _parse_last_json_line(proc.stdout)


def cmd_doctor(_args: argparse.Namespace) -> int:
    binary = _detect_eda_binary()
    arduino_cli = shutil.which("arduino-cli")
    payload: dict[str, Any] = {
        "pinsyncVersion": __version__,
        "python": sys.version.split()[0],
        "edaBinary": binary,
        "arduinoCli": arduino_cli,
    }
    if binary:
        try:
            payload["edaDoctor"] = _run_eda_json(binary, ["doctor"])
            payload["edaMode"] = _run_eda_json(binary, ["mode", "query"])
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            payload["edaDoctorError"] = str(exc)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    doctor_ok = isinstance(payload.get("edaDoctor"), dict) and payload["edaDoctor"].get("ok")
    return 0 if (binary and doctor_ok) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pinsync",
        description="PinSync-EDA: JLCEDA schematic <-> embedded firmware sync & BSP agent",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="Check JLCEDA/EasyEDA CLI and toolchain status")
    doctor.set_defaults(func=cmd_doctor)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

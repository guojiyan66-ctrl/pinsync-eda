"""Zero-dependency JLCEDA Pro JavaScript template loader and renderer.

Uses standard-library ``importlib.resources.files`` (Python 3.10+) so templates
load identically from editable source trees, installed site-packages, and zipped
wheels without ``__file__`` path hacks.

Template conventions:
- Placeholders use ``__UPPER_SNAKE_CASE__`` tokens (which are valid JS
  identifiers, allowing raw templates to pass ``node --check`` directly!).
- Reusable partials can be composed via ``// @include "snippets/<file>.js"``
  at the start of a line (with cycle detection).
- ``render_js_template`` enforces strict placeholder hygiene: every supplied
  variable must exist in the template, and no unresolved ``__TOKEN__`` may
  remain after substitution.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import resources
import json
import re
from typing import Any

_TEMPLATE_PACKAGE = "pinsync_eda.js_templates"
_INCLUDE_RE = re.compile(r'^[ \t]*//[ \t]*@include[ \t]+"([^"]+)"[ \t]*$', re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"__([A-Z][A-Z0-9_]{2,})__")


def _resolve_resource(rel_path: str):
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Invalid JS template path: {rel_path!r}")
    node = resources.files(_TEMPLATE_PACKAGE)
    for part in parts:
        node = node.joinpath(part)
    return node


def list_js_templates() -> list[str]:
    """Return sorted relative POSIX paths of all bundled ``.js`` templates."""
    root = resources.files(_TEMPLATE_PACKAGE)
    found: list[str] = []

    def _walk(node, prefix: str) -> None:
        for child in node.iterdir():
            name = child.name
            if name.startswith("__") or name.endswith(".py") or name.endswith(".pyc"):
                continue
            rel = f"{prefix}/{name}" if prefix else name
            if child.is_dir():
                _walk(child, rel)
            elif name.endswith(".js"):
                found.append(rel)

    _walk(root, "")
    return sorted(found)


@lru_cache(maxsize=64)
def load_raw_js_template(rel_path: str) -> str:
    """Read a raw ``.js`` template file without resolving ``@include`` directives."""
    node = _resolve_resource(rel_path)
    if not node.is_file():
        raise FileNotFoundError(f"Bundled JS template not found: {rel_path!r}")
    return node.read_text(encoding="utf-8")


def load_js_template(rel_path: str, *, _stack: tuple[str, ...] = ()) -> str:
    """Load a ``.js`` template and recursively expand ``// @include "..."`` directives."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if norm in _stack:
        cycle = " -> ".join((*_stack, norm))
        raise ValueError(f"Cyclic JS template include detected: {cycle}")
    raw = load_raw_js_template(norm)

    def _replace_include(match: re.Match[str]) -> str:
        target = match.group(1).strip()
        included = load_js_template(target, _stack=(*_stack, norm))
        return f"// --- begin include: {target} ---\n{included.rstrip()}\n// --- end include: {target} ---"

    return _INCLUDE_RE.sub(_replace_include, raw)


def render_js_template(
    rel_path: str,
    *,
    json_vars: dict[str, Any] | None = None,
    text_vars: dict[str, str] | None = None,
    raw_vars: dict[str, str] | None = None,
    indent: int | None = 2,
) -> str:
    """Load and strictly render a bundled JLCEDA Pro JavaScript template.

    Parameters
    ----------
    rel_path:
        Relative POSIX path under ``pinsync_eda.js_templates`` (e.g. ``"apply_eco.js"``).
    json_vars:
        Mapping of ``TOKEN_NAME`` -> Python value serialized via ``json.dumps``.
        Substitutes ``__TOKEN_NAME__``.
    text_vars:
        Mapping of ``TOKEN_NAME`` -> single-line safe text (for header comments).
        Newlines are collapsed to spaces. Substitutes ``__TOKEN_NAME__``.
    raw_vars:
        Mapping of ``TOKEN_NAME`` -> pre-validated raw JS snippet.
        Substitutes ``__TOKEN_NAME__``.
    indent:
        JSON indentation for ``json_vars`` (default ``2``; pass ``None`` for compact).
    """
    rendered = load_js_template(rel_path)

    substitutions: dict[str, str] = {}
    for key, val in (json_vars or {}).items():
        token = f"__{key}__"
        if token in substitutions:
            raise ValueError(f"Duplicate placeholder key {key!r} in {rel_path!r}")
        substitutions[token] = json.dumps(val, ensure_ascii=False, indent=indent)

    for key, val in (text_vars or {}).items():
        token = f"__{key}__"
        if token in substitutions:
            raise ValueError(f"Duplicate placeholder key {key!r} in {rel_path!r}")
        safe = str(val).replace("\r", " ").replace("\n", " ").strip()
        substitutions[token] = safe

    for key, val in (raw_vars or {}).items():
        token = f"__{key}__"
        if token in substitutions:
            raise ValueError(f"Duplicate placeholder key {key!r} in {rel_path!r}")
        substitutions[token] = str(val)

    for token, replacement in substitutions.items():
        if token not in rendered:
            raise ValueError(f"Placeholder {token} not found in JS template {rel_path!r}")
        rendered = rendered.replace(token, replacement)

    leftover = sorted(set(_PLACEHOLDER_RE.findall(rendered)))
    if leftover:
        tokens = ", ".join(f"__{k}__" for k in leftover)
        raise ValueError(f"Unresolved placeholders remaining in {rel_path!r}: {tokens}")

    return rendered

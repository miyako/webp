#!/usr/bin/env python3
"""Icon pipeline: pick up the repository icon and embed it in the SVG version.

The source icon is ``assets/logo.png`` at the repository root (next to the
``4d/`` tree). Any time it is updated, ``stage`` regenerates the SVG version
``component/<repository>/Resources/logo.svg`` — an SVG 1.1 document with the
exact PNG bytes embedded as a base64 ``data:image/png`` URI, sized from the
PNG IHDR — so the packaged component always ships the current icon without a
manual copy step.

``verify`` is the strict, fail-closed counterpart used by packaging: the
staged SVG must exist, must embed byte-exactly the current ``assets/logo.png``
bytes, and its declared dimensions must match the embedded PNG. A stale or
tampered icon therefore fails the build instead of shipping silently.

Both operations are deterministic (no timestamps, stable formatting) because
``Resources/`` is hashed into the component compile-input digest: the icon
must be staged before compilation and must not change afterwards.
"""
import argparse
import base64
import binascii
import json
import re
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import PipelineError, read_json_file, regular, sha256

ROOT = Path(__file__).resolve().parents[1]
ICON_SOURCE = Path("assets") / "logo.png"
SVG_NAME = "logo.svg"
MAX_DIMENSION = 100000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DATA_URI = "data:image/png;base64,"
DATA_URI_PATTERN = re.compile(
    r'xlink:href="' + re.escape(DATA_URI) + r'([A-Za-z0-9+/]+={0,2})"')
SVG_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
    ' width="{width}" height="{height}" viewBox="0 0 {width} {height}">\n'
    '  <image width="{width}" height="{height}" xlink:href="{uri}"/>\n'
    '</svg>\n')


def icon_source(root):
    """The repository-root icon path (outside the 4d/ tree)."""
    return root.parent / ICON_SOURCE


def component(root):
    return root / "component" / read_json_file(root / "template.json")["repository"]


def png_dimensions(data, label="icon"):
    """Strict PNG signature + chunk-walk; returns (width, height) from IHDR."""
    if data[:8] != PNG_SIGNATURE:
        raise PipelineError(label + " must be a PNG image")
    position, width, height, seen_ihdr = 8, None, None, False
    while position < len(data):
        if position + 8 > len(data):
            raise PipelineError(label + " PNG has a truncated chunk header")
        length, = struct.unpack_from(">I", data, position)
        kind = data[position + 4:position + 8]
        end = position + 12 + length
        if len(kind) != 4 or not kind.isascii() or not kind.isalpha() or end > len(data):
            raise PipelineError(label + " PNG has an invalid chunk")
        if (zlib.crc32(data[position + 4:position + 8 + length])
                != struct.unpack_from(">I", data, position + 8 + length)[0]):
            raise PipelineError(label + " PNG chunk CRC mismatch: " + kind.decode("ascii", "replace"))
        if kind == b"IHDR":
            if seen_ihdr or length != 13:
                raise PipelineError(label + " PNG must start with a single 13-byte IHDR")
            width, height = struct.unpack_from(">II", data, position + 8)
            seen_ihdr = True
        position = end
    if not seen_ihdr:
        raise PipelineError(label + " PNG has no IHDR chunk")
    if not (1 <= width <= MAX_DIMENSION and 1 <= height <= MAX_DIMENSION):
        raise PipelineError(label + " PNG dimensions are out of range: "
                            + f"{width}x{height}")
    return width, height


def svg_document(data, width, height):
    payload = base64.b64encode(data).decode("ascii")
    return SVG_TEMPLATE.format(width=width, height=height, uri=DATA_URI + payload)


def stage(root):
    """Regenerate Resources/logo.svg from the current assets/logo.png."""
    root = Path(root).resolve()
    icon = regular(icon_source(root))
    data = icon.read_bytes()
    width, height = png_dimensions(data)
    destination = component(root) / "Resources" / SVG_NAME
    no_parent_symlinks(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(svg_document(data, width, height).encode("ascii"))
    return {"icon": ICON_SOURCE.as_posix(), "svg": destination.relative_to(root.parent).as_posix(),
            "width": width, "height": height, "sha256": sha256(icon), "bytes": len(data)}


def verify(root):
    """Fail closed unless the staged SVG embeds the exact current icon bytes."""
    root = Path(root).resolve()
    icon = regular(icon_source(root))
    data = icon.read_bytes()
    width, height = png_dimensions(data)
    svg = regular(component(root) / "Resources" / SVG_NAME).read_text(encoding="ascii")
    match = DATA_URI_PATTERN.search(svg)
    if not match:
        raise PipelineError(f"staged {SVG_NAME} does not embed a base64 PNG data URI")
    try:
        embedded = base64.b64decode(match.group(1), validate=True)
    except (ValueError, binascii.Error) as error:
        raise PipelineError(f"staged {SVG_NAME} data URI is not valid base64: " + str(error)) from None
    if embedded != data:
        raise PipelineError(f"staged {SVG_NAME} does not embed the current "
                            + ICON_SOURCE.as_posix() + "; restage the icon")
    declared = re.search(r'<svg[^>]*\bwidth="(\d+)"[^>]*\bheight="(\d+)"', svg)
    if not declared or (int(declared.group(1)), int(declared.group(2))) != (width, height):
        raise PipelineError(f"staged {SVG_NAME} dimensions do not match the embedded PNG")
    return {"icon": ICON_SOURCE.as_posix(), "sha256": sha256(icon),
            "width": width, "height": height, "bytes": len(data)}


def no_parent_symlinks(destination):
    if any(parent.is_symlink() for parent in [destination, *destination.parents]):
        raise PipelineError("icon destination must not traverse symlinks: " + str(destination))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("stage", "verify"))
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        print(json.dumps(stage(args.root) if args.mode == "stage" else verify(args.root), indent=2))
    except PipelineError as error:
        print("icon pipeline failed: " + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python
"""Nuke headless Step1 post-render (TIFF/EXR, 16/32-bit).

Usage (called via `NukeXX.X -t`):
  nuke_convert.py [--format tiff|exr] [--bit-depth 16|32] <input> <output>
"""

import os
import sys
from pathlib import Path

try:
    import nuke
except Exception as e:
    raise SystemExit(f"This script must be run inside Nuke (-t). Import error: {e}")


def _is_sequence(path: Path) -> bool:
    name = path.name
    return ("%" in name) or ("#" in name)


def _normalize_label(value):
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _configure_ocio_root():
    default_ocioz_path = (
        Path(__file__).resolve().parent
        / "data"
        / "ocio"
        / "fn-nuke_kassen-config-v1.0.0_aces-v1.3_ocio-v2.1.ocioz"
    )
    ocioz_path = Path(os.environ.get("K_HDRI_OCIO_CONFIG") or default_ocioz_path)
    if not ocioz_path.is_file():
        return None
    root = nuke.root()
    try:
        root["colorManagement"].setValue("OCIO")
        root["OCIO_config"].setValue("custom")
        root["customOCIOConfigPath"].setValue(str(ocioz_path))
        return ocioz_path
    except Exception:
        return None


def _colorspace_values(node):
    if not node or not node.knob("colorspace"):
        return []
    try:
        values = list(node["colorspace"].values() or [])
    except Exception:
        return []
    return [str(v) for v in values if str(v)]


def _find_raw_colorspace(values):
    if not values:
        return None

    normalized_map = {_normalize_label(v): v for v in values}
    for key in ("utilityraw", "raw"):
        if key in normalized_map:
            return normalized_map[key]

    for v in values:
        norm = _normalize_label(v)
        if norm.endswith("raw") or norm == "raw":
            return v
    return None


def _safe_get_colorspace(node):
    if not node or not node.knob("colorspace"):
        return None
    try:
        value = node["colorspace"].value()
    except Exception:
        return None
    return str(value) if value is not None else None


def _safe_set_colorspace(node, value):
    if not node or not node.knob("colorspace") or not value:
        return False
    try:
        values = list(node["colorspace"].values() or [])
    except Exception:
        values = []
    if values and value not in values:
        return False
    try:
        node["colorspace"].setValue(value)
        return True
    except Exception:
        return False


def _parse_args(argv):
    output_format = "tiff"
    bit_depth = "32"
    idx = 1

    while idx < len(argv):
        token = str(argv[idx]).strip().lower()
        if token == "--format":
            if idx + 1 >= len(argv):
                raise SystemExit("Missing value for --format (expected tiff|exr)")
            value = str(argv[idx + 1]).strip().lower()
            if value not in ("tiff", "exr"):
                raise SystemExit(f"Unsupported --format value: {value} (use tiff|exr)")
            output_format = value
            idx += 2
            continue
        if token == "--bit-depth":
            if idx + 1 >= len(argv):
                raise SystemExit("Missing value for --bit-depth (expected 16|32)")
            value = str(argv[idx + 1]).strip()
            if value not in ("16", "32"):
                raise SystemExit(f"Unsupported --bit-depth value: {value} (use 16|32)")
            bit_depth = value
            idx += 2
            continue
        break

    payload = argv[idx:]
    if len(payload) != 2:
        raise SystemExit(
            "Usage: nuke_convert.py [--format tiff|exr] [--bit-depth 16|32] <input> <output>"
        )
    return output_format, bit_depth, Path(payload[0]), Path(payload[1])


def main(argv):
    output_format, bit_depth, in_path, out_path = _parse_args(argv)
    if not in_path.is_file():
        raise SystemExit(f"Input not found: {in_path}")

    _configure_ocio_root()

    read = nuke.nodes.Read(file=str(in_path))
    write = nuke.nodes.Write(file=str(out_path))

    read_values = _colorspace_values(read)
    write_values = _colorspace_values(write)
    raw_read = _find_raw_colorspace(read_values)
    raw_write = _find_raw_colorspace(write_values)

    if raw_read and raw_write:
        _safe_set_colorspace(read, raw_read)
        _safe_set_colorspace(write, raw_write)
        print(f"[step1_nuke] raw colorspace resolved: read='{raw_read}', write='{raw_write}'")
    else:
        # Fallback: keep the same colorspace label from Read -> Write.
        read_colorspace = _safe_get_colorspace(read)
        _safe_set_colorspace(write, read_colorspace)
        print(f"[step1_nuke] raw colorspace not found; fallback passthrough read/write='{read_colorspace}'")

    write["file_type"].setValue("exr" if output_format == "exr" else "tiff")
    if write.knob("datatype"):
        if output_format == "exr":
            write["datatype"].setValue("16 bit half" if bit_depth == "16" else "32 bit float")
        else:
            write["datatype"].setValue("16 bit" if bit_depth == "16" else "32 bit float")
    if write.knob("compression"):
        if output_format == "exr":
            write["compression"].setValue("Zip (1 scanline)")
        else:
            write["compression"].setValue("none")
    if write.knob("metadata"):
        try:
            write["metadata"].setValue("all metadata")
        except Exception:
            pass

    write.setInput(0, read)

    if _is_sequence(in_path):
        first = int(read["first"].value()) if read.knob("first") else int(nuke.root().firstFrame())
        last = int(read["last"].value()) if read.knob("last") else int(nuke.root().lastFrame())
        nuke.execute(write, first, last)
    else:
        nuke.execute(write, 1, 1)

    try:
        nuke.delete(write)
        nuke.delete(read)
    except Exception:
        pass


if __name__ == "__main__":
    main(sys.argv)

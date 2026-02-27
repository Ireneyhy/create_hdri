#!/usr/bin/env python
"""Nuke headless OCIO conversion for CHJ2 ingestion.

Usage (called via `NukeXX.X -t`):
  nuke_apply_idt.py <config.ocioz> <working_space> <ocio_out> <input1> <ocio_in1> <output1> [<input2> <ocio_in2> <output2> ...]

Where <output> can be .exr or .tif/.tiff. The file extension determines the writer.

- Sets Nuke Root to OCIO custom config.
- Reads input with explicit colorspace.
- Converts to output colorspace (default ACES2065-1 / AP0) and writes EXR.

Notes:
- This script is designed for determinism and simple automation.
- It does not apply any show LMT / RGC; those should be separate policy decisions.
"""

import sys
from pathlib import Path

try:
    import nuke
except Exception as e:
    raise SystemExit(f"This script must be run inside Nuke (-t). Import error: {e}")


def main(argv):
    if len(argv) < 7 or ((len(argv) - 4) % 3) != 0:
        raise SystemExit(
            "Usage: nuke_apply_idt.py <config.ocioz> <working_space> <ocio_out> "
            "<input1> <ocio_in1> <output1> [<input2> <ocio_in2> <output2> ...]"
        )

    ocioz_path = Path(argv[1])
    working = argv[2]
    ocio_out = argv[3]
    triplets = argv[4:]

    if not ocioz_path.exists():
        raise SystemExit(f"OCIOZ not found: {ocioz_path}")
    if not ocioz_path.exists():
        raise SystemExit(f"OCIOZ not found: {ocioz_path}")

    # Root OCIO configuration
    r = nuke.root()
    r["colorManagement"].setValue("OCIO")
    r["OCIO_config"].setValue("custom")
    r["customOCIOConfigPath"].setValue(str(ocioz_path))

    # Working space / viewer defaults
    # Note: knobs are present in Nuke OCIO mode; values must exist in config.
    try:
        r["workingSpaceLUT"].setValue(working)
        r["floatLut"].setValue(working)
    except Exception:
        pass

    if len(triplets) % 3 != 0:
        raise SystemExit("Input arguments must be in <input> <ocio_in> <output> triplets.")

    def _is_sequence(path: Path) -> bool:
        name = path.name
        return ("%" in name) or ("#" in name)

    for i in range(0, len(triplets), 3):
        in_path = Path(triplets[i])
        ocio_in = triplets[i + 1]
        out_path = Path(triplets[i + 2])

        if not in_path.exists():
            raise SystemExit(f"Input not found: {in_path}")

        read = nuke.nodes.Read(file=str(in_path))
        if read.knob("colorspace"):
            read["colorspace"].setValue(ocio_in)

        write = nuke.nodes.Write(file=str(out_path))
        if write.knob("colorspace"):
            try:
                write["colorspace"].setValue(ocio_out)
            except Exception:
                pass

        ext = out_path.suffix.lower()
        if ext == ".exr":
            write["file_type"].setValue("exr")
            for k, v in (
                ("datatype", "16 bit half"),
                ("compression", "Zip (1 scanline)"),
                ("metadata", "all metadata"),  # Preserve all metadata from input
            ):
                if write.knob(k):
                    try:
                        write[k].setValue(v)
                    except Exception:
                        pass
        elif ext in (".tif", ".tiff"):
            write["file_type"].setValue("tiff")
            for k, v in (
                ("datatype", "16 bit"),
                ("compression", "none"),
            ):
                if write.knob(k):
                    try:
                        write[k].setValue(v)
                    except Exception:
                        pass
        else:
            raise SystemExit(f"Unsupported output extension: {ext} (use .exr or .tif/.tiff)")

        # Read node performs the IDT into the working space.
        # Write node outputs the working space (ACEScg) without extra conversion.
        write.setInput(0, read)

        if _is_sequence(in_path):
            first = int(read["first"].value()) if read.knob("first") else int(nuke.root().firstFrame())
            last = int(read["last"].value()) if read.knob("last") else int(nuke.root().lastFrame())
            nuke.execute(write, first, last)
        else:
            nuke.execute(write, 1, 1)

        # Cleanup nodes to avoid accumulating in long batches
        try:
            nuke.delete(write)
            nuke.delete(read)
        except Exception:
            pass


if __name__ == "__main__":
    main(sys.argv)

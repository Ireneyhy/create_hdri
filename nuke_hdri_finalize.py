#!/usr/bin/env python3
import math
import os
import sys
from pathlib import Path

import nuke


FINAL_COLORSPACE = (
    os.environ.get("K_HDRI_FINAL_OCIO_SPACE")
    or os.environ.get("K_HDRI_OCIO_OUT_SPACE")
    or "ACEScg"
).strip()


def _set_knob(node_name, knob_name, value):
    node = nuke.toNode(node_name)
    if not node:
        raise RuntimeError(f"Node not found: {node_name}")
    knob = node.knob(knob_name)
    if not knob:
        raise RuntimeError(f"Knob not found: {node_name}.{knob_name}")
    knob.setValue(value)
    return node


def _configure_ocio_from_env():
    ocio_path = str(os.environ.get("OCIO") or "").strip()
    if not ocio_path:
        raise RuntimeError("OCIO env var is not set. Final comp requires the launcher-provided OCIO config.")

    path = Path(ocio_path)
    if not path.is_file():
        raise RuntimeError(f"OCIO env var points to missing config: {path}")

    print(f"[INFO] Using OCIO config from environment: {path}")
    return path


def _colorspace_candidates(colorspace):
    colorspace = str(colorspace or "").strip()
    candidates = []
    preferred = ("scene_linear", "ACEScg") if colorspace == "ACEScg" else (colorspace, "scene_linear", "ACEScg")
    for value in (*preferred, "ACES - ACEScg", "lin_ap1"):
        if value and value not in candidates:
            candidates.append(value)
    return candidates


def _option_token(value):
    return str(value or "").split("\t", 1)[0].strip()


def _set_colorspace_knob(node, knob_name, candidates):
    knob = node.knob(knob_name)
    if not knob:
        return None

    try:
        values = [str(v) for v in (knob.values() or [])]
    except Exception:
        values = []

    for candidate in candidates:
        if values and candidate not in values and candidate not in {_option_token(v) for v in values}:
            continue
        try:
            knob.setValue(candidate)
            return candidate
        except Exception:
            continue
    return None


def _describe_colorspace_knobs(node):
    details = []
    for knob_name in ("colorspace", "ocioColorspace", "in_colorspace", "out_colorspace"):
        knob = node.knob(knob_name)
        if not knob:
            continue
        try:
            value = knob.value()
        except Exception:
            value = "<unreadable>"
        try:
            values = [str(v) for v in (knob.values() or [])]
        except Exception:
            values = []
        if values:
            details.append(f"{knob_name}={value!r} options={values[:8]!r}")
        else:
            details.append(f"{knob_name}={value!r}")
    return "; ".join(details) if details else "no known colorspace knobs"


def _set_node_colorspace(node, colorspace=FINAL_COLORSPACE, required=False):
    """Pin OCIO read/write colorspace to ACEScg instead of template file-rule defaults."""
    candidates = _colorspace_candidates(colorspace)
    applied = []
    for knob_name in ("colorspace", "ocioColorspace", "in_colorspace", "out_colorspace"):
        chosen = _set_colorspace_knob(node, knob_name, candidates)
        if chosen:
            applied.append((knob_name, chosen))

    if not applied and required:
        raise RuntimeError(
            f"Could not set colorspace on {node.name()} to any of: {', '.join(candidates)}"
        )
    if applied:
        detail = ", ".join(f"{name}={value}" for name, value in applied)
        print(f"[INFO] {node.name()} colorspace pinned: {detail}")
    else:
        print(
            f"[WARNING] {node.name()} colorspace not explicitly pinned; "
            f"requested={colorspace!r}; {_describe_colorspace_knobs(node)}"
        )
    return bool(applied)


def _set_xy_knob(node_name, knob_name, x, y):
    node = nuke.toNode(node_name)
    if not node:
        raise RuntimeError(f"Node not found: {node_name}")
    knob = node.knob(knob_name)
    if not knob:
        raise RuntimeError(f"Knob not found: {node_name}.{knob_name}")
    knob.setValue(float(x), 0)
    knob.setValue(float(y), 1)
    return node


def _luminance(node, x, y):
    r = float(node.sample("red", x, y))
    g = float(node.sample("green", x, y))
    b = float(node.sample("blue", x, y))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _find_brightest_point(node, coarse_cols=96, coarse_rows=48, refine_radius=96, refine_step=8):
    width = int(node.width())
    height = int(node.height())
    if width <= 0 or height <= 0:
        raise RuntimeError("Invalid input format on sun EXR")

    best_x = width / 2.0
    best_y = height / 2.0
    best_v = -1.0

    for row in range(coarse_rows):
        y = min(height - 1, (row + 0.5) * height / coarse_rows)
        for col in range(coarse_cols):
            x = min(width - 1, (col + 0.5) * width / coarse_cols)
            v = _luminance(node, x, y)
            if v > best_v:
                best_v = v
                best_x = x
                best_y = y

    x0 = max(0, int(best_x) - refine_radius)
    x1 = min(width - 1, int(best_x) + refine_radius)
    y0 = max(0, int(best_y) - refine_radius)
    y1 = min(height - 1, int(best_y) + refine_radius)

    best_v2 = best_v
    for y in range(y0, y1 + 1, max(1, refine_step)):
        for x in range(x0, x1 + 1, max(1, refine_step)):
            v = _luminance(node, x, y)
            if v > best_v2:
                best_v2 = v
                best_x = x
                best_y = y

    print(f"[INFO] Brightest point detected at ({best_x:.2f}, {best_y:.2f}) luminance={best_v2:.6f}")
    return best_x, best_y


def _derive_output_dir(normal_exr):
    normal_path = Path(normal_exr)
    base_dir = normal_path.parent
    if base_dir.name == "step3_ptgui":
        return base_dir.parent / "step4_nuke_finalize"
    return base_dir / "step4_nuke_finalize"


def _write_path(output_dir, stem):
    return (output_dir / f"{stem}.exr").as_posix()


def _configure_write_nodes(output_dir, stem_prefix):
    output_dir.mkdir(parents=True, exist_ok=True)
    main_write = nuke.toNode("Write1")
    if not main_write:
        raise RuntimeError("Template missing Write1")
    _set_node_colorspace(main_write)
    main_write["file"].setValue(_write_path(output_dir, f"{stem_prefix}_master"))

    crop = nuke.toNode("Crop1")
    if not crop:
        raise RuntimeError("Template missing Crop1")

    full_w = int(crop["box"].value(2))
    full_h = int(crop["box"].value(3))
    if full_w <= 0 or full_h <= 0:
        full_w = int(nuke.toNode("Read2").width())
        full_h = int(nuke.toNode("Read2").height())

    targets = [(4096, 2048, "4k"), (2048, 1024, "2k"), (1024, 512, "1k")]
    writes = [main_write.name()]
    previous = crop
    xpos = int(crop.xpos()) + 220
    ypos = int(crop.ypos()) + 120

    for width, height, label in targets:
        reformat = nuke.nodes.Reformat(name=f"Reformat_{label}")
        reformat.setInput(0, previous)
        reformat["type"].setValue("to box")
        reformat["box_fixed"].setValue(True)
        reformat["resize"].setValue("width")
        reformat["pbb"].setValue(False)
        reformat["box_width"].setValue(width)
        reformat["box_height"].setValue(height)
        reformat.setXYpos(xpos, ypos)

        write = nuke.nodes.Write(name=f"Write_{label}")
        write.setInput(0, reformat)
        write["file_type"].setValue("exr")
        write["datatype"].setValue("32 bit float")
        write["compression"].setValue("Zip (1 scanline)")
        write["create_directories"].setValue(True)
        write["file"].setValue(_write_path(output_dir, f"{stem_prefix}_{label}"))
        _set_node_colorspace(write)
        write.setXYpos(xpos, ypos + 70)
        writes.append(write.name())
        xpos += 220

    return writes


def main():
    if len(sys.argv) < 5:
        print(
            "Usage: Nuke -t nuke_hdri_finalize.py <template_nk> <normal_exr> <sun_exr> <output_dir> [output_stem]"
        )
        sys.exit(1)

    template_nk = sys.argv[1]
    normal_exr = sys.argv[2]
    sun_exr = sys.argv[3]
    output_dir = Path(sys.argv[4])
    output_stem = (
        os.environ.get("K_HDRI_FINAL_OUTPUT_STEM")
        or (sys.argv[5] if len(sys.argv) >= 6 else None)
        or "hdr_sun_merge"
    )

    nuke.scriptOpen(template_nk)
    _configure_ocio_from_env()
    print(f"[INFO] Opened template: {template_nk}")
    print(f"[INFO] Output stem: {output_stem}")

    read_normal = _set_knob("Read2", "file", Path(normal_exr).as_posix())
    read_sun = _set_knob("Read3", "file", Path(sun_exr).as_posix())
    _set_node_colorspace(read_normal)
    _set_node_colorspace(read_sun)
    print(f"[INFO] Final HDRI OCIO colorspace: {FINAL_COLORSPACE}")

    width = int(read_normal.width())
    height = int(read_normal.height())
    if width <= 0 or height <= 0:
        raise RuntimeError("Normal EXR format could not be resolved")

    _set_knob("Crop1", "box", [0.0, 0.0, float(width), float(height)])

    sun_x, sun_y = _find_brightest_point(read_sun)
    _set_xy_knob("Transform1", "translate", sun_x, sun_y)

    write_nodes = _configure_write_nodes(output_dir, output_stem)

    autosave = output_dir / f"{output_stem}_sun_cmp.nk"
    nuke.scriptSaveAs(autosave.as_posix(), overwrite=1)
    print(f"[INFO] Saved shot script: {autosave}")

    for node_name in write_nodes:
        print(f"[INFO] Rendering {node_name}")
        nuke.execute(node_name, int(nuke.root()["first_frame"].value()), int(nuke.root()["first_frame"].value()))

    print("[INFO] Final HDRI composite complete")


if __name__ == "__main__":
    main()

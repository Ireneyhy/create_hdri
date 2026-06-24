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


def _luminance(node, x, y):
    r = float(node.sample("red", x, y))
    g = float(node.sample("green", x, y))
    b = float(node.sample("blue", x, y))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


# ACEScg (AP1) luminance weights. The HDRI data is ACEScg, so Rec.709 weights would be wrong
# for the sun's "輝度" -- use the CIE Y of the AP1 primaries.
_AP1_LUMA = (0.2722287168, 0.6740817658, 0.0536895174)

# Synthetic sun disc angular diameter (the real sun is ~0.53deg).
_SUN_DISC_DEG = 0.53


def _luminance_ap1(node, x, y):
    r = float(node.sample("red", x, y))
    g = float(node.sample("green", x, y))
    b = float(node.sample("blue", x, y))
    return _AP1_LUMA[0] * r + _AP1_LUMA[1] * g + _AP1_LUMA[2] * b


def _sample_sun_intensity(node, x, y, radius=2):
    """Neutral scalar (ACEScg/AP1 luminance Y) for the synthetic sun, robust to a hot/dead
    pixel via the median of a small window. Taking the single Y value and painting it into
    R=G=B is what discards the ND filter's colour cast."""
    vals = sorted(
        _luminance_ap1(node, x + dx, y + dy)
        for dy in range(-radius, radius + 1)
        for dx in range(-radius, radius + 1)
    )
    return vals[len(vals) // 2]


def _brightest_pixel_fullscan(node, width, height, coarse_w=256, coarse_h=128, win=24):
    """Brightest pixel (x, y, Lmax) in Nuke bottom-up coords -- dependency-free, headless-safe.

    A full per-pixel scan would be millions of node.sample() calls, so we area-downsample to
    coarse_w x coarse_h and scan EVERY coarse pixel: the downsample preserves a small bright
    sun disc as the brightest bin (the reliability OIIO's full argmax gave, which a sparse
    grid sampler would step over), then refine at full res in a +/-win window around the
    coarse hit. `win` is widened to span a full coarse bin so the peak can never fall outside
    the refine window on a large panorama. CurveTool's native 'Max Luma Pixel' is avoided --
    its validate-time knob writeback is unsupported under Nuke -t and silently returns zeros."""
    rf = nuke.nodes.Reformat(inputs=[node])
    rf["type"].setValue("to box")
    rf["box_width"].setValue(coarse_w)
    rf["box_height"].setValue(coarse_h)
    rf["box_fixed"].setValue(True)
    try:
        best_v, bcx, bcy = -1.0, 0, 0
        for y in range(coarse_h):
            for x in range(coarse_w):
                v = _luminance(rf, x, y)
                if v > best_v:
                    best_v, bcx, bcy = v, x, y
    finally:
        nuke.delete(rf)

    win = max(win, int(width / coarse_w) + 2, int(height / coarse_h) + 2)
    tx = int(bcx * width / coarse_w)
    ty = int(bcy * height / coarse_h)
    best_v2, bx, by = -1.0, tx, ty
    for y in range(max(0, ty - win), min(height, ty + win)):
        for x in range(max(0, tx - win), min(width, tx + win)):
            v = _luminance(node, x, y)
            if v > best_v2:
                best_v2, bx, by = v, x, y
    return bx, by, best_v2


def _sun_centroid(node, width, height):
    """Centre of the panorama's sun for disc placement. The sun is clipped and bloomed -- a
    flat-topped plateau -- so the single brightest pixel is ambiguous and tends to land on a
    plateau edge (visibly off-centre once exposure is lowered to where the blob is resolvable).
    Seed with the peak, then take the luminance-weighted centroid of the bright region (>= half
    the peak) in a local window, which for a roughly symmetric blob equals the true centre."""
    px, py, peak = _brightest_pixel_fullscan(node, width, height)
    if peak <= 0.0:
        return float(px), float(py), peak
    thresh = peak * 0.5
    win = max(20, int(width * 0.008))
    sx = sy = sw = 0.0
    for y in range(max(0, py - win), min(height, py + win)):
        for x in range(max(0, px - win), min(width, px + win)):
            v = _luminance(node, x, y)
            if v >= thresh:
                sx += x * v
                sy += y * v
                sw += v
    if sw <= 0.0:
        return float(px), float(py), peak
    return sx / sw, sy / sw, peak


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

    # --- Synthetic neutral sun -------------------------------------------------------------
    # The sun bracket is shot through an ND filter that tints it. The old method reprojected
    # those graded pixels onto the panorama, which (a) carried the ND colour cast into the
    # HDRI and (b) left a ~1deg position error because the sun and normal stitches are solved
    # into different orientations. Instead we take only a SCALAR luminance from the graded sun
    # bracket and paint a neutral disc directly on the normal panorama's sun: exact position
    # (no alignment solve), no colour cast (single channel -> R=G=B). The sun bracket's
    # orientation is irrelevant because a scalar carries no position.

    # Sun POSITION: centroid of the normal panorama's sun (this is where the plate's sun is).
    # Centroid, not brightest pixel: the clipped sun is a flat plateau whose brightest pixel
    # lands on an edge -> disc visibly off-centre when exposure is lowered.
    nx, ny, _nlum = _sun_centroid(read_normal, width, height)
    print(f"[INFO] Normal-pano sun centroid at ({nx:.1f},{ny:.1f}) of {width}x{height}")

    # Sun INTENSITY: scalar from the graded sun bracket at ITS sun (orientation-independent).
    # Y = ACEScg/AP1 luminance (sampled in _sample_sun_intensity); single channel -> R=G=B.
    grade = nuke.toNode("Grade1")
    if not grade:
        grade = nuke.nodes.Grade(inputs=[read_sun])
        grade["blackpoint"].setValue(0.1)
        grade["multiply"].setValue(100000)
        print("[WARNING] Template missing Grade1; created default Grade (blackpoint 0.1, x100000)")
    sun_w = int(read_sun.width())
    sun_h = int(read_sun.height())
    sx, sy, _slum = _brightest_pixel_fullscan(grade, sun_w, sun_h)
    sun_value = _sample_sun_intensity(grade, sx, sy)
    print(f"[INFO] Sun-bracket sun at ({sx},{sy}); neutral disc value[Y]={sun_value:.3f}")

    # Build the neutral disc on a pano-sized black canvas and max it over the normal pano.
    # Radius from the sun's angular size (~0.53deg). Radial softness is a pixel falloff that
    # eats a small disc's centre, so keep it 0 and rely on Radial's own edge anti-aliasing;
    # the disc value is set directly (R=G=B=Y).
    radius_px = max(2.0, width * (_SUN_DISC_DEG / 2.0) / 360.0)
    fmt_name = f"hdri_pano_{width}x{height}"
    try:
        nuke.addFormat(f"{width} {height} 1 {fmt_name}")
    except Exception:
        pass
    black = nuke.nodes.Constant()
    black["color"].setValue([0.0, 0.0, 0.0, 0.0])
    black["format"].setValue(fmt_name)
    disc = nuke.nodes.Radial(inputs=[black])
    disc["area"].setValue([nx - radius_px, ny - radius_px, nx + radius_px, ny + radius_px])
    disc["softness"].setValue(0.0)
    disc["color"].setValue([sun_value, sun_value, sun_value, 1.0])
    print(f"[INFO] Synthetic sun disc: centre=({nx},{ny}) radius={radius_px:.1f}px "
          f"(={_SUN_DISC_DEG:.3f}deg)")

    merge = nuke.toNode("Merge2")
    if not merge:
        raise RuntimeError("Template missing Merge2")
    merge.setInput(0, read_normal)
    merge.setInput(1, disc)
    merge["operation"].setValue("max")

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

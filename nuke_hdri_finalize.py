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


def _pixel_to_pan_tilt(x, y, width, height):
    """Equirectangular pixel -> (pan, tilt) degrees. Pan: -180..180 across width, tilt: 90..-90 across height."""
    lon = (float(x) / float(width)) * 360.0 - 180.0
    lat = 90.0 - (float(y) / float(height)) * 180.0
    return lon, lat


def _brightest_pixel_fullscan(node, width, height, coarse_w=128, coarse_h=64, win=24):
    """Brightest pixel (x, y, Lmax) in Nuke bottom-up coords -- dependency-free, headless-safe.

    A full per-pixel scan would be millions of node.sample() calls, so we area-downsample to
    coarse_w x coarse_h and scan EVERY coarse pixel: the downsample preserves a small bright
    sun disc as the brightest bin (the reliability OIIO's full argmax gave, which a sparse
    grid sampler would step over), then refine at full res in a +/-win window around the
    coarse hit. CurveTool's native 'Max Luma Pixel' is deliberately avoided -- its
    validate-time knob writeback is unsupported under Nuke -t and silently returns zeros."""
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

    tx = int(bcx * width / coarse_w)
    ty = int(bcy * height / coarse_h)
    best_v2, bx, by = -1.0, tx, ty
    for y in range(max(0, ty - win), min(height, ty + win)):
        for x in range(max(0, tx - win), min(width, tx + win)):
            v = _luminance(node, x, y)
            if v > best_v2:
                best_v2, bx, by = v, x, y
    return bx, by, best_v2


def _nuke_sun_lonlat(node, width, height):
    """Brightest-pixel (lon, lat, Lmax) of an equirect tap, in the top-down lon/lat frame the
    solver works in. node.sample is Nuke bottom-up, so lat = y/h*180 - 90."""
    bx, by, lmax = _brightest_pixel_fullscan(node, width, height)
    lon = (bx / float(width)) * 360.0 - 180.0
    lat = (by / float(height)) * 180.0 - 90.0
    return lon, lat, lmax


def _wrap_deg(a):
    while a > 180.0:
        a -= 360.0
    while a < -180.0:
        a += 360.0
    return a


def _align_sun_via_spherical(sph, measure, target_lon, target_lat,
                             start_pan, start_tilt, tol=0.4, max_it=10, probe=4.0):
    """Closed-loop solve for SphericalTransform1.panTiltRollOutput so the reprojected sun
    lands on the normal panorama's sun. The sun and normal brackets are stitched
    independently (their yaw origins can differ by up to ~180 deg), so the naive Euler delta
    is only a first-order guess; we estimate the local Jacobian d(sun)/d(ptr) with two probe
    renders and Newton-step to the target. `measure(pan, tilt)` sets panTiltRollOutput and
    returns the reprojected sun's (lon, lat) in degrees. Returns (pan, tilt, residual_deg)."""

    l0 = measure(start_pan, start_tilt)
    lp = measure(start_pan + probe, start_tilt)
    lt = measure(start_pan, start_tilt + probe)
    j11 = _wrap_deg(lp[0] - l0[0]) / probe
    j21 = (lp[1] - l0[1]) / probe
    j12 = _wrap_deg(lt[0] - l0[0]) / probe
    j22 = (lt[1] - l0[1]) / probe
    det = j11 * j22 - j12 * j21
    print(f"[INFO] Sun-align Jacobian det={det:.4f} [[{j11:.3f} {j12:.3f}][{j21:.3f} {j22:.3f}]]")
    p, t = start_pan, start_tilt
    if abs(det) < 1e-4:
        sph["panTiltRollOutput"].setValue([p, t, 0.0])
        print("[WARNING] Sun-align Jacobian near-singular; using first-order estimate")
        return p, t, None

    best = None
    for it in range(max_it):
        clon, clat = measure(p, t)
        elon = _wrap_deg(target_lon - clon)
        elat = target_lat - clat
        emag = max(abs(elon), abs(elat))
        if best is None or emag < best[0]:
            best = (emag, p, t)
        if abs(elon) < tol and abs(elat) < tol:
            print(f"[INFO] Sun-align converged in {it + 1} step(s); residual=({elon:.2f},{elat:.2f}) deg")
            return p, t, emag
        dp = max(-40.0, min(40.0, (j22 * elon - j12 * elat) / det))
        dt = max(-40.0, min(40.0, (-j21 * elon + j11 * elat) / det))
        p += dp
        t += dt

    sph["panTiltRollOutput"].setValue([best[1], best[2], 0.0])
    print(f"[WARNING] Sun-align did not reach {tol} deg in {max_it} iters; using best residual={best[0]:.2f} deg")
    return best[1], best[2], best[0]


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

    # Transform1 = mask (radial) placement: drop the radial disc on the sun in the *sun*
    # bracket. A Nuke Transform pivots scale around 'center', so a disc authored at the
    # format centre lands at (translate + center). Offset translate by the centre so the
    # disc sits ON the sun, otherwise the stencil masks the sun out and the merge is black.
    sun_w = int(read_sun.width())
    sun_h = int(read_sun.height())
    sun_x, sun_y = _find_brightest_point(read_sun)
    t1 = nuke.toNode("Transform1")
    cx = t1["center"].value(0) if t1 and t1.knob("center") else 0.0
    cy = t1["center"].value(1) if t1 and t1.knob("center") else 0.0
    _set_xy_knob("Transform1", "translate", sun_x - cx, sun_y - cy)
    print(f"[INFO] Sun radial (mask) on sun at ({sun_x:.1f},{sun_y:.1f}); "
          f"Transform1.translate=({sun_x - cx:.1f},{sun_y - cy:.1f}) center=({cx:.1f},{cy:.1f})")

    sph = nuke.toNode("SphericalTransform1")
    if sph and sph.knob("panTiltRollOutput"):
        # Locate the sun with a dependency-free full-scan brightest-pixel finder (area
        # downsample + full-res refine: finds the tiny reprojected disc reliably, no external
        # lib, no temp-EXR round-trip). The SUN BRANCH (SphericalTransform1 output, before
        # Merge2) holds only the reprojected graded sun, so the loop can never lock onto the
        # normal bracket's own clipped sun. node.sample is Nuke bottom-up; _nuke_sun_lonlat
        # flips to the top-down lon/lat frame so the solver works in one consistent frame.
        # Sampling the tap re-pulls the reprojection through SphericalTransform1, so each
        # measure() reflects the current panTiltRollOutput without an explicit render.
        tap_w, tap_h = 2048, 1024

        def _mk_tap(src_node):
            rf = nuke.nodes.Reformat(inputs=[src_node])
            rf["type"].setValue("to box")
            rf["box_width"].setValue(tap_w)
            rf["box_height"].setValue(tap_h)
            rf["box_fixed"].setValue(True)
            return rf

        # The sun branch (sph) keeps the *sun* bracket's format (e.g. 17004x8502), but the
        # final merge is reformatted to Crop1's box (the normal bracket's size). Scaling those
        # different widths to a 2:1 box shifts longitude by ~the width ratio, so crop the sun
        # branch to Crop1's geometry first or the solve lands the sun a few degrees off.
        sun_crop = nuke.nodes.Crop(inputs=[sph])
        sun_crop["box"].setValue([0.0, 0.0, float(width), float(height)])
        sun_crop["crop"].setValue(False)
        norm_rf = _mk_tap(read_normal)
        sun_rf = _mk_tap(sun_crop)

        # Target: the normal panorama's sun, measured the same way as the loop.
        target_lon, target_lat, target_lmax = _nuke_sun_lonlat(norm_rf, tap_w, tap_h)

        def measure(pan, tilt):
            sph["panTiltRollOutput"].setValue([pan, tilt, 0.0])
            lon, lat, _lmax = _nuke_sun_lonlat(sun_rf, tap_w, tap_h)
            return lon, lat

        # Naive first-order seed (also the fallback). Sun pixel is Nuke bottom-up, so flip y
        # to top-down to match the OIIO frame; Newton corrects the residual.
        sun_lon_td = (sun_x / float(sun_w)) * 360.0 - 180.0
        sun_lat_td = (sun_y / float(sun_h)) * 180.0 - 90.0
        start_pan = _wrap_deg(target_lon - sun_lon_td)
        start_tilt = target_lat - sun_lat_td
        sph["panTiltRollOutput"].setValue([start_pan, start_tilt, 0.0])  # fallback
        print(f"[INFO] Target (normal) sun=({target_lon:.2f},{target_lat:.2f}) Lmax={target_lmax:.4g}; "
              f"sun native~=({sun_lon_td:.2f},{sun_lat_td:.2f}); seed ptr=({start_pan:.2f},{start_tilt:.2f})")
        try:
            pan, tilt, _resid = _align_sun_via_spherical(
                sph, measure, target_lon, target_lat, start_pan, start_tilt)
            print(f"[INFO] SphericalTransform1.panTiltRollOutput solved: pan={pan:.3f} tilt={tilt:.3f} roll=0")
        except Exception as exc:
            sph["panTiltRollOutput"].setValue([start_pan, start_tilt, 0.0])
            print(f"[WARNING] Sun-align solve failed ({exc}); using first-order estimate "
                  f"pan={start_pan:.3f} tilt={start_tilt:.3f}")
        finally:
            for _n in (sun_rf, norm_rf, sun_crop):
                nuke.delete(_n)
    else:
        print("[WARNING] SphericalTransform1.panTiltRollOutput not found; template sun reprojection left as-is")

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

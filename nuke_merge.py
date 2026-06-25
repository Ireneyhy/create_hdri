import nuke
import sys
import os
import re
import platform


def force_ocio_aces_12():
    """
    Force Nuke root color management to OCIO with aces_1.2 config name.
    This is best-effort because knob names/options vary by Nuke version.
    """
    root = nuke.root()
    try:
        if root.knob("colorManagement"):
            root["colorManagement"].setValue("OCIO")
    except Exception as e:
        print(f"[WARNING] Failed to set colorManagement=OCIO: {e}")

    ocio_set = False
    for knob_name in ("OCIO_config", "ocioConfig", "ocio_config"):
        knob = root.knob(knob_name)
        if not knob:
            continue
        try:
            knob.setValue("aces_1.2")
            print(f"[INFO] Forced OCIO config via knob '{knob_name}' = aces_1.2")
            ocio_set = True
            break
        except Exception as e:
            print(f"[WARNING] Could not set '{knob_name}' to aces_1.2: {e}")

    if not ocio_set:
        print("[WARNING] Could not force OCIO config name to aces_1.2 (knob mismatch/version difference).")


def _parse_exposure_value(value):
    """
    Parses metadata values such as '-5', '-5.0', or rationals like '-5/1' into float.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    if not text:
        return None
    if "/" in text:
        num, den = text.split("/", 1)
        return float(num) / float(den)
    return float(text)


def _extract_exposure_bias(metadata):
    """
    Tries multiple likely exposure keys and returns (value, key_used) if found.
    """
    exact_candidates = [
        "exif/2/ExposureBiasValue",
        "exif/2/ExposureCompensation",
        "exif/ExposureBiasValue",
        "exif/ExposureCompensation",
    ]

    for key in exact_candidates:
        if key in metadata:
            try:
                return _parse_exposure_value(metadata.get(key)), key
            except Exception:
                pass

    for key in sorted(metadata.keys()):
        key_l = key.lower()
        if "exposurebiasvalue" in key_l or "exposurecompensation" in key_l:
            try:
                return _parse_exposure_value(metadata.get(key)), key
            except Exception:
                continue

    return None, None


def remap_paths():
    """
    Updates the paths for Read nodes dynamically based on the OS.
    """
    linux_base = os.environ.get("HDRI_REMAP_LINUX_BASE", "/mnt/tools")
    windows_base = os.environ.get("HDRI_REMAP_WINDOWS_BASE", "Y:/tools")

    system = platform.system()
    print(f"[INFO] Running on {system}. Remapping paths...")

    path_to_find = linux_base if system == "Windows" else windows_base.replace('\\', '/')
    path_to_replace_with = windows_base if system == "Windows" else linux_base

    # Iterate through all Read nodes and update their file paths.
    nodes_updated = 0
    for node in nuke.allNodes("Read"):
        original_path = node["file"].value()

        # Check if the path needs remapping
        if original_path and path_to_find in original_path:
            new_path = original_path.replace(path_to_find, path_to_replace_with)
            node["file"].setValue(new_path)
            print(f"[INFO] Remapped '{node.name()}' file path to: {new_path}")
            nodes_updated += 1

    if nodes_updated == 0:
        print(
            "[INFO] No Read node file paths needed OS remapping "
            f"(no {linux_base} or {windows_base} base found)."
        )


def connect_tiffs_by_brightness(tiff_dir, merge_node_name="HDRI_Merge"):
    """
    1. Gathers .tiff files in 'tiff_dir'.
    2. Sorts them descending by numeric portion (largest => brightest).
    3. Creates Read nodes for each file and connects them to 'HDRI_Merge'.
    """
    print(f"tiff dir {tiff_dir}")
    
    tiff_files = [
        f for f in os.listdir(tiff_dir)
        if f.lower().endswith((".tif", ".tiff"))
    ]
    tiff_files = [f for f in tiff_files]
    if not tiff_files:
        print(f"[WARNING] No .tiff files found in {tiff_dir}")
        return 0

    read_nodes = []
    for tiff_name in tiff_files:
        filepath = os.path.join(tiff_dir, tiff_name).replace("\\", "/")
        read_node = nuke.createNode("Read", inpanel=False)
        read_node["file"].setValue(filepath)
        read_node["colorspace"].setValue("Utility - Rec.2020 - Camera")

        # Retrieve and print all metadata first for debugging.
        try:
            metadata = read_node.metadata() or {}
            print(f"[DEBUG] {tiff_name}: metadata entries={len(metadata)}")
            if metadata:
                for key in sorted(metadata.keys()):
                    print(f"[DEBUG]   {key}: {metadata.get(key)}")
            else:
                print(f"[DEBUG] {tiff_name}: metadata is empty")

            # Retrieve exposure metadata with fallback keys.
            exposure_value, exposure_key = _extract_exposure_bias(metadata)
            print(exposure_value)

            if exposure_value is None:
                exposure_bias = 0.0
                print(f"[DEBUG] {tiff_name}: no exposure bias key found. defaulting to 0.0")

                # Print nearby keys to help diagnose reader/tag mapping
                related_keys = [
                    k for k in sorted(metadata.keys())
                    if "ExposureBiasValue" in k or "ExposureCompensation" in k or "Exposure" in k
                ]
                if related_keys:
                    print(f"[DEBUG] {tiff_name}: related metadata keys ({len(related_keys)}):")
                    for key in related_keys[:20]:
                        print(f"[DEBUG]   {key}: {metadata.get(key)}")
                    if len(related_keys) > 20:
                        print(f"[DEBUG]   ... {len(related_keys) - 20} more")
                else:
                    print(f"[DEBUG] {tiff_name}: no exposure-related metadata keys found")
            else:
                print(
                    f"[DEBUG] {tiff_name}: using '{exposure_key}' value={exposure_value!r} "
                    f"(type={type(exposure_value).__name__})"
                )
                exposure_bias = float(exposure_value)

        except Exception as e:
            exposure_bias = 0.0
            print(f"[WARNING] Could not parse exposure for {tiff_name}, using 0.0. Error: {e}")

        read_nodes.append((exposure_bias, read_node))
        print(f"[DEBUG] {tiff_name} has ExposureBiasValue {exposure_bias}")

    # Sort by ExposureBiasValue descending (brightest first)
    read_nodes.sort(key=lambda x: x[0], reverse=True)

    merge_node = nuke.toNode(merge_node_name)
    if not merge_node:
        print(f"[ERROR] Merge node {merge_node_name} not found")
        return 0

    # Clear existing connections
    for i in range(merge_node.inputs()):
        merge_node.setInput(i, None)

    # Connect sorted Read nodes
    connected = 0
    for i, (exposure_bias, read_node) in enumerate(read_nodes):
        merge_node.setInput(i, read_node)
        connected += 1
        print(f"[INFO] Connected {read_node['file'].value()} (ExposureBiasValue {exposure_bias}) to input {i}")

    return connected


def resolve_tiff_input_dir(directory):
    """
    Prefer the split Step1 TIFF folder when present, otherwise keep legacy behavior.
    """
    step1_dir = os.path.join(directory, "step1_tiff")
    if os.path.isdir(step1_dir):
        return step1_dir
    return directory


def _next_available_metadata_filename(directory, output_tag, extension):
    """
    Build a non-overwriting output filename using metadata tokens.
    Example base: [metadata Name]_[metadata EV]EV_ACEScg.exr
    """
    pattern = re.compile(
        rf"{re.escape(output_tag)}(?:_(\d{{3}}))?{re.escape(extension)}$",
        re.IGNORECASE,
    )
    used_indices = set()
    try:
        existing_names = os.listdir(directory)
    except OSError:
        existing_names = []

    for name in existing_names:
        match = pattern.search(name)
        if not match:
            continue
        idx = match.group(1)
        used_indices.add(0 if idx is None else int(idx))

    next_idx = 0
    while next_idx in used_indices:
        next_idx += 1

    if next_idx == 0:
        return f"[metadata Name]_[metadata EV]{output_tag}{extension}"
    return f"[metadata Name]_[metadata EV]{output_tag}_{next_idx:03d}{extension}"


def render_exr_and_png(directory, exr_write_node="Write1", png_write_node="Write4"):
    """
    Renders both EXR and PNG outputs using separate Write nodes.
    """
    # Render EXR
    exr_node = nuke.toNode(exr_write_node)
    if exr_node:
        base_filename_exr = _next_available_metadata_filename(directory, "EV_ACEScg", ".exr")
        output_path_exr = os.path.join(directory, base_filename_exr).replace("\\", "/")
        exr_node["file"].setValue(output_path_exr)
        print(f"[INFO] Rendering EXR output to: {output_path_exr}")
        nuke.execute(exr_node.name(), 1, 1)
    else:
        print(f"[WARNING] No node named '{exr_write_node}' found; EXR render skipped.")

    # Render PNG
    png_node = nuke.toNode(png_write_node)
    if png_node:
        base_filename_png = _next_available_metadata_filename(directory, "EV_sRGB", ".png")
        output_path_png = os.path.join(directory, base_filename_png).replace("\\", "/")
        png_node["file"].setValue(output_path_png)
        print(f"[INFO] Rendering PNG preview to: {output_path_png}")
        nuke.execute(png_node.name(), 1, 1)
    else:
        print(f"[WARNING] No node named '{png_write_node}' found; PNG render skipped.")


def remove_sample_nodes():
    """
    Deletes specific sample Read nodes if they exist.
    """
    sample_nodes = ["Read10", "Read9", "Read11", "Read1"]
    for node_name in sample_nodes:
        node = nuke.toNode(node_name)
        if node:
            nuke.delete(node)
            print(f"[INFO] Deleted node: {node_name}")


def save_script_without_overwrite(output_directory, filename="autosave_hdr_merge.nk"):
    """
    Save current Nuke script to output_directory without overwriting existing files.
    """
    stem, ext = os.path.splitext(filename)
    for idx in range(0, 1000):
        if idx == 0:
            candidate = os.path.join(output_directory, filename).replace("\\", "/")
        else:
            candidate = os.path.join(output_directory, f"{stem}_{idx:03d}{ext}").replace("\\", "/")

        if os.path.exists(candidate):
            continue

        try:
            nuke.scriptSaveAs(candidate)
            print(f"[INFO] Saved modified script as: {candidate}")
            return candidate
        except RuntimeError as e:
            # Handle a race where file appears between exists-check and save.
            if "file exists" in str(e).lower():
                continue
            raise

    raise RuntimeError(f"Could not find available output .nk filename in: {output_directory}")


def process_directory(output_directory, nuke_file, input_directory=None):
    """
    1. Opens the original Nuke script.
    2. Connects .tiff files from input_directory.
    3. Renders EXR/PNG output to output_directory.
    4. Saves a new .nk file in output_directory.
    """
    if not os.path.isdir(output_directory):
        print(f"[ERROR] {output_directory} is not a valid directory.")
        return False

    if input_directory is None:
        input_directory = output_directory
    if not os.path.isdir(input_directory):
        print(f"[ERROR] {input_directory} is not a valid input directory.")
        return False

    nuke.scriptOpen(nuke_file)
    print(f"[INFO] Opened script: {nuke_file}")
    force_ocio_aces_12()

    # Update all Read node paths to match current OS environment
    remap_paths()

    remove_sample_nodes()
    tiff_input_dir = resolve_tiff_input_dir(input_directory)
    print(f"[INFO] TIFF input directory: {tiff_input_dir}")
    connected = connect_tiffs_by_brightness(tiff_input_dir)
    if not connected:
        print(
            f"[ERROR] No input Read nodes were connected to the merge "
            f"(TIFF input dir: {tiff_input_dir}). Aborting without render."
        )
        return False
    print(f"[INFO] Connected {connected} input Read node(s) to the merge.")
    render_exr_and_png(output_directory)

    save_script_without_overwrite(output_directory)
    return True


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: nuke -t this_script.py <output_directory> <nuke_file> [input_directory]")
        sys.exit(1)
    
    for k, v in os.environ.items():
        if "OCIO" in k.upper():
            print(f"{k} = {v}")
    current_ocio = os.environ.get("OCIO")
    if current_ocio:
        print(f"[INFO] OCIO env is set; merge will use it: {current_ocio}")
    else:
        # app.py intentionally strips OCIO before launching the merge so color
        # management is driven by Nuke's bundled aces_1.2 OCIO config, which
        # force_ocio_aces_12() selects via the Root knob. This is expected.
        print("[INFO] OCIO env not set by design; using Nuke's bundled aces_1.2 OCIO config (set via Root knob).")

    output_directory = sys.argv[1]
    nuke_file = sys.argv[2]
    input_directory = sys.argv[3] if len(sys.argv) >= 4 else output_directory
    ok = process_directory(output_directory, nuke_file, input_directory)
    if not ok:
        print("[ERROR] Nuke Merge did not produce output (no inputs connected or invalid dirs).")
        sys.exit(2)

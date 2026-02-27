import nuke
import sys
import os
import re
import platform

def remap_paths():
    """
    Updates the paths for Read nodes dynamically based on the OS.
    """
    # Define base paths. The 'r' prefix is CRITICAL for the Windows path.
    linux_base = "/mnt/tool"
    windows_base = "//knas-02/tool"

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
        print("[WARNING] No Read node paths were updated.")

def map_colorspace(color_choice):
    """Maps color choice number to Nuke OCIO colorspace name"""
    colorspace_map = {
        "raw": "Utility - Raw",
        "sRGB": "Utility - sRGB - Texture",
        "Adobe": "Utility - Adobe RGB (1998) - Texture",
        "Wide": "Utility - ProPhoto RGB - Texture",
        "ProPhoto": "Utility - ProPhoto RGB - Texture",
        "XYZ": "Utility - XYZ - Texture",
        "ACES": "ACES - ACES2065-1",
        "DCI-P3": "Utility - P3-D65 - Texture",
        "Rec2020": "Utility - Rec.2020 - Camera"
    }
    nuke_colorspace = colorspace_map.get(color_choice)
    if nuke_colorspace is None:
        print(f"[WARNING] Invalid color choice: {color_choice}, defaulting to Rec.2020")
        nuke_colorspace = "Utility - Rec.2020 - Camera"

    print(f"[INFO] Mapping color choice {color_choice} to Nuke colorspace: {nuke_colorspace}")
    return nuke_colorspace

def connect_tiffs_by_brightness(tiff_dir, merge_node_name="HDRI_Merge"):
    """
    1. Gathers .tiff files in 'tiff_dir'.
    2. Sorts them descending by numeric portion (largest => brightest).
    3. Creates Read nodes for each file and connects them to 'HDRI_Merge'.
    """
    tiff_files = [
        f for f in os.listdir(tiff_dir)
        if f.lower().endswith((".tif", ".tiff"))
    ]
    # Ignore derived ACEScg TIFFs (keep raw TIFFs for merge)
    tiff_files = [f for f in tiff_files if "_acescg" not in f.lower()]
    if not tiff_files:
        print(f"[WARNING] No .tiff files found in {tiff_dir}")
        return

    read_nodes = []
    for tiff_name in tiff_files:
        filepath = os.path.join(tiff_dir, tiff_name).replace("\\", "/")
        read_node = nuke.createNode("Read", inpanel=False)
        read_node["file"].setValue(filepath)
        
        # Retrieve ExposureBiasValue metadata
        try:
            metadata = read_node.metadata()
            # keys = metadata.keys()
            # if metadata:
            #     print(f"[DEBUG] Available metadata keys ({len(keys)}):")
            #     for key in sorted(keys):
            #         value = metadata[key]
            #         print(f"[DEBUG]   {key}: {value}")
            # else:
            #     print("[DEBUG] No metadata found")
            exposure_bias = float(metadata.get("exif/2/ExposureBiasValue", 0.0))
        except Exception as e:
            exposure_bias = 0.0
            print(f"[WARNING] Could not get ExposureBiasValue for {tiff_name}, using 0.0. Error: {e}")
        read_nodes.append((exposure_bias, read_node))
        print(f"[DEBUG] {tiff_name} has ExposureBiasValue {exposure_bias}")

    # Sort by ExposureBiasValue descending (brightest first)
    read_nodes.sort(key=lambda x: x[0], reverse=True)

    merge_node = nuke.toNode(merge_node_name)
    if not merge_node:
        print(f"[ERROR] Merge node {merge_node_name} not found")
        return

    # Clear existing connections
    for i in range(merge_node.inputs()):
        merge_node.setInput(i, None)

    # Connect sorted Read nodes
    for i, (exposure_bias, read_node) in enumerate(read_nodes):
        merge_node.setInput(i, read_node)
        print(f"[INFO] Connected {read_node['file'].value()} (ExposureBiasValue {exposure_bias}) to input {i}")

def render_exr_and_png(directory, exr_write_node="Write1", png_write_node="Write4"):
    """
    Renders both EXR and PNG outputs using separate Write nodes.
    """
    # Render EXR
    exr_node = nuke.toNode(exr_write_node)
    if exr_node:
        base_filename_exr = "[metadata Name]_[metadata EV]EV_ACEScg.exr"
        output_path_exr = os.path.join(directory, base_filename_exr).replace("\\", "/")
        exr_node["file"].setValue(output_path_exr)
        print(f"[INFO] Rendering EXR output to: {output_path_exr}")
        nuke.execute(exr_node.name(), 1, 1)
    else:
        print(f"[WARNING] No node named '{exr_write_node}' found; EXR render skipped.")

    # Render PNG
    png_node = nuke.toNode(png_write_node)
    if png_node:
        base_filename_png = "[metadata Name]_[metadata EV]EV_sRGB.png"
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

def process_directory(directory, nuke_file, libraw_colorspace):
    """
    1. Opens the original Nuke script.
    2. Sets the colorspace.
    3. Connects .tiff files in 'directory'.
    4. Renders the EXR output to the same folder.
    5. Saves a new .nk file in 'directory'.
    """
    if not os.path.isdir(directory):
        print(f"[ERROR] {directory} is not a valid directory.")
        return

    print(f"[INFO] Opening Nuke script: {nuke_file}")
    nuke.scriptOpen(nuke_file)

    nuke_colorspace = map_colorspace(libraw_colorspace)
    print(f"[INFO] Setting colorspace to: {nuke_colorspace}")
    root = nuke.root()
    root['int16Lut'].setValue(nuke_colorspace)

    print("[INFO] Remapping paths based on the OS...")
    remap_paths()

    print(f"[INFO] Connecting TIFFs in: {directory}")
    connect_tiffs_by_brightness(directory, "HDRI_Merge")

    print("[INFO] Removing sample Read nodes...")
    remove_sample_nodes()

    print("[INFO] Rendering EXR and PNG outputs...")
    render_exr_and_png(directory, "Write1", "Write4")

    base_name = os.path.basename(directory.rstrip("/"))
    new_nk_name = f"{base_name}.nk"
    new_nk_path = os.path.join(directory, new_nk_name).replace("\\", "/")
    print(f"[INFO] Saving new Nuke script to: {new_nk_path}")
    nuke.scriptSaveAs(new_nk_path)

    nuke.scriptClear()

def main():
    """
    Usage:
      nuke -t nuke_merge.py <tiff_folder> <original.nk> <libraw_colorspace>

    - <tiff_folder>: Folder containing .tiff files.
    - <original.nk>: Your original Nuke script.
    - <libraw_colorspace>: raw, sRGB, Adobe, Wide, ProPhoto, XYZ, ACES, DCI-P3, Rec2020
    """
    if len(sys.argv) != 4:
        print("Usage: nuke -t nuke_merge.py <tiff_folder> <original.nk> <libraw_colorspace>")
        return

    tiff_folder = sys.argv[1]
    nuke_file = sys.argv[2]
    libraw_colorspace = sys.argv[3]

    process_directory(tiff_folder, nuke_file, libraw_colorspace)
    print("[INFO] Finished processing.")

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
import sys
import os
import platform
import subprocess
import json
import base64
import hashlib
import re
import logging
import shutil
import tempfile
import time
from pathlib import Path



# --- Global Configuration ---
SCRIPT_DIR = Path(__file__).absolute().parent
LOG_DIR = SCRIPT_DIR / "_logs"
_SUPPRESSED_REPEAT_LOG_KEYS = set()
ACESCG_ICC_PROFILE = SCRIPT_DIR / "data" / "darktable" / "color" / "out" / "ACEScg-elle-V4-g10.icc"
ACESCG_CHROMATICITIES = (
    "0.712994,0.293003,"
    "0.164997,0.830005,"
    "0.128008,0.0440015,"
    "0.321679,0.337671"
)


def no_window_kwargs():
    """subprocess kwargs that stop child console windows from popping up and
    stealing foreground focus on Windows. No-op on Linux/macOS.

    Each external tool launched during a run (dcraw_emu, exiftool, oiiotool,
    Nuke, PTGui) otherwise briefly opens a console window that grabs focus —
    disruptive when working in another app while HDRIs render, and especially
    noticeable in Step1 where dcraw_emu/exiftool run once per RAW.
    """
    if sys.platform != "win32":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": startupinfo,
    }


def _get_k_tools_root():
    """Return K_TOOLS_ROOT as a Path, or None when unset."""
    value = os.getenv("K_TOOLS_ROOT")
    if not value:
        return None
    return Path(value)


# --- Per-run log tagging ---------------------------------------------------
# The daily log file (create_hdri_YYYYMMDD.log) accumulates every batch run of
# the day back-to-back. Without a marker it is impossible to tell where one run
# ends and the next begins (this is exactly what made the 2026-06-13 Step4
# failure undiagnosable). We stamp every record with the active run id so a
# single run can be grepped out of the day, and emit explicit START/END banners.
_CURRENT_RUN_ID = "-"


class _RunContextFilter(logging.Filter):
    """Inject the active run id into every log record as %(run_id)s."""

    def filter(self, record):
        record.run_id = _CURRENT_RUN_ID
        return True


def new_run_id():
    """Mint a short, sortable, collision-resistant run id (HHMMSS-xxxx)."""
    import uuid
    return f"{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"


def set_log_run_id(run_id):
    """Set the run id stamped onto subsequent log records ('-' to clear)."""
    global _CURRENT_RUN_ID
    _CURRENT_RUN_ID = str(run_id).strip() if run_id else "-"
    return _CURRENT_RUN_ID


def get_log_run_id():
    return _CURRENT_RUN_ID


def setup_logging():
    """Configures logging to file and console."""
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"create_hdri_{time.strftime('%Y%m%d')}.log"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [run %(run_id)s] - %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )
    # Attach the run-context filter to every handler so %(run_id)s is always
    # populated (a missing field would otherwise raise on format).
    run_filter = _RunContextFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(run_filter)


def _log_once(key, level, message):
    """Log a message once for the current process."""
    if key in _SUPPRESSED_REPEAT_LOG_KEYS:
        return
    _SUPPRESSED_REPEAT_LOG_KEYS.add(key)
    logging.log(level, message)


def _sanitize_suffix(label):
    if not label:
        return ""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(label)).strip("_")
    return safe


def canonical_raw_stem(raw_path):
    """Leading camera frame id, dropping any DxO PureRAW export suffix.

    DxO PureRAW writes linear DNGs whose name is the camera stem plus an export
    suffix that varies by operator/version, e.g. `DSCF2332-20260215-DxO_DeepPRIME 3.dng`
    (an inserted shoot-date token + DeepPRIME variant + copy index with a space).
    Rather than enumerate every suffix shape, we keep only the leading camera id
    (`DSCF2332`, `BIS_0002`, `_DSC0001`, …) and discard whatever follows, so every
    developed output (Step1 TIFF, Step2 EXR, PTGui inputs) matches native RAF
    naming and no embedded space/date breaks stem-based matching or CLI tools.

    For native RAF/ARW/non-DxO DNG inputs this is a no-op (the id is the whole
    stem), so RAF and THETA-Z1 paths are unaffected.
    """
    stem = Path(raw_path).stem
    m = re.match(r"^(_?[A-Za-z]*_?\d+)", stem)
    return m.group(1) if m else stem


def build_output_basename(raw_path, color_suffix=None):
    base = canonical_raw_stem(raw_path)
    suffix = _sanitize_suffix(color_suffix)
    if suffix:
        return f"{base}_{suffix}"
    return base


class Config:
    """Manages configuration and tool paths for different operating systems."""

    def __init__(self):

        k_tools_root = _get_k_tools_root()

        self.platform = sys.platform
        self.libraw_version = "0.22.0"
        self.exiftool_version = "13.32"

        # Define tool paths
        self.nuke_script = SCRIPT_DIR / "nuke_merge.py"
        if k_tools_root:
            self.nuke_file = k_tools_root / "pipeline/create_hdri/nuke_merge/Nuke_HDRI_Merge_v2.nk"
        else:
            self.nuke_file = SCRIPT_DIR / "nuke_merge" / "Nuke_HDRI_Merge_v2.nk"
        self.final_hdri_nuke_script = SCRIPT_DIR / "nuke_hdri_finalize.py"
        self.ptgui_exe = None
        self.darktable_style = None
        self.darktable_style_file = None
        self.darktable_cli = None
        self.darktable_icc = None

        if self.platform == "win32":
            self._init_darktable_style()
            if k_tools_root:
                self.dcraw = k_tools_root / f"app/LibRaw/Windows/LibRaw-{self.libraw_version}/bin/dcraw_emu.exe"
                self.exiftool = k_tools_root / f"app/exiftool/Windows/exiftool-{self.exiftool_version}_64/exiftool.exe"
            else:
                self.dcraw = "dcraw_emu.exe"
                self.exiftool = "exiftool.exe"
            self.darktable_cli = Path("C:/Program Files/darktable/bin/darktable-cli.exe")
            self.ptgui_exe = Path("C:/Program Files/PTGui/PTGui.exe")
            self.darktable_icc = Path(
                os.getenv(
                    "DARKTABLE_ICC",
                    str(SCRIPT_DIR / "data/darktable/color/out/REC2020(Rec709 Gamma).icc"),
                )
            )
        elif self.platform == "linux":
            self.dcraw = "dcraw_emu"  # Assumes it's in the system PATH
            if k_tools_root:
                self.exiftool = k_tools_root / f"app/exiftool/Linux/Image-ExifTool-{self.exiftool_version}/exiftool"
            else:
                self.exiftool = "exiftool"
            self.ptgui_exe = Path("/opt/ptgui/PTGui")
        elif self.platform == "darwin":
            # Prefer locally installed tools on macOS and avoid K_TOOLS_ROOT.
            self.dcraw = shutil.which("dcraw_emu") or "dcraw_emu"
            self.exiftool = shutil.which("exiftool") or "exiftool"
            self.ptgui_exe = Path("/Applications/PTGui.app/Contents/MacOS/PTGui")
        else:
            logging.error(f"Unsupported operating system: {self.platform}")
            sys.exit(1)

    def _init_darktable_style(self):
        """Initializes darktable style values (Windows only)."""
        style_value = "THETA_Z1_HDRI_IDT_REC2020_v2"
        style_path = Path(style_value)
        default_style_file = SCRIPT_DIR / "data/darktable/THETA_Z1_HDRI_IDT_REC2020_v2.dtstyle"
        style_file_env = str(default_style_file)

        if style_path.suffix.lower() == ".dtstyle":
            self.darktable_style = style_path.stem
            self.darktable_style_file = style_path
        else:
            self.darktable_style = style_value
            self.darktable_style_file = Path(style_file_env)

    def validate_darktable(self):
        """Validates Darktable CLI availability (Windows only)."""
        if self.platform != "win32":
            return False, "Darktable workflow is supported only on Windows."
        if not self.darktable_cli or not self.darktable_cli.is_file():
            return False, f"darktable-cli not found: {self.darktable_cli}"
        if not self.darktable_style:
            return False, "Darktable style is not configured."
        if not self.darktable_style_file or not self.darktable_style_file.is_file():
            return False, f"Darktable style file not found: {self.darktable_style_file}"
        if not self.darktable_icc or not self.darktable_icc.is_file():
            return False, f"ICC profile not found: {self.darktable_icc}"
        return True, ""

    def resolve_ptgui(self):
        """Resolves the PTGui executable path or returns None."""
        if isinstance(self.ptgui_exe, Path):
            return str(self.ptgui_exe) if self.ptgui_exe.is_file() else None
        if self.ptgui_exe:
            return shutil.which(str(self.ptgui_exe))
        return None

    def validate_ptgui(self):
        """Validates PTGui CLI availability."""
        ptgui = self.resolve_ptgui()
        if not ptgui:
            return False, f"PTGui not found: {self.ptgui_exe}"
        return True, ""

    def find_nuke_versions(self):
        """Finds Nuke installations in standard locations."""
        nuke_paths = {}
        search_dirs = []
        print(self.platform)
        if self.platform == "win32":
            search_dirs.append(Path("C:/Program Files"))
        elif self.platform == "linux":
            search_dirs.append(Path("/opt"))
        elif self.platform == "darwin":
            search_dirs.append(Path("/Applications"))

        for sdir in search_dirs:
            if not sdir.is_dir():
                continue
            logging.info(f"Searching for Nuke in: {sdir}")
            for path in sdir.glob("Nuke*"):
                if not path.is_dir():
                    continue

                match = re.search(r"(Nuke\d+\.\d+)", path.name)

                if match:
                    base_exe_name = match.group(1)  # "Nuke15.1"
                    # On Windows, add .exe extension
                    if self.platform == "win32":
                        nuke_exe = path / f"{base_exe_name}.exe"
                    else:
                        # On Linux, no extension
                        nuke_exe = path / base_exe_name

                    if nuke_exe.is_file():
                        full_version_str = path.name.replace("Nuke", "")  # For display, e.g., "15.1v6"
                        nuke_paths[f"Nuke {full_version_str}"] = nuke_exe

        return nuke_paths


def run_command(command_list, purpose="command", env=None, capture_output=True, isolate_qt=False, should_abort=None):
    """Runs an external command and handles errors.

    Args:
        capture_output: If False, stdout/stderr go directly to console (avoids Qt conflicts)
        isolate_qt: If True, removes all Qt/GUI environment variables to prevent conflicts
        should_abort: Optional callback returning True when cancellation is requested
    """
    try:
        log_command_text = " ".join(map(str, command_list))
        suppress_repeat_log = False
        repeat_log_key = None
        if purpose.startswith("PTGui(") and "-createproject" in command_list:
            try:
                create_idx = command_list.index("-createproject")
                output_idx = command_list.index("-output")
            except ValueError:
                create_idx = None
                output_idx = None

            if create_idx is not None and output_idx is not None and output_idx > create_idx:
                input_count = max(0, output_idx - create_idx - 1)
                summary_parts = [str(command_list[0]), "-createproject", f"[{input_count} inputs]"]
                if "-template" in command_list:
                    try:
                        template_idx = command_list.index("-template")
                        if template_idx + 1 < len(command_list):
                            summary_parts.extend(["-template", str(command_list[template_idx + 1])])
                    except ValueError:
                        pass
                if output_idx + 1 < len(command_list):
                    summary_parts.extend(["-output", str(command_list[output_idx + 1])])
                if "-stitchnogui" in command_list:
                    summary_parts.append("-stitchnogui")
                log_command_text = " ".join(summary_parts)
        elif purpose.startswith("Nuke(IDT→"):
            try:
                fmt_idx = command_list.index("--format")
                bit_idx = command_list.index("--bit-depth")
                script_path = command_list[2] if len(command_list) > 2 else ""
                fmt_value = command_list[fmt_idx + 1] if fmt_idx + 1 < len(command_list) else ""
                bit_value = command_list[bit_idx + 1] if bit_idx + 1 < len(command_list) else ""
                ocio_working = command_list[3] if len(command_list) > 3 else ""
                ocio_output = command_list[4] if len(command_list) > 4 else ""
                summary_parts = [
                    str(command_list[0]),
                    "-t",
                    str(script_path),
                    str(ocio_working),
                    str(ocio_output),
                    "--format",
                    str(fmt_value),
                    "--bit-depth",
                    str(bit_value),
                    "[input]",
                    "[camera]",
                    "[output]",
                ]
                log_command_text = " ".join(summary_parts)
                repeat_log_key = ("nuke_idt", str(purpose))
                if repeat_log_key in _SUPPRESSED_REPEAT_LOG_KEYS:
                    suppress_repeat_log = True
                else:
                    _SUPPRESSED_REPEAT_LOG_KEYS.add(repeat_log_key)
            except Exception:
                pass
        elif purpose in ("LibRaw(IDT)", "LibRaw", "LibRaw(THETA_Z1_REC2020_709)"):
            try:
                flags = command_list[1:-2]
                log_command_text = " ".join([str(command_list[0])] + [str(f) for f in flags] + ["[output]", "[input]"])
            except Exception:
                pass
            repeat_log_key = ("libraw_cmd", purpose)
            if repeat_log_key in _SUPPRESSED_REPEAT_LOG_KEYS:
                suppress_repeat_log = True
            else:
                _SUPPRESSED_REPEAT_LOG_KEYS.add(repeat_log_key)

        if not suppress_repeat_log:
            logging.info(f"Running {purpose}: {log_command_text}")

        # Create isolated environment for Qt-based tools like Nuke
        if isolate_qt:
            if env is None:
                env = os.environ.copy()
            # Remove all Qt-related environment variables
            qt_vars = [k for k in env.keys() if any(x in k.upper() for x in
                      ['QT_', 'PYSIDE', 'PYQT', 'QML', 'QTWEBENGINE', 'DISPLAY'])]
            for var in qt_vars:
                env.pop(var, None)
            # Force headless mode
            env['QT_QPA_PLATFORM'] = 'offscreen'

        stdout = ""
        stderr = ""
        if capture_output:
            # Use temp files to avoid PIPE buffer deadlocks on verbose commands.
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stdout_fp, \
                    tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr_fp:
                process = subprocess.Popen(
                    command_list,
                    stdout=stdout_fp,
                    stderr=stderr_fp,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    **no_window_kwargs(),
                )

                while process.poll() is None:
                    if should_abort and should_abort():
                        logging.warning(f"{purpose} cancelled by user request.")
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        return False
                    time.sleep(0.1)

                stdout_fp.seek(0)
                stderr_fp.seek(0)
                stdout = stdout_fp.read()
                stderr = stderr_fp.read()
        else:
            process = subprocess.Popen(
                command_list,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                **no_window_kwargs(),
            )
            while process.poll() is None:
                if should_abort and should_abort():
                    logging.warning(f"{purpose} cancelled by user request.")
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    return False
                time.sleep(0.1)

        if process.returncode != 0:
            raise subprocess.CalledProcessError(
                process.returncode,
                command_list,
                output=stdout,
                stderr=stderr,
            )

        if capture_output:
            if stderr:
                logging.warning(stderr)
        return True
    except FileNotFoundError:
        logging.error(f"Error: Command not found '{command_list[0]}'. Is it installed and in your PATH?")
        return False
    except subprocess.CalledProcessError as e:
        logging.error(f"Error executing {purpose}.")
        logging.error(f"Return Code: {e.returncode}")
        if e.stdout:
            logging.error(f"{purpose} stdout:\n{e.stdout}")
        if e.stderr:
            logging.error(f"{purpose} stderr:\n{e.stderr}")
        return False
    except Exception:
        logging.exception(f"Unexpected error executing {purpose}.")
        return False


def _coerce_float(value):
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


def _coerce_ptgui_number(value):
    """Normalize PTGui numeric metadata, preserving integers when exact."""
    numeric = _coerce_float(value)
    if numeric is None:
        return None
    if float(numeric).is_integer():
        return int(numeric)
    return float(numeric)


def _normalize_meta_key(key):
    return re.sub(r"[^a-z0-9]+", "", str(key).lower())


def _pick_metadata_value(row, candidate_keys):
    """Pick the first present value from metadata dict, tolerating prefixed key names."""
    for key in candidate_keys:
        if key in row and row.get(key) is not None:
            return row.get(key), key

    normalized_targets = [_normalize_meta_key(k) for k in candidate_keys]
    for key, value in row.items():
        if value is None:
            continue
        norm_key = _normalize_meta_key(key)
        if any(norm_key == target or norm_key.endswith(target) for target in normalized_targets):
            return value, key
    return None, None


def read_source_exposure_metadata(exiftool_path, source_file):
    """Read exposure and white-balance fields used by PTGui from source metadata."""
    cmd = [
        str(exiftool_path),
        "-j",
        "-n",
        "-ExposureTime",
        "-FNumber",
        "-ISO",
        "-ExposureBiasValue",
        "-ExposureCompensation",
        "-WhiteBalance",
        "-ColorTemperature",
        "-ColorTempAsShot",
        "-WhiteBalanceTemperature",
        "-Tint",
        "-AsShotNeutral",
        "-WB_RGGBLevelsAsShot",
        str(source_file),
    ]
    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            **no_window_kwargs(),
        )
        payload = json.loads(result.stdout) if result.stdout else []
        if not payload:
            return {}
        row = payload[0]
        exposure_bias = row.get("ExposureBiasValue")
        if exposure_bias is None:
            exposure_bias = row.get("ExposureCompensation")
        temp_value, temp_key = _pick_metadata_value(
            row,
            (
                "ColorTemperature",
                "ColorTempAsShot",
                "WhiteBalanceTemperature",
            ),
        )
        tint_value, _tint_key = _pick_metadata_value(row, ("Tint",))

        wbmode = row.get("WhiteBalance")
        if wbmode is not None and not isinstance(wbmode, str):
            wbmode = None

        values = {
            "aperture": _coerce_ptgui_number(row.get("FNumber")),
            "exposuretime": _coerce_ptgui_number(row.get("ExposureTime")),
            "iso": _coerce_ptgui_number(row.get("ISO")),
            "exposurebias": _coerce_ptgui_number(exposure_bias),
            "wbmode": wbmode,
            "whitepoint_temperature": _coerce_ptgui_number(temp_value),
            "whitepoint_tint": _coerce_ptgui_number(tint_value),
        }
        if temp_key and temp_key != "ColorTemperature":
            logging.info(f"PTGui metadata: using '{temp_key}' as whitepoint_temperature for {source_file}")
        return {k: v for k, v in values.items() if v is not None}
    except Exception as e:
        logging.warning(f"Failed to read PTGui metadata from {source_file}: {e}")
        return {}


def _normalize_ptgui_filename_key(value):
    return str(value).replace("\\", "/").strip().lower()


def inject_ptgui_image_metadata(project_path, image_metadata_by_filename):
    """Inject per-image metadata into PTGui v13 JSON project (.pts)."""
    project_path = Path(project_path)
    if not project_path.is_file():
        logging.warning(f"PTGui project not found for metadata injection: {project_path}")
        return 0
    if not image_metadata_by_filename:
        return 0

    keyed = {}
    for name, meta in image_metadata_by_filename.items():
        if not meta:
            continue
        key_norm = _normalize_ptgui_filename_key(Path(name).name)
        keyed[key_norm] = meta

    if not keyed:
        return 0

    try:
        with project_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to parse PTGui project JSON ({project_path}): {e}")
        return 0

    project_obj = data.get("project", {})
    group_collections = []
    for key in ("imagesets", "imagegroups"):
        groups = project_obj.get(key)
        if isinstance(groups, list):
            group_collections.append(groups)

    if not group_collections:
        logging.warning(f"PTGui project has no imagesets/imagegroups: {project_path}")
        return 0

    updated = 0
    missing = []

    for groups in group_collections:
        for group in groups:
            for image in group.get("images", []):
                filename = image.get("filename")
                if not filename:
                    continue

                fname_key = _normalize_ptgui_filename_key(Path(filename).name)
                meta_values = keyed.get(fname_key)
                if not meta_values:
                    missing.append(filename)
                    continue

                meta_obj = image.get("metadata")
                if not isinstance(meta_obj, dict):
                    meta_obj = {}
                    image["metadata"] = meta_obj
                for field in (
                    "aperture",
                    "exposuretime",
                    "iso",
                    "exposurebias",
                    "wbmode",
                ):
                    if field in meta_values:
                        meta_obj[field] = meta_values[field]

                photometric = image.get("photometric")
                if not isinstance(photometric, dict):
                    photometric = {}
                    image["photometric"] = photometric
                whitepoint = photometric.get("whitepoint")
                if not isinstance(whitepoint, dict):
                    whitepoint = {}
                    photometric["whitepoint"] = whitepoint
                if "whitepoint_temperature" in meta_values:
                    whitepoint["temperature"] = meta_values["whitepoint_temperature"]
                if "whitepoint_tint" in meta_values:
                    whitepoint["tint"] = meta_values["whitepoint_tint"]
                updated += 1

    try:
        with project_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        logging.warning(f"Failed to write PTGui project JSON ({project_path}): {e}")
        return 0

    logging.info(f"Injected per-image PTGui metadata into PTGui project: {updated} image(s)")
    if missing:
        unique_missing = sorted({Path(x).name for x in missing})
        logging.warning(
            "No PTGui metadata source for %d PTGui image(s): %s",
            len(unique_missing),
            ", ".join(unique_missing[:12]) + (" ..." if len(unique_missing) > 12 else ""),
        )
    return updated


def inject_ptgui_group_mask(project_path, mask_path, target_filenames):
    """Embed a PTGui mask bitmap asset and assign it to groups containing target images."""
    project_path = Path(project_path)
    mask_path = Path(mask_path) if mask_path else None
    if not project_path.is_file() or not mask_path or not mask_path.is_file():
        return 0

    keyed_targets = {
        _normalize_ptgui_filename_key(Path(name).name)
        for name in (target_filenames or [])
        if str(name).strip()
    }
    if not keyed_targets:
        return 0

    try:
        with project_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to parse PTGui project JSON ({project_path}): {e}")
        return 0

    try:
        mask_bytes = mask_path.read_bytes()
    except Exception as e:
        logging.warning(f"Failed to read PTGui mask bitmap ({mask_path}): {e}")
        return 0

    asset_id = hashlib.md5(mask_bytes).hexdigest()
    assets = data.get("assets")
    if not isinstance(assets, list):
        assets = []
        data["assets"] = assets

    if not any(isinstance(asset, dict) and asset.get("id") == asset_id for asset in assets):
        assets.append({
            "id": asset_id,
            "contenttype": "image/png",
            "size": len(mask_bytes),
            "encodedsize": len(base64.b64encode(mask_bytes)),
            "data": base64.b64encode(mask_bytes).decode("ascii"),
        })

    project_obj = data.get("project", {})
    group_collections = []
    for key in ("imagesets", "imagegroups"):
        groups = project_obj.get(key)
        if isinstance(groups, list):
            group_collections.append(groups)

    if not group_collections:
        logging.warning(f"PTGui project has no imagesets/imagegroups for mask injection: {project_path}")
        return 0

    updated_groups = 0
    seen_group_ids = set()
    for groups in group_collections:
        for group in groups:
            images = group.get("images", [])
            if not isinstance(images, list):
                continue
            contains_target = False
            for image in images:
                filename = image.get("filename")
                if not filename:
                    continue
                fname_key = _normalize_ptgui_filename_key(Path(filename).name)
                if fname_key in keyed_targets:
                    contains_target = True
                    break
            if not contains_target:
                continue

            group["maskbitmap"] = asset_id
            linkable = group.get("linkable")
            if isinstance(linkable, dict):
                linkable["maskbitmap"] = asset_id
            group_id = id(group)
            if group_id not in seen_group_ids:
                seen_group_ids.add(group_id)
                updated_groups += 1

    if updated_groups <= 0:
        logging.warning(
            "PTGui mask injection found no matching groups in %s for %s",
            project_path,
            ", ".join(sorted({Path(name).name for name in target_filenames})[:12]),
        )
        return 0

    try:
        with project_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        logging.warning(f"Failed to write PTGui project JSON ({project_path}): {e}")
        return 0

    logging.info(
        "Injected PTGui mask '%s' into %d group(s) in %s",
        mask_path.name,
        updated_groups,
        project_path,
    )
    return updated_groups


def set_ptgui_stitchonlyifcontrolpoints(project_path, enabled):
    """Toggle PTGui batch stitch guard that blocks output when CP coverage is incomplete."""
    project_path = Path(project_path)
    if not project_path.is_file():
        return False
    try:
        with project_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to parse PTGui project JSON ({project_path}): {e}")
        return False

    bs = (
        data.setdefault("project", {})
        .setdefault("projectsettings", {})
        .setdefault("batchstitchersettings", {})
    )
    bs["stitchonlyifcontrolpoints"] = bool(enabled)

    try:
        with project_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        logging.warning(f"Failed to write PTGui project JSON ({project_path}): {e}")
        return False
    return True


def set_ptgui_tonemappanorama(project_path, enabled):
    """Set PTGui HDR tonemapping flag in the project JSON."""
    project_path = Path(project_path)
    if not project_path.is_file():
        return False
    try:
        with project_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to parse PTGui project JSON ({project_path}): {e}")
        return False

    hdr = data.setdefault("project", {}).setdefault("hdrsettings", {})
    hdr["tonemappanorama"] = bool(enabled)

    try:
        with project_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        logging.warning(f"Failed to write PTGui project JSON ({project_path}): {e}")
        return False
    return True


def run_ptgui_stitch(
    config,
    export_dir,
    input_images,
    output_ext="exr",
    project_template=None,
    should_abort=None,
    image_metadata_by_filename=None,
    inject_image_metadata=True,
    mask_bitmap_path=None,
    mask_target_filenames=None,
    prevent_overwrite=False,
    inject_project_settings=True,
    tonemappanorama=False,
):
    """Run PTGui stitch for a list of input images.

    Creates a .pts project inside export_dir and stitches without GUI.
    """
    ptgui_exe = config.resolve_ptgui()
    if not ptgui_exe:
        logging.warning(f"PTGui not found: {config.ptgui_exe}. Skipping stitch.")
        return False

    inputs = [str(p) for p in input_images if p]
    if not inputs:
        logging.warning("PTGui stitch skipped: no input images.")
        return False

    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)
    project_path = export_dir / f"{export_dir.parent.name}.pts"

    if prevent_overwrite:
        ext = f".{str(output_ext or 'exr').lower().lstrip('.')}"
        existing_outputs = sorted(
            [p for p in export_dir.iterdir() if p.is_file() and p.suffix.lower() == ext],
            key=lambda p: p.stat().st_mtime,
            reverse=False,
        )
        for output_path in existing_outputs:
            # Keep already-archived files untouched.
            if re.search(r"_prev\d{3}$", output_path.stem):
                continue
            idx = 1
            while True:
                archived = output_path.with_name(f"{output_path.stem}_prev{idx:03d}{output_path.suffix}")
                if not archived.exists():
                    break
                idx += 1
            output_path.rename(archived)
            logging.info(f"PTGui output archived to avoid overwrite: {output_path.name} -> {archived.name}")

    cmd_create_base = [
        ptgui_exe,
        "-createproject",
        *inputs,
    ]

    cmd_create_tail = [
        "-output",
        str(project_path),
    ]

    create_ok = False
    if project_template:
        template_path = Path(project_template)
        if template_path.is_file():
            cmd_with_template = cmd_create_base + ["-template", str(template_path)] + cmd_create_tail
            create_ok = run_command(
                cmd_with_template,
                "PTGui(createproject, template)",
                capture_output=True,
                isolate_qt=True,
                should_abort=should_abort,
            )
            if not create_ok:
                logging.warning(
                    f"PTGui template createproject failed ({template_path}). Falling back to default createproject."
                )
        else:
            logging.warning(f"PTGui template not found: {template_path}. Falling back to default createproject.")

    if not create_ok:
        cmd_create = cmd_create_base + cmd_create_tail
        create_ok = run_command(
            cmd_create,
            "PTGui(createproject)",
            capture_output=True,
            isolate_qt=True,
            should_abort=should_abort,
        )
    if not create_ok:
        logging.warning("PTGui createproject-only command failed; trying legacy combined command.")
        cmd_legacy = cmd_create_base + cmd_create_tail + ["-stitchnogui", str(project_path)]
        return run_command(
            cmd_legacy,
            "PTGui(legacy)",
            capture_output=True,
            isolate_qt=True,
            should_abort=should_abort,
        )

    if inject_image_metadata:
        if image_metadata_by_filename:
            injected = inject_ptgui_image_metadata(project_path, image_metadata_by_filename)
            if not injected:
                logging.warning("PTGui stitch aborted: no metadata was injected into the project.")
                return False
        else:
            logging.warning("PTGui stitch aborted: no source metadata map was provided.")
            return False
    else:
        logging.info("PTGui image metadata injection skipped; using source file metadata as-is.")

    if mask_bitmap_path and mask_target_filenames:
        inject_ptgui_group_mask(project_path, mask_bitmap_path, mask_target_filenames)

    if inject_project_settings:
        if set_ptgui_tonemappanorama(project_path, tonemappanorama):
            logging.info(f"PTGui project updated: hdrsettings.tonemappanorama={tonemappanorama}")
        else:
            logging.warning(f"PTGui stitch aborted: failed to set hdrsettings.tonemappanorama={tonemappanorama}")
            return False

        # In template-driven fixed-rig flows, allow stitching even if some CPs are missing.
        if project_template:
            if set_ptgui_stitchonlyifcontrolpoints(project_path, False):
                logging.info("PTGui project updated: stitchonlyifcontrolpoints=False")

    cmd_stitch = [
        ptgui_exe,
        "-stitchnogui",
        str(project_path),
    ]
    stitch_ok = run_command(
        cmd_stitch,
        "PTGui(stitchnogui)",
        capture_output=True,
        isolate_qt=True,
        should_abort=should_abort,
    )
    return stitch_ok


def find_libraw_output(dng_path):
    """Finds LibRaw TIFF output for a given DNG path."""
    suffix = dng_path.suffix
    candidates = [
        dng_path.with_suffix(f"{suffix}.tiff"),
        dng_path.with_suffix(f"{suffix}.tif"),
        dng_path.with_suffix(".dng.tiff"),
        dng_path.with_suffix(".dng.tif"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def embed_exr_metadata(source_raw, target_exr, exiftool_path):
    """Embed EXIF metadata into EXR file as attributes using oiiotool."""
    try:
        # Extract EXIF from RAW
        cmd = [
            str(exiftool_path),
            "-Make", "-Model", "-LensModel",
            "-FocalLength", "-FocalLengthIn35mmFormat",
            "-ExposureTime", "-FNumber", "-ISO",
            "-DateTimeOriginal", "-Orientation",
            "-s3",  # Values only
            str(source_raw),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", **no_window_kwargs())
        if result.returncode != 0:
            return False

        lines = [line.strip() for line in result.stdout.split('\n') if line.strip()]
        tags = ["Make", "Model", "LensModel", "FocalLength", "FocalLengthIn35mmFormat",
               "ExposureTime", "FNumber", "ISO", "DateTimeOriginal", "Orientation"]

        # Build oiiotool command to add attributes
        oiiotool_cmd = ["oiiotool", str(target_exr)]
        for i, tag in enumerate(tags):
            if i < len(lines) and lines[i]:
                oiiotool_cmd.extend(["--attrib", f"exif:{tag}", lines[i]])

        oiiotool_cmd.extend(["-o", str(target_exr)])

        # Run oiiotool (per-frame; keep the command echo + success at DEBUG to
        # avoid flooding the log once per bracket frame — failures still WARN below)
        logging.debug(f"Running oiiotool to embed metadata: {' '.join(oiiotool_cmd[:10])}...")
        result = subprocess.run(oiiotool_cmd, capture_output=True, text=True, encoding="utf-8", **no_window_kwargs())
        if result.returncode == 0:
            logging.debug(f"Successfully embedded EXIF metadata into {Path(target_exr).name}")
            return True
        else:
            logging.warning(f"oiiotool failed: {result.stderr}")
            return False
    except Exception as e:
        logging.warning(f"Failed to embed EXR metadata: {e}")
        return False


def tag_exr_acescg_chromaticities(target_exr):
    """Assign ACEScg/AP1 chromaticities metadata to an EXR without color conversion."""
    target_path = Path(target_exr)
    if target_path.suffix.lower() != ".exr":
        return False
    if not target_path.is_file():
        logging.warning(f"EXR chromaticities tag skipped, file not found: {target_path}")
        return False

    oiiotool = shutil.which("oiiotool")
    if not oiiotool:
        logging.warning("oiiotool not found. Skipping ACEScg chromaticities tag.")
        return False

    cmd = [
        oiiotool,
        "--nosoftwareattrib",
        str(target_path),
        "--attrib:type=float[8]",
        "chromaticities",
        ACESCG_CHROMATICITIES,
        "-o",
        str(target_path),
    ]
    env = os.environ.copy()
    for key in list(env.keys()):
        if key.upper() == "OCIO" or key.upper().startswith("OCIO_"):
            env.pop(key, None)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=True,
            **no_window_kwargs(),
        )
        if result.stderr:
            logging.debug(result.stderr.strip())
        logging.debug(f"Assigned ACEScg chromaticities to EXR: {target_path.name}")
        return True
    except subprocess.CalledProcessError as e:
        logging.warning(f"Failed to assign ACEScg chromaticities: {target_path} (exit={e.returncode})")
        if e.stdout:
            logging.warning(e.stdout.strip())
        if e.stderr:
            logging.warning(e.stderr.strip())
        return False


def tag_tiff_acescg_icc(config, target_tiff, icc_profile_path=None):
    """Assign ACEScg ICC profile metadata to a TIFF without color conversion."""
    target_path = Path(target_tiff)
    if target_path.suffix.lower() not in {".tif", ".tiff"}:
        return False
    if not target_path.is_file():
        logging.warning(f"TIFF ICC tag skipped, file not found: {target_path}")
        return False
    if isinstance(config.exiftool, Path) and not config.exiftool.is_file():
        logging.warning(f"exiftool not found: {config.exiftool}. Skipping ICC profile tag.")
        return False

    profile_path = Path(icc_profile_path) if icc_profile_path else ACESCG_ICC_PROFILE
    if not profile_path.is_file():
        logging.warning(f"ACEScg ICC profile not found: {profile_path}. Skipping ICC profile tag.")
        return False

    cmd = [
        str(config.exiftool),
        "-overwrite_original",
        "-m",
        f"-icc_profile<={profile_path}",
        "-EXIF:ColorSpace#=65535",
        str(target_path),
    ]
    try:
        process = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            **no_window_kwargs(),
        )
        if process.stdout:
            logging.debug(process.stdout.strip())
        if process.stderr:
            logging.warning(process.stderr.strip())
        # Per-TIFF success is noise (fires once per bracket frame, 36+/shot).
        # Keep at DEBUG; failures below still log at WARNING.
        logging.debug(f"Assigned ACEScg ICC profile to TIFF: {target_path.name}")
        return True
    except FileNotFoundError:
        logging.warning(f"exiftool not found: {cmd[0]}. Skipping ICC profile tag.")
        return False
    except subprocess.CalledProcessError as e:
        logging.warning(f"Failed to assign ACEScg ICC profile: {target_path}")
        if e.stdout:
            logging.warning(e.stdout.strip())
        if e.stderr:
            logging.warning(e.stderr.strip())
        return False


def run_exiftool(config, source_file, target_file):
    """Copies EXIF metadata to the output TIFF/EXR if exiftool is available.

    For EXR outputs, key camera fields are written as explicit EXR attributes.
    """
    skip_exif = os.environ.get("K_HDRI_SKIP_EXIF", "0").strip().lower()
    if skip_exif in ("1", "true", "yes", "on"):
        logging.info("EXIF copy skipped (K_HDRI_SKIP_EXIF enabled).")
        return False
    if isinstance(config.exiftool, Path) and not config.exiftool.is_file():
        logging.warning(f"exiftool not found: {config.exiftool}. Skipping EXIF copy.")
        return False

    # exiftool does not support writing to EXR files — skip silently
    target_path = Path(target_file)
    if target_path.suffix.lower() == ".exr":
        return False

    # For TIFF, copy all EXIF data (PTGui reads TIFF EXIF natively)
    exiftool_cmd = [
        config.exiftool,
        "-overwrite_original",
        "-m",
        "-TagsFromFile",
        source_file,
        # Copy all EXIF, IPTC, and XMP
        "-all:all",
        # Preserve critical PTGui fields explicitly
        "-Make",
        "-Model",
        "-LensModel",
        "-FocalLength",
        "-FocalLengthIn35mmFormat",
        "-ExposureTime",
        "-FNumber",
        "-ISO",
        "-DateTimeOriginal",
        # Keep TIFF pixels in canonical orientation for Step2/3 consumers.
        "-Orientation#=1",
        target_file,
    ]
    try:
        exiftool_summary = " ".join(
            [
                str(config.exiftool),
                "-overwrite_original",
                "-m",
                "-TagsFromFile",
                "[source]",
                "-all:all",
                "-Make",
                "-Model",
                "-LensModel",
                "-FocalLength",
                "-FocalLengthIn35mmFormat",
                "-ExposureTime",
                "-FNumber",
                "-ISO",
                "-DateTimeOriginal",
                "-Orientation#=1",
                "[target]",
            ]
        )
        _log_once(("exiftool_cmd", "copy_metadata"), logging.INFO, f"Running exiftool: {exiftool_summary}")
        process = subprocess.run(
            exiftool_cmd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            **no_window_kwargs(),
        )
        if process.stdout:
            logging.debug(process.stdout.strip())
        if process.stderr:
            logging.warning(process.stderr.strip())
        return True
    except FileNotFoundError:
        logging.warning(f"exiftool not found: {exiftool_cmd[0]}. Skipping EXIF copy.")
        return False
    except subprocess.CalledProcessError as e:
        logging.warning("exiftool failed (skipping EXIF copy for this file).")
        if e.stdout:
            logging.warning(e.stdout.strip())
        if e.stderr:
            logging.warning(e.stderr.strip())
        return False


def _is_theta_z1_model(camera_model):
    if not camera_model:
        return False
    model = str(camera_model).strip().upper()
    return model in {"RICOH THETA Z1", "THETA Z1"}


def process_with_libraw(
    config,
    raw_path,
    export_dir,
    color_suffix=None,
    *,
    idt_mode=False,
    camera_model=None,
    should_abort=None,
):
    """Converts a camera RAW (DNG/RAF/ARW) to 16-bit TIFF using dcraw_emu (LibRaw).

    Current recipes:
      dcraw_emu -v +M -w -W -H 0 -o 0 -q 11 -g 2.4 12.92 -6 -T -Z <out.tiff> <raw>
      dcraw_emu -v -w -W -H 0 -o 8 -q 11 -g 2.222 4.5 -6 -T -Z <out.tiff> <raw>  # THETA Z1

    Notes:
    - Default output is -o 0 (raw/camera space). IDT happens later in Nuke when needed.
    - THETA Z1 uses output space Rec. 2020 with gamma 2.4/12.92.
    - We use -Z to write output into export_dir (avoid writing next to source).
    """
    export_dir.mkdir(exist_ok=True)

    raw_path = Path(raw_path)
    out_tiff = export_dir / f"{build_output_basename(raw_path, color_suffix)}.tiff"
    if out_tiff.exists():
        out_tiff.unlink()

    theta_z1_mode = _is_theta_z1_model(camera_model)
    output_space = "8" if theta_z1_mode else "0"
    gamma_power = "2.222" if theta_z1_mode else "2.4"
    gamma_toe = "4.5" if theta_z1_mode else "12.92"

    dcraw_cmd = [
        str(config.dcraw),
        "-v",
        "-w",
        "-W",
        "-H",
        "0",
        "-o",
        output_space,
        "-q",
        "11",
        "-g",
        gamma_power,
        gamma_toe,
        "-6",
        "-T",
        "-Z",
        str(out_tiff),
        str(raw_path),
    ]
    if not theta_z1_mode:
        dcraw_cmd.insert(2, "+M")
    if theta_z1_mode:
        purpose = "LibRaw(THETA_Z1_REC2020_709)"
    else:
        purpose = "LibRaw(IDT)" if idt_mode else "LibRaw"
    if not run_command(dcraw_cmd, purpose, should_abort=should_abort):
        return None

    if out_tiff.exists():
        return out_tiff

    # Fallback: some dcraw builds may ignore -Z
    original_tiff = find_libraw_output(raw_path)
    if original_tiff:
        shutil.move(original_tiff, out_tiff)
        return out_tiff

    logging.error(f"Expected TIFF output not found for: {raw_path}")
    return None

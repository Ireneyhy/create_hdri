#!/usr/bin/env python3
"""
PySide UI for the HDRI tool - Compatible with both PySide2 and PySide6
"""
import sys
import os
# Enable OpenCV's OpenEXR codec (off by default) BEFORE cv2 is imported anywhere, so chart
# angle-matching can read ACEScg EXRs directly when the developed source preview is gone.
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

# Add pipeline packages path to sys.path if it exists
if "K_PIPELINE_PACKAGES_PATH" in os.environ:
    pipeline_packages = os.environ["K_PIPELINE_PACKAGES_PATH"]
    if pipeline_packages and pipeline_packages not in sys.path:
        sys.path.insert(0, pipeline_packages)

# Try to import PySide6 first, then fall back to PySide2
try:
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QPushButton, QLabel, QLineEdit, QComboBox, QTextEdit,
        QFileDialog, QGroupBox, QProgressBar, QMessageBox, QScrollArea, QCheckBox
    )
    from PySide6.QtCore import Qt, QThread, Signal
    PYSIDE_VERSION = 6
except ImportError:
    try:
        from PySide2.QtWidgets import (
            QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
            QPushButton, QLabel, QLineEdit, QComboBox, QTextEdit,
            QFileDialog, QGroupBox, QProgressBar, QMessageBox, QScrollArea, QCheckBox
        )
        from PySide2.QtCore import Qt, QThread, Signal
        PYSIDE_VERSION = 2
    except ImportError:
        print("Error: Neither PySide6 nor PySide2 is installed.")
        print("Install one of them using:")
        print("  pip install PySide6")
        print("  or")
        print("  pip install PySide2")
        sys.exit(1)

# Import pyqtdarktheme for dark mode
import qdarktheme

# Import shared utilities
from create_hdri_core import (
    Config, setup_logging, run_command, process_with_libraw,
    run_exiftool, run_ptgui_stitch, build_output_basename,
    read_source_exposure_metadata, tag_exr_acescg_chromaticities,
    tag_tiff_acescg_icc, no_window_kwargs,
    new_run_id, set_log_run_id, canonical_raw_stem,
)
from create_hdri_darktable import process_with_darktable
import logging
import time


# Stable, reusable caches beside the RAW files (siblings of create_hdri_exported*) so
# deterministic Step1 (dcraw/LibRaw TIFF) and Step2 (Nuke IDT ACEScg) output is derived
# once and reused across runs instead of being regenerated into every new export dir.
STEP1_CACHE_DIRNAME = "create_hdri_step1_cache"
STEP2_CACHE_DIRNAME = "create_hdri_step2_cache"
# Step2 ACEScg output filename: <stem>_ACEScg[_<look>][_<NN>bit].<ext>. The bit-depth
# token is new; the legacy form (no token) is still matched so older outputs keep
# working. An optional look suffix (e.g. _no_filter, when an OCIO override IDT is used)
# may sit between _ACEScg and the bit-depth token, so allow any trailing _token run.
_ACESCG_OUTPUT_RE = re.compile(r"_acescg(?:_[a-z0-9-]+)*\.(?:exr|tif|tiff)$", re.IGNORECASE)

# When an OCIO override config is active, X-E5 footage is developed through this
# colorspace (the ALEXA 35 No-Filter look) instead of the plain "Fujifilm X-E5" IDT.
XE5_NOFILTER_IDT_COLORSPACE = "Fujifilm X-E5 - 4600K - Daylight (Alexa35 - No Filter)"
XE5_NOFILTER_OUTPUT_SUFFIX = "no_filter"


def derive_step4_output_dir_from_normal_exr(normal_exr_path):
    """Derive Step4 default output path from normal EXR path + K_SHOW.

    Expected pattern example:
      .../CHJ2_2015-16/.../20260224_1126_xxx/.../step3_ptgui/*.exr
    Output:
      {K_SHOW}/Hdris/2015-16
    """
    normal_path = Path(str(normal_exr_path or "").strip())
    if not str(normal_path):
        return None

    k_show = str(os.environ.get("K_SHOW", "") or "").strip()
    if not k_show:
        return None

    sequence_bucket = derive_sequence_bucket_from_path(normal_path)
    if not sequence_bucket:
        return None
    return Path(k_show) / "Hdris" / sequence_bucket


def derive_hdri_root_dir():
    k_show = str(os.environ.get("K_SHOW", "") or "").strip()
    if not k_show:
        return None
    return Path(k_show) / "Hdris"


def derive_sequence_name_from_path(path_value):
    path_obj = Path(str(path_value or "").strip())
    if not str(path_obj):
        return None

    parts = [str(p).strip() for p in path_obj.parts if str(p).strip()]
    lower_parts = [p.lower() for p in parts]

    if "hdr" in lower_parts:
        idx = lower_parts.index("hdr")
        if idx + 1 < len(parts):
            candidate = parts[idx + 1]
            if "_" in candidate:
                return candidate

    for part in parts:
        text = str(part).strip()
        if re.match(r"^[A-Za-z0-9]+_[0-9]{4}-.+$", text):
            return text
    return None


def derive_sequence_bucket_from_path(path_value):
    sequence_name = derive_sequence_name_from_path(path_value)
    if not sequence_name:
        return None
    prj_code = str(os.environ.get("K_PRJ_CODE", "") or "").strip()
    prefix = f"{prj_code}_" if prj_code else ""
    sequence_bucket = (
        sequence_name[len(prefix):]
        if prefix and sequence_name.startswith(prefix)
        else sequence_name
    )
    return sequence_bucket or None


def _parse_nuke_display_version(version_name):
    text = str(version_name or "")
    match = re.search(r"(\d+)\.(\d+)", text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = re.search(r"(\d+)", text)
    if match:
        return int(match.group(1)), 0
    return -1, -1


def select_preferred_nuke_version(nuke_versions):
    """Prefer Nuke16; if unavailable, fall back to the highest detected version."""
    if not nuke_versions:
        return None, None

    ranked = []
    for display_name, exe_path in nuke_versions.items():
        major, minor = _parse_nuke_display_version(display_name)
        preferred16 = 1 if major == 16 else 0
        ranked.append((preferred16, major, minor, str(display_name), str(exe_path)))

    ranked.sort(reverse=True)
    _preferred16, _major, _minor, best_display, best_exe = ranked[0]
    return best_display, best_exe


def write_text_report(report_path, content):
    """Write a UTF-8 text report."""
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    report_path.write_text(text, encoding="utf-8")
    return report_path


def _sanitize_report_name(text):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text or "").strip())
    safe = safe.strip("._-")
    return safe or "report"


def derive_auto_report_markdown_path(sequence_buckets, fallback_dir=None):
    root_dir = derive_hdri_root_dir() or Path(fallback_dir or Path.cwd())
    root_dir = Path(root_dir)

    buckets = []
    for bucket in sequence_buckets or []:
        text = str(bucket or "").strip()
        if text and text not in buckets:
            buckets.append(text)

    if len(buckets) == 1:
        filename = f"{buckets[0]}.md"
    elif len(buckets) > 1:
        user_name = (
            str(os.environ.get("USER") or "").strip()
            or str(os.environ.get("USERNAME") or "").strip()
            or "unknown_user"
        )
        user_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", user_name).strip("._-") or "unknown_user"
        filename = f"{user_name}_{datetime.now():%Y%m%d_%H%M%S}.md"
    else:
        filename = "chj2_auto_composite_report.md"
    return root_dir / filename


class WorkerThread(QThread):
    """Worker thread for processing files without blocking the UI."""
    progress_update = Signal(str)
    warning_popup = Signal(str)
    finished = Signal(bool, str)

    def __init__(
        self,
        config,
        input_dir,
        workflow,
        color_suffix=None,
        stitch_engine=None,
        ptgui_template_path=None,
        ptgui_sun_template_path=None,
        ptgui_theta_template_path=None,
        ptgui_template_override_path=None,
        stitch_nuke_exe=None,
        shared_nuke_exe=None,
        run_step1=True,
        run_step2=False,
        run_step3=False,
        run_step4=False,
        auto_step4_chj2=False,
        chj2_mode=False,
        cache_mode=True,
        delete_cache_after=False,
        dxo_input_mode=False,
        *,
        final_normal_exr=None,
        final_sun_exr=None,
        final_template_path=None,
        final_output_dir=None,
        idt_mode=False,
        idt_ocio_config_path=None,
        idt_backend_pref=None,
        idt_nuke_exe=None,
        idt_output_format="exr",
        idt_output_bit_depth="16",
        idt_xe5_override_colorspace=None,
        idt_output_name_suffix=None,
        sun_merge_mode=False,
        nuke_merge_ocio_path=None,
        manual_stitch_bracket_dir=None,
        manual_stitch_chart_dir=None,
    ):
        super().__init__()
        self.config = config
        self.dng_dir = Path(input_dir)
        self.workflow = workflow
        self.color_suffix = color_suffix
        self.stitch_engine = stitch_engine or "ptgui"
        # Brackets stitched/merged with fewer frames than their peers (e.g. an
        # on-set capture that missed one exposure, 8 instead of 9). We proceed
        # anyway and surface these as warnings in the markdown report.
        self._short_frame_notes = []
        # RAWs that could not be developed in Step1 (corrupt/truncated export,
        # unsupported encoding). We skip them and continue the batch instead of
        # aborting everything, and surface them in the markdown report.
        self._skipped_inputs = []
        self.ptgui_template_path = Path(ptgui_template_path) if ptgui_template_path else None
        self.ptgui_sun_template_path = Path(ptgui_sun_template_path) if ptgui_sun_template_path else None
        self.ptgui_theta_template_path = Path(ptgui_theta_template_path) if ptgui_theta_template_path else None
        self.ptgui_theta_raw_template_path = (
            Path(__file__).resolve().parent / "data" / "ptgui" / "thetaz1_template_for_raw.pts"
        )
        self.ptgui_template_override_path = (
            Path(ptgui_template_override_path) if ptgui_template_override_path else None
        )
        self.stitch_nuke_exe = Path(stitch_nuke_exe) if stitch_nuke_exe else None
        self.shared_nuke_exe = Path(shared_nuke_exe) if shared_nuke_exe else None
        self.run_step1 = run_step1
        self.run_step2 = run_step2
        self.run_step3 = run_step3
        self.run_step4 = run_step4
        self.auto_step4_chj2 = bool(auto_step4_chj2)
        self.chj2_mode = bool(chj2_mode)
        self.is_dev_session = bool(os.environ.get("K_DEV_ROOT"))
        self.cache_mode = bool(cache_mode)
        self.delete_cache_after = bool(delete_cache_after)
        self.dxo_input_mode = bool(dxo_input_mode)
        self.final_normal_exr = Path(final_normal_exr) if final_normal_exr else None
        self.final_sun_exr = Path(final_sun_exr) if final_sun_exr else None
        self.final_template_path = Path(final_template_path) if final_template_path else None
        self.final_output_dir = Path(final_output_dir) if final_output_dir else None
        self.idt_mode = idt_mode
        self.idt_ocio_config_path = Path(idt_ocio_config_path) if idt_ocio_config_path else None
        # OCIO override IDT: when set, X-E5 footage develops through this colorspace
        # (the ALEXA 35 No-Filter look) and outputs carry idt_output_name_suffix to
        # distinguish them from the plain "Fujifilm X-E5" IDT (also keeps Step2 caches
        # from colliding between the two looks).
        self.idt_xe5_override_colorspace = (str(idt_xe5_override_colorspace).strip()
                                            if idt_xe5_override_colorspace else None)
        self.idt_output_name_suffix = re.sub(
            r"[^a-z0-9_-]+", "", str(idt_output_name_suffix or "").strip().lower()
        )
        self.idt_backend_pref = idt_backend_pref
        self.idt_nuke_exe = idt_nuke_exe
        self.idt_output_format = self._normalize_idt_output_format(idt_output_format)
        self.idt_output_bit_depth = self._normalize_idt_bit_depth(idt_output_bit_depth, self.idt_output_format)
        self.sun_merge_mode = bool(sun_merge_mode)
        self.nuke_merge_ocio_path = Path(nuke_merge_ocio_path) if nuke_merge_ocio_path else None
        self.manual_stitch_bracket_dir = Path(manual_stitch_bracket_dir) if manual_stitch_bracket_dir else None
        self.manual_stitch_chart_dir = Path(manual_stitch_chart_dir) if manual_stitch_chart_dir else None
        self._manual_output_dir = None
        self._manual_staged_root = None
        self._manual_stitch_camera = None
        self._abort = False
        self._template_warning_shown = False
        self._darktable_unc_warning_shown = False
        self._source_exposure_cache = {}
        self._chart_match_image_cache = {}
        self.ocio_output_space = (os.environ.get("K_HDRI_OCIO_OUT_SPACE", "ACEScg") or "ACEScg").strip()
        self.ocio_working_space = (
            os.environ.get("K_HDRI_OCIO_WORKING_SPACE", self.ocio_output_space) or self.ocio_output_space
        ).strip()

    def _is_acescg_idt_output(self):
        space = str(self.ocio_output_space or "").strip().lower()
        return space in {"acescg", "aces - acescg", "lin_ap1", "scene_linear"}

    @staticmethod
    def _normalize_idt_output_format(value):
        fmt = str(value or "exr").strip().lower()
        if fmt in ("tif", "tiff"):
            return "tiff"
        return "exr"

    @staticmethod
    def _normalize_idt_bit_depth(value, output_format):
        text = str(value or "16").strip().lower()
        if text in ("32", "32f", "float", "32-bit", "32-bit float", "32 bit float"):
            return "32"
        if output_format == "exr":
            return "16"
        return "16"

    def _idt_output_suffix(self):
        return ".exr" if self.idt_output_format == "exr" else ".tiff"

    def _idt_output_label(self):
        if self.idt_output_format == "exr":
            return "EXR 16-bit half" if self.idt_output_bit_depth == "16" else "EXR 32-bit float"
        return "TIFF 16-bit" if self.idt_output_bit_depth == "16" else "TIFF 32-bit float"

    @staticmethod
    def _idt_output_suffix_for(output_format):
        fmt = str(output_format or "exr").strip().lower()
        return ".tiff" if fmt == "tiff" else ".exr"

    @staticmethod
    def _idt_output_label_for(output_format, output_bit_depth):
        fmt = str(output_format or "exr").strip().lower()
        depth = str(output_bit_depth or "16").strip()
        if fmt == "tiff":
            return "TIFF 16-bit" if depth == "16" else "TIFF 32-bit float"
        return "EXR 16-bit half" if depth == "16" else "EXR 32-bit float"

    def request_abort(self):
        self._abort = True

    def is_aborted(self):
        return self._abort

    def _check_abort(self):
        if self._abort:
            raise InterruptedError("Cancelled by user")

    def _emit_file_preview(self, title, files, *, limit=20):
        self.safe_emit(self.progress_update, f"{title}: {len(files)}")

    def safe_emit(self, signal, *args):
        """Emit signal with small delay to avoid overwhelming Qt event loop."""
        if not self._abort:
            signal.emit(*args)
            import time
            time.sleep(0.01)  # 10ms delay between signals

    def _emit_progress_log(self, message):
        self.safe_emit(self.progress_update, message)
        logging.info(str(message).rstrip())

    def _emit_log_divider(self, title, char="="):
        line = char * 72
        self._emit_progress_log(line)
        self._emit_progress_log(str(title).strip())
        self._emit_progress_log(line)

    def _emit_darktable_unc_warning_once(self, message):
        if self._darktable_unc_warning_shown:
            return
        self.safe_emit(self.warning_popup, message)
        self._darktable_unc_warning_shown = True

    def _detect_camera_model(self, raw_path):
        try:
            import subprocess
            cmd = [
                str(self.config.exiftool),
                "-s",
                "-s",
                "-s",
                "-CameraModelName",
                "-Model",
                str(raw_path),
            ]
            out = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace", **no_window_kwargs())
            vals = [v.strip() for v in out.splitlines() if v.strip()]
            return vals[0] if vals else None
        except Exception:
            return None

    @staticmethod
    def _normalize_camera_model(model):
        if not model:
            return ""
        return str(model).strip().upper()

    @staticmethod
    def _footage_part_kind(part_text):
        lower = str(part_text or "").strip().lower()
        if re.search(r"_bracket_sun\d*$", lower):
            return "bracket_sun"
        if re.search(r"_chart\d*$", lower):
            return "chart"
        if re.search(r"_bracket\d*$", lower):
            return "bracket"
        if re.search(r"_sun\d*$", lower):
            return "sun"
        return None

    @classmethod
    def _path_has_footage_kind(cls, path_value, kind):
        try:
            parts = Path(path_value).parts
        except Exception:
            parts = str(path_value).replace("\\", "/").split("/")
        return any(cls._footage_part_kind(part) == kind for part in parts if str(part))

    @staticmethod
    def _chart_part_as_bracket(part_text):
        text = str(part_text)
        return re.sub(r"_chart(\d*)$", r"_bracket\1", text, flags=re.IGNORECASE)

    @staticmethod
    def _strip_pair_key_bracket_digits(pair_key):
        """Drop trailing digits on each `_bracket` token in a pair key so
        `KAWANO_Lab_bracket01` collapses onto a bare `KAWANO_Lab_bracket`.

        Lets numbered charts (`_chart01`, `_chart02`) pair with a single
        un-numbered `_bracket` without duplicating the bracket footage.
        """
        return re.sub(r"(_bracket)\d+(?=/|$)", r"\1", str(pair_key or ""), flags=re.IGNORECASE)

    @classmethod
    def _chart_tag_from_path(cls, path_value):
        """Return the chart-folder index token (`chart`, `chart01`, `chart02`, ...).

        Used to name each chart stitch after the chart it came from so multiple
        charts of one shot stay distinct instead of colliding on a bare `_chart`
        name (which would only differ by the `_NNN` overwrite counter).
        """
        for part in cls._parts_after_hdr(path_value):
            text = str(part).strip()
            if cls._footage_part_kind(text) == "chart":
                match = re.search(r"(chart\d*)$", text, flags=re.IGNORECASE)
                if match:
                    return match.group(1).lower()
        return "chart"

    @staticmethod
    def _normal_bracket_part_as_sun(part_text):
        text = str(part_text)
        return re.sub(r"_bracket(\d*)$", r"_bracket_sun\1", text, flags=re.IGNORECASE)

    @staticmethod
    def _is_chart_footage_path(path_value):
        return WorkerThread._path_has_footage_kind(path_value, "chart")

    @staticmethod
    def _is_sun_footage_path(path_value):
        return WorkerThread._path_has_footage_kind(path_value, "sun") or WorkerThread._path_has_footage_kind(path_value, "bracket_sun")

    @staticmethod
    def _is_generated_export_dir_name(name):
        text = str(name or "").strip().lower()
        return text.startswith("create_hdri_exported")

    @staticmethod
    def _is_shot_time_bucket_part(name):
        return bool(re.match(r"^\d{8}_\d{4}_.+", str(name or "").strip()))

    @classmethod
    def _final_stem_from_image_path(cls, path_value):
        if not path_value:
            return None
        try:
            parts = [str(p).strip() for p in Path(path_value).parts if str(p).strip()]
        except Exception:
            parts = [p.strip() for p in str(path_value).replace("\\", "/").split("/") if p.strip()]
        if not parts:
            return None

        lower_parts = [p.lower() for p in parts]
        if "hdr" in lower_parts:
            hdr_idx = lower_parts.index("hdr")
            scoped_parts = parts[hdr_idx + 2:] if hdr_idx + 2 < len(parts) else []
        else:
            scoped_parts = []

        for part in (scoped_parts or parts):
            if cls._is_shot_time_bucket_part(part):
                return part

        for part in scoped_parts:
            lower = part.lower()
            if lower == "old":
                continue
            if cls._is_generated_export_dir_name(part):
                continue
            if lower.startswith("step1_") or lower.startswith("step2_") or lower.startswith("step3_"):
                continue
            return part

        return None

    def _build_chart_pair_key(self, path_value, *, chart_as_bracket=False):
        try:
            parts = self._parts_after_hdr(path_value)
        except Exception:
            parts = Path(path_value).parts

        key_parts = []
        for part in parts:
            text = str(part).strip()
            if not text:
                continue
            lower = text.lower()
            if lower == "old":
                continue
            if self._is_generated_export_dir_name(text):
                continue
            if lower.startswith("step1_") or lower.startswith("step2_") or lower.startswith("step3_"):
                continue
            if chart_as_bracket and self._footage_part_kind(text) == "chart":
                text = self._chart_part_as_bracket(text)
            text = self._normalize_pair_part(text)
            key_parts.append(text)
        return "/".join(key_parts).strip("/")

    @staticmethod
    def _format_report_tree_from_key(pair_key):
        parts = [str(p).strip() for p in str(pair_key or "").replace("\\", "/").split("/") if str(p).strip()]
        if not parts:
            return ""

        if re.match(r"^[A-Za-z0-9]+_[0-9]{4}-.+$", parts[0]):
            parts = parts[1:] or parts

        lines = []
        for idx, part in enumerate(parts):
            if idx == 0:
                lines.append(part)
            else:
                lines.append(f"{'  ' * (idx - 1)}└─ {part}")
        return "\n".join(lines)

    @staticmethod
    def _compact_report_path(path_value):
        text = str(path_value or "").strip()
        if not text:
            return ""

        path_obj = Path(text)
        k_show = str(os.environ.get("K_SHOW", "") or "").strip()
        if k_show:
            try:
                rel = path_obj.relative_to(Path(k_show))
                return str(rel).replace("\\", "/")
            except Exception:
                pass

        parts = WorkerThread._parts_after_hdr(path_obj)
        if parts and list(parts) != list(path_obj.parts):
            return "/".join(str(p) for p in parts)

        tail = [str(p) for p in path_obj.parts if str(p).strip()]
        if len(tail) > 4:
            tail = tail[-4:]
        return "/".join(tail) if tail else text

    def _record_short_frame_note(self, label, got, expected, *, kind="bracket"):
        """Record (and log) a bracket/chart stitched with fewer frames than its
        peers (e.g. a capture that missed one exposure). We proceed regardless;
        the note is surfaced in the markdown report. Returns the note string."""
        missing = max(int(expected) - int(got), 0)
        note = f"{label}: {got}/{expected} frames ({kind}, {missing} missing)"
        if note not in self._short_frame_notes:
            self._short_frame_notes.append(note)
        self._emit_progress_log(f"  ⚠ short {kind} (proceeding): {note}")
        return note

    def _format_chart_report_status(self, chart_info):
        if not chart_info:
            return "NO _chart", ""

        status = str(chart_info.get("status") or "").strip().upper() or "UNKNOWN"
        detail = str(chart_info.get("detail") or "").strip()
        note = str(chart_info.get("note") or "").strip()
        if status == "STITCHED":
            text = self._compact_report_path(detail)
            if note:
                text = f"{text}  ⚠ {note}" if text else f"⚠ {note}"
            return "STITCHED", text
        if status == "SKIPPED":
            return "SKIPPED", detail
        return status, detail

    @staticmethod
    def _entry_tree_label(entry):
        pair_key = str(entry.get("pair_key") or "").strip()
        if pair_key:
            return pair_key
        tree_text = str(entry.get("tree") or "").strip()
        if not tree_text:
            return "(unknown)"
        return tree_text.replace("\n", " / ")

    def _build_report_asset_tree(self, entry):
        base_tree = str(entry.get("tree") or "").strip() or "(unknown)"
        lines = base_tree.splitlines()
        depth = max(len(lines) - 1, 0)
        asset_indent = "  " * depth

        assets = []
        normal_exr = str(entry.get("normal_exr") or "").strip()
        sun_exr = str(entry.get("sun_exr") or "").strip()
        if normal_exr:
            assets.append(("normal", normal_exr))
        if sun_exr:
            assets.append(("sun", sun_exr))

        chart_status = str(entry.get("chart_stitch") or "").strip()
        chart_detail = str(entry.get("chart_detail") or "").strip()
        if chart_status == "STITCHED" and chart_detail:
            assets.append(("chart", chart_detail))

        output_dir = str(entry.get("output_dir") or "").strip()
        if output_dir:
            assets.append(("output", output_dir))

        for idx, (label, value) in enumerate(assets):
            branch = "└─" if idx == len(assets) - 1 else "├─"
            lines.append(f"{asset_indent}{branch} {label}: {value}")
        return "\n".join(lines)

    @staticmethod
    def _should_write_shot_report(entry):
        final_status = str(entry.get("final_status") or "").strip()
        chart_status = str(entry.get("chart_stitch") or "").strip()
        return not (final_status == "COMPOSED" and chart_status == "STITCHED")

    @staticmethod
    def _format_status_markdown(status_text):
        status = str(status_text or "").strip() or "-"
        if status in {"COMPOSED", "STITCHED"}:
            return f"🟢 **{status}**"
        return f"`{status}`"

    def _derive_shot_report_markdown_path(self, entry, fallback_dir=None):
        dev_report_dir = str(entry.get("report_dir") or "").strip() if self.is_dev_session else ""
        root_dir = (
            Path(dev_report_dir)
            if dev_report_dir
            else derive_hdri_root_dir() or Path(fallback_dir or self.dng_dir or Path.cwd())
        )
        root_dir = Path(root_dir)

        bucket = str(entry.get("sequence_bucket") or "").strip()
        if bucket:
            bucket_name = _sanitize_report_name(bucket)
            filename = f"{bucket_name}.md"
        else:
            filename = f"{_sanitize_report_name(self._entry_tree_label(entry)) or 'shot'}.md"
        return root_dir / filename

    @staticmethod
    def _create_hdri_export_dir_from_path(path_value):
        if not path_value:
            return None
        path_obj = Path(path_value)
        candidates = [path_obj] + list(path_obj.parents)
        for candidate in candidates:
            name = str(candidate.name or "")
            # Match the export DIR (create_hdri_exported[_NNN]) only - NOT generated
            # files like create_hdri_exported_004_hdr.exr, which share the prefix and
            # would otherwise be returned as a "directory" (mkdir then fails EEXIST).
            if re.fullmatch(r"create_hdri_exported(_\d+)?", name, re.IGNORECASE):
                return candidate
        return None

    def _dev_report_dir_for_paths(self, *path_values):
        if not self.is_dev_session:
            return None
        for path_value in path_values:
            report_dir = self._create_hdri_export_dir_from_path(path_value)
            if report_dir:
                return str(report_dir)
        return None

    def _build_shot_report_markdown(self, entry):
        lines = [
            "# CHJ2 Shot Report",
            "",
            f"- Generated: {datetime.now():%Y-%m-%d %H:%M:%S}",
            f"- Sequence Bucket: {entry.get('sequence_bucket', '(unknown)') or '(unknown)'}",
            f"- Shot: `{self._entry_tree_label(entry)}`",
            f"- Final Composite: {self._format_status_markdown(entry.get('final_status', '-') or '-')}",
            f"- Chart Stitch: {self._format_status_markdown(entry.get('chart_stitch', '-') or '-')}",
            "",
            "## ステータス説明",
            "",
            "- `COMPOSED`: final composite が正常に実行され、最終 EXR 群の出力まで完了した状態です。",
            "- `FAILED`: final composite は実行したものの、Nuke 合成または出力処理で失敗した状態です。",
            "- `SKIPPED`: 対象ショットは認識されたものの、normal/sun ペア不足などで final composite を実行していない状態です。",
            "- `NO_PAIR`: `_bracket` / `_bracket_sun` の Step3 EXR ペア自体が見つからず、合成対象を作れなかった状態です。",
            "- `STITCHED`: `_chart` が検出され、chart stitch が正常に完了した状態です。",
            "- `NO _chart`: 対象ショットに `_chart` 素材が無く、chart stitch 対象ではない状態です。",
            "- `SKIPPED` (`Chart Stitch`): 自動スティッチを見送った状態です。対応する `_bracket` が無い／チャート・ブラケットの番号が対応しない（要手動確認）、パノラマ36枚が揃わない（chart は8枚まで許容し、不足分は Short Brackets に記録）、映像の特徴が乏しく角度検出できなかった（cv2 未インストール含む）などが該当します。同一ショット内に割り当て不能なチャートが1つでもあると、そのショットのチャートは全て SKIPPED になります。",
            "- `FAILED` (`Chart Stitch`): スティッチ処理そのものが失敗した状態です（`_bracket` の PTGui プロジェクト未生成・PTGui 実行エラー・出力配置の失敗など）。",
            "",
            "## Assets",
            "",
            "```text",
            self._build_report_asset_tree(entry),
            "```",
            "",
        ]

        detail = str(entry.get("detail") or "").strip()
        chart_detail = str(entry.get("chart_detail") or "").strip()
        if detail or chart_detail:
            lines.append("## Notes")
            lines.append("")
            if detail:
                lines.append(f"- Detail: {detail}")
            if chart_detail and str(entry.get("chart_stitch") or "").strip() in {"SKIPPED", "FAILED"}:
                lines.append(f"- Chart Detail: {chart_detail}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _write_shot_reports(self, report_entries, *, fallback_dir=None):
        report_paths = []
        skipped_success_reports = 0
        for entry in report_entries or []:
            if not self._should_write_shot_report(entry):
                skipped_success_reports += 1
                self._emit_progress_log(
                    "  Auto composite report skipped: "
                    f"{self._entry_tree_label(entry)} "
                    "(Final=COMPOSED, Chart=STITCHED)"
                )
                continue
            report_path = self._derive_shot_report_markdown_path(entry, fallback_dir=fallback_dir)
            report_text = self._build_shot_report_markdown(entry)
            write_text_report(report_path, report_text)
            self._emit_progress_log(f"  Auto composite report: {report_path}")
            report_paths.append(report_path)

        if not report_paths:
            if skipped_success_reports:
                self._emit_progress_log(
                    "  Auto composite report: no markdown written because all report entries were successful."
                )
            return None
        if len(report_paths) == 1:
            return str(report_paths[0])
        return f"{len(report_paths)} reports in {report_paths[0].parent}"

    def _build_auto_report_markdown(self, report_entries, *, fallback_bucket=None):
        grouped = {}
        for entry in report_entries or []:
            bucket = str(entry.get("sequence_bucket") or fallback_bucket or "(unknown)").strip() or "(unknown)"
            grouped.setdefault(bucket, []).append(entry)

        all_entries = []
        for bucket in sorted(grouped.keys()):
            bucket_entries = sorted(grouped[bucket], key=lambda item: str(item.get("pair_key") or ""))
            all_entries.extend(bucket_entries)

        final_counts = {}
        chart_counts = {}
        for entry in all_entries:
            final_status = str(entry.get("final_status") or "UNKNOWN").strip() or "UNKNOWN"
            chart_status = str(entry.get("chart_stitch") or "UNKNOWN").strip() or "UNKNOWN"
            final_counts[final_status] = final_counts.get(final_status, 0) + 1
            chart_counts[chart_status] = chart_counts.get(chart_status, 0) + 1

        issue_entries = [
            entry for entry in all_entries
            if str(entry.get("final_status") or "").strip() in {"FAILED", "SKIPPED", "NO_PAIR"}
            or str(entry.get("chart_stitch") or "").strip() in {"SKIPPED", "FAILED"}
        ]

        lines = [
            "# CHJ2 Auto Composite Report",
            "",
            f"- Generated: {datetime.now():%Y-%m-%d %H:%M:%S}",
            f"- Sequence Buckets: {', '.join(sorted(grouped.keys())) if grouped else (fallback_bucket or '(unknown)')}",
            f"- Shots: {len(all_entries)}",
            (
                "- Final Composite Summary: "
                f"COMPOSED={final_counts.get('COMPOSED', 0)}, "
                f"FAILED={final_counts.get('FAILED', 0)}, "
                f"SKIPPED={final_counts.get('SKIPPED', 0)}, "
                f"NO_PAIR={final_counts.get('NO_PAIR', 0)}"
            ),
            (
                "- Chart Stitch Summary: "
                f"STITCHED={chart_counts.get('STITCHED', 0)}, "
                f"SKIPPED={chart_counts.get('SKIPPED', 0)}, "
                f"FAILED={chart_counts.get('FAILED', 0)}, "
                f"NO _chart={chart_counts.get('NO _chart', 0)}"
            ),
            "",
        ]

        lines.append("## ステータス説明")
        lines.append("")
        lines.append("- `COMPOSED`: final composite が正常に実行され、最終 EXR 群の出力まで完了した状態です。")
        lines.append("- `FAILED`: final composite は実行したものの、Nuke 合成または出力処理で失敗した状態です。")
        lines.append("- `SKIPPED`: 対象ショットは認識されたものの、normal/sun ペア不足などで final composite を実行していない状態です。")
        lines.append("- `NO_PAIR`: `_bracket` / `_bracket_sun` の Step3 EXR ペア自体が見つからず、合成対象を作れなかった状態です。")
        lines.append("- `STITCHED`: `_chart` が検出され、chart stitch が正常に完了した状態です。")
        lines.append("- `NO _chart`: 対象ショットに `_chart` 入力が無く、chart stitch 対象ではない状態です。")
        lines.append("- `SKIPPED` (`Chart Stitch`): 自動スティッチを見送った状態です。対応する `_bracket` が無い／チャート・ブラケットの番号が対応しない（要手動確認）、パノラマ36枚が揃わない（chart は8枚まで許容し、不足分は Short Brackets に記録）、映像の特徴が乏しく角度検出できなかった（cv2 未インストール含む）などが該当します。同一ショット内に割り当て不能なチャートが1つでもあると、そのショットのチャートは全て SKIPPED になります。")
        lines.append("- `FAILED` (`Chart Stitch`): スティッチ処理そのものが失敗した状態です（`_bracket` の PTGui プロジェクト未生成・PTGui 実行エラー・出力配置の失敗など）。")
        lines.append("")

        lines.append("## Failures and Warnings")
        lines.append("")
        if issue_entries:
            for entry in issue_entries:
                lines.append(f"- Shot: `{self._entry_tree_label(entry)}`")
                lines.append(f"  Final: `{entry.get('final_status', '-') or '-'}`")
                lines.append(f"  Chart: `{entry.get('chart_stitch', '-') or '-'}`")
                detail = str(entry.get("detail") or "").strip()
                if detail:
                    lines.append(f"  Detail: {detail}")
                chart_detail = str(entry.get("chart_detail") or "").strip()
                if chart_detail and str(entry.get("chart_stitch") or "").strip() in {"SKIPPED", "FAILED"}:
                    lines.append(f"  Chart Detail: {chart_detail}")
        else:
            lines.append("- None")
        lines.append("")

        skipped_inputs = list(getattr(self, "_skipped_inputs", []) or [])
        if skipped_inputs:
            lines.append("## Unreadable Inputs (スキップ)")
            lines.append("")
            lines.append(
                "以下の RAW は現像（Step1）に失敗したためスキップしました。"
                "DxO の書き出し失敗・破損・未対応エンコードの可能性があります。"
                "該当ブラケットは枚数が減るため、上記/下記の Short Brackets も参照してください。"
                "必要なら DxO から再書き出ししてください。"
            )
            for src, detail in skipped_inputs:
                lines.append(f"- ⚠ {detail}")
            lines.append("")

        short_notes = list(getattr(self, "_short_frame_notes", []) or [])
        if short_notes:
            lines.append("## Short Brackets (フレーム数不足)")
            lines.append("")
            lines.append(
                "以下は本来より露出枚数が少ない（例: 9枚のところ8枚）状態でも処理を続行したブラケットです。"
                "撮影時のフレーム抜けが疑われます。HDRのダイナミックレンジが片側で僅かに不足します。"
            )
            for note in short_notes:
                lines.append(f"- ⚠ {note}")
            lines.append("")

        lines.append("## Processed Shots")
        lines.append("")
        for bucket in sorted(grouped.keys()):
            lines.append(f"### {bucket}")
            lines.append("")
            entries = sorted(grouped[bucket], key=lambda item: str(item.get("pair_key") or ""))
            bucket_final = {}
            bucket_chart = {}
            for entry in entries:
                bucket_final[entry.get("final_status")] = bucket_final.get(entry.get("final_status"), 0) + 1
                bucket_chart[entry.get("chart_stitch")] = bucket_chart.get(entry.get("chart_stitch"), 0) + 1
            lines.append(
                "Summary: "
                f"shots={len(entries)}, "
                f"composed={bucket_final.get('COMPOSED', 0)}, "
                f"failed={bucket_final.get('FAILED', 0)}, "
                f"skipped={bucket_final.get('SKIPPED', 0)}, "
                f"no_pair={bucket_final.get('NO_PAIR', 0)}, "
                f"chart_stitched={bucket_chart.get('STITCHED', 0)}, "
                f"chart_skipped={bucket_chart.get('SKIPPED', 0)}, "
                f"chart_failed={bucket_chart.get('FAILED', 0)}"
            )
            lines.append("")
            for entry in entries:
                lines.append(
                    f"- `{entry.get('final_status', '-') or '-'}` | "
                    f"chart `{entry.get('chart_stitch', '-') or '-'}` | "
                    f"`{self._entry_tree_label(entry)}`"
                )
                lines.append("```text")
                lines.append(self._build_report_asset_tree(entry))
                lines.append("```")
                detail = str(entry.get("detail", "") or "").strip()
                if detail:
                    lines.append(f"  Detail: {detail}")
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _resolve_chart_match_image_path(self, image_path, source_hint=None):
        image_path = Path(image_path)
        source_hint = Path(source_hint) if source_hint else None
        candidate_paths = []
        if source_hint:
            candidate_paths.append(source_hint)
        candidate_paths.append(image_path)

        preview_exts = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp")
        raw_exts = (".raf", ".dng", ".arw", ".cr2", ".cr3", ".nef", ".rw2")

        def _append_sibling_previews(path_obj):
            stem = path_obj.stem
            for ext in preview_exts:
                candidate_paths.append(path_obj.with_name(f"{stem}{ext}"))
                candidate_paths.append(path_obj.with_name(f"{stem}{ext.upper()}"))

        for path_obj in list(candidate_paths):
            suffix = path_obj.suffix.lower()
            if suffix in raw_exts:
                _append_sibling_previews(path_obj)
            elif suffix == ".exr":
                resolved = self._find_exposure_source_for_exr(path_obj)
                if resolved:
                    candidate_paths.append(resolved)
                    _append_sibling_previews(resolved)
            elif suffix in (".tif", ".tiff") and source_hint and source_hint != path_obj:
                _append_sibling_previews(source_hint)

        seen = set()
        for candidate in candidate_paths:
            candidate = Path(candidate)
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file() and candidate.suffix.lower() in preview_exts:
                return candidate
        return None

    def _exr_to_match_gray(self, exr_path):
        """Grayscale 8-bit preview from an ACEScg EXR for ORB chart-angle matching, used
        when no developed source preview survives (e.g. DEV manual stitch of IDT EXRs whose
        TIFFs were deleted). Tonemaps the linear data so mid/shadow structure is visible."""
        exr_path = Path(exr_path)
        if exr_path.suffix.lower() != ".exr" or not exr_path.is_file():
            return None
        try:
            import cv2
            import numpy as np
        except Exception:
            return None
        img = cv2.imread(str(exr_path), cv2.IMREAD_UNCHANGED)
        if img is None or img.ndim < 3:
            return None
        b, g, r = img[..., 0], img[..., 1], img[..., 2]
        lum = np.clip(0.0722 * b + 0.7152 * g + 0.2126 * r, 0.0, None)
        tm = lum / (lum + 0.18)  # Reinhard-ish, then display gamma
        tm = np.power(np.clip(tm, 0.0, 1.0), 1.0 / 2.2)
        return (tm * 255.0).astype(np.uint8)

    def _load_chart_match_image(self, image_path, source_hint=None):
        cache_key = f"{Path(image_path)}|{Path(source_hint) if source_hint else ''}"
        if cache_key in self._chart_match_image_cache:
            return self._chart_match_image_cache[cache_key]

        try:
            import cv2
        except Exception:
            self._chart_match_image_cache[cache_key] = None
            return None

        preview_path = self._resolve_chart_match_image_path(image_path, source_hint=source_hint)
        image = cv2.imread(str(preview_path), cv2.IMREAD_GRAYSCALE) if preview_path else None
        if image is None:
            # No developed preview survived: render the match image from the EXR itself.
            image = self._exr_to_match_gray(image_path)
            if image is None and source_hint:
                image = self._exr_to_match_gray(source_hint)
        if image is None:
            self._chart_match_image_cache[cache_key] = None
            return None

        image = cv2.resize(image, (1200, 800))
        height, width = image.shape[:2]
        y0 = max(0, int(height * 0.15))
        y1 = min(height, int(height * 0.85))
        x0 = max(0, int(width * 0.15))
        x1 = min(width, int(width * 0.85))
        cropped = image[y0:y1, x0:x1]
        if cropped.size == 0:
            cropped = image
        processed = cv2.equalizeHist(cropped)
        self._chart_match_image_cache[cache_key] = processed
        return processed

    @staticmethod
    def _score_chart_match_pair(image_a, image_b):
        try:
            import cv2
        except Exception:
            return 0

        orb = cv2.ORB_create(2500)
        _ka, desc_a = orb.detectAndCompute(image_a, None)
        _kb, desc_b = orb.detectAndCompute(image_b, None)
        if desc_a is None or desc_b is None:
            return 0

        matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        matches = matcher.match(desc_a, desc_b)
        if not matches:
            return 0
        good = [match for match in matches if match.distance < 48]
        return len(good)

    def _detect_chart_replacement_angle(
        self,
        chart_inputs,
        bracket_inputs,
        chart_sources=None,
        bracket_sources=None,
    ):
        chart_inputs = sorted([Path(p) for p in chart_inputs], key=lambda p: p.name)
        bracket_inputs = sorted([Path(p) for p in bracket_inputs], key=lambda p: p.name)
        # The panorama (4 angles x 9 EV) must be complete: the stride-9 grouping
        # and angle replacement below depend on exactly 36 frames. The chart group
        # itself may be one exposure short (8); compare_count below tolerates that.
        if len(bracket_inputs) != 36 or len(chart_inputs) not in (8, 9):
            return None, "unexpected frame counts"

        chart_sources = chart_sources or {}
        bracket_sources = bracket_sources or {}
        compare_count = min(7, len(chart_inputs))
        if compare_count <= 0:
            return None, "no comparable frames"

        group_scores = []
        for group_index in range(4):
            group_start = group_index * 9
            group_inputs = bracket_inputs[group_start:group_start + 9]
            per_frame_scores = []
            for frame_index in range(compare_count):
                chart_path = chart_inputs[frame_index]
                bracket_path = group_inputs[frame_index]
                chart_image = self._load_chart_match_image(
                    chart_path,
                    source_hint=chart_sources.get(chart_path.name),
                )
                bracket_image = self._load_chart_match_image(
                    bracket_path,
                    source_hint=bracket_sources.get(bracket_path.name),
                )
                if chart_image is None or bracket_image is None:
                    continue
                per_frame_scores.append(self._score_chart_match_pair(chart_image, bracket_image))
            if per_frame_scores:
                score_mean = sum(per_frame_scores) / float(len(per_frame_scores))
            else:
                score_mean = 0.0
            group_scores.append((score_mean, group_index, per_frame_scores))

        if not group_scores:
            return None, "no match scores"

        group_scores.sort(key=lambda item: item[0], reverse=True)
        best_mean, best_group, best_scores = group_scores[0]
        second_mean = group_scores[1][0] if len(group_scores) > 1 else 0.0

        if best_mean < 20:
            return None, f"best score too low ({best_mean:.1f})"
        if second_mean > 0 and best_mean < (second_mean * 1.5):
            return None, f"ambiguous scores ({best_mean:.1f} vs {second_mean:.1f})"

        score_text = ",".join(str(int(v)) for v in best_scores)
        return best_group, f"match score mean={best_mean:.1f} second={second_mean:.1f} frames=[{score_text}]"

    def _plan_chart_stitch_jobs(
        self,
        ptgui_inputs,
        ptgui_image_metadata,
        ptgui_camera_models,
        step3_export_is_sun,
        ptgui_input_sources,
    ):
        unresolved = []
        skipped_charts = []  # list of (chart_export_dir, detail, status) for skipped chart stitches
        chart_jobs = []
        chart_export_dirs = sorted(
            [Path(export_dir) for export_dir in ptgui_inputs.keys() if self._is_chart_footage_path(export_dir)],
            key=lambda p: str(p),
        )
        if not chart_export_dirs:
            return chart_jobs, unresolved, skipped_charts

        bracket_dirs_by_key = {}
        main_bracket_dirs_by_key = {}
        for export_dir in sorted((Path(p) for p in ptgui_inputs.keys()), key=lambda p: str(p)):
            if self._is_chart_footage_path(export_dir):
                continue
            if self._is_sun_footage_path(export_dir):
                continue
            bracket_key = self._build_chart_pair_key(export_dir)
            if not bracket_key:
                continue
            bracket_dirs_by_key[bracket_key] = export_dir
            # A "Main" bracket carries no numeric suffix on its _bracket token; it is
            # the only valid fallback target for an unmatched versioned chart.
            if self._strip_pair_key_bracket_digits(bracket_key) == bracket_key:
                main_bracket_dirs_by_key.setdefault(bracket_key, export_dir)

        def _resolve_bracket_dir(chart_dir):
            """Return (bracket_export_dir, chart_key); bracket_export_dir is None if unassignable.

            Pairing is directional:
              * EXACT    - chart<NN> -> bracket<NN> (and Main chart -> Main bracket).
              * FALLBACK - a *versioned* chart with no same-number bracket may use the
                Main bracket. A Main chart never borrows a versioned bracket.
            """
            chart_key = self._build_chart_pair_key(chart_dir, chart_as_bracket=True)
            exact = bracket_dirs_by_key.get(chart_key)
            if exact:
                return exact, chart_key
            base_key = self._strip_pair_key_bracket_digits(chart_key)
            if base_key != chart_key:  # versioned chart -> Main bracket only
                main = main_bracket_dirs_by_key.get(base_key)
                if main:
                    return main, chart_key
            return None, chart_key

        def _drop_chart(chart_dir):
            ptgui_inputs.pop(chart_dir, None)
            ptgui_image_metadata.pop(chart_dir, None)
            ptgui_camera_models.pop(chart_dir, None)
            ptgui_input_sources.pop(chart_dir, None)
            step3_export_is_sun.pop(chart_dir, None)

        # Assignability gate (all-or-nothing): every chart in the shot must have a
        # bracket home. If any chart is unassignable, the whole shot's chart stitch is
        # SKIPPED for manual review - we never guess which chart belongs where.
        chart_assignments = {}
        unassignable_charts = []
        for chart_export_dir in chart_export_dirs:
            bracket_export_dir, chart_key = _resolve_bracket_dir(chart_export_dir)
            chart_assignments[chart_export_dir] = (bracket_export_dir, chart_key)
            if bracket_export_dir is None:
                unassignable_charts.append(chart_export_dir)

        if unassignable_charts:
            unmatched = ", ".join(sorted(d.parent.name for d in unassignable_charts))
            detail = (
                "chart stitch skipped for this shot - no bracket match for "
                f"{unmatched}. Needs manual review (provide a Main bracket, or make "
                "chart/bracket numbers correspond)."
            )
            self._emit_progress_log(f"  CHJ2 chart stitch skipped (all-or-nothing): {detail}")
            unresolved.append(detail)
            for chart_export_dir in chart_export_dirs:
                _drop_chart(chart_export_dir)
                skipped_charts.append((chart_export_dir, detail, "SKIPPED"))
            return chart_jobs, unresolved, skipped_charts

        for chart_export_dir in chart_export_dirs:
            bracket_export_dir, chart_key = chart_assignments[chart_export_dir]

            chart_inputs = sorted({Path(p) for p in ptgui_inputs.get(chart_export_dir, [])}, key=lambda p: p.name)
            bracket_inputs = sorted({Path(p) for p in ptgui_inputs.get(bracket_export_dir, [])}, key=lambda p: p.name)
            # Panorama must be complete (36 = 4 angles x 9 EV) for stride-9 angle
            # detection/replacement; the chart group may miss one exposure (8) and
            # we still proceed, noting it in the report.
            if len(bracket_inputs) != 36 or len(chart_inputs) not in (8, 9):
                detail = (
                    f"expected 9 (or 8) chart + 36 bracket frames for {chart_export_dir}, "
                    f"got {len(chart_inputs)} + {len(bracket_inputs)}"
                )
                self._emit_progress_log(f"  CHJ2 chart stitch skipped: {detail}")
                unresolved.append(detail)
                _drop_chart(chart_export_dir)
                skipped_charts.append((chart_export_dir, detail, "SKIPPED"))
                continue

            short_chart_note = None
            if len(chart_inputs) < 9:
                short_chart_note = self._record_short_frame_note(
                    f"chart {chart_export_dir.parent.name}", len(chart_inputs), 9, kind="chart"
                )

            angle_index, detail = self._detect_chart_replacement_angle(
                chart_inputs,
                bracket_inputs,
                chart_sources=ptgui_input_sources.get(chart_export_dir, {}),
                bracket_sources=ptgui_input_sources.get(bracket_export_dir, {}),
            )
            if angle_index is None:
                failure_detail = f"angle detection failed for {chart_export_dir} ({detail})"
                self._emit_progress_log(f"  CHJ2 chart stitch skipped: {failure_detail}")
                unresolved.append(failure_detail)
                _drop_chart(chart_export_dir)
                skipped_charts.append((chart_export_dir, failure_detail, "SKIPPED"))
                continue

            start = angle_index * 9
            end = start + 9
            replaced_inputs = bracket_inputs[:start] + chart_inputs + bracket_inputs[end:]

            merged_metadata = dict(ptgui_image_metadata.get(bracket_export_dir, {}) or {})
            merged_metadata.update(ptgui_image_metadata.get(chart_export_dir, {}) or {})

            merged_sources = dict(ptgui_input_sources.get(bracket_export_dir, {}) or {})
            merged_sources.update(ptgui_input_sources.get(chart_export_dir, {}) or {})

            merged_camera_models = set(ptgui_camera_models.get(bracket_export_dir, set()) or set())
            chart_models = ptgui_camera_models.get(chart_export_dir, set())
            if chart_models:
                merged_camera_models.update(chart_models)

            chart_jobs.append({
                "pair_key": chart_key,
                "chart_export_dir": chart_export_dir,
                "bracket_export_dir": bracket_export_dir,
                "inputs": replaced_inputs,
                "image_metadata": merged_metadata,
                "input_sources": merged_sources,
                "camera_models": merged_camera_models,
                "angle_index": angle_index,
                "detail": detail,
                "short_note": short_chart_note,
            })

            ptgui_inputs.pop(chart_export_dir, None)
            ptgui_image_metadata.pop(chart_export_dir, None)
            ptgui_camera_models.pop(chart_export_dir, None)
            ptgui_input_sources.pop(chart_export_dir, None)
            step3_export_is_sun.pop(chart_export_dir, None)

            self._emit_progress_log(
                "  CHJ2 chart stitch planned: "
                f"{chart_export_dir.parent.name} -> {bracket_export_dir.parent.name} "
                f"angle {angle_index + 1}/4 ({detail})"
            )
        return chart_jobs, unresolved, skipped_charts

    @staticmethod
    def _is_theta_z1_camera_model(model):
        return WorkerThread._normalize_camera_model(model) in {"RICOH THETA Z1", "THETA Z1"}

    @staticmethod
    def _is_xe5_camera_model(model):
        return WorkerThread._normalize_camera_model(model) in {"X-E5", "FUJIFILM X-E5"}

    @staticmethod
    def _is_step1_tiff_dir_name(name):
        text = str(name or "").strip().lower()
        return text == "step1_tiff" or text.startswith("step1_tiff_")

    def _get_step1_candidate_dirs(self, export_root):
        export_root = Path(export_root)
        candidates = []
        default_dir = export_root / "step1_tiff"
        candidates.append(default_dir)
        if export_root.is_dir():
            for child in export_root.iterdir():
                if child.is_dir() and self._is_step1_tiff_dir_name(child.name):
                    if child not in candidates:
                        candidates.append(child)
        return candidates

    def _resolve_ptgui_template_for_model(self, camera_model, *, sun_merge_mode=False):
        model_norm = self._normalize_camera_model(camera_model)
        if self._is_theta_z1_camera_model(model_norm):
            if self.ptgui_theta_template_path and self.ptgui_theta_template_path.is_file():
                return self.ptgui_theta_template_path
            return None
        if model_norm != "X-E5":
            return None
        if sun_merge_mode and self.ptgui_sun_template_path and self.ptgui_sun_template_path.is_file():
            return self.ptgui_sun_template_path
        if self.ptgui_template_path and self.ptgui_template_path.is_file():
            return self.ptgui_template_path
        return None

    @staticmethod
    def _ptgui_project_path_for_export_dir(export_dir):
        export_dir = Path(export_dir)
        return export_dir / f"{export_dir.parent.name}.pts"

    @staticmethod
    def _resolve_chart_mask_for_template(template_path):
        template_path = Path(template_path) if template_path else None
        if not template_path or not template_path.is_file():
            return None
        candidate = template_path.with_name("chart.png")
        if candidate.is_file():
            return candidate
        return None

    def _get_source_exposure_metadata(self, source_path):
        key = str(Path(source_path))
        if key in self._source_exposure_cache:
            return self._source_exposure_cache[key]
        values = read_source_exposure_metadata(self.config.exiftool, source_path)
        self._source_exposure_cache[key] = values
        return values

    def _read_exr_embedded_source(self, exr_path):
        """Authoritative source lookup: the EXR header records where its pixels came
        from. Nuke (Step1/Step2 IDT) writes `nuke/input/filename` pointing at the
        developed TIFF/RAW, which still carries the camera Make/Model EXIF. This
        survives custom folder names and sibling-dir layouts that the stem-matching
        heuristics below cannot guess. Returns the source Path if it still exists.

        Read via the bundled exiftool (config.exiftool, an absolute path) rather than
        oiiotool: the launcher restricts PATH, so a bare `shutil.which('oiiotool')`
        resolves at the dev shell but returns None under K_AppLauncher."""
        try:
            # Accept both the legacy prefixed name (NukeInputFilename, EXRs written
            # before noprefix) and the un-prefixed name (InputFilename, written with
            # 'do not attach prefix' on). Only the existing tag prints a value.
            out = subprocess.check_output(
                [str(self.config.exiftool), "-s", "-s", "-s",
                 "-NukeInputFilename", "-InputFilename", str(exr_path)],
                text=True, encoding="utf-8", errors="replace", **no_window_kwargs(),
            )
        except Exception:
            return None
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if not lines:
            return None
        candidate = Path(lines[0])
        return candidate if candidate.is_file() else None

    def _read_exr_embedded_exposure(self, exr_path):
        """Exposure metadata from a Nuke EXR's embedded nuke/exif (Step1/Step2 carry it).
        Used when the original source file is gone (e.g. DEV manual stitch of IDT EXRs whose
        developed TIFFs were deleted). Mirrors read_source_exposure_metadata's dict shape so
        it can drop straight into PTGui injection."""
        import json as _json
        try:
            # Request both the legacy prefixed tags (NukeExif2*, EXRs written before
            # noprefix) and the un-prefixed tags (Exif2*, written with 'do not attach
            # prefix' on). exiftool only emits keys that exist, so we read whichever
            # the EXR carries.
            out = subprocess.check_output(
                [str(self.config.exiftool), "-j", "-n",
                 "-NukeExif2ExposureTime", "-NukeExif2FNumber",
                 "-NukeExif2ISOSpeedRatings", "-NukeExif2ExposureBiasValue",
                 "-Exif2ExposureTime", "-Exif2FNumber",
                 "-Exif2ISOSpeedRatings", "-Exif2ExposureBiasValue",
                 str(exr_path)],
                text=True, encoding="utf-8", errors="replace", **no_window_kwargs(),
            )
        except Exception:
            return {}
        rows = _json.loads(out) if out.strip() else []
        if not rows:
            return {}
        r = rows[0]

        def _num(v):
            if v is None:
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def _pick(*keys):
            for k in keys:
                if r.get(k) is not None:
                    return _num(r.get(k))
            return None

        vals = {
            "aperture": _pick("NukeExif2FNumber", "Exif2FNumber"),
            "exposuretime": _pick("NukeExif2ExposureTime", "Exif2ExposureTime"),
            "iso": _pick("NukeExif2ISOSpeedRatings", "Exif2ISOSpeedRatings"),
            "exposurebias": _pick("NukeExif2ExposureBiasValue", "Exif2ExposureBiasValue"),
        }
        return {k: v for k, v in vals.items() if v is not None}

    def _find_exposure_source_for_exr(self, exr_path):
        """Best-effort source file lookup for Step3-direct EXR input."""
        exr_path = Path(exr_path)
        lower_name = exr_path.name.lower()

        embedded = self._read_exr_embedded_source(exr_path)
        if embedded:
            return embedded

        base = exr_path.stem
        acescg_match = re.match(r"^(.*)_acescg(?:_[a-z0-9-]+)*$", exr_path.stem, re.IGNORECASE)
        if acescg_match:
            base = acescg_match.group(1)
        # Step1 Nuke extra-render naming: *_nuke_exr16/exr32/tiff16/tiff32
        for suffix in ("_nuke_exr16", "_nuke_exr32", "_nuke_tiff16", "_nuke_tiff32", "_32f"):
            if base.lower().endswith(suffix):
                base = base[:-len(suffix)]
                break

        candidates = [
            exr_path.with_name(f"{base}_raw.tiff"),
            exr_path.with_name(f"{base}_raw.tif"),
            exr_path.with_name(f"{base}.tiff"),
            exr_path.with_name(f"{base}.tif"),
        ]

        if exr_path.parent.name.startswith("step2_exr_") or exr_path.parent.name.startswith("step2_tiff_"):
            for step1_dir in self._get_step1_candidate_dirs(exr_path.parent.parent):
                candidates.extend([
                    step1_dir / f"{base}_raw.tiff",
                    step1_dir / f"{base}_raw.tif",
                    step1_dir / f"{base}.tiff",
                    step1_dir / f"{base}.tif",
                ])
        if exr_path.parent.name.startswith("step3_"):
            for step1_dir in self._get_step1_candidate_dirs(exr_path.parent.parent):
                candidates.extend([
                    step1_dir / f"{base}_raw.tiff",
                    step1_dir / f"{base}_raw.tif",
                    step1_dir / f"{base}.tiff",
                    step1_dir / f"{base}.tif",
                ])

        source_parent = exr_path.parent
        if (
            self._is_step1_tiff_dir_name(source_parent.name)
            or source_parent.name.startswith("step2_exr_")
            or source_parent.name.startswith("step2_tiff_")
            or source_parent.name.startswith("step3_")
        ):
            source_parent = source_parent.parent
        if source_parent.name.lower().startswith("create_hdri_exported"):
            source_parent = source_parent.parent

        raw_exts = (".raf", ".dng", ".arw", ".cr2", ".cr3", ".nef", ".rw2")
        raw_base = base[:-4] if base.lower().endswith("_raw") else base
        for ext in raw_exts:
            candidates.append(source_parent / f"{base}{ext}")
            candidates.append(source_parent / f"{base}{ext.upper()}")
            candidates.append(source_parent / f"{raw_base}{ext}")
            candidates.append(source_parent / f"{raw_base}{ext.upper()}")

        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def _stage_manual_stitch_inputs(self):
        """DEV manual Step3 staging. Symlinks the two given IDT-applied EXR folders
        (normal bracket + chart bracket) into a convention-correct layout:

            <bracket_parent>/_manual_stitch_<ts>/manual_bracket/step2_exr_nuke/*.exr
            <bracket_parent>/_manual_stitch_<ts>/manual_chart/step2_exr_nuke/*.exr

        so the standard direct-Step3 path recognises footage kinds, pairs chart->bracket,
        and stitches with full accuracy. EXR names already match the ACEScg regex, and
        camera/exposure come from each EXR's embedded source. Returns the staging root."""
        import time

        bracket_dir = self.manual_stitch_bracket_dir
        chart_dir = self.manual_stitch_chart_dir
        if not bracket_dir.is_dir():
            raise RuntimeError(f"Manual bracket フォルダがありません: {bracket_dir}")
        if not chart_dir.is_dir():
            raise RuntimeError(f"Manual chart フォルダがありません: {chart_dir}")

        b_exrs = sorted(p for p in bracket_dir.glob("*.exr") if self._is_acescg_output_name(p.name))
        c_exrs = sorted(p for p in chart_dir.glob("*.exr") if self._is_acescg_output_name(p.name))
        if not b_exrs:
            raise RuntimeError(f"Manual bracket フォルダに ACEScg EXR がありません: {bracket_dir}")
        if not c_exrs:
            raise RuntimeError(f"Manual chart フォルダに ACEScg EXR がありません: {chart_dir}")

        ts = time.strftime("%Y%m%d_%H%M%S")
        # Stage on local disk: the project NAS is CIFS and rejects symlinks (Errno 95).
        # Symlinks here just let Step3 read the real EXRs in place (no multi-GB copy); the
        # small stitched outputs are copied back next to the bracket afterward.
        staged_root = Path(tempfile.mkdtemp(prefix=f"hdri_manual_stitch_{ts}_"))
        # Fixed footage stems (same base) so bracket/chart pair keys match exactly.
        b_stage = staged_root / "manual_bracket" / "step2_exr_nuke"
        c_stage = staged_root / "manual_chart" / "step2_exr_nuke"
        b_stage.mkdir(parents=True, exist_ok=True)
        c_stage.mkdir(parents=True, exist_ok=True)
        for src in b_exrs:
            (b_stage / src.name).symlink_to(src.resolve())
        for src in c_exrs:
            (c_stage / src.name).symlink_to(src.resolve())

        # Camera Model is never in the EXR header (Nuke drops IFD0); recover it from any
        # input whose developed source still exists, else assume X-E5 (the user explicitly
        # provided X-E5 footage). This keeps the chart from being dropped by the CHJ2 filter
        # when its source TIFFs were deleted.
        forced = None
        for src in b_exrs + c_exrs:
            es = self._read_exr_embedded_source(src)
            if es:
                forced = self._detect_camera_model(es)
                if forced:
                    break
        self._manual_stitch_camera = forced or "X-E5"
        self.safe_emit(self.progress_update, f"  camera (forced for staged inputs): {self._manual_stitch_camera}")

        # Final stitched outputs land here, next to the bracket folder (user's choice).
        self._manual_output_dir = bracket_dir.parent / f"_manual_stitch_{ts}"

        self.safe_emit(self.progress_update, "DEV manual stitch: 2フォルダをステージング")
        self.safe_emit(self.progress_update, f"  bracket: {len(b_exrs)} EXR  <- {bracket_dir}")
        self.safe_emit(self.progress_update, f"  chart:   {len(c_exrs)} EXR  <- {chart_dir}")
        self.safe_emit(self.progress_update, f"  staging (local): {staged_root}")
        self.safe_emit(self.progress_update, f"  outputs -> {self._manual_output_dir}")
        return staged_root

    def _collect_manual_stitch_outputs(self, staged_root):
        """Copy the stitched panorama/chart outputs from local staging back to the NAS
        folder next to the bracket, and remove the local staging tree. Returns the list
        of copied destination paths."""
        target = getattr(self, "_manual_output_dir", None)
        copied = []
        if target and staged_root and Path(staged_root).is_dir():
            target = Path(target)
            target.mkdir(parents=True, exist_ok=True)
            for src in sorted(Path(staged_root).rglob("*")):
                # Only the stitch OUTPUTS live under a step3_* dir; the staged input EXRs
                # sit under step2_exr_nuke and must not be copied back.
                if (src.is_file()
                        and src.parent.name.lower().startswith("step3")
                        and src.suffix.lower() in (".exr", ".jpg", ".pts")):
                    # Flatten as <footage>__<name> so bracket/chart outputs don't collide.
                    footage = "bracket" if "manual_bracket" in src.parts else (
                        "chart" if "manual_chart" in src.parts else "out")
                    dst = target / f"{footage}__{src.name}"
                    try:
                        shutil.copy2(src, dst)
                        copied.append(dst)
                    except Exception as exc:
                        self.safe_emit(self.progress_update, f"[WARNING] 出力コピー失敗 {src.name}: {exc}")
        try:
            shutil.rmtree(staged_root, ignore_errors=True)
        except Exception:
            pass
        return copied

    def _resolve_idt_tool(self):
        nuke_exe = None
        if self.idt_nuke_exe and Path(self.idt_nuke_exe).is_file():
            nuke_exe = str(self.idt_nuke_exe)
        elif self.shared_nuke_exe and self.shared_nuke_exe.is_file():
            nuke_exe = str(self.shared_nuke_exe)
        else:
            nuke_versions = self.config.find_nuke_versions()
            _nuke_label, nuke_exe = select_preferred_nuke_version(nuke_versions)

        if nuke_exe:
            return "nuke", nuke_exe
        return "missing_nuke", None

    def _resolve_stitch_nuke_exe(self):
        if self.stitch_nuke_exe and self.stitch_nuke_exe.is_file():
            return str(self.stitch_nuke_exe)
        if self.shared_nuke_exe and self.shared_nuke_exe.is_file():
            return str(self.shared_nuke_exe)
        nuke_versions = self.config.find_nuke_versions()
        _nuke_label, nuke_exe = select_preferred_nuke_version(nuke_versions)
        if nuke_exe:
            return str(nuke_exe)
        return None

    def _run_nuke_merge(self, nuke_exe, output_dir, input_dir=None):
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        input_dir = Path(input_dir) if input_dir else output_dir
        cmd = [
            str(nuke_exe),
            "-t",
            str(self.config.nuke_script),
            str(output_dir),
            str(self.config.nuke_file),
            str(input_dir),
        ]
        env = os.environ.copy()
        qt_vars = [
            k for k in list(env.keys())
            if any(x in k.upper() for x in ["QT_", "PYSIDE", "PYQT", "QML", "QTWEBENGINE", "DISPLAY"])
        ]
        for var in qt_vars:
            env.pop(var, None)
        ocio_vars = [k for k in list(env.keys()) if k.upper() == "OCIO" or k.upper().startswith("OCIO_")]
        for var in ocio_vars:
            env.pop(var, None)

        self.progress_update.emit(f"  Nuke Merge input: {input_dir}")
        self.progress_update.emit(f"  Nuke Merge output: {output_dir}")
        self.progress_update.emit(f"  cmd: {' '.join(cmd)}")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                **no_window_kwargs(),
            )
        except Exception as e:
            self.progress_update.emit(f"  Nuke Merge 実行例外: {e}")
            return False, "Nuke Merge 実行例外"

        def _emit_tail(label, text_value, max_lines=20):
            if not text_value:
                return
            lines = [ln for ln in str(text_value).splitlines() if ln.strip()]
            if not lines:
                return
            self.progress_update.emit(f"  {label} (last {min(max_lines, len(lines))} lines):")
            for ln in lines[-max_lines:]:
                self.progress_update.emit(f"    {ln}")

        _emit_tail("stdout", proc.stdout)
        _emit_tail("stderr", proc.stderr)

        if proc.returncode != 0:
            detail = f"Nuke Merge プロセスが異常終了しました (exit={proc.returncode})"
            self.progress_update.emit(f"  {detail}")
            return False, detail

        # Exit code 0 does not guarantee a merge happened: if no TIFFs were
        # found, Nuke connects no Read nodes and renders nothing, yet still
        # exits cleanly. Treat that as a failure so it isn't reported as ✓.
        if "No .tiff files found" in (proc.stdout or ""):
            detail = f"Nuke Merge: 入力 TIFF が見つかりません（{input_dir}）。出力は生成されていません。"
            self.progress_update.emit(f"  {detail}")
            return False, detail

        return True, ""

    def _derive_final_output_stem(self, normal_exr, sun_exr, output_dir=None):
        output_dir_name = ""
        try:
            if output_dir:
                output_dir_name = str(Path(output_dir).name)
            elif self.final_output_dir:
                output_dir_name = str(Path(self.final_output_dir).name)
        except Exception:
            output_dir_name = ""

        for path_value in (normal_exr, sun_exr):
            stem = self._final_stem_from_image_path(path_value)
            if stem:
                return stem

        # Last-resort naming when only the output folder follows show convention:
        #   CHJ2_0224-1126 or 0224-1126 -> 0224-1126_4k.exr
        if output_dir_name:
            match = re.search(r"(\d{4}-\d{2,4})$", output_dir_name)
            if match:
                return match.group(1)

        return "hdr_sun_merge"

    @staticmethod
    def _final_comp_target_paths(output_dir, stem):
        output_dir = Path(output_dir)
        base = str(stem or "hdr_sun_merge").strip() or "hdr_sun_merge"
        return [
            output_dir / f"{base}_master.exr",
            output_dir / f"{base}_4k.exr",
            output_dir / f"{base}_2k.exr",
            output_dir / f"{base}_1k.exr",
            output_dir / f"{base}_sun_cmp.nk",
        ]

    def _resolve_final_output_stem_without_overwrite(self, output_dir, stem):
        """Return a stem that does not overwrite existing Step4 outputs in output_dir."""
        output_dir = Path(output_dir)
        base = str(stem or "hdr_sun_merge").strip() or "hdr_sun_merge"
        if not any(path.exists() for path in self._final_comp_target_paths(output_dir, base)):
            return base

        idx = 1
        while True:
            candidate = f"{base}_{idx:03d}"
            if not any(path.exists() for path in self._final_comp_target_paths(output_dir, candidate)):
                return candidate
            idx += 1

    def _run_final_hdri_composite(self, nuke_exe, normal_exr, sun_exr, template_path, output_dir):
        base_stem = self._derive_final_output_stem(normal_exr, sun_exr, output_dir)
        output_stem = self._resolve_final_output_stem_without_overwrite(output_dir, base_stem)
        cmd = [
            str(nuke_exe),
            "-t",
            str(self.config.final_hdri_nuke_script),
            str(template_path),
            str(normal_exr),
            str(sun_exr),
            str(output_dir),
        ]
        env = os.environ.copy()
        qt_vars = [
            k for k in list(env.keys())
            if any(x in k.upper() for x in ["QT_", "PYSIDE", "PYQT", "QML", "QTWEBENGINE", "DISPLAY"])
        ]
        for var in qt_vars:
            env.pop(var, None)
        # Pass stem via env to avoid Nuke CLI parsing values like "0224-1126" as frame range.
        env["K_HDRI_FINAL_OUTPUT_STEM"] = output_stem
        env["K_HDRI_FINAL_OCIO_SPACE"] = self.ocio_output_space or "ACEScg"

        self.progress_update.emit(f"  Final comp normal: {normal_exr}")
        self.progress_update.emit(f"  Final comp sun: {sun_exr}")
        self.progress_update.emit(f"  Final comp template: {template_path}")
        self.progress_update.emit(f"  Final comp output: {output_dir}")
        if output_stem != base_stem:
            self.progress_update.emit(
                f"  Final comp stem: {output_stem} (既存ファイル回避: base={base_stem})"
            )
        else:
            self.progress_update.emit(f"  Final comp stem: {output_stem}")
        self.progress_update.emit(f"  cmd: {' '.join(cmd)}")
        logging.info(f"Final comp cmd: {' '.join(cmd)}")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                **no_window_kwargs(),
            )
        except Exception as e:
            self.progress_update.emit(f"  Final comp 実行例外: {e}")
            logging.error(f"Final comp 実行例外 (normal={normal_exr}): {e}")
            return False, "Final comp 実行例外"

        failed = proc.returncode != 0
        for label, text_value in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if not text_value:
                continue
            lines = [ln for ln in str(text_value).splitlines() if ln.strip()]
            if not lines:
                continue
            tail = lines[-20:]
            self.progress_update.emit(f"  {label} (last {len(tail)} lines):")
            for ln in tail:
                self.progress_update.emit(f"    {ln}")
            # On failure, persist the Nuke output to the file log too — otherwise
            # the cause is lost when the (often unattended) GUI window closes,
            # which is exactly what made the 2026-06-13 Step4 failure opaque.
            if failed:
                logging.error(f"Final comp {label} (last {len(tail)} lines) for {normal_exr}:")
                for ln in tail:
                    logging.error(f"    {ln}")

        if failed:
            detail = f"Final comp プロセスが異常終了しました (exit={proc.returncode})"
            self.progress_update.emit(f"  {detail}")
            logging.error(f"{detail} | normal={normal_exr} | sun={sun_exr}")
            return False, detail

        return True, ""

    @staticmethod
    def _metadata_tool_env():
        env = os.environ.copy()
        for key in list(env.keys()):
            if key.upper() == "OCIO" or key.upper().startswith("OCIO_"):
                env.pop(key, None)
        return env

    def _run_oiiotool_image_export(self, input_image, output_path, *, size=None):
        oiiotool = shutil.which("oiiotool")
        if not oiiotool:
            return False, "oiiotool が PATH にありません"

        cmd = [
            oiiotool,
            "--nosoftwareattrib",
            str(input_image),
        ]
        if size:
            cmd.extend(["--resize", size])
        cmd.extend([
            "-d",
            "float",
            "--compression",
            "zip",
            "-o",
            str(output_path),
        ])

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._metadata_tool_env(),
                **no_window_kwargs(),
            )
        except Exception as e:
            return False, f"oiiotool 実行例外: {e}"

        if proc.returncode != 0:
            detail = f"oiiotool プロセスが異常終了しました (exit={proc.returncode})"
            if proc.stderr:
                detail += f": {proc.stderr.strip()}"
            return False, detail
        return True, ""

    def _run_final_panorama_export(self, source_image, output_dir=None):
        source_image = Path(source_image)
        if not source_image.is_file():
            return False, f"panorama source not found: {source_image}", None

        output_dir = Path(output_dir) if output_dir else None
        if not output_dir and self.is_dev_session:
            output_dir = source_image.parent
        if not output_dir:
            output_dir = derive_step4_output_dir_from_normal_exr(source_image)
        if not output_dir:
            output_dir = source_image.parent
        output_dir.mkdir(parents=True, exist_ok=True)

        base_stem = self._derive_final_output_stem(source_image, None, output_dir)
        output_stem = self._resolve_final_output_stem_without_overwrite(output_dir, base_stem)
        targets = {
            "master": (output_dir / f"{output_stem}_master.exr", None),
            "4k": (output_dir / f"{output_stem}_4k.exr", "4096x2048"),
            "2k": (output_dir / f"{output_stem}_2k.exr", "2048x1024"),
            "1k": (output_dir / f"{output_stem}_1k.exr", "1024x512"),
        }

        self.progress_update.emit(f"  Final panorama source: {source_image}")
        self.progress_update.emit(f"  Final panorama output: {output_dir}")
        if output_stem != base_stem:
            self.progress_update.emit(
                f"  Final panorama stem: {output_stem} (既存ファイル回避: base={base_stem})"
            )
        else:
            self.progress_update.emit(f"  Final panorama stem: {output_stem}")

        for label, (target_path, size) in targets.items():
            ok, detail = self._run_oiiotool_image_export(source_image, target_path, size=size)
            if not ok:
                return False, f"{label} export failed: {detail}", output_dir
            self.progress_update.emit(f"  Final panorama {label}: {target_path}")

        return True, "", output_dir

    def _find_existing_tiff(self, raw_path):
        parent_dir = self._develop_anchor_dir(raw_path)
        base_name = "create_hdri_exported"
        export_dirs = [
            p for p in parent_dir.iterdir()
            if p.is_dir() and (p.name == base_name or p.name.startswith(f"{base_name}_"))
        ]
        export_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if not export_dirs:
            export_dirs = [parent_dir / base_name]

        base = build_output_basename(raw_path, self.color_suffix)
        # Prefer the stable Step1 cache (reused across runs) when present.
        cache_dir = self._get_step1_cache_dir(raw_path)
        for candidate_name in (f"{base}.tiff", f"{base}.tif"):
            cached = cache_dir / candidate_name
            if cached.is_file():
                return cached, export_dirs[0]
        for export_dir in export_dirs:
            step1_dir = self._get_step1_export_dir(export_dir)
            search_dirs = [step1_dir, export_dir]
            canon = canonical_raw_stem(raw_path)
            candidates = [
                f"{base}.tiff",
                f"{base}.tif",
                f"{canon}.tiff",
                f"{canon}.tif",
                f"{raw_path.stem}.tiff",
                f"{raw_path.stem}.tif",
            ]
            for search_dir in search_dirs:
                for candidate_name in candidates:
                    candidate = search_dir / candidate_name
                    if candidate.is_file():
                        return candidate, export_dir
        return None, export_dirs[0]

    def _develop_anchor_dir(self, raw_path):
        """Folder to anchor the developed EXPORT output to for this RAW.

        Normally the RAW's own folder. In DxO mode the input DNGs typically sit
        in a subfolder of the shot (e.g. shot/<dxo_export>/DSCF*.dng), but the
        create_hdri_exported output (and its step3_ptgui panorama) must land in
        the shot folder itself — the folder that holds the native RAFs — so the
        canonical structure Step4 pairing and Hdris placement rely on is kept,
        instead of being buried one level deep inside the DNG subfolder.

        Resolves to the nearest ancestor (bounded by the selected input dir)
        that actually contains native RAF/ARW; falls back to the RAW's own
        folder if none is found (e.g. a pure-DNG delivery). Cached per folder.
        """
        raw_path = Path(raw_path)
        own = raw_path.parent
        if not self.dxo_input_mode:
            return own
        cache = self.__dict__.setdefault("_anchor_dir_cache", {})
        if own in cache:
            return cache[own]
        try:
            root = Path(self.dng_dir).resolve()
        except Exception:
            root = None
        anchor = own
        p = own
        for _ in range(8):  # bounded upward walk
            try:
                if any(c.is_file() and c.suffix.lower() in (".raf", ".arw") for c in p.iterdir()):
                    anchor = p
                    break
            except OSError:
                pass
            if (root is not None and p.resolve() == root) or p.parent == p:
                break
            p = p.parent
        cache[own] = anchor
        return anchor

    def _prepare_export_dir(self, directory):
        base_dir = directory / "create_hdri_exported"
        if not base_dir.exists():
            base_dir.mkdir(exist_ok=False)
            return base_dir

        idx = 1
        while True:
            candidate = directory / f"create_hdri_exported_{idx:03d}"
            if not candidate.exists():
                candidate.mkdir(exist_ok=False)
                return candidate
            idx += 1

    def _get_step1_export_dir(self, export_dir):
        return Path(export_dir) / "step1_tiff"

    def _cache_dirname(self, base):
        """Cache dir name for the active develop source.

        DxO-developed and RAF-developed frames share the same canonical stem
        (e.g. DSCF2764.tiff), so without separation a DxO run and a later RAF run
        (or vice versa) would read each other's cached pixels for the same name.
        Give DxO caches a distinct '<base>_dxo' folder so the two never collide.
        """
        return base + ("_dxo" if self.dxo_input_mode else "")

    def _get_step1_cache_dir(self, raw_path):
        """Stable Step1 cache dir, reused across runs. Anchored to the shot folder
        (same as the export dir) so DxO caches don't end up buried in the DNG
        subfolder; the '_dxo' suffix keeps them from colliding with RAF caches."""
        return self._develop_anchor_dir(raw_path) / self._cache_dirname(STEP1_CACHE_DIRNAME)

    @staticmethod
    def _is_step1_cache_path(path):
        return any(p.startswith(STEP1_CACHE_DIRNAME) for p in Path(path).parts)

    @staticmethod
    def _is_cache_path(path):
        parts = Path(path).parts
        return any(
            p.startswith(STEP1_CACHE_DIRNAME) or p.startswith(STEP2_CACHE_DIRNAME)
            for p in parts
        )

    @staticmethod
    def _is_stitched_output_path(path):
        """True if path is a GENERATED Step3/Step4 result (panorama / Nuke merge /
        final composite) living under a create_hdri_exported* dir. These are
        outputs, never valid Step3 INPUTS, so a prior run's results must not be
        re-ingested as fresh input (which would create bogus, metadata-less PTGui
        groups). step1_tiff* and step2_* are intentionally NOT excluded — they are
        legitimate direct inputs for the two-phase Step1→Step3 / Step2→Step3 flows."""
        parts = [str(p).lower() for p in Path(path).parts]
        in_export = any(
            p == "create_hdri_exported" or p.startswith("create_hdri_exported_")
            for p in parts
        )
        if not in_export:
            return False
        return any(p.startswith("step3_") or p.startswith("step4_") for p in parts)

    @staticmethod
    def _is_acescg_output_name(name):
        return bool(_ACESCG_OUTPUT_RE.search(str(name or "")))

    @staticmethod
    def _read_ocio_config_name(path):
        """Best-effort read of an OCIO config's `name:` field (encodes the version,
        e.g. fn-nuke_kassen-config-v1.5.0_aces-v2.0...). Returns None if unreadable."""
        try:
            if not path or not Path(path).is_file():
                return None
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for _ in range(80):
                    line = fh.readline()
                    if not line:
                        break
                    m = re.match(r"\s*name\s*:\s*(\S.*?)\s*$", line)
                    if m:
                        return m.group(1)
        except OSError:
            return None
        return None

    def _get_step2_cache_dir(self, raw_path):
        """Stable Step2 (IDT ACEScg) cache dir, reused across runs. Anchored to the
        shot folder (same as the export dir); '_dxo' suffix avoids RAF collisions."""
        return self._develop_anchor_dir(raw_path) / self._cache_dirname(STEP2_CACHE_DIRNAME)

    def _idt_output_basename(self, stem, output_format, output_bit_depth):
        """Step2 output filename, encoding format + bit depth:
        <stem>_ACEScg[_<look>]_<NN>bit.<ext>. The optional look token (e.g. _no_filter)
        is present when an OCIO override IDT is active so the two looks never share a
        Step2 cache entry or output name."""
        depth = str(output_bit_depth or "16").strip()
        look = getattr(self, "idt_output_name_suffix", "") or ""
        look_tag = f"_{look}" if look else ""
        return f"{stem}_ACEScg{look_tag}_{depth}bit{self._idt_output_suffix_for(output_format)}"

    def _cached_step2_output(self, raw_path, source_tiff, output_format, output_bit_depth):
        """Return an up-to-date cached Step2 ACEScg output for this RAW, or None.

        The filename encodes format + bit depth, so a cache hit only occurs when both
        match. Valid when the cached file exists, is non-empty, and is at least as new
        as BOTH its Step1 TIFF source AND the OCIO/IDT config — so swapping the OCIO
        config (e.g. the v1.4.0beta -> v1.5.0 ACES2.0 migration) invalidates every
        Step2 cache instead of silently reusing IDT output from the old config.
        """
        cache = self._get_step2_cache_dir(raw_path) / self._idt_output_basename(
            canonical_raw_stem(raw_path), output_format, output_bit_depth
        )
        try:
            src = Path(source_tiff) if source_tiff else None
            src_mtime = src.stat().st_mtime if src and src.is_file() else 0.0
            ocio_mtime = 0.0
            if self.idt_ocio_config_path and self.idt_ocio_config_path.is_file():
                ocio_mtime = self.idt_ocio_config_path.stat().st_mtime
            min_valid = max(src_mtime, ocio_mtime)
            if cache.is_file() and cache.stat().st_size > 0 and cache.stat().st_mtime >= min_valid:
                return cache
        except OSError:
            return None
        return None

    def _cached_step1_tiff(self, raw_path, color_suffix):
        """Return an up-to-date cached Step1 TIFF for this RAW, or None.

        Valid when the cached TIFF exists, is non-empty, and is at least as new as
        the source RAW (so a re-shot/replaced RAW invalidates the cache).
        """
        raw_path = Path(raw_path)
        cached = self._get_step1_cache_dir(raw_path) / f"{build_output_basename(raw_path, color_suffix)}.tiff"
        try:
            if cached.is_file() and cached.stat().st_size > 0 and cached.stat().st_mtime >= raw_path.stat().st_mtime:
                return cached
        except OSError:
            return None
        return None

    def _get_step2_export_dir(self, export_dir, idt_tool=None, output_format=None):
        suffix = self._get_step2_export_suffix(idt_tool)
        fmt = str(output_format or self.idt_output_format or "exr").strip().lower()
        format_prefix = "tiff" if fmt == "tiff" else "exr"
        return Path(export_dir) / f"step2_{format_prefix}_{suffix}"

    def _prepare_step2_export_dir(self, export_dir, idt_tool=None, output_format=None):
        """Create a new Step2 directory for this run to avoid overwriting prior outputs."""
        base_dir = self._get_step2_export_dir(export_dir, idt_tool, output_format=output_format)
        if not base_dir.exists():
            base_dir.mkdir(parents=True, exist_ok=False)
            return base_dir

        idx = 1
        while True:
            candidate = base_dir.parent / f"{base_dir.name}_{idx:03d}"
            if not candidate.exists():
                candidate.mkdir(parents=True, exist_ok=False)
                return candidate
            idx += 1

    def _find_latest_step2_export_dir(self, export_dir, idt_tool=None, output_format=None):
        """Find the newest matching Step2 directory for current output format."""
        export_root = self._normalize_export_root(export_dir)
        export_root = Path(export_root)
        if not export_root.is_dir():
            return None

        fmt = str(output_format or self.idt_output_format or "exr").strip().lower()
        format_prefix = "tiff" if fmt == "tiff" else "exr"
        required_prefix = f"step2_{format_prefix}_"
        exact_name = None
        if idt_tool:
            exact_name = self._get_step2_export_dir(export_root, idt_tool, output_format=fmt).name

        candidates = []
        for child in export_root.iterdir():
            if not child.is_dir():
                continue
            name = child.name
            if exact_name:
                if name == exact_name or name.startswith(f"{exact_name}_"):
                    candidates.append(child)
                continue
            if name.startswith(required_prefix):
                candidates.append(child)

        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0]

    def _get_step2_export_suffix(self, idt_tool=None):
        name = (idt_tool or "").strip().lower()
        suffix_map = {
            "nuke": "nuke",
        }
        if name in suffix_map:
            return suffix_map[name]
        return "default"

    def _get_step3_export_dir(self, export_dir, stitch_engine=None):
        root_dir = self._normalize_export_root(export_dir)
        engine = (stitch_engine or self.stitch_engine or "ptgui").strip().lower()
        if engine == "nuke_merge":
            return Path(root_dir) / "step3_nuke_merge"
        return Path(root_dir) / "step3_ptgui"

    def _prepare_step3_export_dir(self, export_dir, stitch_engine=None):
        """Create a new Step3 directory for direct Step3 runs when prior outputs exist."""
        base_dir = self._get_step3_export_dir(export_dir, stitch_engine)
        if not base_dir.exists():
            base_dir.mkdir(parents=True, exist_ok=False)
            return base_dir

        try:
            has_existing_outputs = any(base_dir.iterdir())
        except Exception:
            has_existing_outputs = True

        if not has_existing_outputs:
            return base_dir

        idx = 1
        while True:
            candidate = base_dir.parent / f"{base_dir.name}_{idx:03d}"
            if not candidate.exists():
                candidate.mkdir(parents=True, exist_ok=False)
                return candidate
            idx += 1

    def _normalize_export_root(self, path_value):
        path = Path(path_value)
        if (
            self._is_step1_tiff_dir_name(path.name)
            or path.name.startswith("step2_exr_")
            or path.name.startswith("step2_tiff_")
            or path.name.startswith("step3_")
        ):
            parent = path.parent
            if parent.name == "create_hdri_exported" or parent.name.startswith("create_hdri_exported_"):
                return parent
        return path

    def _delete_caches(self, source_dirs):
        """Delete the Step1 + Step2 cache folders for the given source dirs.

        Returns the number of cache folders removed.
        """
        removed = 0
        seen = set()
        for source_dir in source_dirs:
            # Remove both native ('<base>') and DxO ('<base>_dxo') cache variants.
            for name in (
                STEP1_CACHE_DIRNAME, STEP1_CACHE_DIRNAME + "_dxo",
                STEP2_CACHE_DIRNAME, STEP2_CACHE_DIRNAME + "_dxo",
            ):
                cache_dir = Path(source_dir) / name
                if cache_dir in seen:
                    continue
                seen.add(cache_dir)
                if not cache_dir.is_dir():
                    continue
                try:
                    shutil.rmtree(cache_dir)
                    removed += 1
                    self.progress_update.emit(f"  キャッシュ削除: {cache_dir}")
                except Exception as e:
                    self.progress_update.emit(f"  キャッシュ削除失敗: {cache_dir} ({e})")
        return removed

    def _delete_step1_outputs(self, raw_items):
        deleted_files = []
        seen = set()
        for _raw_path, tiff_path, _export_dir in raw_items:
            tiff_path = Path(tiff_path)
            if not self._is_step1_tiff_dir_name(tiff_path.parent.name):
                continue
            if tiff_path in seen:
                continue
            seen.add(tiff_path)
            if not tiff_path.is_file():
                continue
            try:
                tiff_path.unlink()
                deleted_files.append(tiff_path)
            except Exception as e:
                self.progress_update.emit(f"  Step1削除失敗: {tiff_path.name} ({e})")

        cleaned_dirs = set()
        for deleted_path in deleted_files:
            parent = deleted_path.parent
            if parent in cleaned_dirs:
                continue
            cleaned_dirs.add(parent)
            try:
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    self.progress_update.emit(f"  空のStep1フォルダを削除: {parent}")
            except Exception:
                pass

        return deleted_files

    @staticmethod
    def _next_available_output_path(path_obj):
        path = Path(path_obj)
        if not path.exists():
            return path
        stem = path.stem
        suffix = path.suffix
        idx = 1
        while True:
            candidate = path.with_name(f"{stem}_{idx:03d}{suffix}")
            if not candidate.exists():
                return candidate
            idx += 1

    def _derive_chart_output_stem_from_paths(self, paths):
        preferred = None
        fallback = None
        for raw_path in paths:
            scoped_stem = self._final_stem_from_image_path(raw_path)
            if scoped_stem:
                if self._footage_part_kind(scoped_stem) == "chart":
                    preferred = scoped_stem
                    break
                if fallback is None:
                    fallback = scoped_stem

            path_obj = Path(raw_path)
            candidates = [path_obj.stem]
            for parent in path_obj.parents:
                if parent.name:
                    candidates.append(parent.name)
            for candidate in candidates:
                text = str(candidate).strip()
                if not text:
                    continue
                if re.match(r"^\d{8}_\d{4}_.+", text):
                    if self._footage_part_kind(text) == "chart":
                        preferred = text
                        break
                    if fallback is None:
                        fallback = text
            if preferred:
                break

        if preferred:
            return preferred
        if fallback:
            return fallback if self._footage_part_kind(fallback) == "chart" else f"{fallback}_chart"
        return "chart"

    def _cleanup_chart_ptgui_side_outputs(self, export_dir):
        export_dir = Path(export_dir)
        if not export_dir.is_dir():
            return
        remove_exts = {".pts", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
        removed = 0
        for item in sorted(export_dir.iterdir(), key=lambda p: p.name.lower()):
            if not item.is_file():
                continue
            suffix = item.suffix.lower()
            name_lower = item.name.lower()
            should_remove = suffix in remove_exts or ("ldr" in name_lower and suffix != ".exr")
            if not should_remove:
                continue
            try:
                item.unlink()
                removed += 1
                self.progress_update.emit(f"  chart cleanup: 削除 {item.name}")
            except Exception as e:
                self.progress_update.emit(f"  chart cleanup: 削除失敗 {item.name} ({e})")
        if removed:
            self.progress_update.emit(f"  chart cleanup: {removed} 件を削除")

    def _relocate_chart_step3_exr(self, export_dir, inputs_sorted, pre_existing_exr_names):
        export_dir = Path(export_dir)
        candidates = []
        for p in sorted(export_dir.glob("*.exr"), key=lambda x: x.stat().st_mtime, reverse=True):
            if pre_existing_exr_names and p.name in pre_existing_exr_names:
                continue
            candidates.append(p)
        if not candidates:
            candidates = sorted(export_dir.glob("*.exr"), key=lambda x: x.stat().st_mtime, reverse=True)
        if not candidates:
            self.progress_update.emit("  chart output: EXR が見つからないため移動をスキップ")
            self._cleanup_chart_ptgui_side_outputs(export_dir)
            return None

        source_exr = candidates[0]
        target_dir = derive_step4_output_dir_from_normal_exr(source_exr)
        if not target_dir:
            for p in inputs_sorted:
                target_dir = derive_step4_output_dir_from_normal_exr(p)
                if target_dir:
                    break
        if not target_dir:
            self.progress_update.emit("  chart output: K_SHOW/Hdris への出力先解析に失敗したため移動をスキップ")
            self._cleanup_chart_ptgui_side_outputs(export_dir)
            return None

        target_dir = Path(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        stem = self._derive_chart_output_stem_from_paths([source_exr, *inputs_sorted])
        # Tag the output with the originating chart index (chart01/chart02/...) so
        # multiple charts of the same shot produce distinct names instead of
        # `_chart.exr` / `_chart_001.exr`, which read like reruns of one stitch.
        chart_tag = self._chart_tag_from_path(export_dir)
        if chart_tag and chart_tag != "chart" and stem.lower().endswith("_chart"):
            stem = f"{stem[:-len('_chart')]}_{chart_tag}"
        target_exr = self._next_available_output_path(target_dir / f"{stem}.exr")
        try:
            shutil.move(str(source_exr), str(target_exr))
            self.progress_update.emit(f"  chart output: {source_exr.name} -> {target_exr}")
        except Exception as e:
            self.progress_update.emit(f"  chart output: 移動失敗 {source_exr.name} ({e})")
            self._cleanup_chart_ptgui_side_outputs(export_dir)
            return None

        self._cleanup_chart_ptgui_side_outputs(export_dir)
        return target_exr

    @staticmethod
    def _step3_batch_dir_from_exr(exr_path):
        path = Path(exr_path)
        current = path.parent
        while True:
            name = current.name.lower()
            if name.startswith("create_hdri_exported"):
                return current.parent
            if current.parent == current:
                return path.parent
            current = current.parent

    @staticmethod
    def _parts_after_hdr(path_value):
        path = Path(path_value)
        parts = list(path.parts)
        lower_parts = [str(p).lower() for p in parts]
        if "hdr" in lower_parts:
            idx = lower_parts.index("hdr")
            trimmed = parts[idx + 1:]
            if trimmed:
                return trimmed
        return parts

    @staticmethod
    def _normalize_pair_part(part_text):
        text = str(part_text)
        if re.search(r"_bracket_sun\d*$", text, flags=re.IGNORECASE):
            return re.sub(r"_sun(\d*)$", r"\1", text, flags=re.IGNORECASE)
        if re.search(r"_sun\d*$", text, flags=re.IGNORECASE):
            return re.sub(r"_sun(\d*)$", r"\1", text, flags=re.IGNORECASE)
        return text

    @staticmethod
    def _classify_bracket_pair_role(path_value):
        parts = [str(p) for p in Path(path_value).parts]
        if any(WorkerThread._footage_part_kind(part) == "bracket_sun" for part in parts):
            return "sun"
        if any(WorkerThread._footage_part_kind(part) == "bracket" for part in parts):
            return "normal"
        return None

    def _build_auto_pair_key(self, exr_path):
        batch_dir = self._step3_batch_dir_from_exr(exr_path)
        key = self._build_chart_pair_key(batch_dir)
        return key or str(batch_dir)

    def _is_final_panorama_source(self, exr_path):
        batch_dir = self._step3_batch_dir_from_exr(exr_path)
        if self._is_chart_footage_path(batch_dir) or self._is_chart_footage_path(exr_path):
            return False
        role = self._classify_bracket_pair_role(batch_dir) or self._classify_bracket_pair_role(exr_path)
        return role != "sun"

    def _find_latest_step3_exr_candidates(self, step3_dirs=None, suffixes=(".exr",)):
        suffix_set = {str(s).lower() for s in (suffixes or (".exr",))}
        candidates = []
        if step3_dirs is None:
            scan_dirs = sorted(self.dng_dir.rglob("step3_ptgui*"), key=lambda p: str(p))
        else:
            seen = set()
            scan_dirs = []
            for p in step3_dirs:
                path_obj = Path(p)
                key = str(path_obj)
                if key in seen:
                    continue
                seen.add(key)
                scan_dirs.append(path_obj)
            scan_dirs.sort(key=lambda p: str(p))

        for step3_dir in scan_dirs:
            if not step3_dir.is_dir():
                continue
            image_files = sorted(
                [p for p in step3_dir.iterdir() if p.is_file() and p.suffix.lower() in suffix_set],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if image_files:
                candidates.append(image_files[0])
        return candidates

    def _run_auto_chj2_final_composite(self, step3_dirs=None, chart_status_by_key=None):
        nuke_exe = self._resolve_stitch_nuke_exe()

        self._emit_log_divider("Step 4/4: CHJ2 auto final composite 開始")
        if nuke_exe:
            self.progress_update.emit(f"  Step4 Nuke executable: {nuke_exe}")
        else:
            self.progress_update.emit("  Step4 Nuke executable: not found (sun composite pairs will fail)")
        if self.final_template_path and self.final_template_path.is_file():
            self.progress_update.emit(f"  Step4 template: {self.final_template_path}")
        else:
            self.progress_update.emit("  Step4 template: not set/found (normal-only panorama export can still run)")
        if step3_dirs is not None:
            self.progress_update.emit("  Step4 auto source: この実行で生成した Step3 出力のみを対象にします")
        exr_candidates = self._find_latest_step3_exr_candidates(
            step3_dirs=step3_dirs,
            suffixes=(".exr", ".tif", ".tiff"),
        )
        chart_status_by_key = chart_status_by_key or {}
        if not exr_candidates:
            if step3_dirs is not None:
                return False, "Step 4(auto) failed: この実行で生成した step3_ptgui の画像が見つかりません。", None
            return False, "Step 4(auto) failed: step3_ptgui の画像が見つかりません。", None

        pairs = {}
        single_panoramas = {}
        ignored_non_bracket = 0
        for exr_path in exr_candidates:
            batch_dir = self._step3_batch_dir_from_exr(exr_path)
            role = self._classify_bracket_pair_role(batch_dir) or self._classify_bracket_pair_role(exr_path)
            key = self._build_auto_pair_key(exr_path)
            if self._is_chart_footage_path(batch_dir) or self._is_chart_footage_path(exr_path):
                ignored_non_bracket += 1
                continue
            if role not in ("normal", "sun"):
                prev = single_panoramas.get(key)
                if (not prev) or exr_path.stat().st_mtime >= prev.stat().st_mtime:
                    single_panoramas[key] = exr_path
                continue
            if role == "normal":
                prev = single_panoramas.get(key)
                if (not prev) or exr_path.stat().st_mtime >= prev.stat().st_mtime:
                    single_panoramas[key] = exr_path
            slot = pairs.setdefault(key, {"normal": None, "sun": None})
            prev = slot.get(role)
            if (not prev) or exr_path.stat().st_mtime >= prev.stat().st_mtime:
                slot[role] = exr_path

        if not pairs and not single_panoramas:
            report_path = None
            fallback_bucket = derive_sequence_bucket_from_path(exr_candidates[0]) if exr_candidates else None
            dev_report_dir = self._dev_report_dir_for_paths(exr_candidates[0] if exr_candidates else None)
            report_entries = []
            for key in sorted(chart_status_by_key.keys()):
                chart_stitch, chart_detail = self._format_chart_report_status(chart_status_by_key.get(key))
                report_entries.append({
                    "pair_key": key,
                    "sequence_bucket": derive_sequence_bucket_from_path(key) or fallback_bucket,
                    "tree": self._format_report_tree_from_key(key),
                    "normal_exr": "",
                    "sun_exr": "",
                    "chart_stitch": chart_stitch,
                    "chart_detail": chart_detail,
                    "final_status": "NO_PAIR",
                    "detail": "_bracket / _bracket_sun の Step3 EXR ペアが見つかりません" + (f" | chart: {chart_detail}" if chart_detail else ""),
                    "output_dir": "",
                    "report_dir": dev_report_dir,
                })
            if not report_entries:
                report_entries.append({
                    "pair_key": "",
                    "sequence_bucket": fallback_bucket,
                    "tree": "(no _bracket/_bracket_sun pair found)",
                    "normal_exr": "",
                    "sun_exr": "",
                    "chart_stitch": "NO _chart",
                    "chart_detail": "",
                    "final_status": "NO_PAIR",
                    "detail": "_bracket / _bracket_sun の Step3 EXR ペアが見つかりません",
                    "output_dir": "",
                    "report_dir": dev_report_dir,
                })
            report_path = self._write_shot_reports(
                report_entries,
                fallback_dir=derive_hdri_root_dir() or self.dng_dir,
            )
            return False, "Step 4(auto) failed: final export 対象の Step3 画像が見つかりません。", report_path

        if ignored_non_bracket > 0:
            self.progress_update.emit(
                f"  auto pair: non-bracket Step3 EXR を {ignored_non_bracket} 件スキップしました"
            )

        report_entries = []
        composed_count = 0
        skipped_count = 0
        failed_count = 0
        report_dir = None

        for key in sorted(set(pairs.keys()) | set(single_panoramas.keys()) | set(chart_status_by_key.keys())):
            pair_slot = pairs.get(key, {})
            normal_exr = pair_slot.get("normal") or single_panoramas.get(key)
            sun_exr = pair_slot.get("sun")
            sequence_bucket = (
                derive_sequence_bucket_from_path(normal_exr)
                or derive_sequence_bucket_from_path(sun_exr)
                or derive_sequence_bucket_from_path(key)
            )
            tree_text = self._format_report_tree_from_key(key)
            chart_stitch, chart_detail = self._format_chart_report_status(chart_status_by_key.get(key))
            if not normal_exr:
                skipped_count += 1
                dev_report_dir = self._dev_report_dir_for_paths(normal_exr, sun_exr, key)
                report_entries.append({
                    "pair_key": key,
                    "sequence_bucket": sequence_bucket,
                    "tree": tree_text,
                    "normal_exr": self._compact_report_path(normal_exr),
                    "sun_exr": self._compact_report_path(sun_exr),
                    "chart_stitch": chart_stitch,
                    "chart_detail": chart_detail,
                    "final_status": "SKIPPED",
                    "detail": "normal panorama が見つからないため未実行" + (f" | chart: {chart_detail}" if chart_detail else ""),
                    "output_dir": "",
                    "report_dir": dev_report_dir,
                })
                continue

            if self.is_dev_session:
                # DEV: keep outputs beside the Step3 source, never push to K_SHOW/Hdris.
                output_dir = normal_exr.parent
            else:
                output_dir = derive_step4_output_dir_from_normal_exr(normal_exr)
                if not output_dir:
                    output_dir = normal_exr.parent
            output_dir = Path(output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            report_dir = report_dir or output_dir

            if sun_exr:
                if not nuke_exe:
                    ok, detail = False, "Nuke 実行ファイルが見つかりません"
                elif not self.config.final_hdri_nuke_script.is_file():
                    ok, detail = False, f"script not found: {self.config.final_hdri_nuke_script}"
                elif not self.final_template_path or not self.final_template_path.is_file():
                    ok, detail = False, f"template not found: {self.final_template_path}"
                else:
                    self.progress_update.emit(f"  auto pair: {key}")
                    ok, detail = self._run_final_hdri_composite(
                        nuke_exe,
                        normal_exr,
                        sun_exr,
                        self.final_template_path,
                        output_dir,
                    )
            else:
                self.progress_update.emit(f"  auto normal-only export: {key}")
                ok, detail, output_dir = self._run_final_panorama_export(normal_exr, output_dir)
            if ok:
                composed_count += 1
                logging.info(f"Step4 shot COMPOSED: {key} -> {self._compact_report_path(output_dir)}")
                dev_report_dir = self._dev_report_dir_for_paths(normal_exr, sun_exr)
                report_entries.append({
                    "pair_key": key,
                    "sequence_bucket": sequence_bucket,
                    "tree": tree_text,
                    "normal_exr": self._compact_report_path(normal_exr),
                    "sun_exr": self._compact_report_path(sun_exr),
                    "chart_stitch": chart_stitch,
                    "chart_detail": chart_detail,
                    "final_status": "COMPOSED",
                    "detail": "" if sun_exr else "normal-only panorama export",
                    "output_dir": self._compact_report_path(output_dir),
                    "report_dir": dev_report_dir,
                })
            else:
                failed_count += 1
                logging.error(f"Step4 shot FAILED: {key} | {detail}")
                dev_report_dir = self._dev_report_dir_for_paths(normal_exr, sun_exr)
                report_entries.append({
                    "pair_key": key,
                    "sequence_bucket": sequence_bucket,
                    "tree": tree_text,
                    "normal_exr": self._compact_report_path(normal_exr),
                    "sun_exr": self._compact_report_path(sun_exr),
                    "chart_stitch": chart_stitch,
                    "chart_detail": chart_detail,
                    "final_status": "FAILED",
                    "detail": detail + (f" | chart: {chart_detail}" if chart_detail else ""),
                    "output_dir": self._compact_report_path(output_dir),
                    "report_dir": dev_report_dir,
                })

        report_path = self._write_shot_reports(
            report_entries,
            fallback_dir=(derive_hdri_root_dir() or report_dir or self.dng_dir),
        )

        if failed_count > 0:
            msg = (
                f"Step 4(auto) completed with failures: composed={composed_count}, "
                f"skipped={skipped_count}, failed={failed_count}"
            )
            self._emit_progress_log(f"  {msg}")
            return False, msg, report_path

        msg = (
            f"Step 4(auto) completed: composed={composed_count}, "
            f"skipped={skipped_count}, failed={failed_count}"
        )
        if report_path:
            self._emit_progress_log(f"  Step 4(auto) report: {report_path}")
        else:
            self._emit_progress_log("  Step 4(auto) report: skipped for success-only result.")
        self._emit_progress_log(f"  {msg}")
        return True, msg, report_path

    def run(self):
        """Execute the HDRI creation process."""
        try:
            # Ensure Qt signals work properly in thread
            import time
            time.sleep(0.1)

            if self.run_step4 and (not self.auto_step4_chj2):
                if not self.final_normal_exr or not self.final_normal_exr.is_file():
                    self.safe_emit(self.finished, False, f"Step 4 failed: normal EXR not found: {self.final_normal_exr}")
                    return
                output_dir = self.final_output_dir
                if not output_dir:
                    derived_output_dir = derive_step4_output_dir_from_normal_exr(self.final_normal_exr)
                    if derived_output_dir:
                        output_dir = derived_output_dir
                        self.safe_emit(self.progress_update, f"  Step4 default output: {output_dir}")
                    else:
                        normal_parent = self.final_normal_exr.parent
                        if normal_parent.name == "step3_ptgui":
                            output_dir = normal_parent.parent / "step4_nuke_finalize"
                        else:
                            output_dir = normal_parent / "step4_nuke_finalize"
                output_dir.mkdir(parents=True, exist_ok=True)
                if self.final_sun_exr and self.final_sun_exr.is_file():
                    nuke_exe = self._resolve_stitch_nuke_exe()
                    if not nuke_exe:
                        self.safe_emit(self.finished, False, "Step 4 failed: Nuke 実行ファイルが見つかりません。")
                        return
                    self.safe_emit(self.progress_update, f"  Step4 Nuke executable: {nuke_exe}")
                    if not self.config.final_hdri_nuke_script.is_file():
                        self.safe_emit(self.finished, False, f"Step 4 failed: script not found: {self.config.final_hdri_nuke_script}")
                        return
                    if not self.final_template_path or not self.final_template_path.is_file():
                        self.safe_emit(self.finished, False, f"Step 4 failed: template not found: {self.final_template_path}")
                        return
                    self.safe_emit(self.progress_update, "\nStep 4: Final HDRI Composite 開始")
                    ok, detail = self._run_final_hdri_composite(
                        nuke_exe,
                        self.final_normal_exr,
                        self.final_sun_exr,
                        self.final_template_path,
                        output_dir,
                    )
                else:
                    self.safe_emit(self.progress_update, "\nStep 4: Final Panorama Export 開始（sunなし）")
                    ok, detail, output_dir = self._run_final_panorama_export(self.final_normal_exr, output_dir)
                if not ok:
                    self.safe_emit(self.finished, False, f"Step 4 failed: {detail}")
                    return
                self.safe_emit(self.finished, True, f"Step 4 完了\n出力: {output_dir}")
                return

            # DEV manual Step3: two explicit EXR folders (bracket + chart) whose names don't
            # follow the _bracket/_chart convention. Stage them into a convention-correct
            # symlink layout so the standard direct-Step3 pairing + stitch run unchanged.
            if self.manual_stitch_bracket_dir and self.manual_stitch_chart_dir:
                staged_root = self._stage_manual_stitch_inputs()
                self._manual_staged_root = staged_root
                self.dng_dir = staged_root
                self.run_step1 = False
                self.run_step2 = False
                self.run_step3 = True
                self.idt_mode = False

            # Scan input files from the shared input folder
            self.safe_emit(self.progress_update, f"入力フォルダ: {self.dng_dir}")
            self._check_abort()
            # Input extension selection:
            # - DxO mode ON  -> develop only DxO linear DNGs (ignore .raf/.arw).
            # - CHJ2 + DxO OFF -> develop only native RAF/ARW; in CHJ2 the only DNGs
            #   are DxO output, so excluding .dng here prevents a parent-folder batch
            #   from double-developing both the RAF and its DxO DNG.
            # - other shows (COMMON/None) -> unchanged; .dng kept (THETA Z1 raw input).
            if self.dxo_input_mode:
                raw_exts = {".dng"}
                self.safe_emit(self.progress_update, "DxO mode: .dng のみを現像対象にします（.raf/.arw を無視）")
            elif self.chj2_mode:
                raw_exts = {".raf", ".arw"}
                self.safe_emit(self.progress_update, "CHJ2 (DxO mode off): RAF/ARW のみを現像対象にします（.dng は DxO 出力のため無視）")
            else:
                raw_exts = {".dng", ".raf", ".arw"}
            raw_files = [f for f in self.dng_dir.rglob("*") if f.suffix.lower() in raw_exts and not self._is_cache_path(f) and not self._is_stitched_output_path(f)]
            tiff_files = [f for f in self.dng_dir.rglob("*") if f.suffix.lower() in (".tif", ".tiff") and not self._is_cache_path(f) and not self._is_stitched_output_path(f)]
            exr_files = [f for f in self.dng_dir.rglob("*") if f.suffix.lower() == ".exr" and not self._is_cache_path(f) and not self._is_stitched_output_path(f)]
            allow_direct_step3 = self.run_step3 and not (self.run_step1 or self.run_step2)
            allow_direct_step2_idt = self.run_step2 and self.idt_mode and (not self.run_step1)

            self._emit_file_preview("RAW候補", sorted(raw_files))
            self._emit_file_preview("TIFF候補", sorted(tiff_files))
            self._emit_file_preview("EXR候補", sorted(exr_files))

            if not raw_files:
                if allow_direct_step3 or allow_direct_step2_idt:
                    pass
                else:
                    self.safe_emit(self.finished, False, f"Step 1/2 用のRAWが見つかりません: {self.dng_dir}")
                    return

            if raw_files:
                self.safe_emit(self.progress_update, f"RAWファイル数（Step1/2用）: {len(raw_files)}")

            processed_dirs = {}
            raw_items = []
            step2_run_export_dirs = {}
            step2_outputs_by_source = {}
            current_step3_export_dirs = set()
            direct_step3_exrs = {}
            direct_step3_acescg_tiffs = {}
            direct_step2_tiffs = {}
            direct_step3_rec2020_tiffs = {}
            direct_step3_step1_inputs = {}
            direct_step3_theta_dngs = {}
            if allow_direct_step3:
                acescg_exrs = sorted(
                    [f for f in exr_files if self._is_acescg_output_name(f.name)],
                    key=lambda p: str(p),
                )
                for exr_path in acescg_exrs:
                    direct_step3_exrs.setdefault(exr_path.parent, []).append(exr_path)
                acescg_tiffs = sorted(
                    [f for f in tiff_files if self._is_acescg_output_name(f.name)],
                    key=lambda p: str(p),
                )
                for tiff_path in acescg_tiffs:
                    direct_step3_acescg_tiffs.setdefault(tiff_path.parent, []).append(tiff_path)
                rec2020_tiffs = sorted(
                    [f for f in tiff_files if f.stem.lower().endswith("_rec2020")],
                    key=lambda p: str(p),
                )
                for tiff_path in rec2020_tiffs:
                    direct_step3_rec2020_tiffs.setdefault(tiff_path.parent, []).append(tiff_path)
                step1_inputs = sorted(
                    [
                        f for f in (tiff_files + exr_files)
                        if self._is_step1_tiff_dir_name(f.parent.name)
                    ],
                    key=lambda p: str(p),
                )
                for image_path in step1_inputs:
                    direct_step3_step1_inputs.setdefault(image_path.parent, []).append(image_path)
                # Only genuine THETA Z1 raw DNGs go to the Step3-only direct-to-PTGui
                # path. Filter by camera model so X-E5 DxO PureRAW linear DNGs (Model
                # X-E5) are NOT misrouted as THETA raw (they need Step1+IDT first).
                theta_raw_dngs = sorted(
                    [
                        f for f in raw_files
                        if f.suffix.lower() == ".dng"
                        and self._is_theta_z1_camera_model(
                            self._normalize_camera_model(self._detect_camera_model(f))
                        )
                    ],
                    key=lambda p: str(p),
                )
                for dng_path in theta_raw_dngs:
                    direct_step3_theta_dngs.setdefault(dng_path.parent, []).append(dng_path)
            if allow_direct_step2_idt:
                direct_tiffs = sorted(tiff_files, key=lambda p: str(p))
                for tiff_path in direct_tiffs:
                    direct_step2_tiffs.setdefault(tiff_path.parent, []).append(tiff_path)
            if not (self.run_step1 or self.run_step2 or self.run_step3):
                self.finished.emit(False, "実行ステップが選択されていません。")
                return

            if self.run_step1:
                # Stage 1: RAW -> TIFF
                self._emit_log_divider("Step 1/3: 現像（RAW→TIFF）開始")
                for i, raw_path in enumerate(raw_files, 1):
                    self._check_abort()
                    directory = self._develop_anchor_dir(raw_path)
                    export_dir = processed_dirs.get(directory)
                    if export_dir is None:
                        export_dir = self._prepare_export_dir(directory)
                        processed_dirs[directory] = export_dir

                    if self.idt_mode or self.workflow != "darktable":
                        camera_model = self._detect_camera_model(raw_path)
                        is_theta_z1 = self._normalize_camera_model(camera_model) in {"RICOH THETA Z1", "THETA Z1"}
                        libraw_color_suffix = "rec2020" if is_theta_z1 else self.color_suffix
                        step1_out_dir = (
                            self._get_step1_cache_dir(raw_path) if self.cache_mode
                            else self._get_step1_export_dir(export_dir)
                        )
                        cached_tiff = (
                            self._cached_step1_tiff(raw_path, libraw_color_suffix)
                            if self.cache_mode else None
                        )
                        if cached_tiff is not None:
                            final_tiff = cached_tiff
                            self.progress_update.emit(
                                f"[{i}/{len(raw_files)}] Step1 キャッシュ再利用: {raw_path.name} → {cached_tiff.name}"
                            )
                        else:
                            self.progress_update.emit(f"[{i}/{len(raw_files)}] Converting: {raw_path.name}")
                            if is_theta_z1:
                                self.progress_update.emit(
                                    "  THETA Z1 検出: Step1 は -o 5 / gamma 2.4-12.92 で TIFF 出力します（_rec2020 suffix）"
                                )
                            final_tiff = process_with_libraw(
                                self.config,
                                raw_path,
                                step1_out_dir,
                                libraw_color_suffix,
                                idt_mode=self.idt_mode,
                                camera_model=camera_model,
                                should_abort=self.is_aborted,
                            )
                            if final_tiff:
                                self.progress_update.emit(f"  EXIF コピー: {raw_path.name} → {final_tiff.name}")
                                run_exiftool(self.config, raw_path, final_tiff)
                    else:
                        self.progress_update.emit(f"[{i}/{len(raw_files)}] Converting: {raw_path.name}")
                        final_tiff = process_with_darktable(
                            self.config,
                            raw_path,
                            self._get_step1_export_dir(export_dir),
                            color_suffix=self.color_suffix,
                            should_abort=self.is_aborted,
                            warn_callback=self._emit_darktable_unc_warning_once,
                        )

                    if not final_tiff:
                        if self.is_aborted():
                            raise InterruptedError("Cancelled by user")
                        # A single undecodable RAW (corrupt/truncated DxO export,
                        # unsupported encoding) must not sink the whole batch. Skip it
                        # and continue; the affected bracket becomes short and is handled
                        # downstream (proceeds + noted). Surfaced in the report.
                        detail = f"Step1 TIFF変換に失敗（破損/未対応の可能性）: {raw_path.name}"
                        self._emit_progress_log(f"  ⚠ {detail} — このフレームをスキップして続行します")
                        self._skipped_inputs.append((str(raw_path), detail))
                        continue

                    raw_items.append((raw_path, final_tiff, export_dir))
                    self.progress_update.emit(f"✓ Step1作成: {raw_path.name}")
            elif self.run_step2 or self.run_step3:
                self.progress_update.emit("\nTIFFを検索中...")
                for raw_path in raw_files:
                    self._check_abort()
                    tiff_path, export_dir = self._find_existing_tiff(raw_path)
                    if not tiff_path:
                        continue
                    processed_dirs[self._develop_anchor_dir(raw_path)] = export_dir
                    raw_items.append((raw_path, tiff_path, export_dir))

            if allow_direct_step2_idt and not raw_items:
                if not direct_step2_tiffs:
                    self.finished.emit(False, "Step 2 用の TIFF が見つかりません。")
                    return
                for export_dir, files in sorted(direct_step2_tiffs.items(), key=lambda kv: str(kv[0])):
                    self.progress_update.emit(f"Step2 直接入力(TIFF): {export_dir} ({len(files)} files)")
                    processed_dirs.setdefault(export_dir, self._normalize_export_root(export_dir))
                    for tiff_path in sorted(files, key=lambda p: str(p)):
                        raw_items.append((tiff_path, tiff_path, self._normalize_export_root(export_dir)))

            # Per-step resilience boundary: Step1 skips an undecodable RAW and keeps
            # converting the rest (so every bad frame surfaces in one pass), but we do
            # NOT continue to Step2+ with missing frames — a dropped bracket frame would
            # silently corrupt the stitch. Halt here and let the user fix (re-export) the
            # listed files, then re-run. (Step1-only runs are allowed to finish.)
            if (
                self.run_step1
                and self._skipped_inputs
                and (self.run_step2 or self.run_step3 or self.run_step4)
            ):
                names = ", ".join(Path(src).name for src, _ in self._skipped_inputs)
                self._emit_progress_log(
                    f"  Step1 変換失敗 {len(self._skipped_inputs)} 件 → ブラケット欠落を避けるため"
                    f"後続ステップ(Step2以降)を中止します:"
                )
                for _src, detail in self._skipped_inputs:
                    self._emit_progress_log(f"    - {detail}")
                self.finished.emit(
                    False,
                    f"Step 1 で {len(self._skipped_inputs)} 件の変換に失敗したため中止しました"
                    f"（破損/未対応の可能性）。該当ファイルを再書き出ししてから再実行してください: {names}",
                )
                return

            if not raw_items:
                if allow_direct_step3:
                    if self.stitch_engine == "nuke_merge":
                        if not direct_step3_rec2020_tiffs:
                            self.finished.emit(False, "Step 3(Nuke Merge) 用の *_rec2020 TIFF が見つかりません。")
                            return
                        for export_dir, files in sorted(direct_step3_rec2020_tiffs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(Rec2020 TIFF): {export_dir} ({len(files)} files)")
                    else:
                        if (
                            not direct_step3_exrs
                            and not direct_step3_acescg_tiffs
                            and not direct_step3_rec2020_tiffs
                            and not direct_step3_step1_inputs
                            and not direct_step3_theta_dngs
                        ):
                            self.finished.emit(
                                False,
                                "Step 3 用の入力(ACEScg EXR/TIFF、THETA *_rec2020 TIFF、step1_tiff* の画像、または THETA Z1 DNG)が見つかりません。"
                            )
                            return
                        for export_dir, files in sorted(direct_step3_exrs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(EXR): {export_dir} ({len(files)} files)")
                        for export_dir, files in sorted(direct_step3_acescg_tiffs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(ACEScg TIFF): {export_dir} ({len(files)} files)")
                        for export_dir, files in sorted(direct_step3_rec2020_tiffs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(Rec2020 TIFF): {export_dir} ({len(files)} files)")
                        for export_dir, files in sorted(direct_step3_step1_inputs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(Step1 image): {export_dir} ({len(files)} files)")
                        for export_dir, files in sorted(direct_step3_theta_dngs.items(), key=lambda kv: str(kv[0])):
                            self.progress_update.emit(f"Step3 直接入力(THETA Z1 DNG): {export_dir} ({len(files)} files)")
                else:
                    self.finished.emit(False, "処理対象TIFFが見つかりません。先に現像（Step 1）を実行してください。")
                    return

            # Stage 2: IDT or metadata copy
            idt_tool = None
            if self.run_step2 and self.idt_mode:
                self._check_abort()
                if not self.idt_ocio_config_path or not self.idt_ocio_config_path.is_file():
                    self.finished.emit(False, "IDT mode enabled but OCIO config path is not set/valid")
                    return

                idt_tool, tool_path = self._resolve_idt_tool()
                if idt_tool == "missing_nuke":
                    self.finished.emit(False, "Nuke backend が選択されていますが、Nuke 実行ファイルが見つかりません。")
                    return

                tool_label_map = {
                    "nuke": "Nuke",
                }
                tool_label = tool_label_map.get(idt_tool, idt_tool)
                self._emit_log_divider(f"Step 2/3: IDT 適用 ({tool_label})")
                # Record exactly which OCIO/IDT config produced this Step2 output
                # (goes to the file log too) — essential traceability while the show
                # config migrates (v1.4.0beta -> v1.5.0 ACES2.0).
                self._emit_progress_log(f"  IDT OCIO config: {self.idt_ocio_config_path}")
                ocio_name = self._read_ocio_config_name(self.idt_ocio_config_path)
                if ocio_name:
                    self._emit_progress_log(f"  IDT OCIO name: {ocio_name}")
                self._emit_progress_log(f"  IDT working/output space: {self.ocio_output_space}")
                self.progress_update.emit(f"  出力設定: {self._idt_output_label()}")
                if self.auto_step4_chj2:
                    self.progress_update.emit(
                        "  CHJ2 full auto: *_sun は IDT 出力を TIFF 32-bit float に自動上書きします"
                    )

                model_to_ocio = {
                    "X-E5": "Fujifilm X-E5",
                    "X-H2": "Fujifilm X-H2",
                    "ILCE-7RM5": "Sony ILCE-7RM5",
                    "RICOH THETA Z1": "RICOH THETA Z1",
                }
                if self.idt_xe5_override_colorspace:
                    model_to_ocio["X-E5"] = self.idt_xe5_override_colorspace
                    self._emit_progress_log(
                        f"  IDT override: X-E5 -> {self.idt_xe5_override_colorspace}"
                        + (f"  (output suffix: _{self.idt_output_name_suffix})"
                           if self.idt_output_name_suffix else "")
                    )
                acescg_exr_tag_count = 0
                acescg_tiff_tag_count = 0

                for i, (raw_path, tiff_path, export_dir) in enumerate(raw_items, 1):
                    self._check_abort()
                    source_path = raw_path
                    model = self._detect_camera_model(source_path)
                    self.progress_update.emit(f"[{i}/{len(raw_items)}] 検出カメラ: {model} / ファイル: {source_path.name}")

                    ocio_in = model_to_ocio.get(model)
                    if not ocio_in:
                        self.finished.emit(False, f"Step 2 failed: 未対応カメラモデルのためIDTを適用できません: '{model}' ({source_path.name})")
                        return
                    else:
                        output_format = self.idt_output_format
                        output_bit_depth = self.idt_output_bit_depth
                        force_sun_tiff32 = self.auto_step4_chj2 and self._is_sun_footage_path(source_path)
                        if force_sun_tiff32:
                            output_format = "tiff"
                            output_bit_depth = "32"
                        output_label = self._idt_output_label_for(output_format, output_bit_depth)

                        # Step2 output. Cache mode on: derive once into the reusable
                        # create_hdri_step2_cache (keyed by format+bit-depth via filename) and
                        # reuse on match. Off: derive into the per-run step2 export dir.
                        if self.cache_mode:
                            out_dir = self._get_step2_cache_dir(source_path)
                            cached_acescg = self._cached_step2_output(
                                source_path, tiff_path, output_format, output_bit_depth
                            )
                        else:
                            export_root = self._normalize_export_root(export_dir)
                            step2_key = (export_root, output_format)
                            out_dir = step2_run_export_dirs.get(step2_key)
                            if out_dir is None:
                                out_dir = self._prepare_step2_export_dir(
                                    export_root, idt_tool, output_format=output_format
                                )
                                step2_run_export_dirs[step2_key] = out_dir
                            cached_acescg = None
                        # Canonical stem (not source_path.stem) so the written name matches
                        # the Step2 cache-check (_cached_step2_output), the Step1 TIFF, and the
                        # downstream _ACEScg glob -- otherwise a DxO source writes
                        # "DSCF2764-DxO_DeepPRIME 3_ACEScg..." but the cache looks up
                        # "DSCF2764_ACEScg..." and never reuses.
                        acescg_output = out_dir / self._idt_output_basename(
                            canonical_raw_stem(source_path), output_format, output_bit_depth
                        )
                        if cached_acescg is not None:
                            self.progress_update.emit(
                                f"[{i}/{len(raw_items)}] Step2 キャッシュ再利用: {source_path.name} → {cached_acescg.name}"
                            )
                            step2_outputs_by_source[Path(source_path)] = cached_acescg
                            self.progress_update.emit(f"✓ Completed: {source_path.name}")
                            continue

                        out_dir.mkdir(parents=True, exist_ok=True)
                        self.progress_update.emit(
                            f"IDT適用: {ocio_in} -> {self.ocio_output_space} 出力: {acescg_output.name} ({output_label})"
                        )

                        if acescg_output.exists():
                            acescg_output.unlink()

                        if idt_tool == "nuke":
                            nuke_cmd = [
                                tool_path,
                                "-t",
                                str(Path(__file__).absolute().parent / "nuke_apply_idt.py"),
                                self.ocio_working_space,
                                self.ocio_output_space,
                                "--format",
                                output_format,
                                "--bit-depth",
                                output_bit_depth,
                                str(tiff_path),
                                ocio_in,
                                str(acescg_output),
                            ]
                            ok = run_command(
                                nuke_cmd,
                                f"Nuke(IDT→{self.ocio_output_space} {output_label})",
                                env=os.environ.copy(),
                                capture_output=True,
                                isolate_qt=True,
                                should_abort=self.is_aborted,
                            )
                        else:
                            self.finished.emit(False, "Step 2 failed: IDT は Nuke backend のみ対応しています。")
                            return

                        if not ok:
                            if self.is_aborted():
                                raise InterruptedError("Cancelled by user")
                            self.finished.emit(False, f"Step 2 failed: {tool_label} によるIDT変換に失敗しました ({source_path.name})")
                            return

                        if not acescg_output.exists():
                            self.finished.emit(False, f"Step 2 failed: 出力が作成されませんでした ({acescg_output.name})")
                            return

                        # Re-copy metadata after color conversion so downstream tools
                        # can read consistent camera tags from both TIFF and EXR outputs.
                        exif_source = source_path if Path(source_path).is_file() else tiff_path
                        self.progress_update.emit(
                            f"  EXIF コピー: {Path(exif_source).name} → {acescg_output.name}"
                        )
                        run_exiftool(self.config, str(exif_source), str(acescg_output))
                        if self._is_acescg_idt_output():
                            suffix = acescg_output.suffix.lower()
                            if suffix == ".exr":
                                if not tag_exr_acescg_chromaticities(acescg_output):
                                    self.finished.emit(False, f"Step 2 failed: ACEScg chromaticities を付与できませんでした ({acescg_output.name})")
                                    return
                                acescg_exr_tag_count += 1
                            elif suffix in {".tif", ".tiff"}:
                                if not tag_tiff_acescg_icc(self.config, acescg_output):
                                    self.finished.emit(False, f"Step 2 failed: ACEScg ICC profile を付与できませんでした ({acescg_output.name})")
                                    return
                                acescg_tiff_tag_count += 1
                        step2_outputs_by_source[Path(source_path)] = acescg_output

                    self.progress_update.emit(f"✓ Completed: {source_path.name}")
                if acescg_exr_tag_count or acescg_tiff_tag_count:
                    summary_parts = []
                    if acescg_exr_tag_count:
                        summary_parts.append(f"EXR chromaticities {acescg_exr_tag_count} files")
                    if acescg_tiff_tag_count:
                        summary_parts.append(f"TIFF ICC {acescg_tiff_tag_count} files")
                    self.progress_update.emit(f"  ACEScg metadata 付与: {', '.join(summary_parts)}")
            elif self.run_step2:
                self._emit_log_divider("Step 2/3: メタデータ反映")
                for i, (raw_path, tiff_path, _export_dir) in enumerate(raw_items, 1):
                    self._check_abort()
                    self.progress_update.emit(f"  EXIF コピー: {raw_path.name} → {tiff_path.name}")
                    run_exiftool(self.config, raw_path, tiff_path)
                    self.progress_update.emit(f"✓ Completed: {raw_path.name}")

            # Cache deletion happens at the very end of the run (see "after done" below).
            cache_cleanup_count = 0

            stitch_output_label = None
            skipped_chart_dirs = []
            chart_status_by_key = {}
            if self.run_step3 and self.stitch_engine == "ptgui":
                self._check_abort()
                self._emit_log_divider("Step 3/3: PTGui スティッチ開始")
                ptgui_inputs = {}
                ptgui_camera_models = {}
                ptgui_image_metadata = {}
                ptgui_input_sources = {}
                step3_run_export_dirs = {}
                step3_export_is_sun = {}
                chart_stitch_jobs = []
                chart_relocated_outputs = []
                chj2_skipped_non_xe5 = 0

                def _accept_chj2_xe5_only(camera_model, file_label):
                    nonlocal chj2_skipped_non_xe5
                    if not self.chj2_mode:
                        return True
                    if self._is_xe5_camera_model(camera_model):
                        return True
                    chj2_skipped_non_xe5 += 1
                    cam_text = str(camera_model or "UNKNOWN")
                    self.progress_update.emit(
                        f"  CHJ2 skip stitch (non X-E5): {file_label} [camera={cam_text}]"
                    )
                    return False

                def _resolve_ptgui_export_dir(source_export_dir):
                    export_root = Path(self._normalize_export_root(source_export_dir))
                    cached = step3_run_export_dirs.get(export_root)
                    if cached:
                        return cached

                    # Avoid overwriting prior PTGui results when:
                    # - Step3 is run directly, or
                    # - Step2+Step3 are run against an existing export root.
                    if allow_direct_step3 or self.run_step2:
                        ptgui_export_dir = self._prepare_step3_export_dir(export_root, "ptgui")
                    else:
                        ptgui_export_dir = self._get_step3_export_dir(export_root, "ptgui")
                        ptgui_export_dir.mkdir(parents=True, exist_ok=True)
                    step3_run_export_dirs[export_root] = ptgui_export_dir
                    step3_export_is_sun[ptgui_export_dir] = any(
                        self._footage_part_kind(part) in {"sun", "bracket_sun", "chart"}
                        for part in export_root.parts
                    )
                    return ptgui_export_dir

                if self.idt_mode:
                    for raw_path, _tiff_path, export_dir in raw_items:
                        cam_model = self._detect_camera_model(raw_path)
                        if not _accept_chj2_xe5_only(cam_model, Path(raw_path).name):
                            continue
                        acescg_image = step2_outputs_by_source.get(Path(raw_path))
                        if not acescg_image:
                            export_root = self._normalize_export_root(export_dir)
                            # Search the Step2 cache first (where Step2 now writes), then
                            # any legacy per-run step2_* dirs. Match both <stem>_ACEScg.<ext>
                            # and the new <stem>_ACEScg_<NN>bit.<ext> names.
                            search_dirs = [self._get_step2_cache_dir(raw_path)]
                            for fmt in ("exr", "tiff"):
                                legacy = self._find_latest_step2_export_dir(
                                    export_root, idt_tool, output_format=fmt
                                ) or self._get_step2_export_dir(
                                    export_root, idt_tool, output_format=fmt
                                )
                                if legacy not in search_dirs:
                                    search_dirs.append(legacy)
                            candidates = []
                            for search_dir in search_dirs:
                                if not search_dir or not Path(search_dir).is_dir():
                                    continue
                                for c in Path(search_dir).glob(f"{canonical_raw_stem(raw_path)}_ACEScg*"):
                                    if c.is_file() and self._is_acescg_output_name(c.name):
                                        candidates.append(c)
                            if not candidates:
                                self.finished.emit(
                                    False,
                                    "Step 3 failed: ACEScg出力が見つかりません: "
                                    f"{self._get_step2_cache_dir(raw_path)} / {canonical_raw_stem(raw_path)}_ACEScg*",
                                )
                                return
                            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                            acescg_image = candidates[0]
                        # Derive the Step3 dir from the run's export dir (not the ACEScg
                        # file location) so a cached/relocated ACEScg still maps correctly.
                        ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                        ptgui_inputs.setdefault(ptgui_export_dir, []).append(acescg_image)
                        source_meta = self._get_source_exposure_metadata(raw_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[acescg_image.name] = source_meta
                        ptgui_input_sources.setdefault(ptgui_export_dir, {})[acescg_image.name] = raw_path
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)

                step1_ptgui_inputs = 0
                if not self.idt_mode:
                    for raw_path, tiff_path, export_dir in raw_items:
                        cam_model = self._detect_camera_model(raw_path)
                        if not _accept_chj2_xe5_only(cam_model, Path(raw_path).name):
                            continue
                        tiff_path = Path(tiff_path)
                        if not tiff_path.is_file():
                            continue
                        ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                        ptgui_inputs.setdefault(ptgui_export_dir, []).append(tiff_path)
                        source_meta = self._get_source_exposure_metadata(raw_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[tiff_path.name] = source_meta
                        ptgui_input_sources.setdefault(ptgui_export_dir, {})[tiff_path.name] = raw_path
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)
                        step1_ptgui_inputs += 1
                    if step1_ptgui_inputs:
                        self.progress_update.emit(
                            f"  Step1 TIFF を PTGui 入力に使用: {step1_ptgui_inputs} files"
                        )

                for export_dir, files in direct_step3_exrs.items():
                    ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                    keep_files = list(files)
                    if not keep_files:
                        continue
                    for exr_path in keep_files:
                        source_path = self._find_exposure_source_for_exr(exr_path)
                        cam_model = self._detect_camera_model(source_path) if source_path else None
                        if not cam_model:
                            cam_model = self._detect_camera_model(exr_path)
                        if not cam_model:
                            # Camera Model is never stored in the EXR header; in DEV manual
                            # stitch the user vouches for the footage, so use the forced model.
                            cam_model = getattr(self, "_manual_stitch_camera", None)
                        if not _accept_chj2_xe5_only(cam_model, Path(exr_path).name):
                            continue
                        ptgui_inputs.setdefault(ptgui_export_dir, []).append(exr_path)
                        ptgui_input_sources.setdefault(ptgui_export_dir, {})[Path(exr_path).name] = (
                            source_path or exr_path
                        )
                        # Exposure: prefer the developed source; fall back to the EXR's own
                        # embedded nuke/exif when the source file is gone (PTGui HDR merge
                        # needs the per-image EV or it collapses to black).
                        source_meta = (
                            self._get_source_exposure_metadata(source_path) if source_path else {}
                        ) or self._read_exr_embedded_exposure(exr_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[Path(exr_path).name] = source_meta
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)
                for export_dir, files in direct_step3_acescg_tiffs.items():
                    ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                    keep_files = list(files)
                    if not keep_files:
                        continue
                    for tiff_path in keep_files:
                        cam_model = self._detect_camera_model(tiff_path)
                        if not _accept_chj2_xe5_only(cam_model, Path(tiff_path).name):
                            continue
                        ptgui_inputs.setdefault(ptgui_export_dir, []).append(tiff_path)
                        source_meta = self._get_source_exposure_metadata(tiff_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[Path(tiff_path).name] = source_meta
                        ptgui_input_sources.setdefault(ptgui_export_dir, {})[Path(tiff_path).name] = tiff_path
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)
                for export_dir, files in direct_step3_rec2020_tiffs.items():
                    ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                    theta_inputs = []
                    for tiff_path in files:
                        cam_model = self._detect_camera_model(tiff_path)
                        if not _accept_chj2_xe5_only(cam_model, Path(tiff_path).name):
                            continue
                        if not self._is_theta_z1_camera_model(cam_model):
                            self.progress_update.emit(f"  skip(non-theta rec2020): {Path(tiff_path).name}")
                            continue
                        theta_inputs.append(tiff_path)
                        source_meta = self._get_source_exposure_metadata(tiff_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[Path(tiff_path).name] = source_meta
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)
                    if theta_inputs:
                        ptgui_inputs.setdefault(ptgui_export_dir, []).extend(theta_inputs)
                        source_map = ptgui_input_sources.setdefault(ptgui_export_dir, {})
                        for theta_input in theta_inputs:
                            source_map[Path(theta_input).name] = theta_input
                for export_dir, files in direct_step3_step1_inputs.items():
                    ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                    keep_files = list(files)
                    if not keep_files:
                        continue
                    for image_path in keep_files:
                        meta_source_path = image_path
                        if Path(image_path).suffix.lower() == ".exr":
                            resolved = self._find_exposure_source_for_exr(image_path)
                            if resolved:
                                meta_source_path = resolved
                                self.progress_update.emit(
                                    f"  Step1 EXR metadata source: {Path(image_path).name} -> {Path(meta_source_path).name}"
                                )
                        source_meta = self._get_source_exposure_metadata(meta_source_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[Path(image_path).name] = source_meta
                        ptgui_input_sources.setdefault(ptgui_export_dir, {})[Path(image_path).name] = meta_source_path
                        cam_model = self._detect_camera_model(meta_source_path)
                        if not cam_model:
                            cam_model = self._detect_camera_model(image_path)
                        if not _accept_chj2_xe5_only(cam_model, Path(image_path).name):
                            continue
                        ptgui_inputs.setdefault(ptgui_export_dir, []).append(image_path)
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)

                for export_dir, files in direct_step3_theta_dngs.items():
                    ptgui_export_dir = _resolve_ptgui_export_dir(export_dir)
                    theta_dng_inputs = []
                    for dng_path in files:
                        cam_model = self._detect_camera_model(dng_path)
                        if not self._is_theta_z1_camera_model(cam_model):
                            continue
                        theta_dng_inputs.append(dng_path)
                        source_meta = self._get_source_exposure_metadata(dng_path)
                        if source_meta:
                            ptgui_image_metadata.setdefault(ptgui_export_dir, {})[dng_path.name] = source_meta
                        if cam_model:
                            ptgui_camera_models.setdefault(ptgui_export_dir, set()).add(cam_model)
                    if theta_dng_inputs:
                        ptgui_inputs.setdefault(ptgui_export_dir, []).extend(theta_dng_inputs)
                        source_map = ptgui_input_sources.setdefault(ptgui_export_dir, {})
                        for dng_input in theta_dng_inputs:
                            source_map[dng_input.name] = dng_input
                    if theta_dng_inputs:
                        self.progress_update.emit(
                            f"  THETA Z1 DNG を PTGui 直接入力に使用: {len(theta_dng_inputs)} files ({export_dir.name})"
                        )

                if not ptgui_inputs:
                    if self.chj2_mode and chj2_skipped_non_xe5 > 0:
                        self.progress_update.emit(
                            f"  CHJ2: 非X-E5入力のみのため PTGui スティッチをスキップ ({chj2_skipped_non_xe5} files)"
                        )
                        stitch_output_label = "PTGui スティッチ（CHJ2: 非X-E5入力のためスキップ）"
                    else:
                        self.finished.emit(
                            False,
                            "Step 3 failed: PTGui に渡す入力がありません。Step2(IDT) 実行済みの ACEScg 出力、"
                            "Step3直接入力の *_ACEScg.exr / *_ACEScg.tif/.tiff、*_rec2020.tiff、step1_tiff* の画像、"
                            "または THETA Z1 の DNG ファイルを用意してください。"
                        )
                        return

                if ptgui_inputs:
                    chart_stitch_jobs, _chart_errors, skipped_chart_dirs = self._plan_chart_stitch_jobs(
                        ptgui_inputs,
                        ptgui_image_metadata,
                        ptgui_camera_models,
                        step3_export_is_sun,
                        ptgui_input_sources,
                    )
                    remaining_chart_dirs = [
                        str(Path(export_dir))
                        for export_dir in ptgui_inputs.keys()
                        if self._is_chart_footage_path(export_dir)
                    ]
                    if remaining_chart_dirs:
                        self.finished.emit(
                            False,
                            "Step 3 failed: standalone chart PTGui stitch is disabled, but chart inputs remain:\n"
                            + "\n".join(remaining_chart_dirs[:5]),
                        )
                        return
                    for chart_dir, reason, stitch_status in skipped_chart_dirs:
                        chart_key = self._build_chart_pair_key(chart_dir, chart_as_bracket=True)
                        if chart_key and chart_key not in chart_status_by_key:
                            chart_status_by_key[chart_key] = {"status": stitch_status, "detail": reason}
                    for chart_job in chart_stitch_jobs:
                        chart_key = str(chart_job.get("pair_key") or "").strip()
                        if chart_key and chart_key not in chart_status_by_key:
                            chart_status_by_key[chart_key] = {"status": "PLANNED", "detail": ""}

                if ptgui_inputs:
                    # Expected frame count per peer group = (camera-model set, sun-vs-normal).
                    # If most brackets in a group have N frames and one has fewer, that one
                    # missed an exposure on set; we still stitch it but note it in the report.
                    def _peer_group_key(ed):
                        models = frozenset(
                            self._normalize_camera_model(m)
                            for m in ptgui_camera_models.get(ed, set()) if m
                        )
                        return (models, "_bracket_sun" in str(ed).lower())

                    _peer_counts = {}
                    for _ed, _ins in ptgui_inputs.items():
                        _peer_counts.setdefault(_peer_group_key(_ed), []).append(
                            len({Path(p).name for p in _ins})
                        )
                    _peer_expected = {g: max(c) for g, c in _peer_counts.items() if c}

                    for export_dir, inputs in sorted(ptgui_inputs.items(), key=lambda kv: str(kv[0])):
                        self._check_abort()
                        current_step3_export_dirs.add(Path(export_dir))
                        inputs_sorted = sorted({Path(p) for p in inputs}, key=lambda p: p.name)
                        self._emit_log_divider(f"PTGui: {export_dir}", "-")
                        self.progress_update.emit(f"  入力ファイル数: {len(inputs_sorted)}")
                        _expected_cnt = _peer_expected.get(_peer_group_key(export_dir))
                        if _expected_cnt and len(inputs_sorted) < _expected_cnt:
                            self._record_short_frame_note(
                                Path(export_dir).parent.name, len(inputs_sorted), _expected_cnt,
                                kind="sun" if "_bracket_sun" in str(export_dir).lower() else "bracket",
                            )
                        metadata_for_export = ptgui_image_metadata.get(export_dir, {})
                        camera_models = ptgui_camera_models.get(export_dir, set())
                        model_norms = {self._normalize_camera_model(m) for m in camera_models if m}
                        theta_detected = any(self._is_theta_z1_camera_model(m) for m in model_norms)
                        all_theta_inputs = bool(model_norms) and all(
                            self._is_theta_z1_camera_model(m) for m in model_norms
                        )
                        all_rec2020_tiffs = bool(inputs_sorted) and all(
                            p.suffix.lower() in (".tif", ".tiff") and p.stem.lower().endswith("_rec2020")
                            for p in inputs_sorted
                        )
                        all_theta_dngs = bool(inputs_sorted) and all(
                            p.suffix.lower() == ".dng" for p in inputs_sorted
                        ) and all_theta_inputs
                        inject_ptgui_metadata = not (
                            all_theta_inputs and (all_rec2020_tiffs or all_theta_dngs)
                        )
                        if inject_ptgui_metadata:
                            if not metadata_for_export:
                                self.finished.emit(
                                    False,
                                    f"Step 3 failed: PTGui 用メタデータを注入できないため中止しました ({export_dir})",
                                )
                                return
                            self.progress_update.emit(
                                f"  PTGuiメタデータ注入: {len(metadata_for_export)}/{len(inputs_sorted)} ファイル"
                            )
                        elif all_theta_dngs:
                            self.progress_update.emit(
                                "  PTGuiメタデータ注入: スキップ (THETA Z1 DNG は埋め込みメタデータを使用)"
                            )
                        else:
                            self.progress_update.emit(
                                "  PTGuiメタデータ注入: スキップ (THETA Z1 *_rec2020 TIFF は埋め込みメタデータを使用)"
                            )
                        export_is_sun = step3_export_is_sun.get(export_dir, self.sun_merge_mode)
                        export_is_chart = self._is_chart_footage_path(export_dir)
                        template_path = None
                        if self.ptgui_template_override_path:
                            if not self.ptgui_template_override_path.is_file():
                                self.finished.emit(
                                    False,
                                    f"Step 3 failed: PTGuiテンプレート override が見つかりません: {self.ptgui_template_override_path}"
                                )
                                return
                            template_path = self.ptgui_template_override_path
                            self.progress_update.emit(f"  PTGuiテンプレート override 使用: {template_path}")
                        elif theta_detected:
                            if all_theta_dngs:
                                raw_tpl = self.ptgui_theta_raw_template_path
                                template_path = raw_tpl if raw_tpl.is_file() else None
                                self.progress_update.emit(
                                    f"  PTGuiテンプレート候補(THETA raw DNG): {raw_tpl}"
                                )
                            else:
                                expected_template_obj = self.ptgui_theta_template_path
                                expected_template = str(expected_template_obj) if expected_template_obj else "(not set)"
                                template_path = self._resolve_ptgui_template_for_model(
                                    "RICOH THETA Z1",
                                    sun_merge_mode=False,
                                )
                                self.progress_update.emit(
                                    f"  PTGuiテンプレート候補(THETA): {expected_template}"
                                )
                        elif export_is_sun or export_is_chart:
                            expected_template_obj = self.ptgui_sun_template_path
                            expected_template = str(expected_template_obj) if expected_template_obj else "(K_SHOW not set)"
                            template_path = self._resolve_ptgui_template_for_model(
                                "X-E5",
                                sun_merge_mode=True,
                            )
                            self.progress_update.emit(
                                f"  PTGuiテンプレート候補({'chart' if export_is_chart else 'sun'}): {expected_template}"
                            )
                        else:
                            expected_template_obj = self.ptgui_template_path
                            expected_template = str(expected_template_obj) if expected_template_obj else "(K_SHOW not set)"
                            if (not model_norms) or model_norms == {"X-E5"}:
                                template_path = self._resolve_ptgui_template_for_model(
                                    "X-E5",
                                    sun_merge_mode=False,
                                )
                                self.progress_update.emit(f"  PTGuiテンプレート候補: {expected_template}")
                            else:
                                self.progress_update.emit(
                                    "  PTGuiテンプレート候補: なし（X-E5以外のカメラ）"
                                )
                        if template_path:
                            self.progress_update.emit(f"  PTGuiテンプレート使用: {template_path}")
                        else:
                            self.progress_update.emit("  PTGuiテンプレート使用: なし（createproject）")
                        if not template_path and (not self._template_warning_shown):
                            self.warning_popup.emit(
                                "PTGuiテンプレートが見つかりません。結果が正しくない可能性があります。"
                                " createproject で続行します。"
                            )
                            self._template_warning_shown = True

                        pre_existing_exr_names = {p.name for p in Path(export_dir).glob("*.exr")}
                        source_map_for_export = ptgui_input_sources.get(export_dir, {})
                        chart_input_names = sorted(
                            {
                                Path(p).name
                                for p in inputs_sorted
                                if self._is_chart_footage_path(source_map_for_export.get(Path(p).name, p))
                            }
                        )
                        chart_mask_path = None
                        if chart_input_names:
                            chart_mask_path = self._resolve_chart_mask_for_template(template_path)
                            if chart_mask_path:
                                self.progress_update.emit(
                                    f"  PTGui chart mask 使用: {chart_mask_path} ({len(chart_input_names)} files)"
                                )
                            else:
                                self.progress_update.emit(
                                    "  PTGui chart mask: chart inputs detected but chart.png was not found next to the template"
                                )
                        ptgui_output_ext = "exr" if export_is_chart else (
                            "tiff" if (self.idt_mode and self.idt_output_format == "tiff") else "exr"
                        )
                        if not run_ptgui_stitch(
                            self.config,
                            export_dir,
                            inputs_sorted,
                            output_ext=ptgui_output_ext,
                            project_template=template_path,
                            should_abort=self.is_aborted,
                            image_metadata_by_filename=metadata_for_export,
                            inject_image_metadata=inject_ptgui_metadata,
                            mask_bitmap_path=chart_mask_path,
                            mask_target_filenames=chart_input_names,
                            prevent_overwrite=allow_direct_step3,
                            inject_project_settings=True,
                            tonemappanorama=all_theta_dngs,
                        ):
                            if self.is_aborted():
                                raise InterruptedError("Cancelled by user")
                            self.finished.emit(False, f"PTGui stitch failed: {export_dir}")
                            return
                        if export_is_chart and (not self.is_dev_session):
                            relocated_chart = self._relocate_chart_step3_exr(
                                export_dir,
                                inputs_sorted,
                                pre_existing_exr_names,
                            )
                            if not relocated_chart:
                                self.finished.emit(
                                    False,
                                    f"Step 3 failed: chart 出力の EXR を K_SHOW/Hdris に配置できませんでした ({export_dir})",
                                )
                                return
                            chart_relocated_outputs.append(relocated_chart)
                            processed_dirs.setdefault(relocated_chart, relocated_chart.parent)
                        else:
                            if export_is_chart and self.is_dev_session:
                                self.progress_update.emit(
                                    "  DEV mode: chart 出力は step3 フォルダに保持（移動/cleanupなし）"
                                )
                            processed_dirs.setdefault(export_dir, export_dir)
                if chart_stitch_jobs:
                    default_chart_mask_template = (
                        self.ptgui_template_override_path
                        if self.ptgui_template_override_path and self.ptgui_template_override_path.is_file()
                        else self._resolve_ptgui_template_for_model("X-E5", sun_merge_mode=False)
                    )
                    for chart_job in chart_stitch_jobs:
                        self._check_abort()
                        chart_key = str(chart_job.get("pair_key") or "").strip()
                        chart_export_dir = Path(chart_job["chart_export_dir"])
                        bracket_export_dir = Path(chart_job["bracket_export_dir"])
                        current_step3_export_dirs.add(chart_export_dir)
                        inputs_sorted = sorted({Path(p) for p in chart_job["inputs"]}, key=lambda p: p.name)
                        self._emit_log_divider(f"PTGui(chart): {chart_export_dir}", "-")
                        self.progress_update.emit(
                            "  CHJ2 chart source project: "
                            f"{self._ptgui_project_path_for_export_dir(bracket_export_dir)}"
                        )
                        self.progress_update.emit(f"  入力ファイル数: {len(inputs_sorted)}")

                        metadata_for_export = chart_job["image_metadata"]
                        if not metadata_for_export:
                            self.finished.emit(
                                False,
                                f"Step 3 failed: chart PTGui 用メタデータを注入できないため中止しました ({chart_export_dir})",
                            )
                            return
                        self.progress_update.emit(
                            f"  PTGuiメタデータ注入: {len(metadata_for_export)}/{len(inputs_sorted)} ファイル"
                        )

                        bracket_project_path = self._ptgui_project_path_for_export_dir(bracket_export_dir)
                        if not bracket_project_path.is_file():
                            detail = f"normal _bracket PTGui project not found: {bracket_project_path}"
                            self.progress_update.emit(f"  CHJ2 chart stitch skipped: {detail}")
                            skipped_chart_dirs.append((chart_export_dir, detail, "SKIPPED"))
                            if chart_key:
                                chart_status_by_key[chart_key] = {"status": "SKIPPED", "detail": detail}
                            continue

                        chart_mask_path = self._resolve_chart_mask_for_template(default_chart_mask_template)
                        source_map_for_export = chart_job["input_sources"]
                        chart_input_names = sorted(
                            {
                                Path(p).name
                                for p in inputs_sorted
                                if self._is_chart_footage_path(source_map_for_export.get(Path(p).name, p))
                            }
                        )
                        if chart_input_names and chart_mask_path:
                            self.progress_update.emit(
                                f"  PTGui chart mask 使用: {chart_mask_path} ({len(chart_input_names)} files)"
                            )
                        elif chart_input_names:
                            self.progress_update.emit(
                                "  PTGui chart mask: chart inputs detected but chart.png was not found next to the normal template"
                            )

                        pre_existing_exr_names = {p.name for p in chart_export_dir.glob("*.exr")}
                        if not run_ptgui_stitch(
                            self.config,
                            chart_export_dir,
                            inputs_sorted,
                            output_ext="exr",
                            project_template=bracket_project_path,
                            should_abort=self.is_aborted,
                            image_metadata_by_filename=metadata_for_export,
                            mask_bitmap_path=chart_mask_path,
                            mask_target_filenames=chart_input_names,
                            prevent_overwrite=allow_direct_step3,
                        ):
                            if self.is_aborted():
                                raise InterruptedError("Cancelled by user")
                            self.finished.emit(False, f"PTGui chart stitch failed: {chart_export_dir}")
                            return

                        if not self.is_dev_session:
                            relocated_chart = self._relocate_chart_step3_exr(
                                chart_export_dir,
                                inputs_sorted,
                                pre_existing_exr_names,
                            )
                            if not relocated_chart:
                                self.finished.emit(
                                    False,
                                    f"Step 3 failed: chart 出力の EXR を K_SHOW/Hdris に配置できませんでした ({chart_export_dir})",
                                )
                                return
                            chart_relocated_outputs.append(relocated_chart)
                            processed_dirs.setdefault(relocated_chart, relocated_chart.parent)
                            if chart_key:
                                chart_status_by_key[chart_key] = {
                                    "status": "STITCHED",
                                    "detail": str(relocated_chart),
                                    "note": chart_job.get("short_note"),
                                }
                        else:
                            self.progress_update.emit(
                                "  DEV mode: chart 出力は step3 フォルダに保持（移動/cleanupなし）"
                            )
                            processed_dirs.setdefault(chart_export_dir, chart_export_dir)
                            if chart_key:
                                chart_status_by_key[chart_key] = {
                                    "status": "STITCHED",
                                    "detail": str(chart_export_dir),
                                    "note": chart_job.get("short_note"),
                                }
                if ptgui_inputs:
                    self.progress_update.emit("✓ PTGui スティッチ完了")
                    if chart_relocated_outputs:
                        stitch_output_label = "PTGui スティッチ（chart→K_SHOW/Hdris へ移動）"
                    elif self.is_dev_session and chart_stitch_jobs:
                        stitch_output_label = "PTGui スティッチ（chart は DEV mode のため step3 に保持）"
                    else:
                        stitch_output_label = "PTGui スティッチ"
                else:
                    # All inputs were skipped (only reachable via the CHJ2 non-X-E5 filter;
                    # any other empty-input case already returned a failure above). Nothing
                    # was stitched, so keep the skip label and do NOT emit a完了 message —
                    # otherwise the run reports a green success with an empty output folder.
                    self.progress_update.emit("  PTGui スティッチ: 出力なし（全入力スキップ）")
            elif self.run_step3 and self.stitch_engine == "nuke_merge":
                self._check_abort()
                self._emit_log_divider("Step 3/3: Nuke Merge 開始（THETA Z1 only）")
                nuke_exe = self._resolve_stitch_nuke_exe()
                if not nuke_exe:
                    self.finished.emit(False, "Step 3 failed: Nuke Merge 用の Nuke 実行ファイルが見つかりません。")
                    return
                self.progress_update.emit(f"  Nuke executable: {nuke_exe}")
                if not self.config.nuke_script.is_file():
                    self.finished.emit(False, f"Step 3 failed: nuke_merge.py not found: {self.config.nuke_script}")
                    return
                if not self.config.nuke_file.is_file():
                    self.finished.emit(False, f"Step 3 failed: Nuke template not found: {self.config.nuke_file}")
                    return

                merge_inputs = {}
                merge_input_roots = {}
                for raw_path, tiff_path, export_dir in raw_items:
                    tiff_name_lower = tiff_path.name.lower()
                    if not (tiff_name_lower.endswith("_rec2020.tif") or tiff_name_lower.endswith("_rec2020.tiff")):
                        continue
                    model = self._normalize_camera_model(self._detect_camera_model(raw_path))
                    if model not in {"RICOH THETA Z1", "THETA Z1"}:
                        self.progress_update.emit(f"  skip(non-theta): {tiff_path.name}")
                        continue
                    step3_output_dir = self._get_step3_export_dir(export_dir, "nuke_merge")
                    merge_inputs.setdefault(step3_output_dir, []).append(tiff_path)
                    merge_input_roots.setdefault(step3_output_dir, self._normalize_export_root(export_dir))

                if allow_direct_step3:
                    for export_dir, files in direct_step3_rec2020_tiffs.items():
                        step3_output_dir = self._get_step3_export_dir(export_dir, "nuke_merge")
                        merge_inputs.setdefault(step3_output_dir, []).extend(files)
                        merge_input_roots.setdefault(step3_output_dir, self._normalize_export_root(export_dir))

                if not merge_inputs:
                    self.finished.emit(
                        False,
                        "Step 3 failed: Nuke Merge に渡す THETA Z1 *_rec2020 TIFF がありません。",
                    )
                    return

                for export_dir, inputs in sorted(merge_inputs.items(), key=lambda kv: str(kv[0])):
                    self._check_abort()
                    inputs_sorted = sorted({Path(p) for p in inputs}, key=lambda p: p.name)
                    self.progress_update.emit(f"Nuke Merge: {export_dir} ({len(inputs_sorted)} files)")
                    for p in inputs_sorted:
                        self.progress_update.emit(f"  - {p.name}")
                    # Point Nuke Merge at the directory that actually holds the
                    # Step1 *_rec2020 TIFFs. With Cache Mode ON these live in the
                    # sibling create_hdri_step1_cache/ (not under create_hdri_exported),
                    # so derive the input dir from the collected TIFFs themselves
                    # rather than assuming the export root.
                    tiff_parents = {p.parent for p in inputs_sorted}
                    if len(tiff_parents) == 1:
                        input_root = next(iter(tiff_parents))
                    else:
                        input_root = merge_input_roots.get(export_dir, Path(export_dir).parent)
                    ok, detail = self._run_nuke_merge(nuke_exe, export_dir, input_root)
                    if not ok:
                        if self.is_aborted():
                            raise InterruptedError("Cancelled by user")
                        self.finished.emit(False, f"Step 3 failed: Nuke Merge 失敗 ({export_dir}) - {detail}")
                        return
                    processed_dirs.setdefault(export_dir, export_dir)

                self.progress_update.emit("✓ Nuke Merge 完了")
                stitch_output_label = "Nuke Merge (THETA Z1 / Rec2020 TIFF)"

            auto_report_path = None

            if self.run_step4 and self.auto_step4_chj2:
                step3_dirs_for_auto = sorted(current_step3_export_dirs, key=lambda p: str(p))
                ok_auto, auto_msg, auto_report_path = self._run_auto_chj2_final_composite(
                    step3_dirs=step3_dirs_for_auto,
                    chart_status_by_key=chart_status_by_key,
                )
                if not ok_auto:
                    report_suffix = f"\nReport: {auto_report_path}" if auto_report_path else ""
                    self.finished.emit(False, f"{auto_msg}{report_suffix}")
                    return

            # After done: optionally delete the Step1 + Step2 caches for the processed
            # source folders (the run completed, so the intermediates are no longer needed).
            if self.delete_cache_after:
                source_dirs = {Path(d) for d in processed_dirs.keys()}
                # Anchored dir = where caches now live; .parent also covers any
                # caches left in a DNG subfolder by an earlier tool version.
                source_dirs |= {self._develop_anchor_dir(raw) for raw, _t, _e in raw_items}
                source_dirs |= {Path(raw).parent for raw, _t, _e in raw_items}
                cache_cleanup_count = self._delete_caches(source_dirs)

            _raw_export_paths = set()
            for p in processed_dirs.values():
                out_path = Path(p)
                if self.run_step1 and out_path.name.startswith("create_hdri_exported"):
                    step1_dir = out_path / "step1_tiff"
                    if step1_dir.is_dir():
                        out_path = step1_dir
                _raw_export_paths.add(out_path)
            # Drop any path that is a strict parent of another path in the set
            # (e.g. create_hdri_exported_003 when step3_ptgui also appears)
            export_folders_str = sorted(
                str(p) for p in _raw_export_paths
                if not any(p != q and str(q).startswith(str(p) + "/") for q in _raw_export_paths)
            )
            completed_steps = []
            if self.run_step1:
                completed_steps.append("Step 1: 現像")
            if self.run_step2:
                completed_steps.append("Step 2: IDT/メタデータ")
            if self.run_step3:
                if self.stitch_engine == "nuke_merge":
                    completed_steps.append("Step 3: Nuke Merge (THETA Z1)")
                else:
                    completed_steps.append("Step 3: PTGui スティッチ")
            if self.run_step4 and self.auto_step4_chj2:
                completed_steps.append("Step 4: CHJ2 Auto Final HDRI Output")

            output_lines = ["実行ステップ:"] + [f"  - {step}" for step in completed_steps]
            output_lines.append("出力:")
            if self.run_step1:
                if self.workflow == "darktable":
                    output_lines.append("  - Rec.2020 TIFF (Darktable)")
                else:
                    output_lines.append("  - LibRaw base TIFF (16-bit)")
            if self.run_step2 and self.idt_mode:
                if self.auto_step4_chj2:
                    output_lines.append(
                        f"  - ACEScg {self._idt_output_label()} (IDT適用済み, sun footage は TIFF 32-bit float)"
                    )
                else:
                    output_lines.append(f"  - ACEScg {self._idt_output_label()} (IDT適用済み)")
            if stitch_output_label:
                output_lines.append(f"  - {stitch_output_label}")
            if auto_report_path:
                output_lines.append(f"  - Auto composite report: {auto_report_path}")
            if cache_cleanup_count:
                output_lines.append(f"  - キャッシュ削除 ({cache_cleanup_count} folders deleted)")

            if skipped_chart_dirs:
                self.progress_update.emit(
                    "\n[警告] 以下の chart ショットは CHJ2 chart stitch をスキップしました。必要なら手動で確認してください："
                )
                for chart_dir, reason, stitch_status in skipped_chart_dirs:
                    self.progress_update.emit(f"  - {Path(chart_dir).parent.name} [{stitch_status}]: {reason}")

            self.progress_update.emit("\n✓ 処理完了")

            if skipped_chart_dirs:
                output_lines.append("[警告] 以下の chart ショットは CHJ2 chart stitch をスキップしました。必要なら手動で確認してください：")
                for chart_dir, reason, stitch_status in skipped_chart_dirs:
                    output_lines.append(f"  - {Path(chart_dir).parent.name} [{stitch_status}]: {reason}")

            if self._manual_staged_root:
                copied = self._collect_manual_stitch_outputs(self._manual_staged_root)
                if copied:
                    output_lines.append(f"DEV 手動stitch 出力 ({len(copied)} files) -> {self._manual_output_dir}")
                    export_folders_str = [str(self._manual_output_dir)]

            export_folders_block = "\n".join(export_folders_str) if export_folders_str else "  （出力なし）"
            result_msg = "\n".join(output_lines) + "\n\n出力フォルダ:\n" + export_folders_block
            self.finished.emit(True, result_msg)

        except InterruptedError:
            self.finished.emit(False, "キャンセルされました。")
        except Exception as e:
            logging.exception("HDRI run failed with an unhandled exception")
            self.finished.emit(False, f"Error: {str(e)}")


class LogHandler(logging.Handler):
    """Custom logging handler to redirect logs to the UI."""
    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record)
        self.text_widget.append(msg)


class MainWindow(QMainWindow):
    """Main application window for HDRI creation."""

    def __init__(self):
        super().__init__()
        self.config = Config()
        self.show_ocio_config_path = self._build_show_ocio_config_path()
        self.show_ocio_display_name = Path(self.show_ocio_config_path).name if self.show_ocio_config_path else "(OCIO env var is not set)"
        self.common_ocio_config_path = self._build_common_ocio_config_path()
        self.ptgui_xe5_template_path = self._build_ptgui_template_path()
        self.ptgui_xe5_sun_template_path = self._build_ptgui_sun_template_path()
        self.ptgui_theta_template_path = self._build_ptgui_theta_template_path()
        self.nuke_merge_ocio_env_path = None
        self.original_ocio_env = os.environ.get("OCIO")
        # The OCIO config the current show-preset wants (the "base"); an optional
        # user override is layered on top of this via _apply_ocio_override().
        self._base_ocio_env = self.original_ocio_env
        self._base_ocio_display = self.show_ocio_display_name
        self.is_dev_session = bool(os.environ.get("K_DEV_ROOT"))
        self._auto_set_path_steps = False
        self._nuke_combo_preset_locked = False
        self._cached_merge_input_mode = None
        self.worker = None
        self._dir_queue = []
        self._queued_input_dirs = None
        self._is_queue_continuation = False
        self._batch_results = []
        self._current_processing_dir = None
        self._worker_base_args = None
        self._worker_kwargs = None
        self.log_handler = None
        self.init_ui()
        setup_logging()

        # Add custom log handler (store reference to remove it later if needed)
        self.log_handler = LogHandler(self.log_text)
        self.log_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] - %(message)s"))
        logging.getLogger().addHandler(self.log_handler)

    def closeEvent(self, event):
        """Clean up before closing to avoid crashes."""
        if self.worker and self.worker.isRunning():
            reply = QMessageBox.question(
                self, "確認",
                "処理中です。終了してもよろしいですか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.No:
                event.ignore()
                return
            self.worker.request_abort()
            if not self.worker.wait(3000):
                self.worker.terminate()
                self.worker.wait(1000)
        event.accept()

    @staticmethod
    def _build_show_ocio_config_path():
        return str(os.environ.get("OCIO") or "").strip()

    @staticmethod
    def _build_ptgui_template_path():
        k_show = os.environ.get("K_SHOW", "")
        if not k_show:
            return ""
        return os.path.join(k_show, "ColorManagement/PTGuiTemplate/X-E5_ACEScg_Panorama.pts")

    @staticmethod
    def _build_ptgui_sun_template_path():
        k_show = os.environ.get("K_SHOW", "")
        if not k_show:
            return ""
        return os.path.join(k_show, "ColorManagement/PTGuiTemplate/X-E5_ACEScg_Panorama_Sun2.pts")

    @staticmethod
    def _build_ptgui_theta_template_path():
        return str(Path(__file__).resolve().parent / "data" / "ptgui" / "thetaz1_template.pts")

    @staticmethod
    def _build_ptgui_theta_raw_template_path():
        return str(Path(__file__).resolve().parent / "data" / "ptgui" / "thetaz1_template_for_raw.pts")

    @staticmethod
    def _build_common_ocio_config_path():
        k_show = os.environ.get("K_SHOW", "")
        if not k_show:
            return ""
        return os.path.join(k_show, "data/ocio/aces_1.2/config.ocio")

    @staticmethod
    def _resolve_show_preset_from_env():
        """Resolve startup show preset from K_PRJ_CODE when available."""
        prj_code = str(os.environ.get("K_PRJ_CODE", "") or "").strip()
        if not prj_code:
            return None
        upper = prj_code.upper()
        if "CHJ2" in upper:
            return "chj2"
        if "COMMON" in upper:
            return "common"
        if upper == "NONE":
            return "none"
        return None

    def _apply_show_preset_from_env_if_available(self):
        preset = self._resolve_show_preset_from_env()
        if not preset:
            return False
        idx = self.show_preset_combo.findData(preset)
        if idx < 0:
            return False
        if self.show_preset_combo.currentIndex() != idx:
            self.show_preset_combo.setCurrentIndex(idx)
        return True

    def init_ui(self):
        """Initialize the user interface."""
        window_title = "Create HDRI"
        if os.environ.get("K_DEV_ROOT"):
            window_title += " (DEV)"
        self.setWindowTitle(f"{window_title}")

        self.setMinimumSize(800, 600)
        self.resize(800, 600)

        # Central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        central_layout = QVBoxLayout(central_widget)
        central_layout.setContentsMargins(0, 0, 0, 0)

        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        central_layout.addWidget(scroll_area)

        content_widget = QWidget()
        scroll_area.setWidget(content_widget)
        layout = QVBoxLayout(content_widget)

        # Input Directory Selection
        dir_group = QGroupBox("入力フォルダ")
        dir_group_layout = QVBoxLayout()
        self._dir_rows = []  # list of (QLineEdit, browse_btn, remove_btn, row_widget)
        self._dir_rows_widget = QWidget()
        self._dir_rows_layout = QVBoxLayout(self._dir_rows_widget)
        self._dir_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._dir_rows_layout.setSpacing(4)
        dir_group_layout.addWidget(self._dir_rows_widget)
        add_dir_btn = QPushButton("＋ フォルダを追加")
        add_dir_btn.clicked.connect(lambda: self._add_dir_input_row())
        dir_group_layout.addWidget(add_dir_btn)
        dir_group.setLayout(dir_group_layout)
        layout.addWidget(dir_group)
        self._add_dir_input_row()
        self.dir_input = self._dir_rows[0][0]

        # Show Preset
        preset_group = QGroupBox("Show プリセット")
        preset_layout = QVBoxLayout()
        self.show_preset_combo = QComboBox()
        self.show_preset_combo.addItem("None", "none")
        self.show_preset_combo.addItem("COMMON", "common")
        self.show_preset_combo.addItem("CHJ2", "chj2")
        self.show_preset_combo.currentIndexChanged.connect(self.on_show_preset_changed)
        preset_layout.addWidget(self.show_preset_combo)
        preset_group.setLayout(preset_layout)
        layout.addWidget(preset_group)

        # Live output preview
        preview_group = QGroupBox("何が出るか")
        preview_layout = QVBoxLayout()
        preview_toggle_row = QHBoxLayout()
        preview_toggle_row.addWidget(QLabel("プレビュー表示"))
        self.preview_section_toggle = self._create_ui_toggle(checked=False, on_toggled=self.on_preview_section_toggled)
        preview_toggle_row.addWidget(self.preview_section_toggle)
        preview_toggle_row.addStretch()
        preview_layout.addLayout(preview_toggle_row)
        self.preview_content_widget = QWidget()
        preview_content_layout = QVBoxLayout(self.preview_content_widget)
        preview_content_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_summary_label = QLabel("")
        self.preview_summary_label.setWordWrap(True)
        self.preview_step1_label = QLabel("")
        self.preview_step1_label.setWordWrap(True)
        self.preview_step2_label = QLabel("")
        self.preview_step2_label.setWordWrap(True)
        self.preview_step3_label = QLabel("")
        self.preview_step3_label.setWordWrap(True)
        self.preview_step4_label = QLabel("")
        self.preview_step4_label.setWordWrap(True)
        preview_content_layout.addWidget(self.preview_summary_label)
        preview_content_layout.addWidget(self.preview_step1_label)
        preview_content_layout.addWidget(self.preview_step2_label)
        preview_content_layout.addWidget(self.preview_step3_label)
        preview_content_layout.addWidget(self.preview_step4_label)
        preview_layout.addWidget(self.preview_content_widget)
        preview_group.setLayout(preview_layout)
        layout.addWidget(preview_group)

        # Cache (applies to BOTH Step 1 and Step 2 intermediates)
        self.cache_group = QGroupBox("キャッシュ（Step1 / Step2 中間ファイル）")
        cache_layout = QVBoxLayout()
        self.cache_mode_checkbox = QCheckBox("Cache Mode")
        self.cache_mode_checkbox.setChecked(True)
        self.cache_mode_checkbox.toggled.connect(self.refresh_output_preview_labels)
        cache_layout.addWidget(self.cache_mode_checkbox)
        self.delete_cache_checkbox = QCheckBox("Delete Cache")
        self.delete_cache_checkbox.setChecked(False)
        self.delete_cache_checkbox.toggled.connect(self.refresh_output_preview_labels)
        cache_layout.addWidget(self.delete_cache_checkbox)
        self.dxo_input_checkbox = QCheckBox("DxO mode (.dng のみ / RAF無視)")
        self.dxo_input_checkbox.setChecked(True)
        self.dxo_input_checkbox.setToolTip(
            "DxO PureRAW で現像済みの linear DNG を入力にするモード。\n"
            "入力スキャンで .raf を無視し .dng のみを現像します。\n"
            "親フォルダ一括処理で RAF と DxO DNG が両方現像される二重現像を防止します。"
        )
        cache_layout.addWidget(self.dxo_input_checkbox)
        self.cache_group.setLayout(cache_layout)
        layout.addWidget(self.cache_group)

        # Step 1: Develop
        self.workflow_group = QGroupBox("Step 1: 現像")
        workflow_layout = QVBoxLayout()
        self.step1_only_checkbox = self._create_step_toggle("develop")
        workflow_layout.addWidget(self.step1_only_checkbox)
        self.workflow_combo = QComboBox()
        self.workflow_combo.addItem("LibRaw", "libraw")
        if self.config.platform == "win32":
            self.workflow_combo.addItem(
                "Darktable（Theta Z1 / Windowsのみ）",
                "darktable"
            )
        self.workflow_combo.currentIndexChanged.connect(self.on_workflow_changed)
        workflow_layout.addWidget(self.workflow_combo)
        self.workflow_group.setLayout(workflow_layout)
        layout.addWidget(self.workflow_group)

        # Step 2: IDT
        self.ocio_group = QGroupBox("Step 2: IDTを適用（CHJ）")
        ocio_layout_v = QVBoxLayout()
        self.step2_only_checkbox = self._create_step_toggle("idt")
        ocio_layout_v.addWidget(self.step2_only_checkbox)

        nuke_label = QLabel("IDT バックエンド")
        ocio_layout_v.addWidget(nuke_label)
        self.nuke_combo = QComboBox()
        self.nuke_combo.setEnabled(False)
        ocio_layout_v.addWidget(self.nuke_combo)

        idt_output_format_label = QLabel("出力フォーマット")
        ocio_layout_v.addWidget(idt_output_format_label)
        self.idt_output_format_combo = QComboBox()
        self.idt_output_format_combo.addItem("EXR", "exr")
        self.idt_output_format_combo.addItem("TIFF", "tiff")
        self.idt_output_format_combo.currentIndexChanged.connect(self.on_idt_output_format_changed)
        ocio_layout_v.addWidget(self.idt_output_format_combo)

        idt_output_bit_depth_label = QLabel("出力ビット深度")
        ocio_layout_v.addWidget(idt_output_bit_depth_label)
        self.idt_output_bit_depth_combo = QComboBox()
        self.idt_output_bit_depth_combo.currentIndexChanged.connect(self.refresh_output_preview_labels)
        ocio_layout_v.addWidget(self.idt_output_bit_depth_combo)
        self._refresh_idt_output_bit_depth_options()

        # Display OCIO path
        self.ocio_display_label = QLabel(
            f"OCIO Config: {self.show_ocio_display_name}"
        )
        self.ocio_display_label.setWordWrap(True)
        ocio_layout_v.addWidget(self.ocio_display_label)

        # OCIO override: swap the show OCIO config for a user-chosen one (e.g. the
        # ACES 2.0 / ALEXA 35 No-Filter build). Applies to the IDT and final composite.
        # When active, X-E5 develops through the No-Filter look and outputs get _no_filter.
        self.ocio_override_checkbox = QCheckBox("OCIO override を使う")
        self.ocio_override_checkbox.setToolTip(
            "有効にすると下のパスの OCIO config で $OCIO を差し替えます (IDT と最終合成に適用)。\n"
            "X-E5 は自動的に No-Filter ルックの IDT で現像され、出力名に _no_filter が付きます。"
        )
        self.ocio_override_checkbox.toggled.connect(self._on_ocio_override_changed)
        ocio_layout_v.addWidget(self.ocio_override_checkbox)

        ocio_override_row = QHBoxLayout()
        self.ocio_override_input = QLineEdit()
        self.ocio_override_input.setPlaceholderText("override .ocio / .ocioz パス")
        self.ocio_override_input.setText(str(os.environ.get("K_HDRI_OCIO_OVERRIDE", "") or "").strip())
        self.ocio_override_input.textChanged.connect(self._on_ocio_override_changed)
        ocio_override_row.addWidget(self.ocio_override_input)
        self.ocio_override_browse_btn = QPushButton("参照...")
        self.ocio_override_browse_btn.clicked.connect(self._browse_ocio_override)
        ocio_override_row.addWidget(self.ocio_override_browse_btn)
        ocio_layout_v.addLayout(ocio_override_row)

        self.ocio_group.setLayout(ocio_layout_v)
        layout.addWidget(self.ocio_group)

        # Step 3: Stitch
        self.ptgui_group = QGroupBox("Step 3: スティッチ")
        ptgui_layout = QVBoxLayout()
        self.step3_only_checkbox = self._create_step_toggle("stitch")
        ptgui_layout.addWidget(self.step3_only_checkbox)
        self.stitch_engine_combo = QComboBox()
        self.stitch_engine_combo.addItem("PTGui", "ptgui")
        self.stitch_engine_combo.addItem("Nuke Merge (THETA Z1 only)", "nuke_merge")
        self.stitch_engine_combo.currentIndexChanged.connect(self.on_stitch_engine_changed)
        ptgui_layout.addWidget(self.stitch_engine_combo)
        self.ptgui_template_override_input = QLineEdit()
        self.ptgui_template_override_input.setPlaceholderText("PTGuiテンプレート override（任意 .pts）")
        self.ptgui_template_override_input.textChanged.connect(self.refresh_output_preview_labels)
        self.ptgui_template_override_browse_btn = QPushButton("テンプレート参照…")
        self.ptgui_template_override_browse_btn.clicked.connect(self.browse_ptgui_template)
        self.ptgui_template_override_row = QWidget()
        ptgui_template_layout = QHBoxLayout(self.ptgui_template_override_row)
        ptgui_template_layout.setContentsMargins(0, 0, 0, 0)
        ptgui_template_layout.addWidget(self.ptgui_template_override_input)
        ptgui_template_layout.addWidget(self.ptgui_template_override_browse_btn)
        self.ptgui_template_override_row.setVisible(self.is_dev_session)
        ptgui_layout.addWidget(self.ptgui_template_override_row)

        # DEV manual stitch: two explicit IDT-applied EXR folders whose names don't follow
        # the _bracket/_chart convention. Both required; staged + stitched next to the bracket.
        self.manual_bracket_input = QLineEdit()
        self.manual_bracket_input.setPlaceholderText("手動stitch: 通常bracket EXRフォルダ (36pc, DEV)")
        self.manual_bracket_browse_btn = QPushButton("参照…")
        self.manual_bracket_browse_btn.clicked.connect(
            lambda: self._browse_for_row(self.manual_bracket_input)
        )
        self.manual_chart_input = QLineEdit()
        self.manual_chart_input.setPlaceholderText("手動stitch: chart bracket EXRフォルダ (9pc, DEV)")
        self.manual_chart_browse_btn = QPushButton("参照…")
        self.manual_chart_browse_btn.clicked.connect(
            lambda: self._browse_for_row(self.manual_chart_input)
        )
        self.manual_stitch_row = QWidget()
        manual_stitch_layout = QVBoxLayout(self.manual_stitch_row)
        manual_stitch_layout.setContentsMargins(0, 0, 0, 0)
        _mb = QHBoxLayout()
        _mb.setContentsMargins(0, 0, 0, 0)
        _mb.addWidget(self.manual_bracket_input)
        _mb.addWidget(self.manual_bracket_browse_btn)
        manual_stitch_layout.addLayout(_mb)
        _mc = QHBoxLayout()
        _mc.setContentsMargins(0, 0, 0, 0)
        _mc.addWidget(self.manual_chart_input)
        _mc.addWidget(self.manual_chart_browse_btn)
        manual_stitch_layout.addLayout(_mc)
        self.manual_stitch_row.setVisible(self.is_dev_session)
        ptgui_layout.addWidget(self.manual_stitch_row)

        self.stitch_note_label = QLabel("")
        self.stitch_note_label.setWordWrap(True)
        ptgui_layout.addWidget(self.stitch_note_label)
        self.ptgui_group.setLayout(ptgui_layout)
        layout.addWidget(self.ptgui_group)

        # Step 4: Final HDRI output (sun composite, or panorama re-render when no sun)
        self.step4_group = QGroupBox("Step 4: Final HDRI Output（CHJ）")
        step4_layout = QVBoxLayout()
        self.step4_only_checkbox = self._create_step_toggle("final_comp")
        step4_layout.addWidget(self.step4_only_checkbox)

        self.final_template_input = QLineEdit()
        self.final_template_input.setPlaceholderText("Nukeテンプレート (.nk)")
        self.final_template_input.setText("/mnt/project05/L25001_CHJ2/ColorManagement/PTGuiTemplate/hdri_merge_sample_v001.nk")
        self.final_template_input.textChanged.connect(self.refresh_output_preview_labels)
        self.final_template_browse_btn = QPushButton("テンプレート参照…")
        self.final_template_browse_btn.clicked.connect(self.browse_final_template)
        final_template_layout = QHBoxLayout()
        final_template_layout.addWidget(self.final_template_input)
        final_template_layout.addWidget(self.final_template_browse_btn)
        step4_layout.addLayout(final_template_layout)

        self.final_normal_exr_input = QLineEdit()
        self.final_normal_exr_input.setPlaceholderText("通常 panorama EXR")
        self.final_normal_exr_input.editingFinished.connect(self.on_final_normal_exr_changed)
        self.final_normal_exr_input.textChanged.connect(self.refresh_output_preview_labels)
        self.final_normal_exr_browse_btn = QPushButton("参照…")
        self.final_normal_exr_browse_btn.clicked.connect(self.browse_final_normal_exr)
        final_normal_layout = QHBoxLayout()
        final_normal_layout.addWidget(self.final_normal_exr_input)
        final_normal_layout.addWidget(self.final_normal_exr_browse_btn)
        step4_layout.addLayout(final_normal_layout)

        self.final_sun_exr_input = QLineEdit()
        self.final_sun_exr_input.setPlaceholderText("sun panorama EXR")
        self.final_sun_exr_input.textChanged.connect(self.refresh_output_preview_labels)
        self.final_sun_exr_browse_btn = QPushButton("参照…")
        self.final_sun_exr_browse_btn.clicked.connect(self.browse_final_sun_exr)
        final_sun_layout = QHBoxLayout()
        final_sun_layout.addWidget(self.final_sun_exr_input)
        final_sun_layout.addWidget(self.final_sun_exr_browse_btn)
        step4_layout.addLayout(final_sun_layout)

        self.final_output_dir_input = QLineEdit()
        self.final_output_dir_input.setPlaceholderText(
            "出力フォルダ（任意、未指定なら K_SHOW/Hdris/<seq-shot>。解析不可時は step4_nuke_finalize）"
        )
        self.final_output_dir_input.textChanged.connect(self.refresh_output_preview_labels)
        self.final_output_dir_browse_btn = QPushButton("参照…")
        self.final_output_dir_browse_btn.clicked.connect(self.browse_final_output_dir)
        final_output_layout = QHBoxLayout()
        final_output_layout.addWidget(self.final_output_dir_input)
        final_output_layout.addWidget(self.final_output_dir_browse_btn)
        step4_layout.addLayout(final_output_layout)

        self.final_note_label = QLabel("※ sun bracket あり → Nuke テンプレートで sun 合成。sun なし → パノラマを再出力。いずれも master/4k/2k/1k EXR。")
        self.final_note_label.setWordWrap(True)
        step4_layout.addWidget(self.final_note_label)
        self.step4_group.setLayout(step4_layout)
        layout.addWidget(self.step4_group)

        # Store OCIO path
        self.ocio_config_path = self.show_ocio_config_path

        # Progress Bar
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        # Log Output
        log_group = QGroupBox("ログ")
        log_layout = QVBoxLayout()
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        log_layout.addWidget(self.log_text)
        log_group.setLayout(log_layout)
        layout.addWidget(log_group)

        # Populate IDT backend status after log_text is created
        self.populate_nuke_versions()

        # Control Buttons
        button_layout = QHBoxLayout()
        self.start_btn = QPushButton("処理開始")
        self.start_btn.clicked.connect(self.start_processing)
        self.cancel_btn = QPushButton("キャンセル")
        self.cancel_btn.clicked.connect(self.cancel_processing)
        self.cancel_btn.setEnabled(False)
        self.clear_btn = QPushButton("ログクリア")
        self.clear_btn.clicked.connect(self.log_text.clear)
        button_layout.addStretch()
        button_layout.addWidget(self.start_btn)
        button_layout.addWidget(self.cancel_btn)
        button_layout.addWidget(self.clear_btn)
        layout.addLayout(button_layout)
        self.step1_only_checkbox.setChecked(True)
        self.step2_only_checkbox.setChecked(False)
        self.step3_only_checkbox.setChecked(False)
        self.step4_only_checkbox.setChecked(False)
        self._apply_show_preset_from_env_if_available()
        self.on_stitch_engine_changed()
        self.update_step_sections_enabled()
        self.on_input_path_changed(self.dir_input.text())

    def center_on_screen(self):
        """Center window on the current primary screen."""
        screen = QApplication.primaryScreen()
        if not screen:
            return
        available = screen.availableGeometry()
        width = min(self.width(), available.width())
        height = min(self.height(), available.height())
        self.resize(width, height)
        x = available.x() + (available.width() - width) // 2
        y = available.y() + (available.height() - height) // 2
        self.move(max(available.x(), x), max(available.y(), y))

    def _add_dir_input_row(self, path=""):
        row_widget = QWidget()
        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)

        line_edit = QLineEdit()
        line_edit.setText(path)
        if not self._dir_rows:
            line_edit.setPlaceholderText("処理対象フォルダを選択（Step1: RAW / Step2-3: EXR、TIFFも可）…")
            line_edit.textChanged.connect(self.on_input_path_changed)

        browse_btn = QPushButton("参照…")
        remove_btn = QPushButton("×")
        remove_btn.setFixedWidth(28)
        remove_btn.setVisible(False)

        row_layout.addWidget(line_edit)
        row_layout.addWidget(browse_btn)
        row_layout.addWidget(remove_btn)
        self._dir_rows.append((line_edit, browse_btn, remove_btn, row_widget))
        self._dir_rows_layout.addWidget(row_widget)

        browse_btn.clicked.connect(lambda: self._browse_for_row(line_edit))
        remove_btn.clicked.connect(lambda: self._remove_dir_input_row(row_widget))

        if len(self._dir_rows) > 1:
            remove_btn.setVisible(True)
            self._dir_rows[0][2].setVisible(True)

    def _remove_dir_input_row(self, row_widget):
        for i, (le, bb, rb, rw) in enumerate(self._dir_rows):
            if rw is row_widget:
                self._dir_rows.pop(i)
                self._dir_rows_layout.removeWidget(rw)
                rw.deleteLater()
                break
        if len(self._dir_rows) == 1:
            self._dir_rows[0][2].setVisible(False)

    def _browse_for_row(self, line_edit):
        current = line_edit.text().strip()
        start = current if current and Path(current).exists() else str(Path.home())
        directory = QFileDialog.getExistingDirectory(self, "フォルダを選択", start)
        if directory:
            line_edit.setText(directory)

    def get_input_dirs(self):
        return [le.text().strip() for le, _, _, _ in self._dir_rows if le.text().strip()]

    def browse_directory(self):
        self._browse_for_row(self.dir_input)

    def _resolve_ocio_override(self):
        """Return the active OCIO override config Path, or None.

        Active only when the checkbox is ticked AND the path points at an existing
        .ocio/.ocioz file."""
        try:
            if not self.ocio_override_checkbox.isChecked():
                return None
            text = self.ocio_override_input.text().strip()
        except Exception:
            return None
        if not text:
            return None
        path = Path(text)
        return path if path.is_file() else None

    def _apply_ocio_override(self):
        """Single source of truth for $OCIO: layer the user override (if active) over
        the current show-preset base config. Updates os.environ, ocio_config_path and
        the display label so every Nuke subprocess (IDT, final composite) inherits it."""
        override = self._resolve_ocio_override()
        if override is not None:
            os.environ["OCIO"] = str(override)
            self.ocio_config_path = str(override)
            self.ocio_display_label.setText(f"OCIO Override: {override.name}\n{override}")
        else:
            base = self._base_ocio_env
            if base:
                os.environ["OCIO"] = base
            else:
                os.environ.pop("OCIO", None)
            self.ocio_config_path = self.show_ocio_config_path
            self.ocio_display_label.setText(f"OCIO Config: {self._base_ocio_display}")

    def _on_ocio_override_changed(self, *args):
        self._apply_ocio_override()
        try:
            self.refresh_output_preview_labels()
        except Exception:
            pass

    def _browse_ocio_override(self):
        start_dir = (
            str(Path(self.ocio_override_input.text()).parent)
            if self.ocio_override_input.text().strip() else str(Path.home())
        )
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "OCIO override config を選択",
            start_dir,
            "OCIO Config (*.ocio *.ocioz);;All Files (*)",
        )
        if file_path:
            self.ocio_override_input.setText(file_path)
            if not self.ocio_override_checkbox.isChecked():
                self.ocio_override_checkbox.setChecked(True)
            else:
                self._apply_ocio_override()

    def browse_ptgui_template(self):
        """Open file browser dialog for optional PTGui template override."""
        start_dir = str(Path(self.ptgui_template_override_input.text()).parent) if self.ptgui_template_override_input.text().strip() else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "PTGuiテンプレートを選択",
            start_dir,
            "PTGui Project Template (*.pts);;All Files (*)",
        )
        if file_path:
            self.ptgui_template_override_input.setText(file_path)

    def browse_final_template(self):
        start_dir = str(Path(self.final_template_input.text()).parent) if self.final_template_input.text().strip() else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Nukeテンプレートを選択",
            start_dir,
            "Nuke Script (*.nk);;All Files (*)",
        )
        if file_path:
            self.final_template_input.setText(file_path)

    def browse_final_normal_exr(self):
        start_dir = str(Path(self.final_normal_exr_input.text()).parent) if self.final_normal_exr_input.text().strip() else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "通常 panorama EXR を選択",
            start_dir,
            "OpenEXR (*.exr);;All Files (*)",
        )
        if file_path:
            self.final_normal_exr_input.setText(file_path)
            self._auto_fill_final_sun_exr_from_normal()
            self._auto_fill_final_output_dir_from_normal()

    def browse_final_sun_exr(self):
        start_dir = str(Path(self.final_sun_exr_input.text()).parent) if self.final_sun_exr_input.text().strip() else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "sun panorama EXR を選択",
            start_dir,
            "OpenEXR (*.exr);;All Files (*)",
        )
        if file_path:
            self.final_sun_exr_input.setText(file_path)

    def on_final_normal_exr_changed(self):
        self._auto_fill_final_sun_exr_from_normal()
        self._auto_fill_final_output_dir_from_normal()

    @staticmethod
    def _derive_sun_exr_from_normal_path(normal_path):
        path = Path(str(normal_path or "").strip())
        if not str(path):
            return None

        parts = list(path.parts)
        if not parts:
            return None

        replaced = False
        out_parts = []
        for part in parts:
            text = str(part)
            if WorkerThread._footage_part_kind(text) == "bracket":
                out_parts.append(WorkerThread._normal_bracket_part_as_sun(text))
                replaced = True
            else:
                out_parts.append(text)

        if not replaced:
            return None
        return str(Path(*out_parts))

    def _auto_fill_final_sun_exr_from_normal(self):
        normal_path = self.final_normal_exr_input.text().strip()
        if not normal_path:
            return None

        derived = self._derive_sun_exr_from_normal_path(normal_path)
        if not derived:
            return None

        self.final_sun_exr_input.setText(derived)
        return derived

    def _auto_fill_final_output_dir_from_normal(self):
        normal_path = self.final_normal_exr_input.text().strip()
        if not normal_path:
            return None

        derived = derive_step4_output_dir_from_normal_exr(normal_path)
        if not derived:
            return None

        current = self.final_output_dir_input.text().strip()
        if not current:
            self.final_output_dir_input.setText(str(derived))
        return str(derived)

    def browse_final_output_dir(self):
        directory = QFileDialog.getExistingDirectory(
            self, "Select Output Folder", str(Path.home())
        )
        if directory:
            self.final_output_dir_input.setText(directory)

    def on_show_preset_changed(self, _index=None):
        preset = self.show_preset_combo.currentData()
        self._nuke_combo_preset_locked = False
        if preset == "none":
            # Reset form controls to default state.
            self.step1_only_checkbox.setChecked(True)
            self.step2_only_checkbox.setChecked(False)
            self.step3_only_checkbox.setChecked(False)
            self.step4_only_checkbox.setChecked(False)
            self.workflow_combo.setCurrentIndex(0)  # LibRaw
            self.stitch_engine_combo.setCurrentIndex(0)
            if self.nuke_combo.count() > 0:
                self.nuke_combo.setCurrentIndex(0)

            self.nuke_merge_ocio_env_path = None
            self._base_ocio_env = self.original_ocio_env
            self._base_ocio_display = self.show_ocio_display_name
            self._apply_ocio_override()
            self.refresh_output_preview_labels()
            return

        if preset == "common":
            # COMMON default: feed THETA Z1 RAW DNG directly to PTGui (Step3-only,
            # thetaz1_template_for_raw.pts). No develop/IDT step runs, so cache is off.
            self.cache_mode_checkbox.setChecked(False)
            self.step1_only_checkbox.setChecked(False)
            self.step2_only_checkbox.setChecked(False)
            self.step3_only_checkbox.setChecked(True)
            self.step4_only_checkbox.setChecked(False)
            self.workflow_combo.setCurrentIndex(0)  # LibRaw
            ptgui_index = self.stitch_engine_combo.findData("ptgui")
            if ptgui_index >= 0:
                self.stitch_engine_combo.setCurrentIndex(ptgui_index)
            self.nuke_merge_ocio_env_path = self.common_ocio_config_path
            self._base_ocio_env = self.common_ocio_config_path or self.original_ocio_env
            self._base_ocio_display = self.common_ocio_config_path or "(K_SHOW is not set)"
            self._apply_ocio_override()
            self.refresh_output_preview_labels()
            return

        if preset == "chj2":
            # CHJ2 streamlined workflow: Step1 -> Step2 -> Step3 -> Step4(auto)
            self.step1_only_checkbox.setChecked(True)
            self.step2_only_checkbox.setChecked(True)
            self.step3_only_checkbox.setChecked(True)
            self.step4_only_checkbox.setChecked(True)
            self.workflow_combo.setCurrentIndex(0)  # LibRaw
            ptgui_index = self.stitch_engine_combo.findData("ptgui")
            if ptgui_index >= 0:
                self.stitch_engine_combo.setCurrentIndex(ptgui_index)
            self.nuke_merge_ocio_env_path = None
            self._base_ocio_env = self.original_ocio_env
            self._base_ocio_display = self.show_ocio_display_name
            self._apply_ocio_override()
            nuke16_found = False
            for i in range(self.nuke_combo.count()):
                major, _ = _parse_nuke_display_version(self.nuke_combo.itemText(i))
                if major == 16:
                    self.nuke_combo.setCurrentIndex(i)
                    nuke16_found = True
                    break
            self._nuke_combo_preset_locked = nuke16_found
            self.update_step_sections_enabled()
            self.refresh_output_preview_labels()
            return

        self.refresh_output_preview_labels()
        return

    def on_worker_warning_popup(self, message):
        QMessageBox.warning(self, "警告", message)


    def populate_nuke_versions(self):
        """Populate selectable IDT backends (Nuke only, prefer Nuke16 when available)."""
        self.nuke_combo.clear()
        nuke_versions = self.config.find_nuke_versions()
        preferred_label, _preferred_exe = select_preferred_nuke_version(nuke_versions)

        preferred_index = -1

        for version_name, exe_path in nuke_versions.items():
            idx = self.nuke_combo.count()
            self.nuke_combo.addItem(f"{version_name}", f"nuke::{exe_path}")
            if preferred_index < 0:
                preferred_index = idx
            if preferred_label and str(version_name) == str(preferred_label):
                preferred_index = idx

        if self.nuke_combo.count() == 0:
            self.nuke_combo.addItem("IDT backend not found", None)
            self.log_text.append("⚠ 警告: Nuke IDT backend が見つかりません")
            preferred_index = 0

        self.nuke_combo.setCurrentIndex(preferred_index)

    def on_workflow_changed(self):
        """Handle workflow selection changes."""
        workflow = self.workflow_combo.currentData()
        if workflow == "darktable":
            ok, message = self.config.validate_darktable()
            if not ok:
                QMessageBox.warning(self, "Darktable Validation Failed", message)
                self.workflow_combo.setCurrentIndex(0)  # Reset to LibRaw
                return
            # Darktable and IDT cannot coexist.
            if self.step2_only_checkbox.isChecked():
                self.step2_only_checkbox.setChecked(False)
        self.update_step_sections_enabled()

    def on_input_path_changed(self, text):
        path_value = str(text or "").strip()
        detected_mode = self._detect_merge_input_mode(path_value)
        self._cached_merge_input_mode = detected_mode
        if detected_mode in ("sun", "chart", "bracket"):
            # Replace old show-specific preset behavior with path-driven defaults.
            if not self.step2_only_checkbox.isChecked():
                self.step2_only_checkbox.setChecked(True)
            if not self.step3_only_checkbox.isChecked():
                self.step3_only_checkbox.setChecked(True)
            ptgui_index = self.stitch_engine_combo.findData("ptgui")
            if ptgui_index >= 0 and self.stitch_engine_combo.currentData() != "ptgui":
                self.stitch_engine_combo.setCurrentIndex(ptgui_index)
            self._auto_set_path_steps = True
            self.on_stitch_engine_changed()
        else:
            if self._auto_set_path_steps:
                if self.step2_only_checkbox.isChecked():
                    self.step2_only_checkbox.setChecked(False)
                if self.step3_only_checkbox.isChecked():
                    self.step3_only_checkbox.setChecked(False)
                self._auto_set_path_steps = False
            self.on_stitch_engine_changed()
        self.refresh_output_preview_labels()

    def on_stitch_engine_changed(self):
        stitch_engine = self.stitch_engine_combo.currentData()
        if self._cached_merge_input_mode in ("sun", "chart"):
            self.stitch_note_label.setText("※ Sun/Chart 入力を検出: Sun 用PTGuiテンプレートを使用します。")
        elif stitch_engine == "nuke_merge":
            self.stitch_note_label.setText("※ Nuke Merge は THETA Z1 の Step1 出力 *_rec2020.tiff を使用します。")

        self.update_step_sections_enabled()
        self.refresh_output_preview_labels()

    def on_idt_output_format_changed(self):
        self._refresh_idt_output_bit_depth_options()
        self.refresh_output_preview_labels()

    def on_preview_section_toggled(self, _checked):
        self.update_step_sections_enabled()
        self.refresh_output_preview_labels()

    def _refresh_idt_output_bit_depth_options(self):
        selected_format = self.idt_output_format_combo.currentData()
        selected_depth = self.idt_output_bit_depth_combo.currentData()
        self.idt_output_bit_depth_combo.blockSignals(True)
        self.idt_output_bit_depth_combo.clear()
        if selected_format == "tiff":
            self.idt_output_bit_depth_combo.addItem("16-bit integer", "16")
            self.idt_output_bit_depth_combo.addItem("32-bit float", "32")
        else:
            self.idt_output_bit_depth_combo.addItem("16-bit half", "16")
            self.idt_output_bit_depth_combo.addItem("32-bit float", "32")
        idx = self.idt_output_bit_depth_combo.findData(selected_depth)
        self.idt_output_bit_depth_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.idt_output_bit_depth_combo.blockSignals(False)

    @staticmethod
    def _display_step_state(enabled):
        return "有効" if enabled else "無効"

    @staticmethod
    def _normalized_bit_depth_value(value, default="16"):
        text = str(value or default).strip()
        return text if text in ("16", "32") else default

    @staticmethod
    def _format_depth_label(fmt, depth):
        fmt_l = str(fmt or "").strip().lower()
        depth_l = MainWindow._normalized_bit_depth_value(depth, default="16")
        if fmt_l == "tiff":
            return "TIFF 16-bit" if depth_l == "16" else "TIFF 32-bit float"
        return "EXR 16-bit half" if depth_l == "16" else "EXR 32-bit float"

    @staticmethod
    def _current_ocio_output_space():
        return (os.environ.get("K_HDRI_OCIO_OUT_SPACE", "ACEScg") or "ACEScg").strip()

    def refresh_output_preview_labels(self):
        required_attrs = (
            "preview_summary_label",
            "preview_step1_label",
            "preview_step2_label",
            "preview_step3_label",
            "preview_step4_label",
            "step1_only_checkbox",
            "step2_only_checkbox",
            "step3_only_checkbox",
            "step4_only_checkbox",
            "workflow_combo",
            "stitch_engine_combo",
            "idt_output_format_combo",
            "idt_output_bit_depth_combo",
            "ptgui_template_override_input",
            "dir_input",
        )
        if any(not hasattr(self, name) for name in required_attrs):
            return

        run_step1, run_step2, run_step3, run_step4 = self.get_step_flags()
        workflow = self.workflow_combo.currentData()
        darktable_selected = workflow == "darktable"
        idt_enabled = run_step2 and (not darktable_selected)
        stitch_engine = self.stitch_engine_combo.currentData()
        idt_format = str(self.idt_output_format_combo.currentData() or "exr").strip().lower()
        idt_depth = self._normalized_bit_depth_value(self.idt_output_bit_depth_combo.currentData(), default="16")
        ocio_out_space = self._current_ocio_output_space()
        is_sun_merge = self._cached_merge_input_mode in ("sun", "chart")
        step4_allowed = getattr(self.show_preset_combo, "currentData", lambda: None)() == "chj2"
        step4_auto_mode = run_step4 and step4_allowed and (run_step1 or run_step2 or run_step3)

        selected_steps = []
        if run_step1:
            selected_steps.append("Step1")
        if run_step2:
            selected_steps.append("Step2")
        if run_step3:
            selected_steps.append("Step3")
        if run_step4:
            selected_steps.append("Step4")
        if selected_steps:
            self.preview_summary_label.setText(f"実行フロー: {' -> '.join(selected_steps)}")
        else:
            self.preview_summary_label.setText("実行フロー: なし")

        if run_step1:
            if darktable_selected:
                step1_text = (
                    f"Step 1 [{self._display_step_state(run_step1)}]: TIFF 16-bit "
                    f"| Darktable ICC 出力（{self.config.darktable_icc.name if self.config.darktable_icc else 'ICCプロファイル'}）"
                )
            else:
                step1_text = (
                    f"Step 1 [{self._display_step_state(run_step1)}]: ベース TIFF 16-bit "
                    "| カメラ/RAW（THETA Z1 は Rec.2020 Transfer）"
                )
        else:
            step1_text = f"Step 1 [{self._display_step_state(run_step1)}]: 実行しません"
        self.preview_step1_label.setText(step1_text)

        if idt_enabled:
            idt_label = self._format_depth_label(idt_format, idt_depth)
            step2_text = (
                f"Step 2 [{self._display_step_state(run_step2)}]: {idt_label}, "
                f"| {ocio_out_space}"
            )
            if step4_auto_mode:
                step2_text += " [CHJ2 full auto: *_sun は TIFF 32-bit float に自動上書き]"
            if not self.cache_mode_checkbox.isChecked():
                step2_text += " [キャッシュ無効]"
            elif self.delete_cache_checkbox.isChecked():
                step2_text += " [完了後にキャッシュ削除]"
        elif run_step2 and darktable_selected:
            step2_text = (
                f"Step 2 [{self._display_step_state(run_step2)}]: Darktable選択時は無効 "
                "（IDT出力なし）"
            )
        else:
            step2_text = f"Step 2 [{self._display_step_state(run_step2)}]: 実行しません"
        self.preview_step2_label.setText(step2_text)

        if run_step3:
            if stitch_engine == "nuke_merge":
                step3_text = (
                    f"Step 3 [{self._display_step_state(run_step3)}]: EXR 32-bit float（+ PNGプレビュー）, "
                    "| ACEScg EXR / sRGB PNG, インプット: THETA Z1 *_rec2020 TIFF"
                )
            else:
                output_label = "TIFF" if (idt_enabled and idt_format == "tiff") else "EXR"
                if idt_enabled:
                    step3_space = ocio_out_space
                elif darktable_selected:
                    step3_space = "Darktable ICC 出力"
                else:
                    step3_space = "カメラ/RAW入力空間（THETA Z1 は Rec.2020）"
                step3_text = (
                    f"Step 3 [{self._display_step_state(run_step3)}]: PTGui スティッチ -> {step3_space} {output_label}, "
                )
        else:
            step3_text = f"Step 3 [{self._display_step_state(run_step3)}]: 実行しません"
        self.preview_step3_label.setText(step3_text)

        if run_step4:
            if step4_auto_mode:
                step4_text = (
                    f"Step 4 [{self._display_step_state(run_step4)}]: CHJ2 自動 Final HDRI 出力 "
                    "(Step3 の *_bracket / *_bracket_sun を自動ペア化), "
                    "sun あり→Nuke合成 / sun なし→パノラマ再出力, "
                    "出力: EXR 32-bit float (master + 4k + 2k + 1k) + markdown report"
                )
            else:
                step4_text = (
                    f"Step 4 [{self._display_step_state(run_step4)}]: Final HDRI 出力 "
                    "(master + 4k + 2k + 1k EXR), sun あり→Nuke合成 / sun なし→パノラマ再出力"
                )
        else:
            step4_text = f"Step 4 [{self._display_step_state(run_step4)}]: 実行しません"
        self.preview_step4_label.setText(step4_text)

    def _create_step_toggle(self, step_name):
        button = QPushButton("OFF")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._set_step_toggle_visual(button, False)
        button.toggled.connect(
            lambda checked, name=step_name, btn=button: self._on_step_toggle_toggled(name, btn, checked)
        )
        return button

    def _create_ui_toggle(self, checked=False, on_toggled=None):
        button = QPushButton("OFF")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setChecked(bool(checked))
        self._set_step_toggle_visual(button, bool(checked))

        def _on_toggled(state, btn=button):
            self._set_step_toggle_visual(btn, state)
            if on_toggled:
                on_toggled(state)

        button.toggled.connect(_on_toggled)
        return button

    def _on_step_toggle_toggled(self, step_name, button, checked):
        self._set_step_toggle_visual(button, checked)
        self.on_step_toggled(step_name, checked)

    @staticmethod
    def _set_step_toggle_visual(button, checked):
        if checked:
            button.setText("ON")
            button.setStyleSheet(
                "QPushButton {"
                "border: 1px solid #2e7d32;"
                "border-radius: 12px;"
                "padding: 3px 12px;"
                "font-weight: 600;"
                "background-color: #2e7d32;"
                "color: white;"
                "}"
            )
        else:
            button.setText("OFF")
            button.setStyleSheet(
                "QPushButton {"
                "border: 1px solid #666666;"
                "border-radius: 12px;"
                "padding: 3px 12px;"
                "font-weight: 600;"
                "background-color: #3a3a3a;"
                "color: #cfcfcf;"
                "}"
            )

    def get_step_flags(self):
        return (
            self.step1_only_checkbox.isChecked(),
            self.step2_only_checkbox.isChecked(),
            self.step3_only_checkbox.isChecked(),
            self.step4_only_checkbox.isChecked(),
        )

    def on_step_toggled(self, _step_name, _checked):
        self.update_step_sections_enabled()

    def update_step_sections_enabled(self):
        run_step1, run_step2, run_step3, run_step4 = self.get_step_flags()
        darktable_selected = self.workflow_combo.currentData() == "darktable"
        step4_allowed = self.show_preset_combo.currentData() == "chj2"
        # Step 4 is a CHJ2-only step; grey out the entire group off-CHJ2.
        self.step4_group.setEnabled(step4_allowed)
        self.step4_only_checkbox.setEnabled(step4_allowed)
        if (not step4_allowed) and self.step4_only_checkbox.isChecked():
            self.step4_only_checkbox.setChecked(False)
            run_step1, run_step2, run_step3, run_step4 = self.get_step_flags()
        self.workflow_combo.setEnabled(run_step1)
        self.step2_only_checkbox.setEnabled(not darktable_selected)
        step2_enabled = run_step2 and (not darktable_selected)
        cache_on = self.cache_mode_checkbox.isChecked()
        if not cache_on and self.delete_cache_checkbox.isChecked():
            self.delete_cache_checkbox.setChecked(False)
        self.delete_cache_checkbox.setEnabled(cache_on)
        self.nuke_combo.setEnabled(step2_enabled and not self._nuke_combo_preset_locked)
        self.idt_output_format_combo.setEnabled(step2_enabled)
        self.idt_output_bit_depth_combo.setEnabled(step2_enabled)
        self.ocio_display_label.setEnabled(step2_enabled)
        self.stitch_engine_combo.setEnabled(run_step3)
        self.stitch_note_label.setEnabled(run_step3)
        ptgui_selected = self.stitch_engine_combo.currentData() == "ptgui"
        self.ptgui_template_override_input.setEnabled(run_step3 and ptgui_selected)
        self.ptgui_template_override_browse_btn.setEnabled(run_step3 and ptgui_selected)
        step4_controls_enabled = run_step4 and step4_allowed
        step4_auto_mode = step4_controls_enabled and (run_step1 or run_step2 or run_step3)
        step4_manual_mode = step4_controls_enabled and (not step4_auto_mode)
        self.final_template_input.setEnabled(step4_controls_enabled)
        self.final_template_browse_btn.setEnabled(step4_controls_enabled)
        self.final_normal_exr_input.setEnabled(step4_manual_mode)
        self.final_normal_exr_browse_btn.setEnabled(step4_manual_mode)
        self.final_sun_exr_input.setEnabled(step4_manual_mode)
        self.final_sun_exr_browse_btn.setEnabled(step4_manual_mode)
        self.final_output_dir_input.setEnabled(step4_manual_mode)
        self.final_output_dir_browse_btn.setEnabled(step4_manual_mode)
        if step4_auto_mode:
            self.final_note_label.setText(
                "※ CHJ2 自動: Step3 の *_bracket / *_bracket_sun を自動ペア化。sun あり→Nuke合成 / "
                "sun なし→パノラマ再出力。master/4k/2k/1k EXR + Markdown レポート。"
            )
        else:
            self.final_note_label.setText(
                "※ normal + sun EXR を Nuke テンプレートで合成 (sun なしならパノラマ再出力)、master/4k/2k/1k EXR を出力します。"
            )
        self.final_note_label.setEnabled(step4_controls_enabled)
        self.preview_content_widget.setVisible(self.preview_section_toggle.isChecked())
        self.refresh_output_preview_labels()

    def _has_detectable_metadata(self, file_path):
        exiftool_path = self.config.exiftool
        if isinstance(exiftool_path, Path):
            if not exiftool_path.is_file():
                return True
            exiftool_cmd = str(exiftool_path)
        else:
            found = shutil.which(str(exiftool_path))
            if not found:
                return True
            exiftool_cmd = found

        cmd = [
            exiftool_cmd,
            "-s",
            "-s",
            "-s",
            "-CameraModelName",
            "-Model",
            "-Make",
            "-LensModel",
            "-FocalLength",
            "-ExposureTime",
            "-FNumber",
            "-ISO",
            "-DateTimeOriginal",
            str(file_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                **no_window_kwargs(),
            )
        except Exception:
            return True
        if proc.returncode != 0:
            return True
        values = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        return bool(values)

    def _confirm_step2_metadata(self, process_input_dir):
        tiff_files = sorted(
            [
                f for f in Path(process_input_dir).rglob("*")
                if f.suffix.lower() in (".tif", ".tiff")
                and not WorkerThread._is_cache_path(f)
                and not WorkerThread._is_stitched_output_path(f)
            ],
            key=lambda p: str(p),
        )
        if not tiff_files:
            return True

        missing = [p for p in tiff_files if not self._has_detectable_metadata(p)]
        if not missing:
            return True

        preview_limit = 8
        preview_lines = []
        for path in missing[:preview_limit]:
            try:
                preview_lines.append(f"- {path.relative_to(Path(process_input_dir))}")
            except Exception:
                preview_lines.append(f"- {path}")
        omitted = len(missing) - preview_limit
        if omitted > 0:
            preview_lines.append(f"... and {omitted} more")

        message = (
            "Some TIFF files do not appear to contain camera/exposure metadata.\n"
            "Step2 IDT may fail to resolve camera IDT correctly.\n\n"
            "Files:\n"
            + "\n".join(preview_lines)
            + "\n\nProceed anyway?"
        )
        reply = QMessageBox.question(
            self,
            "Metadata Warning",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    @staticmethod
    def _detect_merge_input_mode(path_value):
        text = str(path_value or "").strip().replace("\\", "/")
        if not text:
            return None
        parts = [part for part in text.split("/") if part]
        if any(WorkerThread._footage_part_kind(part) in {"sun", "bracket_sun"} for part in parts):
            return "sun"
        if any(WorkerThread._footage_part_kind(part) == "chart" for part in parts):
            return "chart"
        if any(WorkerThread._footage_part_kind(part) == "bracket" for part in parts):
            return "bracket"

        # Parent folder input support:
        # If the selected path itself does not include *_sun/*_bracket,
        # scan descendant directory names to infer merge mode.
        root = Path(text)
        if not root.is_dir():
            return None

        saw_bracket_descendant = False
        saw_chart_descendant = False
        scanned_dirs = 0
        max_scan_dirs = 8000
        try:
            for current_root, dirnames, _filenames in os.walk(root):
                scanned_dirs += 1
                current_name = Path(current_root).name
                current_kind = WorkerThread._footage_part_kind(current_name)
                if current_kind in {"sun", "bracket_sun"}:
                    return "sun"
                if current_kind == "chart":
                    return "chart"
                if current_kind == "bracket":
                    saw_bracket_descendant = True

                pruned = []
                for dirname in dirnames:
                    lowered = dirname.lower()
                    dirname_kind = WorkerThread._footage_part_kind(dirname)
                    if dirname_kind in {"sun", "bracket_sun"}:
                        return "sun"
                    if dirname_kind == "chart":
                        saw_chart_descendant = True
                    if dirname_kind == "bracket":
                        saw_bracket_descendant = True
                    # Skip generated output trees and hidden dirs while scanning.
                    if lowered.startswith("create_hdri_exported") or lowered.startswith("."):
                        continue
                    pruned.append(dirname)
                dirnames[:] = pruned

                if scanned_dirs >= max_scan_dirs:
                    break
        except Exception:
            return None

        if saw_chart_descendant:
            return "chart"
        if saw_bracket_descendant:
            return "bracket"
        return None

    @staticmethod
    def _is_sun_merge_input_path(path_value):
        return MainWindow._detect_merge_input_mode(path_value) in ("sun", "chart")

    def start_processing(self):
        """Start the HDRI creation process."""
        # Temporarily disable Qt log handler to prevent crashes during subprocess calls
        if self.log_handler:
            logging.getLogger().removeHandler(self.log_handler)

        workflow = self.workflow_combo.currentData()
        run_step1, run_step2, run_step3, run_step4 = self.get_step_flags()
        step4_allowed = self.show_preset_combo.currentData() == "chj2"
        chj2_mode = step4_allowed
        auto_step4_chj2 = run_step4 and step4_allowed and (run_step1 or run_step2 or run_step3)
        stitch_engine = self.stitch_engine_combo.currentData() if run_step3 else None
        stitch_nuke_exe = None
        shared_nuke_exe = None
        nuke_merge_ocio_path = None
        ptgui_template_override_path = self.ptgui_template_override_input.text().strip() or None
        apply_ocio = run_step2
        # Make sure $OCIO reflects the current override toggle before reading it / launching
        # Nuke (IDT + final composite both inherit os.environ).
        self._apply_ocio_override()
        ocio_override = self._resolve_ocio_override()
        if self.ocio_override_checkbox.isChecked() and ocio_override is None:
            QMessageBox.warning(
                self,
                "OCIO override",
                "OCIO override が有効ですが、指定パスが有効な .ocio/.ocioz ファイルではありません:\n"
                f"{self.ocio_override_input.text().strip() or '(空)'}",
            )
            return
        ocio_config_path = str(os.environ.get("OCIO") or "").strip() if apply_ocio else None
        # When an OCIO override is active, X-E5 develops through the No-Filter look and
        # outputs carry a suffix so they don't collide with the plain "Fujifilm X-E5" IDT.
        idt_xe5_override_colorspace = XE5_NOFILTER_IDT_COLORSPACE if ocio_override else None
        idt_output_name_suffix = XE5_NOFILTER_OUTPUT_SUFFIX if ocio_override else None
        # DEV manual stitch: two explicit EXR folders (bracket + chart), both required.
        manual_bracket_dir = self.manual_bracket_input.text().strip() if self.is_dev_session else ""
        manual_chart_dir = self.manual_chart_input.text().strip() if self.is_dev_session else ""
        manual_stitch_active = bool(self.is_dev_session and run_step3 and manual_bracket_dir and manual_chart_dir)
        if manual_stitch_active:
            bad = [d for d in (manual_bracket_dir, manual_chart_dir) if not Path(d).is_dir()]
            if bad:
                if self.log_handler:
                    logging.getLogger().addHandler(self.log_handler)
                QMessageBox.warning(self, "入力エラー", "手動stitchフォルダが無効です:\n" + "\n".join(bad))
                return
        queued_input_dirs = getattr(self, "_queued_input_dirs", None)
        is_queue_continuation = bool(getattr(self, "_is_queue_continuation", False))
        self._is_queue_continuation = False
        if not is_queue_continuation:
            self._batch_results = []
            # New batch: mint a run id so every log line of this run is greppable
            # out of the day's concatenated log, and remember it for the END banner.
            self._run_id = new_run_id()
            self._run_started_monotonic = time.monotonic()
        set_log_run_id(getattr(self, "_run_id", None))
        if queued_input_dirs:
            all_input_dirs = [str(d).strip() for d in queued_input_dirs if str(d).strip()]
            self._queued_input_dirs = None
        elif manual_stitch_active:
            # The main input folder is unused in manual mode; the worker stages from the
            # two explicit folders. Use the bracket dir as the nominal processing dir.
            all_input_dirs = [manual_bracket_dir]
        else:
            all_input_dirs = self.get_input_dirs()
        if (run_step1 or run_step2 or run_step3) and not manual_stitch_active:
            invalid = [d for d in all_input_dirs if not Path(d).is_dir()] if all_input_dirs else []
            if not all_input_dirs or invalid:
                if self.log_handler:
                    logging.getLogger().addHandler(self.log_handler)
                msg = "有効な入力フォルダを選択してください。"
                if invalid:
                    msg += "\n無効なフォルダ:\n" + "\n".join(invalid)
                QMessageBox.warning(self, "入力エラー", msg)
                return
        process_input_dir = all_input_dirs[0] if all_input_dirs else ""
        self._dir_queue = list(all_input_dirs[1:])
        merge_input_mode = self._detect_merge_input_mode(process_input_dir)
        sun_merge_mode = merge_input_mode in ("sun", "chart")

        if not (run_step1 or run_step2 or run_step3 or run_step4):
            QMessageBox.warning(
                self, "実行ステップ未選択",
                "少なくとも1つのステップを ON にしてください。"
            )
            return

        if run_step4 and not step4_allowed:
            QMessageBox.warning(
                self,
                "Step 4 実行条件",
                "Step 4 は CHJ2 show preset 選択時のみ有効です。",
            )
            return

        # Darktable and IDT cannot coexist.
        if workflow == "darktable" and run_step2:
            run_step2 = False
            apply_ocio = False
            self.step2_only_checkbox.setChecked(False)
            if not (run_step1 or run_step2 or run_step3 or run_step4):
                QMessageBox.warning(
                    self,
                    "実行ステップ未選択",
                    "Darktable では IDT は無効です。少なくとも1つのステップを ON にしてください。",
                )
                return
            auto_step4_chj2 = run_step4 and step4_allowed and (run_step1 or run_step2 or run_step3)

        selected_nuke_entry = self.nuke_combo.currentData()
        if isinstance(selected_nuke_entry, str) and selected_nuke_entry.startswith("nuke::"):
            candidate = selected_nuke_entry.split("::", 1)[1]
            if candidate and Path(candidate).is_file():
                shared_nuke_exe = candidate

        needs_nuke = (
            (run_step2 and apply_ocio)
            or (run_step3 and stitch_engine == "nuke_merge")
            or run_step4
        )
        if needs_nuke and (not shared_nuke_exe):
            nuke_versions = self.config.find_nuke_versions()
            _preferred_label, shared_nuke_exe = select_preferred_nuke_version(nuke_versions)

        idt_backend_pref = None
        idt_nuke_exe = None
        idt_output_format = "exr"
        idt_output_bit_depth = "16"
        if run_step2 and apply_ocio:
            selected = self.nuke_combo.currentData()
            if selected is None:
                QMessageBox.critical(
                    self, "IDT Tool Error",
                    "IDT backend が選択されていません。"
                )
                return

            if isinstance(selected, str) and selected.startswith("nuke::"):
                idt_backend_pref = "nuke"
                idt_nuke_exe = selected.split("::", 1)[1]
            else:
                idt_backend_pref = str(selected).strip().lower()

            if (not idt_nuke_exe) and shared_nuke_exe:
                idt_nuke_exe = shared_nuke_exe
            if idt_backend_pref == "nuke" and (not idt_nuke_exe or not Path(idt_nuke_exe).is_file()):
                QMessageBox.critical(
                    self, "IDT Tool Error",
                    "Nuke backend が選択されていますが、Nuke 実行ファイルが見つかりません。"
                )
                return
            if idt_backend_pref != "nuke":
                QMessageBox.critical(
                    self, "IDT Tool Error",
                    "IDT は Nuke backend のみ対応しています。"
                )
                return

            idt_output_format = str(self.idt_output_format_combo.currentData() or "exr").strip().lower()
            idt_output_bit_depth = str(self.idt_output_bit_depth_combo.currentData() or "16").strip()
            if idt_output_format not in ("exr", "tiff"):
                idt_output_format = "exr"
            if idt_output_bit_depth not in ("16", "32"):
                idt_output_bit_depth = "16"

        # Validate darktable if selected
        if workflow == "darktable":
            ok, message = self.config.validate_darktable()
            if not ok:
                QMessageBox.critical(self, "Darktable Error", message)
                return
            color_suffix = self.config.darktable_icc.stem if (not apply_ocio and self.config.darktable_icc) else None
        else:
            color_suffix = "raw"

        if run_step3 and stitch_engine == "ptgui":
            ok, message = self.config.validate_ptgui()
            if not ok:
                QMessageBox.warning(self, "PTGui 未検出", message)
                return
            if ptgui_template_override_path and not Path(ptgui_template_override_path).is_file():
                QMessageBox.warning(
                    self,
                    "テンプレート未検出",
                    f"指定したPTGuiテンプレートが見つかりません:\n{ptgui_template_override_path}",
                )
                return
        elif run_step3 and stitch_engine == "nuke_merge":
            if not self.config.nuke_script.is_file():
                QMessageBox.warning(
                    self,
                    "Nuke Merge未検出",
                    f"nuke_merge.py が見つかりません:\n{self.config.nuke_script}",
                )
                return
            if not self.config.nuke_file.is_file():
                QMessageBox.warning(
                    self,
                    "Nuke Mergeテンプレート未検出",
                    f"Nukeテンプレートが見つかりません:\n{self.config.nuke_file}",
                )
                return
            selected = self.nuke_combo.currentData()
            if isinstance(selected, str) and selected.startswith("nuke::"):
                stitch_nuke_exe = selected.split("::", 1)[1]
            else:
                stitch_nuke_exe = shared_nuke_exe
            if not stitch_nuke_exe or not Path(stitch_nuke_exe).is_file():
                QMessageBox.warning(
                    self,
                    "Nuke Merge未検出",
                    "Nuke Merge には Nuke 実行ファイルが必要です。IDTバックエンドで Nuke を選択するか、Nuke をインストールしてください。",
                )
                return

        had_manual_final_sun = bool(self.final_sun_exr_input.text().strip())
        if run_step4 and (not auto_step4_chj2) and not had_manual_final_sun:
            self._auto_fill_final_sun_exr_from_normal()
        final_template_path = self.final_template_input.text().strip() or None
        final_normal_exr = self.final_normal_exr_input.text().strip() or None
        final_sun_exr = self.final_sun_exr_input.text().strip() or None
        if final_sun_exr and not Path(final_sun_exr).is_file() and not had_manual_final_sun:
            final_sun_exr = None
        final_output_dir = self.final_output_dir_input.text().strip() or None
        if run_step4:
            if not auto_step4_chj2:
                if not final_normal_exr or not Path(final_normal_exr).is_file():
                    QMessageBox.warning(self, "通常EXR未検出", f"通常 panorama EXR が見つかりません:\n{final_normal_exr}")
                    return
                if final_sun_exr:
                    if not Path(final_sun_exr).is_file():
                        QMessageBox.warning(self, "Sun EXR未検出", f"sun panorama EXR が見つかりません:\n{final_sun_exr}")
                        return
                    if not self.config.final_hdri_nuke_script.is_file():
                        QMessageBox.warning(self, "Final comp script未検出", f"script が見つかりません:\n{self.config.final_hdri_nuke_script}")
                        return
                    if not final_template_path or not Path(final_template_path).is_file():
                        QMessageBox.warning(self, "テンプレート未検出", f"Nukeテンプレートが見つかりません:\n{final_template_path}")
                        return

        # Validate required external tools (fatal)
        def _tool_missing_message(tool_value, tool_name):
            if isinstance(tool_value, Path):
                if not tool_value.is_file():
                    return f"{tool_name} が見つかりません。\n{tool_value}"
                return None
            if not shutil.which(str(tool_value)):
                return f"{tool_name} が PATH にありません。\n{tool_value}"
            return None

        uses_libraw = run_step1 and (apply_ocio or workflow != "darktable")
        requires_exiftool = uses_libraw or run_step2 or (run_step3 and stitch_engine == "ptgui")
        ocio_output_space = self._current_ocio_output_space().lower()
        requires_oiiotool = (
            run_step2
            and apply_ocio
            and idt_output_format == "exr"
            and ocio_output_space in {"acescg", "aces - acescg", "lin_ap1", "scene_linear"}
        ) or (
            run_step3
            and stitch_engine == "ptgui"
            and not run_step4
        ) or (
            run_step4
            and auto_step4_chj2
        ) or (
            run_step4
            and (not auto_step4_chj2)
            and not final_sun_exr
        )
        missing_tools = []

        if uses_libraw:
            libraw_error = _tool_missing_message(self.config.dcraw, "LibRaw (dcraw_emu)")
            if libraw_error:
                missing_tools.append(libraw_error)

        if requires_exiftool:
            exiftool_error = _tool_missing_message(self.config.exiftool, "exiftool")
            if exiftool_error:
                missing_tools.append(exiftool_error)

        if requires_oiiotool:
            oiiotool_error = _tool_missing_message("oiiotool", "oiiotool")
            if oiiotool_error:
                missing_tools.append(
                    oiiotool_error
                    + "\nEXR chromaticities 付与および master/4k/2k/1k final-set export に必要です。"
                )

        if auto_step4_chj2:
            try:
                import cv2  # noqa: F401
            except ImportError:
                missing_tools.append(
                    "cv2 (opencv-python) が見つかりません。\n"
                    "CHJ2 chart stitch の角度検出に必要です。\n"
                    "pip install opencv-python"
                )

        if missing_tools:
            message = (
                "\n\n".join(missing_tools)
                + "\n\n必要な外部ツールが不足しているため処理を中止します。"
            )
            QMessageBox.warning(self, "必須ツール未検出", message)
            return

        # Step2-only workflows depend on existing TIFF metadata for camera model / exposure.
        if run_step2 and apply_ocio and (not run_step1):
            if not self._confirm_step2_metadata(process_input_dir):
                if self.log_handler:
                    logging.getLogger().addHandler(self.log_handler)
                return

        # Disable UI during processing
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)  # Indeterminate progress
        if not is_queue_continuation:
            self.log_text.clear()
        step_labels = []
        if run_step1:
            step_labels.append("Step1 現像")
        if run_step2:
            step_labels.append("Step2 IDT")
        if run_step3:
            if stitch_engine == "nuke_merge":
                step_labels.append("Step3 マージ(Nuke / THETA Z1)")
            else:
                step_labels.append("Step3 スティッチ(PTGui)")
        if run_step4:
            if auto_step4_chj2:
                step_labels.append("Step4 CHJ2 自動 Final Composite")
            else:
                step_labels.append("Step4 Final HDRI Output")
        self.log_text.append("処理を開始します")
        all_dirs_for_log = [process_input_dir] + list(self._dir_queue)
        if len(all_dirs_for_log) == 1:
            self.log_text.append(f"入力フォルダ: {process_input_dir}")
        else:
            self.log_text.append(f"入力フォルダ ({len(all_dirs_for_log)} 件):")
            for i, d in enumerate(all_dirs_for_log, 1):
                self.log_text.append(f"  {i}. {d}")
        self.log_text.append(f"Sun merge mode: {'ON' if sun_merge_mode else 'OFF'}")
        self.log_text.append(f"実行ステップ: {', '.join(step_labels)}\n")
        if run_step2 and apply_ocio:
            self.log_text.append(f"IDT backend: {self.nuke_combo.currentText()}\n")
            depth_label = self.idt_output_bit_depth_combo.currentText()
            fmt_label = self.idt_output_format_combo.currentText()
            self.log_text.append(f"IDT output: {fmt_label} / {depth_label}\n")
            if auto_step4_chj2:
                self.log_text.append("IDT auto-override: CHJ2 full auto では *_sun を TIFF 32-bit float で出力\n")
            self.log_text.append(f"キャッシュモード: {'ON' if self.cache_mode_checkbox.isChecked() else 'OFF'}\n")
            if self.delete_cache_checkbox.isChecked():
                self.log_text.append("完了後にキャッシュ削除 (Step1+Step2): ON\n")
        if run_step3 and stitch_engine == "ptgui" and ptgui_template_override_path:
            self.log_text.append(f"PTGuiテンプレート override: {ptgui_template_override_path}\n")
        if run_step3 and stitch_engine == "nuke_merge" and stitch_nuke_exe:
            self.log_text.append(f"Nuke Merge: {stitch_nuke_exe}\n")
        if run_step3 and chj2_mode:
            self.log_text.append("CHJ2 stitch filter: X-E5 以外の入力は Step3 でスキップ\n")
        if manual_stitch_active:
            self.log_text.append("DEV 手動stitch: 2フォルダ (bracket + chart) を変換構造にステージング\n")
            self.log_text.append(f"  bracket: {manual_bracket_dir}\n")
            self.log_text.append(f"  chart:   {manual_chart_dir}\n")
        if run_step4:
            self.log_text.append(f"Final template: {final_template_path}\n")
            if auto_step4_chj2:
                self.log_text.append("Final mode: CHJ2 auto pair (_bracket + _bracket_sun)\n")
                self.log_text.append(f"Auto pair scan root: {process_input_dir}\n")
            else:
                self.log_text.append(f"Final normal EXR: {final_normal_exr}\n")
                self.log_text.append(f"Final sun EXR: {final_sun_exr}\n")
                if final_output_dir:
                    self.log_text.append(f"Final output dir: {final_output_dir}\n")

        if run_step2 and apply_ocio:
            if not ocio_config_path:
                QMessageBox.critical(
                    self,
                    "OCIO Config Error",
                    "OCIO env var is not set. CHJ2 IDT requires the launcher-provided OCIO config.",
                )
                return
            if not Path(ocio_config_path).is_file():
                QMessageBox.critical(
                    self,
                    "OCIO Config Error",
                    f"OCIO config not found:\n{ocio_config_path}",
                )
                return

        # Start worker thread
        worker_kwargs = dict(
            stitch_engine=stitch_engine,
            ptgui_template_path=self.ptgui_xe5_template_path,
            ptgui_sun_template_path=self.ptgui_xe5_sun_template_path,
            ptgui_theta_template_path=self.ptgui_theta_template_path,
            ptgui_template_override_path=ptgui_template_override_path,
            stitch_nuke_exe=stitch_nuke_exe,
            shared_nuke_exe=shared_nuke_exe,
            run_step1=run_step1,
            run_step2=run_step2,
            run_step3=run_step3,
            run_step4=run_step4,
            auto_step4_chj2=auto_step4_chj2,
            chj2_mode=chj2_mode,
            cache_mode=self.cache_mode_checkbox.isChecked(),
            delete_cache_after=(self.cache_mode_checkbox.isChecked() and self.delete_cache_checkbox.isChecked()),
            dxo_input_mode=self.dxo_input_checkbox.isChecked(),
            final_normal_exr=final_normal_exr,
            final_sun_exr=final_sun_exr,
            final_template_path=final_template_path,
            final_output_dir=final_output_dir,
            idt_mode=apply_ocio,
            idt_ocio_config_path=ocio_config_path,
            idt_xe5_override_colorspace=idt_xe5_override_colorspace,
            idt_output_name_suffix=idt_output_name_suffix,
            idt_backend_pref=idt_backend_pref,
            idt_nuke_exe=idt_nuke_exe,
            idt_output_format=idt_output_format,
            idt_output_bit_depth=idt_output_bit_depth,
            sun_merge_mode=sun_merge_mode,
            nuke_merge_ocio_path=nuke_merge_ocio_path,
            manual_stitch_bracket_dir=(manual_bracket_dir or None) if manual_stitch_active else None,
            manual_stitch_chart_dir=(manual_chart_dir or None) if manual_stitch_active else None,
        )
        self._worker_base_args = (self.config, workflow, color_suffix)
        self._worker_kwargs = worker_kwargs
        self._current_processing_dir = process_input_dir

        # Capture the user's GUI selections for this run so the log records what
        # was actually requested per step (not just that a run happened).
        def _combo_label(combo):
            try:
                return combo.currentText().strip() or str(combo.currentData())
            except Exception:
                return str(getattr(combo, "currentData", lambda: "")())
        show_label = _combo_label(self.show_preset_combo)
        step_choices = []
        if run_step1:
            step_choices.append(
                f"Step1 現像(RAW→TIFF): workflow={workflow}"
                + (", input=DxO DNG only (RAF無視)" if self.dxo_input_checkbox.isChecked() else "")
                + (f", suffix={color_suffix}" if color_suffix else "")
            )
        if run_step2:
            if apply_ocio:
                step_choices.append(
                    f"Step2 IDT: backend={idt_backend_pref or '?'}, "
                    f"out={idt_output_format or 'tiff'}/{idt_output_bit_depth}bit, "
                    f"OCIO={ocio_config_path or '(none)'}"
                    + (f", OVERRIDE={ocio_override} (X-E5->{idt_xe5_override_colorspace}, "
                       f"suffix=_{idt_output_name_suffix})" if ocio_override else "")
                )
            else:
                step_choices.append("Step2 メタデータ反映 (IDT無効)")
        if run_step3:
            s3 = f"Step3 スティッチ: engine={stitch_engine or 'ptgui'}"
            if ptgui_template_override_path:
                s3 += f", template_override={ptgui_template_override_path}"
            if manual_stitch_active:
                s3 += " [DEV manual: bracket+chart]"
            step_choices.append(s3)
        if run_step4:
            if auto_step4_chj2:
                step_choices.append("Step4 sun合成: CHJ2 auto (step3出力をペアリング)")
            else:
                step_choices.append(
                    f"Step4 sun合成: 単発, template={final_template_path or '(none)'}"
                )
        nuke_label = None
        try:
            nuke_label = self.nuke_combo.currentText().strip()
        except Exception:
            nuke_label = None

        self._log_run_banner(
            process_input_dir,
            all_input_dirs,
            run_step1, run_step2, run_step3, run_step4,
            workflow,
            is_queue_continuation,
            manual_stitch_active,
            show_label=show_label,
            step_choices=step_choices,
            nuke_label=nuke_label,
        )
        self.worker = WorkerThread(self.config, process_input_dir, workflow, color_suffix, **worker_kwargs)
        self.worker.progress_update.connect(self.update_progress)
        self.worker.warning_popup.connect(self.on_worker_warning_popup)
        self.worker.finished.connect(self.processing_finished)
        self.worker.start()

    def cancel_processing(self):
        if not self.worker or not self.worker.isRunning():
            return
        self.log_text.append("キャンセル要求を送信しました...")
        self.cancel_btn.setEnabled(False)
        self.worker.request_abort()

    def update_progress(self, message):
        """Update progress in the log output."""
        self.log_text.append(str(message or ""))

    def _log_run_banner(self, process_dir, all_input_dirs, run_step1, run_step2,
                        run_step3, run_step4, workflow, is_queue_continuation,
                        manual_stitch_active, show_label=None, step_choices=None,
                        nuke_label=None):
        """Write a per-run START banner to the daily log file.

        Records the show (project preset) and the user's per-step (Step1~4)
        choices, so the log shows what each run was actually asked to do — not
        just that a run happened. Only the first input of a batch opens a run;
        queued continuations log a lighter per-input line under the same run id.
        This is what lets one run be isolated in a day's concatenated log.
        """
        run_id = getattr(self, "_run_id", "-")
        steps = [s for s, on in (
            ("Step1", run_step1), ("Step2", run_step2),
            ("Step3", run_step3), ("Step4", run_step4),
        ) if on] or ["(none)"]
        if is_queue_continuation:
            logging.info("------------------------------------------------------------------------")
            logging.info(f"RUN CONT  input -> {process_dir}")
            return
        bar = "========================================================================"
        logging.info(bar)
        logging.info(
            f"RUN START id={run_id}  show={show_label or '?'}  "
            f"workflow={workflow}  steps={'+'.join(steps)}"
        )
        if nuke_label:
            logging.info(f"  nuke: {nuke_label}")
        if manual_stitch_active:
            logging.info("  mode: DEV manual stitch (bracket + chart folders)")
        # Per-step user choices.
        logging.info("  choices:")
        for line in (step_choices or ["(no step selected)"]):
            logging.info(f"    - {line}")
        logging.info(f"  inputs ({len(all_input_dirs)}):")
        for d in all_input_dirs:
            logging.info(f"    - {d}")
        logging.info(bar)

    def _log_run_end_banner(self):
        """Write a per-run END banner (status tally + elapsed) to the log file."""
        run_id = getattr(self, "_run_id", "-")
        results = getattr(self, "_batch_results", []) or []
        total = len(results)
        failed = [r for r in results if not r.get("success")]
        succeeded = total - len(failed)
        started = getattr(self, "_run_started_monotonic", None)
        elapsed = f"{time.monotonic() - started:.1f}s" if started else "?"
        bar = "========================================================================"
        logging.info(bar)
        logging.info(
            f"RUN END   id={run_id}  {succeeded}/{total} succeeded, "
            f"{len(failed)} failed  elapsed={elapsed}"
        )
        logging.info(bar)

    def processing_finished(self, success, message):
        """Handle completion of processing."""
        # Re-enable Qt log handler after subprocess work is done
        if self.log_handler:
            logging.getLogger().addHandler(self.log_handler)

        if success:
            self.log_text.append(f"\n✓ 完了: HDRI作成が完了しました。\n{message}")
        else:
            self.log_text.append(f"\n✗ エラー: HDRI作成に失敗しました。\n{message}")

        current_dir = str(getattr(self, "_current_processing_dir", "") or self.dir_input.text() or "").strip()
        result = {
            "input_dir": current_dir,
            "success": bool(success),
            "message": str(message or "").strip(),
        }
        self._batch_results.append(result)
        status_label = "SUCCESS" if success else "FAILED"
        first_line = result["message"].splitlines()[0] if result["message"] else ""
        logging.info(f"HDRI input result: {status_label} - {current_dir} - {first_line}")

        # Clean up worker thread AFTER UI updates to avoid Qt conflicts
        if PYSIDE_VERSION == 6:
            from PySide6.QtCore import QTimer
        else:
            from PySide2.QtCore import QTimer

        pending = list(getattr(self, "_dir_queue", []))
        cancelled = (not success) and ("キャンセル" in str(message or "").lower() or "cancel" in str(message or "").lower())
        if pending and not cancelled:
            next_dir = pending.pop(0)

            def start_next():
                if self.worker:
                    self.worker.deleteLater()
                    self.worker = None
                
                self._dir_queue = pending
                self._queued_input_dirs = [next_dir] + list(pending)
                self._is_queue_continuation = True
                self.dir_input.setText(next_dir)
                self.log_text.append(f"\n--- 次のフォルダを処理します: {next_dir} ---\n")
                self.start_processing()

            QTimer.singleShot(100, start_next)
            return

        if self._batch_results:
            total = len(self._batch_results)
            failed = [item for item in self._batch_results if not item.get("success")]
            succeeded = total - len(failed)
            self.log_text.append(
                f"\n=== Batch summary: {succeeded}/{total} succeeded, {len(failed)} failed ==="
            )
            logging.info(f"HDRI batch summary: {succeeded}/{total} succeeded, {len(failed)} failed")
            for idx, item in enumerate(self._batch_results, 1):
                mark = "OK" if item.get("success") else "FAILED"
                self.log_text.append(f"  {idx}. [{mark}] {item.get('input_dir') or '(unknown input)'}")
                logging.info(f"HDRI batch item {idx}: {mark} - {item.get('input_dir') or '(unknown input)'}")
                if not item.get("success"):
                    detail = str(item.get("message") or "").splitlines()
                    if detail:
                        self.log_text.append(f"     {detail[0]}")
                        logging.info(f"HDRI batch item {idx} detail: {detail[0]}")

        # Batch fully drained: close the run with an END banner, then clear the
        # run id so any stray log lines before the next run are not misattributed.
        self._log_run_end_banner()
        set_log_run_id(None)

        self.progress_bar.setVisible(False)
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)

        if self.worker:
            def cleanup():
                if self.worker:
                    if self.worker.isRunning():
                        self.worker.wait(1000)
                    self.worker.deleteLater()
                    self.worker = None

            QTimer.singleShot(100, cleanup)


def main():
    """Main entry point.

    - Always launch GUI.
    """

    app = QApplication(sys.argv)

    # Apply dark theme using qdarktheme
    qdarktheme.setup_theme("dark")

    window = MainWindow()
    window.center_on_screen()
    window.show()

    # Use proper exit code handling
    exit_code = app.exec() if PYSIDE_VERSION == 6 else app.exec_()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

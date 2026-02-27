#!/usr/bin/env python3
"""
PySide UI for the HDRI tool - Compatible with both PySide2 and PySide6
"""
import sys
import os
import shutil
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
        QFileDialog, QGroupBox, QProgressBar, QMessageBox, QCheckBox
    )
    from PySide6.QtCore import Qt, QThread, Signal
    PYSIDE_VERSION = 6
except ImportError:
    try:
        from PySide2.QtWidgets import (
            QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
            QPushButton, QLabel, QLineEdit, QComboBox, QTextEdit,
            QFileDialog, QGroupBox, QProgressBar, QMessageBox, QCheckBox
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
    run_exiftool, run_ptgui_stitch
)
from create_hdri_darktable import process_with_darktable
import logging
import re


class WorkerThread(QThread):
    """Worker thread for processing RAW files without blocking the UI."""
    progress_update = Signal(str)
    warning_popup = Signal(str)
    finished = Signal(bool, str)

    def __init__(
        self,
        config,
        input_dir,
        workflow,
        nuke_exe,
        color_name,
        color_suffix=None,
        ptgui_enabled=False,
        ptgui_template_path=None,
        *,
        chj2_mode=False,
        chj2_ocioz_path=None,
    ):
        super().__init__()
        self.config = config
        self.dng_dir = Path(input_dir)
        self.workflow = workflow
        self.nuke_exe = nuke_exe
        self.color_name = color_name
        self.color_suffix = color_suffix
        self.ptgui_enabled = ptgui_enabled
        self.ptgui_template_path = Path(ptgui_template_path) if ptgui_template_path else None
        self.chj2_mode = chj2_mode
        self.chj2_ocioz_path = Path(chj2_ocioz_path) if chj2_ocioz_path else None
        self._abort = False
        self._template_warning_shown = False

    def safe_emit(self, signal, *args):
        """Emit signal with small delay to avoid overwhelming Qt event loop."""
        if not self._abort:
            signal.emit(*args)
            import time
            time.sleep(0.01)  # 10ms delay between signals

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
            out = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace")
            vals = [v.strip() for v in out.splitlines() if v.strip()]
            return vals[0] if vals else None
        except Exception:
            return None

    @staticmethod
    def _normalize_camera_model(model):
        if not model:
            return ""
        return str(model).strip().upper()

    def _resolve_ptgui_template_for_model(self, camera_model):
        model_norm = self._normalize_camera_model(camera_model)
        if model_norm == "X-E5" and self.ptgui_template_path and self.ptgui_template_path.is_file():
            return self.ptgui_template_path
        return None

    def _resolve_idt_tool(self):
        # Force Nuke for CHJ2 IDT until OCIO CLI/pyocio are validated
        pref = "nuke"
        ocioconvert_path = shutil.which("ocioconvert")

        if pref in ("pyocio", "python", "oiio"):
            if self._can_use_pyocio():
                return "pyocio", None
            return "missing_pyocio", None

        if pref in ("ocio", "ocioconvert"):
            if not ocioconvert_path:
                return "missing_ocio", None
            return "ocio", ocioconvert_path

        if pref in ("auto", ""):
            if ocioconvert_path:
                return "ocio", ocioconvert_path
            if self._can_use_pyocio():
                return "pyocio", None
            return "nuke", None

        return "nuke", None

    def _can_use_pyocio(self):
        try:
            import OpenImageIO  # noqa: F401
            return True
        except Exception:
            return False

    def _run_ocioconvert(self, ocioconvert_path, ocioz_path, input_tiff, ocio_in, output_tiff):
        output_tiff.parent.mkdir(exist_ok=True)
        env = os.environ.copy()
        env["OCIO"] = str(ocioz_path)
        cmd = [
            ocioconvert_path,
            str(input_tiff),
            ocio_in,
            str(output_tiff),
            "ACEScg",
        ]
        return run_command(cmd, "OCIO(IDT→ACEScg TIFF)", env=env)

    def _run_pyocio(self, ocioz_path, input_tiff, ocio_in, output_tiff):
        import OpenImageIO as oiio

        output_tiff.parent.mkdir(exist_ok=True)

        src = oiio.ImageBuf(str(input_tiff))
        if not src.initialized():
            err = src.geterror()
            self.progress_update.emit(f"⚠ OIIO read error: {err or input_tiff}")
            return False

        dst = oiio.ImageBuf()
        ok = oiio.ImageBufAlgo.colorconvert(
            dst,
            src,
            ocio_in,
            "ACEScg",
            True,
            "",
            "",
            str(ocioz_path),
        )
        if not ok:
            err = dst.geterror()
            self.progress_update.emit(f"⚠ OCIO変換失敗: {err or input_tiff}")
            return False

        # Write 16-bit TIFF (matches Nuke output style)
        dst.set_write_format(oiio.TypeDesc("uint16"))
        if not dst.write(str(output_tiff)):
            err = dst.geterror()
            self.progress_update.emit(f"⚠ OIIO write error: {err or output_tiff}")
            return False

        return True

    def run(self):
        """Execute the HDRI creation process."""
        try:
            # Ensure Qt signals work properly in thread
            import time
            time.sleep(0.1)

            # Find RAW files
            self.safe_emit(self.progress_update, f"RAWファイル検索: {self.dng_dir}")
            raw_exts = {".dng", ".raf", ".arw"}
            raw_files = [f for f in self.dng_dir.rglob("*") if f.suffix.lower() in raw_exts]

            if not raw_files:
                self.safe_emit(self.finished, False, f"No RAW files found in: {self.dng_dir}")
                return

            self.safe_emit(self.progress_update, f"RAWファイル数: {len(raw_files)}")

            # Stage 1: RAW -> TIFF (all)
            self.progress_update.emit("\nStep 1/3: 現像（RAW→TIFF）開始")
            processed_dirs = {}
            raw_items = []

            for i, raw_path in enumerate(raw_files, 1):
                directory = raw_path.parent
                export_dir = directory / "K_CreateHDRI_exported"
                export_dir.mkdir(exist_ok=True)

                self.progress_update.emit(f"[{i}/{len(raw_files)}] Converting: {raw_path.name}")

                if self.chj2_mode or self.workflow != "darktable":
                    final_tiff = process_with_libraw(
                        self.config,
                        raw_path,
                        export_dir,
                        self.color_suffix,
                        chj2_mode=self.chj2_mode,
                    )
                else:
                    final_tiff = process_with_darktable(
                        self.config,
                        raw_path,
                        export_dir,
                        color_suffix=self.color_suffix,
                    )

                if not final_tiff:
                    self.progress_update.emit(f"⚠ Failed to convert: {raw_path.name}")
                    continue

                processed_dirs[directory] = export_dir
                raw_items.append((raw_path, final_tiff, export_dir))
                self.progress_update.emit(f"✓ TIFF作成: {raw_path.name}")

            if not raw_items:
                self.finished.emit(False, "No files were processed successfully.")
                return

            # Stage 2: IDT (optional) + EXIF copy
            if self.chj2_mode:
                if not self.chj2_ocioz_path or not self.chj2_ocioz_path.is_file():
                    self.finished.emit(False, "CHJ2 mode enabled but OCIOZ path is not set/valid")
                    return

                idt_tool, ocioconvert_path = self._resolve_idt_tool()
                if idt_tool == "missing_ocio":
                    self.finished.emit(False, "K_HDRI_IDT_TOOL=ocio but ocioconvert not found in PATH")
                    return
                if idt_tool == "missing_pyocio":
                    self.finished.emit(False, "K_HDRI_IDT_TOOL=pyocio but OpenImageIO is not available")
                    return

                tool_label = "Nuke"
                self.progress_update.emit(f"\nStep 2/3: IDT 適用 ({tool_label})")

                model_to_ocio = {
                    "X-E5": "Fujifilm X-E5",
                    "X-H2": "Fujifilm X-H2",
                    "ILCE-7RM5": "Sony ILCE-7RM5",
                }

                nuke_triplets = []
                acescg_outputs = []
                for i, (raw_path, tiff_path, export_dir) in enumerate(raw_items, 1):
                    model = self._detect_camera_model(raw_path)
                    self.progress_update.emit(f"[{i}/{len(raw_items)}] 検出カメラ: {model} / ファイル: {raw_path.name}")

                    ocio_in = model_to_ocio.get(model)
                    # Always keep raw TIFF and copy EXIF (same as non-CHJ2)
                    self.progress_update.emit(f"  EXIF コピー: {raw_path.name} → {tiff_path.name}")
                    run_exiftool(self.config, raw_path, tiff_path)

                    if not ocio_in:
                        self.progress_update.emit(f"⚠ 未対応カメラモデル: '{model}' -> IDT適用をスキップ")
                    else:
                        acescg_exr = export_dir / f"{raw_path.stem}_ACEScg.exr"
                        self.progress_update.emit(f"IDT適用: {ocio_in} -> ACEScg EXR 出力: {acescg_exr.name}")
                        # Keep triplets for backward compatibility
                        nuke_triplets.extend([str(tiff_path), ocio_in, str(acescg_exr)])
                        acescg_outputs.append((raw_path, acescg_exr))

                    self.progress_update.emit(f"✓ Completed: {raw_path.name}")

                if nuke_triplets:
                    nuke_cmd = [
                        self.nuke_exe,
                        "-t",
                        str(Path(__file__).resolve().parent / "nuke_chj2_apply_idt.py"),
                        str(self.chj2_ocioz_path),
                        "ACEScg",
                        "ACEScg",
                        *nuke_triplets,
                    ]
                    ok = run_command(nuke_cmd, "Nuke(IDT→ACEScg EXR)", capture_output=False, isolate_qt=True)
                    if ok:
                        for raw_path, acescg_exr in acescg_outputs:
                            if acescg_exr.exists():
                                self.progress_update.emit(f"  ✓ EXR作成 (メタデータ保持): {acescg_exr.name}")
                            else:
                                self.progress_update.emit(f"⚠ IDT出力なし: {acescg_exr.name}")
                    else:
                        self.progress_update.emit("⚠ Nuke IDT が失敗しました。")
            else:
                self.progress_update.emit("\nStep 2/3: メタデータ反映")
                for i, (raw_path, tiff_path, _export_dir) in enumerate(raw_items, 1):
                    self.progress_update.emit(f"  EXIF コピー: {raw_path.name} → {tiff_path.name}")
                    run_exiftool(self.config, raw_path, tiff_path)
                    self.progress_update.emit(f"✓ Completed: {raw_path.name}")

            # Optional PTGui stitch (LibRaw/CHJ2 only)
            if self.ptgui_enabled and (self.workflow == "libraw" or self.chj2_mode):
                self.progress_update.emit("\nStep 3/3: PTGui スティッチ開始")
                ptgui_inputs = {}
                ptgui_camera_models = {}
                for raw_path, tiff_path, export_dir in raw_items:
                    ptgui_inputs.setdefault(export_dir, []).append(tiff_path)
                    cam_model = self._detect_camera_model(raw_path)
                    if cam_model:
                        ptgui_camera_models.setdefault(export_dir, set()).add(cam_model)

                for export_dir, inputs in ptgui_inputs.items():
                    inputs_sorted = sorted(inputs, key=lambda p: Path(p).name)
                    self.progress_update.emit(f"PTGui: {export_dir}")
                    camera_models = ptgui_camera_models.get(export_dir, set())
                    model_norms = {self._normalize_camera_model(m) for m in camera_models if m}
                    expected_template = str(self.ptgui_template_path) if self.ptgui_template_path else "(K_SHOW not set)"
                    template_path = None
                    if model_norms == {"X-E5"}:
                        template_path = self._resolve_ptgui_template_for_model("X-E5")
                        self.progress_update.emit(f"  PTGuiテンプレート候補: {expected_template}")
                    if template_path:
                        self.progress_update.emit(f"  PTGuiテンプレート使用: {template_path}")
                    else:
                        self.progress_update.emit("  PTGuiテンプレート使用: なし（createproject）")
                    if not template_path and not self._template_warning_shown:
                        self.warning_popup.emit(
                            "PTGuiテンプレートが見つからないか、X-E5以外のカメラが検出されました。"
                            " 結果が正しくない可能性があります。createproject で続行します。"
                        )
                        self._template_warning_shown = True

                    if not run_ptgui_stitch(
                        self.config,
                        export_dir,
                        inputs_sorted,
                        output_ext="exr",
                        project_template=template_path,
                    ):
                        self.finished.emit(False, f"PTGui stitch failed: {export_dir}")
                        return
                self.progress_update.emit("✓ PTGui スティッチ完了")

            if self.chj2_mode:
                self.progress_update.emit("\n✓ CHJ2 処理完了（Step 1-3）")
                export_folders_str = [str(p) for p in processed_dirs.values()]
                output_lines = [
                    "出力:",
                    "  - Raw TIFF",
                    "  - ACEScg EXR (IDT適用済み)",
                ]
                if self.ptgui_enabled:
                    output_lines.append("  - PTGui スティッチ")
                result_msg = "\n".join(output_lines) + "\n\n出力フォルダ:\n" + "\n".join(export_folders_str)
                self.finished.emit(True, result_msg)
                return

            if self.workflow == "libraw":
                self.progress_update.emit("\n✓ LibRaw TIFF 変換完了")
                export_folders_str = [str(p) for p in processed_dirs.values()]
                self.progress_update.emit("出力フォルダ:\n" + "\n".join(export_folders_str))
                output_lines = [
                    "出力:",
                    "  - Raw TIFF",
                ]
                if self.ptgui_enabled:
                    output_lines.append("  - PTGui スティッチ")
                result_msg = "\n".join(output_lines) + "\n\n出力フォルダ:\n" + "\n".join(export_folders_str)
                self.finished.emit(True, result_msg)
                return

            # Merge in Nuke
            self.progress_update.emit("\nStarting Nuke merge process...")
            export_folders_str = [str(p) for p in processed_dirs.values()]
            nuke_cmd = [
                self.nuke_exe, "-t", self.config.nuke_script,
                *export_folders_str, self.config.nuke_file, self.color_name
            ]

            if not run_command(nuke_cmd, "Nuke", capture_output=False, isolate_qt=True):
                self.finished.emit(False, "Nuke merge failed. Check logs for details.")
                return

            self.progress_update.emit("\n✓ HDRI creation completed successfully!")
            result_msg = f"Export folders:\n" + "\n".join(export_folders_str)
            self.finished.emit(True, result_msg)

        except Exception as e:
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
        self.show_ocioz_path = self._build_show_ocioz_path()
        self.ptgui_xe5_template_path = self._build_ptgui_template_path()
        self.worker = None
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
            self.worker.terminate()
            self.worker.wait()
        event.accept()

    @staticmethod
    def _build_show_ocioz_path():
        k_show = os.environ.get("K_SHOW", "")
        if not k_show:
            return ""
        return os.path.join(
            k_show,
            "ColorManagement/OCIO/20260218_OCIO_ACES2.0/config/20260218/"
            "fn-nuke_kassen-config-v1.0.0_aces-v1.3_ocio-v2.1.ocioz",
        )

    @staticmethod
    def _build_ptgui_template_path():
        k_show = os.environ.get("K_SHOW", "")
        if not k_show:
            return ""
        return os.path.join(k_show, "ColorManagement/PTGuiTemplate/X-E5_ACEScg_Panorama.pts")

    def init_ui(self):
        """Initialize the user interface."""
        self.setWindowTitle(f"HDRI作成ツール (PySide{PYSIDE_VERSION})")
        self.setMinimumSize(800, 600)

        # Central widget
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)

        # Input Directory Selection
        dir_group = QGroupBox("入力フォルダ（Camera Raw）")
        dir_layout = QHBoxLayout()
        self.dir_input = QLineEdit()
        self.dir_input.setPlaceholderText("RAW（DNG/RAF/ARW）を含むフォルダを選択…")
        dir_browse_btn = QPushButton("参照…")
        dir_browse_btn.clicked.connect(self.browse_directory)
        dir_layout.addWidget(self.dir_input)
        dir_layout.addWidget(dir_browse_btn)
        dir_group.setLayout(dir_layout)
        layout.addWidget(dir_group)

        # Show Preset
        preset_group = QGroupBox("Show Preset")
        preset_layout = QVBoxLayout()
        self.show_preset_combo = QComboBox()
        self.show_preset_combo.addItem("None", "none")
        self.show_preset_combo.addItem("CHJ2", "chj2")
        self.show_preset_combo.currentIndexChanged.connect(self.on_show_preset_changed)
        preset_layout.addWidget(self.show_preset_combo)
        preset_group.setLayout(preset_layout)
        layout.addWidget(preset_group)

        # Step 1: Develop
        workflow_group = QGroupBox("Step 1: 現像")
        workflow_layout = QVBoxLayout()
        self.workflow_combo = QComboBox()
        self.workflow_combo.addItem("LibRaw（RAW→TIFF）", "libraw")
        if self.config.platform == "win32":
            self.workflow_combo.addItem(
                "Darktable（Rec.2020 TIFF→EXR ACEScg / Theta Z1 / Windowsのみ）",
                "darktable"
            )
        self.workflow_combo.currentIndexChanged.connect(self.on_workflow_changed)
        workflow_layout.addWidget(self.workflow_combo)
        workflow_group.setLayout(workflow_layout)
        layout.addWidget(workflow_group)

        # Step 2: IDT
        ocio_group = QGroupBox("Step 2: IDTを適用（任意）")
        ocio_layout_v = QVBoxLayout()

        nuke_label = QLabel("Nuke バージョン")
        ocio_layout_v.addWidget(nuke_label)
        self.nuke_combo = QComboBox()
        ocio_layout_v.addWidget(self.nuke_combo)

        self.chj2_checkbox = QCheckBox("CHJ2")
        ocio_layout_v.addWidget(self.chj2_checkbox)

        # Display OCIO path
        self.ocio_display_label = QLabel(
            f"OCIO Config: {self.show_ocioz_path if self.show_ocioz_path else '(K_SHOW not set)'}"
        )
        self.ocio_display_label.setWordWrap(True)
        self.ocio_display_label.setVisible(False)
        ocio_layout_v.addWidget(self.ocio_display_label)

        # Show/hide label based on checkbox state
        self.chj2_checkbox.toggled.connect(self.ocio_display_label.setVisible)

        ocio_group.setLayout(ocio_layout_v)
        layout.addWidget(ocio_group)

        # Step 3: Stitch
        ptgui_group = QGroupBox("Step 3: スティッチ（任意）")
        ptgui_layout = QVBoxLayout()
        self.ptgui_checkbox = QCheckBox("PTGuiでスティッチ")
        self.ptgui_license_note = QLabel("※ PTGuiのライセンスが必要です。")
        self.ptgui_license_note.setWordWrap(True)
        ptgui_layout.addWidget(self.ptgui_checkbox)
        ptgui_layout.addWidget(self.ptgui_license_note)
        ptgui_group.setLayout(ptgui_layout)
        layout.addWidget(ptgui_group)

        # Store OCIO path
        self.ocioz_path = self.show_ocioz_path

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

        # Populate Nuke versions after log_text is created
        self.populate_nuke_versions()

        # Control Buttons
        button_layout = QHBoxLayout()
        self.start_btn = QPushButton("処理開始")
        self.start_btn.clicked.connect(self.start_processing)
        self.clear_btn = QPushButton("ログクリア")
        self.clear_btn.clicked.connect(self.log_text.clear)
        button_layout.addStretch()
        button_layout.addWidget(self.start_btn)
        button_layout.addWidget(self.clear_btn)
        layout.addLayout(button_layout)

    def browse_directory(self):
        """Open directory browser dialog."""
        directory = QFileDialog.getExistingDirectory(
            self, "Select DNG Directory", str(Path.home())
        )
        if directory:
            self.dir_input.setText(directory)

    def on_show_preset_changed(self, _index=None):
        preset = self.show_preset_combo.currentData()
        if preset == "none":
            # Reset form controls to default state.
            self.workflow_combo.setCurrentIndex(0)  # LibRaw
            self.chj2_checkbox.setChecked(False)
            self.ptgui_checkbox.setChecked(False)

            default_nuke_index = 0
            for idx in range(self.nuke_combo.count()):
                if "Nuke 16" in self.nuke_combo.itemText(idx):
                    default_nuke_index = idx
                    break
            if self.nuke_combo.count() > 0:
                self.nuke_combo.setCurrentIndex(default_nuke_index)

            self.ocioz_path = self.show_ocioz_path
            self.ocio_display_label.setText(
                f"OCIO Config: {self.ocioz_path if self.ocioz_path else '(K_SHOW not set)'}"
            )
            return

        if preset != "chj2":
            return

        self.workflow_combo.setCurrentIndex(0)  # LibRaw
        self.chj2_checkbox.setChecked(True)
        self.ptgui_checkbox.setChecked(True)

        # Prefer Nuke 16.x if available.
        nuke16_index = -1
        for idx in range(self.nuke_combo.count()):
            if "Nuke 16" in self.nuke_combo.itemText(idx):
                nuke16_index = idx
                break
        if nuke16_index >= 0:
            self.nuke_combo.setCurrentIndex(nuke16_index)
        else:
            QMessageBox.warning(
                self,
                "Show Preset",
                "Nuke 16 が見つかりません。利用可能なバージョンを使用します。",
            )

        self.ocioz_path = self.show_ocioz_path
        self.ocio_display_label.setText(
            f"OCIO Config: {self.ocioz_path if self.ocioz_path else '(K_SHOW not set)'}"
        )

        if not self.ocioz_path:
            QMessageBox.warning(
                self,
                "Show Preset",
                "K_SHOW が未設定のため Show IDT パスを設定できませんでした。",
            )

    def on_worker_warning_popup(self, message):
        QMessageBox.warning(self, "PTGui テンプレート", message)


    def populate_nuke_versions(self):
        """Populate Nuke version combo box.

        Preference:
        - Select Nuke 16.x by default if found (recommended for OCIO/ACES2.0 compatibility).
        """
        nuke_versions = self.config.find_nuke_versions()
        if not nuke_versions:
            self.nuke_combo.addItem("Nukeが見つかりません", None)
            self.log_text.append("⚠ 警告: Nukeが見つかりません")
            return

        preferred_index = 0
        for idx, (version_name, exe_path) in enumerate(nuke_versions.items()):
            self.nuke_combo.addItem(version_name, str(exe_path))
            if "Nuke 16" in version_name:
                preferred_index = idx

        self.nuke_combo.setCurrentIndex(preferred_index)

    def on_workflow_changed(self):
        """Handle workflow selection changes."""
        workflow = self.workflow_combo.currentData()
        if workflow == "darktable":
            ok, message = self.config.validate_darktable()
            if not ok:
                QMessageBox.warning(self, "Darktable Validation Failed", message)
                self.workflow_combo.setCurrentIndex(0)  # Reset to LibRaw

    def start_processing(self):
        """Start the HDRI creation process."""
        # Temporarily disable Qt log handler to prevent crashes during subprocess calls
        if self.log_handler:
            logging.getLogger().removeHandler(self.log_handler)

        workflow = self.workflow_combo.currentData()
        ptgui_enabled = self.ptgui_checkbox.isChecked()
        apply_ocio = self.chj2_checkbox.isChecked()
        ocioz_path = self.ocioz_path if apply_ocio else None
        dng_dir = self.dir_input.text().strip()
        process_input_dir = dng_dir
        if not process_input_dir or not Path(process_input_dir).is_dir():
            # Re-enable log handler before returning
            if self.log_handler:
                logging.getLogger().addHandler(self.log_handler)
            QMessageBox.warning(
                self, "入力エラー",
                "有効な入力フォルダを選択してください。"
            )
            return

        nuke_exe = self.nuke_combo.currentData()

        # CHJ2はLibRaw固定
        if apply_ocio and workflow == "darktable":
            workflow = "libraw"
            self.workflow_combo.setCurrentIndex(0)

        # Force Nuke for CHJ2 IDT until OCIO CLI/pyocio are validated
        pref = "nuke"
        ocioconvert_path = shutil.which("ocioconvert")
        has_pyocio = False
        if pref in ("pyocio", "python", "oiio", "auto", ""):
            try:
                import OpenImageIO  # noqa: F401
                has_pyocio = True
            except Exception:
                has_pyocio = False

        if pref in ("ocio", "ocioconvert") and not ocioconvert_path:
            QMessageBox.critical(
                self, "OCIO Error",
                "K_HDRI_IDT_TOOL=ocio ですが ocioconvert が見つかりません。"
            )
            return
        if pref in ("pyocio", "python", "oiio") and not has_pyocio:
            QMessageBox.critical(
                self, "OCIO Error",
                "K_HDRI_IDT_TOOL=pyocio ですが OpenImageIO が利用できません。"
            )
            return

        if pref in ("nuke",):
            idt_requires_nuke = True
        elif pref in ("ocio", "ocioconvert"):
            idt_requires_nuke = False
        elif pref in ("pyocio", "python", "oiio"):
            idt_requires_nuke = False
        else:
            idt_requires_nuke = not (ocioconvert_path or has_pyocio)

        needs_nuke = workflow == "darktable" or (apply_ocio and idt_requires_nuke)
        if needs_nuke and not nuke_exe:
            QMessageBox.warning(
                self, "Nuke未検出",
                "Nukeが見つかりません。インストール状況を確認してください。"
            )
            return

        # Validate darktable if selected
        if workflow == "darktable":
            ok, message = self.config.validate_darktable()
            if not ok:
                QMessageBox.critical(self, "Darktable Error", message)
                return
            color_name = "Rec2020"
            color_suffix = self.config.darktable_icc.stem if (not apply_ocio and self.config.darktable_icc) else None
        else:
            color_name = "raw"
            color_suffix = "raw"

        if ptgui_enabled and workflow == "darktable":
            QMessageBox.warning(
                self,
                "PTGui",
                "PTGui スティッチは IDT 適用後（LibRaw/CHJ2）のみ対応です。Darktable はスキップします。",
            )
            ptgui_enabled = False

        if ptgui_enabled:
            ok, message = self.config.validate_ptgui()
            if not ok:
                QMessageBox.warning(self, "PTGui 未検出", message)
                ptgui_enabled = False

        # Warn if exiftool is missing (non-fatal)
        exiftool_warning = None
        if isinstance(self.config.exiftool, Path):
            if not self.config.exiftool.is_file():
                exiftool_warning = (
                    "exiftool が見つかりません。\n"
                    f"{self.config.exiftool}\n\n"
                    "EXIF コピーはスキップされます。"
                )
        else:
            if not shutil.which(str(self.config.exiftool)):
                exiftool_warning = (
                    "exiftool が PATH にありません。\n"
                    f"{self.config.exiftool}\n\n"
                    "EXIF コピーはスキップされます。"
                )
        if exiftool_warning:
            QMessageBox.warning(self, "exiftool未検出", exiftool_warning)

        # Disable UI during processing
        self.start_btn.setEnabled(False)
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)  # Indeterminate progress
        self.log_text.clear()
        self.log_text.append("HDRI作成処理を開始します...\n")

        if apply_ocio and ocioz_path:
            if not Path(ocioz_path).is_file():
                QMessageBox.critical(
                    self,
                    "OCIO Config Error",
                    f"OCIO config not found:\n{ocioz_path}\n\nK_SHOW設定やパスを確認してください。",
                )
                return

            # Warn if using older Nuke with .ocioz (OCIO v2 zip)
            if str(ocioz_path).lower().endswith(".ocioz"):
                ver = self._parse_nuke_version(nuke_exe)
                if ver and ver < (16, 0):
                    QMessageBox.warning(
                        self,
                        "Nuke Version Warning",
                        "CHJ2 のOCIO(.ocioz)は Nuke 16+ 推奨です。"
                    )

        # Start worker thread
        self.worker = WorkerThread(
            self.config,
            process_input_dir,
            workflow,
            nuke_exe,
            color_name,
            color_suffix,
            ptgui_enabled=ptgui_enabled,
            ptgui_template_path=self.ptgui_xe5_template_path,
            chj2_mode=apply_ocio,
            chj2_ocioz_path=ocioz_path,
        )
        self.worker.progress_update.connect(self.update_progress)
        self.worker.warning_popup.connect(self.on_worker_warning_popup)
        self.worker.finished.connect(self.processing_finished)
        self.worker.start()

    @staticmethod
    def _parse_nuke_version(nuke_exe):
        try:
            name = Path(nuke_exe).stem
        except Exception:
            return None
        m = re.search(r"Nuke(\\d+)\\.(\\d+)", name)
        if not m:
            return None
        return int(m.group(1)), int(m.group(2))

    def update_progress(self, message):
        """Update progress in the log output."""
        self.log_text.append(message)

    def processing_finished(self, success, message):
        """Handle completion of processing."""
        # Re-enable Qt log handler after subprocess work is done
        if self.log_handler:
            logging.getLogger().addHandler(self.log_handler)

        self.progress_bar.setVisible(False)
        self.start_btn.setEnabled(True)

        # Log completion instead of showing modal dialog
        if success:
            self.log_text.append(f"\n✓ 完了: HDRI作成が完了しました。\n{message}")
        else:
            self.log_text.append(f"\n✗ エラー: HDRI作成に失敗しました。\n{message}")

        # Clean up worker thread AFTER UI updates to avoid Qt conflicts
        if self.worker:
            # Use QTimer to defer cleanup, avoiding immediate deletion during signal handling
            if PYSIDE_VERSION == 6:
                from PySide6.QtCore import QTimer
            else:
                from PySide2.QtCore import QTimer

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
    window.show()

    # Use proper exit code handling
    exit_code = app.exec() if PYSIDE_VERSION == 6 else app.exec_()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

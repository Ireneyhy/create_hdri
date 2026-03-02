#!/usr/bin/env python3
import logging
import os

from create_hdri_core import run_command, build_output_basename


def to_darktable_path(path_value):
	"""Return a darktable-cli friendly path string."""
	if path_value is None:
		return path_value
	return str(path_value).replace("\\", "/")


def _is_windows_unc(path_value):
	path_str = str(path_value)
	return path_str.startswith("\\\\") or path_str.startswith("//")


def _build_darktable_cmd(config, input_path, output_base, icc_path):
	return [
		str(config.darktable_cli),
		to_darktable_path(input_path),
		to_darktable_path(output_base),
		"--hq",
		"0",
		"--style",
		config.darktable_style,
		"--style-overwrite",
		"--out-ext",
		"tiff",
		"--icc-type",
		"file",
		"--icc-intent",
		"ABSOLUTE_COLORIMETRIC",
		"--icc-file",
		to_darktable_path(icc_path),
		"--verbose",
		"--core",
		"--conf",
		"plugins/imageio/format/tiff/bpp=16",
		"--conf",
		"plugins/imageio/format/tiff/bcompress=2",
		"--conf",
		"plugins/imageio/format/tiff/compresslevel=5",
	]


def process_with_darktable(
	config,
	dng_path,
	export_dir,
	color_suffix=None,
	should_abort=None,
	warn_callback=None,
):
	"""Converts a DNG to TIFF using darktable-cli."""
	if os.name == "nt":
		unc_paths = []
		if _is_windows_unc(dng_path):
			unc_paths.append(str(dng_path))
		if _is_windows_unc(export_dir):
			unc_paths.append(str(export_dir))
		if _is_windows_unc(config.darktable_icc):
			unc_paths.append(str(config.darktable_icc))
		if unc_paths:
			msg = (
				"darktable-cli では UNC パスをこのツールで安定利用できません。\n"
				"入力/出力/ICC をローカルドライブに移動して再実行してください。\n\n"
				f"検出された UNC パス:\n- " + "\n- ".join(unc_paths)
			)
			logging.warning(msg)
			if warn_callback:
				warn_callback(msg)
			return None

	output_base = export_dir / build_output_basename(dng_path, color_suffix)
	output_tiff = output_base.with_suffix(".tiff")
	output_tif = output_base.with_suffix(".tif")

	darktable_cmd = _build_darktable_cmd(config, dng_path, output_base, config.darktable_icc)

	if not run_command(darktable_cmd, "darktable-cli", should_abort=should_abort):
		return None

	if output_tiff.exists():
		return output_tiff
	if output_tif.exists():
		return output_tif

	logging.error(f"Expected TIFF output not found for: {dng_path}")
	return None

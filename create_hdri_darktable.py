#!/usr/bin/env python3
import logging
from pathlib import Path

from create_hdri_core import run_command, build_output_basename


def to_darktable_path(path_value):
	"""Return a forward-slash path string for darktable CLI on Windows."""
	if path_value is None:
		return path_value
	return str(path_value).replace("\\", "/")


def process_with_darktable(config, dng_path, export_dir, color_suffix=None):
	"""Converts a DNG to TIFF using darktable-cli."""
	output_base = export_dir / build_output_basename(dng_path, color_suffix)
	output_tiff = output_base.with_suffix(".tiff")
	output_tif = output_base.with_suffix(".tif")

	darktable_cmd = [
		str(config.darktable_cli),
		to_darktable_path(dng_path),
		to_darktable_path(output_base),
		"--hq",
		"0",
		"--style",
		config.darktable_style,
		"--style-overwrite",
		"--out-ext",
		"tiff",
		"--icc-intent",
		"ABSOLUTE_COLORIMETRIC",
		"--icc-file",
		to_darktable_path(config.darktable_icc),
		"--verbose",
		"--core",
		"--conf",
		"plugins/imageio/format/tiff/bpp=16",
		"--conf",
		"plugins/imageio/format/tiff/bcompress=2",
		"--conf",
		"plugins/imageio/format/tiff/compresslevel=5",
	]

	if not run_command(darktable_cmd, "darktable-cli"):
		return None

	if output_tiff.exists():
		return output_tiff
	if output_tif.exists():
		return output_tif

	logging.error(f"Expected TIFF output not found for: {dng_path}")
	return None

# Create HDRI

PySide-based HDRI processing tool for RAW development, OCIO/IDT conversion, PTGui stitching, and Nuke-based final HDRI output.

## Requirements

Python packages:

```bash
python3 -m pip install -r requirements.txt
```

External applications expected by the workflows:

- LibRaw `dcraw_emu`
- ExifTool
- OpenImageIO `oiiotool`
- PTGui
- Nuke
- darktable, for the darktable workflow on Windows

The application looks for common install locations and also supports environment-driven configuration used by studio launchers:

- `OCIO`: active OCIO config for Nuke/IDT workflows
- `K_TOOLS_ROOT`: optional root containing bundled tools/templates
- `K_SHOW`: optional show root used for show-specific templates/output paths
- `K_PRJ_CODE`: optional startup show preset selector
- `K_HDRI_FINAL_TEMPLATE`: optional default Nuke final-comp template

## Run

```bash
python3 app.py
```


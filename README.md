# LCSC for KiCad

LCSC is a KiCad IPC plugin that downloads EasyEDA parts from LCSC and saves their symbols, footprints, and 3D models in a selected folder.

## Features

- Download one or more LCSC part numbers in a single operation.
- Accept IDs separated by spaces, commas, or semicolons. IDs are normalized to uppercase and duplicates are removed.
- Save parts to the project folder at `libs/easyeda`, or choose another folder.
- Skip parts already present in the library by default. The overwrite option downloads them again.
- Track downloaded IDs in `lcsc_index.json`. Existing LCSC IDs found in the symbol library are added to the index.
- When the destination is inside the open project, register the symbol and footprint libraries in the project library tables. The plugin can also rewrite 3D model paths to use `${KIPRJMOD}`.
- Show download output and destination files in the activity log. Download work runs in a background thread.
- Save the selected destination and download options between sessions.
- Close automatically when KiCad exits (a running download is finished first).
- Allow custom-folder downloads when the IPC connection to KiCad is unavailable.

The plugin is an independent community project and is not affiliated with or endorsed by KiCad, LCSC, or EasyEDA. Review every downloaded symbol, pin assignment, footprint, and 3D model against the component manufacturer's documentation before using it in a design.

## Requirements

- KiCad with support for IPC plugins.
- The Python packages listed in `requirements.txt`: `kicad-python`, `easyeda2kicad`, `wxPython`, and `psutil`.

Enable the KiCad API in **Preferences → Plugins**. IPC plugins receive the connection socket and token from the KiCad process that launches them.

KiCad creates a plugin-specific Python environment and installs the declared dependencies when it loads the plugin. On Windows and macOS, KiCad supplies the Python interpreter used for this environment. On Linux, the available interpreter and binary wheels depend on the KiCad package and system. The plugin has currently been checked on Windows x64; macOS and Linux have not yet been verified. Linux installation may fail where a compatible `wxPython` wheel is unavailable.

## Installation

### KiCad Plugin and Content Manager

In KiCad's Plugin and Content Manager, select **Manage → Add Repository** and enter this URL:

```text
https://raw.githubusercontent.com/elVucko/KiCad-LCSC-Parts-Download/main/pcm/repository.json
```

Install **LCSC for KiCad** from the package list.

Before launching the plugin, enable the KiCad API in **Preferences → Plugins** and restart KiCad. On first start, KiCad creates the plugin's Python environment and installs its dependencies. The action appears as **LCSC - Download Part** after setup completes.

See the [KiCad IPC add-on documentation](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/for-addon-developers/) for plugin directory and environment details.

## Usage

1. Open the LCSC action from the PCB Editor or the Schematic Editor.
2. Enter one or more LCSC IDs, such as `C2040` or `C2040, C25804`.
3. Choose the project folder or a custom destination. A custom destination must be an absolute path.
4. Project-relative 3D model links are enabled by default. Optionally allow replacing existing symbols, footprints, and 3D models; this choice is not remembered.
5. Select **Download**. Use **Open folder** to view the destination.

The project destination is available for a saved project. It is `<project folder>/libs/easyeda`. Project-relative 3D paths are available only when the selected destination is inside the open project. With that option disabled, existing 3D model paths are left unchanged. If a project library table already uses the `easyeda` nickname for another library, the plugin stops and asks you to resolve that conflict instead of replacing the entry.

## Output

The selected destination contains the EasyEDA symbol library, footprint library, and 3D model folder:

- `easyeda.kicad_sym`
- `easyeda.pretty/`
- `easyeda.3dshapes/`

For project destinations, the plugin also updates `sym-lib-table` and `fp-lib-table` in the project folder. The part index is stored as `lcsc_index.json` in the selected destination.

## License

Distributed under the MIT License. See [`LICENSE`](LICENSE).

## Acknowledgements

This project is adapted from [KiCAD-EasyEDA-Parts](https://github.com/Yanndroid/KiCAD-EasyEDA-Parts) and uses [easyeda2kicad](https://github.com/uPesy/easyeda2kicad.py) to convert component data. See the respective upstream projects for their source and licensing information.

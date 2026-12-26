# LCSC for KiCad

LCSC is a KiCad IPC plugin that downloads EasyEDA parts from LCSC and saves their symbols, footprints, and 3D models in a selected folder.

| KiCad version | PCB Editor | Schematic Editor |
|---|---|---|
| 10 | Yes | Unofficial |
| 11 | Yes | Yes |

Tested on Windows x64 and Linux Mint (KiCad 10). macOS has not been verified yet.

## Screenshots

| Light theme | Dark theme |
|---|---|
| <img src="docs/images/main-light.png" alt="Main window, light theme" width="420"> | <img src="docs/images/main-dark.png" alt="Main window, dark theme" width="420"> |
| <img src="docs/images/preview-symbol-light.png" alt="Symbol preview, light theme" width="420"> | <img src="docs/images/preview-symbol-dark.png" alt="Symbol preview, dark theme" width="420"> |
| <img src="docs/images/preview-footprint-light.png" alt="Footprint preview, light theme" width="420"> | <img src="docs/images/preview-footprint-dark.png" alt="Footprint preview, dark theme" width="420"> |

### Library Manager

<p align="center">
  <img src="docs/images/library-manager.png" alt="Library Manager with component prices from distributors" width="860">
</p>

## Features

- **Library Manager** lists the parts in the selected library with their footprint and 3D model links, quantities, and totals. Double-click a row for price details.
- After **Download**, prices per piece are shown in the log and in Library Manager. They are not written to symbols.
- **Prices:** LCSC and JLCPCB need no keys; they are read from the public LCSC website and an undocumented JLCPCB address, so they may stop working when those sites change. Mouser, DigiKey, and Farnell (GBP) use your API keys.
- **Delete** removes symbols after confirmation and keeps a ZIP backup in `.lcsc-manager-backups`.
- **Compare** checks a symbol or footprint with the downloaded version. Manager data is stored in `lcsc_manager.json` beside the library.
- Optionally add Mouser, DigiKey, and Farnell part numbers to downloaded symbols.
- Shows whether an entered part is already in the selected library, not there yet, or incomplete.
- Optional dark theme (applied the next time the plugin is opened).
- Preview the 2D symbol and footprint of the first entered LCSC ID before downloading. Scroll to zoom, drag to pan, and double-click (or select **Fit view**) to fit the drawing. Multi-unit symbols have one tab per unit. The preview uses a temporary folder and does not change your libraries, project tables, or settings.
- Download one or more LCSC part numbers in a single operation.
- Accept IDs separated by spaces, commas, or semicolons. IDs are normalized to uppercase and duplicates are removed.
- Save parts to the project folder at `libs/easyeda`, or choose another folder.
- Skip parts already present in the library by default. The overwrite option downloads them again and may replace your manual edits, including a footprint shared by several parts.
- Reuse an existing footprint when another part has the same footprint name.
- Track downloaded IDs in `lcsc_index.json`. Existing LCSC IDs found in the symbol library are added to the index.
- When the destination is inside the open project, register the symbol and footprint libraries in the project library tables. The plugin can also rewrite 3D model paths to use `${KIPRJMOD}`.
- Show download output and destination files in the activity log. Download work runs in a background thread.
- Save the selected destination and download options between sessions.
- Close automatically when KiCad exits (a running download is finished first).
- Allow custom-folder downloads when the IPC connection to KiCad is unavailable.

The plugin is an independent community project and is not affiliated with or endorsed by KiCad, LCSC, or EasyEDA. Review every downloaded symbol, pin assignment, footprint, and 3D model against the component manufacturer's documentation before using it in a design.

## Requirements

- KiCad 10 or newer, with the KiCad API enabled.
- An internet connection for installing dependencies and downloading parts.
- The Python packages listed in `requirements.txt`: `kicad-python`, `easyeda2kicad`, `wxPython`, and `psutil`.

Enable the KiCad API in **Preferences → Plugins**. IPC plugins receive the connection socket and token from the KiCad process that launches them.

KiCad creates a plugin-specific Python environment and installs the declared dependencies when it loads the plugin. On Windows and macOS, KiCad supplies the Python interpreter used for this environment. On Linux, the available interpreter and binary wheels depend on the KiCad package and system. Linux installation may fail where a compatible `wxPython` wheel is unavailable.

## Installation

### KiCad Plugin and Content Manager

In KiCad's Plugin and Content Manager, select **Manage → Add Repository** and enter this URL:

```text
https://raw.githubusercontent.com/elVucko/KiCad-LCSC-Parts-Download/main/pcm/repository.json
```

Install **LCSC for KiCad** from the package list.

Before launching the plugin, enable the KiCad API in **Preferences → Plugins** and restart KiCad. On first start, KiCad creates the plugin's Python environment and installs its dependencies. The action appears as **LCSC - Download Part** after setup completes.

### Install from File

Download `lcsc-parts.zip` from the [latest release](https://github.com/elVucko/KiCad-LCSC-Parts-Download/releases), then select **Install from File** in the Plugin and Content Manager. Do not use the "Source code" archives.

See the [KiCad IPC add-on documentation](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/for-addon-developers/) for plugin directory and environment details.

## Usage

1. Open the LCSC action from the PCB Editor or the Schematic Editor (unofficial on KiCad 10, see Known issues).
2. Enter one or more LCSC IDs, such as `C2040` or `C2040, C25804`.
3. Choose the project folder or a custom destination. A custom destination must be an absolute path.
4. Project-relative 3D model links are enabled by default. Optionally allow replacing existing symbols, footprints, and 3D models; this choice is not remembered.
5. Optionally select **Preview** to inspect the first entered part without saving anything. **Download** in the preview closes it and downloads all entered IDs.
6. Select **Download**. Use **Open folder** to view the destination.

The project destination is available for a saved project. It is `<project folder>/libs/easyeda`. Project-relative 3D paths are available only when the selected destination is inside the open project. With that option disabled, existing 3D model paths are left unchanged. If a project library table already uses the `easyeda` nickname for another library, the plugin stops and asks you to resolve that conflict instead of replacing the entry.

## Distributor part numbers

Open **Settings** (the gear button), enter your own API keys, and tick the distributors to write. **Test connection** checks a key.

| Distributor | Where to get a key | Symbol field |
|---|---|---|
| Mouser | [Search API](https://www.mouser.com/api-search/) | `Mouser Part Number` |
| DigiKey | [Developer portal](https://developer.digikey.com/): production app with Product Information V4 | `DigiKey Part Number` |
| Farnell / element14 | [Partner portal](https://partner.element14.com/) | `Farnell Part Number` |

A number is written only when the manufacturer part number matches exactly and the manufacturer agrees. Existing values are kept. To fill fields for a part you already have, enter its LCSC ID and select **Download** again. Keys are stored unencrypted in the plugin settings file on your computer.

## API limits

Distributors limit how many requests you can send. The plugin spaces its requests and, when a limit is reached, waits and retries once or stops asking that distributor. The other distributors continue.

| Distributor | Per minute | Per day | Pause between requests |
|---|---|---|---|
| Mouser | 30 | 1000 | 2.1 s |
| DigiKey | 120 | 1000 | 0.55 s |
| Farnell / element14 | 2 per second | 1000 | 0.55 s |
| LCSC | not published | not published | 1 s |
| JLCPCB | not published | not published | 1 s |

Limits are indicative and can differ between accounts and change over time, so check your distributor account. A part can need two requests (part number lookup and price). Updating 100 parts for the first time can take about 7 minutes because of the Mouser limit.

## Output

The selected destination contains the EasyEDA symbol library, footprint library, and 3D model folder:

- `easyeda.kicad_sym`
- `easyeda.pretty/`
- `easyeda.3dshapes/`

For project destinations, the plugin also updates `sym-lib-table` and `fp-lib-table` in the project folder. The part index is stored as `lcsc_index.json` in the selected destination.

## Known issues

**KiCad 10:** the plugin button may stop responding in the PCB Editor after the Schematic Editor has been opened, or vice versa (KiCad issue #23802). Close KiCad completely and open the project again to restore it. KiCad 10 officially supports IPC plugins in the PCB Editor only.

## Troubleshooting

If something goes wrong, check the activity log and `lcsc_parts_errors.log` in the system temporary folder (`%TEMP%` on Windows). Please [open an issue](https://github.com/elVucko/KiCad-LCSC-Parts-Download/issues) with your KiCad version, operating system, the LCSC ID and the relevant log lines.

## Support

If this plugin saves you time, you can support its development:

[![GitHub Sponsors](https://img.shields.io/badge/GitHub_Sponsors-Support-ea4aaa?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/elVucko)
[![PayPal](https://img.shields.io/badge/PayPal-Donate-0070ba?logo=paypal&logoColor=white)](https://paypal.me/elvuckoo)

Thank you for supporting the project!

## License

Distributed under the MIT License. See [`LICENSE`](LICENSE).

## Acknowledgements

This project is adapted from [KiCAD-EasyEDA-Parts](https://github.com/Yanndroid/KiCAD-EasyEDA-Parts) and uses [easyeda2kicad](https://github.com/uPesy/easyeda2kicad.py) to convert component data. See the respective upstream projects for their source and licensing information.

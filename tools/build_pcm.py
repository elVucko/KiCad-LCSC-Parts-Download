"""Build the KiCad Plugin and Content Manager package and repository index."""
from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PCM_DIR = ROOT / "pcm"
PACKAGE_ID = "com.vucko.lcsc-parts"
PACKAGE_NAME = "LCSC for KiCad"
PACKAGE_VERSION = "2.4.0"
REPOSITORY_URL = (
    "https://raw.githubusercontent.com/elVucko/KiCad-LCSC-Parts-Download/main/pcm"
)


def _json_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _package_metadata() -> dict:
    return {
        "$schema": "https://go.kicad.org/pcm/schemas/v2",
        "name": PACKAGE_NAME,
        "description": "Preview and download LCSC parts and add their EasyEDA libraries to KiCad projects.",
        "description_full": (
            "An IPC plugin for downloading LCSC symbols, footprints and 3D models, with a 2D "
            "preview of the symbol and footprint before downloading. "
            "It can register libraries in the current project and create portable "
            "project-relative 3D model paths."
        ),
        "identifier": PACKAGE_ID,
        "type": "plugin",
        "author": {
            "name": "Vucko",
            "contact": {"web": "https://github.com/elVucko"},
        },
        "maintainer": {
            "name": "Vucko",
            "contact": {"web": "https://github.com/elVucko/KiCad-LCSC-Parts-Download"},
        },
        "license": "MIT",
        "resources": {
            "homepage": "https://github.com/elVucko/KiCad-LCSC-Parts-Download",
            "repository": "https://github.com/elVucko/KiCad-LCSC-Parts-Download",
        },
        "tags": ["lcsc", "easyeda", "ipc"],
        "versions": [
            {
                "version": PACKAGE_VERSION,
                "status": "stable",
                "kicad_version": "10.0",
                "runtime": "ipc",
            }
        ],
    }


def build() -> None:
    PCM_DIR.mkdir(parents=True, exist_ok=True)
    release_dir = PCM_DIR / "releases"
    release_dir.mkdir(exist_ok=True)
    archive_path = release_dir / "lcsc-parts.zip"

    with zipfile.ZipFile(
        archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        archive.writestr("metadata.json", _json_bytes(_package_metadata()))

        source_files = [
            ROOT / "LICENSE",
            ROOT / "README.md",
            ROOT / "plugin.json",
            ROOT / "lcsc_parts.py",
            ROOT / "requirements.txt",
        ]
        source_files.extend(
            path
            for path in (ROOT / "lcsc_parts").rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
        )
        source_files.extend(path for path in (ROOT / "icons").glob("*.png") if path.is_file())

        for source in sorted(source_files):
            archive.write(source, f"plugins/{source.relative_to(ROOT).as_posix()}")

        archive.write(ROOT / "icons" / "app_icon_64.png", "resources/icon.png")

    package_metadata = _package_metadata()
    archive_bytes = archive_path.read_bytes()
    version_data = package_metadata["versions"][0]
    version_data.update(
        {
            "download_url": f"{REPOSITORY_URL}/releases/{archive_path.name}",
            "download_sha256": hashlib.sha256(archive_bytes).hexdigest(),
            "download_size": len(archive_bytes),
            "install_size": sum(
                source.stat().st_size for source in source_files
            )
            + (ROOT / "icons" / "app_icon_64.png").stat().st_size
            + len(_json_bytes(_package_metadata())),
        }
    )

    packages_doc = {
        "$schema": "https://go.kicad.org/pcm/schemas/v2#/definitions/PackageArray",
        "packages": [package_metadata],
    }
    packages_bytes = _json_bytes(packages_doc)
    (PCM_DIR / "packages.json").write_bytes(packages_bytes)

    # Icons shown in the Plugin and Content Manager list, before installation.
    resources_path = PCM_DIR / "resources.zip"
    with zipfile.ZipFile(resources_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(ROOT / "icons" / "app_icon_64.png", f"{PACKAGE_ID}/icon.png")

    now = datetime.now(timezone.utc).replace(microsecond=0)
    repository_doc = {
        "$schema": "https://go.kicad.org/pcm/schemas/v2#/definitions/Repository",
        "name": "KiCAD LCSC Parts",
        "maintainer": {
            "name": "Vucko",
            "contact": {"web": "https://github.com/elVucko/KiCad-LCSC-Parts-Download"},
        },
        "packages": {
            "url": f"{REPOSITORY_URL}/packages.json",
            "sha256": hashlib.sha256(packages_bytes).hexdigest(),
            "update_timestamp": int(now.timestamp()),
            "update_time_utc": now.strftime("%Y-%m-%d %H:%M:%S"),
        },
        "resources": {
            "url": f"{REPOSITORY_URL}/resources.zip",
            "sha256": hashlib.sha256(resources_path.read_bytes()).hexdigest(),
            "update_timestamp": int(now.timestamp()),
            "update_time_utc": now.strftime("%Y-%m-%d %H:%M:%S"),
        },
        "schema_version": 2,
    }
    (PCM_DIR / "repository.json").write_bytes(_json_bytes(repository_doc))

    print(f"Created {archive_path.relative_to(ROOT)}")
    print(f"Created {(PCM_DIR / 'packages.json').relative_to(ROOT)}")
    print(f"Created {(PCM_DIR / 'repository.json').relative_to(ROOT)}")
    print(f"PCM repository URL: {REPOSITORY_URL}/repository.json")


if __name__ == "__main__":
    build()

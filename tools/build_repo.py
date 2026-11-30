"""
Builds an IRRSDK mod repo: packs every mod in `mods/` into `dist/<id>.sdkmod`, and regenerates
`irrsdk_repo.json` from the mods' `pyproject.toml`s.

Usage (from the repo root):
    python tools/build_repo.py

Works with any Python 3.11+, no dependencies.
"""

import hashlib
import json
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MODS_DIR = REPO_ROOT / "mods"
DIST_DIR = REPO_ROOT / "dist"
INDEX_FILE = REPO_ROOT / "irrsdk_repo.json"
REPO_INFO_FILE = REPO_ROOT / "repo.toml"

INDEX_FORMAT = 1
IGNORED = {"__pycache__", ".ruff_cache", ".mypy_cache", ".DS_Store"}

# Fixed timestamp so rebuilding unchanged mods gives byte-identical zips (and the same hashes)
ZIP_DATE = (2026, 1, 1, 0, 0, 0)


def pack_mod(mod_dir: Path) -> Path:
    """Packs a mod folder into a .sdkmod, returning the output path."""
    out = DIST_DIR / f"{mod_dir.name}.sdkmod"
    files = sorted(
        p
        for p in mod_dir.rglob("*")
        if p.is_file() and not any(part in IGNORED for part in p.parts) and p.suffix != ".pyc"
    )
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in files:
            # A .sdkmod must contain a single root folder, named the same as the zip
            arcname = f"{mod_dir.name}/{file.relative_to(mod_dir).as_posix()}"
            info = zipfile.ZipInfo(arcname, ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, file.read_bytes())
    return out


def mod_entry(mod_dir: Path, sdkmod: Path) -> dict:
    """Creates a mod's entry in the index."""
    pyproject = tomllib.loads((mod_dir / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject.get("project", {})
    sdkmod_cfg = pyproject.get("tool", {}).get("sdkmod", {})
    irrsdk_cfg = pyproject.get("tool", {}).get("irrsdk", {})

    authors = ", ".join(a.get("name", "") for a in project.get("authors", []) if a.get("name"))

    entry = {
        "id": mod_dir.name,
        "name": sdkmod_cfg.get("name", project.get("name", mod_dir.name)),
        "version": sdkmod_cfg.get("version", project.get("version", "0")),
        "author": authors or "Unknown Author",
        "description": project.get("description", ""),
        "download": sdkmod.relative_to(REPO_ROOT).as_posix(),
        "sha256": hashlib.sha256(sdkmod.read_bytes()).hexdigest(),
        "size": sdkmod.stat().st_size,
    }
    # Optional extras
    for key in ("replaces", "requires", "tags", "homepage"):
        if key in irrsdk_cfg:
            entry[key] = irrsdk_cfg[key]
    return entry


def main() -> None:
    DIST_DIR.mkdir(exist_ok=True)

    repo_info = {}
    if REPO_INFO_FILE.exists():
        repo_info = tomllib.loads(REPO_INFO_FILE.read_text(encoding="utf-8"))

    mods = []
    for mod_dir in sorted(p for p in MODS_DIR.iterdir() if p.is_dir() and p.name not in IGNORED):
        if not (mod_dir / "__init__.py").exists() or not (mod_dir / "pyproject.toml").exists():
            print(f"Skipping {mod_dir.name}: needs both __init__.py and pyproject.toml")
            continue
        sdkmod = pack_mod(mod_dir)
        mods.append(mod_entry(mod_dir, sdkmod))
        print(f"Packed {mod_dir.name} -> {sdkmod.relative_to(REPO_ROOT).as_posix()}")

    # Remove builds of mods which no longer exist
    known = {f"{m['id']}.sdkmod" for m in mods}
    for stale in DIST_DIR.glob("*.sdkmod"):
        if stale.name not in known:
            stale.unlink()
            print(f"Removed stale {stale.name}")

    index = {
        "format": INDEX_FORMAT,
        "name": repo_info.get("name", REPO_ROOT.name),
        "description": repo_info.get("description", ""),
        "mods": mods,
    }
    INDEX_FILE.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {INDEX_FILE.name} with {len(mods)} mod(s)")


if __name__ == "__main__":
    main()

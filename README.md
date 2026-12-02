# Default IRRSDK Repo

The default mod repo for the [Incursion Red River SDK](https://github.com/nameonascreen/IRRSDK).
The in-game mods menu lists everything here on its **Browse** tab, where you can install mods with
one click.

| Mod | Description |
|---|---|
| Enhanced Actions | Do more while moving: reload, swap gear and check your mag while sprinting, and cancel item draws. |
| Inventory Localization Fix | Fixes the inconsistent capitalization of the gear slot titles. |
| Secure Container | A Tarkov-style secure container: a gear slot below the backpack whose contents are kept when you die. Five tiers (Field, Recon, Titanium, Monarch, Sovereign), upgraded with cash at a toolbox on the hideout workbench. |
| Detection Markers | Shows an eye over enemies that are noticing you. It fills amber as they notice you and turns red once they've spotted you. Also shows your status above the health bar: [HIDDEN], [SEARCHING] or [IN COMBAT]. |
| Mag Check Counter | Shows the exact number of rounds left when you check a magazine. |

## Making your own repo

Any public git repo with an `irrsdk_repo.json` at its root can be a mod repo. Players add it from
the Browse tab, or with the console command `irrsdk_repo add <owner>/<repo>`.

The easiest way is to copy this repo's layout:

```
repo.toml               repo name + description
mods/<mod_id>/          one folder per mod: __init__.py + pyproject.toml
tools/build_repo.py     packs mods into dist/ and writes irrsdk_repo.json
dist/<mod_id>.sdkmod    generated
irrsdk_repo.json        generated
```

After changing a mod, bump its version in its `pyproject.toml`, run `python tools/build_repo.py`,
and commit everything. Players see an update on the Browse tab.

### pyproject.toml

```toml
[project]
name = "my_mod"                 # must match the folder name
version = "1.0"
description = "One line about what it does."
authors = [{ name = "You" }]

[tool.sdkmod]
name = "My Mod"                 # display name
supported_games = ["IRR"]

[tool.irrsdk]                   # optional
replaces = ["old_mod_id"]       # installed mods to remove when this one is installed
```

### irrsdk_repo.json (format 1)

```json
{
  "format": 1,
  "name": "Repo name",
  "description": "...",
  "mods": [
    {
      "id": "my_mod",
      "name": "My Mod",
      "version": "1.0",
      "author": "You",
      "description": "...",
      "download": "dist/my_mod.sdkmod",
      "sha256": "...",
      "size": 1234
    }
  ]
}
```

`download` is relative to the repo root, or a full `https://` URL. The game checks `sha256` before
installing.

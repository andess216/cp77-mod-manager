# CP77 Mod Manager

A small, single-file mod manager for **Cyberpunk 2077** on Windows. It installs mods, switches them on and off cleanly, and tells you *why* your mods stopped working by reading the mod frameworks' own logs. This Mod Manager was just something I needed for a modded playthrough of Cyberpunk, it is not designed to run 100+ mod setups, just the mods I use as you can tell by the features. **This code is AI assisted**

## Features

- **Install from a download.** Point it at a Nexus `.zip`, `.7z` or `.rar` (or an extracted folder) and it works out where the files go: game-folder layouts (`archive/`, `r6/`, `red4ext/`, `bin/`, …), loose `.archive` / `.xl` files, redscript `.reds` files, TweakXL `.yaml` / `.tweak` files, and Cyber Engine Tweaks mods (`init.lua`). Readmes and images are skipped.
- **Enable / disable / uninstall.** Disabling removes exactly the files that mod added. If a mod overwrote something, the previous file comes back: another mod's copy, or the original game file, which is backed up automatically.
- **Conflict handling.** If two mods ship the same file, it asks before one overwrites the other, and restores the right file when either is disabled.
- **Your edits are kept.** If a mod's config file was changed in the game folder, that change is saved into the manager's copy before the mod is disabled.
- **Sees everything that's installed.** Mods you installed by hand and the core frameworks (RED4ext, Cyber Engine Tweaks, redscript) are listed too, with versions read from the logs. Hand-installed mods can be *taken over* without moving any files.
- **Health check.** One click reads the RED4ext, Cyber Engine Tweaks, redscript, TweakXL and ArchiveXL logs from your last launch and reports:
  - frameworks that failed to start, and whether a game update is the cause ("mods last worked on 2.50, game is now 2.51")
  - script compilation failures, which mod was blamed, and the first error
  - missing requirements (tweak files without TweakXL, `.xl` files without ArchiveXL, scripts importing Codeware without Codeware)
  - broken plugin folders (e.g. a RED4ext plugin folder with no `.dll`)
  - stray files the game ignores, stale logs from before a game update
- **Warns after game updates.** When the game version changes, it opens the health check automatically.

## Download

Get `CP77 Mod Manager.exe` from the [Releases](../../releases) page, put it in its own folder, and run it. Should run normally.

## Usage

1. Start the app. It finds the game automatically (Steam, GOG, Epic), or asks for the folder.
2. **Install from file…** → pick a mod download (ZIP) It is then installed and enabled.
3. Double-click a mod to enable/disable it.
4. Blue rows are installed by hand. Double-click one, or use **Take over…**, so the manager can switch it on and off.
5. **Health check** tab → **Run check** after a launch if something isn't working.

Close the game before changing mods. The app locks while the game is running.

## How it works

- Each mod is unpacked into `staging/<mod name>/`, laid out like the game folder.
- Enabling copies those files into the game folder; `state.json` records which mod owns each file (a stack, so overlapping mods can be peeled off in any order).
- Files that existed before a mod was enabled are moved to `backups/` and restored when the last mod that replaced them is disabled.

## Limitations

- Mods that use a Nexus installer with options (FOMOD) aren't supported directly. Extract the download and use **Install from folder…** on the option you want.
- The core files of RED4ext, CET and redscript sit among the game's own files, so they can't be taken over. Install their downloads through the manager instead, and it will back up whatever they replace.
- No Nexus login, automatic downloads or load-order editing.

## Running from source

Needs Python 3.10+ on Windows (tkinter is included with the standard installer). `.7z` / `.rar` extraction uses 7-Zip if it's installed, otherwise Windows' built-in `tar`.

```
python cpmm.py                 # the window
python cpmm.py health          # health check in the terminal
python cpmm.py list            # everything installed
python cpmm.py install <file>  # also: enable, disable, uninstall, scan, adopt
```

Build the `.exe`:

```
pip install pyinstaller
pyinstaller --onefile --windowed --name "CP77 Mod Manager" --icon cpmm.ico --add-data "cpmm.ico;." cpmm.py
```

## Disclaimer

Unofficial fan tool, not affiliated with CD PROJEKT RED. Back up your saves. USE AT YOUR OWN DISCRETION.

#!/usr/bin/env python3
"""
CP77 Mod Manager - a small, dependency-free mod manager for Cyberpunk 2077.

How it works
  * Every mod is unpacked into  staging/<mod name>/  laid out exactly like the game folder.
  * Enabling a mod copies its files into the game folder and records which mod owns each file.
  * Disabling removes exactly those files again. If the mod had overwritten something, the
    previous file comes back (from another mod that also ships it, or from backups/ if it
    was a game file or a hand-installed file).
  * "Find existing mods" takes over mods you installed by hand, without moving anything.
  * The health check reads the RED4ext / Cyber Engine Tweaks / redscript / TweakXL /
    ArchiveXL logs from your last launch and checks every mod's requirements are installed.

Run with no arguments for the window, or `python cpmm.py --help` for the command line.
"""
from __future__ import annotations

import argparse
import ctypes
import filecmp
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath

APP_NAME = "CP77 Mod Manager"
FROZEN = getattr(sys, "frozen", False)  # running as the packaged .exe
# Data (config, state, staging, backups) lives next to the .exe / script.
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

GAME_EXE = "bin/x64/Cyberpunk2077.exe"
ROOT_DIRS = {"archive", "bin", "engine", "r6", "red4ext", "mods"}
SKIP_DIRS = {"fomod", "__macosx"}
DOC_EXTS = {".txt", ".md", ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
            ".url", ".html", ".htm", ".rtf", ".doc", ".docx"}
IGNORE_FILES = {"thumbs.db", ".ds_store", "desktop.ini"}
CET_DIR = "bin/x64/plugins/cyber_engine_tweaks"
CET_MODS = CET_DIR + "/mods"
ARCHIVE_MOD_DIR = "archive/pc/mod"
INVALID_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

OTHER_GAME_DIRS = [
    r"C:\GOG Games\Cyberpunk 2077",
    r"C:\Program Files (x86)\GOG Galaxy\Games\Cyberpunk 2077",
    r"C:\Program Files\Epic Games\Cyberpunk 2077",
]


# --------------------------------------------------------------------------- helpers

class ModError(Exception):
    """An error with a message meant for the user."""


class ConflictError(ModError):
    def __init__(self, conflicts: dict[str, str]):
        self.conflicts = conflicts
        owners = ", ".join(sorted(set(conflicts.values())))
        super().__init__(f"{len(conflicts)} file(s) are already provided by: {owners}")


def norm_rel(p) -> str:
    """Normalise a game-relative path to 'a/b/c' and refuse anything that could escape."""
    s = str(p).replace("\\", "/").strip("/")
    parts = PurePosixPath(s).parts
    if not parts or any(x in ("", ".", "..") or ":" in x for x in parts):
        raise ModError(f"Unsafe path inside the mod: {p}")
    return "/".join(parts)


def sanitize_name(name: str) -> str:
    name = INVALID_NAME_CHARS.sub("", name).strip().rstrip(". ")
    return name or "Mod"


def parse_download_name(source: Path) -> tuple[str, str]:
    """(mod name, version) from a Nexus download name; version is '' if unknown."""
    stem = source.name if source.is_dir() else source.stem
    if stem.lower().endswith(".tar"):
        stem = stem[:-4]
    # new style:  TweakXL 4197 1.12.2 2026-11-13T09-01Z bWY8WhwOP
    m = re.match(r"^(.+?) \d+ (\S+) \d{4}-\d{2}-\d{2}T\d{2}-\d{2}Z \S+$", stem)
    if m:
        return sanitize_name(m.group(1)), m.group(2)
    # old style:  Name-1234-1-2-3-1699999999
    m = re.match(r"^(.*?)-\d+-([0-9A-Za-z]+(?:-[0-9A-Za-z]+)*)-\d{9,11}$", stem)
    if m:
        return sanitize_name(m.group(1).replace("_", " ")), m.group(2).replace("-", ".")
    return sanitize_name(stem.replace("_", " ")), ""


def default_mod_name(source: Path) -> str:
    return parse_download_name(source)[0]


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _latest_logs(d: Path, pattern: str, n: int = 6) -> list[Path]:
    if not d.is_dir():
        return []
    logs = [p for p in d.glob(pattern) if p.is_file() and not p.is_symlink()]
    return sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)[:n]


def detect_versions(game: Path) -> dict[str, str]:
    """Versions reported by the frameworks' own logs, keyed by normalised name."""
    v: dict[str, str] = {}
    for log in _latest_logs(game / "red4ext/logs", "red4ext-*.log"):
        txt = read_text(log)
        m = re.search(r"RED4ext \(v([\w.\-]+)\)", txt)
        if m:
            v.setdefault("red4ext", m.group(1))
        for name, ver in re.findall(r"\] ([^\[\]]+?) \(version: ([^,]+), author", txt):
            v.setdefault(_norm(name), ver.strip())
    cet = re.findall(r"CET version v?([\w.\-]+)", read_text(game / CET_DIR / "cyber_engine_tweaks.log"))
    if cet:
        v["cyberenginetweaks"] = v["cet"] = cet[-1]
    return v


def guess_version(versions: dict[str, str], name: str, files: list[str]) -> str:
    if _norm(name) in versions:
        return versions[_norm(name)]
    for rel in files:
        parts = rel.split("/")
        if len(parts) > 3 and parts[0].lower() == "red4ext" and parts[1].lower() == "plugins":
            if _norm(parts[2]) in versions:
                return versions[_norm(parts[2])]
    return ""


@dataclass
class Framework:
    name: str
    version: str
    files: list[str]


FRAMEWORK_FILES = (
    ("RED4ext", ("red4ext/RED4ext.dll", "bin/x64/winmm.dll")),
    ("Cyber Engine Tweaks", ("bin/x64/plugins/cyber_engine_tweaks.asi", "bin/x64/version.dll")),
    ("redscript", ("engine/tools/scc_lib.dll",)),
)


def detect_frameworks(game: Path, owned: set[str], versions: dict[str, str]) -> list[Framework]:
    """Core framework installs that the manager doesn't track."""
    out = []
    for name, rels in FRAMEWORK_FILES:
        present = [r for r in rels if (game / r).exists()]
        if present and not all(r.lower() in owned for r in present):
            ver = versions.get(_norm(name), "")
            if not ver and name == "redscript":
                ver = file_version(game / rels[0]) or ""
            out.append(Framework(name, ver, present))
    return out


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%b %d %H:%M")


def rmtree(path: Path):
    def onerror(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.exists():
        shutil.rmtree(path, onerror=onerror)


def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def file_version(path: Path) -> str | None:
    """ProductVersion string of a Windows executable (e.g. '2.51')."""
    if os.name != "nt" or not path.exists():
        return None
    try:
        # Full system path: loading "version" by name would prefer a version.dll in the app's own folder.
        ver = ctypes.WinDLL(str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "version.dll"))
        ver.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        ver.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint)]
        size = ver.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
            return None
        lp, ln = ctypes.c_void_p(), ctypes.c_uint()
        langs = []
        if ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", ctypes.byref(lp), ctypes.byref(ln)) and ln.value >= 4:
            arr = ctypes.cast(lp, ctypes.POINTER(ctypes.c_uint16 * 2)).contents
            langs.append((arr[0], arr[1]))
        langs += [(0x0409, 0x04B0), (0x0409, 0x04E4)]
        for lang, cp in langs:
            key = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\ProductVersion"
            if ver.VerQueryValueW(buf, key, ctypes.byref(lp), ctypes.byref(ln)) and ln.value:
                return ctypes.wstring_at(lp.value, ln.value).rstrip("\x00").strip()
    except Exception:
        pass
    return None


def open_folder(p: Path):
    """Open a folder in Explorer. Never a file: os.startfile would run an .exe."""
    p = Path(p)
    if p.is_dir() and not _is_link(p):
        os.startfile(str(p))


def game_running() -> bool:
    if os.name != "nt":
        return False
    try:
        tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
        out = subprocess.run([str(tasklist), "/FI", "IMAGENAME eq Cyberpunk2077.exe", "/NH"],
                             capture_output=True, text=True, creationflags=NO_WINDOW, timeout=15).stdout
        return "cyberpunk2077.exe" in out.lower()
    except Exception:
        return False


def detect_game_dir() -> Path | None:
    candidates: list[Path] = []
    for steam in (r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"):
        vdf = Path(steam) / "steamapps" / "libraryfolders.vdf"
        libs = [Path(steam)]
        if vdf.exists():
            libs += [Path(m.replace("\\\\", "\\")) for m in re.findall(r'"path"\s+"([^"]+)"', read_text(vdf))]
        candidates += [lib / "steamapps" / "common" / "Cyberpunk 2077" for lib in libs]
    candidates += [Path(p) for p in OTHER_GAME_DIRS]
    for c in candidates:
        if (c / GAME_EXE).exists():
            return c
    return None


# --------------------------------------------------------------------------- extraction / layout

def find_7z() -> str | None:
    # Fixed install locations only: never PATH or the current folder, where a fake 7z.exe could sit.
    for p in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if Path(p).is_file():
            return p
    return None


FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_link(p: Path) -> bool:
    """Symlink, junction or other reparse point (all of them can point outside the mod)."""
    try:
        st = os.lstat(p)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def check_no_links(base: Path):
    """Refuse a mod that contains links. Real mods never need them, and they can redirect writes or copies."""
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        for n in dirnames + filenames:
            p = Path(dirpath) / n
            if _is_link(p):
                raise ModError(f"Refused for safety: the mod contains a link ({p.relative_to(base)}). "
                               "Mods never need links, and they can be used to reach files outside the mod.")


def _precheck_7z(seven: str, archive: Path):
    """List the archive first and refuse links, absolute paths and '..' before 7-Zip writes anything."""
    r = subprocess.run([seven, "l", "-slt", "-ba", "--", str(archive)], capture_output=True, text=True,
                       errors="replace", creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise ModError(f"Couldn't read {archive.name}:\n{(r.stderr or r.stdout).strip()[-800:]}")
    for line in r.stdout.splitlines():
        key, _, val = line.partition(" = ")
        val = val.strip()
        if key == "Path" and val:
            norm_rel(val)  # raises on '..', drive letters, absolute paths
        elif key in ("Symbolic Link", "Hard Link", "Link") and val:
            raise ModError(f"Refused for safety: {archive.name} contains a link ({val}).")
        elif key == "Attributes" and re.search(r"(^|\s)-?l[r-][w-][x-]", val):
            raise ModError(f"Refused for safety: {archive.name} contains a link.")


def extract_archive(archive: Path, dest: Path):
    archive = Path(archive).resolve()  # absolute, so the name can never be read as a command-line option
    dest.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(archive):
        # Python's zip extractor never creates links and strips '..' / absolute paths.
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                norm_rel(info.filename)  # refuse path tricks up front
            z.extractall(dest)
    else:
        # Windows' own tar (libarchive) refuses '..', absolute paths and writing through links by default,
        # so it goes first. 7-Zip is only a fallback for archives tar can't read, after a safety listing.
        tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
        err = ""
        ok = False
        if tar.is_file():
            r = subprocess.run([str(tar), "-xf", str(archive), "-C", str(dest)], capture_output=True, text=True,
                               errors="replace", creationflags=NO_WINDOW)
            ok, err = r.returncode == 0, (r.stderr or r.stdout)
        if not ok:
            seven = find_7z()
            if not seven:
                raise ModError(f"Couldn't extract {archive.name}:\n{err.strip()[-800:]}\n\nInstalling 7-Zip "
                               "(7-zip.org) may help, or extract it yourself and use 'Install from folder'.")
            rmtree(dest)
            dest.mkdir(parents=True)
            _precheck_7z(seven, archive)
            r = subprocess.run([seven, "x", "-y", "-bd", f"-o{dest}", "--", str(archive)], capture_output=True,
                               text=True, errors="replace", creationflags=NO_WINDOW)
            if r.returncode != 0:
                raise ModError(f"Couldn't extract {archive.name}:\n{(r.stderr or r.stdout).strip()[-800:]}")
    check_no_links(dest)


@dataclass
class Plan:
    files: list[tuple[Path, str]]  # (source file, game-relative destination)
    skipped: list[str]
    layout: str


def _ignorable(e: Path) -> bool:
    n = e.name.lower()
    if e.is_dir():
        return n in SKIP_DIRS
    return n in IGNORE_FILES or e.suffix.lower() in DOC_EXTS


def _find_game_root(base: Path) -> Path | None:
    """Find the folder inside the download that mirrors the game folder (has r6/, archive/, ...)."""
    level = [base]
    for _ in range(4):
        hits = [d for d in level if any(c.is_dir() and c.name.lower() in ROOT_DIRS for c in d.iterdir())]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            names = "\n  ".join(h.relative_to(base).as_posix() or "." for h in hits)
            raise ModError("This download contains several variants/options:\n  " + names +
                           "\n\nExtract it, then use 'Install from folder' and pick the one you want.")
        level = [c for d in level for c in d.iterdir() if c.is_dir() and c.name.lower() not in SKIP_DIRS]
    return None


def _plan_from_root(root: Path) -> Plan:
    files, skipped = [], []
    for f in sorted(root.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(root)
        top = rel.parts[0].lower()
        if len(rel.parts) == 1:
            if _ignorable(f):
                skipped.append(rel.as_posix())
            else:
                files.append((f, norm_rel(rel)))
        elif top in ROOT_DIRS:
            dest = norm_rel(rel)
            # Some CET mods are packed as  mods/<Name>/init.lua  (relative to CET, not the game)
            if top == "mods" and len(rel.parts) >= 3:
                modroot = root / rel.parts[0] / rel.parts[1]
                if (modroot / "init.lua").exists() and not (modroot / "info.json").exists():
                    dest = norm_rel(PurePosixPath(CET_DIR, *rel.parts))
            files.append((f, dest))
        else:
            skipped.append(rel.as_posix())
    return Plan(files, skipped, "game folder layout")


def _plan_loose(base: Path, mod_name: str) -> Plan:
    cur, hint = base, None
    while True:  # strip wrapper folders
        entries = [e for e in cur.iterdir() if not _ignorable(e)]
        if len(entries) == 1 and entries[0].is_dir():
            hint, cur = entries[0].name, entries[0]
            continue
        break

    files, skipped, unknown = [], [], []
    if (cur / "init.lua").is_file():
        folder = sanitize_name(hint or mod_name)
        for f in sorted(cur.rglob("*")):
            if f.is_file():
                files.append((f, norm_rel(f"{CET_MODS}/{folder}/{f.relative_to(cur).as_posix()}")))
        return Plan(files, skipped, "Cyber Engine Tweaks mod")

    kinds = set()
    for f in sorted(cur.rglob("*")):
        if not f.is_file() or any(p.lower() in SKIP_DIRS for p in f.relative_to(cur).parts[:-1]):
            continue
        rel = f.relative_to(cur).as_posix()
        name, ext = f.name.lower(), f.suffix.lower()
        if name.endswith(".archive") or name.endswith(".xl"):
            dest, kind = f"{ARCHIVE_MOD_DIR}/{f.name}", "archive"
        elif ext == ".reds":
            dest, kind = f"r6/scripts/{mod_name}/{rel}", "redscript"
        elif ext in (".yaml", ".yml", ".tweak"):
            dest, kind = f"r6/tweaks/{mod_name}/{rel}", "tweaks"
        elif ext in DOC_EXTS or name in IGNORE_FILES:
            skipped.append(rel)
            continue
        else:
            unknown.append(rel)
            continue
        kinds.add(kind)
        files.append((f, norm_rel(dest)))
    if unknown:
        raise ModError("Don't know where these files go:\n  " + "\n  ".join(unknown[:15]) +
                       ("\n  ..." if len(unknown) > 15 else "") +
                       "\n\nCheck the mod's Nexus page. If you arrange the files like the game folder "
                       "(e.g. red4ext/plugins/<name>/...), 'Install from folder' will work.")
    return Plan(files, skipped, "loose files (" + ", ".join(sorted(kinds)) + ")" if kinds else "loose files")


def plan_layout(base: Path, mod_name: str) -> Plan:
    root = _find_game_root(base)
    plan = _plan_from_root(root) if root is not None else _plan_loose(base, mod_name)
    seen: dict[str, str] = {}
    for _, rel in plan.files:
        if rel.lower() in seen:
            raise ModError(f"Two files in the download want the same place: {rel}")
        seen[rel.lower()] = rel
    return plan


# --------------------------------------------------------------------------- manager

@dataclass
class InstallResult:
    name: str
    layout: str
    files: int
    skipped: list[str]
    replaced: bool
    was_enabled: bool


@dataclass
class Candidate:
    name: str
    kind: str
    files: list[str]
    dirs: set[str] = field(default_factory=set)
    wheres: list[str] = field(default_factory=list)


class ModManager:
    def __init__(self, game_dir: Path, data_dir: Path = APP_DIR):
        self.game = Path(game_dir)
        self.data = Path(data_dir)
        self.staging = self.data / "staging"
        self.backups = self.data / "backups"
        self.tmp = self.data / "tmp"
        self.state_file = self.data / "state.json"
        self.lock = threading.RLock()
        self.state = self._load()

    # ---- state
    def _load(self) -> dict:
        st = json.loads(read_text(self.state_file) or "{}")
        st.setdefault("mods", {})
        st.setdefault("owners", {})   # lower-case rel path -> [mod, ...]; last one's file is deployed
        st.setdefault("backups", {})  # lower-case rel path -> {"rel": ..., "backup": ...}
        st.setdefault("dirs", [])     # lower-case folders the manager created (removed again when empty)
        st.setdefault("game_dir", str(self.game))
        return st

    def save(self):
        self.data.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def find(self, name: str) -> str | None:
        for n in self.state["mods"]:
            if n.lower() == name.lower():
                return n
        return None

    def _mod(self, name: str) -> dict:
        real = self.find(name)
        if real is None:
            raise ModError(f"No mod called '{name}'.")
        return self.state["mods"][real]

    def any_enabled(self) -> bool:
        return any(m["enabled"] for m in self.state["mods"].values())

    # ---- low-level file ownership
    def _staged(self, mod: str, key: str) -> Path | None:
        for rel in self.state["mods"][mod]["files"]:
            if rel.lower() == key:
                return self.staging / mod / rel
        return None

    def _sync_back(self, mod: str, key: str, dst: Path):
        """Keep edits made in the game folder (e.g. a mod's config file) in the staged copy."""
        src = self._staged(mod, key)
        if src and src.is_file() and dst.is_file() and not filecmp.cmp(dst, src, shallow=True):
            shutil.copy2(dst, src)

    def _backup(self, rel: str, dst: Path):
        bk = self.backups / rel
        if bk.exists():
            bk = bk.with_name(bk.name + f".{datetime.now():%Y%m%d%H%M%S}")
        bk.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dst), str(bk))
        self.state["backups"][rel.lower()] = {"rel": rel, "backup": bk.relative_to(self.backups).as_posix()}

    def _restore_backup(self, key: str):
        entry = self.state["backups"].get(key)
        if not entry:
            return
        bk, dst = self.backups / entry["backup"], self.game / entry["rel"]
        if bk.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                dst.unlink()
            shutil.move(str(bk), str(dst))
        del self.state["backups"][key]

    def _make_parents(self, dst: Path):
        missing, p = [], dst.parent
        while not p.exists():
            missing.append(p)
            p = p.parent
        for d in reversed(missing):
            d.mkdir()
            key = d.relative_to(self.game).as_posix().lower()
            if key not in self.state["dirs"]:
                self.state["dirs"].append(key)

    def _cleanup_dirs(self, files):
        """Remove now-empty folders the manager created somewhere above these files."""
        created = set(self.state["dirs"])
        cands = set()
        for rel in files:
            parts = rel.split("/")
            cands |= {"/".join(parts[:i]).lower() for i in range(1, len(parts))}
        for key in sorted(cands & created, key=lambda r: r.count("/"), reverse=True):
            d = self.game / key
            try:
                if d.is_dir():
                    d.rmdir()
                self.state["dirs"].remove(key)
            except OSError:
                pass  # not empty: something else still lives there

    def _withdraw(self, name: str, rel: str):
        key = rel.lower()
        stack = self.state["owners"].get(key, [])
        if name not in stack:
            return
        dst = self.game / rel
        if stack[-1] == name:
            self._sync_back(name, key, dst)
            stack.pop()
            if stack:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._staged(stack[-1], key), dst)
            elif dst.is_file() or dst.is_symlink():
                dst.unlink()
        else:
            stack.remove(name)
        if not stack:
            self.state["owners"].pop(key, None)
            self._restore_backup(key)

    # ---- queries
    def conflicts(self, name: str) -> dict[str, str]:
        """Files this mod would overwrite that currently belong to another enabled mod."""
        real = self.find(name)
        out = {}
        for rel in self.state["mods"][real]["files"]:
            stack = self.state["owners"].get(rel.lower())
            if stack and stack[-1] != real:
                out[rel] = stack[-1]
        return out

    # ---- operations
    def install(self, source: Path, name: str | None = None) -> InstallResult:
        with self.lock:
            source = Path(source)
            if not source.exists():
                raise ModError(f"Not found: {source}")
            name = sanitize_name(name or default_mod_name(source))
            version = parse_download_name(source)[1]
            existing = self.find(name)
            self.tmp.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix="install-", dir=self.tmp))
            try:
                if source.is_dir():
                    check_no_links(source)
                    base, move = source, False
                else:
                    base, move = work / "x", True
                    extract_archive(source, base)
                plan = plan_layout(base, name)
                if not plan.files:
                    raise ModError("Nothing installable was found in this download.")
                was_enabled = False
                if existing:
                    name = existing
                    was_enabled = self.state["mods"][name]["enabled"]
                    self.disable(name)
                stage = self.staging / name
                rmtree(stage)
                for src, rel in plan.files:
                    d = stage / rel
                    d.parent.mkdir(parents=True, exist_ok=True)
                    (shutil.move if move else shutil.copy2)(str(src), str(d))
                self.state["mods"][name] = {
                    "enabled": False,
                    "files": [rel for _, rel in plan.files],
                    "installed": datetime.now().isoformat(timespec="seconds"),
                    "source": source.name,
                    "version": version,
                    "layout": plan.layout,
                }
                self.save()
                return InstallResult(name, plan.layout, len(plan.files), plan.skipped, bool(existing), was_enabled)
            finally:
                rmtree(work)

    def enable(self, name: str, overwrite: bool = False):
        with self.lock:
            name = self.find(name) or name
            mod = self._mod(name)
            if mod["enabled"]:
                return
            conflicts = self.conflicts(name)
            if conflicts and not overwrite:
                raise ConflictError(conflicts)
            deployed = []
            try:
                for rel in mod["files"]:
                    src = self.staging / name / rel
                    if not src.is_file():
                        raise ModError(f"The manager's copy of a file is missing:\n{src}\nReinstall '{name}'.")
                    dst, key = self.game / rel, rel.lower()
                    stack = self.state["owners"].setdefault(key, [])
                    if stack:
                        self._sync_back(stack[-1], key, dst)
                    elif dst.exists() or dst.is_symlink():
                        self._backup(rel, dst)
                    self._make_parents(dst)
                    shutil.copy2(src, dst)
                    stack.append(name)
                    deployed.append(rel)
            except BaseException:
                for rel in reversed(deployed):
                    self._withdraw(name, rel)
                for key in [k for k, v in self.state["owners"].items() if not v]:
                    del self.state["owners"][key]
                    self._restore_backup(key)
                self._cleanup_dirs(mod["files"])
                self.save()
                raise
            mod["enabled"] = True
            self.save()

    def disable(self, name: str):
        with self.lock:
            name = self.find(name) or name
            mod = self._mod(name)
            if not mod["enabled"]:
                return
            try:
                for rel in mod["files"]:
                    self._withdraw(name, rel)
            finally:
                self.save()
            self._cleanup_dirs(mod["files"])
            mod["enabled"] = False
            self.save()

    def rename(self, old: str, new: str) -> str:
        with self.lock:
            old = self.find(old) or old
            self._mod(old)
            new = sanitize_name(new)
            if new == old:
                return old
            clash = self.find(new)
            if clash and clash != old:
                raise ModError(f"There's already a mod called '{clash}'.")
            src, dst = self.staging / old, self.staging / new
            if src.exists():
                tmp = self.staging / f".rename-{os.getpid()}"
                os.replace(src, tmp)  # two steps so a case-only rename works on Windows
                os.replace(tmp, dst)
            mods = self.state["mods"]
            self.state["mods"] = {(new if k == old else k): v for k, v in mods.items()}
            for stack in self.state["owners"].values():
                stack[:] = [new if n == old else n for n in stack]
            self.save()
            return new

    def uninstall(self, name: str):
        with self.lock:
            name = self.find(name) or name
            self.disable(name)
            rmtree(self.staging / name)
            del self.state["mods"][name]
            self.save()

    # ---- taking over hand-installed mods
    def scan_unmanaged(self) -> list[Candidate]:
        owned = set(self.state["owners"])
        found: dict[str, Candidate] = {}

        def rel_of(f: Path) -> str:
            return f.relative_to(self.game).as_posix()

        def add(name: str, kind: str, files: list[str], base: str):
            files = [r for r in files if r.lower() not in owned]
            if not files:
                return
            dirs = set()
            for r in files:
                parts = r.split("/")
                depth = base.count("/") + 1
                for i in range(depth + 1, len(parts)):
                    dirs.add("/".join(parts[:i]))
            c = found.get(name.lower())
            if c is None:
                found[name.lower()] = Candidate(name, kind, files, dirs, [base])
            else:
                if c.name.islower() and not name.islower():
                    c.name = name
                c.kind += ", " + kind if kind not in c.kind else ""
                c.files += files
                c.dirs |= dirs
                c.wheres.append(base)

        def tree_files(d: Path) -> list[str]:
            return [rel_of(f) for f in sorted(d.rglob("*"))
                    if f.is_file() and not f.is_symlink() and f.suffix.lower() != ".log"]

        for base, kind in (("red4ext/plugins", "RED4ext plugin"), ("r6/scripts", "scripts"),
                           ("r6/tweaks", "tweaks"), (CET_MODS, "CET mod")):
            d = self.game / base
            if not d.is_dir():
                continue
            for c in sorted(d.iterdir()):
                if c.is_dir():
                    add(c.name, kind, tree_files(c), base)
                elif c.is_file() and c.suffix.lower() in (".reds", ".yaml", ".yml", ".tweak", ".lua"):
                    add(c.stem, kind, [rel_of(c)], base)

        d = self.game / ARCHIVE_MOD_DIR
        if d.is_dir():
            groups: dict[str, tuple[str, list[str]]] = {}
            for f in sorted(d.rglob("*")):
                if not f.is_file():
                    continue
                stem = f.name
                for suf in (".archive.xl", ".archive", ".xl"):
                    if stem.lower().endswith(suf):
                        stem = stem[: -len(suf)]
                        break
                disp, lst = groups.setdefault(stem.lower(), (stem, []))
                lst.append(rel_of(f))
            for disp, lst in groups.values():
                add(disp, "archive", lst, ARCHIVE_MOD_DIR)
        return sorted(found.values(), key=lambda c: c.name.lower())

    def adopt(self, cand: Candidate, name: str | None = None) -> str:
        with self.lock:
            base = sanitize_name(name or cand.name)
            name, i = base, 2
            while self.find(name):
                name, i = f"{base} ({i})", i + 1
            stage = self.staging / name
            for rel in cand.files:
                d = stage / rel
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.game / rel, d)
            for rel in cand.files:
                self.state["owners"][rel.lower()] = [name]
            self.state["mods"][name] = {
                "enabled": True,
                "files": list(cand.files),
                "installed": datetime.now().isoformat(timespec="seconds"),
                "source": "already in game folder",
                "layout": "adopted: " + cand.kind,
            }
            for d in sorted(cand.dirs):
                if d.lower() not in self.state["dirs"]:
                    self.state["dirs"].append(d.lower())
            self.save()
            return name


# --------------------------------------------------------------------------- health check

@dataclass
class Finding:
    level: str  # error / warn / ok / info
    area: str
    text: str
    hint: str = ""


def _strip_log_prefix(line: str) -> str:
    return re.sub(r"^(\[[^\]]*\]\s*)+", "", line.strip())


def _latest_log(d: Path, pattern: str) -> Path | None:
    if not d.is_dir():
        return None
    logs = [p for p in d.glob(pattern) if p.is_file() and not p.is_symlink()]
    return max(logs, key=lambda p: p.stat().st_mtime) if logs else None


def health_check(game: Path) -> list[Finding]:
    F: list[Finding] = []

    def add(level, area, text, hint=""):
        F.append(Finding(level, area, text, hint))

    def p(rel: str) -> Path:
        return game / rel

    def subdirs(rel: str) -> list[Path]:
        d = p(rel)
        return sorted(c for c in d.iterdir() if c.is_dir()) if d.is_dir() else []

    def files(rel: str, pred=lambda f: True) -> list[Path]:
        d = p(rel)
        return [f for f in d.rglob("*") if f.is_file() and pred(f)] if d.is_dir() else []

    exe = p(GAME_EXE)
    if not exe.exists():
        add("error", "Game", f"Cyberpunk2077.exe not found in {game}", "Pick the correct game folder.")
        return F
    gv = file_version(exe) or "unknown"
    exe_mtime = exe.stat().st_mtime
    add("info", "Game", f"Version {gv} (game files last updated {fmt_time(exe_mtime)})")
    if game_running():
        add("info", "Game", "The game is running right now.")

    plugin_dirs = subdirs("red4ext/plugins")
    has_red4ext = p("red4ext/RED4ext.dll").exists()
    cet_mod_dirs = subdirs(CET_MODS)
    has_cet = p("bin/x64/plugins/cyber_engine_tweaks.asi").exists()
    reds = files("r6/scripts", lambda f: f.suffix.lower() == ".reds")
    has_redscript = p("engine/tools/scc_lib.dll").exists()
    tweaks = files("r6/tweaks", lambda f: f.suffix.lower() in (".yaml", ".yml", ".tweak"))
    mod_files = files(ARCHIVE_MOD_DIR)

    def plugin_present(name: str) -> bool:
        d = p(f"red4ext/plugins/{name}")
        return d.is_dir() and any(d.glob("*.dll"))

    # ---- RED4ext
    if has_red4ext or plugin_dirs:
        missing = [r for r in ("red4ext/RED4ext.dll", "bin/x64/winmm.dll") if not p(r).exists()]
        if missing:
            add("error", "RED4ext", "RED4ext is incomplete or missing: " + ", ".join(missing),
                "Reinstall RED4ext. Every RED4ext plugin depends on it.")
        logdir = p("red4ext/logs")
        logs = sorted((l for l in logdir.glob("red4ext-*.log") if l.is_file()), key=lambda l: l.stat().st_mtime) \
            if logdir.is_dir() else []
        if logs:
            last = logs[-1]
            txt = read_text(last)
            v = (re.search(r"RED4ext \(v([\w.\-]+)\)", txt) or [None, "?"])[1]
            pv = (re.search(r"Product version: ([\d.]+)", txt) or [None, None])[1]
            errs = [_strip_log_prefix(l) for l in txt.splitlines() if re.search(r"\[error", l, re.I)]
            loaded = re.findall(r"\] ([^\[\]]+?) \(version: ([^,]+), author", txt)
            when = fmt_time(last.stat().st_mtime)
            if "successfully initialized" in txt:
                names = ", ".join(f"{n} {ver}" for n, ver in loaded) or "none"
                add("ok", "RED4ext", f"RED4ext v{v} started ({when}). Plugins loaded: {names}")
                if errs:
                    add("warn", "RED4ext", f"{len(errs)} error(s) in the RED4ext log", "\n".join(errs[:6]))
            else:
                good = None
                for lg in reversed(logs[:-1]):
                    t = read_text(lg)
                    if "successfully initialized" in t:
                        m = re.search(r"Product version: ([\d.]+)", t)
                        good = m.group(1) if m else None
                        break
                if good and pv and good != pv:
                    hint = (f"Mods last worked on game version {good}; the game is now {pv}. RED4ext v{v} doesn't "
                            f"support {pv} yet. Update RED4ext when a new version is out, or roll the game back "
                            f"(Steam > Properties > Game Versions & Betas).")
                else:
                    hint = "This usually means this RED4ext version doesn't support your game version. Update RED4ext."
                add("error", "RED4ext", f"RED4ext v{v} FAILED to start ({when}, game {pv or '?'}): "
                    + ("; ".join(errs[:2]) or "see log"), hint)
                if plugin_dirs:
                    add("error", "RED4ext", "Because RED4ext isn't running, none of these plugins load: "
                        + ", ".join(d.name for d in plugin_dirs))
            if last.stat().st_mtime < exe_mtime:
                add("warn", "RED4ext", "This log is from before the last game update. Launch the game once, "
                    "then run the check again.")
        else:
            add("warn", "RED4ext", "No RED4ext log yet. Launch the game once, then run the check again.")
        for d in plugin_dirs:
            if not any(d.glob("*.dll")):
                add("error", "RED4ext plugins", f"'{d.name}' has no .dll file, so this plugin is broken/incomplete.",
                    f"Reinstall {d.name}.")
            lg = _latest_log(d, "*.log")
            if lg:
                errs = [_strip_log_prefix(l) for l in read_text(lg).splitlines() if "[error]" in l.lower()]
                if errs:
                    add("warn", d.name, f"{len(errs)} error(s) in its log ({fmt_time(lg.stat().st_mtime)})",
                        "\n".join(errs[:4]))

    # ---- Cyber Engine Tweaks
    if has_cet or cet_mod_dirs:
        if not has_cet:
            add("error", "Cyber Engine Tweaks", "CET mods are installed but Cyber Engine Tweaks isn't.",
                "Install Cyber Engine Tweaks.")
        txt = read_text(p(f"{CET_DIR}/cyber_engine_tweaks.log"))
        if txt:
            last = txt.split("Cyber Engine Tweaks is starting")[-1]
            ver = (re.search(r"CET version (v[\w.\-]+)", last) or [None, "?"])[1]
            unsup = re.search(r"Unsupported game version!?\s*(.*)", last)
            if unsup:
                add("error", "Cyber Engine Tweaks", f"CET {ver} refused to run: unsupported game version. "
                    f"{unsup.group(1).strip()}",
                    "Update CET for this game version, or roll the game back.")
            else:
                errs = [_strip_log_prefix(l) for l in last.splitlines() if "[error]" in l.lower()]
                if errs:
                    add("warn", "Cyber Engine Tweaks", f"CET {ver}: {len(errs)} error(s) in its log", "\n".join(errs[:4]))
                else:
                    add("ok", "Cyber Engine Tweaks", f"CET {ver} started without errors.")
        elif has_cet:
            add("warn", "Cyber Engine Tweaks", "No CET log yet. Launch the game once.")
        for d in cet_mod_dirs:
            if not (d / "init.lua").exists():
                add("warn", "CET mods", f"'{d.name}' has no init.lua, so CET won't load it.",
                    "It was probably extracted one folder too deep or too shallow.")
            lg = d / f"{d.name}.log"
            if lg.exists():
                errs = [_strip_log_prefix(l) for l in read_text(lg).splitlines() if "[error]" in l.lower()]
                if errs:
                    add("warn", f"CET mod {d.name}", f"{len(errs)} error(s) in its log", "\n".join(errs[:3]))

    # ---- redscript
    if reds or has_redscript:
        if reds and not has_redscript:
            add("error", "redscript", "Script mods are installed (r6/scripts) but redscript isn't.", "Install redscript.")
        rlog = p("r6/logs/redscript_rCURRENT.log")
        txt = read_text(rlog)
        if txt:
            when = fmt_time(rlog.stat().st_mtime)
            lines = txt.splitlines()
            if "compilation has failed" in txt.lower():
                culprits, collecting = [], False
                for l in lines:
                    if "caused by mods listed below" in l:
                        collecting = True
                    elif collecting and l.strip().startswith("- "):
                        culprits.append(l.strip()[2:])
                    elif collecting and l.strip():
                        collecting = False
                first = ""
                for i, l in enumerate(lines):
                    m = re.search(r"\[ERROR[^\]]*\] \[(\w+)\] At (.+?):(\d+):\d+:", l)
                    if m:
                        msg = lines[i + 3].strip() if i + 3 < len(lines) else ""
                        try:
                            where = Path(m.group(2)).relative_to(p("r6/scripts"))
                        except ValueError:
                            where = Path(m.group(2)).name
                        first = f"First error: {where} line {m.group(3)}: {msg}"
                        break
                n_err = sum(1 for l in lines if l.startswith("[ERROR"))
                hint = (f"Blamed on: {', '.join(culprits) or 'unknown'}. " if culprits else "") + first + \
                    "\nA common cause is that a framework the mod needs (e.g. Codeware) isn't loading. " \
                    "Fix that or remove the mod; the other script mods will come back."
                add("error", "redscript", f"Script compilation FAILED ({when}, {n_err} errors). While this "
                    "happens the game runs with NO script mods at all.", hint)
            elif any(l.startswith("[ERROR") for l in lines):
                add("warn", "redscript", f"Scripts compiled with errors ({when}).")
            else:
                add("ok", "redscript", f"Scripts compiled OK ({when}).")
            if rlog.stat().st_mtime < exe_mtime:
                add("warn", "redscript", "This log is from before the last game update. Launch the game once.")
        elif reds:
            add("warn", "redscript", "No redscript log yet. Launch the game once.")

    # ---- requirements
    def owners_of(fs: list[Path], base: str) -> str:
        names = sorted({f.relative_to(p(base)).parts[0] if len(f.relative_to(p(base)).parts) > 1
                        else f.stem for f in fs}, key=str.lower)
        return ", ".join(names)

    if tweaks and not plugin_present("TweakXL"):
        add("error", "Missing requirement", f"Tweak files in r6/tweaks (from: {owners_of(tweaks, 'r6/tweaks')}) "
            "need TweakXL, but TweakXL.dll isn't there.", "Install/reinstall TweakXL.")
    xl = [f for f in mod_files if f.name.lower().endswith(".xl")]
    if xl and not plugin_present("ArchiveXL"):
        add("error", "Missing requirement", f"{len(xl)} .xl file(s) in archive/pc/mod need ArchiveXL, "
            "but it isn't installed.", "Install ArchiveXL.")
    codeware_users = sorted({f.relative_to(p("r6/scripts")).parts[0] for f in reds
                             if re.search(r"^\s*import\s+Codeware", read_text(f), re.M)})
    if codeware_users and not plugin_present("Codeware"):
        add("error", "Missing requirement", f"Script mods {', '.join(codeware_users)} need Codeware, "
            "but it isn't installed.", "Install Codeware.")

    # ---- archive/pc/mod
    stray = [f for f in mod_files if not f.name.lower().endswith((".archive", ".xl"))
             and f.name.lower() not in IGNORE_FILES]
    if stray:
        add("warn", "archive/pc/mod", "The game ignores these files: " + ", ".join(f.name for f in stray[:8]),
            "Only .archive and .xl files belong there; zip/7z/rar downloads have to be extracted first.")
    n_arch = sum(1 for f in mod_files if f.name.lower().endswith(".archive"))
    if n_arch:
        add("info", "archive/pc/mod", f"{n_arch} .archive mod file(s) installed.")
    redmods = [d for d in subdirs("mods") if (d / "info.json").exists()]
    if redmods:
        add("info", "REDmod", f"{len(redmods)} REDmod mod(s) in mods/. They only load when the game is "
            "launched with mods enabled in the launcher.")

    if not (has_red4ext or plugin_dirs or has_cet or cet_mod_dirs or reds or tweaks or mod_files or redmods):
        add("info", "Mods", "No mods found in this game folder.")
    return F


def summarize(findings: list[Finding]) -> str:
    e = sum(f.level == "error" for f in findings)
    w = sum(f.level == "warn" for f in findings)
    if not e and not w:
        return "Everything looks fine."
    return f"{e} problem(s), {w} warning(s)."


# --------------------------------------------------------------------------- config

def load_config() -> dict:
    return json.loads(read_text(APP_DIR / "config.json") or "{}")


def save_config(cfg: dict):
    (APP_DIR / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- GUI

def run_gui(game_arg: str | None, data_dir: Path):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog

    cfg = load_config()
    root = tk.Tk()
    root.withdraw()

    game = Path(game_arg) if game_arg else (Path(cfg["game_dir"]) if cfg.get("game_dir") else detect_game_dir())
    while not game or not (game / GAME_EXE).exists():
        picked = filedialog.askdirectory(title="Where is Cyberpunk 2077 installed?")
        if not picked:
            return
        game = Path(picked)
        if not (game / GAME_EXE).exists():
            messagebox.showerror(APP_NAME, f"That folder doesn't contain {GAME_EXE}.")
            game = None

    LEVEL_ICON = {"error": "\u2716", "warn": "\u26a0", "ok": "\u2714", "info": "\u2022"}

    class App:
        def __init__(self):
            self.mm: ModManager | None = None
            self.busy = False
            self.q: queue.Queue = queue.Queue()
            root.title(APP_NAME)
            icon = RESOURCE_DIR / "cpmm.ico"
            if icon.exists():
                try:
                    root.iconbitmap(default=str(icon))
                except tk.TclError:
                    pass
            root.geometry("1120x640")
            root.minsize(800, 480)
            try:
                ttk.Style().theme_use("vista")
            except tk.TclError:
                pass

            self.status = tk.StringVar()
            ttk.Label(root, textvariable=self.status, anchor="w", padding=(10, 3)).pack(side="bottom", fill="x")

            hdr = ttk.Frame(root, padding=(10, 8, 10, 4))
            hdr.pack(fill="x")
            ttk.Label(hdr, text="Game folder:").pack(side="left")
            self.game_var = tk.StringVar()
            ttk.Label(hdr, textvariable=self.game_var).pack(side="left", padx=(4, 8))
            self.buttons: list = []
            b = ttk.Button(hdr, text="Change\u2026", command=self.change_game)
            b.pack(side="left")
            self.buttons.append(b)
            ttk.Button(hdr, text="Open", command=lambda: open_folder(self.mm.game)).pack(side="left", padx=4)
            self.ver_var = tk.StringVar()
            ttk.Label(hdr, textvariable=self.ver_var, font=("Segoe UI", 10, "bold")).pack(side="right")

            self.nb = ttk.Notebook(root)
            self.nb.pack(fill="both", expand=True, padx=10, pady=4)

            # --- Mods tab
            tab = ttk.Frame(self.nb, padding=8)
            self.nb.add(tab, text="  Mods  ")
            bar = ttk.Frame(tab)
            bar.pack(fill="x", pady=(0, 6))

            def btn(text, cmd, side="left"):
                b = ttk.Button(bar, text=text, command=cmd)
                b.pack(side=side, padx=(0, 6) if side == "left" else (6, 0))
                self.buttons.append(b)

            btn("Install from file\u2026", self.install_file)
            btn("Install from folder\u2026", self.install_folder)
            btn("Enable", self.enable_sel)
            btn("Disable", self.disable_sel)
            btn("Uninstall", self.uninstall_sel)
            btn("Take over\u2026", self.take_over_sel, side="right")
            btn("Show files", self.show_files, side="right")
            btn("Rename\u2026", self.rename_sel, side="right")

            frame = ttk.Frame(tab)
            frame.pack(fill="both", expand=True)
            cols = (("status", "Status", 115), ("version", "Version", 95), ("files", "Files", 50),
                    ("type", "Type", 200), ("installed", "Installed", 115), ("source", "Source / location", 260))
            self.tree = ttk.Treeview(frame, columns=[c[0] for c in cols], selectmode="extended")
            self.tree.heading("#0", text="Mod")
            self.tree.column("#0", width=230)
            for c, t, w in cols:
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, anchor="w")
            sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.tag_configure("off", foreground="#8a8a8a")
            self.tree.tag_configure("hand", foreground="#1d5fa6")
            self.hand: dict[str, Candidate] = {}
            self.fws: dict[str, Framework] = {}
            self.tree.bind("<Double-1>", lambda e: self.toggle_sel())
            self.hint = ttk.Label(tab, foreground="#666", wraplength=900, padding=(0, 6, 0, 0))
            self.hint.pack(fill="x")

            # --- Health tab
            htab = ttk.Frame(self.nb, padding=8)
            self.nb.add(htab, text="  Health check  ")
            hb = ttk.Frame(htab)
            hb.pack(fill="x", pady=(0, 6))
            self.health_btn = ttk.Button(hb, text="Run check", command=self.run_health)
            self.health_btn.pack(side="left")
            ttk.Label(hb, foreground="#666", text="Reads the mod framework logs from your last launch and checks "
                      "that every mod's requirements are installed.").pack(side="left", padx=10)
            tf = ttk.Frame(htab)
            tf.pack(fill="both", expand=True)
            self.text = tk.Text(tf, wrap="word", font=("Segoe UI", 10), relief="flat", padx=12, pady=10,
                                background="white", cursor="arrow")
            sb2 = ttk.Scrollbar(tf, orient="vertical", command=self.text.yview)
            self.text.configure(yscrollcommand=sb2.set, state="disabled")
            self.text.pack(side="left", fill="both", expand=True)
            sb2.pack(side="right", fill="y")
            for lvl, col in (("error", "#c62828"), ("warn", "#b26a00"), ("ok", "#2e7d32"), ("info", "#666666")):
                self.text.tag_configure(lvl, foreground=col, font=("Segoe UI", 11, "bold"))
            self.text.tag_configure("area", font=("Segoe UI", 10, "bold"))
            self.text.tag_configure("hint", foreground="#555", font=("Segoe UI", 9), lmargin1=30, lmargin2=30,
                                    spacing3=4)
            self.text.tag_configure("summary", font=("Segoe UI", 12, "bold"), spacing3=8)

            self.set_game(game)
            root.deiconify()
            self.after_start()

        # ---- plumbing
        def set_game(self, g: Path):
            self.mm = ModManager(g, data_dir)
            cfg["game_dir"] = str(g)
            save_config(cfg)
            self.game_var.set(str(g))
            self.ver_var.set(f"Game version {file_version(g / GAME_EXE) or '?'}")
            self.refresh()

        def after_start(self):
            v = file_version(self.mm.game / GAME_EXE)
            last = cfg.get("last_game_version")
            cfg["last_game_version"] = v
            save_config(cfg)
            if last and v and last != v:
                self.nb.select(1)
                messagebox.showwarning(APP_NAME, f"The game was updated ({last} \u2192 {v}).\n\nMod frameworks "
                                       "(RED4ext, Cyber Engine Tweaks, ...) usually stop working after a game "
                                       "update until their authors release a new version. The health check "
                                       "below shows what's affected.")
                self.run_health()

        def refresh(self):
            keep = set(self.tree.selection())
            self.tree.delete(*self.tree.get_children())
            mods = self.mm.state["mods"]
            vers = detect_versions(self.mm.game)
            try:
                cands = self.mm.scan_unmanaged()
            except OSError:
                cands = []
            self.hand = {c.name.lower(): c for c in cands}
            self.fws = {f.name: f for f in detect_frameworks(self.mm.game, set(self.mm.state["owners"]), vers)}

            rows = []  # (group, sort key, iid, name, tags, values)
            for f in self.fws.values():
                where = ", ".join(sorted({r.rsplit("/", 1)[0] for r in f.files}))
                rows.append((0, f.name.lower(), "f:" + f.name, f.name, ("hand",),
                             ("Installed by hand", f.version, len(f.files), "Framework (core files)", "", where)))
            for name, m in mods.items():
                rows.append((1, name.lower(), "m:" + name, name, () if m["enabled"] else ("off",), (
                    "Enabled" if m["enabled"] else "Disabled",
                    m.get("version") or guess_version(vers, name, m["files"]), len(m["files"]),
                    m.get("layout", ""), m.get("installed", "").replace("T", " ")[:16], m.get("source", ""))))
            for c in cands:
                rows.append((1, c.name.lower(), "u:" + c.name.lower(), c.name, ("hand",), (
                    "Installed by hand", guess_version(vers, c.name, c.files), len(c.files), c.kind, "",
                    ", ".join(c.wheres))))
            for _, _, iid, text, tags, values in sorted(rows, key=lambda r: (r[0], r[1])):
                self.tree.insert("", "end", iid=iid, text=text, tags=tags, values=values)
            for iid in keep:
                if self.tree.exists(iid):
                    self.tree.selection_add(iid)

            en = sum(m["enabled"] for m in mods.values())
            if not self.busy:
                self.status.set(f"{len(rows)} installed: {len(mods)} managed ({en} enabled), {len(cands)} mod(s) and "
                                f"{len(self.fws)} framework(s) installed by hand.")
            if cands:
                self.hint.configure(text="Blue = installed by hand. Those work normally, but the manager can only "
                                    "switch them on/off after you take them over (double-click one, or 'Take over\u2026').")
            elif mods:
                self.hint.configure(text="Double-click a mod to enable/disable it.")
            else:
                self.hint.configure(text="")

        def set_busy(self, on: bool, label: str = ""):
            self.busy = on
            for b in self.buttons + [self.health_btn]:
                b.state(["disabled"] if on else ["!disabled"])
            root.configure(cursor="watch" if on else "")
            if label:
                self.status.set(label)

        def bg(self, label, fn, done=None):
            self.set_busy(True, label)

            def work():
                try:
                    self.q.put((done, fn(), None))
                except BaseException as e:  # noqa: BLE001
                    self.q.put((done, None, e))
            threading.Thread(target=work, daemon=True).start()
            root.after(100, self.poll)

        def poll(self):
            try:
                done, res, err = self.q.get_nowait()
            except queue.Empty:
                root.after(100, self.poll)
                return
            self.set_busy(False)
            self.refresh()
            if err is not None:
                msg = str(err) if isinstance(err, ModError) else f"{type(err).__name__}: {err}"
                if isinstance(err, PermissionError):
                    msg += "\n\nA file is in use or protected. Close the game (and anything using its files) and try again."
                messagebox.showerror(APP_NAME, msg)
            elif done:
                done(res)

        def guard(self) -> bool:
            if self.busy:
                return False
            if game_running():
                messagebox.showwarning(APP_NAME, "Cyberpunk 2077 is running. Close the game before changing mods.")
                return False
            return True

        def sel_split(self) -> tuple[list[str], list[Candidate], list[Framework]]:
            managed, hand, fw = [], [], []
            for iid in self.tree.selection():
                kind, _, key = iid.partition(":")
                if kind == "m" and key in self.mm.state["mods"]:
                    managed.append(key)
                elif kind == "u" and key in self.hand:
                    hand.append(self.hand[key])
                elif kind == "f" and key in self.fws:
                    fw.append(self.fws[key])
            return managed, hand, fw

        def fw_note(self, fws):
            messagebox.showinfo(APP_NAME, ", ".join(f.name for f in fws) + " was installed by hand. Its core files "
                                "are mixed in with the game's own files, so the manager can't switch it off safely.\n\n"
                                "To manage it from here, install its download with 'Install from file'. The manager "
                                "then backs up whatever it replaces.")

        def take_over(self, cands, then=None):
            def done(names):
                self.status.set("Now managing: " + ", ".join(names))
                if then:
                    then(names)
            self.bg("Taking over…", lambda: [self.mm.adopt(c) for c in cands], done)

        # ---- actions
        def change_game(self):
            if not self.guard():
                return
            if self.mm.any_enabled():
                messagebox.showwarning(APP_NAME, "Disable all mods before switching to another game folder.")
                return
            picked = filedialog.askdirectory(title="Where is Cyberpunk 2077 installed?", initialdir=self.mm.game)
            if picked:
                if not (Path(picked) / GAME_EXE).exists():
                    messagebox.showerror(APP_NAME, f"That folder doesn't contain {GAME_EXE}.")
                    return
                self.mm.state["game_dir"] = picked
                self.mm.save()
                self.set_game(Path(picked))

        def install_file(self):
            if not self.guard():
                return
            path = filedialog.askopenfilename(title="Choose a mod download",
                                              initialdir=str(Path.home() / "Downloads"),
                                              filetypes=[("Mod downloads", "*.zip *.7z *.rar"), ("All files", "*.*")])
            if path:
                self.install(Path(path))

        def install_folder(self):
            if not self.guard():
                return
            path = filedialog.askdirectory(title="Choose an extracted mod folder",
                                           initialdir=str(Path.home() / "Downloads"))
            if path:
                self.install(Path(path))

        def install(self, src: Path):
            name = simpledialog.askstring(APP_NAME, "Name for this mod:", initialvalue=default_mod_name(src),
                                          parent=root)
            if not name:
                return
            name = sanitize_name(name)
            existing = self.mm.find(name)
            if existing and not messagebox.askyesno(APP_NAME, f"'{existing}' is already installed.\n\n"
                                                    "Replace it with this download (update)?"):
                return

            def done(res: InstallResult):
                skipped = ""
                if res.skipped:
                    skipped = "\n\nNot installed (docs/extras):\n  " + "\n  ".join(res.skipped[:8]) + \
                        ("\n  \u2026" if len(res.skipped) > 8 else "")
                if res.replaced and not res.was_enabled:
                    messagebox.showinfo(APP_NAME, f"Updated '{res.name}' ({res.files} files). It stays disabled.{skipped}")
                    return
                self.enable_names([res.name], lambda ok: messagebox.showinfo(
                    APP_NAME, f"{'Updated' if res.replaced else 'Installed'} '{res.name}': {res.files} file(s), "
                    f"{res.layout}." + ("" if ok else "\n\nIt was NOT enabled.") + skipped))
            self.bg(f"Installing {name}\u2026", lambda: self.mm.install(src, name), done)

        def enable_names(self, names, on_done=None):
            go = []
            for n in names:
                if self.mm.state["mods"][n]["enabled"]:
                    continue
                c = self.mm.conflicts(n)
                if c:
                    sample = "\n".join(f"  {r}" for r in list(c)[:8]) + (f"\n  \u2026and {len(c) - 8} more" if len(c) > 8 else "")
                    if not messagebox.askyesno(APP_NAME, f"'{n}' would overwrite {len(c)} file(s) from "
                                               f"{', '.join(sorted(set(c.values())))}:\n\n{sample}\n\nEnable it anyway? "
                                               f"(Disabling '{n}' later puts the other mod's files back.)"):
                        continue
                go.append(n)
            if not go:
                if on_done:
                    on_done(False)
                return

            def work():
                for n in go:
                    self.mm.enable(n, overwrite=True)
                return go

            def done(r):
                self.status.set("Enabled: " + ", ".join(r))
                if on_done:
                    on_done(True)
            self.bg("Enabling\u2026", work, done)

        def enable_sel(self):
            if not self.guard():
                return
            managed, hand, fw = self.sel_split()
            if managed:
                self.enable_names(managed)
            elif hand:
                messagebox.showinfo(APP_NAME, "Hand-installed mods are already active.")
            elif fw:
                self.fw_note(fw)

        def disable_names(self, names):
            names = [n for n in names if self.mm.state["mods"][n]["enabled"]]
            if names:
                self.bg("Disabling\u2026", lambda: [self.mm.disable(n) for n in names],
                        lambda r: self.status.set("Disabled: " + ", ".join(names)))

        def ask_take_over(self, hand, action: str) -> bool:
            names = ", ".join(f"'{c.name}'" for c in hand)
            return messagebox.askyesno(APP_NAME, f"{names} {'was' if len(hand) == 1 else 'were'} installed by hand, "
                                       f"so the manager has to take {'it' if len(hand) == 1 else 'them'} over first.\n\n"
                                       f"Take over and {action}? The manager keeps a copy, so you can enable "
                                       "again any time.")

        def disable_sel(self):
            if not self.guard():
                return
            managed, hand, fw = self.sel_split()
            if fw and not managed and not hand:
                return self.fw_note(fw)
            if hand and self.ask_take_over(hand, "disable"):
                self.take_over(hand, lambda names: self.disable_names(managed + names))
            else:
                self.disable_names(managed)

        def toggle_sel(self):
            if len(self.tree.selection()) != 1 or not self.guard():
                return
            managed, hand, fw = self.sel_split()
            if managed:
                if self.mm.state["mods"][managed[0]]["enabled"]:
                    self.disable_names(managed)
                else:
                    self.enable_names(managed)
            elif hand:
                if messagebox.askyesno(APP_NAME, f"'{hand[0].name}' was installed by hand, so it can't be switched "
                                       "on/off from here yet.\n\nTake it over now? Nothing is moved; the manager "
                                       "saves a copy and starts tracking its files."):
                    self.take_over(hand)
            elif fw:
                self.fw_note(fw)

        def take_over_sel(self):
            if not self.guard():
                return
            managed, hand, fw = self.sel_split()
            if hand:
                self.take_over(hand)
            elif fw and not managed:
                self.fw_note(fw)
            else:
                self.adopt_dialog()

        def uninstall_sel(self):
            if not self.guard():
                return
            managed, hand, fw = self.sel_split()
            if fw and not managed and not hand:
                return self.fw_note(fw)
            names = managed + [c.name for c in hand]
            if not names:
                return
            warn = ""
            if hand:
                warn = ("\n\n" + ", ".join(f"'{c.name}'" for c in hand) + " was installed by hand: its files will be "
                        "deleted for good (not to the Recycle Bin). 'Disable' keeps a copy instead.")
            if not messagebox.askyesno(APP_NAME, "Uninstall " + ", ".join(f"'{n}'" for n in names) + "?\n\n"
                                       "This removes the files from the game folder and deletes the manager's copy."
                                       + warn):
                return

            def work():
                adopted = [self.mm.adopt(c) for c in hand]
                for n in managed + adopted:
                    self.mm.uninstall(n)
                return managed + adopted
            self.bg("Uninstalling\u2026", work, lambda r: self.status.set("Uninstalled: " + ", ".join(r)))

        def rename_sel(self):
            if self.busy or len(self.tree.selection()) != 1:
                return
            managed, hand, fw = self.sel_split()
            if not managed:
                messagebox.showinfo(APP_NAME, "Only mods the manager tracks can be renamed. Take it over first.")
                return
            new = simpledialog.askstring(APP_NAME, "New name:", initialvalue=managed[0], parent=root)
            if new and new.strip():
                try:
                    self.mm.rename(managed[0], new)
                except (ModError, OSError) as e:
                    messagebox.showerror(APP_NAME, str(e))
                self.tree.selection_set(())
                self.refresh()

        def show_files(self):
            if len(self.tree.selection()) != 1:
                return
            managed, hand, fw = self.sel_split()
            if managed:
                name, files = managed[0], self.mm.state["mods"][managed[0]]["files"]
                folder, label = self.mm.staging / name, "Open the manager's copy in Explorer"
            elif hand or fw:
                item = (hand or fw)[0]
                name, files = item.name, item.files
                folder, label = (self.mm.game / files[0]).parent, "Open its folder in Explorer"
            else:
                return
            win = tk.Toplevel(root)
            win.title(f"{name} - files")
            win.geometry("720x420")
            ttk.Button(win, text=label, command=lambda: open_folder(folder)).pack(anchor="w", padx=8, pady=6)
            t = tk.Text(win, wrap="none", font=("Consolas", 9))
            t.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            t.insert("end", "\n".join(files))
            t.configure(state="disabled")

        def adopt_dialog(self):
            if not self.guard():
                return
            cands = self.mm.scan_unmanaged()
            if not cands:
                messagebox.showinfo(APP_NAME, "No hand-installed mods found (everything is already managed).")
                return
            win = tk.Toplevel(root)
            win.title("Hand-installed mods")
            win.geometry("860x480")
            win.transient(root)
            win.grab_set()
            ttk.Label(win, wraplength=820, padding=10, text=(
                "These mods were installed by hand. Pick the ones the manager should take over. Nothing is "
                "moved: the manager saves a copy and starts tracking the files, so you can disable or "
                "uninstall them from here later.\n\nThe core files of RED4ext, Cyber Engine Tweaks and redscript "
                "aren't listed because they're mixed in with game files. To manage those, install their download "
                "with 'Install from file'.")).pack(fill="x")
            f = ttk.Frame(win, padding=(10, 0))
            f.pack(fill="both", expand=True)
            tv = ttk.Treeview(f, columns=("kind", "files", "where"), selectmode="extended")
            tv.heading("#0", text="Mod")
            tv.column("#0", width=200)
            for c, t, w in (("kind", "Type", 220), ("files", "Files", 60), ("where", "Location", 340)):
                tv.heading(c, text=t)
                tv.column(c, width=w, anchor="w")
            sb = ttk.Scrollbar(f, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            for i, c in enumerate(cands):
                tv.insert("", "end", iid=str(i), text=c.name, values=(c.kind, len(c.files), ", ".join(c.wheres)))
            tv.selection_set(tv.get_children())
            bf = ttk.Frame(win, padding=10)
            bf.pack(fill="x")

            def go():
                sel = [cands[int(i)] for i in tv.selection()]
                win.destroy()
                if sel:
                    self.bg("Taking over mods\u2026", lambda: [self.mm.adopt(c) for c in sel],
                            lambda r: self.status.set("Now managing: " + ", ".join(r)))
            ttk.Button(bf, text="Take over selected", command=go).pack(side="right")
            ttk.Button(bf, text="Cancel", command=win.destroy).pack(side="right", padx=6)

        def run_health(self):
            if self.busy:
                return
            self.nb.select(1)
            self.bg("Checking\u2026", lambda: health_check(self.mm.game), self.show_health)

        def show_health(self, findings: list[Finding]):
            t = self.text
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.insert("end", summarize(findings) + f"   (checked {datetime.now():%H:%M})\n", "summary")
            order = {"error": 0, "warn": 1, "ok": 2, "info": 3}
            for f in sorted(findings, key=lambda f: order[f.level]):
                t.insert("end", LEVEL_ICON[f.level] + "  ", f.level)
                t.insert("end", f.area + ": ", "area")
                t.insert("end", f.text + "\n")
                if f.hint:
                    t.insert("end", f.hint + "\n", "hint")
            t.configure(state="disabled")
            self.status.set("Health check: " + summarize(findings))

    App()
    root.mainloop()


# --------------------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(prog="cpmm", description=f"{APP_NAME}. Run without a command for the window.")
    ap.add_argument("--game", help="Cyberpunk 2077 folder (auto-detected if omitted)")
    ap.add_argument("--data", default=str(APP_DIR), help="where the manager keeps its copies and state")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui")
    sub.add_parser("health", help="diagnose installed mods from the game logs")
    sub.add_parser("list", help="list managed mods")
    s = sub.add_parser("install", help="install a mod from a .zip/.7z/.rar or folder")
    s.add_argument("source")
    s.add_argument("--name")
    s.add_argument("--no-enable", action="store_true")
    for c in ("enable", "disable", "uninstall"):
        sub.add_parser(c).add_argument("names", nargs="+")
    sub.add_parser("scan", help="list hand-installed mods that could be taken over")
    s = sub.add_parser("adopt", help="take over hand-installed mods")
    s.add_argument("names", nargs="*", help="names from 'scan' (default: all)")
    args = ap.parse_args(argv)

    data = Path(args.data)
    if args.cmd in (None, "gui"):
        return run_gui(args.game, data)

    game = Path(args.game) if args.game else (Path(load_config().get("game_dir", "")) if load_config().get("game_dir") else detect_game_dir())
    if not game or not (game / GAME_EXE).exists():
        ap.error("Couldn't find the game. Pass --game \"<Cyberpunk 2077 folder>\".")

    if args.cmd == "health":
        findings = health_check(game)
        tag = {"error": "[ERROR]", "warn": "[WARN] ", "ok": "[OK]   ", "info": "[INFO] "}
        print(summarize(findings))
        for f in sorted(findings, key=lambda f: ["error", "warn", "ok", "info"].index(f.level)):
            print(f"{tag[f.level]} {f.area}: {f.text}")
            for line in f.hint.splitlines():
                print(f"          {line}")
        return 1 if any(f.level == "error" for f in findings) else 0

    if args.cmd in ("install", "enable", "disable", "uninstall", "adopt") and game_running():
        print("Cyberpunk 2077 is running. Close it before changing mods.", file=sys.stderr)
        return 2

    mm = ModManager(game, data)
    try:
        if args.cmd == "list":
            vers = detect_versions(game)
            rows = [(f.name, "hand", f.version, "framework") for f in
                    detect_frameworks(game, set(mm.state["owners"]), vers)]
            rows += [(n, "on" if m["enabled"] else "off", m.get("version") or guess_version(vers, n, m["files"]),
                      m.get("layout", "")) for n, m in mm.state["mods"].items()]
            rows += [(c.name, "hand", guess_version(vers, c.name, c.files), c.kind) for c in mm.scan_unmanaged()]
            print(f"{'STATUS':6}  {'MOD':28} {'VERSION':14} TYPE")
            for n, st, v, t in sorted(rows, key=lambda r: (r[3] != "framework", r[0].lower())):
                print(f"{st:6}  {n:28} {v or '-':14} {t}")
            print("\non = enabled, off = disabled, hand = installed by hand (not managed yet)")
        elif args.cmd == "install":
            r = mm.install(Path(args.source), args.name)
            print(f"Installed '{r.name}': {r.files} file(s), {r.layout}" + (f"; skipped {r.skipped}" if r.skipped else ""))
            if not args.no_enable and (not r.replaced or r.was_enabled):
                mm.enable(r.name)
                print(f"Enabled '{r.name}'")
        elif args.cmd == "enable":
            for n in args.names:
                mm.enable(n)
        elif args.cmd == "disable":
            for n in args.names:
                mm.disable(n)
        elif args.cmd == "uninstall":
            for n in args.names:
                mm.uninstall(n)
        elif args.cmd == "scan":
            for c in mm.scan_unmanaged():
                print(f"{c.name}  [{c.kind}]  {len(c.files)} file(s) in {', '.join(c.wheres)}")
        elif args.cmd == "adopt":
            want = {n.lower() for n in args.names}
            for c in mm.scan_unmanaged():
                if not want or c.name.lower() in want:
                    print("Now managing:", mm.adopt(c))
    except ModError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

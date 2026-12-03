#!/usr/bin/env python3
"""
ZZZ Mod Fixer — Rollback Core
File: zzz-mod-fixer-rollback.py

Manages automatic hidden backup of INI and BUF files during every tool run,
and provides restore / delete operations for the Rolling Back UI section.

All backups are stored in:
    %LOCALAPPDATA%\\Hash_ZZZ_Caches\\
        Hash Character Mods Updater\\
            (.ini) Caches\\
                2026-04-15_10-12-58\\     <- one folder = one tool run session
                    session.json           <- metadata + original paths
                    charA.txt              <- INI backed up as .txt
                    charB.txt
        Buffer Stride Updater\\
            (.ini) Caches\\
                2026-04-15_10-12-58\\
                    session.json
                    charA.txt
            (.buf) Buffer Backup\\
                2026-04-15_10-12-58\\
                    session.json
                    charA.buf
        Jane Doe Remapper\\
            (.buf) JaneDoe Backup\\
                2026-04-15_10-12-58\\
                    session.json
                    jane_hair.buf
        Dialyn Remapper\\
            (.buf) Dialyn Backup\\
                2026-04-15_10-12-58\\
                    session.json
                    dialyn_body.buf

This module is completely independent from the checkbox-based user-visible
backup system. It always runs silently in the background whenever files are
actually modified by any of the three tools.

The Hash section used to keep a "(.buf) Backup" history too. That folder is no
longer registered, so older Hash BUF sessions stay on disk but are not listed;
buffer files are rolled back from the Buffer Stride Updater history instead.

GUI integration points (zzz-mod-fixer-gui.py):

  1. Import via importlib at application startup (same pattern as other tools).

  2. In each tool worker, BEFORE tool starts:
         session_ctx = rollback.begin_session("Hash Character Mods Updater")

  3. Inside patched save / remap_binary, BEFORE file is overwritten:
         rollback.backup_ini_file(original_ini_path, session_ctx)
         rollback.backup_buf_file(original_buf_path, session_ctx)

  4. In each tool worker, AFTER tool finishes:
         rollback.finalize_session(session_ctx)

  5. Rolling Back UI - populate session cards (left panel):
         sessions = rollback.list_sessions(section, file_type)

  6. Rolling Back UI - populate file rows (right panel, after Sync click):
         files = rollback.load_session_files(session_dir)

  7. Rolling Back UI - button actions:
         rollback.restore_file(session_dir, file_entry)
         rollback.delete_file(session_dir, file_entry)
         rollback.restore_all(session_dir)
         rollback.delete_all(session_dir)

  8. Retention - automatic, 30 days: finalize_session() prunes every section once a
     run has saved new history, so old sessions disappear without a button.

  9. One-time tidy-up at GUI startup - legacy Hash BUF history folder:
         rollback.remove_legacy_hash_buf_backup()
"""

import os
import json
import shutil
import datetime
from pathlib import Path


# -----------------------------------------------------------------------------
#  CONSTANTS
# -----------------------------------------------------------------------------

BASE_CACHE_FOLDER = "Hash_ZZZ_Caches"
SESSION_MANIFEST  = "session.json"

# Format version of session.json. Bump this whenever the manifest layout
# changes, so readers can migrate instead of silently misreading it.
# Sessions written before this key existed are version 1 (same layout).
CACHE_SCHEMA_VERSION = 1

# Retention: history older than this many days is removed automatically. The clock
# starts with the first run of this build that saves history (finalize_session()), so
# nothing is deleted while the tool sits unused.
MAX_SESSION_AGE_DAYS = 30

# File types supported by each sidebar section
SECTION_FILE_TYPES = {
    # The hash flow writes INI only; BUF work belongs to Buffer Stride Updater.
    "Hash Character Mods Updater": ["ini"],
    "Buffer Stride Updater":       ["ini", "buf"],
    "Jane Doe Remapper":           ["buf"],
    "Dialyn Remapper":             ["buf"],
}

# Subfolder name inside each section directory, keyed by file type
TYPE_SUBFOLDERS = {
    "Hash Character Mods Updater": {
        "ini": "(.ini) Caches",
        # The old "(.buf) Backup" folder is intentionally not registered: sessions
        # written before the split stay on disk, but the Hash tab no longer lists
        # them; buffer history belongs to "Buffer Stride Updater".
    },
    # Agenda 4: the buffer flow keeps its own history, so a buffer repair never mixes
    # with a hash run in the Rolling Back list.
    "Buffer Stride Updater": {
        "ini": "(.ini) Caches",
        "buf": "(.buf) Buffer Backup",
    },
    "Jane Doe Remapper": {
        "buf": "(.buf) JaneDoe Backup",
    },
    "Dialyn Remapper": {
        "buf": "(.buf) Dialyn Backup",
    },
}

# Folder the Hash section used for BUF history before buffer work moved to
# Buffer Stride Updater. Nothing reads it today; remove_legacy_hash_buf_backup()
# deletes it once, including any history it still holds.
LEGACY_HASH_BUF_FOLDER = "(.buf) Backup"


# Legacy section names that own cache folders from older builds.
# READ-ONLY: list_sessions() falls back to these folders when the current name
# has no sessions. Nothing is renamed, moved or deleted, so a stale alias is
# harmless (it simply returns nothing).
#
# Audited 2026-11-26 against the real cache and the oldest bundled tool copies
# (v2.3.0, v2.4.0): %LOCALAPPDATA%\Hash_ZZZ_Caches holds exactly the current
# names ("Hash Character Mods Updater", "Jane Doe Remapper"; "Dialyn Remapper"
# has no folder yet), and both old copies use those same names and subfolders.
# No legacy name is known to exist, so the map stays empty: an invented alias
# would only make list_sessions() look in a folder that never existed. When a
# real old folder name shows up, add one line per section, e.g.
#     "Jane Doe Remapper": ("Jane Doe Remap",),
SECTION_ALIASES = {}


# -----------------------------------------------------------------------------
#  PATH RESOLUTION
# -----------------------------------------------------------------------------

def get_base_cache_dir():
    """
    Returns the base cache root:
        %LOCALAPPDATA%\\Hash_ZZZ_Caches

    Raises EnvironmentError if LOCALAPPDATA is unavailable.
    """
    local_appdata = os.environ.get("LOCALAPPDATA")
    if not local_appdata:
        raise EnvironmentError(
            "LOCALAPPDATA environment variable is not available. "
            "Rollback cache cannot be located on this system."
        )
    return Path(local_appdata) / BASE_CACHE_FOLDER


def get_type_dir(section, file_type):
    """
    Returns the directory that holds all session folders for a given
    section + file_type combination.

    Example:
        get_type_dir("Hash Character Mods Updater", "ini")
        -> ...\\Hash_ZZZ_Caches\\Hash Character Mods Updater\\(.ini) Caches

    Raises ValueError for unknown section or file_type.
    """
    if section not in TYPE_SUBFOLDERS:
        raise ValueError(f"Unknown section: '{section}'")
    type_map = TYPE_SUBFOLDERS[section]
    if file_type not in type_map:
        raise ValueError(
            f"Section '{section}' does not support file type '{file_type}'. "
            f"Supported: {list(type_map.keys())}"
        )
    return get_base_cache_dir() / section / type_map[file_type]


def get_supported_types(section):
    """Returns the list of file types a section supports, e.g. ['ini', 'buf']."""
    return SECTION_FILE_TYPES.get(section, [])


def remove_legacy_hash_buf_backup():
    """
    Deletes the `(.buf) Backup` folder the Hash section used before the split,
    including the BUF history it still holds.

    Only `<cache>/Hash Character Mods Updater/(.buf) Backup` is considered. Since buffer
    work moved to Buffer Stride Updater the Hash tab no longer lists that folder, so its
    sessions cannot be synced or restored any more; keeping them only wastes space. The
    folder is never recreated, so this happens at most once per machine. Nothing outside
    that exact path is touched - the INI history, the Buffer/Stride history, the Data/ZZMI
    backups and the manual backup folders chosen in each sidebar tab are not its business.

    Returns:
        True when the folder was removed, False otherwise.
    """
    try:
        legacy = get_base_cache_dir() / "Hash Character Mods Updater" / LEGACY_HASH_BUF_FOLDER
    except EnvironmentError:
        return False
    if not legacy.is_dir():
        return False
    try:
        shutil.rmtree(str(legacy))
    except OSError:
        return False
    return True


def is_available():
    """
    Returns True if the rollback system can locate its cache directory.
    The GUI calls this on startup to decide whether to enable Rolling Back.
    """
    try:
        get_base_cache_dir()
        return True
    except EnvironmentError:
        return False


# -----------------------------------------------------------------------------
#  SESSION CREATION  (called by GUI workers before/during tool execution)
# -----------------------------------------------------------------------------

def begin_session(section):
    """
    Creates and returns a session context for one complete tool run.
    Must be called BEFORE the tool begins modifying any files.

    The returned dict is passed to backup_ini_file() / backup_buf_file()
    as files are processed, and finally to finalize_session() when the
    tool finishes.

    Session context structure:
    {
        "session_id": "2026-04-15_10-12-58",
        "timestamp":  1745310778,
        "datetime":   "2026-04-15 10:12:58",
        "section":    "Hash Character Mods Updater",
        "types": {
            "ini": {
                "session_dir": Path(...\\.(.ini) Caches\\2026-04-15_10-12-58),
                "files":       []   <- populated by backup_ini_file()
            },
            "buf": {
                "session_dir": Path(...\\(.buf) Backup\\2026-04-15_10-12-58),
                "files":       []   <- populated by backup_buf_file()
            }
        }
    }
    """
    # session_id has one-second resolution; if that session folder already
    # exists it gets a "_2", "_3", ... suffix, so two runs started within the
    # same second never share (and overwrite) one folder.
    now        = datetime.datetime.now()
    session_id = now.strftime("%Y-%m-%d_%H-%M-%S")
    timestamp  = int(now.timestamp())
    dt_str     = now.strftime("%Y-%m-%d %H:%M:%S")

    ctx = {
        "session_id": session_id,
        "timestamp":  timestamp,
        "datetime":   dt_str,
        "section":    section,
        "types":      {},
    }

    supported_types = list(get_supported_types(section))
    type_dirs       = {ft: get_type_dir(section, ft) for ft in supported_types}

    # Two runs can start inside the same second (a double click, or a second
    # GUI instance). Reusing the folder would overwrite the first run's
    # session.json, leaving its backups on disk but absent from the history
    # list: impossible to Sync or Restore, and only wasting space. Give the
    # newcomer the first free suffix instead: _2, _3, ...
    base_id = session_id
    suffix  = 1
    while any((type_dirs[ft] / session_id).exists() for ft in supported_types):
        suffix += 1
        session_id = f"{base_id}_{suffix}"

    ctx["session_id"] = session_id
    for ft in supported_types:
        ctx["types"][ft] = {
            "session_dir": type_dirs[ft] / session_id,
            "files":       [],
        }

    return ctx


def backup_ini_file(original_path, session_ctx):
    """
    Copies an INI file into the session's (.ini) Caches folder as a .txt backup.

    IMPORTANT: Call this BEFORE the original file is moved or overwritten
    by the tool. The original_path must still exist on disk.

    Naming: original_path.stem + ".txt"
            e.g. "charA.ini" is backed up as "charA.txt"
    Name collisions (two INIs with the same stem) are resolved:
            "charA_1.txt", "charA_2.txt", ...

    Updates session_ctx["types"]["ini"]["files"] in-place.
    Returns True on success, False on failure.
    """
    ini_ctx = session_ctx["types"].get("ini")
    if ini_ctx is None:
        return False  # This section does not back up INI files

    original_path = Path(original_path)
    if not original_path.exists():
        return False

    session_dir = Path(ini_ctx["session_dir"])
    session_dir.mkdir(parents=True, exist_ok=True)

    backup_name = original_path.stem + ".txt"
    backup_path = session_dir / backup_name

    counter = 1
    while backup_path.exists():
        backup_name = f"{original_path.stem}_{counter}.txt"
        backup_path = session_dir / backup_name
        counter += 1

    try:
        shutil.copy2(str(original_path), str(backup_path))
        ini_ctx["files"].append({
            "backup_name":   backup_name,
            "original_path": str(original_path.resolve()),
            "original_type": "ini",
        })
        return True
    except Exception as e:
        return False


def backup_buf_file(original_path, session_ctx):
    """
    Copies a BUF file into the session's (.buf) folder.

    IMPORTANT: Call this BEFORE the original file is overwritten by the tool.

    Name collisions resolved: "charA_1.buf", "charA_2.buf", ...

    Updates session_ctx["types"]["buf"]["files"] in-place.
    Returns True on success, False on failure.
    """
    buf_ctx = session_ctx["types"].get("buf")
    if buf_ctx is None:
        return False

    original_path = Path(original_path)
    if not original_path.exists():
        return False

    session_dir = Path(buf_ctx["session_dir"])
    session_dir.mkdir(parents=True, exist_ok=True)

    backup_name = original_path.name
    backup_path = session_dir / backup_name

    counter = 1
    while backup_path.exists():
        backup_name = f"{original_path.stem}_{counter}{original_path.suffix}"
        backup_path = session_dir / backup_name
        counter += 1

    try:
        shutil.copy2(str(original_path), str(backup_path))
        buf_ctx["files"].append({
            "backup_name":   backup_name,
            "original_path": str(original_path.resolve()),
            "original_type": "buf",
        })
        return True
    except Exception as e:
        return False


def finalize_session(session_ctx):
    """
    Called AFTER the tool worker finishes. For each file type:

    - If files were backed up:
        writes session.json and keeps the session folder.
        This session will appear as a card in the Rolling Back history.

    - If no files were backed up (tool ran but nothing actually changed):
        removes the session folder if it was created, does NOT create
        a history entry. Satisfies: "no real change = no session".

    Returns a summary of how many files were saved per type:
        {"ini": 3, "buf": 5}    (0 = no session created for that type)
    """
    summary = {}

    for ft, type_ctx in session_ctx["types"].items():
        session_dir = Path(type_ctx["session_dir"])
        files       = type_ctx["files"]

        if not files:
            if session_dir.exists():
                try:
                    shutil.rmtree(str(session_dir))
                except Exception:
                    pass
            summary[ft] = 0
            continue

        manifest = {
            "cache_version": CACHE_SCHEMA_VERSION,
            "session_id": session_ctx["session_id"],
            "timestamp":  session_ctx["timestamp"],
            "datetime":   session_ctx["datetime"],
            "section":    session_ctx["section"],
            "type":       ft,
            "files":      files,
        }

        manifest_path = session_dir / SESSION_MANIFEST
        try:
            with open(str(manifest_path), "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=2, ensure_ascii=False)
            summary[ft] = len(files)
            print(
                f"— {len(files)} {ft.upper()} file(s)."
            )
        except Exception as e:
            summary[ft] = 0

    # Retention: a run that saved history also drops expired history, so the 30-day
    # window starts with the first run of this build and stays enforced with no button
    # and no background timer. A run that saved nothing prunes nothing.
    if any(summary.values()):
        prune_all_sessions()

    return summary


# -----------------------------------------------------------------------------
#  SESSION LISTING  (called by Rolling Back UI to build session cards)
# -----------------------------------------------------------------------------

def list_sessions(section, file_type):
    """
    Returns all valid sessions for a given section + file_type, newest first.

    Each entry in the returned list:
    {
        "cache_version": 1,
        "session_id":  "2026-04-15_10-12-58",
        "timestamp":   1745310778,
        "datetime":    "2026-04-15 10:12:58",
        "section":     "Hash Character Mods Updater",
        "type":        "ini",
        "session_dir": Path(...),
        "file_count":  3,
    }

    A folder without a readable session.json is silently skipped.
    cache_version is reported as 1 for sessions written before the key
    existed, so old and new sessions can be read side by side.
    Legacy folder names from SECTION_ALIASES are read as a fallback when the
    current folder name has no sessions (read-only, nothing is renamed).
    Returns [] if the type directory does not exist or has no valid sessions.
    """
    try:
        type_dir = get_type_dir(section, file_type)
    except ValueError:
        return []

    # Current folder name first; legacy names only when it has no sessions.
    # The fallback only reads, so a stale alias cannot disturb anything.
    for name in (section,) + tuple(SECTION_ALIASES.get(section, ())):
        folder = type_dir if name == section else get_base_cache_dir() / name / type_dir.name
        if not folder.is_dir():
            continue
        found = _read_sessions(folder, section, file_type)
        if found:
            return found
    return []


def _read_sessions(type_dir, section, file_type):
    """
    Reads every valid session inside one type directory, newest first.
    Folders without a readable session.json are silently skipped.
    """
    sessions = []
    for item in type_dir.iterdir():
        if not item.is_dir():
            continue
        manifest_path = item / SESSION_MANIFEST
        if not manifest_path.exists():
            continue
        try:
            with open(str(manifest_path), "r", encoding="utf-8") as f:
                manifest = json.load(f)
            sessions.append({
                "cache_version": manifest.get("cache_version", CACHE_SCHEMA_VERSION),
                "session_id":  manifest.get("session_id",  item.name),
                "timestamp":   manifest.get("timestamp",   0),
                "datetime":    manifest.get("datetime",    item.name),
                "section":     manifest.get("section",     section),
                "type":        manifest.get("type",        file_type),
                "session_dir": item,
                "file_count":  len(manifest.get("files", [])),
            })
        except Exception:
            continue  # Corrupt session.json — skip silently

    sessions.sort(key=lambda s: s["timestamp"], reverse=True)
    return sessions


def prune_sessions(section, file_type, max_age_days=MAX_SESSION_AGE_DAYS):
    """
    Deletes sessions older than `max_age_days` for one section + file type.

    The retention window is 30 days: a session saved more than a month ago is
    removed, so the history never grows without bound and no button is needed.
    finalize_session() calls this (through prune_all_sessions()) only after a run that
    actually saved history, so a cache left alone keeps its history until next use.

    Safety rules, deliberately conservative:
      - Age comes from session.json ("timestamp"), never from the folder name or the
        file times, so copying or touching the cache cannot make history look newer.
      - A folder whose session.json is missing, unreadable or carries no usable
        timestamp is never deleted: it may still be salvageable, so it is only
        reported.
      - Only the current section folder is pruned. Legacy folders listed in
        SECTION_ALIASES are read-only and stay untouched.
      - Failing to remove one folder is reported, not raised, so the remaining
        folders are still processed.

    Returns:
        {
          "kept":    int,            sessions still on disk
          "deleted": [session_id],   removed
          "skipped": [folder_name],  no readable manifest / no usable timestamp
          "failed":  [folder_name],  could not be removed
        }
    """
    empty = {"kept": 0, "deleted": [], "skipped": [], "failed": []}
    try:
        max_age_days = int(max_age_days)
    except (TypeError, ValueError):
        max_age_days = MAX_SESSION_AGE_DAYS
    # A nonsense limit must never wipe the history: fall back to 30 days.
    if max_age_days <= 0:
        max_age_days = MAX_SESSION_AGE_DAYS
    cutoff = datetime.datetime.now().timestamp() - max_age_days * 86400

    try:
        type_dir = get_type_dir(section, file_type)
    except ValueError:
        return empty
    if not type_dir.is_dir():
        return empty

    sessions = _read_sessions(type_dir, section, file_type)
    readable = {s["session_dir"] for s in sessions}
    skipped  = sorted(p.name for p in type_dir.iterdir()
                      if p.is_dir() and p not in readable)

    # Oldest first, so the reported deletions read that way. A session without a
    # usable timestamp has no knowable age, so it is kept and only reported.
    expired = []
    for entry in sorted(sessions, key=lambda s: (s["timestamp"], s["session_dir"].name)):
        stamp = entry["timestamp"]
        if not isinstance(stamp, (int, float)) or stamp <= 0:
            skipped.append(entry["session_dir"].name)
            continue
        if stamp < cutoff:
            expired.append(entry)

    deleted, failed = [], []
    for entry in expired:
        folder = entry["session_dir"]
        try:
            shutil.rmtree(str(folder))
            deleted.append(entry["session_id"])
        except Exception:
            failed.append(folder.name)

    return {"kept": len(sessions) - len(deleted), "deleted": deleted,
            "skipped": sorted(skipped), "failed": failed}


def prune_all_sessions(max_age_days=MAX_SESSION_AGE_DAYS):
    """
    Prunes every section + file type and returns the totals.

    finalize_session() calls this after a run that saved history, so one run brings the
    whole cache back inside the retention window instead of only the section that was
    used. Returns {"deleted": int, "skipped": int, "failed": int}.
    """
    totals = {"deleted": 0, "skipped": 0, "failed": 0}
    for section, file_types in SECTION_FILE_TYPES.items():
        for file_type in file_types:
            outcome = prune_sessions(section, file_type, max_age_days=max_age_days)
            totals["deleted"] += len(outcome["deleted"])
            totals["skipped"] += len(outcome["skipped"])
            totals["failed"] += len(outcome["failed"])
    return totals


def load_session_files(session_dir):
    """
    Reads and returns the file list from a session's session.json.
    Used by the Rolling Back UI to populate the file rows in the right
    panel after the user clicks a session's Sync button.

    Each file entry:
    {
        "backup_name":   "charA.txt",
        "original_path": "D:\\ZZMI\\Mods\\CharA\\charA.ini",
        "original_type": "ini",
    }

    Returns [] if session.json is missing or unreadable.
    """
    manifest_path = Path(session_dir) / SESSION_MANIFEST
    if not manifest_path.exists():
        return []
    try:
        with open(str(manifest_path), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        return manifest.get("files", [])
    except Exception:
        return []


# -----------------------------------------------------------------------------
#  INTERNAL HELPERS
# -----------------------------------------------------------------------------

def _write_session_manifest(session_dir, updated_files):
    """
    Overwrites the 'files' list in session.json while preserving all
    other metadata fields (session_id, datetime, section, type, ...).
    Returns True on success.
    """
    manifest_path = Path(session_dir) / SESSION_MANIFEST
    if not manifest_path.exists():
        return False
    try:
        with open(str(manifest_path), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        manifest["files"] = updated_files
        with open(str(manifest_path), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
        return True
    except Exception as e:
        return False


def _has_backup_files(session_dir):
    """
    Returns True if at least one actual backup file remains in the session
    folder (session.json itself is not counted as a backup file).
    """
    session_dir = Path(session_dir)
    if not session_dir.exists():
        return False
    return any(
        True for f in session_dir.iterdir()
        if f.is_file() and f.name != SESSION_MANIFEST
    )


def _remove_session(session_dir):
    """Removes an entire session folder including session.json."""
    session_dir = Path(session_dir)
    if session_dir.exists():
        try:
            shutil.rmtree(str(session_dir))
        except Exception as e:
            pass


def _remove_entry_and_cleanup(session_dir, backup_name):
    """
    Removes a single file entry from session.json by backup_name.
    If no backup files remain after removal, deletes the session folder entirely.
    """
    session_dir = Path(session_dir)
    files   = load_session_files(session_dir)
    updated = [f for f in files if f.get("backup_name") != backup_name]

    if updated:
        _write_session_manifest(session_dir, updated)
        # Also remove folder if physical backups are all gone
        if not _has_backup_files(session_dir):
            _remove_session(session_dir)
    else:
        # Last entry removed — session is done
        _remove_session(session_dir)


# -----------------------------------------------------------------------------
#  RESTORE / DELETE  (called by Rolling Back UI button handlers)
# -----------------------------------------------------------------------------

def restore_file(session_dir, file_entry):
    """
    Restores a single backup file to its original location.

    INI -> copies .txt backup back to the original .ini path
    BUF -> copies .buf backup back to the original .buf path

    After a successful copy:
        - backup file is deleted from session folder
        - session.json is updated
        - session folder is removed if it has become empty

    Returns (success: bool, message: str).
    """
    session_dir   = Path(session_dir)
    backup_name   = file_entry.get("backup_name", "")
    original_path = file_entry.get("original_path", "")
    original_type = file_entry.get("original_type", "")

    if not backup_name:
        return False, "Invalid entry: 'backup_name' is missing."

    if not str(original_path).strip():
        return False, f"Invalid entry: 'original_path' is empty for {backup_name}."

    original_path = Path(original_path)
    backup_path   = session_dir / backup_name

    if not backup_path.exists():
        # Physical file already gone — still clean the manifest
        _remove_entry_and_cleanup(session_dir, backup_name)
        return False, f"Backup file not found on disk: {backup_name}"

    try:
        original_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(backup_path), str(original_path))
        backup_path.unlink()
        _remove_entry_and_cleanup(session_dir, backup_name)
        label = "INI" if original_type == "ini" else "BUF"
        return True, f"[{label}] Restored: {backup_name} -> {original_path.name}"
    except Exception as e:
        return False, f"Failed to restore {backup_name}: {e}"


def delete_file(session_dir, file_entry):
    """
    Permanently deletes a single backup file from the session (no restore).
    Updates session.json and removes the session folder if now empty.

    Returns (success: bool, message: str).
    """
    session_dir = Path(session_dir)
    backup_name = file_entry.get("backup_name", "")

    if not backup_name:
        return False, "Invalid entry: 'backup_name' is missing."

    backup_path = session_dir / backup_name

    try:
        if backup_path.exists():
            backup_path.unlink()
        _remove_entry_and_cleanup(session_dir, backup_name)
        return True, f"Deleted backup: {backup_name}"
    except Exception as e:
        return False, f"Failed to delete {backup_name}: {e}"


def restore_all(session_dir):
    """
    Restores every backup file in a session to its original location.

    Full success  -> session folder removed entirely.
    Partial fail  -> session.json updated with only failed entries;
                     their physical backups remain for a future retry.

    Returns (success_count: int, fail_count: int, messages: list[str]).
    """
    session_dir = Path(session_dir)
    files       = load_session_files(session_dir)
    ok          = 0
    fail        = 0
    msgs        = []
    failed      = []

    for entry in files:
        backup_name   = entry.get("backup_name", "")
        original_path = entry.get("original_path", "")
        original_type = entry.get("original_type", "")
        backup_path   = session_dir / backup_name

        if not backup_path.exists():
            fail += 1
            msgs.append(f"Not found: {backup_name}")
            failed.append(entry)
            continue

        if not str(original_path).strip():
            fail += 1
            msgs.append(f"Empty original path for: {backup_name}")
            failed.append(entry)
            continue

        try:
            dest = Path(original_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(backup_path), str(dest))
            backup_path.unlink()
            ok += 1
            label = "INI" if original_type == "ini" else "BUF"
            msgs.append(f"[{label}] Restored: {backup_name}")
        except Exception as e:
            fail += 1
            msgs.append(f"Failed: {backup_name} — {e}")
            failed.append(entry)

    if failed:
        _write_session_manifest(session_dir, failed)
        if not _has_backup_files(session_dir):
            _remove_session(session_dir)
    else:
        _remove_session(session_dir)

    return ok, fail, msgs


def delete_all(session_dir):
    """
    Permanently deletes all backup files in a session (no restore).
    The session folder is always removed when this finishes,
    even if some individual deletions fail.

    Returns (success_count: int, fail_count: int, messages: list[str]).
    """
    session_dir = Path(session_dir)
    files       = load_session_files(session_dir)
    ok          = 0
    fail        = 0
    msgs        = []

    for entry in files:
        backup_name = entry.get("backup_name", "")
        backup_path = session_dir / backup_name
        try:
            if backup_path.exists():
                backup_path.unlink()
            ok += 1
            msgs.append(f"Deleted: {backup_name}")
        except Exception as e:
            fail += 1
            msgs.append(f"Failed to delete {backup_name}: {e}")

    # Always remove the session folder after delete_all
    _remove_session(session_dir)

    return ok, fail, msgs
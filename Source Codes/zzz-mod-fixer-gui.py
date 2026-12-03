# --- START OF FILE zzz-mod-fixer-gui.py ---

import os
import sys
import json
import datetime
import time
import struct
import shutil
import threading
import webbrowser
import urllib.request
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import tkinter.font as tkfont
from pathlib import Path
from PIL import Image, ImageTk
import importlib.util


if getattr(sys, 'frozen', False):
    _BASE_DIR = Path(sys._MEIPASS)
    _DATA_DIR = Path(sys.executable).parent
else:
    _BASE_DIR = Path(__file__).parent
    _DATA_DIR = _BASE_DIR

_ICON_CACHE_DIR = _BASE_DIR / "Assets" / "Icons"

APP_VERSION     = "v2.4.0"
_GITHUB_REPO    = "Vonksdesu/ZZZ-Mod-Fixer"
_GITHUB_API_URL = f"https://api.github.com/repos/{_GITHUB_REPO}/releases/latest"
_GITHUB_REL_URL = f"https://github.com/{_GITHUB_REPO}/releases/latest"
_TAG_PREFIX     = "zzz-mod-fixer-"   # tag format: zzz-mod-fixer-v2.0.0

# Canonical section keys — FROZEN. They name the rollback cache folders
# (%LOCALAPPDATA%\Hash_ZZZ_Caches\<key>\...) and the keys in config.json, so
# they must never change. Only the text shown in the sidebar / SECTION tab bar
# is customisable, via Config/config.json -> "section_labels".
_SECTION_KEYS = ("Hash Character Mods Updater", "Buffer Stride Updater", "Jane Doe Remapper", "Dialyn Remapper")
_DEFAULT_SECTION_LABELS = {
    "Hash Character Mods Updater": "Hash Character Mods Updater",
    "Buffer Stride Updater":       "Buffer/Stride Updater",
    "Jane Doe Remapper":           "Jane Doe Remapper",
    "Dialyn Remapper":             "Dialyn Remapper",
}
_FOLDER_ICON_PATH = _ICON_CACHE_DIR / "folder.png"
_REFRESH_ICON_PATH = _ICON_CACHE_DIR / "refresh.png"


class _GuiStdout:
    def __init__(self, gui, section_name=None):
        self._gui = gui
        self._section_name = section_name
        self._buffer = ""
        self._queue = []
        self._lock = threading.Lock()
        self._flush_scheduled = False

    def write(self, data):
        if not data:
            return
        with self._lock:
            self._buffer += data
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if not self._should_filter(line):
                    self._queue.append(line + "\n")

            if self._queue and not self._flush_scheduled:
                self._flush_scheduled = True
                self._gui.after(40, self._flush_to_gui)

    def _flush_to_gui(self):
        with self._lock:
            if not self._queue:
                self._flush_scheduled = False
                return
            text_chunk = "".join(self._queue)
            self._queue.clear()
            self._flush_scheduled = False
        self._gui._append_cli_output(text_chunk, self._section_name)

    def flush(self):
        with self._lock:
            if self._buffer:
                if not self._should_filter(self._buffer):
                    self._queue.append(self._buffer)
                self._buffer = ""
            if not self._queue:
                return
            text_chunk = "".join(self._queue)
            self._queue.clear()
            self._flush_scheduled = False
        if threading.current_thread() is threading.main_thread():
            self._gui._append_cli_output(text_chunk, self._section_name)
        else:
            self._gui.after(0, lambda c=text_chunk, s=self._section_name: self._gui._append_cli_output(c, s))

    @staticmethod
    def _should_filter(text: str) -> bool:
        normalized = text.strip().lower()   # strip() removes leading tab — intentional
        if not normalized:
            return False
        # Suppress CLI quit/exit prompts (not relevant in GUI context)
        if normalized.startswith("press") and ("exit" in normalized or "quit" in normalized):
            return True
        # Suppress high-volume 'Skipping' diagnostic noise.
        # These lines are printed for EVERY unrecognised hash in every .ini file.
        # A typical large mod folder can produce thousands of these lines, flooding
        # the GUI event queue with zero actionable information for the end user.
        # Note: normalized has already been .strip()'d so we check startswith, NOT '\tskipping'.
        if normalized.startswith("skipping ") and (
            "no tasks available" in normalized
            or "already checked/processed" in normalized
        ):
            return True
        # Suppress the character-module loader diagnostics. They describe the tool's own
        # startup (one line per module plus raw collision sets), not the mod being fixed,
        # and they only reach this tab when the preloaded module is not ready yet.
        if (normalized.startswith(("loading ", "[v] loaded ",
                                   "[v] indexed section checks attached",
                                   "[v] variant-skin hashes follow"))
                or "has hash collisions:" in normalized):
            return True
        return False


class _ToolTip:
    def __init__(self, widget, text):
        self._widget = widget
        self._text = text
        self._tip = None
        widget.bind('<Enter>', self._show)
        widget.bind('<Leave>', self._hide)
        widget.bind('<Motion>', self._move)

    def _show(self, event=None):
        if self._tip is not None:
            return
        self._tip = tk.Toplevel(self._widget)
        self._tip.overrideredirect(True)
        self._tip.attributes('-topmost', True)
        label = tk.Label(self._tip, text=self._text, bg='#ffffe0', fg='#000000', relief='solid', borderwidth=1, padx=4, pady=2, font=('Tahoma', 9))
        label.pack()
        self._move(event)

    def _move(self, event=None):
        if self._tip is None:
            return
        x = self._widget.winfo_pointerx() + 12
        y = self._widget.winfo_pointery() + 12
        self._tip.geometry(f'+{x}+{y}')

    def _hide(self, event=None):
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None

class ZZZModFixerGUI(tk.Tk):
    def __init__(self):
        super().__init__()

        self.title("ZZZ Mod Fixer GUI")
        self.geometry("1100x720")
        self.minsize(1100, 720)

        icon_path = _BASE_DIR / "Assets" / "Icons" / "zzzlogo.png"
        if icon_path.exists():
            try:
                img = Image.open(icon_path)
                photo = ImageTk.PhotoImage(img)
                self.iconphoto(True, photo)
                self._icon_img = photo
            except Exception:
                pass

        self._init_style()
        self._current_section = None
        self._section_frames = {}
        self._action_buttons = []
        self._path_entry = None
        self._rollback = None          # rollback module, loaded after layout
        self._rb_active_border  = None # currently highlighted session card border
        self._rb_active_session = None # dict of the synced session
        self._rb_session_dir    = None # Path to active session folder
        # ── Priority 2: Lazy / preload caches ────────────────────────────────
        self._guides_loaded  = False   # True after Guides tab is first opened
        self._fixer_module   = None    # zzz-mod-fixer module; preloaded once in bg
        self._fixer_mod_lock = threading.Lock()  # guard concurrent preload vs use
        # ─────────────────────────────────────────────────────────────────────
        self._path_placeholders = {
            "Hash Character Mods Updater": "Drive:\\...\\ZZMI\\Mods",
            "Buffer Stride Updater": "Drive:\\...\\ZZMI\\Mods",
            "Jane Doe Remapper": "Drive:\\...\\ZZMI\\Mods\\(Your_JaneDoe_Folder_Mod)",
            "Dialyn Remapper": "Drive:\\...\\ZZMI\\Mods\\(Your_Dialyn_Folder_Mod)",
            "Rolling Back": "",
            "Guides": "",
        }
        self._mod_paths = {
            "Hash Character Mods Updater": "",
            "Buffer Stride Updater": "",
            "Jane Doe Remapper": "",
            "Dialyn Remapper": "",
            "Rolling Back": "",
            "Guides": "",
        }
        self._config_path = _DATA_DIR / "Config" / "config.json"
        self._load_config()
        self._init_vars()
        self._init_layout()
        self._bind_sidebar_hover()
        self._apply_path_placeholder()
        self._rollback = self._load_rollback_module()
        # One-time tidy-up: the Hash tab's `(.buf) Backup` history folder from before
        # the split. The Rollback tab no longer lists it, so its sessions cannot be
        # restored any more; the helper never raises and is a no-op once it is gone.
        if self._rollback and self._rollback.remove_legacy_hash_buf_backup():
            self._log("Rolling Back: removed the old Hash (.buf) Backup history folder.")
        # Preload zzz-mod-fixer.py in background so first button click is instant
        threading.Thread(target=self._preload_fixer_module, daemon=True).start()

    @staticmethod
    def _setup_jump_scroll(scrollbar, widget=None):
        """
        Makes the scrollbar jump directly to the clicked position on the track.
        Uses native .fraction(x, y) to accurately map the pixel coordinate to the 
        scrollbar trough fraction, implicitly ignoring arrow buttons and borders.
        Bound via <Button-1> / <B1-Motion> so it intercepts before Tk's default.
        """
        def _jump(event):
            # 1. Determine current thumb size ratio (0.0 to 1.0)
            try:
                first, last = scrollbar.get()
                thumb_size = last - first
            except Exception:
                thumb_size = 0.0

            # 2. Get accurate fractional position based on precise pixel hit.
            # .fraction() perfectly scales the internal track excluding external paddings/arrows.
            try:
                click_fraction = scrollbar.fraction(event.x, event.y)
            except Exception:
                # Fallback purely for safety
                h = scrollbar.winfo_height()
                click_fraction = event.y / h if h > 0 else 0.0

            # 3. Shift the target up by half the thumb size to center it under the mouse
            target_fraction = click_fraction - (thumb_size / 2.0)
            target_fraction = max(0.0, min(1.0, target_fraction))

            # 4. Apply to target
            if widget:
                widget.yview_moveto(target_fraction)
            else:
                # Dynamic hook if widget isn't statically provided (e.g. tkinterweb internal elements)
                cmd = scrollbar.cget("command")
                if cmd:
                    scrollbar.tk.call(cmd, "moveto", target_fraction)
            return "break"

        scrollbar.bind("<Button-1>", _jump)
        scrollbar.bind("<B1-Motion>", _jump)

    def _on_check_update(self):
        """Triggered when user clicks Check Update. Runs version check in background."""
        btn = self._check_update_btn
        if btn.cget("text") != "Check Update":
            return   # already in progress or showing result
        btn.configure(text="Checking...", fg=self._muted, cursor="arrow", state="disabled")
        threading.Thread(target=self._check_update_worker, daemon=True).start()

    def _check_update_worker(self):
        """Background thread: calls GitHub API and updates the button accordingly."""
        btn = self._check_update_btn

        def _reset():
            btn.configure(text="Check Update", fg=self._muted,
                          cursor="hand2", state="normal")

        def _set_temporary(text, fg, delay_ms=2000):
            btn.configure(text=text, fg=fg, cursor="arrow", state="disabled")
            self.after(delay_ms, _reset)

        try:
            req = urllib.request.Request(
                _GITHUB_API_URL,
                headers={"User-Agent": f"ZZZ-Mod-Fixer/{APP_VERSION}"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            raw_tag   = data.get("tag_name", "")          # e.g. "zzz-mod-fixer-v2.1.0"
            latest    = raw_tag.replace(_TAG_PREFIX, "")  # → "v2.1.0"
            current   = APP_VERSION                       # e.g. "v2.0.0"

            if latest and latest != current:
                # New version available — open releases page and reset button
                self.after(0, lambda: webbrowser.open(_GITHUB_REL_URL))
                self.after(0, _reset)
                self.after(0, lambda: self._log(
                    f"Update available:  {current} → {latest} (opening browser)"
                ))
            else:
                # Already on latest
                self.after(0, lambda: _set_temporary("Up to Date ✓", "#6dbf6d"))

        except Exception as exc:
            self.after(0, lambda: _set_temporary("Check Failed", "#cc6666"))
            self.after(0, lambda: self._log(f"Update check failed:  {exc}"))

    def _load_rollback_module(self):
        """
        Loads zzz-mod-fixer-rollback.py from the same directory as this GUI.
        Returns the module on success, None on failure.
        Called once after the layout is built so _log is available.
        """
        script_path = _BASE_DIR / "zzz-mod-fixer-rollback.py"
        if not script_path.exists():
            self._log(f"Rollback module not found: {script_path}")
            return None
        try:
            spec   = importlib.util.spec_from_file_location("zzz_mod_fixer_rollback", str(script_path))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            if not module.is_available():
                self._log("Rollback: LOCALAPPDATA not found — Rolling Back disabled.")
                return None
            return module
        except Exception as exc:
            self._log(f"Rollback module failed to load: {exc}")
            return None

    def _init_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        bg = "#1e1e1e"
        fg = "#FFFFFF"
        panel = "#252526"
        accent = "#F68B2F"
        muted = "#B0B0B0"
        sidebar_bg = "#252526"
        sidebar_hover = "#2A2A2A"
        sidebar_active = "#252526"

        self.configure(background=bg)

        style.configure(".", background=bg, foreground=fg, fieldbackground=panel, bordercolor="#3e3e42", lightcolor="#3e3e42", darkcolor="#3e3e42", font=("Segoe UI", 9, "bold"))
        style.configure("TFrame", background=panel)
        style.configure("Panel.TFrame", background=panel)
        style.configure("Sidebar.TFrame", background=sidebar_bg)
        style.configure("TLabel", background=panel, foreground=fg, font=("Segoe UI", 9, "bold"))
        style.configure("Muted.TLabel", background=panel, foreground=muted, font=("Segoe UI", 9, "bold"))
        style.configure("Sidebar.TLabel", background=sidebar_bg, foreground=fg, font=("Segoe UI", 9, "bold"))
        style.configure("TButton", background=panel, foreground=fg, padding=(10, 6), font=("Segoe UI", 9, "bold"))
        style.configure("Topbar.TButton", background=panel, foreground=fg, padding=(8, 5), borderwidth=1, focusthickness=0, font=("Segoe UI", 9, "bold"))
        style.map("Topbar.TButton",
                  background=[("active", "#2d2d30"), ("hover", "#2d2d30")],
                  foreground=[("disabled", "#bbbbbb")],
                  focuscolor=[("", "")])
        style.configure("Accent.TButton", background="#F68B2F", foreground="#ffffff", borderwidth=0, focusthickness=0, padding=(12, 8), font=("Segoe UI", 9, "bold"))
        style.map("Accent.TButton", background=[("active", "#ff8c42")], foreground=[("disabled", "#bbbbbb")], focuscolor=[("", "")])
        style.configure("TEntry", fieldbackground=panel, font=("Segoe UI", 9, "bold"))
        style.configure("TCombobox", fieldbackground=panel, font=("Segoe UI", 9, "bold"))
        style.configure("TCheckbutton", background=panel, foreground="#ffffff", font=("Segoe UI", 9, "bold"))
        style.map("TCheckbutton",
                  background=[("active", "#2d2d30")],
                  foreground=[("active", "#ffffff")],
                  focuscolor=[("!focus", "")])
        style.configure("TNotebook", background=panel)
        style.configure("TNotebook.Tab", padding=(12, 8), font=("Segoe UI", 9, "bold"))

        self._bg = bg
        self._fg = fg
        self._panel = panel
        self._accent = accent
        self._muted = muted
        self._sidebar_bg = sidebar_bg
        self._sidebar_hover = sidebar_hover
        self._sidebar_active = sidebar_active

    def _load_config(self):
        default_data = {
            "active_section": "Hash Character Mods Updater",
            "section_labels": dict(_DEFAULT_SECTION_LABELS),
            "mod_paths": {
                "Hash Character Mods Updater": {
                    "frame_hash_updater_path": "",
                    "ini_backup_folder": "",
                    "ini_checkbox_status": False,
                },
                "Buffer Stride Updater": {
                    "frame_buffer_stride_updater_path": "",
                    "ini_backup_folder": "",
                    "ini_checkbox_status": False,
                    "buf_backup_folder": "",
                    "buf_checkbox_status": False,
                    "fix_stride": True,
                    "fix_buffer": True,
                },
                "Jane Doe Remapper": {
                    "frame_janedoe_remapper_path": "",
                    "buf_backup_folder": "",
                    "buf_checkbox_status": False,
                },
                "Dialyn Remapper": {
                    "frame_dialyn_remapper_path": "",
                    "buf_backup_folder": "",
                    "buf_checkbox_status": False,
                },
                "Guides": {},
                "Rolling Back": {},
            },
        }
        try:
            if self._config_path.exists():
                with open(self._config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if "mod_path" in data:
                    del data["mod_path"]
                if "mod_paths" in data:
                    for section, cfg in default_data["mod_paths"].items():
                        if section not in data["mod_paths"]:
                            data["mod_paths"][section] = cfg
                        elif not isinstance(data["mod_paths"][section], dict):
                            data["mod_paths"][section] = cfg
                        else:
                            merged_section = {
                                key: data["mod_paths"][section].get(key, default_val)
                                for key, default_val in cfg.items()
                            }
                            data["mod_paths"][section] = merged_section
                    # Remove stale keys that are no longer in default_data
                    stale_keys = [k for k in data["mod_paths"] if k not in default_data["mod_paths"]]
                    for k in stale_keys:
                        del data["mod_paths"][k]
                    # Keep the file order in step with the sidebar (Hash, Buffer/Stride, Jane,
                    # Dialyn, Guides, Rolling Back): a migrated section used to be appended last.
                    data["mod_paths"] = {k: data["mod_paths"][k]
                                         for k in default_data["mod_paths"]}
                merged = {**default_data, **data}
                self._config = merged
                self._normalize_section_labels()
                return
        except Exception:
            pass
        self._config = default_data
        self._normalize_section_labels()

    def _normalize_section_labels(self):
        """Keep section_labels to the frozen keys; blank/duplicate values fall back."""
        raw = self._config.get("section_labels")
        labels, dipakai = {}, set()
        for key in _SECTION_KEYS:
            value = raw.get(key) if isinstance(raw, dict) else None
            label = value.strip() if isinstance(value, str) and value.strip() else _DEFAULT_SECTION_LABELS[key]
            if label in dipakai:
                label = _DEFAULT_SECTION_LABELS[key]
            dipakai.add(label)
            labels[key] = label
        self._config["section_labels"] = labels

    def _section_label(self, key):
        """Display text for a frozen section key (see _DEFAULT_SECTION_LABELS)."""
        labels = self._config.get("section_labels")
        value = labels.get(key) if isinstance(labels, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
        return _DEFAULT_SECTION_LABELS.get(key, key)

    def _save_config(self):
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            current_section = self._current_section or self._config.get("active_section", "Hash Character Mods Updater")
            self._config.pop("mod_path", None)
            self._config["active_section"] = current_section
            with open(self._config_path, "w", encoding="utf-8") as f:
                json.dump(self._config, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            print(f"Failed to save config: {exc}")

    def _init_vars(self):
        current_section = self._config.get("active_section", "Hash Character Mods Updater")
        mod_paths_cfg = self._config.get("mod_paths", {})
        self._mod_paths = {
            "Hash Character Mods Updater": mod_paths_cfg.get("Hash Character Mods Updater", {}).get("frame_hash_updater_path", ""),
            "Buffer Stride Updater": mod_paths_cfg.get("Buffer Stride Updater", {}).get("frame_buffer_stride_updater_path", ""),
            "Jane Doe Remapper": mod_paths_cfg.get("Jane Doe Remapper", {}).get("frame_janedoe_remapper_path", ""),
            "Dialyn Remapper": mod_paths_cfg.get("Dialyn Remapper", {}).get("frame_dialyn_remapper_path", ""),
            "Rolling Back": mod_paths_cfg.get("Rolling Back", {}).get("frame_rollback_path", ""),
            "Guides": "",
        }
        hash_cfg = mod_paths_cfg.get("Hash Character Mods Updater", {})
        janedoe_remapper_cfg = mod_paths_cfg.get("Jane Doe Remapper", {})
        dialyn_remapper_cfg = mod_paths_cfg.get("Dialyn Remapper", {})
        buffer_stride_cfg = mod_paths_cfg.get("Buffer Stride Updater", {})
        section_cfg = mod_paths_cfg.get(current_section, {})
        _path_keys = {
            "Hash Character Mods Updater": "frame_hash_updater_path",
            "Buffer Stride Updater":       "frame_buffer_stride_updater_path",
            "Jane Doe Remapper":           "frame_janedoe_remapper_path",
            "Dialyn Remapper":             "frame_dialyn_remapper_path",
        }
        self.mod_path = tk.StringVar(value=section_cfg.get(_path_keys.get(current_section, ""), ""))
        # Hash Character Mods Updater exclusive vars
        self.ini_backup_folder = tk.StringVar(value=hash_cfg.get("ini_backup_folder", ""))
        self.ini_checkbox_status = tk.BooleanVar(value=bool(hash_cfg.get("ini_checkbox_status", False)))
        # Hash edits only `.ini` files, so the panel has no BUF backup state; the
        # Buffer/Stride panel below owns the BUF checkbox.
        # Remapper exclusive vars
        self.jane_remapper_buf_backup_folder = tk.StringVar(value=janedoe_remapper_cfg.get("buf_backup_folder", ""))
        self.jane_remapper_buf_checkbox_status = tk.BooleanVar(value=bool(janedoe_remapper_cfg.get("buf_checkbox_status", False)))
        self.dialyn_remapper_buf_backup_folder = tk.StringVar(value=dialyn_remapper_cfg.get("buf_backup_folder", ""))
        self.dialyn_remapper_buf_checkbox_status = tk.BooleanVar(value=bool(dialyn_remapper_cfg.get("buf_checkbox_status", False)))
        # Buffer/Stride Updater (Agenda 4): both backup checkboxes start off, per the plan.
        self.buffer_ini_backup_folder = tk.StringVar(value=buffer_stride_cfg.get("ini_backup_folder", ""))
        self.buffer_ini_checkbox_status = tk.BooleanVar(value=bool(buffer_stride_cfg.get("ini_checkbox_status", False)))
        self.buffer_buf_backup_folder = tk.StringVar(value=buffer_stride_cfg.get("buf_backup_folder", ""))
        self.buffer_buf_checkbox_status = tk.BooleanVar(value=bool(buffer_stride_cfg.get("buf_checkbox_status", False)))
        # Fix selection: both start on, which is the behaviour from before the split.
        self.buffer_fix_stride = tk.BooleanVar(value=bool(buffer_stride_cfg.get("fix_stride", True)))
        self.buffer_fix_buffer = tk.BooleanVar(value=bool(buffer_stride_cfg.get("fix_buffer", True)))
        self.status_var = tk.StringVar(value="Active")
        self.progress_var = tk.DoubleVar(value=0.0)
        self.active_section_var = tk.StringVar(value="")

        self.ini_backup_folder.trace_add("write", lambda *args: self._on_setting_changed())
        self.jane_remapper_buf_backup_folder.trace_add("write", lambda *args: self._on_setting_changed())
        self.jane_remapper_buf_checkbox_status.trace_add("write", lambda *args: self._on_setting_changed())
        self.dialyn_remapper_buf_backup_folder.trace_add("write", lambda *args: self._on_setting_changed())
        self.dialyn_remapper_buf_checkbox_status.trace_add("write", lambda *args: self._on_setting_changed())
        self.buffer_ini_backup_folder.trace_add("write", lambda *args: self._on_setting_changed())
        self.buffer_buf_backup_folder.trace_add("write", lambda *args: self._on_setting_changed())
        self.buffer_fix_stride.trace_add("write", lambda *args: self._on_setting_changed())
        self.buffer_fix_buffer.trace_add("write", lambda *args: self._on_setting_changed())

    def _init_layout(self):
        self.columnconfigure(0, weight=0)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        sidebar = ttk.Frame(self, style="Sidebar.TFrame")
        sidebar.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 0))
        sidebar.columnconfigure(0, weight=1)

        main = ttk.Frame(self)
        main.grid(row=0, column=1, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)
        main.rowconfigure(2, weight=1)

        topbar = ttk.Frame(main, padding=(12, 10), style="Panel.TFrame")
        topbar.grid(row=0, column=0, sticky="nsew", padx=(0, 0), pady=(0, 0))
        topbar.columnconfigure(1, weight=1)

        self._build_sidebar(sidebar)
        self._build_topbar(topbar)
        self._main_topbar = topbar
        sep1 = tk.Frame(main, height=6, bg="#1e1e1e")
        sep1.grid(row=1, column=0, sticky="ew")
        self._main_topbar_sep = sep1
        self._build_main_area(main)
        sep2 = tk.Frame(main, height=6, bg="#1e1e1e")
        sep2.grid(row=3, column=0, sticky="ew")
        self._build_log_area(main)

        initial = self._config.get("active_section", "Hash Character Mods Updater")
        if initial not in self._section_frames:
            initial = "Hash Character Mods Updater"
        self._show_section(initial)

    def _build_sidebar(self, parent):
        header = tk.Frame(parent, bg=self._sidebar_bg)
        header.grid(row=0, column=0, sticky="ew", pady=(15, 15))

        logo_path = _BASE_DIR / "Assets" / "Icons" / "zzzsidebarlogo.png"
        if logo_path.exists():
            try:
                img = Image.open(logo_path).convert("RGBA")
                sidebar_width = 220
                ratio = sidebar_width / img.width
                new_size = (sidebar_width, int(img.height * ratio))
                img = img.resize(new_size, Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                logo_label = tk.Label(header, image=photo, bg=self._sidebar_bg)
                logo_label.image = photo
                logo_label.pack(fill="both", expand=True)
            except Exception:
                pass

        top_sep = tk.Frame(parent, height=1, bg="#555555")
        top_sep.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        header_label = tk.Label(parent, text="MAIN", bg=self._sidebar_bg, fg="#FFFFFF", font=("Segoe UI", 9, "bold"), anchor="w")
        header_label.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 8))

        # Unified sidebar structure — add new sections/items here only
        # Item tuple: (title, desc) or (title, desc, wraplength)
        # wraplength is optional — only set it for long descriptions
        sidebar_sections = [
            {
                "header": "MAIN",
                "items": [
                    ("Hash Character Mods Updater", "Updating All Mods Hashes"),
                    ("Buffer Stride Updater", "Updating a character buffer and stride"),
                    ("Jane Doe Remapper", "Remapping Jane Doe Blend Indices"),
                    ("Dialyn Remapper", "Remapping Dialyn Blend Indices"),
                ],
            },
            {
                "header": "GUIDE",
                "items": [
                    ("Guides", "How To Use the Tool"),
                ],
            },
            {
                "header": "ROLLBACK",
                "items": [
                    ("Rolling Back", "Rolling Back Your Mods If There Are Some Broken Mods After Updating Mods Hashes Or Remapping", 170),
                ],
            },
        ]

        self.sidebar_buttons = []
        self.sidebar_items  = []
        self._sidebar_options = [(t[0], t[1]) for g in sidebar_sections for t in g["items"]]

        active_section = self._config.get("active_section", "Hash Character Mods Updater")

        current_row = 2  # rows 0=logo, 1=top_sep consumed above

        for group_idx, group in enumerate(sidebar_sections):
            header_pady = (0, 8) if group_idx == 0 else (28, 8)
            tk.Label(
                parent, text=group["header"],
                bg=self._sidebar_bg, fg="#FFFFFF",
                font=("Segoe UI", 9, "bold"), anchor="w",
            ).grid(row=current_row, column=0, sticky="ew", padx=12, pady=header_pady)
            current_row += 1

            for item_data in group["items"]:
                title      = item_data[0]          # canonical key — never displayed as-is
                title_lbl  = self._section_label(title)   # editable display text
                desc       = item_data[1]
                wrap       = item_data[2] if len(item_data) > 2 else 0
                idx        = len(self.sidebar_items)

                item_frame = tk.Frame(parent, bg=self._sidebar_bg)
                item_frame.grid(row=current_row, column=0, sticky="ew", padx=0, pady=0)
                item_frame.columnconfigure(1, weight=1)

                border_canvas = tk.Canvas(item_frame, width=0, bg=self._accent, highlightthickness=0)
                border_canvas.place(x=0, y=0, relheight=1)

                icon_canvas = tk.Canvas(item_frame, width=20, height=20, bg=self._sidebar_bg, highlightthickness=0)
                icon_canvas.grid(row=0, column=0, padx=(12, 8), pady=8)

                if title == active_section:
                    self._draw_hash_icon(icon_canvas, self._accent)
                else:
                    self._draw_diamond_icon(icon_canvas, self._accent)

                text_frame = tk.Frame(item_frame, bg=self._sidebar_bg)
                text_frame.grid(row=0, column=1, sticky="nsew", padx=(0, 12), pady=8)

                title_label = tk.Label(
                    text_frame, text=title_lbl,
                    bg=self._sidebar_bg, fg=self._fg,
                    font=("Segoe UI", 9, "bold"), anchor="w",
                )
                title_label.pack(fill="x")

                desc_kwargs = dict(
                    bg=self._sidebar_bg, fg=self._muted,
                    font=("Segoe UI", 8), anchor="w", justify="left",
                )
                if wrap:
                    desc_kwargs["wraplength"] = wrap
                desc_label = tk.Label(text_frame, text=desc, **desc_kwargs)
                desc_label.pack(fill="x")

                for widget in [item_frame, icon_canvas, text_frame, title_label, desc_label]:
                    widget.configure(cursor="hand2")
                    widget.bind("<Enter>",    lambda e, i=idx: self._on_sidebar_item_enter(i))
                    widget.bind("<Leave>",    lambda e, i=idx: self._on_sidebar_item_leave(i))
                    widget.bind("<Button-1>", lambda e, t=title: self._on_sidebar_click(t))

                self.sidebar_buttons.append(item_frame)
                self.sidebar_items.append({
                    "frame":      item_frame,
                    "border":     border_canvas,
                    "icon":       icon_canvas,
                    "title":      title_label,
                    "desc":       desc_label,
                    "text_frame": text_frame,
                    "title_text": title,
                    "index":      idx,
                })
                current_row += 1

        parent.rowconfigure(current_row, weight=1)
        current_row += 1

        bottom_frame = tk.Frame(parent, bg=self._sidebar_bg)
        bottom_frame.grid(row=current_row, column=0, sticky="ew", padx=0, pady=(0, 10))
        bottom_frame.columnconfigure(0, weight=1)

        bottom_sep = tk.Frame(bottom_frame, height=1, bg="#555555")
        bottom_sep.pack(fill="x", padx=0, pady=(0, 8))

        ver_row = tk.Frame(bottom_frame, bg=self._sidebar_bg)
        ver_row.pack(fill="x", padx=10, pady=(0, 4))
        ver_row.columnconfigure(0, weight=1)

        version_label = tk.Label(
            ver_row, text=f"{APP_VERSION} GUI",
            bg=self._sidebar_bg, fg=self._muted,
            font=("Segoe UI", 8), anchor="w",
        )
        version_label.grid(row=0, column=0, sticky="w")

        self._check_update_btn = tk.Button(
            ver_row, text="Check Update",
            bg=self._sidebar_bg, fg=self._muted,
            activebackground=self._sidebar_bg, activeforeground="#cccccc",
            relief="flat", bd=0, highlightthickness=0,
            font=("Segoe UI", 8), padx=0, pady=0,
            cursor="hand2",
            command=self._on_check_update,
        )
        self._check_update_btn.grid(row=0, column=1, sticky="e")
        self._check_update_btn.bind("<Enter>", lambda e: self._check_update_btn.configure(fg="#cccccc"))
        self._check_update_btn.bind("<Leave>", lambda e: self._check_update_btn.configure(fg=self._muted))

    def _bind_sidebar_hover(self):
        pass

    def _on_sidebar_item_enter(self, idx):
        item = self.sidebar_items[idx]
        if item["title_text"] == self._current_section:
            return
        bg = self._sidebar_hover
        item["frame"].configure(bg=bg)
        item["border"].configure(width=0)
        item["icon"].configure(bg=bg)
        item["text_frame"].configure(bg=bg)
        item["title"].configure(bg=bg)
        item["desc"].configure(bg=bg)

    def _on_sidebar_item_leave(self, idx):
        item = self.sidebar_items[idx]
        if item["title_text"] == self._current_section:
            bg = self._sidebar_active
            item["border"].configure(width=3)
        else:
            bg = self._sidebar_bg
            item["border"].configure(width=0)
        item["frame"].configure(bg=bg)
        item["icon"].configure(bg=bg)
        item["text_frame"].configure(bg=bg)
        item["title"].configure(bg=bg)
        item["desc"].configure(bg=bg)

    def _update_sidebar_active_state(self, active_title):
        for idx, item in enumerate(self.sidebar_items):
            if item["title_text"] == active_title:
                bg = self._sidebar_active
                item["border"].configure(width=3)
                self._draw_hash_icon(item["icon"], self._accent)
            else:
                bg = self._sidebar_bg
                item["border"].configure(width=0)
                self._draw_diamond_icon(item["icon"], self._accent)
            item["frame"].configure(bg=bg)
            item["icon"].configure(bg=bg)
            item["text_frame"].configure(bg=bg)
            item["title"].configure(bg=bg)
            item["desc"].configure(bg=bg)

    def _build_topbar(self, parent):
        ttk.Label(parent, text="Target Folder:").grid(row=0, column=0, sticky="w")

        entry_wrapper = tk.Frame(parent, bg="#3e3e42", padx=1, pady=1)
        entry_wrapper.grid(row=0, column=1, sticky="ew", padx=(10, 10))

        self._path_entry = tk.Entry(entry_wrapper, textvariable=self.mod_path, bg="#252526", fg="#f0f0f0", insertbackground="#f0f0f0", relief="flat", highlightthickness=0, readonlybackground="#252526", borderwidth=0, font=("Segoe UI", 9, "bold"))
        self._path_entry.pack(fill="both", expand=True)
        self._path_entry.configure(state="readonly")

        ttk.Button(parent, text="Browse", style="Topbar.TButton", cursor="hand2", command=self._browse_folder).grid(row=0, column=2, sticky="e")
        ttk.Button(parent, text="Refresh", style="Topbar.TButton", cursor="hand2", command=self._refresh_folder).grid(row=0, column=3, sticky="e", padx=(6, 0))

        self.mod_path.trace_add("write", lambda *args: self._on_mod_path_changed())
        self._path_entry.bind("<FocusIn>", self._on_path_focus_in)
        self._path_entry.bind("<FocusOut>", self._on_path_focus_out)
        self.bind("<Button-1>", self._on_window_click)

    def _build_main_area(self, parent):
        container = ttk.Frame(parent)
        container.grid(row=2, column=0, sticky="nsew")
        container.columnconfigure(0, weight=1)
        container.columnconfigure(2, weight=1)
        container.rowconfigure(0, weight=1)

        left = ttk.Frame(container, padding=(12, 12), style="Panel.TFrame")
        left.grid(row=0, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)

        sep = tk.Frame(container, width=6, bg="#1e1e1e")
        sep.grid(row=0, column=1, sticky="ns")

        right = ttk.Frame(container, padding=(12, 12), style="Panel.TFrame")
        right.grid(row=0, column=2, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)

        self.left_container = left
        self.right_container = right
        self._main_sep = sep

        self._build_hash_updater_content(left, right)
        self._build_buffer_stride_content(left, right)
        self._build_jane_doe_remapper_content(left, right)
        self._build_dialyn_remapper_content(left, right)
        self._build_rollback_content(left, right)
        self._build_guides_content(left, right)

    def _build_backup_panel(self, left_parent, right_parent, section, prefix, buttons,
                            fix_rows=None, backup_kinds=("ini", "buf")):
        """
        The one backup panel behind both Hash and Buffer/Stride.

        The two sections differ only in their state and their buttons: `prefix` names both
        halves of that state (`""` reads `ini_checkbox_status` / `ini_backup_folder`,
        `"buffer_"` reads `buffer_ini_checkbox_status` / ...) and is also the kind prefix the
        folder/refresh icons pass to `_browse_backup_folder`. `fix_rows` adds optional
        `(text, Var)` checkboxes above the action buttons, and `backup_kinds` which backup
        boxes exist: Hash edits only `.ini` files, so it asks for an INI backup alone.
        """
        left_widgets = []
        frames = {"left_widgets": left_widgets}
        row = 0

        def add(widget, **options):
            left_widgets.append({"widget": widget, "options": dict({"column": 0}, **options)})

        for kind, name in (("ini", "INI"), ("buf", "BUF")):
            if kind not in backup_kinds:
                continue
            var = getattr(self, prefix + kind + "_checkbox_status")
            folder = getattr(self, prefix + kind + "_backup_folder")
            label = "Path To Decided Folder To Backup {}".format(name)
            toggle = lambda v=var, k=kind: self._on_checkbox_clicked(
                "Create {} Backup Folder".format(k.upper()), v,
                lambda: self._apply_backup_toggle(section, k, v))
            checkbox = tk.Checkbutton(left_parent, text="Create {} Backup Folder".format(name), variable=var, bg="#252526", fg="#ffffff", selectcolor="#252526", activebackground="#2d2d30", activeforeground="#ffffff", highlightthickness=0, takefocus=0, relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", command=toggle)
            self._add_checkbox_hover(checkbox)
            add(checkbox, row=row, sticky="w")
            row += 1

            add(ttk.Label(left_parent, text=label), row=row, sticky="w")
            row += 1

            wrapper = tk.Frame(left_parent, bg="#3e3e42", padx=1, pady=1)
            wrapper.columnconfigure(0, weight=1)
            entry = tk.Entry(wrapper, textvariable=folder, bg="#252526", fg="#f0f0f0", insertbackground="#f0f0f0", relief="flat", highlightthickness=0, readonlybackground="#252526", borderwidth=0, font=("Segoe UI", 9, "bold"))
            entry.grid(row=0, column=0, sticky="ew")
            icon_frame = tk.Frame(wrapper, bg="#252526")
            icon_frame.grid(row=0, column=1, sticky="ns")
            folder_icon = self._create_folder_icon_canvas(icon_frame, lambda k=prefix + kind: self._browse_backup_folder(k), tooltip="Browse {} Backup Folder".format(name))
            folder_icon.pack(side="left", padx=(3, 1))
            refresh_icon = self._create_refresh_icon_canvas(icon_frame, lambda k=prefix + kind: self._refresh_backup_folder(k), tooltip="Refresh {} Backup Folder".format(name))
            refresh_icon.pack(side="left", padx=(1, 3))
            add(wrapper, row=row, sticky="ew", pady=(5, 30) if kind == "ini" else (4, 10))
            row += 1

            frames["{}_entry".format(kind)] = entry
            frames["{}_icons".format(kind)] = {"folder": folder_icon, "refresh": refresh_icon,
                                              "frame": icon_frame}

        for index, (text, var) in enumerate(fix_rows or ()):
            checkbox = tk.Checkbutton(left_parent, text=text, variable=var, bg="#252526", fg="#ffffff", selectcolor="#252526", activebackground="#2d2d30", activeforeground="#ffffff", highlightthickness=0, takefocus=0, relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", command=lambda t=text, v=var: self._on_checkbox_clicked(t, v))
            self._add_checkbox_hover(checkbox)
            add(checkbox, row=row, sticky="w", pady=(14, 0) if index == 0 else (4, 0))
            row += 1

        for index, (text, command) in enumerate(buttons):
            button = ttk.Button(left_parent, text=text, style="Accent.TButton", cursor="hand2",
                                command=command)
            add(button, row=row, sticky="ew", pady=(16, 4) if index == 0 else (4, 4))
            row += 1
            self._action_buttons.append(button)

        clear_btn = ttk.Button(left_parent, text="Clear CLI", style="Accent.TButton", cursor="hand2", command=self._clear_cli_action)
        add(clear_btn, row=row, sticky="ew", pady=(4, 4))
        self._action_buttons.append(clear_btn)

        info = ttk.Frame(right_parent)
        info.columnconfigure(0, weight=1)
        info.rowconfigure(1, weight=1)

        ttk.Label(info, text="CLI Output").grid(row=0, column=0, sticky="w")

        cli_frame = tk.Frame(info, bg="#0c0c0c")
        cli_frame.grid(row=1, column=0, sticky="nsew")
        cli_frame.columnconfigure(0, weight=1)
        cli_frame.columnconfigure(1, minsize=17)   # pre-allocate scrollbar column -> no layout shift
        cli_frame.rowconfigure(0, weight=1)

        cli_output = tk.Text(cli_frame, bg="#0c0c0c", fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat", wrap="word", font=("Consolas", 9), exportselection=True)
        cli_output.grid(row=0, column=0, sticky="nsew")
        cli_output.config(state="disabled")
        cli_output.bind("<<Paste>>", lambda e: "break")

        cli_scroll = ttk.Scrollbar(cli_frame, orient="vertical", command=cli_output.yview)
        cli_scroll.grid(row=0, column=1, sticky="nsew")
        cli_output.configure(yscrollcommand=cli_scroll.set)
        cli_scroll.grid_remove()
        self._setup_jump_scroll(cli_scroll, cli_output)

        frames.update({"right": info, "hash_cli_output": cli_output, "_cli_scroll": cli_scroll})
        self._section_frames[section] = frames

        for kind in backup_kinds:
            self._apply_backup_toggle(section, kind,
                                      getattr(self, prefix + kind + "_checkbox_status"))

    def _build_hash_updater_content(self, left_parent, right_parent):
        self._build_backup_panel(left_parent, right_parent, "Hash Character Mods Updater", "",
                                 [("Update Hashes", self._run_update_hashes)],
                                 backup_kinds=("ini",))

    def _build_buffer_stride_content(self, left_parent, right_parent):
        self._build_backup_panel(
            left_parent, right_parent, "Buffer Stride Updater", "buffer_",
            [("Update Now", self._run_buffer_stride)],
            fix_rows=[("Fix Stride", self.buffer_fix_stride),
                      ("Fix Buffers", self.buffer_fix_buffer)],
        )

    def _build_jane_doe_remapper_content(self, left_parent, right_parent):
        left_widgets = []

        buf_checkbox = tk.Checkbutton(left_parent, text="Create BUF Backup Folder", variable=self.jane_remapper_buf_checkbox_status, bg="#252526", fg="#ffffff", selectcolor="#252526", activebackground="#2d2d30", activeforeground="#ffffff", highlightthickness=0, takefocus=0, relief="flat", bd=0, font=("Segoe UI", 9, "bold"), command=lambda: self._on_checkbox_clicked("Create BUF Backup Folder", self.jane_remapper_buf_checkbox_status, self._on_jane_remapper_buf_toggle))
        self._add_checkbox_hover(buf_checkbox)
        left_widgets.append({"widget": buf_checkbox, "options": {"row": 0, "column": 0, "sticky": "w"}})

        lb2 = ttk.Label(left_parent, text="Path To Decided Folder To Backup BUF")
        left_widgets.append({"widget": lb2, "options": {"row": 1, "column": 0, "sticky": "w"}})

        buf_entry_wrapper = tk.Frame(left_parent, bg="#3e3e42", padx=1, pady=1)
        buf_entry_wrapper.grid(row=2, column=0, sticky="ew", pady=(4, 10))
        buf_entry_wrapper.columnconfigure(0, weight=1)

        buf_entry = tk.Entry(buf_entry_wrapper, textvariable=self.jane_remapper_buf_backup_folder, bg="#252526", fg="#f0f0f0", insertbackground="#f0f0f0", relief="flat", highlightthickness=0, readonlybackground="#252526", borderwidth=0, font=("Segoe UI", 9, "bold"))
        buf_entry.grid(row=0, column=0, sticky="ew")

        buf_icon_frame = tk.Frame(buf_entry_wrapper, bg="#252526")
        buf_icon_frame.grid(row=0, column=1, sticky="ns")

        buf_folder_icon = self._create_folder_icon_canvas(buf_icon_frame, lambda: self._browse_backup_folder("jane_remapper_buf"), tooltip="Browse BUF Backup Folder")
        buf_folder_icon.pack(side="left", padx=(3, 1))

        buf_refresh_icon = self._create_refresh_icon_canvas(buf_icon_frame, lambda: self._refresh_backup_folder("jane_remapper_buf"), tooltip="Refresh BUF Backup Folder")
        buf_refresh_icon.pack(side="left", padx=(1, 3))

        left_widgets.append({"widget": buf_entry_wrapper, "options": {"row": 2, "column": 0, "sticky": "ew", "pady": (4, 10)}})

        btn = ttk.Button(left_parent, text="Remap Now", style="Accent.TButton", cursor="hand2", command=self._run_jane_remapper)
        left_widgets.append({"widget": btn, "options": {"row": 3, "column": 0, "sticky": "ew", "pady": (16, 4)}})
        self._action_buttons.append(btn)

        clear_btn = ttk.Button(left_parent, text="Clear CLI", style="Accent.TButton", cursor="hand2", command=self._clear_cli_action)
        left_widgets.append({"widget": clear_btn, "options": {"row": 4, "column": 0, "sticky": "ew", "pady": (4, 4)}})
        self._action_buttons.append(clear_btn)

        jane_note = self._create_satan1c_note(left_parent)
        left_widgets.append({"widget": jane_note, "options": {"row": 5, "column": 0, "sticky": "ew", "pady": (10, 4)}})

        info = ttk.Frame(right_parent)
        info.columnconfigure(0, weight=1)
        info.rowconfigure(1, weight=1)

        ttk.Label(info, text="CLI Output").grid(row=0, column=0, sticky="w")

        cli_frame = tk.Frame(info, bg="#0c0c0c")
        cli_frame.grid(row=1, column=0, sticky="nsew")
        cli_frame.columnconfigure(0, weight=1)
        cli_frame.columnconfigure(1, minsize=17)
        cli_frame.rowconfigure(0, weight=1)

        cli_output = tk.Text(cli_frame, bg="#0c0c0c", fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat", wrap="word", font=("Consolas", 9), exportselection=True)
        cli_output.grid(row=0, column=0, sticky="nsew")
        cli_output.config(state="disabled")
        cli_output.bind("<<Paste>>", lambda e: "break")

        cli_scroll = ttk.Scrollbar(cli_frame, orient="vertical", command=cli_output.yview)
        cli_scroll.grid(row=0, column=1, sticky="nsew")
        cli_output.configure(yscrollcommand=cli_scroll.set)
        cli_scroll.grid_remove()
        self._setup_jump_scroll(cli_scroll, cli_output)

        self._section_frames["Jane Doe Remapper"] = {
            "left_widgets": left_widgets,
            "right": info,
            "buf_entry": buf_entry,
            "buf_icons": {"folder": buf_folder_icon, "refresh": buf_refresh_icon, "frame": buf_icon_frame},
            "hash_cli_output": cli_output,
            "_cli_scroll": cli_scroll,
        }

        self._on_jane_remapper_buf_toggle()

    def _build_dialyn_remapper_content(self, left_parent, right_parent):
        left_widgets = []

        buf_checkbox = tk.Checkbutton(left_parent, text="Create BUF Backup Folder", variable=self.dialyn_remapper_buf_checkbox_status, bg="#252526", fg="#ffffff", selectcolor="#252526", activebackground="#2d2d30", activeforeground="#ffffff", highlightthickness=0, takefocus=0, relief="flat", bd=0, font=("Segoe UI", 9, "bold"), cursor="hand2", command=lambda: self._on_checkbox_clicked("Create BUF Backup Folder", self.dialyn_remapper_buf_checkbox_status, self._on_dialyn_remapper_buf_toggle))
        self._add_checkbox_hover(buf_checkbox)
        left_widgets.append({"widget": buf_checkbox, "options": {"row": 0, "column": 0, "sticky": "w"}})

        lb2 = ttk.Label(left_parent, text="Path To Decided Folder To Backup BUF")
        left_widgets.append({"widget": lb2, "options": {"row": 1, "column": 0, "sticky": "w"}})

        buf_entry_wrapper = tk.Frame(left_parent, bg="#3e3e42", padx=1, pady=1)
        buf_entry_wrapper.grid(row=2, column=0, sticky="ew", pady=(4, 10))
        buf_entry_wrapper.columnconfigure(0, weight=1)

        buf_entry = tk.Entry(buf_entry_wrapper, textvariable=self.dialyn_remapper_buf_backup_folder, bg="#252526", fg="#f0f0f0", insertbackground="#f0f0f0", relief="flat", highlightthickness=0, readonlybackground="#252526", borderwidth=0, font=("Segoe UI", 9, "bold"))
        buf_entry.grid(row=0, column=0, sticky="ew")

        buf_icon_frame = tk.Frame(buf_entry_wrapper, bg="#252526")
        buf_icon_frame.grid(row=0, column=1, sticky="ns")

        buf_folder_icon = self._create_folder_icon_canvas(buf_icon_frame, lambda: self._browse_backup_folder("dialyn_remapper_buf"), tooltip="Browse BUF Backup Folder")
        buf_folder_icon.pack(side="left", padx=(3, 1))

        buf_refresh_icon = self._create_refresh_icon_canvas(buf_icon_frame, lambda: self._refresh_backup_folder("dialyn_remapper_buf"), tooltip="Refresh BUF Backup Folder")
        buf_refresh_icon.pack(side="left", padx=(1, 3))

        left_widgets.append({"widget": buf_entry_wrapper, "options": {"row": 2, "column": 0, "sticky": "ew", "pady": (4, 10)}})

        btn = ttk.Button(left_parent, text="Remap Now", style="Accent.TButton", cursor="hand2", command=self._run_dialyn_remapper)
        left_widgets.append({"widget": btn, "options": {"row": 3, "column": 0, "sticky": "ew", "pady": (16, 4)}})
        self._action_buttons.append(btn)

        clear_btn = ttk.Button(left_parent, text="Clear CLI", style="Accent.TButton", cursor="hand2", command=self._clear_cli_action)
        left_widgets.append({"widget": clear_btn, "options": {"row": 4, "column": 0, "sticky": "ew", "pady": (4, 4)}})
        self._action_buttons.append(clear_btn)

        dialyn_note = self._create_satan1c_note(left_parent)
        left_widgets.append({"widget": dialyn_note, "options": {"row": 5, "column": 0, "sticky": "ew", "pady": (10, 4)}})

        info = ttk.Frame(right_parent)
        info.columnconfigure(0, weight=1)
        info.rowconfigure(1, weight=1)

        ttk.Label(info, text="CLI Output").grid(row=0, column=0, sticky="w")

        cli_frame = tk.Frame(info, bg="#0c0c0c")
        cli_frame.grid(row=1, column=0, sticky="nsew")
        cli_frame.columnconfigure(0, weight=1)
        cli_frame.columnconfigure(1, minsize=17)
        cli_frame.rowconfigure(0, weight=1)

        cli_output = tk.Text(cli_frame, bg="#0c0c0c", fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat", wrap="word", font=("Consolas", 9), exportselection=True)
        cli_output.grid(row=0, column=0, sticky="nsew")
        cli_output.config(state="disabled")
        cli_output.bind("<<Paste>>", lambda e: "break")

        cli_scroll = ttk.Scrollbar(cli_frame, orient="vertical", command=cli_output.yview)
        cli_scroll.grid(row=0, column=1, sticky="nsew")
        cli_output.configure(yscrollcommand=cli_scroll.set)
        cli_scroll.grid_remove()
        self._setup_jump_scroll(cli_scroll, cli_output)

        self._section_frames["Dialyn Remapper"] = {
            "left_widgets": left_widgets,
            "right": info,
            "buf_entry": buf_entry,
            "buf_icons": {"folder": buf_folder_icon, "refresh": buf_refresh_icon, "frame": buf_icon_frame},
            "hash_cli_output": cli_output,
            "_cli_scroll": cli_scroll,
        }

        self._on_dialyn_remapper_buf_toggle()

    def _build_rollback_content(self, left_parent, right_parent):
        """
        Rolling Back section — same three-panel structure as other sections
        (custom topbar + left container + right container), just with different content:
          Topbar  → SECTION tab bar (Hash / Jane Doe / Dialyn)
          Left    → INI Backup History listbox  +  BUF Backup History listbox
          Right   → Restore All / Delete All buttons  +  scrollable file-detail list
        """

        def _autoscroll(sb):
            """Returns a yscrollcommand that shows the scrollbar only when content overflows."""
            def _cb(first, last):
                if float(first) <= 0.0 and float(last) >= 1.0:
                    sb.grid_remove()
                else:
                    sb.grid()
                sb.set(first, last)
            return _cb

        # ── Custom topbar (swaps with _main_topbar) ────────────────────────
        # Placed as sibling of _main_topbar in the same parent frame.
        topbar_parent = self._main_topbar.master
        rb_topbar = tk.Frame(topbar_parent, bg="#2d2d30")
        rb_topbar.grid(row=0, column=0, sticky="nsew")
        rb_topbar.grid_remove()          # hidden until Rolling Back is active

        tk.Label(
            rb_topbar, text="SECTION",
            bg="#2d2d30", fg="#888888",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(14, 16), pady=0)

        self._rb_active_tab = "Hash Character Mods Updater"
        self._rb_tab_btns   = {}
        for sec in ["Hash Character Mods Updater", "Buffer Stride Updater",
                    "Jane Doe Remapper", "Dialyn Remapper"]:
            btn = tk.Button(
                rb_topbar, text=self._section_label(sec),
                bg="#3c3c3c", fg="#cccccc",
                activebackground=self._accent, activeforeground="#ffffff",
                relief="flat", bd=0,
                font=("Segoe UI", 9, "bold"),
                padx=14, pady=5,
                cursor="hand2",
                command=lambda s=sec: self._rb_activate_tab(s),
            )
            btn.pack(side="left", padx=(0, 4))
            btn.bind("<Enter>", lambda e, b=btn, s=sec: b.configure(
                bg=self._accent if self._rb_active_tab == s else "#4a4a4a"
            ))
            btn.bind("<Leave>", lambda e, b=btn, s=sec: b.configure(
                bg=self._accent if self._rb_active_tab == s else "#3c3c3c"
            ))
            self._rb_tab_btns[sec] = btn

        self._rb_topbar = rb_topbar

        # ── Left panel — single wrapper that fills left_container ──────────
        # (left_container.rowconfigure(0, weight=1) is set in _show_section
        #  when Rolling Back becomes active, and cleared when leaving.)
        left_widgets = []

        rb_left = tk.Frame(left_parent, bg="#252526")
        left_widgets.append({"widget": rb_left,
                              "options": {"row": 0, "column": 0, "sticky": "nsew"}})

        rb_left.columnconfigure(0, weight=1)
        rb_left.rowconfigure(1, weight=1)   # INI listbox expands
        rb_left.rowconfigure(3, weight=1)   # BUF listbox expands

        # INI BACKUP HISTORY — scrollable session card list
        ini_section_label = tk.Label(
            rb_left, text="INI BACKUP HISTORY",
            bg="#252526", fg="#888888",
            font=("Segoe UI", 8, "bold"), anchor="w",
        )
        ini_section_label.grid(row=0, column=0, sticky="w", pady=(0, 4))

        ini_wrap = tk.Frame(rb_left, bg="#1c1c1c",
                            highlightbackground="#3c3c3c", highlightthickness=1)
        ini_wrap.grid(row=1, column=0, sticky="nsew")
        ini_wrap.columnconfigure(0, weight=1)
        ini_wrap.rowconfigure(0, weight=1)

        ini_canvas = tk.Canvas(ini_wrap, bg="#1c1c1c", highlightthickness=0)
        ini_canvas.grid(row=0, column=0, sticky="nsew")

        ini_inner = tk.Frame(ini_canvas, bg="#1c1c1c")
        ini_cwin  = ini_canvas.create_window((0, 0), window=ini_inner, anchor="nw")

        def _ini_inner_cfg(e, _c=ini_canvas, _w=ini_cwin):
            _c.configure(scrollregion=_c.bbox("all"))
        def _ini_canvas_cfg(e, _c=ini_canvas, _w=ini_cwin):
            _c.itemconfig(_w, width=e.width)

        ini_inner.bind("<Configure>", _ini_inner_cfg)
        ini_canvas.bind("<Configure>", _ini_canvas_cfg)
        self._setup_canvas_mousewheel(ini_wrap, ini_canvas)

        ini_ph = tk.Label(
            ini_canvas, text="No backups found (.INI)",
            bg="#1c1c1c", fg="#555555",
            font=("Segoe UI", 9, "italic"),
        )
        ini_ph.place(relx=0.5, rely=0.5, anchor="center")

        # BUF BACKUP HISTORY — scrollable session card list
        buf_section_label = tk.Label(
            rb_left, text="BUF BACKUP HISTORY",
            bg="#252526", fg="#888888",
            font=("Segoe UI", 8, "bold"), anchor="w",
        )
        buf_section_label.grid(row=2, column=0, sticky="w", pady=(12, 4))

        buf_wrap = tk.Frame(rb_left, bg="#1c1c1c",
                            highlightbackground="#3c3c3c", highlightthickness=1)
        buf_wrap.grid(row=3, column=0, sticky="nsew")
        buf_wrap.columnconfigure(0, weight=1)
        buf_wrap.rowconfigure(0, weight=1)

        buf_canvas = tk.Canvas(buf_wrap, bg="#1c1c1c", highlightthickness=0)
        buf_canvas.grid(row=0, column=0, sticky="nsew")

        buf_inner = tk.Frame(buf_canvas, bg="#1c1c1c")
        buf_cwin  = buf_canvas.create_window((0, 0), window=buf_inner, anchor="nw")

        def _buf_inner_cfg(e, _c=buf_canvas, _w=buf_cwin):
            _c.configure(scrollregion=_c.bbox("all"))
        def _buf_canvas_cfg(e, _c=buf_canvas, _w=buf_cwin):
            _c.itemconfig(_w, width=e.width)

        buf_inner.bind("<Configure>", _buf_inner_cfg)
        buf_canvas.bind("<Configure>", _buf_canvas_cfg)
        self._setup_canvas_mousewheel(buf_wrap, buf_canvas)

        buf_ph = tk.Label(
            buf_canvas, text="No backups found (.BUF)",
            bg="#1c1c1c", fg="#555555",
            font=("Segoe UI", 9, "italic"),
        )
        buf_ph.place(relx=0.5, rely=0.5, anchor="center")

        # ── Right panel — file-detail area ─────────────────────────────────
        right_frame = ttk.Frame(right_parent)
        right_frame.columnconfigure(0, weight=1)
        right_frame.rowconfigure(1, weight=1)

        # Restore All / Delete All
        btn_row = tk.Frame(right_frame, bg="#252526")
        btn_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        btn_row.columnconfigure(0, weight=1)
        btn_row.columnconfigure(1, weight=1)

        restore_all_btn = tk.Button(
            btn_row, text="Restore All",
            bg=self._accent, fg="#ffffff",
            activebackground="#d47a25", activeforeground="#ffffff",
            disabledforeground="#888888",
            relief="flat", bd=0,
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            padx=12, pady=6, cursor="hand2",
            state="disabled",
            command=self._rb_restore_all,
        )
        restore_all_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        restore_all_btn.bind("<Enter>", lambda e: restore_all_btn.configure(
            bg="#F79C4E") if restore_all_btn.cget("state") == "normal" else None)
        restore_all_btn.bind("<Leave>", lambda e: restore_all_btn.configure(
            bg=self._accent) if restore_all_btn.cget("state") == "normal" else None)

        delete_all_btn = tk.Button(
            btn_row, text="Delete All",
            bg="#5a2020", fg="#ffaaaa",
            activebackground="#7a3030", activeforeground="#ffffff",
            disabledforeground="#888888",
            relief="flat", bd=0,
            highlightthickness=0,
            font=("Segoe UI", 9, "bold"),
            padx=12, pady=6, cursor="hand2",
            state="disabled",
            command=self._rb_delete_all,
        )
        delete_all_btn.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        delete_all_btn.bind("<Enter>", lambda e: delete_all_btn.configure(
            bg="#7a3030") if delete_all_btn.cget("state") == "normal" else None)
        delete_all_btn.bind("<Leave>", lambda e: delete_all_btn.configure(
            bg="#5a2020") if delete_all_btn.cget("state") == "normal" else None)

        # Scrollable file list
        file_wrap = tk.Frame(right_frame, bg="#1c1c1c",
                             highlightbackground="#3c3c3c", highlightthickness=1)
        file_wrap.grid(row=1, column=0, sticky="nsew")
        file_wrap.columnconfigure(0, weight=1)
        file_wrap.rowconfigure(0, weight=1)

        file_canvas = tk.Canvas(file_wrap, bg="#1c1c1c", highlightthickness=0)
        file_canvas.grid(row=0, column=0, sticky="nsew")

        file_inner = tk.Frame(file_canvas, bg="#1c1c1c")
        file_cwin  = file_canvas.create_window((0, 0), window=file_inner, anchor="nw")

        def _on_inner_cfg(event, _c=file_canvas, _w=file_cwin):
            _c.configure(scrollregion=_c.bbox("all"))

        def _on_canvas_cfg(event, _c=file_canvas, _w=file_cwin):
            _c.itemconfig(_w, width=event.width)

        file_inner.bind("<Configure>", _on_inner_cfg)
        file_canvas.bind("<Configure>", _on_canvas_cfg)
        self._setup_canvas_mousewheel(file_wrap, file_canvas)

        # Centered placeholder — visible by default, hidden when files are shown
        file_ph = tk.Label(
            file_canvas, text="No files detected",
            bg="#1c1c1c", fg="#555555",
            font=("Segoe UI", 9, "italic"),
        )
        file_ph.place(relx=0.5, rely=0.5, anchor="center")

        # ── Store references ────────────────────────────────────────────────
        self._rb_ini_canvas       = ini_canvas
        self._rb_ini_inner        = ini_inner
        self._rb_buf_canvas       = buf_canvas
        self._rb_buf_inner        = buf_inner
        self._rb_file_inner       = file_inner
        self._rb_file_canvas      = file_canvas
        self._rb_file_cwin        = file_cwin
        self._rb_restore_all_btn  = restore_all_btn
        self._rb_delete_all_btn   = delete_all_btn
        # For show/hide INI section when tab changes
        self._rb_left_frame       = rb_left
        self._rb_ini_sec_lbl      = ini_section_label
        self._rb_ini_lb_wrap      = ini_wrap
        self._rb_buf_sec_lbl      = buf_section_label
        self._rb_buf_lb_wrap      = buf_wrap
        # Centered empty-state placeholders
        self._rb_ini_placeholder  = ini_ph
        self._rb_buf_placeholder  = buf_ph
        self._rb_file_placeholder = file_ph

        self._rb_activate_tab("Hash Character Mods Updater")

        self._section_frames["Rolling Back"] = {
            "left_widgets": left_widgets,
            "right": right_frame,
        }

    # ── Rolling Back helper methods ────────────────────────────────────────

    def _rb_activate_tab(self, section):
        """Switch active tab, refresh history, and log the action."""
        self._rb_active_tab = section
        for s, b in self._rb_tab_btns.items():
            b.configure(
                bg=self._accent if s == section else "#3c3c3c",
                fg="#ffffff"     if s == section else "#cccccc",
            )

        # Guard: _log may not be available during __init__ layout phase
        try:
            self._log(f"Rolling Back tab: {self._section_label(section)}")
        except Exception:
            pass

        # Hash: INI only. Buffer/Stride: INI + BUF. Jane/Dialyn: BUF only.
        show_ini = section in ("Hash Character Mods Updater", "Buffer Stride Updater")
        show_buf = section != "Hash Character Mods Updater"
        if show_ini:
            self._rb_ini_sec_lbl.grid()
            self._rb_ini_lb_wrap.grid()
            self._rb_left_frame.rowconfigure(1, weight=1)
        else:
            self._rb_ini_sec_lbl.grid_remove()
            self._rb_ini_lb_wrap.grid_remove()
            self._rb_left_frame.rowconfigure(1, weight=0)
        if show_buf:
            self._rb_buf_sec_lbl.grid(pady=(12, 4) if show_ini else (0, 4))
            self._rb_buf_lb_wrap.grid()
            self._rb_left_frame.rowconfigure(3, weight=1)
        else:
            self._rb_buf_sec_lbl.grid_remove()
            self._rb_buf_lb_wrap.grid_remove()
            self._rb_left_frame.rowconfigure(3, weight=0)

        self._rb_refresh_history()

    def _rb_refresh_history(self):
        """Reload session cards from rollback module for the active section."""
        self._rb_active_border  = None
        self._rb_active_session = None
        self._rb_session_dir    = None
        self._rb_clear_files()

        section = self._rb_active_tab

        # INI cards: Hash and Buffer/Stride.
        if section in ("Hash Character Mods Updater", "Buffer Stride Updater"):
            self._rb_populate_cards(
                self._rb_ini_inner, self._rb_ini_canvas,
                self._rb_ini_placeholder, section, "ini"
            )
        else:
            self._rb_clear_cards(
                self._rb_ini_inner, self._rb_ini_canvas, self._rb_ini_placeholder
            )

        # BUF cards: every section except Hash (legacy Hash BUF history stays hidden).
        if section != "Hash Character Mods Updater":
            self._rb_populate_cards(
                self._rb_buf_inner, self._rb_buf_canvas,
                self._rb_buf_placeholder, section, "buf"
            )
        else:
            self._rb_clear_cards(
                self._rb_buf_inner, self._rb_buf_canvas, self._rb_buf_placeholder
            )

    def _rb_clear_cards(self, cards_inner, cards_canvas, placeholder):
        """Remove every session card and show the empty-state placeholder."""
        for w in cards_inner.winfo_children():
            w.destroy()
        placeholder.place(relx=0.5, rely=0.5, anchor="center")
        cards_canvas.configure(scrollregion=cards_canvas.bbox("all") or (0, 0, 0, 0))

    def _rb_populate_cards(self, cards_inner, cards_canvas, placeholder, section, file_type):
        """Clear and rebuild session cards for one history list."""
        self._rb_clear_cards(cards_inner, cards_canvas, placeholder)

        if not self._rollback:
            return

        sessions = self._rollback.list_sessions(section, file_type)

        if not sessions:
            return

        placeholder.place_forget()

        for session in sessions:
            self._rb_create_session_card(cards_inner, session)

        cards_inner.update_idletasks()
        cards_canvas.configure(scrollregion=cards_canvas.bbox("all"))

    def _setup_canvas_mousewheel(self, outer_frame, canvas):
        """
        Enable mousewheel scrolling only when content height exceeds the
        visible canvas height. Activates on <Enter>, deactivates on <Leave>
        (with a bounds check so moving between child widgets doesn't interrupt).
        """
        def _is_scrollable():
            """Returns True only when there is actually content to scroll."""
            try:
                canvas.update_idletasks()
                bbox = canvas.bbox("all")
                if not bbox:
                    return False
                return bbox[3] > canvas.winfo_height()
            except Exception:
                return False

        def _scroll(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        def _enter(e=None):
            if _is_scrollable():
                self.bind_all("<MouseWheel>", _scroll)

        def _leave(e=None):
            try:
                x, y = e.x_root, e.y_root
                fx  = outer_frame.winfo_rootx()
                fy  = outer_frame.winfo_rooty()
                fw  = outer_frame.winfo_width()
                fh  = outer_frame.winfo_height()
                if fx <= x <= fx + fw and fy <= y <= fy + fh:
                    return   # pointer still inside — keep scroll active
            except Exception:
                pass
            self.unbind_all("<MouseWheel>")

        outer_frame.bind("<Enter>", _enter, add="+")
        outer_frame.bind("<Leave>", _leave, add="+")
        canvas.bind("<Enter>", _enter, add="+")
        canvas.bind("<Leave>", _leave, add="+")

    def _rb_session_label(self, session):
        """Datetime label, plus " #N" when begin_session() appended a suffix.

        Two runs started in the same second would otherwise show identical cards.
        """
        session = session or {}
        label   = session.get("datetime") or ""
        tail    = str(session.get("session_id") or "").rsplit("_", 1)
        if len(tail) == 2 and tail[1].isdigit():
            return f"{label} (#{tail[1]})" if label else f"(#{tail[1]})"
        return label

    def _rb_create_session_card(self, parent, session):
        """Build one session card widget and append it to parent."""
        _CARD_BG   = "#242428"
        _TEXT_FG   = "#d0d0d0"
        _MUTED_FG  = "#777777"
        _BORDER_IN = _CARD_BG       # inactive border — invisible (matches card bg)
        _BORDER_AC = self._accent   # active border — orange

        card = tk.Frame(parent, bg=_CARD_BG)
        card.pack(fill="x", padx=3, pady=(0, 3))
        card.columnconfigure(1, weight=1)

        # Left-edge border indicator — coloured when this session is active
        border = tk.Frame(card, width=3, bg=_BORDER_IN)
        border.grid(row=0, column=0, sticky="ns")

        # Text block
        text_frame = tk.Frame(card, bg=_CARD_BG, padx=8, pady=6)
        text_frame.grid(row=0, column=1, sticky="ew")

        tk.Label(
            text_frame, text="Session Mods Sync",
            bg=_CARD_BG, fg=_TEXT_FG,
            font=("Segoe UI", 9, "bold"), anchor="w",
        ).pack(fill="x")

        tk.Label(
            text_frame, text=self._rb_session_label(session),
            bg=_CARD_BG, fg=_MUTED_FG,
            font=("Segoe UI", 8), anchor="w",
        ).pack(fill="x")

        # Sync button — hover on button only, no card-level hover
        sync_btn = tk.Button(
            card, text="Sync",
            bg="#3c3c3c", fg="#cccccc",
            activebackground="#4a4a4a", activeforeground="#ffffff",
            relief="flat", bd=0,
            highlightthickness=0,       # removes white Windows border artifact
            highlightbackground=_CARD_BG,
            font=("Segoe UI", 9), padx=10, pady=5,
            cursor="hand2",
            command=lambda s=session, b=border: self._rb_sync_session(s, b),
        )
        sync_btn.grid(row=0, column=2, padx=(0, 8), pady=0)

        # Hover: button only
        sync_btn.bind("<Enter>", lambda e: sync_btn.configure(bg="#4a4a4a"))
        sync_btn.bind("<Leave>", lambda e: sync_btn.configure(bg="#3c3c3c"))

    def _rb_sync_session(self, session, border_frame):
        """Called when user clicks Sync on a session card."""
        # Deactivate previous card border
        if self._rb_active_border:
            try:
                self._rb_active_border.configure(bg="#242428")
            except Exception:
                pass

        # Activate new card
        border_frame.configure(bg=self._accent)
        self._rb_active_border  = border_frame
        self._rb_active_session = session
        self._rb_session_dir    = session["session_dir"]

        file_count = session.get("file_count", 0)
        self._log(
            f"Rolling Back sync: {self._rb_session_label(session)} ({file_count} file(s))"
        )

        if not self._rollback:
            self._rb_show_placeholder()
            return

        files = self._rollback.load_session_files(self._rb_session_dir)
        self._rb_display_session_files(files)

    def _rb_show_placeholder(self):
        """Show the 'No files detected' placeholder in the right panel."""
        for w in self._rb_file_inner.winfo_children():
            w.destroy()
        self._rb_file_placeholder.place(relx=0.5, rely=0.5, anchor="center")

    def _rb_clear_files(self):
        """Reset right panel to empty/disabled state."""
        self._rb_session_dir = None
        self._rb_restore_all_btn.configure(state="disabled", bg="#5a3820", fg="#888888")
        self._rb_delete_all_btn.configure(state="disabled",  bg="#3a1a1a", fg="#888888")
        self._rb_show_placeholder()

    def _rb_display_session_files(self, files):
        """Populate the right panel with file rows from the given file entry list."""
        for w in self._rb_file_inner.winfo_children():
            w.destroy()
        self._rb_file_placeholder.place_forget()

        if not files:
            self._rb_show_placeholder()
            self._rb_restore_all_btn.configure(state="disabled", bg="#5a3820", fg="#888888")
            self._rb_delete_all_btn.configure(state="disabled",  bg="#3a1a1a", fg="#888888")
            return

        self._rb_restore_all_btn.configure(state="normal", bg=self._accent, fg="#ffffff")
        self._rb_delete_all_btn.configure(state="normal",  bg="#5a2020",    fg="#ffaaaa")

        for i, entry in enumerate(files):
            backup_name = entry.get("backup_name", "")
            original_path = entry.get("original_path", "")
            
            # --- NEW DIRECTORY LOGIC (Includes 'Mods' folder & removes spaces around slashes) ---
            display_text = backup_name
            if original_path:
                p = Path(original_path)
                parts = p.parts
                if 'Mods' in parts:
                    idx = parts.index('Mods')
                    # Extract from 'Mods' up to the folder immediately containing the file
                    rel_parts = parts[idx:-1] 
                    if rel_parts:
                        display_text = f"{'/'.join(rel_parts)}/{backup_name}"
                    else:
                        display_text = f"{p.parent.name}/{backup_name}"
                else:
                    if len(parts) >= 3:
                        display_text = f"{'/'.join(parts[-3:-1])}/{backup_name}"
                    elif len(parts) == 2:
                        display_text = f"{parts[-2]}/{backup_name}"

            row_bg = "#222222" if i % 2 == 0 else "#1c1c1c"

            # Row frame uses pack to stack vertically
            row = tk.Frame(self._rb_file_inner, bg=row_bg)
            row.pack(fill="x")
            
            # --- CUT-OFF BUTTON FIX: Using Grid for row contents ---
            row.columnconfigure(0, weight=1) # Column 0 (Text) takes all remaining space
            row.columnconfigure(1, weight=0) # Column 1 (Restore Button) fixed size
            row.columnconfigure(2, weight=0) # Column 2 (Delete Button) fixed size

            # Text label
            name_lbl = tk.Label(
                row, text=display_text,
                bg=row_bg, fg="#e0e0e0",
                font=("Consolas", 9), anchor="w", justify="left"
            )
            name_lbl.grid(row=0, column=0, sticky="nsew", padx=(10, 4), pady=5)

            # Dynamic wraplength based purely on its column's available width
            def _wrap(event, lbl=name_lbl):
                avail = event.width - 4
                if avail > 0:
                    lbl.config(wraplength=avail)
            name_lbl.bind("<Configure>", _wrap)

            # Restore Button (Column 1)
            res_btn = tk.Button(
                row, text="Restore",
                bg="#1a3a1a", fg="#aaffaa",
                activebackground="#2a5a2a", activeforeground="#ffffff",
                relief="flat", bd=0, highlightthickness=0,
                font=("Segoe UI", 8), padx=8, pady=3, cursor="hand2",
                command=lambda e=entry: self._rb_restore_file(e),
            )
            res_btn.grid(row=0, column=1, sticky="e", padx=(4, 0), pady=4)
            res_btn.bind("<Enter>", lambda e, b=res_btn: b.configure(bg="#2a5a2a"))
            res_btn.bind("<Leave>", lambda e, b=res_btn: b.configure(bg="#1a3a1a"))

            # Delete Button (Column 2)
            del_btn = tk.Button(
                row, text="Delete",
                bg="#5a2020", fg="#ffaaaa",
                activebackground="#7a3030", activeforeground="#ffffff",
                relief="flat", bd=0, highlightthickness=0,
                font=("Segoe UI", 8), padx=8, pady=3, cursor="hand2",
                command=lambda e=entry: self._rb_delete_file(e),
            )
            del_btn.grid(row=0, column=2, sticky="e", padx=(4, 8), pady=4)
            del_btn.bind("<Enter>", lambda e, b=del_btn: b.configure(bg="#7a3030"))
            del_btn.bind("<Leave>", lambda e, b=del_btn: b.configure(bg="#5a2020"))

        self._rb_file_inner.update_idletasks()
        self._rb_file_canvas.configure(scrollregion=self._rb_file_canvas.bbox("all"))

    def _rb_restore_file(self, file_entry):
        """Restore a single backup file to its original location."""
        if not self._rollback or not self._rb_session_dir:
            return
        backup_name = file_entry.get("backup_name", "")
        self._log(f"Rolling Back restore: {backup_name}")

        success, msg = self._rollback.restore_file(self._rb_session_dir, file_entry)
        self._log(f"{'Restored' if success else 'Failed'}: {msg}")

        if self._rb_session_dir and self._rb_session_dir.exists():
            files = self._rollback.load_session_files(self._rb_session_dir)
            self._rb_display_session_files(files)
            if self._rb_active_session:
                self._rb_active_session["file_count"] = len(files)
        else:
            # Session fully consumed — refresh left panel
            self._rb_refresh_history()

    def _rb_delete_file(self, file_entry):
        """Permanently delete a single backup file."""
        if not self._rollback or not self._rb_session_dir:
            return
        backup_name = file_entry.get("backup_name", "")
        self._log(f"Rolling Back delete: {backup_name}")

        success, msg = self._rollback.delete_file(self._rb_session_dir, file_entry)
        self._log(f"{'Deleted' if success else 'Failed'}: {msg}")

        if self._rb_session_dir and self._rb_session_dir.exists():
            files = self._rollback.load_session_files(self._rb_session_dir)
            self._rb_display_session_files(files)
            if self._rb_active_session:
                self._rb_active_session["file_count"] = len(files)
        else:
            self._rb_refresh_history()

    def _rb_restore_all(self):
        """Restore every file in the active session."""
        if not self._rollback or not self._rb_session_dir:
            return
        session = self._rb_active_session or {}
        dt = self._rb_session_label(session) or str(self._rb_session_dir.name)
        self._log(f"Rolling Back restore all: {dt}")

        ok, fail, msgs = self._rollback.restore_all(self._rb_session_dir)
        self._log(f"Restore All finished: {ok} restored, {fail} failed")

        self._rb_active_border  = None
        self._rb_active_session = None
        self._rb_session_dir    = None
        self._rb_refresh_history()

    def _rb_delete_all(self):
        """Permanently delete every file in the active session."""
        if not self._rollback or not self._rb_session_dir:
            return
        session = self._rb_active_session or {}
        dt = self._rb_session_label(session) or str(self._rb_session_dir.name)
        self._log(f"Rolling Back delete all: {dt}")

        ok, fail, msgs = self._rollback.delete_all(self._rb_session_dir)
        self._log(f"Delete All finished: {ok} deleted, {fail} failed")

        self._rb_active_border  = None
        self._rb_active_session = None
        self._rb_session_dir    = None
        self._rb_refresh_history()

    def _build_guides_content(self, left_parent, right_parent):
        """
        Builds only a lightweight placeholder frame for the Guides tab.
        The actual heavy work (importing tkinterweb/markdown, reading GUIDES.md)
        is deferred to _lazy_load_guides(), which runs the first time the user
        clicks the Guides sidebar item.  This keeps app startup instant.
        """
        info = ttk.Frame(right_parent)
        info.columnconfigure(0, weight=1)
        info.rowconfigure(0, weight=1)

        # Spinner / loading label shown until real content is ready
        self._guides_placeholder = tk.Label(
            info,
            text="Loading Guides...",
            bg="#0d1117", fg="#8b949e",
            font=("Segoe UI", 11),
            anchor="center",
        )
        self._guides_placeholder.grid(row=0, column=0, sticky="nsew")
        # Keep a reference to the container so _lazy_load_guides can populate it
        self._guides_info_frame = info

        self._section_frames["Guides"] = {
            "left_widgets": [],
            "right": info,
        }

    def _lazy_load_guides(self):
        """
        Called the first time the user switches to the Guides tab.
        Runs the real tkinterweb / markdown loading on a background thread
        so the UI stays responsive, then populates the frame on the main thread.
        """
        if self._guides_loaded:
            return
        self._guides_loaded = True  # set immediately to prevent duplicate calls
        threading.Thread(target=self._guides_load_worker, daemon=True).start()

    def _guides_load_worker(self):
        """Background thread: imports heavy libs and renders GUIDES.md to HTML."""
        import re
        guides_path = _BASE_DIR / "Assets" / "Guide" / "GUIDES.md"
        result = {}   # will carry either 'html' or 'fallback_text' + 'missing'

        try:
            from tkinterweb import HtmlFrame
            import markdown

            if guides_path.exists():
                with open(guides_path, "r", encoding="utf-8") as f:
                    raw = f.read()

                # Pre-process: GitHub-style callouts > [!TYPE] → styled HTML div
                callout_cfg = {
                    "NOTE":     ("#1f6feb", "#388bfd", "&#x2139; NOTE"),
                    "TIP":      ("#1a7f37", "#3fb950", "&#9889; TIP"),
                    "WARNING":  ("#9e6a03", "#d29922", "&#x26A0; WARNING"),
                    "CAUTION":  ("#b62324", "#f85149", "&#x26D4; CAUTION"),
                    "IMPORTANT":("#6639ba", "#ab7df8", "&#x1F4CC; IMPORTANT"),
                }

                def replace_callout(m):
                    ctype     = m.group(1).upper()
                    body      = m.group(2)
                    body      = re.sub(r"^> ?", "", body, flags=re.MULTILINE).strip()
                    cfg       = callout_cfg.get(ctype, ("#555555", "#aaaaaa", f"&#x26D4; {ctype}"))
                    body_html = markdown.markdown(body, extensions=["fenced_code"])
                    return (
                        f'<div style="'
                        f'border-left:4px solid {cfg[0]};'
                        f'background:#161b22;'
                        f'padding:10px 16px;'
                        f'margin:14px 0;'
                        f'border-radius:0 6px 6px 0;">'
                        f'<p style="margin:0 0 6px 0;font-weight:bold;color:{cfg[1]}">{cfg[2]}</p>'
                        f'{body_html}'
                        f'</div>'
                    )

                raw = re.sub(
                    r"> \[!(NOTE|TIP|WARNING|CAUTION|IMPORTANT)\]\n((?:>.*\n?)*)",
                    replace_callout,
                    raw
                )

                # Pre-process: replace fenced code blocks with styled <div>
                def replace_fenced_code(m):
                    code = m.group(1)
                    code = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    return (
                        '<div style="background:#161b22;border:1px solid #30363d;'
                        'border-radius:6px;padding:12px 16px;margin:12px 0;'
                        'font-family:Consolas,Courier New,monospace;font-size:13px;'
                        'color:#e6edf3;line-height:1.5;white-space:pre-wrap;'
                        'word-wrap:break-word">'
                        f'{code}'
                        '</div>'
                    )
                raw = re.sub(r'```(?:\w*)\n(.*?)```', replace_fenced_code, raw, flags=re.DOTALL)

                html_body = markdown.markdown(
                    raw,
                    extensions=["tables", "fenced_code", "nl2br"]
                )

                github_css = """
                    * { box-sizing: border-box; }
                    body {
                        font-family: -apple-system, "Segoe UI", Helvetica, Arial, sans-serif;
                        font-size: 14px;
                        line-height: 1.7;
                        color: #e6edf3;
                        background-color: #0d1117;
                        padding: 28px 36px;
                        margin: 0;
                    }
                    h1 {
                        font-size: 2em;
                        font-weight: 700;
                        padding-bottom: 8px;
                        margin-top: 0;
                        margin-bottom: 16px;
                        border-bottom: 1px solid #30363d;
                        color: #e6edf3;
                    }
                    h2 {
                        font-size: 1.4em;
                        font-weight: 600;
                        padding-bottom: 6px;
                        margin-top: 28px;
                        margin-bottom: 12px;
                        border-bottom: 1px solid #30363d;
                        color: #e6edf3;
                    }
                    h3 {
                        font-size: 1.1em;
                        font-weight: 600;
                        margin-top: 20px;
                        margin-bottom: 8px;
                        color: #e6edf3;
                    }
                    p { margin: 8px 0 12px 0; }
                    a { color: #58a6ff; text-decoration: none; }
                    a:hover { text-decoration: underline; }
                    strong { color: #e6edf3; font-weight: 600; }
                    em { color: #e6edf3; }
                    code {
                        background: #161b22;
                        border: 1px solid #30363d;
                        border-radius: 4px;
                        padding: 2px 6px;
                        font-family: "Consolas", "Courier New", monospace;
                        font-size: 85%;
                        color: #f78166;
                    }
                    pre {
                        background: #161b22;
                        border: 1px solid #30363d;
                        border-radius: 6px;
                        padding: 16px;
                        margin: 14px 0;
                        overflow-x: auto;
                    }
                    pre code {
                        background: none;
                        border: none;
                        padding: 0;
                        color: #e6edf3;
                        font-size: 13px;
                    }
                    table {
                        border-collapse: collapse;
                        width: 100%;
                        margin: 16px 0;
                        font-size: 13px;
                    }
                    th {
                        background: #161b22;
                        color: #e6edf3;
                        font-weight: 600;
                        border: 1px solid #30363d;
                        padding: 8px 14px;
                        text-align: center;
                    }
                    td {
                        border: 1px solid #30363d;
                        padding: 8px 14px;
                        color: #e6edf3;
                    }
                    tr:nth-child(even) td { background: #161b22; }
                    tr:nth-child(odd)  td { background: #0d1117; }
                    blockquote {
                        border-left: 4px solid #30363d;
                        margin: 10px 0;
                        padding: 4px 16px;
                        color: #8b949e;
                    }
                    hr {
                        border: none;
                        border-top: 5px solid #30363d;
                        margin: 24px 0;
                    }
                    ul, ol {
                        padding-left: 24px;
                        margin: 8px 0 12px 0;
                    }
                    li { margin: 4px 0; }
                """

                full_html = (
                    "<!DOCTYPE html><html><head>"
                    "<meta charset='utf-8'>"
                    f"<style>{github_css}</style>"
                    "</head><body>"
                    f"{html_body}"
                    "</body></html>"
                )
                result = {"type": "html", "html": full_html, "HtmlFrame": HtmlFrame}

            else:
                error_html = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                    "<style>body{font-family:'Segoe UI',sans-serif;background:#0d1117;"
                    "color:#e6edf3;padding:32px;} h2{color:#f85149;} code{background:#161b22;"
                    "padding:2px 6px;border-radius:4px;color:#f78166;}</style></head><body>"
                    "<h2>&#x26A0;&#xFE0F; GUIDES.md Not Found</h2>"
                    "<p>File not found at path:</p>"
                    "<p><code>Assets/Guide/GUIDES.md</code></p>"
                    "<p>Please make sure <code>GUIDES.md</code> exists inside the "
                    "<code>Assets/Guide/</code> folder in this tool's directory.</p>"
                    "</body></html>"
                )
                result = {"type": "html", "html": error_html, "HtmlFrame": HtmlFrame}

        except ImportError as exc:
            missing = "tkinterweb" if "tkinterweb" in str(exc) else "markdown"
            if guides_path.exists():
                content = guides_path.read_text(encoding="utf-8")
            else:
                content = "GUIDES.md not found at Assets/Guide/GUIDES.md"
            result = {"type": "fallback", "missing": missing, "content": content}

        # Hand off to the main thread to build/swap the real widget
        self.after(0, lambda r=result: self._guides_render(r))

    def _guides_render(self, result):
        """Main-thread callback: replaces the loading placeholder with real content."""
        info = self._guides_info_frame

        # Destroy the placeholder label
        try:
            self._guides_placeholder.destroy()
        except Exception:
            pass

        if result.get("type") == "html":
            HtmlFrame = result["HtmlFrame"]
            frame = HtmlFrame(info, messages_enabled=False,
                              vertical_scrollbar="auto", horizontal_scrollbar="auto")
            frame.grid(row=0, column=0, sticky="nsew")

            # Hook jump-to-click on tkinterweb's internal vertical scrollbar
            for child in frame.winfo_children():
                if isinstance(child, (tk.Scrollbar, ttk.Scrollbar)):
                    try:
                        if str(child.cget("orient")) == "vertical":
                            self._setup_jump_scroll(child)
                    except Exception:
                        pass

            frame.load_html(result["html"])

        else:
            # Fallback: plain tk.Text
            missing = result.get("missing", "unknown")
            fallback_outer = tk.Frame(info, bg="#0d1117")
            fallback_outer.grid(row=0, column=0, sticky="nsew")
            fallback_outer.columnconfigure(0, weight=1)
            fallback_outer.columnconfigure(1, minsize=17)
            fallback_outer.rowconfigure(1, weight=1)

            warn_lbl = tk.Label(
                fallback_outer,
                text=f"\u26a0\ufe0f  Library '{missing}' is not installed. Falling back to plain text.\n"
                    f"Run:  pip install tkinterweb markdown",
                bg="#161b22", fg="#d29922",
                font=("Segoe UI", 9), anchor="w", padx=12, pady=8
            )
            warn_lbl.grid(row=0, column=0, sticky="ew")

            fallback = tk.Text(
                fallback_outer,
                bg="#0d1117", fg="#e6edf3",
                relief="flat", wrap="word",
                font=("Segoe UI", 10),
                padx=20, pady=16,
                insertbackground="#e6edf3"
            )
            fallback.grid(row=1, column=0, sticky="nsew")

            scroll = ttk.Scrollbar(fallback_outer, orient="vertical", command=fallback.yview)
            scroll.grid(row=1, column=1, sticky="nsew")
            fallback.configure(yscrollcommand=scroll.set)
            self._setup_jump_scroll(scroll, fallback)

            fallback.insert("1.0", result.get("content", ""))
            fallback.configure(state="disabled")

    def _create_satan1c_note(self, parent):
        """
        Creates a flexible (word-wrap) 'Satan1c Repository' note widget
        with a clickable hyperlink that opens the browser.
        Used in Jane Doe Remapper and Dialyn Remapper.
        """
        _NOTE_URL  = "https://github.com/Satan1c/ZZMI_tools/wiki/Jane-2.5-fix"
        _NOTE_BG   = "#252526"
        _NOTE_FG   = "#888888"
        _LINK_FG   = "#F68B2F"
        _NOTE_FONT = ("Segoe UI", 8)

        container = tk.Frame(parent, bg=_NOTE_BG)
        container.columnconfigure(0, weight=1)

        txt = tk.Text(
            container,
            bg=_NOTE_BG,
            fg=_NOTE_FG,
            font=_NOTE_FONT,
            relief="flat",
            wrap="word",
            cursor="arrow",
            highlightthickness=0,
            borderwidth=0,
            width=1,
            height=1,
            exportselection=False,
            padx=0,
            pady=2,
        )
        txt.grid(row=0, column=0, sticky="ew")

        # --- note text content ---
        _PREFIX = (
            "NOTE: Before using this tool, it is recommended to visit the creator\u2019s "
            "GitHub repository to gain a deeper understanding of the underlying logic "
            "and avoid any errors.\u00a0\u00a0"
        )
        _LINK_LABEL = "Satan1c Repository"

        txt.insert("end", _PREFIX)
        txt.insert("end", _LINK_LABEL, "link")

        # Hyperlink tag — underline only appears on hover
        txt.tag_config("link", foreground=_LINK_FG, underline=False)
        txt.tag_bind("link", "<Button-1>",
                     lambda e, url=_NOTE_URL: webbrowser.open(url))
        txt.tag_bind("link", "<Enter>",
                     lambda e: (txt.tag_config("link", underline=True), txt.config(cursor="hand2")))
        txt.tag_bind("link", "<Leave>",
                     lambda e: (txt.tag_config("link", underline=False), txt.config(cursor="arrow")))

        txt.config(state="disabled")

        # --- Auto-resize height when width changes ---
        def _auto_height(event=None, _txt=txt):
            _txt.config(state="normal")
            _txt.update_idletasks()
            try:
                result = _txt.count("1.0", "end", "displaylines")
                lines = result[0] if isinstance(result, tuple) else result
                if not lines or lines < 1:
                    lines = 1
            except Exception:
                lines = 4
            _txt.config(height=lines, state="disabled")

        txt.bind("<Configure>", _auto_height)

        return container

    def _build_log_area(self, parent):
        bottom = ttk.Frame(parent, style="Panel.TFrame")
        bottom.grid(row=4, column=0, sticky="nsew", pady=(0, 0))
        bottom.rowconfigure(1, weight=1)
        bottom.columnconfigure(0, weight=1)

        header = ttk.Frame(bottom)
        header.grid(row=0, column=0, sticky="ew")
        ttk.Label(header, text="Log Activity").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.status_var, style="Muted.TLabel").grid(row=0, column=1, sticky="e")

        self.log_text = tk.Text(bottom, height=10, bg="#0c0c0c", fg="#e6e6e6", insertbackground="#e6e6e6", relief="flat", wrap="word", font=("Consolas", 10), exportselection=True)
        self.log_text.grid(row=1, column=0, sticky="nsew", padx=(0, 0), pady=(6, 6))
        self.log_text.config(state="disabled")
        self.log_text.bind("<<Paste>>", lambda e: "break")
        self.log_text.tag_configure("log_ts", foreground="#808080")
        self.log_text.tag_configure("log_msg", foreground="#e6e6e6")
        self.log_text.tag_configure("log_detail", foreground="#ff9900")
        self._log("Active.")

    def _show_section(self, title):
        prev_section = self._current_section   # remember before we change it

        if self._current_section and self._current_section in self._section_frames:
            current = self._section_frames[self._current_section]
            for item in current.get("left_widgets", []):
                widget = item.get("widget") if isinstance(item, dict) else item
                try:
                    widget.grid_remove()
                except Exception:
                    pass
            if "right" in current:
                try:
                    current["right"].grid_remove()
                except Exception:
                    pass
            self._save_current_section_settings()
        else:
            for section in self._section_frames.values():
                for item in section.get("left_widgets", []):
                    widget = item.get("widget") if isinstance(item, dict) else item
                    try:
                        widget.grid_remove()
                    except Exception:
                        pass
                if "right" in section:
                    try:
                        section["right"].grid_remove()
                    except Exception:
                        pass

        section = self._section_frames.get(title)
        if not section:
            return

        self._current_section = title
        self._update_sidebar_active_state(title)
        for item in section.get("left_widgets", []):
            if isinstance(item, dict):
                widget = item["widget"]
                options = item.get("options", {})
                widget.grid(**options)
            else:
                widget = item
                widget.grid()
        section["right"].grid(row=0, column=0, sticky="nsew")
        self.active_section_var.set(f"In {self._section_label(title)}")

        # --- Teardown Rolling Back–specific state when leaving it ---
        if prev_section == "Rolling Back" and hasattr(self, "_rb_topbar"):
            self._rb_topbar.grid_remove()
            self.left_container.rowconfigure(0, weight=0)

        # --- Per-section layout ---
        if title == "Guides":
            self._main_topbar.grid_remove()
            self._main_topbar_sep.grid_remove()
            self.left_container.grid_remove()
            self._main_sep.grid_remove()
            self.right_container.grid(row=0, column=0, columnspan=3, sticky="nsew")
            # Trigger deferred loading the very first time this tab is shown
            self._lazy_load_guides()

        elif title == "Rolling Back":
            # Hide standard topbar; show Rolling Back's custom tab-bar instead.
            # Keep separator + left/right panels — same structure as other sections.
            self._main_topbar.grid_remove()
            self._rb_topbar.grid()          # remembers its last grid config (row=0, col=0)
            self._main_topbar_sep.grid(row=1, column=0, sticky="ew")
            self.left_container.grid(row=0, column=0, sticky="nsew")
            self._main_sep.grid(row=0, column=1, sticky="ns")
            self.right_container.grid(row=0, column=2, sticky="nsew")
            # Allow the single left-panel wrapper to expand vertically
            self.left_container.rowconfigure(0, weight=1)
            self.after(50, self._rb_refresh_history)

        else:
            self._main_topbar.grid(row=0, column=0, sticky="nsew")
            self._main_topbar_sep.grid(row=1, column=0, sticky="ew")
            self.left_container.grid(row=0, column=0, sticky="nsew")
            self._main_sep.grid(row=0, column=1, sticky="ns")
            self.right_container.grid(row=0, column=2, sticky="nsew")

        self.left_container.columnconfigure(0, weight=1)
        self.right_container.rowconfigure(0, weight=1)
        self.right_container.columnconfigure(0, weight=1)

        self._restore_section_path(title)
        self._restore_section_settings(title)
        self._save_config()

    def _save_current_section_settings(self):
        if not self._current_section:
            return
        current_path = self.mod_path.get()
        placeholder = self._path_placeholders.get(self._current_section, "")
        all_placeholders = set(self._path_placeholders.values())
        if current_path and current_path not in all_placeholders:
            self._mod_paths[self._current_section] = current_path
        section_cfg = self._config["mod_paths"].setdefault(self._current_section, {})
        if self._current_section == "Hash Character Mods Updater":
            section_cfg["frame_hash_updater_path"] = current_path
            section_cfg["ini_backup_folder"] = self.ini_backup_folder.get()
            section_cfg["ini_checkbox_status"] = bool(self.ini_checkbox_status.get())
            # No BUF keys here: the Hash panel has no BUF backup, and `_load_config` keeps
            # the section to these keys, so older builds' BUF keys are pruned on load.
        elif self._current_section == "Buffer Stride Updater":
            section_cfg["frame_buffer_stride_updater_path"] = current_path
            section_cfg["ini_backup_folder"] = self.buffer_ini_backup_folder.get()
            section_cfg["ini_checkbox_status"] = bool(self.buffer_ini_checkbox_status.get())
            section_cfg["buf_backup_folder"] = self.buffer_buf_backup_folder.get()
            section_cfg["buf_checkbox_status"] = bool(self.buffer_buf_checkbox_status.get())
            section_cfg["fix_stride"] = bool(self.buffer_fix_stride.get())
            section_cfg["fix_buffer"] = bool(self.buffer_fix_buffer.get())
        elif self._current_section == "Jane Doe Remapper":
            section_cfg["frame_janedoe_remapper_path"] = current_path
            section_cfg["buf_backup_folder"] = self.jane_remapper_buf_backup_folder.get()
            section_cfg["buf_checkbox_status"] = bool(self.jane_remapper_buf_checkbox_status.get())
        elif self._current_section == "Dialyn Remapper":
            section_cfg["frame_dialyn_remapper_path"] = current_path
            section_cfg["buf_backup_folder"] = self.dialyn_remapper_buf_backup_folder.get()
            section_cfg["buf_checkbox_status"] = bool(self.dialyn_remapper_buf_checkbox_status.get())

    def _restore_section_settings(self, section):
        section_cfg = self._config["mod_paths"].get(section, {})
        if section == "Hash Character Mods Updater":
            self.ini_backup_folder.set(section_cfg.get("ini_backup_folder", ""))
            self.ini_checkbox_status.set(bool(section_cfg.get("ini_checkbox_status", False)))
        elif section == "Buffer Stride Updater":
            self.buffer_ini_backup_folder.set(section_cfg.get("ini_backup_folder", ""))
            self.buffer_ini_checkbox_status.set(bool(section_cfg.get("ini_checkbox_status", False)))
            self.buffer_buf_backup_folder.set(section_cfg.get("buf_backup_folder", ""))
            self.buffer_buf_checkbox_status.set(bool(section_cfg.get("buf_checkbox_status", False)))
            self.buffer_fix_stride.set(bool(section_cfg.get("fix_stride", True)))
            self.buffer_fix_buffer.set(bool(section_cfg.get("fix_buffer", True)))
        elif section == "Jane Doe Remapper":
            self.jane_remapper_buf_backup_folder.set(section_cfg.get("buf_backup_folder", ""))
            self.jane_remapper_buf_checkbox_status.set(bool(section_cfg.get("buf_checkbox_status", False)))
        elif section == "Dialyn Remapper":
            self.dialyn_remapper_buf_backup_folder.set(section_cfg.get("buf_backup_folder", ""))
            self.dialyn_remapper_buf_checkbox_status.set(bool(section_cfg.get("buf_checkbox_status", False)))

    def _restore_section_path(self, section):
        placeholder = self._path_placeholders.get(section, "")
        saved_path = self._mod_paths.get(section, "")
        if saved_path and saved_path not in self._path_placeholders.values():
            self.mod_path.set(saved_path)
            self._path_entry.configure(foreground="#ffffff")
        else:
            self.mod_path.set(placeholder)
            self._path_entry.configure(foreground="#aaaaaa")

    def _on_checkbox_clicked(self, text, var, ui_handler=None):
        self._log(f"Checkbox clicked: {text} = {var.get()}")
        if ui_handler:
            ui_handler()
        self._on_setting_changed()

    def _apply_backup_toggle(self, section_key, kind, checkbox):
        """Grey out a backup entry (and its icons) unless its checkbox is on."""
        section = self._section_frames.get(section_key)
        entry = section.get(kind + "_entry") if isinstance(section, dict) else None
        icons = section.get(kind + "_icons") if isinstance(section, dict) else None
        enabled = bool(checkbox.get())
        if entry:
            entry.configure(
                state="readonly",
                bg="#252526" if enabled else "#1e1e1e",
                readonlybackground="#252526" if enabled else "#1e1e1e",
                fg="#f0f0f0" if enabled else "#aaaaaa",
            )
        if icons:
            icons["frame"].configure(bg="#252526" if enabled else "#1e1e1e")
            self._set_icon_state(icons["folder"], enabled)
            self._set_icon_state(icons["refresh"], enabled)

    def _on_jane_remapper_buf_toggle(self):
        section = self._section_frames.get("Jane Doe Remapper")
        entry = section.get("buf_entry") if isinstance(section, dict) else None
        icons = section.get("buf_icons") if isinstance(section, dict) else None
        if entry:
            enabled = bool(self.jane_remapper_buf_checkbox_status.get())
            entry.configure(
                state="readonly",
                bg="#252526" if enabled else "#1e1e1e",
                readonlybackground="#252526" if enabled else "#1e1e1e",
                fg="#f0f0f0" if enabled else "#aaaaaa",
            )
        if icons:
            enabled = bool(self.jane_remapper_buf_checkbox_status.get())
            icons["frame"].configure(bg="#252526" if enabled else "#1e1e1e")
            self._set_icon_state(icons["folder"], enabled)
            self._set_icon_state(icons["refresh"], enabled)

    def _on_dialyn_remapper_buf_toggle(self):
        section = self._section_frames.get("Dialyn Remapper")
        entry = section.get("buf_entry") if isinstance(section, dict) else None
        icons = section.get("buf_icons") if isinstance(section, dict) else None
        if entry:
            enabled = bool(self.dialyn_remapper_buf_checkbox_status.get())
            entry.configure(
                state="readonly",
                bg="#252526" if enabled else "#1e1e1e",
                readonlybackground="#252526" if enabled else "#1e1e1e",
                fg="#f0f0f0" if enabled else "#aaaaaa",
            )
        if icons:
            enabled = bool(self.dialyn_remapper_buf_checkbox_status.get())
            icons["frame"].configure(bg="#252526" if enabled else "#1e1e1e")
            self._set_icon_state(icons["folder"], enabled)
            self._set_icon_state(icons["refresh"], enabled)

    def _create_folder_icon_canvas(self, parent, command, tooltip=None):
        canvas = tk.Canvas(parent, width=14, height=14, bg="#252526", highlightthickness=0, relief="flat")
        canvas._icon_type = "folder"
        canvas._icon_command = command
        canvas.configure(cursor="hand2")
        canvas.bind("<Button-1>", lambda e: command())
        self._set_icon_png(canvas, _FOLDER_ICON_PATH, enabled=True)
        if tooltip:
            _ToolTip(canvas, tooltip)
        return canvas

    def _create_refresh_icon_canvas(self, parent, command, tooltip=None):
        canvas = tk.Canvas(parent, width=14, height=14, bg="#252526", highlightthickness=0, relief="flat")
        canvas._icon_type = "refresh"
        canvas._icon_command = command
        canvas.configure(cursor="hand2")
        canvas.bind("<Button-1>", lambda e: command())
        self._set_icon_png(canvas, _REFRESH_ICON_PATH, enabled=True)
        if tooltip:
            _ToolTip(canvas, tooltip)
        return canvas

    def _add_checkbox_hover(self, checkbox):
        normal_bg = "#252526"
        hover_bg = "#2d2d30"
        checkbox.bind("<Enter>", lambda e: checkbox.configure(bg=hover_bg))
        checkbox.bind("<Leave>", lambda e: checkbox.configure(bg=normal_bg))

    def _set_icon_png(self, canvas, png_path, enabled):
        canvas.delete("all")
        if Image is not None and ImageTk is not None:
            # Cache the raw PIL image per path so disk is only read once per session.
            # The alpha-composited PhotoImage is re-created per (path, enabled) pair
            # because Tkinter PhotoImages are not thread-safe to share between canvases.
            cache = getattr(self, "_icon_png_cache", None)
            if cache is None:
                self._icon_png_cache = {}
                cache = self._icon_png_cache
            try:
                raw = cache.get(png_path)
                if raw is None:
                    raw = Image.open(png_path)
                    if raw.mode != "RGBA":
                        raw = raw.convert("RGBA")
                    cache[png_path] = raw   # store base image; cheap to keep in RAM
                alpha = raw.split()[-1]
                fg = (240, 240, 240, 255) if enabled else (120, 120, 120, 255)
                colored = Image.new("RGBA", raw.size, fg)
                colored.putalpha(alpha)
                photo = ImageTk.PhotoImage(colored)
                canvas.create_image(7, 7, image=photo)
                canvas._photo = photo
                return
            except Exception:
                pass
        try:
            photo = tk.PhotoImage(file=str(png_path))
            canvas.create_image(7, 7, image=photo)
            canvas._photo = photo
        except Exception:
            pass

    def _set_icon_state(self, canvas, enabled):
        bg = "#252526" if enabled else "#1e1e1e"
        canvas.configure(bg=bg, cursor="hand2" if enabled else "")
        icon_type = getattr(canvas, "_icon_type", "")
        if icon_type == "folder":
            self._set_icon_png(canvas, _FOLDER_ICON_PATH, enabled)
        elif icon_type == "refresh":
            self._set_icon_png(canvas, _REFRESH_ICON_PATH, enabled)

    def _draw_hash_icon(self, canvas, color="#F68B2F"):
        canvas.delete("all")
        bar_width = 3
        gap = 5
        canvas.create_rectangle(3, 5, 17, 8, fill=color, outline=color)
        canvas.create_rectangle(3, 12, 17, 15, fill=color, outline=color)
        canvas.create_rectangle(5, 3, 8, 17, fill=color, outline=color)
        canvas.create_rectangle(12, 3, 15, 17, fill=color, outline=color)

    def _draw_diamond_icon(self, canvas, color="#F68B2F"):
        canvas.delete("all")
        w, h = 20, 20
        cx, cy = w // 2, h // 2
        size = 6
        canvas.create_polygon(
            cx, cy - size,
            cx + size, cy,
            cx, cy + size,
            cx - size, cy,
            fill=color, outline=color
        )

    def _draw_active_gradient(self, canvas, width=60):
        canvas.delete("all")
        canvas.configure(width=width, bg=self._sidebar_bg)
        bg = self._sidebar_bg
        r_bg, g_bg, b_bg = int(bg[1:3], 16), int(bg[3:5], 16), int(bg[5:7], 16)
        img = Image.new("RGBA", (width, 20), (0, 0, 0, 0))
        px = img.load()
        for x in range(width):
            fade = 1.0 - (x / width)
            alpha = int(55 * fade)
            r = int(r_bg + (200 - r_bg) * fade)
            g = int(g_bg + (120 - g_bg) * fade)
            b = int(b_bg + (40 - b_bg) * fade)
            for y in range(20):
                px[x, y] = (r, g, b, alpha)
        gradient = ImageTk.PhotoImage(img)
        canvas._gradient_img = gradient
        canvas.create_image(0, 0, anchor="nw", image=gradient)

    # Backup widgets by kind: (checkbox attribute, folder attribute, label).
    # One table instead of an if-chain per method, so a new section costs one line here.
    _BACKUP_KINDS = {
        "ini":                 ("ini_checkbox_status", "ini_backup_folder", "INI"),
        "jane_remapper_buf":   ("jane_remapper_buf_checkbox_status", "jane_remapper_buf_backup_folder", "BUF"),
        "dialyn_remapper_buf": ("dialyn_remapper_buf_checkbox_status", "dialyn_remapper_buf_backup_folder", "BUF"),
        "buffer_ini":          ("buffer_ini_checkbox_status", "buffer_ini_backup_folder", "INI"),
        "buffer_buf":          ("buffer_buf_checkbox_status", "buffer_buf_backup_folder", "BUF"),
    }

    def _backup_vars(self, kind):
        """`(checkbox Var, folder Var)` of a backup widget kind, or `(None, None)`."""
        names = self._BACKUP_KINDS.get(kind)
        if names is None:
            return None, None
        return getattr(self, names[0]), getattr(self, names[1])

    def _browse_backup_folder(self, kind):
        checkbox, folder = self._backup_vars(kind)
        if checkbox is None or not checkbox.get():
            return
        selected = filedialog.askdirectory(initialdir=folder.get() or ".")
        if selected:
            folder.set(selected)
            self._log(f"Selected {self._BACKUP_KINDS[kind][2]} backup folder: {selected}")
            self._save_current_section_settings()
            self._save_config()

    def _refresh_backup_folder(self, kind):
        checkbox, folder = self._backup_vars(kind)
        if checkbox is None or not checkbox.get():
            return
        if not folder.get():
            self._log(f"Refresh {kind.upper()} backup folder: (empty)")
            return
        self._log(f"Refreshing {kind} backup folder scan...")
        threading.Thread(target=self._refresh_backup_worker, args=(kind,), daemon=True).start()

    def _refresh_backup_worker(self, kind):
        try:
            _checkbox, folder_var = self._backup_vars(kind)
            if folder_var is None:
                return
            folder = Path(folder_var.get())
            if not folder.exists():
                self._log(f"Refresh {kind} backup folder: Folder not found.")
                return
            items = sorted(p.name for p in folder.iterdir())[:20]
            summary = "\n".join(items) if items else "(empty)"
            self._log(f"Scanned {kind} backup folder: {folder}\n{summary}")
        except Exception as exc:
            self._log(f"Refresh {kind} backup folder failed: {exc}")

    def _on_sidebar_click(self, title):
        if getattr(self, "_is_busy", False):
            return
        self._log(f"Sidebar clicked: {self._section_label(title)}")
        self._show_section(title)

    def _on_path_focus_in(self, event):
        if self.focus_get() == self._path_entry:
            self._path_entry.configure(foreground="#ffffff")

    def _on_path_focus_out(self, event):
        self.after_idle(self._apply_path_placeholder)

    def _on_window_click(self, event):
        try:
            widget_under_cursor = self.winfo_containing(event.x_root, event.y_root)
        except Exception:
            return

        target_path_entry = getattr(self, "_path_entry", None)
        log_text = getattr(self, "log_text", None)
        cli_output = self._section_frames.get(self._current_section, {}).get("hash_cli_output") if isinstance(self._section_frames.get(self._current_section), dict) else None

        # Every path entry that exists: Hash has INI only, Buffer/Stride INI + BUF,
        # the two remappers BUF only.
        entry_widgets = [frames.get(kind + "_entry")
                         for frames in self._section_frames.values() if isinstance(frames, dict)
                         for kind in ("ini", "buf") if frames.get(kind + "_entry") is not None]

        focused = self.focus_get()

        if target_path_entry and focused == target_path_entry and widget_under_cursor not in (target_path_entry, None):
            self.focus_set()

        for entry in entry_widgets:
            if focused == entry and widget_under_cursor not in (entry, None):
                entry.selection_clear()
                self.focus_set()

        for text_widget in (log_text, cli_output):
            if text_widget is None:
                continue
            if focused == text_widget and widget_under_cursor not in (text_widget, None):
                try:
                    text_widget.config(state="normal")
                    text_widget.tag_remove("sel", "1.0", "end")
                    text_widget.config(state="disabled")
                except Exception:
                    pass
                self.focus_set()

    def _browse_folder(self):
        selected = filedialog.askdirectory(initialdir=self.mod_path.get() or ".")
        if selected:
            self.mod_path.set(selected)
            self._save_current_section_settings()
            self._log(f"Selected folder: {selected}")
            self._save_config()
            if self._path_entry:
                self._path_entry.configure(foreground="#ffffff")

    def _on_mod_path_changed(self, *args):
        self._save_current_section_settings()
        self._save_config()
        if self._path_entry and self.mod_path.get():
            self._path_entry.configure(foreground="#ffffff")

    def _on_setting_changed(self, *args):
        self._save_current_section_settings()
        self._save_config()

    def _update_current_mod_path(self, path):
        section = self._current_section or self._config.get("active_section", "Hash Character Mods Updater")
        placeholder = self._path_placeholders.get(section, "")
        all_placeholders = set(self._path_placeholders.values())
        if path and path not in all_placeholders:
            self._mod_paths[section] = path

    def _apply_path_placeholder(self):
        if not self._path_entry:
            return
        section = self._current_section or self._config.get("active_section", "Hash Character Mods Updater")
        placeholder = self._path_placeholders.get(section, "")
        current = self.mod_path.get()
        all_placeholders = set(self._path_placeholders.values())
        if not current or current in all_placeholders:
            self.mod_path.set(placeholder)
            self._path_entry.configure(foreground="#aaaaaa")

    def _refresh_folder(self):
        self._log("Refreshing folder scan...")
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        try:
            folder = Path(self.mod_path.get())
            if not folder.exists():
                self._log("Folder not found.")
                return
            items = sorted(p.name for p in folder.iterdir())[:20]
            summary = "\n".join(items) if items else "(empty)"
            self._log(f"Scanned: {folder}\n{summary}")
        except Exception as exc:
            self._log(f"Refresh failed: {exc}")

    def _run_update_hashes(self):
        # Hash work only: buffer/stride changes belong to the Buffer/Stride panel.
        self._run_fixer_flow("hash", "Hash Character Mods Updater", "Update Hashes",
                             "Update hashes started...")

    def _run_buffer_stride(self):
        parts = [name for name, var in (("stride", self.buffer_fix_stride),
                                        ("buffers", self.buffer_fix_buffer)) if var.get()]
        self._run_fixer_flow("buffer", "Buffer Stride Updater", "Update Now",
                             "Buffer/stride update started...", buffer_parts=parts)

    def _run_fixer_flow(self, mode, section, label, message, buffer_parts=None):
        """One worker, three modes - only the mode and the selected buffer fixes differ."""
        self._set_busy(True)
        self._log(message)
        threading.Thread(target=self._fixer_worker,
                         args=(mode, section, label, buffer_parts), daemon=True).start()

    def _run_jane_remapper(self):
        self._set_busy(True)
        self._log("Jane Doe Remap started...")
        threading.Thread(target=self._jane_remapper_worker, daemon=True).start()

    def _jane_remapper_worker(self):
        try:
            self.after(0, lambda: self._clear_cli_output())
            folder = Path(self.mod_path.get())
            self._log(f"Input: {folder}")

            if not folder.exists():
                self._log("Folder not found.")
                self.after(0, lambda: self._set_busy(False))
                return

            if self.jane_remapper_buf_checkbox_status.get() and not self.jane_remapper_buf_backup_folder.get():
                self._log("Please Select the Path for BUF Backup Folder.")
                self.after(0, lambda: self._set_busy(False))
                return

            script_path = _BASE_DIR / "Jane.remapper.py"
            if not script_path.exists():
                self._log(f"Remapper script not found: {script_path}")
                self.after(0, lambda: self._set_busy(False))
                return

            spec = importlib.util.spec_from_file_location("jane_remapper", str(script_path))
            module = importlib.util.module_from_spec(spec)

            original_stdout = sys.stdout
            sys.stdout = _GuiStdout(self, section_name="Jane Doe Remapper")
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.stdout = original_stdout
                raise

            rb_mod = self._rollback
            rb_ctx = rb_mod.begin_session("Jane Doe Remapper") if rb_mod else None

            original_remap_binary = module.remap_binary

            def patched_remap_binary(target_hash, file_path, timestamp):
                try:
                    byte_data = file_path.read_bytes()
                except Exception as e:
                    print(f"Failed to read file {file_path.name}: {e}")
                    return

                num_vertices = len(byte_data) // module.STRIDE
                if num_vertices == 0:
                    return

                output_bytes = bytearray(len(byte_data))

                if target_hash == 'e42171df':
                    mapping = module.HAIR_MAPPINGS
                elif target_hash == 'd06a9206':
                    mapping = module.HAND_MAPPINGS
                elif target_hash == 'hair':
                    mapping = module.HAIR_MAPPINGS
                elif target_hash == 'hand':
                    mapping = module.HAND_MAPPINGS
                else:
                    print(f"  Skipping {file_path.name}: unknown blend category '{target_hash}'")
                    return

                for x in range(num_vertices):
                    group = x * module.STRIDE
                    weights = byte_data[group : group + 16]
                    indices = struct.unpack('<4I', byte_data[group + 16 : group + 32])
                    mapped_indices = [mapping.get(idx, idx) for idx in indices]
                    mapped_bytes = struct.pack('<4I', *mapped_indices)
                    output_bytes[group : group + 16] = weights
                    output_bytes[group + 16 : group + 32] = mapped_bytes

                # ── Rollback BUF hidden backup (before writing new data) ──
                if rb_mod and rb_ctx:
                    rb_mod.backup_buf_file(file_path, rb_ctx)

                backup_name = f"remap_backup_{timestamp}-{file_path.name}"
                do_backup = self.jane_remapper_buf_checkbox_status.get() and self.jane_remapper_buf_backup_folder.get()
                if do_backup:
                    backup_path = Path(self.jane_remapper_buf_backup_folder.get()) / '(.buf) JaneDoe Backup' / backup_name
                    try:
                        os.makedirs(str(backup_path.parent), exist_ok=True)
                    except Exception as e:
                        print(f"⚠  Failed to create JaneDoe backup folder at '{backup_path.parent}': {e}")
                        backup_path = None
                else:
                    backup_path = None

                if backup_path is not None:
                    try:
                        shutil.copy2(file_path, backup_path)
                        print(f"-> Remapped: {file_path.name} (Backed up to: {backup_path})")
                    except Exception as e:
                        print(f"Warning: Failed to create backup of {file_path.name}: {e}")
                else:
                    print(f"-> Remapped: {file_path.name}")

                try:
                    file_path.write_bytes(output_bytes)
                except Exception as e:
                    print(f"✖ Error: Failed to write remapped file {file_path.name}: {e}")

            module.remap_binary = patched_remap_binary
            module.input = lambda prompt="": None

            original_cwd = os.getcwd()
            os.chdir(str(folder))
            try:
                module.main()
            finally:
                os.chdir(original_cwd)
                # ── Finalize rollback session ──
                if rb_mod and rb_ctx:
                    rb_mod.finalize_session(rb_ctx)

            sys.stdout = original_stdout
            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log("Jane Doe Remap finished."))
        except Exception as exc:
            import traceback
            sys.stdout = original_stdout
            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log(f"Jane Doe Remap failed: {exc}"))
            self.after(0, lambda: self._log(traceback.format_exc()))

    def _run_dialyn_remapper(self):
        self._set_busy(True)
        self._log("Dialyn Remap started...")
        threading.Thread(target=self._dialyn_remapper_worker, daemon=True).start()

    def _dialyn_remapper_worker(self):
        try:
            self.after(0, lambda: self._clear_cli_output())
            folder = Path(self.mod_path.get())
            self._log(f"Input: {folder}")

            if not folder.exists():
                self._log("Folder not found.")
                self.after(0, lambda: self._set_busy(False))
                return

            if self.dialyn_remapper_buf_checkbox_status.get() and not self.dialyn_remapper_buf_backup_folder.get():
                self._log("Please Select the Path for BUF Backup Folder.")
                self.after(0, lambda: self._set_busy(False))
                return

            script_path = _BASE_DIR / "Dialyn.remapper.py"
            if not script_path.exists():
                self._log(f"Remapper script not found: {script_path}")
                self.after(0, lambda: self._set_busy(False))
                return

            spec = importlib.util.spec_from_file_location("dialyn_remapper", str(script_path))
            module = importlib.util.module_from_spec(spec)

            original_stdout = sys.stdout
            sys.stdout = _GuiStdout(self, section_name="Dialyn Remapper")
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.stdout = original_stdout
                raise

            rb_mod = self._rollback
            rb_ctx = rb_mod.begin_session("Dialyn Remapper") if rb_mod else None

            original_remap_binary = module.remap_binary

            def patched_remap_binary(target_hash, file_path, timestamp):
                try:
                    byte_data = file_path.read_bytes()
                except Exception as e:
                    print(f"Failed to read file {file_path.name}: {e}")
                    return

                num_vertices = len(byte_data) // module.STRIDE
                if num_vertices == 0:
                    return

                output_bytes = bytearray(len(byte_data))
                mapping = module.BLEND_MAPPING

                for v in range(num_vertices):
                    offset = v * module.STRIDE
                    output_bytes[offset:offset+16] = byte_data[offset:offset+16]
                    indices = struct.unpack_from('<4I', byte_data, offset + 16)
                    mapped_indices = [mapping.get(idx, idx) for idx in indices]
                    output_bytes[offset + 16:offset + 32] = struct.pack('<4I', *mapped_indices)

                # ── Rollback BUF hidden backup (before writing new data) ──
                if rb_mod and rb_ctx:
                    rb_mod.backup_buf_file(file_path, rb_ctx)

                backup_name = f"remap_backup_{timestamp}-{file_path.name}"
                do_backup = self.dialyn_remapper_buf_checkbox_status.get() and self.dialyn_remapper_buf_backup_folder.get()
                if do_backup:
                    backup_path = Path(self.dialyn_remapper_buf_backup_folder.get()) / '(.buf) Dialyn Backup' / backup_name
                    try:
                        os.makedirs(str(backup_path.parent), exist_ok=True)
                    except Exception as e:
                        print(f"⚠  Failed to create Dialyn backup folder at '{backup_path.parent}': {e}")
                        backup_path = None
                else:
                    backup_path = None

                if backup_path is not None:
                    try:
                        shutil.copy2(file_path, backup_path)
                        print(f"-> Remapped: {file_path.name} (Backed up to: {backup_path})")
                    except Exception as e:
                        print(f"Warning: Failed to create backup of {file_path.name}: {e}")
                else:
                    print(f"-> Remapped: {file_path.name}")

                try:
                    file_path.write_bytes(output_bytes)
                except Exception as e:
                    print(f"✖ Error: Failed to write remapped file {file_path.name}: {e}")

            module.remap_binary = patched_remap_binary
            module.input = lambda prompt="": None

            original_cwd = os.getcwd()
            os.chdir(str(folder))
            try:
                module.main()
            finally:
                os.chdir(original_cwd)
                # ── Finalize rollback session ──
                if rb_mod and rb_ctx:
                    rb_mod.finalize_session(rb_ctx)

            sys.stdout = original_stdout
            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log("Dialyn Remap finished."))
        except Exception as exc:
            import traceback
            sys.stdout = original_stdout
            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log(f"Dialyn Remap failed: {exc}"))
            self.after(0, lambda: self._log(traceback.format_exc()))

    def _backup_vars_for(self, section):
        """`(ini_checkbox, ini_folder, buf_checkbox, buf_folder)` Vars of one section.

        The Hash panel has no BUF backup, so its last two entries are `None`; every caller
        treats `None` as "no BUF backup" instead of reading a checkbox that is not there.
        """
        if section == "Buffer Stride Updater":
            return (self.buffer_ini_checkbox_status, self.buffer_ini_backup_folder,
                    self.buffer_buf_checkbox_status, self.buffer_buf_backup_folder)
        return self.ini_checkbox_status, self.ini_backup_folder, None, None

    def _fixer_worker(self, mode="all", section="Hash Character Mods Updater",
                      label="Update Hashes", buffer_parts=None):
        original_stdout = sys.stdout   # captured early so except can always restore it
        try:
            self.after(0, lambda: self._clear_cli_output())
            folder = Path(self.mod_path.get())
            self._log(f"Input: {folder}")

            if not folder.exists():
                self._log("Folder not found.")
                self.after(0, lambda: self._set_busy(False))
                return

            script_path = _BASE_DIR / "zzz-mod-fixer.py"
            if not script_path.exists():
                self._log(f"CLI script not found: {script_path}")
                self.after(0, lambda: self._set_busy(False))
                return

            # `None` means both fixes (callers that predate the selection); an empty selection
            # from the panel must stop here instead of running a buffer flow with no work.
            if mode == "buffer" and buffer_parts is not None and not buffer_parts:
                self._log("Select Fix Stride, Fix Buffers, or both.")
                self.after(0, lambda: self._set_busy(False))
                return

            # The section's OWN checkboxes: a buffer run must not be blocked by - or silently
            # skip its backup because of - the hash panel's settings.
            ini_flag, ini_folder, buf_flag, buf_folder = self._backup_vars_for(section)
            ini_dir = ini_folder.get()
            buf_dir = buf_folder.get() if buf_folder is not None else ""
            ini_enabled = bool(ini_flag.get()) and bool(ini_dir)
            buf_enabled = buf_flag is not None and bool(buf_flag.get()) and bool(buf_dir)

            errors = []
            if ini_flag.get() and not ini_dir:
                errors.append("Please Select the Path for INI Backup Folder.")
            if buf_flag is not None and buf_flag.get() and not buf_dir:
                errors.append("Please Select the Path for BUF Backup Folder.")

            if errors:
                for error in errors:
                    self._log(error)
                self.after(0, lambda: self._set_busy(False))
                return

            original_stdout = sys.stdout
            sys.stdout = _GuiStdout(self, section_name=section)

            # ── Use preloaded module cache when available ──────────────────
            with self._fixer_mod_lock:
                cached = self._fixer_module

            if cached is not None:
                # Re-use the already-loaded module; reset its global state so
                # it behaves identically to a fresh load on each run.
                module = cached
                try:
                    module.global_modified_buffers.clear()
                except Exception:
                    pass
            else:
                # Cache miss (preload still in progress or failed) — load now
                spec = importlib.util.spec_from_file_location("zzz_mod_fixer", str(script_path))
                module = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    sys.stdout = original_stdout
                    raise
                with self._fixer_mod_lock:
                    if self._fixer_module is None:
                        self._fixer_module = module   # store for future clicks
            # ──────────────────────────────────────────────────────────────

            rb_mod = self._rollback
            rb_ctx = rb_mod.begin_session(section) if rb_mod else None

            original_save = module.Ini.save

            def patched_save(self):
                if self._touched:
                    # ── Rollback hidden backup (before file is moved/written) ──
                    if rb_mod and rb_ctx:
                        rb_mod.backup_ini_file(Path(self.filepath), rb_ctx)

                    basename = os.path.basename(self.filepath).split('.ini')[0]
                    do_ini_backup = ini_enabled
                    do_buf_backup = buf_enabled

                    if do_ini_backup:
                        backup_dir = Path(ini_dir) / '(.ini) Caches'
                        try:
                            os.makedirs(str(backup_dir), exist_ok=True)
                        except Exception as e:
                            print(f"⚠  Failed to create INI backup folder at '{backup_dir}': {e}")
                            backup_dir = None
                    else:
                        backup_dir = None

                    if backup_dir:
                        backup_dir = str(backup_dir.absolute())
                        backup_filename = f'DISABLED_BACKUP_{int(time.time())}_{basename}.txt'
                        backup_fullpath = os.path.join(backup_dir, backup_filename)
                        try:
                            import shutil
                            shutil.move(self.filepath, backup_fullpath)
                            print(f'Created Backup: {backup_filename} at {backup_dir}')
                        except Exception as e:
                            print(f"⚠  Failed to relocate backup externally (Different Drive/Access): {e}")
                            try:
                                backup_fallback_filename = f'DISABLED_BACKUP_{int(time.time())}.{basename}.txt'
                                backup_fallback_dir = os.path.abspath(self.filepath.split(basename+'.ini')[0])
                                backup_fallback_path = os.path.join(backup_fallback_dir, backup_fallback_filename)
                                with open(self.filepath, 'r', encoding=self.encoding) as original_file:
                                    original_content = original_file.read()
                                with open(backup_fallback_path, 'w', encoding=self.encoding) as backup_file:
                                    backup_file.write(original_content)
                                print(f'Created Backup (Emergency): {backup_fallback_filename} at {backup_fallback_dir}')
                            except Exception as ex:
                                print(f"✖ Failed to create emergency backup: {ex}")

                    with open(self.filepath, 'w', encoding=self.encoding) as updated_ini:
                        updated_ini.write(self.content)

                    if len(self.modified_buffers) > 0:
                        print('Writing updated buffers')
                        if do_buf_backup:
                            buf_backup_dir = Path(buf_dir) / '(.buf) Backup'
                            try:
                                os.makedirs(str(buf_backup_dir), exist_ok=True)
                            except Exception as e:
                                print(f"⚠  Failed to create BUF backup folder at '{buf_backup_dir}': {e}")
                                buf_backup_dir = None
                        else:
                            buf_backup_dir = None

                        for filepath, data in self.modified_buffers.items():
                            original_path = Path(filepath)
                            if original_path.exists():
                                # ── Rollback BUF hidden backup (before writing new data) ──
                                if rb_mod and rb_ctx:
                                    rb_mod.backup_buf_file(original_path, rb_ctx)
                                if buf_backup_dir:
                                    try:
                                        relative = original_path.relative_to(Path(self.filepath).parent)
                                        backup_file = Path(str(buf_backup_dir)) / relative
                                    except ValueError:
                                        backup_file = Path(str(buf_backup_dir)) / original_path.name
                                    try:
                                        os.makedirs(str(backup_file.parent), exist_ok=True)
                                        import shutil
                                        shutil.copy2(str(original_path), str(backup_file))
                                        print(f'\tBacked up: {original_path.name} -> {backup_file}')
                                    except Exception as be:
                                        print(f"\t⚠  Failed to backup {original_path.name}: {be}")
                            with open(filepath, 'wb') as f:
                                f.write(data)
                            print('\tSaved: {}'.format(filepath))
                    print('Updates applied')
                else:
                    print('No changes applied')
                print()

            module.Ini.save = patched_save

            if not folder.exists():
                self._log("Folder not found.")
                self.after(0, lambda: self._set_busy(False))
                return

            self.after(0, lambda: self._log("Running..."))
            try:
                # Use a short-circuit generator to check for .ini files without
                # building a full list (stops at the very first match).
                # This replaces the old approach that walked the entire directory
                # tree TWICE (once for the pre-check, once inside process_folder).
                first_ini = next(
                    (
                        f for f in folder.rglob("*.ini")
                        if not f.name.upper().startswith("DISABLED")
                        and not f.name.upper().startswith("DESKTOP")
                    ),
                    None,
                )
                if first_ini is None:
                    print("No .ini files found in current directory and subdirectories.")
                else:
                    module.process_folder(str(folder), mode=mode, buffer_parts=buffer_parts)
            finally:
                sys.stdout = original_stdout
                # ── Finalize rollback session ──
                if rb_mod and rb_ctx:
                    rb_mod.finalize_session(rb_ctx)

            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log(f"{label} finished."))
        except Exception as exc:
            import traceback
            sys.stdout = original_stdout
            self.after(0, lambda: self._set_busy(False))
            self.after(0, lambda: self._log(f"{label} failed: {exc}"))
            self.after(0, lambda: self._log(traceback.format_exc()))


    def _preload_fixer_module(self):
        """
        Background thread started at app launch.
        Loads zzz-mod-fixer.py once and caches it in self._fixer_module so the
        first click of 'Update Hashes' is instant (no import overhead).
        """
        script_path = _BASE_DIR / "zzz-mod-fixer.py"
        if not script_path.exists():
            return
        try:
            spec   = importlib.util.spec_from_file_location("zzz_mod_fixer", str(script_path))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            with self._fixer_mod_lock:
                if self._fixer_module is None:   # don't overwrite if already set
                    self._fixer_module = module
        except Exception:
            pass   # silent fail — _fixer_worker will load it freshly

    def _set_busy(self, busy: bool):
        self._is_busy = busy
        state = "disabled" if busy else "normal"
        for btn in getattr(self, "_action_buttons", []):
            try:
                btn.configure(state=state)
            except Exception:
                pass
        self.status_var.set("Running..." if busy else "Active")

    def _clear_cli_output(self):
        section = self._section_frames.get(self._current_section)
        target = section.get("hash_cli_output") if section else None
        if target is not None:
            target.config(state="normal")
            target.delete("1.0", "end")
            target.config(state="disabled")
        self._update_cli_scrollbar()

    def _clear_cli_action(self):
        section = self._section_frames.get(self._current_section)
        target = section.get("hash_cli_output") if section else None
        if target is None:
            self._log("No Process Found to Clean Up.")
            return

        target.config(state="normal")
        has_content = target.compare("end-1c", ">", "1.0")
        if not has_content:
            target.config(state="disabled")
            self._log("No Process Found to Clean Up.")
        else:
            target.delete("1.0", "end")
            target.config(state="disabled")
            self._log("CLI Output has been cleared.")
        self._update_cli_scrollbar()

    def _update_cli_scrollbar(self, section_name: str = None):
        sec_name = section_name or self._current_section
        section = self._section_frames.get(sec_name)
        target = section.get("hash_cli_output") if section else None
        scrollbar = section.get("_cli_scroll") if section else None
        if not scrollbar:
            scrollbar = getattr(self, "_cli_scroll", None)
        if target is None or scrollbar is None:
            return
        try:
            has_content = target.compare("end-1c", ">", "1.0")
            is_visible = bool(scrollbar.winfo_ismapped())
            if has_content and not is_visible:
                scrollbar.grid()
            elif not has_content and is_visible:
                scrollbar.grid_remove()
        except Exception:
            pass

    def _append_cli_output(self, text: str, section_name: str = None):
        if not text:
            return
        sec_name = section_name or self._current_section
        section = self._section_frames.get(sec_name)
        target = section.get("hash_cli_output") if section else None
        if target is None:
            return

        def append():
            target.config(state="normal")
            target.insert("end", text)
            target.see("end")
            target.config(state="disabled")
            self._update_cli_scrollbar(sec_name)

        if threading.current_thread() is threading.main_thread():
            append()
        else:
            self.after(0, append)

    def _log(self, message: str):
        timestamp = datetime.datetime.now().strftime("[%H:%M:%S]")
        def append():
            self.log_text.config(state="normal")
            self.log_text.insert("end", f"{timestamp} ", "log_ts")
            if ":" in message:
                before, after = message.split(":", 1)
                self.log_text.insert("end", f"{before}:", "log_msg")
                self.log_text.insert("end", f"{after}\n", "log_detail")
            else:
                self.log_text.insert("end", f"{message}\n", "log_msg")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        if threading.current_thread() is threading.main_thread():
            append()
        else:
            self.after(0, append)


def main():
    app = ZZZModFixerGUI()
    app.mainloop()


if __name__ == "__main__":
    main()
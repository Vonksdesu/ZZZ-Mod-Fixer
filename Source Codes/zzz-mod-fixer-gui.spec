# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller Spec File for ZZZ Mod Fixer GUI
"""

import importlib.util
import os
import sys

from PyInstaller.utils.hooks import collect_submodules

# Character modules ship inside the PYZ archive instead of the extracted payload: the onefile
# bootloader re-extracts every datas entry on each launch, so importing them as a frozen
# package keeps ~100 files out of %TEMP% and hides no executable code from the scanner.
_ASSETS_DIR = os.path.join(SPECPATH, 'Assets')
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
_CHARACTER_MODULES = collect_submodules('PlayerCharacterPYData')

block_cipher = None

a = Analysis(
    ['zzz-mod-fixer-gui.py'],
    pathex=['Assets', '.'],
    binaries=[],
    datas=[
        ('Assets/Icons/*.png', 'Assets/Icons'),
        ('Assets/Guide/*.md', 'Assets/Guide'),
        ('Config/config.json', 'Config'),
        ('zzz-mod-fixer.py', '.'),
        ('Jane.remapper.py', '.'),
        ('Dialyn.remapper.py', '.'),
        ('zzz-mod-fixer-rollback.py', '.'),
    ],
    hiddenimports=_CHARACTER_MODULES + [
        # Optional: the Guides tab shows an install hint when these are missing.
        name for name in ('tkinterweb', 'markdown')
        if importlib.util.find_spec(name)
    ] + ['dataclasses', 'urllib.request'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'matplotlib', 'numpy', 'pandas',
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6',
        'cryptography', 'test', 'unittest', 'pytest',
        'venv', 'ensurepip', 'setuptools', 'distutils', 'pip',
        'curses', 'win32api', 'win32con', 'win32gui', 'idlelib',
        'asyncio', 'ftplib', 'imaplib', 'poplib',
        'smtplib', 'nntplib', 'telnetlib', 'xmlrpc',
        'pickle', 'pickletools', 'shelve',
        'bz2', 'lzma', '_bz2', '_lzma', 'tarfile',
        'audioop', 'sunau', 'wave', 'imghdr', 'sndhdr', 'aifc',
        'pdb', 'profile', 'pstats', 'cProfile', 'timeit',
        'doctest', 'pydoc', 'tabnanny', 'trace', 'tracemalloc',
        'turtle', 'turtledemo', 'tkinter.test', 'tkinter.dnd',
        'msilib', 'nis', 'ossaudiodev', 'pty', 'pwd', 'grp',
        'spwd', 'resource', 'syslog', 'fcntl', 'termios', 'tty',
        'readline', 'rlcompleter', 'dbm', 'gdbm', '_dbm',
        'uuid', 'netrc', 'mailbox', 'mailcap',
        'pipes', 'xdrlib', 'uu',
        'antigravity', 'this', 'lib2to3', 'pyclbr', 'pydoc_data',
        'plistlib', 'graphlib',
        'compileall', 'py_compile', 'modulefinder', 'runpy',
        'cmath', 'secrets',
    ],
    optimize=2,
    noarchive=False,
)

# Tcl/Tk bundles demos, message catalogs and the full tz database that this tool never
# touches.  Dropping them removes ~840 tiny files the onefile bootloader would otherwise
# write to and delete from %TEMP% on every single launch.
_DROP_TCL_PARTS = ('/demos/', '/msgs/', '/tzdata/')


def _keep_payload(entry):
    dest = '/' + entry[0].replace('\\', '/').lower()
    return not any(part in dest for part in _DROP_TCL_PARTS)


a.datas = [entry for entry in a.datas if _keep_payload(entry)]
a.binaries = [entry for entry in a.binaries if _keep_payload(entry)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='zzz-mod-fixer-v3.3',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_dir=None,
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='version_info.txt',
    icon='Assets/Icons/zzzlogo.ico',
)

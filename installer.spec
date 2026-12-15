# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone NetStats-Setup.exe installer."""

import os

block_cipher = None
icon_path = os.path.join("build", "netstats.ico")

datas = []
if os.path.exists(os.path.join("dist", "NetStats.exe")):
    datas.append((os.path.join("dist", "NetStats.exe"), "payload"))
if os.path.exists(icon_path):
    datas.append((icon_path, "payload"))

a = Analysis(
    ["setup_main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "psutil",
        "pystray",
        "matplotlib",
        "numpy",
        "scipy",
        "pandas",
        "cv2",
        "torch",
        "playwright",
        "pytest",
        "pydoc",
        "unittest",
        "sqlite3",
        "ssl",
        "http",
        "email",
        "xmlrpc",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="NetStats-Setup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path if os.path.exists(icon_path) else None,
)

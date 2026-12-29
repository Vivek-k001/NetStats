# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for Windows (.exe), Linux binary, and macOS (.app)."""

import os
import sys

block_cipher = None

if sys.platform == "win32":
    icon_path = os.path.join("build", "netstats.ico")
    hidden_imports = ["pystray._win32", "pystray._util.win32"]
elif sys.platform == "darwin":
    icon_path = os.path.join("build", "netstats.icns")
    hidden_imports = ["pystray._darwin", "AppKit", "Foundation", "Quartz", "objc"]
else:
    icon_path = os.path.join("build", "netstats.png")
    hidden_imports = ["pystray._xorg", "pystray._gtk", "pystray._appindicator", "pystray._dummy"]

resolved_icon = icon_path if os.path.exists(icon_path) else None

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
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
        "xmlrpc",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if sys.platform == "darwin":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="NetStats",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=resolved_icon,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name="NetStats",
    )
    app = BUNDLE(
        coll,
        name="NetStats.app",
        icon=resolved_icon,
        bundle_identifier="com.vivekk001.netstats",
        info_plist={
            "NSHighResolutionCapable": True,
            "CFBundleShortVersionString": "1.2.0",
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="NetStats",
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
        icon=resolved_icon,
    )

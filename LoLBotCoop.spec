# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

icon_path = Path(SPECPATH) / "app_icon.ico"
a = Analysis(
    ['gui.py'],
    pathex=[],
    binaries=[],
    datas=[(str(icon_path), '.')] if icon_path.is_file() else [],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['matplotlib', 'scipy', 'pandas', 'torch', 'pytest', 'PyQt5', 'PyQt6', 'PySide6'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='RiftAssist',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=True,
    icon=[str(icon_path)] if icon_path.is_file() else None,
)

# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:/Users/user/Desktop/KULSHIN/main.py'],
    pathex=[],
    binaries=[],
    datas=[('C:/Users/user/AppData/Local/Programs/Python/Python314/Lib/site-packages/customtkinter', 'customtkinter')],
    hiddenimports=['PIL._tkinter_finder', 'darkdetect'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['fastapi', 'uvicorn', 'relay'],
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
    name='LANShare',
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
)

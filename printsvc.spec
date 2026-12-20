# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from tempfile import NamedTemporaryFile
from importlib.util import find_spec

from PIL import Image
from PyInstaller.utils.hooks import collect_all


def build_icon(source):
    source_path = Path(source)
    if not source_path.exists():
        return None
    with Image.open(source_path) as image:
        image = image.convert("RGBA")
        image = image.resize((256, 256), Image.LANCZOS)
        tmp = NamedTemporaryFile(suffix=".ico", delete=False)
        tmp.close()
        image.save(tmp.name, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return tmp.name


icon_path = build_icon("docs/icon.jpg")
datas = [('printsvc.json', '.'), ('docs/icon.jpg', 'docs')]
pywin32_dir = Path(find_spec("win32print").origin).parent.parent / "pywin32_system32"
binaries = [(str(pywin32_dir / name), ".") for name in ("pythoncom38.dll", "pywintypes38.dll")]
hiddenimports = ['printsvc', 'printsvc.ipp', 'printsvc.server', 'printsvc.winprint', 'printsvc.discovery', 'printsvc.config', 'printsvc.logger', 'printsvc.main', 'printsvc.docrender', 'win32print', 'win32ui', 'win32api', 'win32con', 'win32gui', 'PIL', 'PIL.Image', 'PIL.ImageWin', 'zeroconf', 'fitz']
tmp_ret = collect_all('win32print')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('zeroconf')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['run.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='PrintSVC',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    icon=icon_path,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

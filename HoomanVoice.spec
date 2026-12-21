# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path
from shutil import copy2, copytree

from PyInstaller.config import CONF

root = Path(SPECPATH).resolve()
runtime = root / 'runtime'
required_runtimes = ['gpu-probe.exe'] + [
    f'{engine}/{backend}/{engine}-server.exe'
    for engine in ('whisper', 'llama')
    for backend in ('cpu', 'vulkan')
]
missing = [path for path in required_runtimes if not (runtime / path).is_file()]
if missing:
    raise SystemExit('Missing native runtime(s): ' + ', '.join(missing) + '. Run scripts/build-runtime.ps1.')

redist = os.environ.get('HOOMANVOICE_MSVC_REDIST')
crt_names = ('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')
if not redist or any(not (Path(redist) / name).is_file() for name in crt_names):
    raise SystemExit('Set the app-local x64 MSVC Redistributable directory via scripts/build-app.ps1.')

analysis = Analysis(
    [str(root / 'src' / 'hooman_voice' / '__main__.py')],
    pathex=[str(root / 'src')],
    binaries=[(str(Path(redist) / name), '.') for name in crt_names],
    datas=[(str(root / 'resources' / key), 'resources')
           for key in ('models.json', 'runtimes.json', 'HoomanVoice.ico')],
    hiddenimports=['PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets'],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, [],
    exclude_binaries=True,
    name='HoomanVoice',
    icon=str(root / 'resources' / 'HoomanVoice.ico'),
    console=False,
    contents_directory='_internal',
    upx=False,
)
coll = COLLECT(exe, analysis.binaries, analysis.datas, name='HoomanVoice', upx=False)

# Keep the children and their backend DLLs isolated beside the executable, not in _MEIPASS.
output_runtime = Path(CONF['distpath']) / 'HoomanVoice' / 'runtime'
copytree(runtime, output_runtime)
for backend in ('cpu', 'vulkan'):
    for name in crt_names:
        copy2(Path(redist) / name, output_runtime / 'llama' / backend / name)

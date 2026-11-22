[CmdletBinding()]
param([string]$Python = 'python')

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'src'
$build = Join-Path $PSScriptRoot 'build'
$distribution = Join-Path $PSScriptRoot 'dist'
$icon = Join-Path $source 'predator_lighting.ico'
$entryPoint = Join-Path $source 'predator_lighting_panel.pyw'
New-Item -ItemType Directory -Force -Path $build | Out-Null

& $Python -m PyInstaller --noconfirm --onefile --windowed --noupx `
    --name 'Predator Lighting' --icon $icon --add-data "${icon}:." `
    --hidden-import pystray._win32 `
    --distpath $distribution --workpath (Join-Path $build 'package') --specpath $build $entryPoint

if ($LASTEXITCODE -ne 0) {
    throw 'Could not build Predator Lighting.exe.'
}

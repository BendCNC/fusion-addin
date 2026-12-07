# Builds dist\BendCNC-<version>.zip for end users (no tests, caches or samples).
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$manifestText = Get-Content "$root\BendCNC.manifest" -Raw
$version = [regex]::Match($manifestText, '"version"\s*:\s*"([^"]+)"').Groups[1].Value
$stage = Join-Path $root "dist\stage"
$addin = Join-Path $stage "BendCNC"
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory $addin | Out-Null
Copy-Item "$root\BendCNC.py", "$root\materials_db.json", "$root\README.md" $addin
Copy-Item "$root\resources_v2" $addin -Recurse
# Self-contained 3D sequence planner: unfold code + node.exe + embedded Python with shapely.
# Same engine as package_mac.py: UNFOLD_DIR, else unfold-v6 (no silent fallback).
$unfold = if ($env:UNFOLD_DIR) { $env:UNFOLD_DIR } else { Join-Path $env:USERPROFILE 'Documents\VSCode\unfold-v6' }
if (-not (Test-Path (Join-Path $unfold 'tools\plan_sequence.mjs'))) { throw "unfold planner not found at $unfold" }
$stamp = Join-Path $unfold 'tools\stamp_engine_revision.py'
if (-not (Test-Path $stamp)) { throw "stamp_engine_revision.py not found at $unfold" }
$planner = Join-Path $addin 'planner'
foreach ($d in 'tools', 'engine', 'viewer') {
    New-Item -ItemType Directory (Join-Path $planner $d) -Force | Out-Null
    Get-ChildItem (Join-Path $unfold $d) -File |
        Where-Object { $_.Name -notmatch '\.test\.(mjs|js|py)$|^test_|\.jpg$|\.png$' } |
        Copy-Item -Destination (Join-Path $planner $d)
}
# Tooling ships only as protected derived catalogs (.bct); the source DXFs stay out of the package.
foreach ($c in 'tooling.json', 'fingers.json') {
    $plain = Join-Path $planner "viewer\$c"
    if (-not (Test-Path $plain)) {
        # Public planner already ships only the protected catalog
        if (-not (Test-Path "$plain.bct")) { throw "$c(.bct) not found in planner" }
        continue
    }
    & py -3.13 -B (Join-Path $unfold 'tools\protect_catalog.py') $plain "$plain.bct"
    if ($LASTEXITCODE -ne 0) { throw "protect_catalog failed for $c" }
    Remove-Item $plain
}
# HMI materials: private tree (..\qt) or public BendCNC checkout (..\BendCNC)
$materials = @('..\qt', '..\BendCNC') | ForEach-Object { Join-Path $root "$_\qml\data\current\materials.json" } |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $materials) { throw 'materials.json not found (expected ..\qt or ..\BendCNC next to the add-in)' }
Copy-Item $materials (Join-Path $planner 'hmi_materials.json')
# ENGINE_REVISION + ENGINE_MANIFEST.json over the copied bytes (shown as "Planner: ...").
& py -3.13 -B $stamp --source $unfold --package $planner
if ($LASTEXITCODE -ne 0) { throw 'ENGINE_REVISION generation failed' }

$runtime = Join-Path $planner 'runtime'
New-Item -ItemType Directory $runtime -Force | Out-Null
Copy-Item (Get-Command node).Source (Join-Path $runtime 'node.exe')

$pyVersion = '3.13.7'
$cache = Join-Path $root 'dist\cache'
New-Item -ItemType Directory $cache -Force | Out-Null
$embedZip = Join-Path $cache "python-$pyVersion-embed-amd64.zip"
if (-not (Test-Path $embedZip)) {
    Invoke-WebRequest "https://www.python.org/ftp/python/$pyVersion/python-$pyVersion-embed-amd64.zip" -OutFile $embedZip
}
$py = Join-Path $runtime 'python'
Expand-Archive $embedZip $py -Force
$pth = Get-ChildItem $py -Filter 'python*._pth' | Select-Object -First 1
Add-Content $pth.FullName "Lib\site-packages`r`n..\..\engine`r`nimport site" -Encoding ascii
& py -3.13 -m pip install --quiet --disable-pip-version-check --only-binary=:all: --platform win_amd64 `
    --python-version 3.13 --implementation cp --target (Join-Path $py 'Lib\site-packages') shapely
if ($LASTEXITCODE -ne 0) { throw 'pip install shapely failed' }
& (Join-Path $py 'python.exe') -c 'import shapely; print(shapely.__version__)'
if ($LASTEXITCODE -ne 0) { throw 'embedded python cannot import shapely' }

$manifestText -replace '"runOnStartup"\s*:\s*false', '"runOnStartup": true' |
    Set-Content "$addin\BendCNC.manifest" -Encoding ascii -NoNewline

@'
@echo off
rem Installs the BendCNC add-in for Autodesk Fusion (current user).
set "DEST=%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\BendCNC"
if not exist "%DEST%" mkdir "%DEST%"
xcopy /E /Y /Q "%~dp0BendCNC\*" "%DEST%\" >nul || goto :fail
echo BendCNC installed. Restart Fusion: UTILITIES ^> BendCNC ^> BendCNC Export.
pause
exit /b 0
:fail
echo Installation failed.
pause
exit /b 1
'@ | Set-Content "$stage\install.cmd" -Encoding ascii

$zip = Join-Path $root "dist\BendCNC-$version.zip"
Remove-Item $zip -Force -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::CreateFromDirectory($stage, $zip, [IO.Compression.CompressionLevel]::Optimal, $false)
Remove-Item $stage -Recurse -Force
Write-Output $zip

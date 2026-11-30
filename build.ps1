$ErrorActionPreference = 'Stop'
$h3Src = Join-Path $PSScriptRoot 'src'
$h3Assets = @('index.html', 'style.css', 'app.js', 'workflow.json', 'workflow_ref.json', 'options.json')
$h3Dist = Join-Path $PSScriptRoot 'dist'
$h3Work = Join-Path $PSScriptRoot 'build'
$h3Python = if ($env:H3_BUILD_PYTHON) { $env:H3_BUILD_PYTHON } else { 'python' }

$h3Arguments = @(
    '-m', 'PyInstaller', '--noconfirm', '--onefile', '--windowed',
    '--name', '一句成片-MiniMax-H3',
    '--distpath', $h3Dist,
    '--workpath', $h3Work,
    '--specpath', $h3Work,
    '--icon', (Join-Path $h3Src 'app.ico'),
    '--copy-metadata', 'pywebview', '--copy-metadata', 'pythonnet'
)
foreach ($h3Asset in $h3Assets) {
    $h3Arguments += @('--add-data', "$(Join-Path $h3Src $h3Asset);.")
}
$h3Arguments += (Join-Path $h3Src 'desktop.py')
& $h3Python @h3Arguments
exit $LASTEXITCODE

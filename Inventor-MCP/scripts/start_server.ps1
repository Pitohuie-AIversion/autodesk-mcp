# PowerShell 5.1 launcher for Autodesk Inventor 2025 MCP Server
# Resolves repository root dynamically via $PSScriptRoot (ASCII-only for PS 5.1 safety).

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SrcDir = Join-Path $RepoRoot "src"

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
    $env:PYTHONPATH = $SrcDir
} elseif ($env:PYTHONPATH -notlike "*$SrcDir*") {
    $env:PYTHONPATH = "$SrcDir;$($env:PYTHONPATH)"
}

$PreferredPython = "D:\Program Files\Anaconda\python.exe"
if (Test-Path -LiteralPath $PreferredPython) {
    $PythonExe = $PreferredPython
} else {
    $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $PythonCmd) {
        [Console]::Error.WriteLine("ERROR: Could not locate Python executable (checked '$PreferredPython' and PATH).")
        exit 1
    }
    $PythonExe = $PythonCmd.Source
}

& $PythonExe -m inventor_mcp @args
exit $LASTEXITCODE

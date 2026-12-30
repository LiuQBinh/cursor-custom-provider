# Start Basalt on 18082, the merged provider on 18080, the Cursor proxy on 18081, and the catalog adapter on 18089.
# Safe to run more than once: already-listening ports are left alone.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = "C:\Users\luuqu\AppData\Local\Programs\Python\Python312\python.exe"
$BasaltPython = "C:\Users\luuqu\AppData\Local\Basalt\Manager\engines\v0.11.0\.venv\Scripts\python.exe"
$BasaltDir = "C:\Users\luuqu\AppData\Local\Basalt\Manager\engines\v0.11.0"
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Test-Listen([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Start-HiddenPython([string]$FilePath, [string[]]$ArgumentList, [string]$WorkingDirectory, [string]$StdOut, [string]$StdErr) {
    Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -WorkingDirectory $WorkingDirectory `
        -WindowStyle Hidden -RedirectStandardOutput $StdOut -RedirectStandardError $StdErr | Out-Null
}

if (-not (Test-Listen 18082)) {
    Start-HiddenPython $BasaltPython @(
        "-m", "serve.server",
        "--engine-bin", "C:\Users\luuqu\AppData\Local\Basalt\Manager\engines\v0.11.0\bin\basalt.exe",
        "--config", "C:\Users\luuqu\AppData\Local\Basalt\Manager\basalt_config.json",
        "--conversation-cache-dir", "C:\Users\luuqu\AppData\Local\Basalt\Manager\cache\conversations",
        "--api-key-file", "C:\Users\luuqu\AppData\Local\Basalt\Manager\engine.key",
        "--lazy", "--host", "127.0.0.1", "--port", "18082"
    ) $BasaltDir (Join-Path $LogDir "basalt-18082.out.log") (Join-Path $LogDir "basalt-18082.err.log")
}

$deadline = (Get-Date).AddSeconds(40)
while (-not (Test-Listen 18082) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
}

if (-not (Test-Listen 18080)) {
    Start-HiddenPython $Python @("src\codex_provider.py") $Root `
        (Join-Path $LogDir "codex-provider.out.log") (Join-Path $LogDir "codex-provider.err.log")
}

if (-not (Test-Listen 18089)) {
    Start-HiddenPython $Python @("src\catalog_adapter.py") $Root `
        (Join-Path $LogDir "catalog-adapter.out.log") (Join-Path $LogDir "catalog-adapter.err.log")
}

if (-not (Test-Listen 18081)) {
    Start-HiddenPython $Python @("src\cursor_proxy.py") $Root `
        (Join-Path $LogDir "cursor-proxy.out.log") (Join-Path $LogDir "cursor-proxy.err.log")
}

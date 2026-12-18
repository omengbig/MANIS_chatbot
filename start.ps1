$ErrorActionPreference = "Stop"

$root = $PSScriptRoot
Set-Location $root

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$venvIsValid = $false
if (Test-Path $venvPython) {
    & $venvPython --version *> $null
    if ($LASTEXITCODE -eq 0) {
        $venvIsValid = $true
    }
}

if (-not $venvIsValid) {
    if (Test-Path (Join-Path $root ".venv")) {
        Write-Host "Removing stale Python virtual environment (.venv)..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force (Join-Path $root ".venv")
    }

    Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan

    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCommand) {
        & $pythonCommand.Source -m venv (Join-Path $root ".venv")
    } else {
        $pyCommand = Get-Command py -ErrorAction SilentlyContinue
        if ($pyCommand) {
            & $pyCommand.Source -3 -m venv (Join-Path $root ".venv")
        } else {
            throw "Python was not found. Install Python 3.11+ and try again."
        }
    }

    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) {
        throw "Failed to create the virtual environment."
    }
}

Write-Host "Checking Python dependencies..." -ForegroundColor Cyan
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "Failed to upgrade pip."
}
& $venvPython -m pip install -r (Join-Path $root "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install Python requirements."
}
$python = $venvPython

$nodeModules = Join-Path $root "wa_bridge\node_modules"
if (-not (Test-Path $nodeModules)) {
    Write-Host "Installing WhatsApp bridge dependencies..." -ForegroundColor Cyan
    Push-Location (Join-Path $root "wa_bridge")
    try {
        npm ci
        if ($LASTEXITCODE -ne 0) {
            throw "npm ci failed with exit code $LASTEXITCODE."
        }
    }
    finally {
        Pop-Location
    }
}

# An old copy still holding a port would keep answering with old code while this one looks started.
# Windows lets two copies listen on one port at once, so check every listener, not just the first.
$busy = @()
foreach ($port in 8000, 3000) {
    # netstat, because Get-NetTCPConnection reports only one process when two share a port.
    $owners = netstat -ano -p TCP | Select-String ":$port\s+\S+\s+LISTENING\s+(\d+)" |
        ForEach-Object { [int]$_.Matches[0].Groups[1].Value }
    foreach ($owner in $owners) {
        if (Get-Process -Id $owner -ErrorAction SilentlyContinue) { $busy += $owner }
        else {
            # The launcher is gone but its worker inherited the port.
            $busy += Get-CimInstance Win32_Process -Filter "ParentProcessId=$owner" | ForEach-Object { $_.ProcessId }
        }
    }
}
if ($busy) {
    $pids = ($busy | Select-Object -Unique | ForEach-Object { "/PID $_" }) -join " "
    throw "An earlier copy of the bot is still running (port 8000 or 3000 is in use). Stop it with: taskkill $pids /T /F"
}

Write-Host "Starting FastAPI backend at http://127.0.0.1:8000 ..." -ForegroundColor Green
$backend = Start-Process -FilePath $python `
    -ArgumentList "-m uvicorn app.main:app --reload --port 8000" `
    -WorkingDirectory $root `
    -PassThru

Start-Sleep -Seconds 2

# The bridge and FastAPI must share WA_BRIDGE_API_KEY; pass the .env value through if set.
$bridgeKey = $null
$envFile = Join-Path $root ".env"
if (Test-Path $envFile) {
    $keyLine = Get-Content $envFile | Where-Object { $_ -match '^\s*WA_BRIDGE_API_KEY\s*=' } | Select-Object -Last 1
    if ($keyLine) {
        $bridgeKey = ($keyLine -split '=', 2)[1].Trim().Trim('"').Trim("'")
    }
}
$bridgeErrorLog = Join-Path $root "wa_bridge\bridge-error.log"
# Overridable so the restart logic can be tested with a dummy program instead of WhatsApp.
$bridgeCommand = if ($env:BRIDGE_TEST_COMMAND) { $env:BRIDGE_TEST_COMMAND } else { "node" }
$bridgeArguments = if ($env:BRIDGE_TEST_ARGUMENTS) { $env:BRIDGE_TEST_ARGUMENTS } else { "server.js" }

function Start-Bridge {
    # Same settings on every (re)start; the variables are set only for the child process.
    $saved = @{}
    $settings = @{ PORT = "3000"; FASTAPI_WEBHOOK_URL = "http://127.0.0.1:8000/webhook/wa-bridge" }
    if ($bridgeKey) { $settings["WA_BRIDGE_API_KEY"] = $bridgeKey }
    foreach ($name in $settings.Keys) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
        [Environment]::SetEnvironmentVariable($name, $settings[$name], "Process")
    }
    try {
        return Start-Process -FilePath $bridgeCommand `
            -ArgumentList $bridgeArguments `
            -WorkingDirectory (Join-Path $root "wa_bridge") `
            -PassThru
    }
    finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name], "Process")
        }
    }
}

Write-Host "Starting WhatsApp bridge at http://127.0.0.1:3000 ..." -ForegroundColor Green
$bridge = Start-Bridge

Write-Host ""
Write-Host "Both services are running." -ForegroundColor Green
Write-Host "Dashboard: http://127.0.0.1:8000"
Write-Host "Bridge status: http://127.0.0.1:3000/status"
Write-Host "Press Ctrl+C to stop both services."

$maxBridgeRestarts = 5                      # within the window below; after that, stop for good
$restartWindow = [TimeSpan]::FromMinutes(10)
$bridgeRestarts = @()
try {
    while (-not $backend.HasExited) {
        Start-Sleep -Milliseconds 500
        $backend.Refresh()
        $bridge.Refresh()
        if (-not $bridge.HasExited) { continue }

        # The bridge crashed: show why, then bring it back so customers keep getting replies.
        Write-Warning "The WhatsApp bridge stopped unexpectedly (exit code $($bridge.ExitCode))."
        if (Test-Path $bridgeErrorLog) {
            Write-Host "Last lines of $($bridgeErrorLog):" -ForegroundColor Yellow
            Get-Content $bridgeErrorLog -Tail 20 | ForEach-Object { Write-Host "  $_" }
        }
        $now = Get-Date
        $bridgeRestarts = @($bridgeRestarts | Where-Object { $now - $_ -lt $restartWindow })
        if ($bridgeRestarts.Count -ge $maxBridgeRestarts) {
            Write-Warning "The bridge crashed $maxBridgeRestarts times in $($restartWindow.TotalMinutes) minutes; not restarting it again. See $bridgeErrorLog."
            break
        }
        $bridgeRestarts += $now
        Write-Host "Restarting the WhatsApp bridge in 5 seconds (restart $($bridgeRestarts.Count) of $maxBridgeRestarts)..." -ForegroundColor Yellow
        Start-Sleep -Seconds 5
        $bridge = Start-Bridge
    }

    if ($backend.HasExited) {
        Write-Warning "The FastAPI backend stopped unexpectedly (exit code $($backend.ExitCode))."
    }
}
finally {
    foreach ($process in @($backend, $bridge)) {
        if ($null -ne $process -and -not $process.HasExited) {
            # /T also stops child processes: uvicorn --reload serves from a child that outlives its launcher.
            taskkill.exe /PID $process.Id /T /F | Out-Null
        }
    }
}

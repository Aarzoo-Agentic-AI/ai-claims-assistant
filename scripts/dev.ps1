<#
.SYNOPSIS
  Start (or stop) the whole POC locally: claims-api, customer-api, policy-rag, the orchestrator
  and the workbench, each in its own PowerShell window.

.DESCRIPTION
  Before starting anything it checks, without printing any value:
    - .env exists and has TOKEN_VAULT_KEY, JWT_SECRET and AUDIT_KEY (the last two at least 32 characters)
    - DEV_LOGIN=true (needed for the workbench's demo sign-in)
    - the LLM key for LLM_PROVIDER (a warning only: everything but Analyze works without it)
    - the local data exists (policy index and the three databases)
    - ports 8000-8003 and 8501 are free
  Then it opens one window per process, waits for each health check and prints the workbench URL.
  The window PIDs are kept in data/local/dev-pids.txt so -Stop can close them.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/dev.ps1
  powershell -ExecutionPolicy Bypass -File scripts/dev.ps1 -Stop
#>
param(
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$PidFile = Join-Path $Root "data/local/dev-pids.txt"

function Stop-Dev {
    if (-not (Test-Path $PidFile)) {
        Write-Host "Nothing to stop (no data/local/dev-pids.txt)."
        return
    }
    foreach ($line in Get-Content $PidFile) {
        $id = $line.Trim()
        if ($id -and (Get-Process -Id $id -ErrorAction SilentlyContinue)) {
            # /T closes the window and the uvicorn or streamlit process it started
            & taskkill.exe /PID $id /T /F | Out-Null
            Write-Host "stopped window $id"
        }
    }
    Remove-Item $PidFile -Force
}

if ($Stop) {
    Stop-Dev
    exit 0
}

# ------------------------------------------------------------------ checks (values are never printed)

$problems = New-Object System.Collections.Generic.List[string]
$warnings = New-Object System.Collections.Generic.List[string]

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $problems.Add("uv is not installed: see https://docs.astral.sh/uv/ (then run: uv sync)")
}

$envFile = Join-Path $Root ".env"
$envVars = @{}
if (-not (Test-Path $envFile)) {
    $problems.Add(".env not found: copy .env.example .env, then fill in the keys (README step 2)")
} else {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $envVars[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
        }
    }
    foreach ($k in @("TOKEN_VAULT_KEY", "JWT_SECRET", "AUDIT_KEY")) {
        if (-not $envVars[$k]) { $problems.Add("$k is empty in .env (README step 2)") }
    }
    foreach ($k in @("JWT_SECRET", "AUDIT_KEY")) {
        if ($envVars[$k] -and $envVars[$k].Length -lt 32) { $problems.Add("$k in .env must be at least 32 characters") }
    }
    if ($envVars["DEV_LOGIN"] -ne "true") {
        $problems.Add("DEV_LOGIN=true is needed in .env for the workbench's demo sign-in")
    }
    $provider = $envVars["LLM_PROVIDER"]
    if (-not $provider) { $provider = "groq" }
    $keyName = @{ groq = "GROQ_API_KEY"; openai = "OPENAI_API_KEY"; anthropic = "ANTHROPIC_API_KEY" }[$provider]
    if ($keyName -and -not $envVars[$keyName]) {
        $warnings.Add("$keyName is empty: everything works except Analyze (the AI review)")
    }
}

if (-not (Test-Path (Join-Path $Root "data/local/chroma"))) {
    $problems.Add("no policy index (data/local/chroma): run uv run python -m policy_rag.prepare; uv run python -m policy_rag.index (README step 3)")
}
$dbs = @("claims.db", "customer.db", "token_vault.db") | Where-Object { -not (Test-Path (Join-Path $Root "data/local/$_")) }
if ($dbs) {
    $problems.Add("not found in data/local: $($dbs -join ', '): run uv run python scripts/seed_db.py (README step 3)")
}

$procs = @(
    @{ Name = "claims-api";   Port = 8001; Cmd = "uv run uvicorn claims_api.main:app --port 8001";   Health = "http://localhost:8001/health" },
    @{ Name = "customer-api"; Port = 8002; Cmd = "uv run uvicorn customer_api.main:app --port 8002"; Health = "http://localhost:8002/health" },
    @{ Name = "policy-rag";   Port = 8003; Cmd = "uv run uvicorn policy_rag.main:app --port 8003";   Health = "http://localhost:8003/health" },
    @{ Name = "orchestrator"; Port = 8000; Cmd = "uv run uvicorn orchestrator.main:app --port 8000"; Health = "http://localhost:8000/health" },
    @{ Name = "workbench";    Port = 8501; Cmd = "uv run streamlit run workbench/app.py";            Health = "http://localhost:8501/_stcore/health" }
)
foreach ($p in $procs) {
    $busy = Get-NetTCPConnection -LocalPort $p.Port -State Listen -ErrorAction SilentlyContinue
    if ($busy) { $problems.Add("port $($p.Port) ($($p.Name)) is already in use: stop it first (scripts/dev.ps1 -Stop)") }
}

foreach ($w in $warnings) { Write-Host "warning: $w" -ForegroundColor Yellow }
if ($problems.Count -gt 0) {
    foreach ($m in $problems) { Write-Host "not started: $m" -ForegroundColor Red }
    exit 1
}

# ------------------------------------------------------------------ start

$pids = New-Object System.Collections.Generic.List[string]
foreach ($p in $procs) {
    $title = "claims-assistant: $($p.Name) :$($p.Port)"
    $command = "`$Host.UI.RawUI.WindowTitle = '$title'; $($p.Cmd)"
    $w = Start-Process powershell.exe -ArgumentList "-NoExit", "-NoProfile", "-Command", $command `
        -WorkingDirectory $Root -PassThru
    $pids.Add([string]$w.Id)
    Write-Host "started $($p.Name) on :$($p.Port) (window $($w.Id))"
    # The orchestrator and workbench need the services up first; a short pause keeps the windows in order.
    Start-Sleep -Milliseconds 300
}
New-Item -ItemType Directory -Force (Split-Path $PidFile) | Out-Null
Set-Content -Path $PidFile -Value $pids -Encoding ascii

# ------------------------------------------------------------------ wait for health

$failed = 0
foreach ($p in $procs) {
    $ok = $false
    $deadline = (Get-Date).AddSeconds(90)  # policy-rag loads the embedding model first
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest -Uri $p.Health -UseBasicParsing -TimeoutSec 3 | Out-Null
            $ok = $true
            break
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if ($ok) {
        Write-Host ("ok    {0,-13} {1}" -f $p.Name, $p.Health) -ForegroundColor Green
    } else {
        Write-Host ("FAIL  {0,-13} no answer from {1}: look at its window" -f $p.Name, $p.Health) -ForegroundColor Red
        $failed++
    }
}

if ($failed -gt 0) { exit 1 }
Write-Host ""
Write-Host "Workbench: http://localhost:8501  (sign in as alice to analyze and decide; ada to see the audit trail)"
Write-Host "Swagger:   http://localhost:8000/docs"
Write-Host "Stop all:  powershell -ExecutionPolicy Bypass -File scripts/dev.ps1 -Stop"

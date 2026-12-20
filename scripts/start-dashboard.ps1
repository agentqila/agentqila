# Start the AgentQila dashboard on port 8741.
# Loads CC_METRICS_DSN and other settings from .env (or .env.local, which wins) at the repo root (both git-ignored).
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env.local"
if (-not (Test-Path $envFile)) { $envFile = Join-Path $root ".env" }
if (Test-Path $envFile) {
    Get-Content $envFile | Where-Object { $_ -match '^\s*[^#\s][^=]*=' } | ForEach-Object {
        $name, $value = $_ -split '=', 2
        [Environment]::SetEnvironmentVariable($name.Trim(), $value.Trim(), 'Process')
    }
} else {
    Write-Warning "Neither .env.local nor .env found - the dashboard will run without a database"
}
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Project Python environment missing: $python"
}
Push-Location (Join-Path $root "python")
try {
    & $python -c "import sys; sys.argv = ['cc-dashboard', '--port', '8741']; from context_compiler.dashboard import main; main()"
} finally {
    Pop-Location
}

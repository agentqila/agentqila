<#
Starts the SECOND, isolated dashboard for the agent-eval demo on http://127.0.0.1:8743 against the dedicated
database cc_agent_demo on the local Postgres (created on first run, schema only). Never uses ccdb or ports 8741/8760.

  ./demo/agent_eval_demo/start_demo_dashboard.ps1            # start
  ./demo/agent_eval_demo/start_demo_dashboard.ps1 -Stop      # stop (database is kept)

Postgres credentials are taken from CC_METRICS_DSN in -EnvFile with only the database name replaced; nothing is printed.
#>
param(
  [string]$Python = 'C:/Python312/python.exe',
  [string]$EnvFile = 'C:/contextcompiler/.env.local',
  [int]$Port = 8743,
  [switch]$Stop
)
$ErrorActionPreference = 'Stop'
if ($Port -in 8741, 8760) { throw "Refusing live port $Port" }
$root = Resolve-Path (Join-Path $PSScriptRoot '../..')
Set-Location $root
$env:PYTHONPATH = "$root;$root/python"
$cmd = if ($Stop) { 'stop' } else { 'start' }
& $Python -m demo.agent_eval_demo.stack $cmd --port $Port --env-file $EnvFile
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

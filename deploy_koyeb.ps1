# Deploys this folder to Koyeb via CLI (works even if the web dashboard hangs).
# Run in an interactive PowerShell:  .\deploy_koyeb.ps1
$ErrorActionPreference = 'Stop'

$cliDir = Join-Path $env:TEMP 'koyeb-cli'
$cli = Join-Path $cliDir 'koyeb.exe'

if (-not (Test-Path $cli)) {
    Write-Host 'Downloading Koyeb CLI...'
    $zip = Join-Path $env:TEMP 'koyeb-cli.zip'
    Invoke-WebRequest -Uri 'https://github.com/koyeb/koyeb-cli/releases/download/v5.13.0/koyeb-cli_5.13.0_windows_amd64.zip' -OutFile $zip -UseBasicParsing
    Expand-Archive -Force -Path $zip -DestinationPath $cliDir
}

# Browser-based login (requires interactive terminal)
& $cli login

# Read env vars from .env (the file is never uploaded)
$values = @{}
foreach ($line in Get-Content .env) {
    if ($line -match '^\s*([A-Z_]+)=(.*)$') { $values[$Matches[1]] = $Matches[2] }
}

# Create app if it does not exist yet
& $cli apps create mogilev-bot 2>$null | Out-Null

$deployArgs = @(
    'deploy', '.', 'mogilev-bot/mogilev-events-bot',
    '--type', 'worker',
    '--archive-builder', 'docker',
    '--regions', 'fra',
    '--wait'
)
foreach ($key in @('BOT_TOKEN','TARGET_CHAT_ID','POLL_MINUTES','DIGEST_HOUR','DIGEST_MINUTE','LOOKAHEAD_DAYS','TOUR_POLL_MINUTES','TOUR_DEFAULT_MODE','TOUR_VERIFY_SALES','TOUR_VERIFY_OTHERS','TOUR_VERIFY_LIMIT')) {
    if ($values.ContainsKey($key)) { $deployArgs += @('--env', "$key=$($values[$key])") }
}

Write-Host 'Deploying...'
& $cli @deployArgs

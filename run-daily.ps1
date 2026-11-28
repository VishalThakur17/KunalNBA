$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
python nba_report.py --send *>> "$PSScriptRoot\daily.log"
exit $LASTEXITCODE

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'
Remove-Item Env:SESSION_PERSIST -ErrorAction SilentlyContinue
Set-Location 'C:\Users\Thinkbook16pro\Desktop\super agent'

function Run-One([string]$label, [string[]]$argv) {
  & python @argv 2>&1 | ForEach-Object { $_ }
  Write-Output "===== END $label exit=$LASTEXITCODE ====="
}

Run-One 'verify_sessions' @('scripts\verify_sessions.py')
Run-One 'verify_e2e_mock' @('scripts\verify_e2e.py','--mode','mock')
Run-One 'verify_ask' @('scripts\verify_ask.py')
Run-One 'verify_subagents' @('scripts\verify_subagents.py')
Run-One 'verify_cordis' @('scripts\verify_cordis.py')
Write-Output 'ALL SCRIPTS DONE'

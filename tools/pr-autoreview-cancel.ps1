# Stop a running review of one PR: pr-autoreview-cancel.ps1 <PR url>. Prints stopped|not-running.
# PrAutoReview: marks the PR cancelled (pr-autoreview.ps1 then logs it, no backoff entry) and kills the recipe's process tree.
# PrReviewWatch: kills the pid it recorded in pr-review.json.
param([Parameter(Mandatory)][string]$Url)
$ErrorActionPreference = 'Continue'
$m = [regex]::Match($Url, '^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$'); if (-not $m.Success) { 'bad url'; exit 2 }
$repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
$st = Join-Path (Split-Path $PSScriptRoot -Parent) 'state'; $dir = Join-Path $st 'pr-autoreview'
$logf = Join-Path $st 'pr-autoreview-cancel.log'
function Write-CancelLog([string]$Msg) { try { Add-Content $logf "$(Get-Date -Format s) $Url : $Msg" -Encoding utf8 -ErrorAction Stop } catch { Write-Warning "log write failed: $($_.Exception.Message): $Msg" } }
$pat = '\\' + [regex]::Escape($repo) + '\\\.worktrees\\pr-autoreview-' + $n + '(\s|"|$)'
try { $hit = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction Stop | Where-Object { $_.CommandLine -match 'pr-autoreview-recipe\.ps1' -and $_.CommandLine -match $pat }) }
catch { Write-CancelLog "process list failed: $($_.Exception.Message)"; 'error: process list failed'; exit 3 }   # not "not-running": we could not look
if ($hit.Count) {
  try { Set-Content (Join-Path $dir "cancel-$repo-$n") (Get-Date -Format s) -ErrorAction Stop } catch { Write-CancelLog "cancel marker not written: $($_.Exception.Message)" }   # without it pr-autoreview.ps1 records a backoff entry; the kill below still proceeds
  foreach ($p in $hit) { & taskkill /PID $p.ProcessId /T /F | Out-Null; if ($LASTEXITCODE -ne 0) { Write-CancelLog "taskkill $($p.ProcessId) exit $LASTEXITCODE (process may already be gone)" } }
  'stopped'; exit 0
}
$of = Join-Path $st 'pr-review.json'
if (Test-Path $of) { try {
  $running = (Get-Content $of -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop).running
  $run = @(if ($running) { $running.PSObject.Properties }) | Where-Object { $_.Name -eq $Url -or $_.Name -like "*/$repo/pull/$n" }
  foreach ($r in $run) { if (Get-Process -Id $r.Value.pid -ErrorAction SilentlyContinue) { & taskkill /PID $r.Value.pid /T /F | Out-Null; if ($LASTEXITCODE -ne 0) { Write-CancelLog "taskkill $($r.Value.pid) exit $LASTEXITCODE"; 'error: taskkill failed'; exit 3 }; 'stopped'; exit 0 } }   # Get-Process: a pid that is gone just means not running
} catch { Write-CancelLog "pr-review.json unreadable: $($_.Exception.Message)"; 'error: pr-review.json unreadable'; exit 3 } }
'not-running'

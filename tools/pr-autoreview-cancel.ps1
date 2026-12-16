# Stop a running review of one PR: pr-autoreview-cancel.ps1 <PR url>. Prints stopped|not-running.
# PrAutoReview: marks the PR cancelled (pr-autoreview.ps1 then logs it, no backoff entry) and kills the recipe's process tree.
# PrReviewWatch: kills the pid it recorded in pr-review.json.
param([Parameter(Mandatory)][string]$Url)
$ErrorActionPreference = 'Continue'
$m = [regex]::Match($Url, '^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)$'); if (-not $m.Success) { 'bad url'; exit 2 }
$repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
$st = Join-Path (Split-Path $PSScriptRoot -Parent) 'state'; $dir = Join-Path $st 'pr-autoreview'
$pat = '\\' + [regex]::Escape($repo) + '\\\.worktrees\\pr-autoreview-' + $n + '(\s|"|$)'
$hit = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -match 'pr-autoreview-recipe\.ps1' -and $_.CommandLine -match $pat })
if ($hit.Count) {
  Set-Content (Join-Path $dir "cancel-$repo-$n") (Get-Date -Format s)
  foreach ($p in $hit) { taskkill /PID $p.ProcessId /T /F | Out-Null }
  'stopped'; exit 0
}
$of = Join-Path $st 'pr-review.json'
if (Test-Path $of) { try {
  $run = (Get-Content $of -Raw -Encoding utf8 | ConvertFrom-Json).running.PSObject.Properties | Where-Object { $_.Name -eq $Url -or $_.Name -like "*/$repo/pull/$n" }
  foreach ($r in $run) { if (Get-Process -Id $r.Value.pid -ErrorAction SilentlyContinue) { taskkill /PID $r.Value.pid /T /F | Out-Null; 'stopped'; exit 0 } }
} catch { } }
'not-running'

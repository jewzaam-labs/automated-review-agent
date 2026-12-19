# Snapshot of everything !prs and !reviews show, rewritten every minute (task PrSnapshot) so the Discord commands read a file instead of fetching live.
# state\pr-snapshot.json: { t, requested[], own[], ownRequested[], reviews{url:{head,list[{sha,clean}]}}, origin{url:{thread,name}}, host }
# Per-PR details (head, agent reviews, origin) are reused while the PR's updatedAt is unchanged. The router falls back to live fetching when this file is stale (> 5 min).
# A failed per-PR lookup (gh, pr-origin.py) leaves that key unset (logged), so the next run retries it; it is never stored as an empty answer.
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent; $out = Join-Path $root 'state\pr-snapshot.json'
. (Join-Path $PSScriptRoot 'git-lib.ps1')
. (Join-Path $PSScriptRoot 'paths.ps1')
function Log-Snap([string]$m) { try { Add-Content (Join-Path $root 'state\pr-snapshot.log') ("{0} {1}" -f (Get-Date -Format s), $m) } catch { } }   # lint-ok: last resort, nowhere else to report a log failure
$lock = $null; try { $lock = [IO.File]::Open((Join-Path $root 'state\pr-snapshot.lock'), 'OpenOrCreate', 'ReadWrite', 'None') } catch { Log-Snap "lock not taken (another run holds it, or: $($_.Exception.Message))"; exit 0 }
$fields = 'url,title,repository,isDraft,updatedAt,createdAt'
$script:searchFailed = $false
function Search([string[]]$a) {
  $o = @(Invoke-TimedJson gh (@('search', 'prs') + $a + @('--state=open', '--limit=100', '--json', $fields)) 60)
  if ($global:TimedExit -ne 0) { $script:searchFailed = $true; Log-Snap ("gh search failed (exit {0}) ({1}): {2}" -f $global:TimedExit, ($a -join ' '), $global:TimedErr); return @() }
  $o | % { $_ }
}
$requested = Search '--review-requested=jewzaam','--owner=jewzaam','--owner=jewzaam-labs'
$own = Search '--author=thelenorith','--owner=jewzaam','--owner=jewzaam-labs','--owner=thelenorith'
$ownRequested = Search '--review-requested=jewzaam','--owner=jewzaam','--owner=jewzaam-labs','--owner=thelenorith'
# a failed search must not become a fresh, empty snapshot: keep the old file (its timestamp lets consumers see it is stale)
if ($script:searchFailed) { $lock.Dispose(); exit 1 }
$old = $null; if (Test-Path $out) { try { $old = Get-Content $out -Raw -Encoding utf8 | ConvertFrom-Json } catch { Log-Snap "old snapshot unreadable, rebuilding every PR from scratch (it is replaced atomically): $($_.Exception.Message)" } }
$reviews = [ordered]@{}; $origin = [ordered]@{}
$all = @($requested) + @($own) | Sort-Object url -Unique
foreach ($p in $all) {
  $u = $p.url
  $m = [regex]::Match($u, '^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$'); if (-not $m.Success) { Log-Snap "skipping PR with unexpected url: $u"; continue }
  $base = "repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)"
  if ($old -and $old.version -eq 3 -and $old.reviews.$u -and $old.origin.PSObject.Properties[$u] -and $old.details.$u -eq $p.updatedAt) {
    # the cached entry is reused, but the conflict state moves without updatedAt moving: re-read it (one call); when that fails, drop the entry so the next run rebuilds it
    $cj = Invoke-TimedJson gh @('api', $base) 30
    if ($global:TimedExit -ne 0 -or -not $cj) { Log-Snap "gh api $u failed (exit $global:TimedExit), conflict state not refreshed, retried next run: $global:TimedErr"; continue }
    $reviews[$u] = $old.reviews.$u; $origin[$u] = $old.origin.$u; $reviews[$u].conflict = ($cj.mergeable_state -eq 'dirty'); continue
  }
  $pj = Invoke-TimedJson gh @('api', $base) 30
  if ($global:TimedExit -ne 0 -or -not $pj) { Log-Snap "gh api $u failed (exit $global:TimedExit), retried next run: $global:TimedErr"; continue }
  $head = $pj.head.sha; $conflict = ($pj.mergeable_state -eq 'dirty')   # conflict state is as of this refresh (it can change without updatedAt moving)
  $rvj = Invoke-Timed gh @('api', "$base/reviews", '--paginate') 60
  if ($global:TimedExit -ne 0) { Log-Snap "gh api reviews $u failed (exit $global:TimedExit), retried next run: $global:TimedErr"; continue }
  try { $rv = @($rvj | ConvertFrom-Json) | % { $_ } } catch { Log-Snap "reviews of $u not valid JSON, retried next run: $($_.Exception.Message)"; continue }
  $list = @($rv | ? { $_.user.login -eq 'thelenorith' -and $_.body -match 'jewzaam-reviews' -and $_.body -match 'found:' } | % { $f = [regex]::Match($_.body, 'found: ([^)]*)\)').Groups[1].Value; [ordered]@{ sha = $_.commit_id; clean = ($f -notmatch '\d+ (critical|important)') } })
  $ow = @($rv | ? { $_.user.login -eq 'jewzaam' -and $_.state -in 'APPROVED', 'CHANGES_REQUESTED', 'DISMISSED' } | Sort-Object submitted_at | Select-Object -Last 1)   # the code owner's latest verdict (shortcut: not read from CODEOWNERS)
  $owner = if ($ow.Count) { [ordered]@{ state = $ow[0].state; sha = $ow[0].commit_id } } else { $null }
  $reviews[$u] = [ordered]@{ head = $head; conflict = $conflict; list = $list; owner = $owner }
  $oj = Invoke-Timed python @('-I', (Join-Path $PSScriptRoot 'pr-origin.py'), $u, $p.createdAt) 60
  if ($global:TimedExit -ne 0) { Log-Snap "pr-origin.py $u failed (exit $global:TimedExit), retried next run: $global:TimedErr"; continue }
  $o = $null; try { $o = (("" + $oj) -split "\r?\n" | ? { $_ } | Select-Object -Last 1) | ConvertFrom-Json } catch { Log-Snap "pr-origin.py output for $u not valid JSON, retried next run: $($_.Exception.Message)" }
  if (-not $o) { continue }
  $origin[$u] = [ordered]@{ thread = $o.thread; name = $o.name }
}
$details = [ordered]@{}; foreach ($p in $all) { $details[$p.url] = $p.updatedAt }
$hr = Invoke-Timed powershell @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $Paths.SourceRoot 'discord-router\scripts\reviews-report.ps1')) 120
# a failed report must not become an empty host section: keep the old file, like a failed search
if ($global:TimedExit -ne 0) { Log-Snap "reviews-report.ps1 failed (exit $global:TimedExit), snapshot not rewritten: $global:TimedErr"; $lock.Dispose(); exit 1 }
$host_ = (("" + $hr) -split "\r?\n") -join "`n"
# PR state for every PR the report mentions (finished reviews may be on merged or closed PRs): open (it is in the searches), else merged/closed, which never changes so it is cached for good
$states = [ordered]@{}; $openSet = @{}; foreach ($p in $all) { $openSet[$p.url] = $true }
foreach ($l in ($host_ -split "`n")) {
  $mu = [regex]::Match($l, '\(<(https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+))>\)'); if (-not $mu.Success) { continue }
  $u = $mu.Groups[1].Value; if ($states.Contains($u)) { continue }
  if ($openSet[$u]) { $states[$u] = 'open'; continue }
  $prev = if ($old -and $old.states) { $old.states.$u } else { $null }
  if ($prev -eq 'merged' -or $prev -eq 'closed') { $states[$u] = $prev; continue }
  $pj = Invoke-TimedJson gh @('api', "repos/$($mu.Groups[2].Value)/$($mu.Groups[3].Value)/pulls/$($mu.Groups[4].Value)") 30
  if ($global:TimedExit -ne 0 -or -not $pj) { Log-Snap "gh api state of $u failed (exit $global:TimedExit), left unset, retried next run: $global:TimedErr"; continue }
  $states[$u] = if ($pj.merged_at) { 'merged' } elseif ($pj.state -eq 'closed') { 'closed' } else { 'open' }
}
$snap = [ordered]@{ version = 3; t = (Get-Date).ToUniversalTime().ToString('o'); requested = $requested; own = $own; ownRequested = $ownRequested; reviews = $reviews; origin = $origin; details = $details; states = $states; host = $host_ }
$tmp = "$out.tmp"
try { [IO.File]::WriteAllText($tmp, ($snap | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding $false)); Move-Item $tmp $out -Force -ErrorAction Stop }
catch { Log-Snap "snapshot write failed: $($_.Exception.Message)"; Remove-Item $tmp -Force -ErrorAction SilentlyContinue; $lock.Dispose(); exit 1 }   # SilentlyContinue: best-effort temp cleanup
$lock.Dispose()

# Snapshot of everything !prs and !reviews show, rewritten every minute (task PrSnapshot) so the Discord commands read a file instead of fetching live.
# state\pr-snapshot.json: { t, requested[], own[], ownRequested[], reviews{url:{head,list[{sha,clean}]}}, origin{url:{thread,name}}, host }
# Per-PR details (head, agent reviews, origin) are reused while the PR's updatedAt is unchanged. The router falls back to live fetching when this file is stale (> 5 min).
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent; $out = Join-Path $root 'state\pr-snapshot.json'
$lock = $null; try { $lock = [IO.File]::Open((Join-Path $root 'state\pr-snapshot.lock'), 'OpenOrCreate', 'ReadWrite', 'None') } catch { exit 0 }
$fields = 'url,title,repository,isDraft,updatedAt,createdAt'
$script:searchFailed = $false
function Search([string[]]$a) {
  $o = gh search prs @a --state=open --limit=100 --json $fields 2>&1
  if ($LASTEXITCODE -ne 0) { $script:searchFailed = $true; Add-Content (Join-Path $root 'state\pr-snapshot.log') ("{0} gh search failed ({1}): {2}" -f (Get-Date -Format s), ($a -join ' '), ($o | Out-String).Trim()); return @() }
  @(($o | ConvertFrom-Json))
}
$requested = Search '--review-requested=jewzaam','--owner=jewzaam','--owner=jewzaam-labs'
$own = Search '--author=thelenorith','--owner=jewzaam','--owner=jewzaam-labs','--owner=thelenorith'
$ownRequested = Search '--review-requested=jewzaam','--owner=jewzaam','--owner=jewzaam-labs','--owner=thelenorith'
# a failed search must not become a fresh, empty snapshot: keep the old file (its timestamp lets consumers see it is stale)
if ($script:searchFailed) { $lock.Dispose(); exit 1 }
$old = $null; if (Test-Path $out) { try { $old = Get-Content $out -Raw -Encoding utf8 | ConvertFrom-Json } catch { } }
$reviews = [ordered]@{}; $origin = [ordered]@{}
$all = @($requested) + @($own) | Sort-Object url -Unique
foreach ($p in $all) {
  $u = $p.url
  if ($old -and $old.version -eq 3 -and $old.reviews.$u -and $old.origin.PSObject.Properties[$u] -and $old.details.$u -eq $p.updatedAt) { $reviews[$u] = $old.reviews.$u; $origin[$u] = $old.origin.$u; continue }
  $m = [regex]::Match($u, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)'); $base = "repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)"
  $pj = gh api $base 2>$null | ConvertFrom-Json; $head = $pj.head.sha; $conflict = ($pj.mergeable_state -eq 'dirty')   # conflict state is as of this refresh (it can change without updatedAt moving)
  $rv = @((gh api "$base/reviews" --paginate 2>$null | ConvertFrom-Json)) | % { $_ }
  $list = @($rv | ? { $_.body -match 'jewzaam-reviews' -and $_.body -match 'found:' } | % { $f = [regex]::Match($_.body, 'found: ([^)]*)\)').Groups[1].Value; [ordered]@{ sha = $_.commit_id; clean = ($f -notmatch '\d+ (critical|important)') } })
  $ow = @($rv | ? { $_.user.login -eq 'jewzaam' -and $_.state -in 'APPROVED', 'CHANGES_REQUESTED', 'DISMISSED' } | Sort-Object submitted_at | Select-Object -Last 1)   # the code owner's latest verdict (shortcut: not read from CODEOWNERS)
  $owner = if ($ow.Count) { [ordered]@{ state = $ow[0].state; sha = $ow[0].commit_id } } else { $null }
  $reviews[$u] = [ordered]@{ head = $head; conflict = $conflict; list = $list; owner = $owner }
  $o = $null; try { $o = (python -I (Join-Path $PSScriptRoot 'pr-origin.py') $u $p.createdAt | Select-Object -Last 1) | ConvertFrom-Json } catch { }
  $origin[$u] = [ordered]@{ thread = $o.thread; name = $o.name }
}
$details = [ordered]@{}; foreach ($p in $all) { $details[$p.url] = $p.updatedAt }
$host_ = (& powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File 'C:\Users\thele\source\discord-router\scripts\reviews-report.ps1' 2>$null) -join "`n"
# PR state for every PR the report mentions (finished reviews may be on merged or closed PRs): open (it is in the searches), else merged/closed, which never changes so it is cached for good
$states = [ordered]@{}; $openSet = @{}; foreach ($p in $all) { $openSet[$p.url] = $true }
foreach ($l in ($host_ -split "`n")) {
  $mu = [regex]::Match($l, '\(<(https://github\.com/([^/]+)/([^/]+)/pull/(\d+))>\)'); if (-not $mu.Success) { continue }
  $u = $mu.Groups[1].Value; if ($states.Contains($u)) { continue }
  if ($openSet[$u]) { $states[$u] = 'open'; continue }
  $prev = if ($old -and $old.states) { $old.states.$u } else { $null }
  if ($prev -eq 'merged' -or $prev -eq 'closed') { $states[$u] = $prev; continue }
  $pj = gh api "repos/$($mu.Groups[2].Value)/$($mu.Groups[3].Value)/pulls/$($mu.Groups[4].Value)" 2>$null | ConvertFrom-Json
  $states[$u] = if (-not $pj) { 'open' } elseif ($pj.merged_at) { 'merged' } elseif ($pj.state -eq 'closed') { 'closed' } else { 'open' }
}
$snap = [ordered]@{ version = 3; t = (Get-Date).ToUniversalTime().ToString('o'); requested = $requested; own = $own; ownRequested = $ownRequested; reviews = $reviews; origin = $origin; details = $details; states = $states; host = $host_ }
$tmp = "$out.tmp"; [IO.File]::WriteAllText($tmp, ($snap | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding $false)); Move-Item $tmp $out -Force
$lock.Dispose()

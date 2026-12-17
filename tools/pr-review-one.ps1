# Reviews one PR in a throwaway worktree with the jewzaam-reviews review skill (invoked as a slash command: the skill is user-invocation only,
# so a model session cannot call it), then posts Findings-review.md as one PR comment. Last log line: "Reviewed" or "Unable: <reason>".
param([Parameter(Mandatory)][string]$Url)
$ErrorActionPreference = 'Continue'
$env:REVIEW_ORCHESTRATOR_HARNESS = 'claude'; $env:REVIEW_ORCHESTRATOR_MODEL_DEEP = 'sonnet'; $env:REVIEW_ORCHESTRATOR_MODEL_FOCUSED = 'haiku'   # reviews run on sonnet/haiku only (owner rule 2026-11-26): unset means the harness default, which was opus
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$src = 'C:\Users\thele\source'
. (Join-Path $PSScriptRoot 'git-lib.ps1')
$m = [regex]::Match($Url, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)'); $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
if (@('jewzaam','jewzaam-labs') -notcontains $owner) { "Unable: owner $owner is not in the allowlist (its PR content would reach an agent)"; exit 1 }   # same allowlist as pr-autoreview.ps1
$pr = gh pr view $Url --json baseRefName,headRefOid | ConvertFrom-Json
# HARD CAP, counted on the PR itself (labels review1_done..review3_done, one set per PR, set only by this script, never removed by agents). Every path that reviews a PR comes through here.
$resDir0 = 'C:\Users\thele\source\_claude\state\pr-review\results'; New-Item -ItemType Directory -Force $resDir0 | Out-Null
$rk0 = (("$Url@$($pr.headRefOid)") -replace '[^A-Za-z0-9]+', '-').Trim('-')
if ((gh pr view $Url --json mergeable -q .mergeable 2>$null) -eq 'CONFLICTING') { "Unable: PR conflicts with its base branch; resolve first, no review round spent"; exit 0 }   # conflicts first, reviews later
$prLabels = @(gh pr view $Url --json labels 2>$null | ConvertFrom-Json | ForEach-Object { $_.labels.name })
$prRounds = @($prLabels | Where-Object { $_ -cmatch '^review[1-3]_done$' }).Count
if ($prRounds -ge 3) { @{ url = $Url; sha = $pr.headRefOid; status = 'capped'; critical = 0; important = 0; findings = ''; reason = 'review cap (3 rounds) reached' } | ConvertTo-Json | Set-Content (Join-Path $resDir0 "$rk0.json") -Encoding utf8; "Unable: review cap (3 rounds) reached for this PR"; exit 0 }
$clone = Join-Path $src $repo
if (-not (Test-Path "$clone\.git")) { $o = git clone --quiet "git@github.com:$owner/$repo.git" $clone 2>&1 }
if (-not (Test-Path "$clone\.git")) { "Unable: cannot clone $owner/${repo}: " + (($o | Out-String).Trim() -replace '\s+', ' '); exit 1 }
$rem = Get-RepoRemote $clone $owner $repo; if (-not $rem) { "Unable: no remote of $clone points at $owner/$repo"; exit 1 }
$o = git -C $clone fetch --quiet $rem "pull/$n/head" $pr.baseRefName 2>&1
if ($LASTEXITCODE -ne 0) { "Unable: git fetch failed: " + (($o | Out-String).Trim() -replace '\s+', ' '); exit 1 }
. (Join-Path $PSScriptRoot 'board-lib.ps1')
$card = Ensure-PrCard $Url   # the worktree is named card-review-<card> so every session the review starts (host + orchestrator children) is attributed to the card on the cost page
$wt = Join-Path $clone $(if ($card) { ".worktrees\card-review-$card" } else { ".worktrees\pr-review-$n" })
if (-not $card) { Add-Content 'C:\Users\thele\source\_claude\state\board\untracked.log' "$(Get-Date -Format s) review of $Url has no card (add 'Work: thelenorith/work#N' to the PR body)" }
Add-WorktreeExclude $clone
git -C $clone worktree remove --force $wt 2>&1 | Out-Null
$o = git -C $clone worktree add --detach $wt $pr.headRefOid 2>&1
if (-not (Test-Path $wt)) { "Unable: worktree failed: " + (($o | Out-String).Trim() -replace '\s+', ' '); exit 1 }
# The PR is untrusted: its own agent config must not reach the claude sessions below (global rule: strip .claude, .mcp.json, CLAUDE.md, AGENTS.md first).
foreach ($n0 in '.claude','.mcp.json','.claude.json','CLAUDE.md','AGENTS.md') { Remove-Item (Join-Path $wt $n0) -Recurse -Force -ErrorAction SilentlyContinue }
Get-ChildItem $wt -Recurse -Force -File -Include CLAUDE.md,AGENTS.md,.mcp.json -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } | Remove-Item -Force -ErrorAction SilentlyContinue
Get-ChildItem $wt -Recurse -Force -Directory -Filter .claude -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
$guid = if (Test-Path "$wt\docs\c4") { 'read docs/c4/ first' } else { '' }
$env:ORCH_WORKER = '1'
$prompt = "/jewzaam-reviews:review $n --base $rem/$($pr.baseRefName) $guid"
$p = Start-Process $claude -ArgumentList '-p',('"' + $prompt + '"'),'--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $wt -RedirectStandardOutput "$wt\..\pr-review-$n.out" -RedirectStandardError "$wt\..\pr-review-$n.err" -WindowStyle Hidden -PassThru
$null = $p.Handle
if (-not $p.WaitForExit(2400000)) { taskkill /PID $p.Id /T /F | Out-Null; $reason = 'review timed out'; "Unable: review timed out" }
# the skill detaches the orchestrator (python) and the host session exits early: poll for the findings file
$deadline = (Get-Date).AddMinutes(40); $f = $null
while ((Get-Date) -lt $deadline) { $f = Get-ChildItem $wt -Filter 'Findings-review*.md' -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*supplementary*' -and $_.Name -notlike 'Findings-intent*' } | Select-Object -First 1; if ($f -or -not (Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*cli.py*' })) { break }; Start-Sleep 20 }
if (-not $f) { $f = $null }
$fj = Get-ChildItem $wt -Filter 'Findings-review*.json' -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1
if ($f -and $fj) {
  # posted from the structured findings by post-review.py, as the tick does: the model's own text never goes to the PR unfiltered (links and images are an exfiltration channel)
  $pp = Join-Path 'C:\Users\thele\.claude\plugins\marketplaces\jewzaam-reviews-marketplace' 'skills\review\scripts\post-review.py'
  $null = Invoke-Timed python @('-I', $pp, '--pr', $Url, '--commit', $pr.headRefOid, '--findings', $fj.FullName, '--automated', '--submit') 300
  if ($global:TimedExit -eq 0) { "Reviewed" } else { $reason = "post failed (exit $global:TimedExit): $global:TimedErr"; "Unable: $reason" }
} else { if (-not $reason) { $reason = 'no Findings file' }; "Unable: $reason; see $wt\..\pr-review-$n.out" }
# (the full-repo standards audit was removed from the regular workflow, user 2026-11-26; run standards-check.ps1 by hand for a one-off audit)
# result.json for the watchers: counts come from the findings JSON (severity critical|important|suggestion), never from the PR comment text
$resDir = 'C:\Users\thele\source\_claude\state\pr-review\results'; New-Item -ItemType Directory -Force $resDir | Out-Null
$rk = (("$Url@$($pr.headRefOid)") -replace '[^A-Za-z0-9]+', '-').Trim('-')
$res = @{ url = $Url; sha = $pr.headRefOid; status = 'unable'; critical = 0; important = 0; findings = ''; reason = $reason }
if ($f -and $fj) {
  $raw = Get-Content $fj.FullName -Raw -Encoding utf8
  Copy-Item $fj.FullName (Join-Path $resDir "$rk.findings.json") -Force
  $res.status = 'reviewed'; $res.critical = ([regex]::Matches($raw, '"severity"\s*:\s*"critical"')).Count; $res.important = ([regex]::Matches($raw, '"severity"\s*:\s*"important"')).Count
  $res.findings = (Join-Path $resDir "$rk.findings.json")
}
if ($sc -and $sc.status -eq 'checked') { $res.critical += [int]$sc.critical; $res.important += [int]$sc.important; $res.standards = "$($sc.critical) critical / $($sc.important) important"; Copy-Item $sc.json (Join-Path $resDir "$rk.standards.json") -Force } elseif ($sc) { $res.standards = $sc.status }
$res | ConvertTo-Json | Set-Content (Join-Path $resDir "$rk.json") -Encoding utf8
# the round is counted whether the review worked or not (a failing review must not loop forever)
$nr = $prRounds + 1; $lbl = "review${nr}_done"
if ($nr -le 3) {
  gh label create $lbl -R "$owner/$repo" --color 0e8a16 --description "agent review round $nr done on this PR; never removed by agents" --force 2>&1 | Out-Null
  gh api -X POST "repos/$owner/$repo/issues/$n/labels" -f "labels[]=$lbl" 2>&1 | Out-Null   # REST, not `gh pr edit` (its GraphQL path fails on some accounts)
  $have = @(gh api "repos/$owner/$repo/issues/$n/labels" 2>$null | ConvertFrom-Json | ForEach-Object { $_.name })
  Add-Content 'C:\Users\thele\source\_claude\state\board\review-count.log' ("{0} {1} {2} {3}" -f (Get-Date -Format s), $Url, $lbl, $(if ($have -contains $lbl) { 'set' } else { 'FAILED' }))
}
Start-Sleep 2; git -C $clone worktree remove --force $wt 2>&1 | Out-Null

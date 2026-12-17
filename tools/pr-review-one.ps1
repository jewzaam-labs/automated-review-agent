# Reviews one PR in a throwaway worktree with the jewzaam-reviews review skill (invoked as a slash command: the skill is user-invocation only,
# so a model session cannot call it), then posts Findings-review.md as one PR comment. Last log line: "Reviewed" or "Unable: <reason>".
param([Parameter(Mandatory)][string]$Url)
$ErrorActionPreference = 'Continue'
$env:REVIEW_ORCHESTRATOR_HARNESS = 'claude'; $env:REVIEW_ORCHESTRATOR_MODEL_DEEP = 'sonnet'; $env:REVIEW_ORCHESTRATOR_MODEL_FOCUSED = 'haiku'   # reviews run on sonnet/haiku only (owner rule 2026-11-26): unset means the harness default, which was opus
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$src = 'C:\Users\thele\source'
. (Join-Path $PSScriptRoot 'git-lib.ps1')
$logf = Join-Path (Split-Path $PSScriptRoot -Parent) 'state\pr-review-one.log'
function Log-One([string]$msg) { try { Add-Content $logf ("{0} {1} {2}" -f (Get-Date -Format s), $Url, $msg) } catch { [Console]::Error.WriteLine("log write failed: $($_.Exception.Message): $msg") } }   # the log itself is unwritable: stderr is all that is left
$m = [regex]::Match($Url, '^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$'); if (-not $m.Success) { "Unable: not a GitHub PR url"; exit 1 }; $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
if (@('jewzaam','jewzaam-labs') -notcontains $owner) { "Unable: owner $owner is not in the allowlist (its PR content would reach an agent)"; exit 1 }   # same allowlist as pr-autoreview.ps1
$pr = Invoke-TimedJson gh @('pr', 'view', $Url, '--json', 'baseRefName,headRefOid,mergeable,labels') 30
if ($global:TimedExit -ne 0 -or -not $pr) { $x = "gh pr view failed (exit $global:TimedExit): $global:TimedErr"; Log-One $x; "Unable: $x" -replace '\s+', ' '; exit 1 }   # the cap and conflict checks below need this data: unreadable means stop, never an empty count
if ($pr.headRefOid -notmatch '^[0-9a-f]{40}$' -or $pr.baseRefName -notmatch '^[A-Za-z0-9._/-]+$') { Log-One 'unexpected head/base from gh pr view'; "Unable: unexpected head or base ref from gh pr view"; exit 1 }
# HARD CAP, counted on the PR itself (labels review1_done..review3_done, one set per PR, set only by this script, never removed by agents). Every path that reviews a PR comes through here.
$resDir0 = 'C:\Users\thele\source\_claude\state\pr-review\results'
try { New-Item -ItemType Directory -Force $resDir0 -ErrorAction Stop | Out-Null } catch { Log-One "results dir: $($_.Exception.Message)"; "Unable: cannot create $resDir0"; exit 1 }
$rk0 = (("$Url@$($pr.headRefOid)") -replace '[^A-Za-z0-9]+', '-').Trim('-')
if ($pr.mergeable -eq 'CONFLICTING') { "Unable: PR conflicts with its base branch; resolve first, no review round spent"; exit 0 }   # conflicts first, reviews later
$prLabels = @($pr.labels | ForEach-Object { $_.name })
$prRounds = @($prLabels | Where-Object { $_ -cmatch '^review[1-3]_done$' }).Count
if ($prRounds -ge 3) { try { @{ url = $Url; sha = $pr.headRefOid; status = 'capped'; critical = 0; important = 0; findings = ''; reason = 'review cap (3 rounds) reached' } | ConvertTo-Json | Set-Content (Join-Path $resDir0 "$rk0.json") -Encoding utf8 -ErrorAction Stop } catch { Log-One "capped result write failed: $($_.Exception.Message)" }; "Unable: review cap (3 rounds) reached for this PR"; exit 0 }
$clone = Join-Path $src $repo
if (-not (Test-Path "$clone\.git")) { $null = Invoke-Timed git @('clone', '--quiet', "git@github.com:$owner/$repo.git", $clone) 300; $cloneExit = $global:TimedExit; $cloneErr = $global:TimedErr }
if (-not (Test-Path "$clone\.git")) { "Unable: cannot clone $owner/${repo} (exit $cloneExit): " + ($cloneErr -replace '\s+', ' '); exit 1 }
$rem = Get-RepoRemote $clone $owner $repo; if (-not $rem -or $rem -notmatch '^[A-Za-z0-9._-]+$') { "Unable: no remote of $clone points at $owner/$repo"; exit 1 }
$null = Invoke-Timed git @('-C', $clone, 'fetch', '--quiet', $rem, "pull/$n/head", $pr.baseRefName) 300
if ($global:TimedExit -ne 0) { "Unable: git fetch failed (exit $global:TimedExit): " + ($global:TimedErr -replace '\s+', ' '); exit 1 }
. (Join-Path $PSScriptRoot 'board-lib.ps1')
$card = $null; try { $card = Ensure-PrCard $Url } catch { Log-One "no board card (the review goes ahead without one): $($_.Exception.Message)" }
if ($card -and "$card" -notmatch '^\d+$') { Log-One "unexpected card id from Ensure-PrCard: $card"; $card = $null }   # the worktree is named card-review-<card> so every session the review starts (host + orchestrator children) is attributed to the card on the cost page
$wt = Join-Path $clone $(if ($card) { ".worktrees\card-review-$card" } else { ".worktrees\pr-review-$n" })
if (-not $card) { try { Add-Content 'C:\Users\thele\source\_claude\state\board\untracked.log' "$(Get-Date -Format s) review of $Url has no card (add 'Work: thelenorith/work#N' to the PR body)" -ErrorAction Stop } catch { Log-One "untracked.log write failed: $($_.Exception.Message)" } }
Add-WorktreeExclude $clone
$null = Invoke-Timed git @('-C', $clone, 'worktree', 'remove', '--force', $wt) 60   # best-effort: removes a stale worktree of an earlier run, normally there is none
$null = Invoke-Timed git @('-C', $clone, 'worktree', 'add', '--detach', $wt, $pr.headRefOid) 120
if ($global:TimedExit -ne 0 -or -not (Test-Path $wt)) { "Unable: worktree failed (exit $global:TimedExit): " + ($global:TimedErr -replace '\s+', ' '); exit 1 }
# The PR is untrusted: its own agent config must not reach the claude sessions below (global rule: strip .claude, .mcp.json, CLAUDE.md, AGENTS.md first).
# a strip that fails must stop the review (fail closed): the untrusted config would reach the claude sessions
try {
  foreach ($n0 in '.claude','.mcp.json','.claude.json','CLAUDE.md','AGENTS.md') { $x = Join-Path $wt $n0; if (Test-Path $x) { Remove-Item $x -Recurse -Force -ErrorAction Stop } }
  @(Get-ChildItem $wt -Recurse -Force -File -Include CLAUDE.md,AGENTS.md,.mcp.json -ErrorAction Stop | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' }) | ForEach-Object { Remove-Item $_.FullName -Force -ErrorAction Stop }
  @(Get-ChildItem $wt -Recurse -Force -Directory -Filter .claude -ErrorAction Stop | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } | Sort-Object { $_.FullName.Length } -Descending) | ForEach-Object { if (Test-Path $_.FullName) { Remove-Item $_.FullName -Recurse -Force -ErrorAction Stop } }
} catch {
  Log-One "strip of agent config failed: $($_.Exception.Message)"; "Unable: cannot strip the PR's agent config from the worktree: $($_.Exception.Message)"
  $null = Invoke-Timed git @('-C', $clone, 'worktree', 'remove', '--force', $wt) 60; if ($global:TimedExit -ne 0) { Log-One "worktree cleanup failed (exit $global:TimedExit): $global:TimedErr" }
  exit 1
}
$guid = if (Test-Path "$wt\docs\c4") { 'read docs/c4/ first' } else { '' }
$env:ORCH_WORKER = '1'
$prompt = "/jewzaam-reviews:review $n --base $rem/$($pr.baseRefName) $guid"
$t0 = Get-Date
$p = Start-Process $claude -ArgumentList '-p',('"' + $prompt + '"'),'--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $wt -RedirectStandardOutput "$wt\..\pr-review-$n.out" -RedirectStandardError "$wt\..\pr-review-$n.err" -WindowStyle Hidden -PassThru
$null = $p.Handle
if (-not $p.WaitForExit(2400000)) { taskkill /PID $p.Id /T /F 2>&1 | Out-Null; $reason = 'review timed out'; "Unable: review timed out" }
# the skill detaches the orchestrator (python) and the host session exits early: poll for the findings file
$deadline = (Get-Date).AddMinutes(40); $f = $null
while ((Get-Date) -lt $deadline) { $f = Get-ChildItem $wt -Filter 'Findings-review*.md' | Where-Object { $_.Name -notlike '*supplementary*' -and $_.Name -notlike 'Findings-intent*' } | Select-Object -First 1
  # shortcut: scoped to this run by '--pr <n>' in the command line and a start time after ours, not by worktree path (the detached cli.py gets the repo from its cwd); upgrade if two PRs with the same number are reviewed at once
  $running = $true; try { $running = [bool](Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction Stop | Where-Object { $_.CommandLine -like '*cli.py*' -and $_.CommandLine -match "--pr $n(\s|$)" -and $_.CreationDate -ge $t0 }) } catch { Log-One "process query failed, assuming the review still runs: $($_.Exception.Message)" }
  if ($f -or -not $running) { break }; Start-Sleep 20 }
if (-not $f) { $f = $null }
$fj = Get-ChildItem $wt -Filter 'Findings-review*.json' | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1
if ($f -and $fj) {
  # posted from the structured findings by post-review.py, as the tick does: the model's own text never goes to the PR unfiltered (links and images are an exfiltration channel)
  $pp = Join-Path 'C:\Users\thele\.claude\plugins\marketplaces\jewzaam-reviews-marketplace' 'skills\review\scripts\post-review.py'
  $null = Invoke-Timed python @('-I', $pp, '--pr', $Url, '--commit', $pr.headRefOid, '--findings', $fj.FullName, '--automated', '--submit') 300
  if ($global:TimedExit -eq 0) { "Reviewed" } else { $reason = "post failed (exit $global:TimedExit): $global:TimedErr"; "Unable: $reason" }
} else { if (-not $reason) { $reason = 'no Findings file' }; "Unable: $reason; see $wt\..\pr-review-$n.out" }
# (the full-repo standards audit was removed from the regular workflow, user 2026-11-26; run standards-check.ps1 by hand for a one-off audit)
# result.json for the watchers: counts come from the findings JSON (severity critical|important|suggestion), never from the PR comment text
$resDir = 'C:\Users\thele\source\_claude\state\pr-review\results'; try { New-Item -ItemType Directory -Force $resDir -ErrorAction Stop | Out-Null } catch { Log-One "results dir: $($_.Exception.Message)" }
$rk = (("$Url@$($pr.headRefOid)") -replace '[^A-Za-z0-9]+', '-').Trim('-')
$res = @{ url = $Url; sha = $pr.headRefOid; status = 'unable'; critical = 0; important = 0; findings = ''; reason = $reason }
if ($f -and $fj) {
  try {
    $raw = Get-Content $fj.FullName -Raw -Encoding utf8 -ErrorAction Stop
    Copy-Item $fj.FullName (Join-Path $resDir "$rk.findings.json") -Force -ErrorAction Stop
    $res.status = 'reviewed'; $res.critical = ([regex]::Matches($raw, '"severity"\s*:\s*"critical"')).Count; $res.important = ([regex]::Matches($raw, '"severity"\s*:\s*"important"')).Count
    $res.findings = (Join-Path $resDir "$rk.findings.json")
  } catch { Log-One "findings copy failed: $($_.Exception.Message)"; $res.reason = "findings copy failed: $($_.Exception.Message)" }
}
if ($sc -and $sc.status -eq 'checked') { $res.critical += [int]$sc.critical; $res.important += [int]$sc.important; $res.standards = "$($sc.critical) critical / $($sc.important) important"; Copy-Item $sc.json (Join-Path $resDir "$rk.standards.json") -Force } elseif ($sc) { $res.standards = $sc.status }
$failed = $false
try { $res | ConvertTo-Json | Set-Content (Join-Path $resDir "$rk.json") -Encoding utf8 -ErrorAction Stop } catch { Log-One "result write failed: $($_.Exception.Message)"; $failed = $true }
# the round is counted whether the review worked or not (a failing review must not loop forever)
$nr = $prRounds + 1; $lbl = "review${nr}_done"
if ($nr -le 3) {
  $null = Invoke-Timed gh @('label', 'create', $lbl, '-R', "$owner/$repo", '--color', '0e8a16', '--description', "agent review round $nr done on this PR; never removed by agents", '--force') 30
  if ($global:TimedExit -ne 0) { Log-One "label create $lbl failed (exit $global:TimedExit): $global:TimedErr" }
  $null = Invoke-Timed gh @('api', '-X', 'POST', "repos/$owner/$repo/issues/$n/labels", '-f', "labels[]=$lbl") 30   # REST, not `gh pr edit` (its GraphQL path fails on some accounts)
  if ($global:TimedExit -ne 0) { Log-One "label post $lbl failed (exit $global:TimedExit): $global:TimedErr" }
  $have = @(Invoke-TimedJson gh @('api', "repos/$owner/$repo/issues/$n/labels") 30 | ForEach-Object { $_.name })
  if ($global:TimedExit -ne 0) { Log-One "label read-back failed (exit $global:TimedExit): $global:TimedErr"; $have = @() }
  $set = ($have -contains $lbl); if (-not $set) { $failed = $true }   # the round was not counted: the cap is not enforced for this PR, so exit non-zero
  try { Add-Content 'C:\Users\thele\source\_claude\state\board\review-count.log' ("{0} {1} {2} {3}" -f (Get-Date -Format s), $Url, $lbl, $(if ($set) { 'set' } else { 'FAILED' })) -ErrorAction Stop } catch { Log-One "review-count.log write failed: $($_.Exception.Message)" }
}
Start-Sleep 2
$null = Invoke-Timed git @('-C', $clone, 'worktree', 'remove', '--force', $wt) 60
if ($global:TimedExit -ne 0) { Log-One "worktree cleanup failed (exit $global:TimedExit): $global:TimedErr" }   # the review is already posted: a locked file on Windows must not turn it into a failure
if ($failed) { exit 1 }

# PR autoreview tick (host-side port of jewzaam/openshell-sandbox scripts/pr-autoreview.py; no sandbox). Task PrAutoReview, every 10 min.
# Detect: open non-draft PRs where Reviewer (jewzaam) is asked to review, inside the allowlist. Done: the gh user (thelenorith) already has a
# review on the PR head commit. Run: worktree at the head + pr-autoreview-recipe.ps1. Post: post-review.py --automated --submit, success only when
# GitHub shows the review at the head. Failures back off 15m, 1h, 4h, 24h. One PR per tick; a lock stops overlapping ticks.
# Each review holds a per-PR lock (lock-<repo>-<n>), so a tick never starts one already running. -Pr takes no global lock: it runs beside the tick (the one-review-per-tick limit), which is how !reviews' Start now works. pr-autoreview-cancel.ps1 stops a running review.
# Only repos with an active workflow named `automated-review`, or PRs carrying the label `automated-review`, are picked up. -Pr <url> reviews one PR now (ignores the request/backoff and the workflow gate, still needs the allowlist); -DryRun lists what would run.
param([string]$Pr = '', [switch]$DryRun)
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent; $dir = Join-Path $root 'state\pr-autoreview'; New-Item -ItemType Directory -Force $dir | Out-Null
. (Join-Path $PSScriptRoot 'board-lib.ps1'); if (-not $DryRun -and (Limit-Active)) { exit 0 }
. (Join-Path $PSScriptRoot 'git-lib.ps1')
$cfg = @{ reviewer = 'jewzaam'; owners = @('jewzaam', 'jewzaam-labs') }
$cf = Join-Path $dir 'config.json'; if (Test-Path $cf) { try { $j = Get-Content $cf -Raw -Encoding utf8 | ConvertFrom-Json; if ($j.reviewer) { $cfg.reviewer = $j.reviewer }; if ($j.owners) { $cfg.owners = @($j.owners) } } catch { } }
# Parallel reviews (user 2026-12-16: "bump to 4", 2026-12-17: "drop to 3" (four at once doubled review time, CPU at 100%); one review is ~440 MB and almost no CPU, so the machine takes several): the task runs a new
# tick every minute (MultipleInstances = Parallel) and each tick holds one of $MaxParallel slot locks for its whole run, reviewing one PR.
# A tick that finds every slot taken exits at once. The per-PR lock below keeps two ticks off the same PR. -Pr runs beside them, unlimited.
$MaxParallel = 3
$lock = $null
if (-not $Pr) {
  foreach ($i in 1..$MaxParallel) { try { $lock = [IO.File]::Open((Join-Path $dir "slot-$i"), 'OpenOrCreate', 'ReadWrite', 'None'); break } catch { } }
  if (-not $lock) { exit 0 }
}
$sf = Join-Path $dir 'state.json'; $st = @{}
if (Test-Path $sf) { try { (Get-Content $sf -Raw -Encoding utf8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $st[$_.Name] = $_.Value } } catch { Add-Content (Join-Path $dir 'tick.log') ("{0} state.json unreadable at start, backoff ignored this tick: {1}" -f (Get-Date -Format s), $_.Exception.Message) } }
# re-read before writing: a -Pr run beside the tick may have changed other keys meanwhile
function Save-State([string]$key, $val) {
  $cur = @{}; $readOk = $true
  if (Test-Path $sf) { try { (Get-Content $sf -Raw -Encoding utf8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cur[$_.Name] = $_.Value } } catch { $readOk = $false; Log "state.json unreadable, NOT overwritten (every PR's backoff would be lost): $($_.Exception.Message)" } }
  if (-not $readOk) { return }
  if (Test-Path $sf) { Copy-Item $sf "$sf.bak" -Force -ErrorAction SilentlyContinue }
  if ($null -eq $val) { $cur.Remove($key) } else { $cur[$key] = $val }
  $cur | ConvertTo-Json -Depth 4 | Set-Content $sf -Encoding utf8
}
function Log([string]$m) { Add-Content (Join-Path $dir 'tick.log') ("{0} {1}" -f (Get-Date -Format s), $m); Write-Output $m }
$me = (Invoke-Timed gh @("api","user","-q",".login") 60).Trim()
if (-not $me) { Log 'no gh login'; exit 1 }
# A commit status on the PR head tells the board (discord-agent-hub) a review is running: GitHub has no other signal while the recipe works
# (the automated-review check only runs after a review is posted). pending = running, success = posted, error = failed or cancelled.
# Best effort: a failure here never stops a review. A crashed tick leaves pending behind; the board ignores one older than 2 h.
function Set-ReviewStatus([string]$o, [string]$r, [string]$sha, [string]$state, [string]$desc) {
  try { $null = Invoke-Timed gh @("api","-X","POST","repos/$o/$r/statuses/$sha","-f","state=$state","-f","context=automated-review/running","-f","description=$desc") 60 } catch { }
}
function Test-Reviewed([string]$url, [string]$sha) {
  $m = [regex]::Match($url, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)')
  $rv = @((Invoke-Timed gh @("api","repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)/reviews","--paginate") 90) | ConvertFrom-Json) | ForEach-Object { $_ }
  [bool]@($rv | Where-Object { $_.user.login -eq $me -and $_.commit_id -eq $sha -and $_.body -match 'jewzaam-reviews' -and $_.state -in 'COMMENTED','CHANGES_REQUESTED','APPROVED','PENDING' }).Count   # only agent reviews count (marker in the body): the fix session also leaves empty-body reply reviews as the same account. PENDING: own draft, submitting it is the person's call
}
# candidates
$urls = @()
# One gh search; a failed search is not an empty result (an outage must not look like "nothing to review"): the tick stops and says so.
function Find-Prs([string[]]$SearchArgs) {
  $r = Invoke-Timed gh (@('search', 'prs') + $SearchArgs + @('--json', 'url')) 90
  if ($global:TimedExit -ne 0) { Log "gh search prs $($SearchArgs -join ' ') failed (exit $global:TimedExit): $global:TimedErr"; exit 1 }
  @($r | ConvertFrom-Json) | ForEach-Object { $_.url }
}
if ($Pr) { $urls = @($Pr) } else {
  # a PR is reviewed when it is READY (not draft): either jewzaam's review is requested, or the gh user authored it (agents mark their PRs ready when their updates are pushed), or dependabot authored it (no reviewer by default: requested below, before the review)
  foreach ($o in $cfg.owners) { foreach ($q in @(@('--review-requested', $cfg.reviewer), @('--author', $me), @('--author', 'app/dependabot'))) { $urls += @(Find-Prs @($q[0],$q[1],"--owner",$o,"--state","open","--draft=false","--archived=false","--limit","100")) } }
}
$dis = @{}   # PRs dismissed from the review lists with the GitHub label `review-dismissed` (hub board, user 2026-12-16): never labelled, never reviewed
if (-not $Pr) { foreach ($o in $cfg.owners) { foreach ($u in @(Find-Prs @("--label","review-dismissed","--owner",$o,"--state","open","--archived=false","--limit","100"))) { $dis[$u] = $true } } }
$lab = @{}   # PRs opted in with the GitHub label `automated-review` (set in the UI or by anyone; removing the label turns it off). No local state.
if (-not $Pr) { foreach ($o in $cfg.owners) { foreach ($u in @(Find-Prs @("--label","automated-review","--owner",$o,"--state","open","--draft=false","--archived=false","--limit","100"))) { $lab[$u] = $true; $urls += $u } } }
$old = @{}; $of = Join-Path $root 'state\pr-review.json'
if (Test-Path $of) { try { (Get-Content $of -Raw -Encoding utf8 | ConvertFrom-Json).reviewed.PSObject.Properties | ForEach-Object { $old[$_.Name] = $true } } catch { } }   # the older own-PR watcher already covered this head
$srt = { if ($_ -match 'github\.com/([^/]+/[^/]+)/pull/(\d+)') { $Matches[1].ToLower() } else { $_ } }, { if ($_ -match '/pull/(\d+)') { [int]$Matches[1] } else { 0 } }
$labRepo = @{}
$hasWf = @{}   # per tick: repo -> has an active `automated-review` workflow
# Label every candidate first (user, 2026-12-16): the review loop below is serial and one review takes ~15 min, so a PR late in the order
# (setup-k3s#145 behind two hub PRs) stayed unlabelled, and the owner could not tell whether a review was coming. Labelling is cheap and idempotent.
if (-not $Pr -and -not $DryRun) {
  foreach ($url in ($urls | Sort-Object -Unique)) {
    $m = [regex]::Match($url, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)'); if (-not $m.Success -or $lab[$url]) { continue }
    $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value; $rk = "$owner/$repo".ToLower()
    if ($cfg.owners -notcontains $owner -or $dis[$url]) { continue }
    if (-not $hasWf.ContainsKey($rk)) {
      $w = Invoke-Timed gh @("api","repos/$owner/$repo/actions/workflows?per_page=100") 60
      $hasWf[$rk] = if ($global:TimedExit -eq 0) { try { [bool]@(($w | ConvertFrom-Json).workflows | Where-Object { $_.state -eq 'active' -and ($_.name -eq 'automated-review' -or $_.path -match '(^|/)automated-review\.ya?ml$') }).Count } catch { $null } } else { $null }
    }
    if (-not $hasWf[$rk]) { continue }
    if (-not $labRepo.ContainsKey($rk)) { $null = Invoke-Timed gh @("label","create","automated-review","-R","$owner/$repo","--color","0e8a16","--description","Opt this PR in to automatic review") 60; $labRepo[$rk] = $true }
    $null = Invoke-Timed gh @("api","-X","POST","repos/$owner/$repo/issues/$n/labels","-f","labels[]=automated-review") 60
    $lab[$url] = $true
  }
}
foreach ($url in ($urls | Sort-Object -Unique | Sort-Object $srt)) {   # per repo, lowest PR number first (user, 2026-12-15); plain string sort put pull/10 before pull/9
  $m = [regex]::Match($url, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)'); if (-not $m.Success) { continue }
  $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
  if ($dis[$url]) { continue }   # dismissed with the review-dismissed label
  if ($cfg.owners -notcontains $owner) { Log "skip $url (owner not in allowlist)"; continue }   # the allowlist bounds what PR content reaches an agent
  # only repos that define the `automated-review` workflow, or PRs labelled `automated-review`, are auto-reviewed (user, 2026-12-15); `-Pr` / !review bypass. API error = skip this tick (fail closed, no backoff).
  if (-not $Pr) {
    $rk = "$owner/$repo".ToLower()
    if (-not $hasWf.ContainsKey($rk)) {
      $w = Invoke-Timed gh @("api","repos/$owner/$repo/actions/workflows?per_page=100") 60   # name is the file path until GitHub has parsed a new workflow, so match both
      $hasWf[$rk] = if ($global:TimedExit -eq 0) { try { [bool]@(($w | ConvertFrom-Json).workflows | Where-Object { $_.state -eq 'active' -and ($_.name -eq 'automated-review' -or $_.path -match '(^|/)automated-review\.ya?ml$') }).Count } catch { $null } } else { $null }
    }
    if ($null -eq $hasWf[$rk] -and -not $lab[$url]) { Log "skip $url (cannot read workflows of $owner/$repo)"; continue }
    if (-not $hasWf[$rk] -and -not $lab[$url]) { continue }
  }
  # label consistency (user, 2026-12-15): a PR in a repo with the workflow carries the `automated-review` label, so "auto-review is on" is visible per PR. Removing it changes nothing here; it is added again next tick.
  if (-not $Pr -and -not $DryRun -and $hasWf[$rk] -and -not $lab[$url]) {
    if (-not $labRepo.ContainsKey($rk)) { $null = Invoke-Timed gh @("label","create","automated-review","-R","$owner/$repo","--color","0e8a16","--description","Opt this PR in to automatic review") 60; $labRepo[$rk] = $true }   # fails quietly when it exists
    $null = Invoke-Timed gh @("api","-X","POST","repos/$owner/$repo/issues/$n/labels","-f","labels[]=automated-review") 60
  }
  $info = (Invoke-Timed gh @("pr","view",$url,"--json","state,isDraft,mergeable,baseRefName,headRefOid,author,reviewRequests") 60) | ConvertFrom-Json
  if (-not $info -or $info.state -ne 'OPEN') { continue }
  if ($info.isDraft -and -not $Pr) { continue }
  $sha = $info.headRefOid; $key = "$url@$sha"
  if ($old[$key] -and -not $Pr) { continue }
  if (Test-Reviewed $url $sha) { continue }
  if (-not $DryRun -and $info.author.login -eq 'app/dependabot' -and -not (@($info.reviewRequests) | Where-Object { $_.login -eq $cfg.reviewer })) { Invoke-Timed gh @("api","-X","POST","repos/$owner/$repo/pulls/$n/requested_reviewers","-f","reviewers[]=$($cfg.reviewer)") 60 | Out-Null; Log "requested $($cfg.reviewer) on $url (dependabot PR)" }   # dependabot PRs have no reviewer; always request ours before the review starts
  if ($info.mergeable -eq 'CONFLICTING' -and -not $Pr) { Log "skip $url (conflicts with base)"; continue }
  $s = $st[$key]; if ($s -and -not $Pr -and [datetime]$s.next -gt (Get-Date)) { continue }
  if ($DryRun) { Log "would review $key"; continue }
  $pl = $null; $plf = Join-Path $dir "lock-$repo-$n"; try { $pl = [IO.File]::Open($plf, 'OpenOrCreate', 'ReadWrite', 'None') } catch { continue }   # already being reviewed
  Log "start $key"
  Set-ReviewStatus $owner $repo $sha 'pending' 'automated review running'
  $clone = Join-Path 'C:\Users\thele\source' $repo
  if (-not (Test-Path "$clone\.git")) { $null = Invoke-Timed git @("clone","--quiet","git@github.com:$owner/$repo.git",$clone) 600; $cloneErr = $global:TimedErr }
  $rem = if (Test-Path "$clone\.git") { Get-RepoRemote $clone $owner $repo } else { $null }
  # https remotes have no credentials here: a repo that is (or turns) private makes the fetch fail on a prompt. SSH always works, so force it.
  if ($rem) { $ru = (Invoke-Timed git @("-C",$clone,"remote","get-url",$rem) 30).Trim(); if ($ru -match '^https://github\.com/(.+?)(\.git)?/?$') { Invoke-Timed git @("-C",$clone,"remote","set-url",$rem,"git@github.com:$($Matches[1]).git") 30 | Out-Null } }
  $err = $null; $cancelled = $false; $wt = Join-Path $clone ".worktrees\pr-autoreview-$n"; $out = Join-Path $dir ("out\{0}-{1}-{2}" -f $repo, $n, $sha.Substring(0,7))
  if (-not $rem) { $err = "cannot clone or find remote for $owner/${repo}: $cloneErr" } else {
    $null = Invoke-Timed git @("-C",$clone,"fetch","--quiet",$rem,"pull/$n/head",$info.baseRefName) 300; if ($global:TimedExit -ne 0) { $err = "git fetch failed or timed out (exit $global:TimedExit): $global:TimedErr" }
    Add-WorktreeExclude $clone
    Invoke-Timed git @("-C",$clone,"worktree","remove","--force",$wt) 60 | Out-Null
    $null = Invoke-Timed git @("-C",$clone,"worktree","add","--detach",$wt,$sha) 120; $wtErr = $global:TimedErr
    if ($err) { } elseif (-not (Test-Path $wt)) { $err = "worktree failed: $wtErr" } else {
      if (Test-Path $out) { Remove-Item $out -Recurse -Force }
      New-Item -ItemType Directory -Force $out | Out-Null
      $prior = Join-Path $out 'prior.json'
      & python -I (Join-Path $PSScriptRoot 'pr-autoreview-threads.py') fetch $url $me $prior 2> "$out.threads.err"   # open finding threads from earlier reviews
      if ($LASTEXITCODE -ne 0) { $err = 'could not read open review threads: ' + ((Get-Content "$out.threads.err" -TotalCount 1 -ErrorAction SilentlyContinue) -join ' ') }
      if (-not $err) {
      $cm = Join-Path $dir "cancel-$repo-$n"; Remove-Item $cm -Force -ErrorAction SilentlyContinue
      $p = Start-Process powershell.exe -ArgumentList '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',(Join-Path $PSScriptRoot 'pr-autoreview-recipe.ps1'),'-Clone',$wt,'-Pr',$n,'-BaseRef',"$rem/$($info.baseRefName)",'-Out',$out,'-Prior',$prior -RedirectStandardOutput "$out.log" -RedirectStandardError "$out.err" -WindowStyle Hidden -PassThru
      $null = $p.Handle
      # stall watchdog, not a blind timeout: a long review is fine while files under -Out or the worktree (.tmp-review) keep changing; kill only after 30 min of no change (hard cap 6 h)
      $t0 = Get-Date
      while (-not $p.WaitForExit(30000)) {
        $last = @($out, "$out.log", "$out.err", "$wt\.tmp-review") | Where-Object { Test-Path $_ } | ForEach-Object { Get-Item $_; Get-ChildItem $_ -Recurse -Force -ErrorAction SilentlyContinue } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        $idle = if ($last) { (Get-Date) - $last.LastWriteTime } else { (Get-Date) - $t0 }
        if ($idle.TotalMinutes -gt 30) { taskkill /PID $p.Id /T /F | Out-Null; $err = 'recipe stalled (no file activity for 30 min)'; break }
        if (((Get-Date) - $t0).TotalHours -gt 6) { taskkill /PID $p.Id /T /F | Out-Null; $err = 'recipe exceeded 6 h cap'; break }
      }
      if (Test-Path $cm) { Remove-Item $cm -Force; $err = 'cancelled by user'; $cancelled = $true }   # written by pr-autoreview-cancel.ps1 before it kills the recipe
      }
      if ($err) { }
      elseif ($p.ExitCode -ne 0) { $err = "recipe failed: " + ((Get-Content (Join-Path $out "recipe.transcript") -Tail 6 -ErrorAction SilentlyContinue) -join " ") }
      else {
        $fj = Get-ChildItem $out -Filter 'Findings-review*.json' | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1
        $pp = Join-Path 'C:\Users\thele\.claude\plugins\marketplaces\jewzaam-reviews-marketplace' 'skills\review\scripts\post-review.py'
        # findings already open in a thread are not posted again; at most one rebuttal per thread, only after an author reply (rules in the python); threads are never resolved here
        $mj = Join-Path $out 'match.json'; $rj = Join-Path $out 'replies.json'
        $global:LASTEXITCODE = 0
        if (Test-Path $mj) { & python -I (Join-Path $PSScriptRoot 'pr-autoreview-threads.py') filter $fj.FullName $mj $prior $rj 2> "$out.filter.err" | Out-File "$out.filter" -Encoding utf8 }
        if ($LASTEXITCODE -ne 0) { $err = 'thread filter failed, nothing posted: ' + ((Get-Content "$out.filter.err" -TotalCount 1 -ErrorAction SilentlyContinue) -join ' ') }
        if (-not $err) {
        Invoke-Timed python @("-I",$pp,"--pr",$url,"--commit",$sha,"--findings",$fj.FullName,"--automated","--submit") 300 | Out-File "$out.post" -Encoding utf8
        if ($global:TimedErr) { Add-Content "$out.post" "stderr: $global:TimedErr" -Encoding utf8 }   # why post-review failed
        if ((Test-Path $rj) -and (Test-Reviewed $url $sha)) {
          $rep = @(Get-Content $rj -Raw -Encoding utf8 | ConvertFrom-Json)
          if ($rep.Count) {
            & python -I (Join-Path $PSScriptRoot 'pr-autoreview-threads.py') reply $url $rj 2> "$out.reply.err" | Out-File "$out.reply" -Encoding utf8
            if ($LASTEXITCODE -eq 0) { Log "rebuttal on $url ($($rep.Count) thread(s)): code owner decides, no further agent reply" } else { Log "rebuttal on $url FAILED: $((Get-Content "$out.reply.err" -TotalCount 1 -ErrorAction SilentlyContinue) -join ' ')" }
          }
        }
        if (-not (Test-Reviewed $url $sha)) { $err = 'post exited but no review at head (see .post)' }   # exit code alone does not count
        }
      }
    }
    Invoke-Timed git @("-C",$clone,"worktree","remove","--force",$wt) 60 | Out-Null
  }
  if ($cancelled) { Log "cancelled $key" }   # no backoff entry: a cancel is not a failure
  elseif ($err) {
    $a = if ($s) { [int]$s.attempts + 1 } else { 1 }; $ix = [Math]::Min($a - 1, 3); $h = (0.25, 1, 4, 24)[$ix]   # backoff 15 min, 1 h, 4 h, then daily
    Save-State $key @{ attempts = $a; next = (Get-Date).AddHours($h).ToString('s'); error = $err }; Log "FAILED $key : $err"
  } else { Save-State $key $null; Log "posted review $key" }
  Set-ReviewStatus $owner $repo $sha $(if ($err) { 'error' } else { 'success' }) $(if ($cancelled) { 'automated review cancelled' } elseif ($err) { 'automated review failed' } else { 'automated review posted' })
  $pl.Dispose(); Remove-Item $plf -Force -ErrorAction SilentlyContinue
  break   # one PR per tick
}
if ($lock) { $lock.Dispose() }

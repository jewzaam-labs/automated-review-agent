# PR autoreview tick (host-side port of jewzaam/openshell-sandbox scripts/pr-autoreview.py; no sandbox). Task PrAutoReview, every 10 min.
# Detect: open non-draft PRs where Reviewer (jewzaam) is asked to review, inside the allowlist. Done: the gh user (thelenorith) already has a
# review on the PR head commit. Run: worktree at the head + pr-autoreview-recipe.ps1. Post: post-review.py --automated --submit, success only when
# GitHub shows the review at the head. Failures back off 15m, 1h, 4h, 24h. One PR per tick; a lock stops overlapping ticks.
# Each review holds a per-PR lock (lock-<repo>-<n>), so a tick never starts one already running. -Pr takes no global lock: it runs beside the tick (the one-review-per-tick limit), which is how !reviews' Start now works. pr-autoreview-cancel.ps1 stops a running review.
# Only repos with an active workflow named `automated-review`, or PRs carrying the label `automated-review`, are picked up. -Pr <url> reviews one PR now (ignores the request/backoff and the workflow gate, still needs the allowlist); -DryRun lists what would run.
param([string]$Pr = '', [switch]$DryRun)
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent; $dir = Join-Path $root 'state\pr-autoreview'; if (-not $DryRun) { New-Item -ItemType Directory -Force $dir | Out-Null }   # a dry run creates nothing
. (Join-Path $PSScriptRoot 'board-lib.ps1'); if (-not $DryRun -and (Limit-Active)) { exit 0 }
. (Join-Path $PSScriptRoot 'git-lib.ps1')
. (Join-Path $PSScriptRoot 'paths.ps1')
function Log([string]$m) { if (-not $DryRun) { Add-Content (Join-Path $dir 'tick.log') ("{0} {1}" -f (Get-Date -Format s), $m) }; Write-Host $m }   # Write-Host, not Write-Output: functions that log must not return the message
# every PR url, from -Pr or from a search, must match this anchored, character-restricted form before any part of it is joined into a path (repo '..' is refused)
$urlRx = '^https://github\.com/([A-Za-z0-9_.-]+)/(?!\.+/)([A-Za-z0-9_.-]+)/pull/(\d+)$'
if ($Pr -and $Pr -notmatch $urlRx) { Write-Host "bad -Pr url: $Pr"; exit 2 }
$cfg = @{ reviewer = 'jewzaam'; owners = @('jewzaam', 'jewzaam-labs') }
# owners is the allowlist of whose PR content may reach an agent: a config that exists but cannot be read stops the tick, it never falls back to the defaults
$cf = Join-Path $dir 'config.json'; if (Test-Path $cf) { try { $j = Get-Content $cf -Raw -Encoding utf8 | ConvertFrom-Json; if ($j.reviewer) { $cfg.reviewer = $j.reviewer }; if ($j.owners) { $cfg.owners = @($j.owners) } } catch { Log "config.json unreadable, tick stopped: $($_.Exception.Message)"; exit 1 } }
# Parallel reviews (user 2026-12-16: "bump to 4", 2026-12-17: "drop to 3" (four at once doubled review time, CPU at 100%); one review is ~440 MB and almost no CPU, so the machine takes several): the task runs a new
# tick every minute (MultipleInstances = Parallel) and each tick holds one of $MaxParallel slot locks for its whole run, reviewing one PR.
# A tick that finds every slot taken exits at once. The per-PR lock below keeps two ticks off the same PR. -Pr runs beside them, unlimited.
$MaxParallel = 3
$lock = $null
if (-not $Pr -and -not $DryRun) {
  foreach ($i in 1..$MaxParallel) { try { $lock = [IO.File]::Open((Join-Path $dir "slot-$i"), 'OpenOrCreate', 'ReadWrite', 'None'); break } catch [IO.IOException] { } }   # lint-ok: a held slot is the normal busy case; any other error propagates
  if (-not $lock) { exit 0 }
}
$sf = Join-Path $dir 'state.json'; $st = @{}
if (Test-Path $sf) { try { (Get-Content $sf -Raw -Encoding utf8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $st[$_.Name] = $_.Value } } catch { Log "state.json unreadable, tick stopped (without the backoff table a failing PR would be re-reviewed every minute): $($_.Exception.Message)"; exit 1 } }
# re-read before writing: a -Pr run beside the tick may have changed other keys meanwhile
function Save-State([string]$key, $val) {
  $cur = @{}; $readOk = $true
  if (Test-Path $sf) { try { (Get-Content $sf -Raw -Encoding utf8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cur[$_.Name] = $_.Value } } catch { $readOk = $false; Log "state.json unreadable, NOT overwritten (every PR's backoff would be lost): $($_.Exception.Message)" } }
  if (-not $readOk) { return }
  if (Test-Path $sf) { Copy-Item $sf "$sf.bak" -Force -ErrorAction SilentlyContinue }
  if ($null -eq $val) { $cur.Remove($key) } else { $cur[$key] = $val }
  [IO.File]::WriteAllText($sf, ($cur | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))
}
$me = (Invoke-Timed gh @("api","user","-q",".login") 60).Trim()
if (-not $me) { Log 'no gh login'; exit 1 }
# A commit status on the PR head tells the board (discord-agent-hub) a review is running: GitHub has no other signal while the recipe works
# (the automated-review check only runs after a review is posted). pending = running, success = posted, error = failed or cancelled.
# Best effort: a failure here never stops a review. A crashed tick leaves pending behind; the board ignores one older than 2 h.
function Set-ReviewStatus([string]$o, [string]$r, [string]$sha, [string]$state, [string]$desc) {
  $null = Invoke-Timed gh @("api","-X","POST","repos/$o/$r/statuses/$sha","-f","state=$state","-f","context=automated-review/running","-f","description=$desc") 60
  if ($global:TimedExit -ne 0) { Log "status $state on $o/$r@$($sha.Substring(0,7)) not set (exit $global:TimedExit): $global:TimedErr" }
}
# $true / $false, or $null when the reviews could not be read: callers must not treat that as "not reviewed yet" (it would post a duplicate review)
function Test-Reviewed([string]$url, [string]$sha) {
  $m = [regex]::Match($url, 'github\.com/([^/]+)/([^/]+)/pull/(\d+)')
  $rv = @(Invoke-TimedJson gh @("api","repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)/reviews","--paginate") 90) | ForEach-Object { $_ }
  if ($global:TimedExit -ne 0) { Log "cannot read reviews of $url (exit $global:TimedExit): $global:TimedErr"; return $null }
  [bool]@($rv | Where-Object { $_.user.login -eq $me -and $_.commit_id -eq $sha -and $_.body -match 'jewzaam-reviews' -and $_.state -in 'COMMENTED','CHANGES_REQUESTED','APPROVED','PENDING' }).Count   # only agent reviews count (marker in the body): the fix session also leaves empty-body reply reviews as the same account. PENDING: own draft, submitting it is the person's call
}
# True / False, or $null when the workflow list could not be read (callers skip the PR this tick, they never treat it as "no workflow")
function Get-HasWorkflow([string]$owner, [string]$repo) {
  # name is the file path until GitHub has parsed a new workflow, so match both
  $w = Invoke-TimedJson gh @("api","repos/$owner/$repo/actions/workflows?per_page=100") 60
  if ($global:TimedExit -ne 0) { Log "cannot read workflows of $owner/${repo} (exit $global:TimedExit): $global:TimedErr"; return $null }
  [bool]@($w.workflows | Where-Object { $_.state -eq 'active' -and ($_.name -eq 'automated-review' -or $_.path -match '(^|/)automated-review\.ya?ml$') }).Count
}
# Add the opt-in label to a PR: create it in the repo first (once per tick); creating an existing label fails, which is fine, anything else is logged
function Add-ReviewLabel([string]$owner, [string]$repo, [string]$n, [string]$rk) {
  if (-not $labRepo.ContainsKey($rk)) {
    $null = Invoke-Timed gh @("label","create","automated-review","-R","$owner/$repo","--color","0e8a16","--description","Opt this PR in to automatic review") 60
    if ($global:TimedExit -ne 0 -and $global:TimedErr -notmatch 'already exists') { Log "label create on $owner/${repo} failed (exit $global:TimedExit): $global:TimedErr" }
    $labRepo[$rk] = $true
  }
  $null = Invoke-Timed gh @("api","-X","POST","repos/$owner/$repo/issues/$n/labels","-f","labels[]=automated-review") 60
  if ($global:TimedExit -ne 0) { Log "label on $owner/$repo#$n failed (exit $global:TimedExit): $global:TimedErr"; return $false }
  $true
}
# candidates
$urls = @()
# One gh search; a failed search is not an empty result (an outage must not look like "nothing to review"): the tick stops and says so.
function Find-Prs([string[]]$SearchArgs) {
  $r = @(Invoke-TimedJson gh (@('search', 'prs') + $SearchArgs + @('--json', 'url')) 90)
  if ($global:TimedExit -ne 0) { Log "gh search prs $($SearchArgs -join ' ') failed (exit $global:TimedExit): $global:TimedErr"; exit 1 }
  $r | ForEach-Object { $_.url }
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
if (Test-Path $of) { try { (Get-Content $of -Raw -Encoding utf8 | ConvertFrom-Json).reviewed.PSObject.Properties | ForEach-Object { $old[$_.Name] = $true } } catch { Log "pr-review.json unreadable, older watcher's heads not skipped: $($_.Exception.Message)" } }   # the older own-PR watcher already covered this head
# Order (user, 2026-12-19): per repo; a GitHub stack stays together, bottom first, by its position IN the stack (PR numbers say nothing about stack order); PRs outside a stack by number.
$stk = @{}
foreach ($rp in @($urls | ForEach-Object { if ($_ -match 'github\.com/([^/]+/[^/]+)/pull/') { $Matches[1].ToLower() } } | Sort-Object -Unique)) {
  $o, $nm = $rp -split '/'
  $g = Invoke-Timed gh @("api","graphql","-f",'query=query($o:String!,$n:String!){repository(owner:$o,name:$n){pullRequests(states:OPEN,first:100){nodes{number stackEntry{position stack{entries(first:50){nodes{pullRequest{number}}}}}}}}}',"-f","o=$o","-f","n=$nm") 60
  if ($global:TimedExit -ne 0) { Log "stack order unavailable for $rp (exit $global:TimedExit): number order"; continue }
  try {
    foreach ($p in @(($g | ConvertFrom-Json).data.repository.pullRequests.nodes)) {
      if (-not $p.stackEntry) { continue }
      $nums = @($p.stackEntry.stack.entries.nodes | ForEach-Object { [int]$_.pullRequest.number })
      $stk["$rp#$($p.number)"] = @{ grp = [int]($nums | Measure-Object -Minimum).Minimum; pos = [int]$p.stackEntry.position }
    }
  } catch { Log "stack order unreadable for $($rp): $($_.Exception.Message)" }
}
function Get-Stk([string]$u, [string]$k) { if ($u -match 'github\.com/([^/]+/[^/]+)/pull/(\d+)') { $e = $stk["$($Matches[1].ToLower())#$($Matches[2])"]; if ($e) { return $e[$k] }; if ($k -eq 'grp') { return [int]$Matches[2] } }; 0 }
$srt = { if ($_ -match 'github\.com/([^/]+/[^/]+)/pull/') { $Matches[1].ToLower() } else { $_ } }, { Get-Stk $_ 'grp' }, { Get-Stk $_ 'pos' }, { if ($_ -match '/pull/(\d+)') { [int]$Matches[1] } else { 0 } }
$labRepo = @{}
$hasWf = @{}   # per tick: repo -> has an active `automated-review` workflow
# Label every candidate first (user, 2026-12-16): the review loop below is serial and one review takes ~15 min, so a PR late in the order
# (setup-k3s#145 behind two hub PRs) stayed unlabelled, and the owner could not tell whether a review was coming. Labelling is cheap and idempotent.
if (-not $Pr -and -not $DryRun) {
  foreach ($url in ($urls | Sort-Object -Unique)) {
    $m = [regex]::Match($url, $urlRx); if (-not $m.Success -or $lab[$url]) { continue }
    $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value; $rk = "$owner/$repo".ToLower()
    if ($cfg.owners -notcontains $owner -or $dis[$url]) { continue }
    if (-not $hasWf.ContainsKey($rk)) {
      $hasWf[$rk] = Get-HasWorkflow $owner $repo
    }
    if (-not $hasWf[$rk]) { continue }
    if (Add-ReviewLabel $owner $repo $n $rk) { $lab[$url] = $true }
  }
}
foreach ($url in ($urls | Sort-Object -Unique | Sort-Object $srt)) {   # per repo, lowest PR number first (user, 2026-12-15); plain string sort put pull/10 before pull/9
  $m = [regex]::Match($url, $urlRx); if (-not $m.Success) { continue }
  $owner = $m.Groups[1].Value; $repo = $m.Groups[2].Value; $n = $m.Groups[3].Value
  if ($dis[$url]) { continue }   # dismissed with the review-dismissed label
  if ($cfg.owners -notcontains $owner) { Log "skip $url (owner not in allowlist)"; continue }   # the allowlist bounds what PR content reaches an agent
  # only repos that define the `automated-review` workflow, or PRs labelled `automated-review`, are auto-reviewed (user, 2026-12-15); `-Pr` / !review bypass. API error = skip this tick (fail closed, no backoff).
  if (-not $Pr) {
    $rk = "$owner/$repo".ToLower()
    if (-not $hasWf.ContainsKey($rk)) {
      $hasWf[$rk] = Get-HasWorkflow $owner $repo
    }
    if ($null -eq $hasWf[$rk] -and -not $lab[$url]) { Log "skip $url (cannot read workflows of $owner/$repo)"; continue }
    if (-not $hasWf[$rk] -and -not $lab[$url]) { continue }
  }
  # label consistency (user, 2026-12-15): a PR in a repo with the workflow carries the `automated-review` label, so "auto-review is on" is visible per PR. Removing it changes nothing here; it is added again next tick.
  if (-not $Pr -and -not $DryRun -and $hasWf[$rk] -and -not $lab[$url]) {
    $null = Add-ReviewLabel $owner $repo $n $rk
  }
  $info = Invoke-TimedJson gh @("pr","view",$url,"--json","state,isDraft,mergeable,baseRefName,headRefOid,author,reviewRequests") 60
  if ($global:TimedExit -ne 0) { Log "skip $url (cannot read the PR, exit $global:TimedExit): $global:TimedErr"; continue }
  if (-not $info -or $info.state -ne 'OPEN') { continue }
  if ($info.isDraft -and -not $Pr) { continue }
  $sha = $info.headRefOid; $key = "$url@$sha"
  if ($old[$key] -and -not $Pr) { continue }
  $done = Test-Reviewed $url $sha
  if ($null -eq $done) { continue }   # unreadable (logged): skip this tick, do not risk a duplicate review
  if ($done) { continue }
  if (-not $DryRun -and $info.author.login -eq 'app/dependabot' -and -not (@($info.reviewRequests) | Where-Object { $_.login -eq $cfg.reviewer })) { $null = Invoke-Timed gh @("api","-X","POST","repos/$owner/$repo/pulls/$n/requested_reviewers","-f","reviewers[]=$($cfg.reviewer)") 60; if ($global:TimedExit -eq 0) { Log "requested $($cfg.reviewer) on $url (dependabot PR)" } else { Log "requesting $($cfg.reviewer) on $url failed (exit $global:TimedExit): $global:TimedErr" } }   # dependabot PRs have no reviewer; always request ours before the review starts
  if ($info.mergeable -eq 'CONFLICTING' -and -not $Pr) { Log "skip $url (conflicts with base)"; continue }
  $s = $st[$key]; if ($s -and -not $Pr -and [datetime]$s.next -gt (Get-Date)) { continue }
  if ($DryRun) { Log "would review $key"; continue }
  $pl = $null; $plf = Join-Path $dir "lock-$repo-$n"; try { $pl = [IO.File]::Open($plf, 'OpenOrCreate', 'ReadWrite', 'None') } catch [IO.IOException] { continue }   # already being reviewed
  Log "start $key"
  Set-ReviewStatus $owner $repo $sha 'pending' 'automated review running'
  $clone = Join-Path $Paths.SourceRoot $repo
  if (-not (Test-Path "$clone\.git")) { $null = Invoke-Timed git @("clone","--quiet","git@github.com:$owner/$repo.git",$clone) 600; $cloneErr = $global:TimedErr }
  $rem = if (Test-Path "$clone\.git") { Get-RepoRemote $clone $owner $repo } else { $null }
  # https remotes have no credentials here: a repo that is (or turns) private makes the fetch fail on a prompt. SSH always works, so force it.
  if ($rem) {
    $ru = (Invoke-Timed git @("-C",$clone,"remote","get-url",$rem) 30).Trim()
    if ($global:TimedExit -ne 0) { Log "cannot read the URL of remote $rem in $clone (exit $global:TimedExit): $global:TimedErr" }
    elseif ($ru -match '^https://github\.com/(.+?)(\.git)?/?$') { $null = Invoke-Timed git @("-C",$clone,"remote","set-url",$rem,"git@github.com:$($Matches[1]).git") 30; if ($global:TimedExit -ne 0) { Log "cannot switch remote $rem to ssh (exit $global:TimedExit): $global:TimedErr" } }
  }
  $err = $null; $cancelled = $false; $wt = Join-Path $clone ".worktrees\pr-autoreview-$n"; $out = Join-Path $dir ("out\{0}-{1}-{2}" -f $repo, $n, $sha.Substring(0,7))
  if (-not $rem) { $err = "cannot clone or find remote for $owner/${repo}: $cloneErr" } else {
    $null = Invoke-Timed git @("-C",$clone,"fetch","--quiet",$rem,"pull/$n/head",$info.baseRefName) 300; if ($global:TimedExit -ne 0) { $err = "git fetch failed or timed out (exit $global:TimedExit): $global:TimedErr" }
    Add-WorktreeExclude $clone
    $null = Invoke-Timed git @("-C",$clone,"worktree","remove","--force",$wt) 60   # a leftover from an earlier run; absent is normal, and a real problem shows in the add below
    $null = Invoke-Timed git @("-C",$clone,"worktree","add","--detach",$wt,$sha) 120; $wtErr = $global:TimedErr
    if ($err) { } elseif (-not (Test-Path $wt)) { $err = "worktree failed: $wtErr" } else {
      if (Test-Path $out) { Remove-Item $out -Recurse -Force }
      New-Item -ItemType Directory -Force $out | Out-Null
      $prior = Join-Path $out 'prior.json'
      $null = Invoke-Timed python @('-I',(Join-Path $PSScriptRoot 'pr-autoreview-threads.py'),'fetch',$url,$me,$prior) 180   # open finding threads from earlier reviews
      if ($global:TimedExit -ne 0) { $err = "could not read open review threads (exit $global:TimedExit): $global:TimedErr" }
      if (-not $err) {
      $cm = Join-Path $dir "cancel-$repo-$n"; Remove-Item $cm -Force -ErrorAction SilentlyContinue
      $p = $null; try { $p = Start-Process powershell.exe -ArgumentList '-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',(Join-Path $PSScriptRoot 'pr-autoreview-recipe.ps1'),'-Clone',$wt,'-Pr',$n,'-BaseRef',"$rem/$($info.baseRefName)",'-Out',$out,'-Prior',$prior -RedirectStandardOutput "$out.log" -RedirectStandardError "$out.err" -WindowStyle Hidden -PassThru -ErrorAction Stop } catch { $err = "could not start the recipe: $($_.Exception.Message)" }
      if ($p) {
      $null = $p.Handle
      # stall watchdog, not a blind timeout: a long review is fine while files under -Out or the worktree (.tmp-review) keep changing; kill only after 30 min of no change (hard cap 6 h)
      $t0 = Get-Date
      while (-not $p.WaitForExit(30000)) {
        $last = @($out, "$out.log", "$out.err", "$wt\.tmp-review") | Where-Object { Test-Path $_ } | ForEach-Object { Get-Item $_; Get-ChildItem $_ -Recurse -Force -ErrorAction SilentlyContinue } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        $idle = if ($last) { (Get-Date) - $last.LastWriteTime } else { (Get-Date) - $t0 }
        if ($idle.TotalMinutes -gt 30) { $null = taskkill /PID $p.Id /T /F 2>&1; $err = 'recipe stalled (no file activity for 30 min)'; break }
        if (((Get-Date) - $t0).TotalHours -gt 6) { $null = taskkill /PID $p.Id /T /F 2>&1; $err = 'recipe exceeded 6 h cap'; break }
      }
      if (Test-Path $cm) { Remove-Item $cm -Force; $err = 'cancelled by user'; $cancelled = $true }   # written by pr-autoreview-cancel.ps1 before it kills the recipe
      }
      }
      if ($err) { }
      elseif ($p.ExitCode -ne 0) {
        # the recipe prints one reason line per failure to its stdout ("$out.log"); it exits before the transcript exists when it cannot even start (agent-config strip), so fall back through the other files
        $why = ''
        foreach ($rf in "$out.log", (Join-Path $out 'recipe.transcript'), "$out.err") { $why = ((Get-Content $rf -Tail 6 -ErrorAction SilentlyContinue) -join ' ').Trim(); if ($why) { break } }
        $err = "recipe failed (exit $($p.ExitCode)): $(if ($why) { $why } else { 'no output, see ' + $out + '.err' })"
      }
      else {
        $fj = Get-ChildItem $out -Filter 'Findings-review*.json' | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1
        if (-not $fj) { $err = 'recipe exited 0 but left no Findings-review*.json' }
        else {
        $pp = Join-Path $Paths.ReviewsMarketplace 'skills\review\scripts\post-review.py'
        # findings already open in a thread are not posted again; at most one rebuttal per thread, only after an author reply (rules in the python); threads are never resolved here
        $mj = Join-Path $out 'match.json'; $rj = Join-Path $out 'replies.json'
        if (Test-Path $mj) {
          Invoke-Timed python @('-I',(Join-Path $PSScriptRoot 'pr-autoreview-threads.py'),'filter',$fj.FullName,$mj,$prior,$rj) 120 | Out-File "$out.filter" -Encoding utf8
          if ($global:TimedExit -ne 0) { $err = "thread filter failed, nothing posted (exit $global:TimedExit): $global:TimedErr" }
        }
        if (-not $err) {
        Invoke-Timed python @("-I",$pp,"--pr",$url,"--commit",$sha,"--findings",$fj.FullName,"--automated","--submit") 300 | Out-File "$out.post" -Encoding utf8
        if ($global:TimedErr) { Add-Content "$out.post" "stderr: $global:TimedErr" -Encoding utf8 }   # why post-review failed
        if ((Test-Path $rj) -and (Test-Reviewed $url $sha) -eq $true) {
          $rep = @((Get-Content $rj -Raw -Encoding utf8 | ConvertFrom-Json) | ForEach-Object { $_ })   # 5.1 hands an empty JSON array over as one object
          if ($rep.Count) {
            Invoke-Timed python @('-I',(Join-Path $PSScriptRoot 'pr-autoreview-threads.py'),'reply',$url,$rj) 180 | Out-File "$out.reply" -Encoding utf8
            if ($global:TimedExit -eq 0) { Log "rebuttal on $url ($($rep.Count) thread(s)): code owner decides, no further agent reply" } else { Log "rebuttal on $url FAILED (exit $global:TimedExit): $global:TimedErr" }
          }
        }
        if ((Test-Reviewed $url $sha) -ne $true) { $err = 'post exited but no review at head (see .post)' }   # exit code alone does not count; unreadable reviews count as failed so the backoff retries
        }
        }
      }
    }
    $null = Invoke-Timed git @("-C",$clone,"worktree","remove","--force",$wt) 60
    if ($global:TimedExit -ne 0) { Log "worktree $wt not removed (exit $global:TimedExit): $global:TimedErr" }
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

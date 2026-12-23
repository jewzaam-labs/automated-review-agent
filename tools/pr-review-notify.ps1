# Tell the session that created a PR what needs its attention (task PrReviewNotify, every 5 min), by posting in its Discord thread (toolspr-origin.py), else the lobby:
#  - a review (by the gh user, written by jewzaam-reviews post-review.py) with critical or important findings, once per review id, only reviews after the first run;
#  - a merge conflict or failing CI on the head commit, once per head. Nothing here fixes a PR: the authoring session does.
param([switch]$DryRun, [string]$Since = "", [string]$Only = "")
$ErrorActionPreference = 'Continue'
$root = Split-Path $PSScriptRoot -Parent; $sf = Join-Path $root 'state\pr-review-notify.json'
. (Join-Path $PSScriptRoot 'git-lib.ps1')
. (Join-Path $PSScriptRoot 'paths.ps1')
$script:hadFail = $false
function Log-Notify([string]$m) { try { Add-Content (Join-Path $root 'state\pr-review-notify.log') ("{0} {1}" -f (Get-Date -Format s), $m) } catch { [Console]::Error.WriteLine("log write failed: $($_.Exception.Message): $m") } }   # the log itself is unwritable: stderr is all that is left
# Model-/author-written text (check names, branch names, session ids) goes into posts only after this: no links, mentions, fences or markup, length-capped.
function Clean-Text([string]$t, [int]$max = 120) { $c = ($t -replace '[^A-Za-z0-9 ._:+()#/-]', '_' -replace 'https?:', '_'); if ($c.Length -gt $max) { $c = $c.Substring(0, $max) }; $c }
function Test-GhUrl([string]$u) { $u -match '^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(pull|pulls)/\d+(#[A-Za-z0-9_-]+)?$' }
$st = @{ since = (Get-Date).ToUniversalTime().ToString('o'); notified = @{} }
if (Test-Path $sf) { try { $j = Get-Content $sf -Raw -Encoding utf8 | ConvertFrom-Json; $st.since = $j.since; if ($j.notified) { $j.notified.PSObject.Properties | % { $st.notified[$_.Name] = $true } } } catch { $stateBad = $true; Log-Notify "state file unreadable, nothing will be saved this run: $($_.Exception.Message)" } }
if ($stateBad) { exit 1 }   # unreadable state: send nothing and keep the file as it is. The next run retries; going on would repeat every notice every run and reset `since`
function Save-State {
  $tmp = "$sf.tmp"
  try { [IO.File]::WriteAllText($tmp, ($st | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false)); Move-Item $tmp $sf -Force -ErrorAction Stop }
  catch { Log-Notify "state save failed: $($_.Exception.Message)"; $script:hadFail = $true; Remove-Item $tmp -Force -ErrorAction SilentlyContinue }   # SilentlyContinue: best-effort temp cleanup
}
# True when the base branch has a merge_queue rule: the queue rebases and validates a PR itself, so being behind is not a reason to rebase.
function Test-MergeQueue([string]$url, [string]$base) {
  $urlOk = $url -match 'github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/'; $repoPath = $Matches[1]   # before the next -match overwrites $Matches
  if ($urlOk -and $base -match '^[A-Za-z0-9._/-]+$') {
    $r = Invoke-Timed gh @('api', "repos/$repoPath/rules/branches/$base", '-q', '.[].type') 30
    if ($global:TimedExit -ne 0) { Log-Notify "gh api rules failed for $url (exit $global:TimedExit): $global:TimedErr"; return $true }   # unknown: fail closed, no 'behind' notice this run
    return (("" + $r) -split "\r?\n") -contains 'merge_queue'
  }
  $true   # an unrecognised url or branch name: fail closed
}
if ($Since) { $st.since = $Since }
if (-not $DryRun -and -not (Test-Path $sf)) { Save-State }
$meOut = Invoke-Timed gh @('api', 'user', '-q', '.login') 30; if ($global:TimedExit -ne 0) { Log-Notify "gh api user failed (exit $global:TimedExit, auth or network): $global:TimedErr"; exit 1 }
$me = "$meOut".Trim(); if (-not $me) { Log-Notify 'gh api user returned nothing'; exit 1 }
try { $cfg = Get-Content (Join-Path $root 'discord\config.json') -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json } catch { Log-Notify "discord\config.json unreadable: $($_.Exception.Message)"; exit 1 }
if ($cfg.channelId -notmatch '^\d+$') { Log-Notify 'discord\config.json has no numeric channelId'; exit 1 }
function Send-To([string]$text, [string]$target, [switch]$Ping) {
  if ($DryRun) { Write-Output "DRY -> $target : $text"; $script:SendOk = $true; return }
  $f = Join-Path $env:TEMP ("prn-{0}.json" -f [guid]::NewGuid().ToString('N'))
  try { [IO.File]::WriteAllText($f, (@{ cwd = 'pr-review'; last_assistant_message = $text; target = $target; mention = [bool]$Ping } | ConvertTo-Json), (New-Object Text.UTF8Encoding $false)) } catch { $script:SendOk = $false; Log-Notify "notify payload write failed: $($_.Exception.Message)"; return }
  $null = Invoke-Timed $Paths.NodeExe @((Join-Path $root 'discord\notify.js'), 'answer', $f) 60
  $script:SendOk = ($global:TimedExit -eq 0)   # notify.js exits non-zero when the post failed
  if (-not $script:SendOk) { Log-Notify "notify.js failed (exit $global:TimedExit) -> ${target}: $global:TimedErr" }
  Remove-Item $f -Force -ErrorAction SilentlyContinue   # best-effort temp cleanup
}
function Send-Inject([string]$text, [string]$thread) {
  if ($DryRun) { Write-Output "DRY inject -> $thread : $text"; $script:SendOk = $true; return }
  $dir = (Join-Path $Paths.RouterState 'inject')
  $id = [guid]::NewGuid().ToString('N'); $tmp = Join-Path $dir "$id.tmp"
  try { New-Item -ItemType Directory -Force $dir -ErrorAction Stop | Out-Null; [IO.File]::WriteAllText($tmp, (@{ threadId = $thread; text = $text; from = 'pr-review' } | ConvertTo-Json), (New-Object Text.UTF8Encoding $false)); Move-Item $tmp (Join-Path $dir "$id.json") -ErrorAction Stop; $script:SendOk = $true } catch { $script:SendOk = $false; Log-Notify "inject write/move failed: $($_.Exception.Message)" }
}
$prs = if ($Only) { @([pscustomobject]@{ url = $Only; createdAt = "2026-11-20T00:00:00Z" }) } else {
  $sr = @(Invoke-TimedJson gh @('search', 'prs', '--author', $me, '--state', 'open', '--limit', '100', '--json', 'url,createdAt') 60)
  if ($global:TimedExit -ne 0) { Log-Notify "gh search failed (exit $global:TimedExit): $global:TimedErr"; exit 1 }
  $sr | % { $_ }
}

# Origin of a PR (pr-origin.py): $null, logged, when the lookup failed; the caller then does not deliver and does not mark the notice sent. Fields that reach a post are validated here.
function Get-Origin($pr) {
  $oj = Invoke-Timed python @('-I', (Join-Path $PSScriptRoot 'pr-origin.py'), $pr.url, $pr.createdAt) 60
  if ($global:TimedExit -ne 0) { Log-Notify "pr-origin.py failed for $($pr.url) (exit $global:TimedExit): $global:TimedErr"; return $null }
  try { $o = (("" + $oj) -split "\r?\n" | ? { $_ } | Select-Object -Last 1) | ConvertFrom-Json } catch { Log-Notify "pr-origin.py output for $($pr.url) not valid JSON: $($_.Exception.Message)"; return $null }
  if (-not $o) { Log-Notify "pr-origin.py returned nothing for $($pr.url)"; return $null }
  if ($o.thread -and "$($o.thread)" -notmatch '^\d+$') { Log-Notify "pr-origin.py returned a non-numeric thread for $($pr.url)"; return $null }
  if ($o.hub -and "$($o.hub)" -notmatch '^\d+$') { Log-Notify "pr-origin.py returned a non-numeric hub thread for $($pr.url)"; return $null }
  $o.session = Clean-Text "$($o.session)" 64
  $o
}
# Origin lookup + delivery: the creating session's thread, else the lobby (naming the session).
function Send-HubInject([string]$text, [string]$thread, [bool]$forUser) {
  if ($DryRun) { Write-Output "DRY hub inject -> $thread (forUser=$forUser) : $text"; $script:SendOk = $true; return }
  $dir = Join-Path $hubState 'inject'; $id = [guid]::NewGuid().ToString('N'); $tmp = Join-Path $dir "$id.tmp"
  try { [IO.File]::WriteAllText($tmp, (@{ threadId = $thread; text = $text; from = 'pr-review'; forUser = $forUser } | ConvertTo-Json), (New-Object Text.UTF8Encoding $false)); Move-Item $tmp (Join-Path $dir "$id.json") -ErrorAction Stop; $script:SendOk = $true } catch { $script:SendOk = $false; Log-Notify "hub inject move failed: $($_.Exception.Message)" }
}
$hubState = Join-Path $env:LOCALAPPDATA 'discord-agent-hub'
# Marks the notice sent (dedupe key) only after delivery was confirmed; a failed one is logged and tried again on the next run.
function Notify-Origin($pr, [string]$text, [string]$tag, [string]$Key = '', [switch]$ForUser) {
  $script:SendOk = $false
  Notify-Origin0 $pr $text $tag -ForUser:$ForUser
  if ($script:SendOk) { if (-not $DryRun) { $st.notified[$(if ($Key) { $Key } else { $tag })] = $true } }
  else { Log-Notify "NOT delivered, retried next run: $tag $($pr.url)" }
}
function Notify-Origin0($pr, [string]$text, [string]$tag, [switch]$ForUser) {
  $o = Get-Origin $pr; if (-not $o) { return }   # SendOk stays false: logged as not delivered, retried next run
  # a PR opened by a discord-agent-hub session: the hub delivers it (to the session, or to the user with a mention) while it runs
  if ($o.hub -and (Test-Path (Join-Path $hubState 'inject-ready'))) {
    Send-HubInject $text $o.hub ([bool]$ForUser)
    if (-not $DryRun) { Add-Content (Join-Path $root 'state\pr-review-notify.log') ("{0} {1} {2} -> hub thread {3} session {4}" -f (Get-Date -Format s), $pr.url, $tag, $o.hub, $o.session) }
    return
  }
  if ($ForUser) {   # information for the user, not the agent: a direct tag in the origin thread (notify.js mentions the user), never inject
    Send-To $text $(if ($o.thread) { $o.thread } else { $cfg.channelId })
    if (-not $DryRun) { Add-Content (Join-Path $root 'state\pr-review-notify.log') ("{0} {1} {2} -> user, thread {3}" -f (Get-Date -Format s), $pr.url, $tag, $o.thread) }
    return
  }
  # The text is for the AGENT, not the user: the router (inject dir) shows it in the thread without a ping and hands it to the session as an automated message.
  # The old router is off (its inject-ready file is stale and its inject folder is read by nobody), so a PR opened from an old-router thread has
  # no live session to tell: post it for the owner instead of dropping it into a dead folder.
  Send-To ("$text`n(opened by session $($o.session) in old thread $($o.thread), which has no live hub thread: no agent was told; resume that work in a hub thread)") $cfg.channelId
  if (-not $DryRun) { Add-Content (Join-Path $root 'state\pr-review-notify.log') ("{0} {1} {2} -> thread {3} session {4}" -f (Get-Date -Format s), $pr.url, $tag, $o.thread, $o.session) }
}
foreach ($pr in $prs) {
  $m = [regex]::Match($pr.url, '^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$')
  if (-not $m.Success) { Log-Notify "skipping PR with unexpected url: $($pr.url)"; $script:hadFail = $true; continue }
  # PR health, once per head commit: conflicts (the review is skipped meanwhile) and failing CI (the review still runs). Not fixed here: the authoring session fixes.
  $h = Invoke-TimedJson gh @('pr', 'view', $pr.url, '--json', 'mergeable,mergeStateStatus,headRefOid,baseRefName,statusCheckRollup,isDraft,reviewRequests,updatedAt') 30
  if ($global:TimedExit -ne 0) { Log-Notify "gh pr view failed for $($pr.url) (exit $global:TimedExit): $global:TimedErr"; $script:hadFail = $true; continue }
  if ($h) {
    if ($h.headRefOid -notmatch '^[0-9a-f]{40}$' -or $h.baseRefName -notmatch '^[A-Za-z0-9._/-]+$') { Log-Notify "unexpected head/base from gh pr view for $($pr.url)"; $script:hadFail = $true; continue }
    $hs = $h.headRefOid.Substring(0, 7)
    # A draft nobody asked a reviewer for, untouched for 15 minutes: the agent forgot to finish it. Remind the authoring agent of the rules, once per head commit.
    $ck = "health:$($pr.url)@$($h.headRefOid):draftnag"
    $idle = ((Get-Date) - [datetime]$h.updatedAt).TotalMinutes
    $draftNoReviewer = ($h.isDraft -and @($h.reviewRequests).Count -eq 0)
    if ($draftNoReviewer -and -not $st.notified[$ck] -and $idle -ge 15 -and $idle -lt 180) {
      Notify-Origin $pr "$($pr.url) is a draft with no reviewer requested and has had no update for 15 minutes. Rules for PRs: a draft means you are still working on it. When your updates are pushed, mark it ready (gh pr ready <pr>) and request jewzaam's review (gh pr edit <pr> --add-reviewer jewzaam). Automatic review runs only on ready PRs, and nobody looks at a draft. If you are done, do both now; if you are still working, you can ignore this note and finish the same way when you are done." $ck
    }
    # Still a draft with no reviewer after 3 hours: tell the authoring session AND the user (main channel), once per head commit. The user's note says it also went to the session.
    $ck3 = "health:$($pr.url)@$($h.headRefOid):draftnag3h"
    if ($draftNoReviewer -and -not $st.notified[$ck3] -and $idle -ge 180 -and ($o = Get-Origin $pr)) {
      $known = $false; try { $known = [bool]((Get-Content (Join-Path $Paths.RouterState 'sessions.json') -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json).PSObject.Properties[[string]$o.thread]) } catch { Log-Notify "sessions.json unreadable, treating the origin thread as not live: $($_.Exception.Message)" }
      $link = "[$($m.Groups[2].Value)#$($m.Groups[3].Value)](<$($pr.url)>)"
      if ($o.thread -and $known -and (Test-Path (Join-Path $Paths.RouterState 'inject-ready'))) {
        Send-Inject "$($pr.url) is STILL a draft with no reviewer requested, $([int]($idle / 60)) hours after its last update. Nobody reviews a draft. If your work on it is finished, mark it ready (gh pr ready <pr>) and request jewzaam's review (gh pr edit <pr> --add-reviewer jewzaam) now. If you are not finished, finish and do both. If you are abandoning it, say so here." $o.thread
        $to = "This reminder was ALSO sent to the session that opened it, in <#$($o.thread)>."
      } else { $to = "No live Discord thread for the session that opened it, so no agent was told." }
      Send-To -Ping "$([char]0x23F0) $link is still a draft with no reviewer requested, $([int]($idle / 60)) hours after its last update. $to" $cfg.channelId
      if ($script:SendOk) { if (-not $DryRun) { $st.notified[$ck3] = $true; Add-Content (Join-Path $root 'state\pr-review-notify.log') ("{0} {1} draftnag3h -> thread {2}" -f (Get-Date -Format s), $pr.url, $o.thread) } } else { Log-Notify "draftnag3h NOT delivered, retried next run: $($pr.url)" }
    }
    $ck = "health:$($pr.url)@$($h.headRefOid):conflict"
    if ($h.mergeable -eq 'CONFLICTING' -and -not $st.notified[$ck]) {
      Notify-Origin $pr "$($pr.url) at $hs conflicts with $($h.baseRefName); it is not reviewed until that is resolved. Rebase onto $($h.baseRefName) (linear, no merge commits) and push." $ck
    }
    # Behind the base but not conflicting: GitHub shows it as ready yet it cannot merge (rebase-and-merge, strict up-to-date). Once per head commit. Not on merge_queue repos.
    $ck = "health:$($pr.url)@$($h.headRefOid):behind"
    if ($h.mergeStateStatus -eq 'BEHIND' -and $h.mergeable -ne 'CONFLICTING' -and -not $st.notified[$ck] -and -not (Test-MergeQueue $pr.url $h.baseRefName)) {
      Notify-Origin $pr "$($pr.url) at $hs is behind $($h.baseRefName) and cannot be merged until it is rebased, even though it shows as ready. Rebase onto $($h.baseRefName) (linear, no merge commits), push with --force-with-lease, then mark it ready and re-request review (gh pr edit <pr> --add-reviewer jewzaam)." $ck
    }
    $bad = @($h.statusCheckRollup | ? { $_.name -notlike 'automated-review*' -and $_.context -notlike 'automated-review*' -and ( $_.conclusion -in 'FAILURE','TIMED_OUT','STARTUP_FAILURE' -or $_.state -in 'FAILURE','ERROR') })
    $ck = "health:$($pr.url)@$($h.headRefOid):ci"
    if ($bad.Count -and -not $st.notified[$ck]) {
      $names = (($bad | % { if ($_.name) { $_.name } else { $_.context } } | Select-Object -Unique | % { Clean-Text "$_" 80 }) -join ', ')
      if ($names.Length -gt 300) { $names = $names.Substring(0, 300) }
      Notify-Origin $pr "CI failing on $($pr.url) at ${hs}: $names. Fix it and push." $ck
    }
  }
  $rvr = Invoke-Timed gh @('api', "repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)/reviews", '--paginate') 60
  if ($global:TimedExit -ne 0) { Log-Notify "gh api reviews failed for $($pr.url) (exit $global:TimedExit): $global:TimedErr"; $script:hadFail = $true; continue }
  try { $rv = @($rvr | ConvertFrom-Json) | % { $_ } } catch { Log-Notify "reviews of $($pr.url) not valid JSON: $($_.Exception.Message)"; $script:hadFail = $true; continue }
  foreach ($r in $rv) {
    $id = [string]$r.id
    if ($r.html_url -and -not (Test-GhUrl $r.html_url)) { Log-Notify "review $id of $($pr.url) has an unexpected html_url, skipped"; continue }
    # The code owner (jewzaam; shortcut: not read from CODEOWNERS) requested changes: tell the authoring agent, like an automated review's findings.
    if ($r.user.login -eq 'jewzaam' -and $r.state -eq 'CHANGES_REQUESTED' -and -not $st.notified[$id] -and [datetime]$r.submitted_at -gt [datetime]$st.since) {
      Notify-Origin $pr "jewzaam requested changes on $($pr.url) at $($r.commit_id.Substring(0, 7)): $($r.html_url)`nfix the requested changes" "changes-requested $id" -Key $id
      continue
    }
    if ($r.user.login -ne $me -or $st.notified[$id] -or [datetime]$r.submitted_at -le [datetime]$st.since) { continue }
    if ($r.body -notmatch 'jewzaam-reviews') { continue }
    $f = [regex]::Match($r.body, 'found: ([^)]*)\)').Groups[1].Value
    $c = [int]('0' + [regex]::Match($f, '(\d+) critical').Groups[1].Value); $i = [int]('0' + [regex]::Match($f, '(\d+) important').Groups[1].Value)
    if ($c + $i -eq 0) { if (-not $DryRun) { $st.notified[$id] = $true }; continue }   # clean reviews are announced in the main channel by the router (waiting-for-approval digest), not here
    Notify-Origin $pr "Review of $($pr.url) at $($r.commit_id.Substring(0, 7)) found $c critical, $i important: $($r.html_url)`nfix critical and important findings" "review $id crit=$c imp=$i" -Key $id
  }
}
if (-not $DryRun) { Save-State }
if ($script:hadFail) { exit 1 }

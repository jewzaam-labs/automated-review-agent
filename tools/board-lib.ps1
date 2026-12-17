# Shared lean project queries (dot-source). `gh project item-list` fetches every field of every item and burns the GraphQL budget (5000 points/hour);
# this asks only for issue number, Status and Priority.
. (Join-Path $PSScriptRoot 'git-lib.ps1')   # Invoke-Timed / Invoke-TimedJson: every gh/git call below is bounded and its exit status checked
# Write-BoardLog: one line per failure an operator needs to see (the helpers below throw or return $null/$false after logging).
function Write-BoardLog([string]$Msg) {
  try { Add-Content 'C:\Users\thele\source\_claude\state\board\board-lib.log' "$(Get-Date -Format s) $Msg" -Encoding utf8 -ErrorAction Stop } catch { Write-Warning "board-lib log write failed: $($_.Exception.Message); message was: $Msg" }
}
# Read-BoardJson: a state/config file that exists but cannot be read or parsed is logged and thrown, never replaced by defaults. A missing file returns $null.
function Read-BoardJson([string]$File) {
  if (-not (Test-Path $File)) { return $null }
  try { Get-Content $File -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop } catch { Write-BoardLog "unreadable $File : $($_.Exception.Message)"; throw "unreadable $File : $($_.Exception.Message)" }
}
# Get-ProjectItems: THROWS when the board cannot be read completely (an empty list is a real answer, a failed or truncated read is not).
function Get-ProjectItems {
  $pj = Read-BoardJson 'C:\Users\thele\source\_claude\state\board\project.json'; if (-not $pj) { throw 'project.json missing' }
  $q = 'C:\Users\thele\source\_claude\state\board\items.graphql'; $after = $null; $all = @(); $done = $false
  for ($page = 0; $page -lt 5; $page++) {
    $a = @('api','graphql','-F',"query=@$q",'-f',"p=$($pj.id)"); if ($after) { $a += @('-f',"c=$after") }
    $j = Invoke-TimedJson 'gh' $a 60
    if ($global:TimedExit -ne 0) { $m = "Get-ProjectItems: gh failed (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }
    $r = $j.data.node.items
    if (-not $r) { $m = 'Get-ProjectItems: graphql returned no items node'; Write-BoardLog $m; throw $m }
    foreach ($n in $r.nodes) { if ($n.content.number) { $all += [pscustomobject]@{ item = $n.id; number = [int]$n.content.number; title = $n.content.title; issueState = $n.content.state; status = [string]$n.status.name; priority = [string]$n.priority.name } } }
    if (-not $r.pageInfo.hasNextPage) { $done = $true; break }; $after = $r.pageInfo.endCursor
  }
  if (-not $done) { $m = 'Get-ProjectItems: more than 500 board items, refusing a truncated list'; Write-BoardLog $m; throw $m }
  $all
}
function Priority-Rank([string]$p) { switch ($p) { 'High' { 0 } 'Low' { 2 } default { 1 } } }   # unset counts as Medium
function Set-DefaultPriority($items) {   # every open card has a priority: unset becomes Medium (cards made in the UI, or before priorities existed)
  $pj = Read-BoardJson 'C:\Users\thele\source\_claude\state\board\project.json'; if (-not $pj) { throw 'project.json missing' }
  foreach ($i in @($items | Where-Object { -not $_.priority -and $_.status -ne 'Done' -and $_.issueState -ne 'CLOSED' })) {
    $null = Invoke-Timed 'gh' @('project','item-edit','--id',$i.item,'--project-id',$pj.id,'--field-id',$pj.priorityField,'--single-select-option-id',$pj.priorities.Medium) 30
    if ($global:TimedExit -ne 0) { Write-BoardLog "Set-DefaultPriority: item-edit failed for #$($i.number) (exit $global:TimedExit): $global:TimedErr"; continue }   # priority stays unset; the next pass retries
    $i.priority = 'Medium'
  }
  $items
}
# Incremental polling (REST, not GraphQL): only issues/comments updated since the last hit are fetched; the watermark moves forward after each hit.
# state\board\poll.json = { since, issues{n:{state,flags,assignees,updated}}, pending{n:<time of the human comment nobody answered>}, tries{n}, seen[comment ids] }
function Flat($x) { foreach ($e in @($x)) { if ($e -is [array]) { Flat $e } else { $e } } }   # --slurp gives pages of items
function Poll-Board {
  $pf = 'C:\Users\thele\source\_claude\state\board\poll.json'; $r = 'thelenorith/work'
  $st = @{ since = $null; issues = @{}; pending = @{}; tries = @{}; seen = @() }
  $j = Read-BoardJson $pf   # an unreadable poll.json throws: never restart from scratch and overwrite it
  if ($j) { $st.since = $j.since; $st.seen = @($j.seen)
    foreach ($k in 'issues','pending','tries') { if ($j.$k) { $j.$k.PSObject.Properties | ForEach-Object { $st[$k][$_.Name] = $_.Value } } } }
  $q = if ($st.since) { "&since=$($st.since)" } else { '' }
  $max = $st.since
  # raw JSON pages (--slurp), parsed here: PowerShell 5.1 strips the inner quotes of a --jq expression passed to a native command
  $rawI = Invoke-TimedJson 'gh' @('api',"repos/$r/issues?state=all&per_page=100&sort=updated&direction=asc$q",'--paginate','--slurp') 120
  if ($global:TimedExit -ne 0) { $m = "Poll-Board: issues poll failed (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }   # nothing written: the watermark stays, the next pass retries
  $pagesI = Flat $rawI
  foreach ($page in @(1)) { foreach ($i in @($pagesI)) {
    if ($i.pull_request) { continue }
    $st.issues["$($i.number)"] = @{ state = $i.state; flags = @($i.labels | ForEach-Object { $_.name }); assignees = @($i.assignees | ForEach-Object { $_.login }); updated = $i.updated_at }
    if (-not $max -or $i.updated_at -gt $max) { $max = $i.updated_at }
  } }
  $rawC = Invoke-TimedJson 'gh' @('api',"repos/$r/issues/comments?per_page=100$q",'--paginate','--slurp') 120
  if ($global:TimedExit -ne 0) { $m = "Poll-Board: comments poll failed (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }
  $pagesC = Flat $rawC
  foreach ($page in @(1)) { foreach ($c in @($pagesC)) {
    if ($st.seen -contains $c.id) { continue }
    $num = [int]($c.issue_url -replace '.*/', ''); $mirror = ([string]$c.body).Contains('posted by thelenorith:mirror')
    $intent = [regex]::Match([string]$c.body, 'posted by thelenorith:(\S+)').Groups[1].Value
    if ($c.user.login -eq 'thelenorith' -and -not $mirror -and $intent -notin 'dispatcher','agent-review','user-review') { $st.pending.Remove("$num"); $st.tries.Remove("$num") } elseif ($c.user.login -ne 'thelenorith' -or $mirror) { $st.pending["$num"] = $c.created_at }   # status posts (dispatcher, reviews, closer) are neither an answer nor a question: they leave pending as it is
    $st.seen = @($st.seen) + $c.id
    if (-not $max -or $c.created_at -gt $max) { $max = $c.created_at }
  } }
  if ($st.seen.Count -gt 300) { $st.seen = @($st.seen | Select-Object -Last 300) }
  $st.since = $max
  [IO.File]::WriteAllText($pf, ($st | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding $false))
  $st
}
function Save-Poll($st) { [IO.File]::WriteAllText('C:\Users\thele\source\_claude\state\board\poll.json', ($st | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding $false)) }
function Get-RateRemaining {   # a real request decides: the reported number alone disagreed with actual 'rate limit already exceeded' failures
  $r = [string](Invoke-Timed 'gh' @('api','graphql','-F','query=@C:\Users\thele\source\_claude\state\board\rate.graphql') 30); $ex = $global:TimedExit; $er = $global:TimedErr
  if ($ex -ne 0) { Write-BoardLog "Get-RateRemaining: gh failed (exit $ex): $er" }   # failure reads as 0 remaining: callers back off
  if (("$r $er") -match 'rate limit') { return 0 }
  try { [int](($r | ConvertFrom-Json -ErrorAction Stop).data.rateLimit.remaining) } catch { Write-BoardLog "Get-RateRemaining: unreadable answer: $($_.Exception.Message)"; 0 }
}   # the GraphQL rateLimit field matches real failures better than the REST rate_limit view
# Serialize every board API user (board.ps1 runs, the tick, other threads' sessions): concurrent bursts trip GitHub's secondary rate limit
# ("API rate limit already exceeded") even when the hourly budget is fine. The mutex is released when the process exits; a child of a lock holder sets BOARD_LOCK_HELD.
function Enter-BoardLock {
  if ($env:BOARD_LOCK_HELD -eq '1') { return }
  $script:boardMutex = New-Object Threading.Mutex($false, 'Global\BoardApi')
  try { $ok = $script:boardMutex.WaitOne(240000) } catch [Threading.AbandonedMutexException] { $ok = $true }
  if (-not $ok) { Write-Error 'board API busy (lock wait timed out)'; exit 4 }
}
# Usage-limit backoff shared by every LLM starter (board-tick, pr-review-watch, pr-watch): state\limit-until.txt holds the UTC time the limit resets.
function Parse-LimitReset([string]$text) {   # "You've hit your 5-hour limit . resets 10:30pm (America/New_York)" -> UTC datetime, or $null
  $m = [regex]::Match($text, 'hit your .{0,40}limit.{0,6}resets (\d{1,2})(?::(\d{2}))? ?([ap]m) \(([^)]+)\)', 'IgnoreCase')
  if (-not $m.Success) { return $null }
  $h = [int]$m.Groups[1].Value % 12; if ($m.Groups[3].Value -ieq 'pm') { $h += 12 }; $min = if ($m.Groups[2].Success) { [int]$m.Groups[2].Value } else { 0 }
  $map = @{ 'America/New_York' = 'Eastern Standard Time'; 'America/Chicago' = 'Central Standard Time'; 'America/Denver' = 'Mountain Standard Time'; 'America/Los_Angeles' = 'Pacific Standard Time'; 'UTC' = 'UTC' }
  $tz = try { [TimeZoneInfo]::FindSystemTimeZoneById($(if ($map[$m.Groups[4].Value]) { $map[$m.Groups[4].Value] } else { 'Eastern Standard Time' })) } catch { Write-BoardLog "Parse-LimitReset: time zone lookup failed, using local: $($_.Exception.Message)"; [TimeZoneInfo]::Local }
  $nowLocal = [TimeZoneInfo]::ConvertTimeFromUtc([datetime]::UtcNow, $tz)
  $t = Get-Date -Year $nowLocal.Year -Month $nowLocal.Month -Day $nowLocal.Day -Hour $h -Minute $min -Second 0 -Millisecond 0
  if ($t -le $nowLocal) { $t = $t.AddDays(1) }
  [TimeZoneInfo]::ConvertTimeToUtc([datetime]::SpecifyKind($t, 'Unspecified'), $tz)
}
function Set-LimitUntil($utc) { [IO.File]::WriteAllText('C:\Users\thele\source\_claude\state\limit-until.txt', $utc.AddMinutes(2).ToString('o'), (New-Object Text.UTF8Encoding $false)) }
function Limit-Active {
  $f = 'C:\Users\thele\source\_claude\state\limit-until.txt'
  if (-not (Test-Path $f)) { return $false }
  try { $until = [datetime]::Parse((Get-Content $f -Raw -ErrorAction Stop).Trim(), $null, 'RoundtripKind') } catch { Write-BoardLog "Limit-Active: unreadable $f : $($_.Exception.Message)"; return $true }   # unreadable marker: assume the limit is on (fail closed), file left as is
  if (-not ($until -gt [datetime]::UtcNow)) { return $false }
  # the marker came from a message ("resets 3:50pm"); if the user got past the limit another way, the router's rate-limit file shows quota left, newer than the marker: clear it
  try {
    $w = (Get-Content 'C:\Users\thele\source\discord-router\state\router\rate-limits.json' -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop).windows.five_hour
    $seen = [DateTimeOffset]::FromUnixTimeMilliseconds([int64]$w.t).UtcDateTime
    if ([int]$w.left -ge 5 -and $seen -gt (Get-Item $f).LastWriteTimeUtc) { Remove-Item $f -Force; return $false }
  } catch { Write-BoardLog "Limit-Active: router rate-limits.json not usable, marker kept: $($_.Exception.Message)" }
  $true
}

# The card (issue number in thelenorith/work) a PR belongs to: the builder puts "Work: thelenorith/work#N" in the PR body. Every background agent session must name its card
# in its first prompt or run in a worktree named card-review-N, because the cost page attributes spend to issues from exactly those two places. $null = untracked.
function Get-PrCard([string]$Url) {   # THROWS when a lookup fails: $null means "no card", a failed lookup must not look like it (Ensure-PrCard would file a duplicate card)
  if ($Url -cnotmatch ('^' + $script:PrUrlRx + '$')) { throw "Get-PrCard: not a PR url: $Url" }
  $b = Invoke-TimedJson 'gh' @('pr','view',$Url,'--json','body') 30
  if ($global:TimedExit -ne 0) { $m = "Get-PrCard: gh pr view failed for $Url (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }
  $m = [regex]::Match([string]$b.body, 'thelenorith/work#(\d+)')
  if ($m.Success) { return $m.Groups[1].Value }
  # not in the PR body: a card that lists this PR (board.ps1 link / need) in its description
  # GitHub search is fuzzy: look for the PR number, then keep only cards whose description really has the full URL on a Deliverables line
  $num = ($Url -split '/')[-1]
  $found = Invoke-TimedJson 'gh' @('issue','list','-R','thelenorith/work','--state','all','--search',"pull/$num in:body",'--json','number') 30
  if ($global:TimedExit -ne 0) { $m = "Get-PrCard: gh issue list failed for $Url (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }
  foreach ($n in @(@($found) | ForEach-Object { $_.number } | Where-Object { "$_" -match '^\d+$' })) {
    $iss = Invoke-TimedJson 'gh' @('issue','view',"$n",'-R','thelenorith/work','--json','body') 30
    if ($global:TimedExit -ne 0) { $m = "Get-PrCard: gh issue view $n failed (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $m; throw $m }
    if ([string]$iss.body -match '(?m)^- \[[ xX]\] .*' + [regex]::Escape($Url) + '(?!\d)') { return [string]$n }   # (?!\d): pull/1 must not match a card that lists pull/12
  }
  $null
}
# Every background agent must tie to a card (user rule 2026-11-26). A PR nobody registered gets a card here, once, so its sessions are always attributable.
function Ensure-PrCard([string]$Url) {
  $c = Get-PrCard $Url; if ($c) { return $c }
  $tj = Invoke-TimedJson 'gh' @('pr','view',$Url,'--json','title') 30
  if ($global:TimedExit -ne 0) { Write-BoardLog "Ensure-PrCard: gh pr view failed for $Url (exit $global:TimedExit): $global:TimedErr"; return $null }   # no card made without a title
  # PR-author text goes into a card: one line, no markup, no mentions, length cap (the url is validated by Get-PrCard)
  $t = ([string]$tj.title -replace '[\r\n]+', ' ' -replace '[`@\[\]<>]', '' -replace '\s+', ' ').Trim(); if ($t.Length -gt 120) { $t = $t.Substring(0, 120) }
  $bargs = @('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',(Join-Path $PSScriptRoot 'board.ps1'),'new',"PR work: $t",'-Body',"Automatic card so the agent work on $Url is tracked and its cost is attributed.`n`n## Deliverables`n- [ ] pr: $t $Url")
  $out = [string](Invoke-Timed 'powershell.exe' $bargs 240)
  if ($global:TimedExit -ne 0) { Write-BoardLog "Ensure-PrCard: board.ps1 new failed for $Url (exit $global:TimedExit): $global:TimedErr"; return $null }
  $out += "`n$global:TimedErr"   # the original merged stderr into the output
  $m = [regex]::Match($out, 'issues/(\d+)'); if ($m.Success) { $m.Groups[1].Value } else { Write-BoardLog "Ensure-PrCard: no issue url in board.ps1 output for $Url"; $null }
}
# RULE: every PR must be rebasable (GitHub refuses rebase-and-merge when the branch has merge commits). $true when no commit of the PR has two parents.
function Test-PrLinear([string]$Url) {
  $m = [regex]::Match($Url, '^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$'); if (-not $m.Success) { $e = "Test-PrLinear: not a PR url: $Url"; Write-BoardLog $e; throw $e }   # unknown url: fail closed, never "linear"
  $pages = Invoke-TimedJson 'gh' @('api',"repos/$($m.Groups[1].Value)/$($m.Groups[2].Value)/pulls/$($m.Groups[3].Value)/commits",'--paginate','--slurp') 120
  if ($global:TimedExit -ne 0) { $e = "Test-PrLinear: gh api failed for $Url (exit $global:TimedExit): $global:TimedErr"; Write-BoardLog $e; throw $e }   # unknown is not "linear" and not "has merge commits": the caller stops
  $cs = @(Flat $pages)
  -not @($cs | Where-Object { @($_.parents).Count -gt 1 }).Count
}

# Deterministic session ids (UUIDv5) and live/transcript checks used by the dispatcher (restored: an earlier edit of this file had cut them off).
function New-SessionId([string]$Name) {   # UUIDv5 (DNS namespace + UTF-8 name): same name, same id
  $ns = [byte[]](0x6b,0xa7,0xb8,0x10,0x9d,0xad,0x11,0xd1,0x80,0xb4,0x00,0xc0,0x4f,0xd4,0x30,0xc8)
  $sha = [Security.Cryptography.SHA1]::Create()
  $h = $sha.ComputeHash([byte[]]($ns + [Text.Encoding]::UTF8.GetBytes($Name)))
  $b = New-Object byte[] 16; [Array]::Copy($h, $b, 16)
  $b[6] = ($b[6] -band 0x0f) -bor 0x50; $b[8] = ($b[8] -band 0x3f) -bor 0x80
  $x = ($b | ForEach-Object { $_.ToString('x2') }) -join ''
  '{0}-{1}-{2}-{3}-{4}' -f $x.Substring(0,8), $x.Substring(8,4), $x.Substring(12,4), $x.Substring(16,4), $x.Substring(20,12)
}
function Test-SessionTranscript([string]$Id) { [bool](Get-ChildItem (Join-Path $env:USERPROFILE '.claude\projects') -Directory -ErrorAction SilentlyContinue | Where-Object { Test-Path (Join-Path $_.FullName "$Id.jsonl") }) }
function Test-SessionLive([string]$Id) { [bool](Get-CimInstance Win32_Process -Filter "Name='claude.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Id) }) }

# What the dispatcher does for a card that is waiting:user, assigned to the user, or in Refinement (rules: work spec 57). Returns one word; pure, so selftest-assignment.ps1 can test it.
# need-refine / need-parked = add an action for the user; clear = all boxes ticked (drop label + assignee); unassign = card does not need the user; none = leave alone.
function Get-UserAssignmentAction($c, [string]$body) {
  $sec = [regex]::Match($body, '(?ms)^## Your actions\s*(.*?)(?=^## |\z)').Groups[1].Value + "`n" + [regex]::Match($body, '(?ms)^## Verification\s*(.*?)(?=^## |\z)').Groups[1].Value   # a @jewzaam: verification line is a user action too (card #75)
  $open = $sec -match '(?m)^\s*- \[ \] @jewzaam:'; $any = $sec -match '(?m)^\s*- \[[ xX]\] @jewzaam:'
  if ($c.state -eq 'refinement') { if ($open) { return 'none' } else { return 'need-refine' } }   # Refinement is the user's bucket: it always carries an unticked action
  if (-not $any) {
    if ($c.flags -contains 'waiting:user' -and $c.flags -notcontains 'agent-reviewed') { return 'need-parked' }
    if ($c.assignees -contains 'jewzaam' -and $c.state -ne 'user-review') { return 'unassign' }   # user-review gets its action from the user-review step
    return 'none'
  }
  if (-not $open) { return 'clear' }
  'none'
}

# ---- per-PR card state (card #58): draft/ready, rounds and review order follow the individual PR, never the whole card ----
$script:PrUrlRx = 'https://github\.com/[^/\s]+/[^/\s]+/pull/\d+'
function Get-PrRoundCount($labels) { @(@($labels) | Where-Object { $_ -cmatch '^review[1-3]_done$' }).Count }   # round labels are per PR; the fourth never exists
function Test-PrToDraft([int]$Crit, [int]$Imp, [int]$Rounds) { ($Crit + $Imp) -gt 0 -and $Rounds -lt 3 }   # back to draft only for a PR the builder must fix and may still re-review
# Review and merge order: the "## PR order" section of the card body (one PR url per line), then every other PR in the order given (= order opened).
function Get-PrOrder([string]$Body, [string[]]$Opened) {
  $m = [regex]::Match("$Body", '(?ms)^## PR order\s*$(.*?)(?=^## |\z)')
  $listed = if ($m.Success) { @([regex]::Matches($m.Groups[1].Value, $script:PrUrlRx) | ForEach-Object { $_.Value }) } else { @() }
  @(@($listed) + @($Opened) | Where-Object { $_ } | Select-Object -Unique)
}
function Get-PrLastResult([string]$Url) {   # newest agent-review result of this PR (any head sha): status, critical, important
  $rk = (("$Url@") -replace '[^A-Za-z0-9]+', '-').Trim('-')
  $d = 'C:\Users\thele\source\_claude\state\pr-review\results'
  $f = Get-ChildItem $d -Filter "$rk-*.json" -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*.findings.json' -and $_.Name -notlike '*.standards.json' } | Sort-Object LastWriteTime | Select-Object -Last 1
  if ($f) { Read-BoardJson $f.FullName } else { $null }   # an unreadable result file is logged and thrown, not read as "no result"
}
function Set-PrDraftState([string]$Url, [bool]$Draft, [string]$Why) {   # one line on the PR for every change, so it never looks like churn
  if ($Url -cnotmatch ('^' + $script:PrUrlRx + '$')) { Write-BoardLog "Set-PrDraftState: not a PR url: $Url"; return }
  $pv = Invoke-TimedJson 'gh' @('pr','view',$Url,'--json','isDraft') 30
  if ($global:TimedExit -ne 0) { Write-BoardLog "Set-PrDraftState: gh pr view failed for $Url (exit $global:TimedExit): $global:TimedErr"; return }   # state unknown: change nothing
  $isDraft = [bool]$pv.isDraft
  if ($isDraft -eq $Draft) { return }
  $ra = @('pr','ready',$Url); if ($Draft) { $ra += '--undo' }
  $null = Invoke-Timed 'gh' $ra 30
  if ($global:TimedExit -ne 0) { Write-BoardLog "Set-PrDraftState: gh pr ready failed for $Url (exit $global:TimedExit): $global:TimedErr"; return }   # the toggle failed: no note, so the PR never carries a false or repeated one
  # $Why is built by the callers from counts; still strip markup, mentions and fences and cap it before it goes on the PR
  $why = ([string]$Why -replace '[\r\n]+', ' ' -replace '[`@<>\[\]]', '' -replace 'https?://\S+', '' -replace '\s+', ' ').Trim(); if ($why.Length -gt 200) { $why = $why.Substring(0, 200) }
  $null = Invoke-Timed 'gh' @('pr','comment',$Url,'--body',"[board] this PR is now $(if ($Draft) { 'draft' } else { 'ready' }): $why") 30
  if ($global:TimedExit -ne 0) { Write-BoardLog "Set-PrDraftState: gh pr comment failed for $Url (exit $global:TimedExit): $global:TimedErr" }
}
# The card's own PRs: the pr: lines under ## Deliverables plus the PRs of the builder's "[board] built:" comments. A PR url merely MENTIONED in the body or a comment (evidence from another card, a link in prose) is not this card's PR: card 69 could not close because it quoted card 67's open PR.
function Get-CardPrUrls($Issue) {
  $built = (@($Issue.comments | ForEach-Object { $_.body } | Where-Object { $_ -match '^\[board\] built:' }) -join "`n")
  @((@(Get-DeliverablePrUrls ([string]$Issue.body)) + @([regex]::Matches($built, $script:PrUrlRx) | ForEach-Object { $_.Value })) | Select-Object -Unique)
}
# --- card #60: the card's PRs in priority order, one reviewed per run ---
function Get-DeliverablePrUrls([string]$Body) {   # "- [ ] pr: <title> <url>" lines under ## Deliverables, in listed order, checked or not
  $m = [regex]::Match("$Body", '(?ms)^## Deliverables\s*$(.*?)(?=^## |\z)'); if (-not $m.Success) { return @() }
  @($m.Groups[1].Value -split "`r?`n" | Where-Object { $_ -match '^\s*- \[[ xX]\]\s*pr:' } | ForEach-Object { [regex]::Matches($_, $script:PrUrlRx) | ForEach-Object { $_.Value } } | Select-Object -Unique)
}
function Select-ReviewPr($Prs) { @($Prs | Where-Object { $_.state -eq 'OPEN' -and -not $_.isDraft } | Select-Object -First 1) }   # $Prs: ordered objects {url,state,isDraft,mergeable}
function Get-NotReadyText($Prs) {   # what must change on each remaining open PR (all are draft or otherwise not reviewable)
  @($Prs | Where-Object { $_.state -eq 'OPEN' } | ForEach-Object { "- $($_.url): $(if ($_.isDraft) { 'move out of draft' } else { 'not reviewable' })$(if ($_.mergeable -eq 'CONFLICTING') { '; fix the merge conflict (rebase onto its base)' })" }) -join "`n"
}

# Builder progress (card #65): a builder run that pushed a new commit is progress, not a failed attempt.
function Get-CardHeads([int]$Issue) {   # worktree path -> @{sha; ahead} for every <repo>\.worktrees\card-<n> under the source root; unreadable = absent
  $h = @{}
  foreach ($wt in @(Get-ChildItem 'C:\Users\thele\source\*\.worktrees' -Directory -ErrorAction SilentlyContinue | ForEach-Object { Join-Path $_.FullName "card-$Issue" } | Where-Object { Test-Path $_ })) {
    $sha = ([string](Invoke-Timed 'git' @('-C',$wt,'rev-parse','HEAD') 30)).Trim(); if ($global:TimedExit -ne 0 -or -not $sha) { Write-BoardLog "Get-CardHeads: rev-parse failed in $wt (exit $global:TimedExit): $global:TimedErr"; continue }   # no sha = no baseline = no progress counted
    $ahead = ([string](Invoke-Timed 'git' @('-C',$wt,'rev-list','--count','HEAD','--not','main') 30)).Trim(); if ($global:TimedExit -ne 0 -or $ahead -notmatch '^\d+$') { Write-BoardLog "Get-CardHeads: rev-list failed in $wt (exit $global:TimedExit): $global:TimedErr"; $ahead = 0 }
    $h[$wt] = @{ sha = [string]$sha; ahead = [int]$ahead }
  }
  $h
}
function Test-BuilderProgress($Start, $End) {   # $Start/$End: path -> @{sha; ahead}. New sha on a known worktree, or a worktree new this run that is ahead of main. No readable sha = no progress.
  foreach ($p in @($End.Keys)) {
    if ($Start -and $Start.ContainsKey($p)) { if ($End[$p].sha -ne $Start[$p].sha) { return $true } }
    elseif ($End[$p].ahead -gt 0) { return $true }
  }
  $false
}
function Get-BuilderRunResult([int]$Failed, [int]$Progress, [bool]$Made, [int]$MaxProgress = 10) {   # -> new counters + whether to raise a need
  if ($Made) { $Progress++; [pscustomobject]@{ failed = 0; progress = $Progress; need = ($Progress -gt $MaxProgress); why = 'slicing is not converging' } }
  else { $Failed++; [pscustomobject]@{ failed = $Failed; progress = $Progress; need = ($Failed -ge 2); why = 'stopped twice without finishing' } }
}
function Read-Heads($o) { $h = @{}; if ($o) { foreach ($p in $o.PSObject.Properties) { $h[$p.Name] = @{ sha = [string]$p.Value.sha; ahead = [int]$p.Value.ahead } } }; $h }   # worker.json heads back to hashtables
# --- card #69: a builder run that ends with the work done is a finished run, not a failed attempt ---
function Test-BuilderFinished($Comments, $Prs) {   # $Comments: bodies; $Prs: {state,isDraft} per Deliverables PR, or $null when the lookup failed (counts as not finished)
  if ($null -eq $Prs -or @($Prs).Count -eq 0) { return $false }
  if (-not @(@($Comments) | Where-Object { $_ -like '`[board`] built:*' })) { return $false }
  -not @(@($Prs) | Where-Object { $_.state -ne 'OPEN' -or $_.isDraft })
}

# --- card #72: cards blocked by other cards (GitHub's native blockedBy field) ---
function Get-OpenBlockers([string]$Repo = 'thelenorith/work') {   # ONE query per pass (paged by 100 open issues): card number -> sorted open blocker numbers; cards without an open blocker are absent
  $own,$name = $Repo -split '/'; $r = @{}; $after = $null
  $q = 'query($o:String!,$n:String!,$c:String){repository(owner:$o,name:$n){issues(states:OPEN,first:100,after:$c){pageInfo{hasNextPage endCursor} nodes{number blockedBy(first:50){pageInfo{hasNextPage} nodes{number state}}}}}}'
  for ($page = 0; $page -lt 100; $page++) {
    $a = @('api','graphql','-f',"query=$q",'-f',"o=$own",'-f',"n=$name"); if ($after) { $a += @('-f',"c=$after") }
    $jr = Invoke-TimedJson 'gh' $a 60
    if ($global:TimedExit -ne 0) { Write-BoardLog "Get-OpenBlockers: gh failed (exit $global:TimedExit): $global:TimedErr"; return $null }
    $j = $jr.data.repository.issues
    if (-not $j) { Write-BoardLog 'Get-OpenBlockers: graphql returned no issues node'; return $null }   # lookup failed: $null (not an empty table); the caller must not treat it as "nothing is blocked"
    foreach ($i in $j.nodes) {
      if ($i.blockedBy.pageInfo.hasNextPage) { Write-BoardLog "Get-OpenBlockers: card $($i.number) has more than 50 blockers"; return $null }   # more than 50 blockers on one card: cannot know the open set, count as a failed lookup
      $o = @($i.blockedBy.nodes | Where-Object { $_.state -eq 'OPEN' } | ForEach-Object { [int]$_.number } | Sort-Object); if ($o.Count) { $r["$($i.number)"] = $o }
    }
    if (-not $j.pageInfo.hasNextPage) { return $r }; $after = $j.pageInfo.endCursor
  }
  Write-BoardLog 'Get-OpenBlockers: more than 10000 open cards'; $null   # 10000 open cards: never expected; fail rather than truncate
}
# What the dispatcher does with a card that has open blockers. $State = the card states of Board-Cards (request, refinement, ready, implementation, agent-review, user-review).
# none = leave alone (also Backlog/Refinement: the user still approves their spec); skip = Ready card, no builder; park = move to Ready, unassign the user, clear waiting:user;
# park-stop = same, and end the live builder first (its worktree and session id stay, so the same session resumes later).
function Get-BlockedAction([string]$State, $Open, [bool]$LiveBuilder) {
  if (-not @($Open | Where-Object { $_ }).Count -or $State -in 'request','refinement','verify','done') { return 'none' }
  if ($State -eq 'ready') { return 'skip' }
  if ($LiveBuilder) { return 'park-stop' }
  'park'
}
function Get-BlockerKey($Open) { (@($Open | Sort-Object) -join ',') }   # the comment is posted once per distinct key

# ---- Verify stage (card #75): checks the builder cannot prove before merge have their own column, section and owner ----
# A line under "## Verification": "- [ ] @verifier: <check> (prepare: restart-router)" or "@jewzaam:". The closer adds "; request <id>" after filing the preparation (and "; refiled" once if it was lost).
function Get-VerifyLines([string]$Body) {
  $in = $false
  foreach ($l in ($Body -split "`r?`n")) {
    if ($l -match '^##\s+(.*?)\s*$') { $in = ($Matches[1] -eq 'Verification'); continue }
    if (-not ($in -and $l -match '^\s*- \[([ xX])\]\s*(.*)$')) { continue }
    $chk = $Matches[1] -ne ' '; $t = $Matches[2]
    $own = if ($t -match '^@verifier:') { 'verifier' } elseif ($t -match '^@jewzaam:') { 'jewzaam' } else { '' }
    $prep = ''; $req = ''; $refiled = $false
    if ($t -match '\(prepare:\s*([\w-]+)(?:;\s*request\s+([\w-]+))?(;\s*refiled)?\s*\)') { $prep = $Matches[1]; $req = [string]$Matches[2]; $refiled = [bool]$Matches[3] }
    [pscustomobject]@{ line = $l; checked = $chk; owner = $own; prepare = $prep; request = $req; refiled = $refiled }
  }
}
function Get-RequestStatus([string]$Id) {   # request.ps1 files: new, doing, done (state\requests); anything else is lost
  $r = 'C:\Users\thele\source\_claude\state\requests'
  if (Test-Path (Join-Path $r "done\$Id.json")) { return 'done' }
  if ((Test-Path (Join-Path $r "new\$Id.json")) -or (Test-Path (Join-Path $r "doing\$Id.json")) -or (Test-Path (Join-Path $r "orchestrator\$Id.json"))) { return 'pending' }
  'lost'
}
function Get-PrepareStep($Line, [string]$ReqStatus) {   # one open verification line -> ready | wait | file | refile | need
  if (-not $Line.prepare) { return 'ready' }
  if ($Line.prepare -cnotmatch '^(restart-router|orchestrator)$') { return 'need' }   # unknown type: a user action, never silent
  if (-not $Line.request) { return 'file' }
  switch ($ReqStatus) { 'done' { 'ready' } 'pending' { 'wait' } default { if ($Line.refiled) { 'need' } else { 'refile' } } }
}
function Get-CardWorker([string]$State, $Lines, [scriptblock]$ReqStatus = { param($id) Get-RequestStatus $id }) {   # who the dispatcher starts for a card: builder | verifier | none. Verify is never a builder's column.
  if ($State -eq 'ready') { return 'builder' }
  if ($State -ne 'verify') { return 'none' }
  foreach ($l in @($Lines | Where-Object { -not $_.checked -and $_.owner -eq 'verifier' })) { if ((Get-PrepareStep $l $(if ($l.prepare -and $l.request) { & $ReqStatus $l.request } else { "" })) -eq 'ready') { return 'verifier' } }
  'none'
}
function Set-VerifyRequest([string]$Body, [string]$Prepare, [string]$Id, [switch]$Refiled) {   # write the request id on every open line that names this preparation (one request per type per card; replaces an older id)
  $in = $false; $out = foreach ($l in ($Body -split "`r?`n")) {
    if ($l -match '^##\s+(.*?)\s*$') { $in = ($Matches[1] -eq 'Verification'); $l; continue }
    if ($in -and $l -match '^\s*- \[ \]' -and $l -match "\(prepare:\s*$([regex]::Escape($Prepare))\s*(;[^)]*)?\)") { $l -replace '\(prepare:[^)]*\)', "(prepare: $Prepare; request $Id$(if ($Refiled) { '; refiled' }))" } else { $l }
  }
  $out -join "`n"
}
function Get-VerifyEntry([string]$Body) {   # what the closer does when a built card enters Verify: prepare types to file (distinct), and whether the user has a line (assign + waiting:user)
  $open = @(Get-VerifyLines $Body | Where-Object { -not $_.checked })
  [pscustomobject]@{ open = $open.Count; prepare = @($open | Where-Object { $_.prepare } | ForEach-Object { $_.prepare } | Select-Object -Unique); user = [bool]@($open | Where-Object { $_.owner -eq 'jewzaam' }).Count }
}
function Get-PrepareToFile([string]$Body, [scriptblock]$ReqStatus = { param($id) Get-RequestStatus $id }) {   # preparation types the closer files on entry to Verify: one per type, none while a request of that type is still pending
  $open = @(Get-VerifyLines $Body | Where-Object { -not $_.checked -and $_.prepare -cmatch '^(restart-router|orchestrator)$' })
  foreach ($t in @($open | ForEach-Object { $_.prepare } | Select-Object -Unique)) {
    if (-not @($open | Where-Object { $_.prepare -eq $t -and $_.request -and (& $ReqStatus $_.request) -eq 'pending' })) { $t }
  }
}
function Test-VerifyClosable([string]$Body, $OpenBuildBoxes) { -not @($OpenBuildBoxes).Count -and -not @(Get-VerifyLines $Body | Where-Object { -not $_.checked }).Count }   # the closer closes a Verify card only when every box is ticked
function Get-VerifierRunResult([int]$Count, [bool]$StillInVerify) {   # a verifier run ended: its own counter (never the builder's); 2 runs that left the card in Verify raise a user action
  if (-not $StillInVerify) { return [pscustomobject]@{ count = 0; need = $false } }
  $n = $Count + 1; [pscustomobject]@{ count = [Math]::Min($n, 2); need = ($n -ge 2) }
}

# --- card #77: a builder run that ends while its own processes still run is parked, not failed (job-supervisor.ps1 keeps the list per run) ---
function Read-JobState([string]$File) { if (Test-Path $File) { try { Get-Content $File -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop } catch { Write-BoardLog "Read-JobState: unreadable $File : $($_.Exception.Message)"; $null } } }   # unreadable = no job info (callers judge as before card #77); the file is not touched
# $Job = parsed supervisor file or $null; -> 'judge' (as before card #77) | 'wait' (the supervisor is still taking its after-exit snapshot) | 'park' (survivors still run) | 'resume' (survivors ended already)
function Get-RunEndAction($Job, [bool]$SupervisorAlive) {
  if (-not $Job) { return 'judge' }
  if ($null -eq $Job.survivors) { if ($SupervisorAlive) { return 'wait' } else { return 'judge' } }
  if (@($Job.survivors).Count -eq 0) { return 'judge' }
  if ($Job.done) { return 'resume' }
  if ($SupervisorAlive) { return 'park' }
  'judge'   # supervisor gone without finishing (host loss): nothing is tracked any more
}
# A live run is hung only on evidence: transcript silent for more than $Minutes AND no active process in its job besides the run itself. Age alone is never evidence.
function Test-RunHung($LastEntryUtc, [datetime]$NowUtc, [int]$ActiveOther, [int]$Minutes = 30) {
  if ($null -eq $LastEntryUtc -or $ActiveOther -gt 0) { return $false }
  (($NowUtc.ToUniversalTime() - ([datetime]$LastEntryUtc).ToUniversalTime()).TotalMinutes -gt $Minutes)
}
function Get-TranscriptLastEntry([string]$Id, [string]$ProjectsDir = (Join-Path $env:USERPROFILE '.claude\projects')) {   # UTC time of the last timestamped entry, else the file's write time, else $null
  $f = Get-ChildItem $ProjectsDir -Directory -ErrorAction SilentlyContinue | ForEach-Object { Join-Path $_.FullName "$Id.jsonl" } | Where-Object { Test-Path $_ } | Select-Object -First 1
  if (-not $f) { return $null }
  $ls = @(Get-Content $f -Tail 5 -Encoding utf8); for ($i = $ls.Count - 1; $i -ge 0; $i--) { try { $t = ($ls[$i] | ConvertFrom-Json).timestamp; if ($t) { return ([datetime]::Parse([string]$t, $null, 'RoundtripKind')).ToUniversalTime() } } catch { Write-BoardLog "Get-TranscriptLastEntry: line unparseable in $f (trying the previous line): $($_.Exception.Message)" } }
  (Get-Item $f).LastWriteTimeUtc
}
function Format-JobList($Procs) {   # one line per process: name, command line, minutes it ran (or "running")
  @($Procs | ForEach-Object {
    $mins = if ($_.end) { [math]::Round((([datetime]::Parse([string]$_.end, $null, 'RoundtripKind')) - ([datetime]::Parse([string]$_.start, $null, 'RoundtripKind'))).TotalMinutes, 1).ToString() + ' min' } else { 'running' }
    $c = [string]$_.cmd; if ($c.Length -gt 200) { $c = $c.Substring(0, 200) + '...' }
    "- $($_.name) (pid $($_.pid), $mins): $c" }) -join "`n"
}

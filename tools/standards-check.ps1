# Run the jewzaam-reviews standards skill (audit a repository against the standards repo) headlessly on a worktree and report counts.
# standards-check.ps1 -Worktree <dir> [-TimeoutMin 40]  ->  one JSON line: status (checked|unable|not-applicable), critical, important, md, json
# The skill is slash-command only (a model session cannot call it), read-only, writes Findings-standards.json/.md at the project root, standards found
# from the standards repo. Counts come from the findings JSON (severity critical|important|suggestion), never from the text.
param([Parameter(Mandatory)][string]$Worktree, [int]$TimeoutMin = 40)
$ErrorActionPreference = 'Continue'
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$out = [ordered]@{ status = 'unable'; critical = 0; important = 0; md = ''; json = ''; note = '' }
$logf = Join-Path (Split-Path $PSScriptRoot -Parent) 'state\standards-check.log'
function Write-CheckLog([string]$Msg) { try { Add-Content $logf "$(Get-Date -Format s) $Worktree : $Msg" -Encoding utf8 -ErrorAction Stop } catch { Write-Warning "log write failed: $($_.Exception.Message): $Msg" } }
if (-not (Test-Path -LiteralPath $Worktree -PathType Container)) { $out.note = "worktree not found: $Worktree"; Write-CheckLog $out.note; $out | ConvertTo-Json -Compress; return }
# stale findings from an earlier run would be read as this run's result: if they cannot be removed the check is unable
Remove-Item (Join-Path $Worktree 'Findings-standards*') -Force -ErrorAction SilentlyContinue   # best-effort; verified right below
if (@(Get-ChildItem $Worktree -Filter 'Findings-standards*' -ErrorAction SilentlyContinue).Count) { $out.note = 'stale Findings-standards files could not be removed'; Write-CheckLog $out.note; $out | ConvertTo-Json -Compress; return }
# the knowledgebase and standards repos are exempt (card 45); worktrees live at <repo>\.worktrees\<name>, plain clones at <repo>
$wt = (Resolve-Path -LiteralPath $Worktree).Path.TrimEnd('\'); $repo = if ($wt -match '[\\/]\.worktrees[\\/]') { ($wt -split '[\\/]\.worktrees[\\/]')[0] } else { $wt }
if ((Split-Path $repo -Leaf) -in 'knowledgebase','standards') { $out.status = 'not-applicable'; $out.note = 'standards review skipped for knowledgebase/standards'; $out | ConvertTo-Json -Compress; return }
$env:ORCH_WORKER = '1'
$log = Join-Path $Worktree '..\standards-check.out'
if ($TimeoutMin -lt 1 -or $TimeoutMin -gt 240) { $out.note = "TimeoutMin out of range (1-240): $TimeoutMin"; Write-CheckLog $out.note; $out | ConvertTo-Json -Compress; return }
$deadline = (Get-Date).AddMinutes($TimeoutMin)   # one budget for the session and the python orchestrator it detaches
try { $p = Start-Process $claude -ArgumentList '-p','"/jewzaam-reviews:standards C:/Users/thele/source/standards"','--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $Worktree -RedirectStandardOutput $log -RedirectStandardError "$log.err" -WindowStyle Hidden -PassThru -ErrorAction Stop }
catch { $out.note = "could not start claude: $($_.Exception.Message)"; Write-CheckLog $out.note; $out | ConvertTo-Json -Compress; return }
$null = $p.Handle
if (-not $p.WaitForExit($TimeoutMin * 60000)) { & taskkill /PID $p.Id /T /F | Out-Null; $out.note = 'timed out'; Write-CheckLog 'claude session timed out and was killed' }   # taskkill: the process may already be gone
elseif ($p.ExitCode -ne 0) { $errTail = ("" + (Get-Content "$log.err" -Raw -Encoding utf8 -ErrorAction SilentlyContinue)).Trim(); if ($errTail.Length -gt 300) { $errTail = $errTail.Substring($errTail.Length - 300) }; Write-CheckLog "claude exited $($p.ExitCode): $errTail" }   # findings are still polled for: the skill's orchestrator may have been detached
# the skill detaches a python orchestrator and the host session can exit early: poll for the findings. The orchestrator's command line does not name the
# worktree, so it counts as running while its own state under <worktree>\.tmp-review is changing (a machine-wide cli.py check would wait on other reviews).
$md = $null; $pollStart = Get-Date
function Test-OrchestratorActive {
  $d = Join-Path $Worktree '.tmp-review'
  if (-not (Test-Path $d)) { return ((Get-Date) - $pollStart).TotalMinutes -lt 3 }
  $newest = Get-ChildItem $d -Recurse -Force -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1   # best effort: a missing listing reads as idle
  [bool]($newest -and ((Get-Date) - $newest.LastWriteTime).TotalMinutes -lt 20)
}
while ((Get-Date) -lt $deadline) {
  $md = Get-ChildItem $Worktree -Filter 'Findings-standards.md' -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($md -or -not (Test-OrchestratorActive)) { break }; Start-Sleep 20 }
if (-not $md -and (Test-OrchestratorActive)) { $out.note = 'timed out'; Write-CheckLog 'orchestrator still running at the deadline; it is left running (its process cannot be told apart from other reviews)' }
$js = Get-ChildItem $Worktree -Filter 'Findings-standards.json' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($md -and $js) {
  try { $raw = Get-Content $js.FullName -Raw -Encoding utf8 -ErrorAction Stop; $null = $raw | ConvertFrom-Json -ErrorAction Stop
    $out.status = 'checked'; $out.md = $md.FullName; $out.json = $js.FullName
    $out.critical = ([regex]::Matches($raw, '"severity"\s*:\s*"critical"')).Count; $out.important = ([regex]::Matches($raw, '"severity"\s*:\s*"important"')).Count
  } catch { $out.note = "findings json unreadable: $($_.Exception.Message)"; Write-CheckLog $out.note }   # stays 'unable': counts are never guessed
} elseif ((Test-Path $log) -and ((Get-Content $log -Raw -Encoding utf8) -match 'NOT_APPLICABLE')) { $out.status = 'not-applicable'; $out.note = 'standards skill reported NOT_APPLICABLE' }
elseif (-not $out.note) { $out.note = "no findings file; see $log" }
$out | ConvertTo-Json -Compress

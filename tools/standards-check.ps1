# Run the jewzaam-reviews standards skill (audit a repository against the standards repo) headlessly on a worktree and report counts.
# standards-check.ps1 -Worktree <dir> [-TimeoutMin 40]  ->  one JSON line: status (checked|unable|not-applicable), critical, important, md, json
# The skill is slash-command only (a model session cannot call it), read-only, writes Findings-standards.json/.md at the project root, standards found
# from the standards repo. Counts come from the findings JSON (severity critical|important|suggestion), never from the text.
param([Parameter(Mandatory)][string]$Worktree, [int]$TimeoutMin = 40)
$ErrorActionPreference = 'Continue'
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$out = [ordered]@{ status = 'unable'; critical = 0; important = 0; md = ''; json = ''; note = '' }
Remove-Item (Join-Path $Worktree 'Findings-standards*') -ErrorAction SilentlyContinue
# the knowledgebase and standards repos are exempt (card 45); worktrees live at <repo>\.worktrees\<name>, plain clones at <repo>
$wt = (Resolve-Path $Worktree).Path.TrimEnd('\'); $repo = if ($wt -match '[\\/]\.worktrees[\\/]') { ($wt -split '[\\/]\.worktrees[\\/]')[0] } else { $wt }
if ((Split-Path $repo -Leaf) -in 'knowledgebase','standards') { $out.status = 'not-applicable'; $out.note = 'standards review skipped for knowledgebase/standards'; $out | ConvertTo-Json -Compress; return }
$env:ORCH_WORKER = '1'
$log = Join-Path $Worktree '..\standards-check.out'
$p = Start-Process $claude -ArgumentList '-p','"/jewzaam-reviews:standards C:/Users/thele/source/standards"','--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $Worktree -RedirectStandardOutput $log -RedirectStandardError "$log.err" -WindowStyle Hidden -PassThru
$null = $p.Handle
if (-not $p.WaitForExit($TimeoutMin * 60000)) { & taskkill /PID $p.Id /T /F | Out-Null; $out.note = 'timed out' }
# the skill detaches a python orchestrator and the host session can exit early: poll for the findings
$deadline = (Get-Date).AddMinutes($TimeoutMin); $md = $null
while ((Get-Date) -lt $deadline) {
  $md = Get-ChildItem $Worktree -Filter 'Findings-standards.md' -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($md -or -not (Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*cli.py*' })) { break }; Start-Sleep 20 }
$js = Get-ChildItem $Worktree -Filter 'Findings-standards.json' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($md -and $js) {
  $raw = Get-Content $js.FullName -Raw -Encoding utf8
  $out.status = 'checked'; $out.md = $md.FullName; $out.json = $js.FullName
  $out.critical = ([regex]::Matches($raw, '"severity"\s*:\s*"critical"')).Count; $out.important = ([regex]::Matches($raw, '"severity"\s*:\s*"important"')).Count
} elseif ((Test-Path $log) -and ((Get-Content $log -Raw -Encoding utf8) -match 'NOT_APPLICABLE')) { $out.status = 'not-applicable'; $out.note = 'standards skill reported NOT_APPLICABLE' }
elseif (-not $out.note) { $out.note = "no findings file; see $log" }
$out | ConvertTo-Json -Compress

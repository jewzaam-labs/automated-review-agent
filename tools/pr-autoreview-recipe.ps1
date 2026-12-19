# Review-side recipe of the PR autoreview (host-side port of jewzaam/openshell-sandbox pr-autoreview-recipes/jewzaam-review.sh; no sandbox).
# Runs against a throwaway worktree of the PR head. 1) /jewzaam-reviews:review  2) adjudicate in a fresh claude session
# 3) apply + verify mechanically (pr-autoreview-apply.py)  4) copy the Findings files to -Out. Exit 0 only when the files exist.
# Never gets GitHub write access in spirit: it posts nothing, the host script posts. Every failure prints one line saying which step failed and why.
param([Parameter(Mandatory)][string]$Clone, [Parameter(Mandatory)][string]$Pr, [Parameter(Mandatory)][string]$BaseRef, [Parameter(Mandatory)][string]$Out, [string]$Prior = '')
$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'git-lib.ps1')
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$env:REVIEW_ORCHESTRATOR_HARNESS = 'claude'; $env:REVIEW_ORCHESTRATOR_MODEL_DEEP = 'sonnet'; $env:REVIEW_ORCHESTRATOR_MODEL_FOCUSED = 'haiku'   # sonnet/haiku only (owner rule 2026-11-26)
$env:ORCH_WORKER = '1'
New-Item -ItemType Directory -Force $Out | Out-Null
# The PR is untrusted: its own agent config must not reach the claude sessions below. Fail closed: no session starts when it cannot be removed.
try { Clear-UntrustedAgentConfig $Clone } catch { Write-Output "cannot strip the PR's agent config, no review started: $($_.Exception.Message)"; exit 1 }
Start-Transcript -Path (Join-Path $Out 'recipe.transcript') -Force | Out-Null
function Find-Findings { Get-ChildItem $Clone -Filter 'Findings-review*.json' -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1 }
# True when the detached orchestrator of THIS review is still working: it writes its intermediate state under <worktree>\.tmp-review. A machine-wide
# "any cli.py process" check would also wait on the other parallel reviews (their orchestrators carry no worktree in their command line).
$waitStart = Get-Date
function Test-ReviewActive {
  $d = Join-Path $Clone '.tmp-review'
  if (-not (Test-Path $d)) { return ((Get-Date) - $waitStart).TotalMinutes -lt 3 }   # the orchestrator is still starting
  $newest = Get-ChildItem $d -Recurse -Force -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  [bool]($newest -and ((Get-Date) - $newest.LastWriteTime).TotalMinutes -lt 20)
}
# Runs one claude -p step. $true = it exited 0 within the time limit; otherwise $false with the reason (timeout, exit code, or the first stderr line) in $script:StepWhy.
function Run-Claude([string]$step, [string]$prompt, [string]$outFile, [int]$ms) {
  try {
    $p = Start-Process $claude -ArgumentList '-p',('"' + ($prompt -replace '"','\"') + '"'),'--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $Clone -RedirectStandardOutput $outFile -RedirectStandardError ($outFile + '.err') -WindowStyle Hidden -PassThru -ErrorAction Stop
  } catch { $script:StepWhy = "$step could not start claude: $($_.Exception.Message)"; return $false }
  $null = $p.Handle
  if (-not $p.WaitForExit($ms)) { $null = taskkill /PID $p.Id /T /F 2>&1; $script:StepWhy = "$step timed out after $([int]($ms / 60000)) min"; return $false }
  if ($p.ExitCode -ne 0) { $script:StepWhy = "$step exited $($p.ExitCode): $((Get-Content ($outFile + '.err') -TotalCount 1 -ErrorAction SilentlyContinue) -join ' ')"; return $false }
  $true
}
Get-ChildItem $Clone -Filter 'Findings-review*' -ErrorAction SilentlyContinue | Remove-Item -Force   # an earlier attempt's files must not stand in
# 1. review (the skill detaches its python orchestrator and the host session exits early: poll for the findings file). One deadline for host wait + polling.
$deadline = (Get-Date).AddMinutes(90)
if (-not (Run-Claude 'step 1 (review)' "/jewzaam-reviews:review $Pr --base $BaseRef" (Join-Path $Out '01-review.out') ([int][Math]::Max(60000, [Math]::Min(2400000, ($deadline - (Get-Date)).TotalMilliseconds))))) { Write-Output $script:StepWhy }
$f = Find-Findings
while (-not $f -and (Get-Date) -lt $deadline) {
  if (-not (Test-ReviewActive)) { Start-Sleep 5; $f = Find-Findings; break }
  Start-Sleep 20; $f = Find-Findings
}
if (-not $f) { Write-Output "review wrote no Findings-review*.json (orchestrator $(if (Test-ReviewActive) { 'still running at the deadline' } else { 'not running' }))"; exit 1 }
# 2. adjudicate (fresh session: it does not grade its own review)
try {
  $inst = Get-Content 'C:\Users\thele\.claude\plugins\installed_plugins.json' -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json
  $orch = Join-Path @($inst.plugins.'jewzaam-reviews@jewzaam-reviews-marketplace')[0].installPath 'orchestrator\cli.py'
  if (-not (Test-Path $orch)) { throw "orchestrator not found at $orch" }
} catch { Write-Output "cannot locate the jewzaam-reviews orchestrator: $($_.Exception.Message)"; exit 1 }
$base = (Invoke-Timed git @('-C', $Clone, 'merge-base', $BaseRef, 'HEAD') 60 | Select-Object -First 1)
if ($global:TimedExit -ne 0 -or -not $base) { Write-Output "no merge base for ${BaseRef}: $global:TimedErr"; exit 1 }
$base = "$base".Trim()
$adj = Join-Path $Out 'review-adjudication.json'
$prompt = (Get-Content (Join-Path $PSScriptRoot 'pr-autoreview-adjudicate.txt') -Raw -Encoding utf8) + "`n`nRepository (cited paths are relative to it; run git there): $Clone`nFindings file: $($f.FullName)`nMerge base: $base`nWrite the verdict file to: $adj"
$adjOk = Run-Claude 'step 2 (adjudicate)' $prompt (Join-Path $Out '02-adjudicate.out') 1800000
if (-not (Test-Path $adj)) { Write-Output "adjudication wrote no verdict file$(if (-not $adjOk) { " ($script:StepWhy)" })"; exit 1 }
# 3. apply + verify, no model (a mismatch fails the recipe)
$rr = if (Test-Path (Join-Path $Clone '.tmp-review\20-findings')) { $orch } else { '-' }
# apply.py prints the EVIDENCE FAILED lines (a finding whose removal did not verify is kept and posted) and the removed / evidence-failed counts: keep them
$applyOut = Invoke-Timed python @('-I', (Join-Path $PSScriptRoot 'pr-autoreview-apply.py'), $Clone, (Find-Findings).FullName, $base, $adj, $rr, (Join-Path $Out '03-apply.json')) 600
$applyOut | Out-File (Join-Path $Out '03-apply.out') -Encoding utf8
if ($applyOut) { Write-Output ('step 3 (apply/verify): ' + (($applyOut -split "`r?`n" | Where-Object { $_ } | Select-Object -Last 1))) }
if ($global:TimedExit -ne 0) { Write-Output "step 3 (apply/verify) failed (exit $global:TimedExit): $global:TimedErr"; exit 1 }
# 3b. open finding threads from earlier reviews (-Prior): tie new findings to them so they are not posted again (the host filters; no model decides who posts)
if ($Prior -and (Test-Path $Prior)) {
  try { $priorCount = @(Get-Content $Prior -Raw -Encoding utf8 -ErrorAction Stop | ConvertFrom-Json).Count } catch { Write-Output "cannot read the prior threads file $Prior (a review without it would post repeats): $($_.Exception.Message)"; exit 1 }
  if ($priorCount) {
    $mj = Join-Path $Out 'match.json'
    $mp = (Get-Content (Join-Path $PSScriptRoot 'pr-autoreview-match.txt') -Raw -Encoding utf8) + "`n`nRepository: $Clone`nNew findings file: $((Find-Findings).FullName)`nPrior open threads file: $Prior`nWrite the JSON to: $mj"
    $mOk = Run-Claude 'step 4 (thread matching)' $mp (Join-Path $Out '04-match.out') 900000
    if (-not (Test-Path $mj)) { Write-Output "thread matching wrote no match.json$(if (-not $mOk) { " ($script:StepWhy)" })"; exit 1 }   # fail rather than post repeats
  }
}
# 4. hand the findings to the host's post step
try { Get-ChildItem $Clone -Filter 'Findings-review*' | Where-Object { $_.Name -notlike '*supplementary*' } | Copy-Item -Destination $Out -Force -ErrorAction Stop } catch { Write-Output "cannot copy the findings to ${Out}: $($_.Exception.Message)"; exit 1 }
if (-not (Get-ChildItem $Out -Filter 'Findings-review*.json')) { Write-Output "no findings copied"; exit 1 }
exit 0

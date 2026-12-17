# Review-side recipe of the PR autoreview (host-side port of jewzaam/openshell-sandbox pr-autoreview-recipes/jewzaam-review.sh; no sandbox).
# Runs against a throwaway worktree of the PR head. 1) /jewzaam-reviews:review  2) adjudicate in a fresh claude session
# 3) apply + verify mechanically (pr-autoreview-apply.py)  4) copy the Findings files to -Out. Exit 0 only when the files exist.
# Never gets GitHub write access in spirit: it posts nothing, the host script posts.
param([Parameter(Mandatory)][string]$Clone, [Parameter(Mandatory)][string]$Pr, [Parameter(Mandatory)][string]$BaseRef, [Parameter(Mandatory)][string]$Out, [string]$Prior = '')
$ErrorActionPreference = 'Continue'
$claude = 'C:\Users\thele\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe'
$env:REVIEW_ORCHESTRATOR_HARNESS = 'claude'; $env:REVIEW_ORCHESTRATOR_MODEL_DEEP = 'sonnet'; $env:REVIEW_ORCHESTRATOR_MODEL_FOCUSED = 'haiku'   # sonnet/haiku only (owner rule 2026-11-26)
$env:ORCH_WORKER = '1'
New-Item -ItemType Directory -Force $Out | Out-Null
# The PR is untrusted: its own agent config must not reach the claude sessions below (global rule: strip .claude, .mcp.json, CLAUDE.md, AGENTS.md first).
foreach ($n0 in '.claude','.mcp.json','.claude.json','CLAUDE.md','AGENTS.md') { Remove-Item (Join-Path $Clone $n0) -Recurse -Force -ErrorAction SilentlyContinue }
Get-ChildItem $Clone -Recurse -Force -File -Include CLAUDE.md,AGENTS.md,.mcp.json -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } | Remove-Item -Force -ErrorAction SilentlyContinue
Get-ChildItem $Clone -Recurse -Force -Directory -Filter .claude -ErrorAction SilentlyContinue | Where-Object { $_.FullName -notmatch '[\\/]\.git[\\/]' } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Start-Transcript -Path (Join-Path $Out 'recipe.transcript') -Force | Out-Null
function Find-Findings { Get-ChildItem $Clone -Filter 'Findings-review*.json' -ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*supplementary*' } | Select-Object -First 1 }
function Run-Claude([string]$prompt, [string]$outFile, [int]$ms) {
  $p = Start-Process $claude -ArgumentList '-p',('"' + ($prompt -replace '"','\"') + '"'),'--model','sonnet','--dangerously-skip-permissions','--max-turns','60' -WorkingDirectory $Clone -RedirectStandardOutput $outFile -RedirectStandardError ($outFile + '.err') -WindowStyle Hidden -PassThru
  $null = $p.Handle
  if (-not $p.WaitForExit($ms)) { taskkill /PID $p.Id /T /F | Out-Null; return $false }
  $true
}
Get-ChildItem $Clone -Filter 'Findings-review*' -ErrorAction SilentlyContinue | Remove-Item -Force   # an earlier attempt's files must not stand in
# 1. review (the skill detaches its python orchestrator and the host session exits early: poll for the findings file)
if (-not (Run-Claude "/jewzaam-reviews:review $Pr --base $BaseRef" (Join-Path $Out '01-review.out') 2400000)) { Write-Output 'step 1 (review) timed out' }
$deadline = (Get-Date).AddMinutes(40); $f = Find-Findings
while (-not $f -and (Get-Date) -lt $deadline) {
  if (-not (Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*cli.py*' })) { Start-Sleep 5; $f = Find-Findings; break }
  Start-Sleep 20; $f = Find-Findings
}
if (-not $f) { Write-Output "review wrote no Findings-review*.json"; exit 1 }
# 2. adjudicate (fresh session: it does not grade its own review)
$inst = Get-Content 'C:\Users\thele\.claude\plugins\installed_plugins.json' -Raw -Encoding utf8 | ConvertFrom-Json
$orch = Join-Path $inst.plugins.'jewzaam-reviews@jewzaam-reviews-marketplace'[0].installPath 'orchestrator\cli.py'
$base = (git -C $Clone merge-base $BaseRef HEAD 2>$null | Select-Object -First 1)
if (-not $base) { Write-Output "no merge base for $BaseRef"; exit 1 }
$adj = Join-Path $Out 'review-adjudication.json'
$prompt = (Get-Content (Join-Path $PSScriptRoot 'pr-autoreview-adjudicate.txt') -Raw -Encoding utf8) + "`n`nRepository (cited paths are relative to it; run git there): $Clone`nFindings file: $($f.FullName)`nMerge base: $base`nWrite the verdict file to: $adj"
$adjOk = Run-Claude $prompt (Join-Path $Out '02-adjudicate.out') 1800000
if (-not (Test-Path $adj)) { Write-Output "adjudication wrote no verdict file$(if (-not $adjOk) { ' (step 2 timed out)' })"; exit 1 }
# 3. apply + verify, no model (a mismatch fails the recipe)
$rr = if (Test-Path (Join-Path $Clone '.tmp-review\20-findings')) { $orch } else { '-' }
python -I (Join-Path $PSScriptRoot 'pr-autoreview-apply.py') $Clone (Find-Findings).FullName $base $adj $rr (Join-Path $Out '03-apply.json')
if ($LASTEXITCODE -ne 0) { Write-Output "apply/verify failed"; exit 1 }
# 3b. open finding threads from earlier reviews (-Prior): tie new findings to them so they are not posted again (the host filters; no model decides who posts)
if ($Prior -and (Test-Path $Prior) -and @(Get-Content $Prior -Raw -Encoding utf8 | ConvertFrom-Json).Count) {
  $mj = Join-Path $Out 'match.json'
  $mp = (Get-Content (Join-Path $PSScriptRoot 'pr-autoreview-match.txt') -Raw -Encoding utf8) + "`n`nRepository: $Clone`nNew findings file: $((Find-Findings).FullName)`nPrior open threads file: $Prior`nWrite the JSON to: $mj"
  $mOk = Run-Claude $mp (Join-Path $Out '04-match.out') 900000
  if (-not (Test-Path $mj)) { Write-Output "thread matching wrote no match.json$(if (-not $mOk) { ' (step 4 timed out)' })"; exit 1 }   # fail rather than post repeats
}
# 4. hand the findings to the host's post step
Get-ChildItem $Clone -Filter 'Findings-review*' | Where-Object { $_.Name -notlike '*supplementary*' } | Copy-Item -Destination $Out -Force
if (-not (Get-ChildItem $Out -Filter 'Findings-review*.json')) { Write-Output "no findings copied"; exit 1 }
exit 0

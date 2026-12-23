# Shared git helpers (dot-source). Remotes are found by repo URL, never assumed to be named 'origin' (clones of others' repos use 'fork').
# Get-RepoRemote: name of the remote of $Clone whose URL ends in <owner>/<repo>; $Owner may be '' to accept any owner. $null when none matches.
function Get-RepoRemote([string]$Clone, [string]$Owner, [string]$Repo) {
  $own = if ($Owner -in 'jewzaam', 'jewzaam-labs') { 'jewzaam(-labs)?' } elseif ($Owner) { [regex]::Escape($Owner) } else { '[^/:]+' }   # jewzaam-labs repos are the owner's own: a clone made before a move between the two orgs still matches
  $names = Invoke-Timed git @('-C', $Clone, 'remote') 30
  if ($global:TimedExit -ne 0) { return $null }   # unreadable: no remote found, callers stop
  foreach ($n in (("" + $names) -split '\r?\n' | Where-Object { $_ })) {
    $u = Invoke-Timed git @('-C', $Clone, 'remote', 'get-url', $n) 30
    if ($global:TimedExit -ne 0) { continue }
    if (("" + $u).Trim() -match "github\.com[:/]$own/$([regex]::Escape($Repo))(\.git)?/?$") { return $n }
  }
  return $null
}
# Get-DefaultBranchRef: 'remote/branch' (e.g. origin/main) from the remote's HEAD; $null when it cannot be resolved (callers stop with an error).
function Get-DefaultBranchRef([string]$Clone, [string]$Remote) {
  $d = Invoke-Timed git @('-C', $Clone, 'symbolic-ref', '--short', "refs/remotes/$Remote/HEAD") 30
  if ($global:TimedExit -ne 0 -or -not $d) {
    $null = Invoke-Timed git @('-C', $Clone, 'remote', 'set-head', $Remote, '-a') 60   # network call, bounded
    $d = Invoke-Timed git @('-C', $Clone, 'symbolic-ref', '--short', "refs/remotes/$Remote/HEAD") 30
    if ($global:TimedExit -ne 0) { return $null }
  }
  return ("" + $d).Trim()
}
# Add-WorktreeExclude: append '.worktrees/' to .git/info/exclude only when absent.
function Add-WorktreeExclude([string]$Clone) {
  $f = Join-Path $Clone '.git\info\exclude'
  if (-not ((Get-Content $f -ErrorAction SilentlyContinue) -contains '.worktrees/')) { Add-Content $f '.worktrees/' -ErrorAction SilentlyContinue }
}
# Invoke-Timed: run a native command with a hard timeout (default 120 s); kills the whole process tree on expiry. Returns stdout text; sets $global:TimedExit (-1 = timed out) and $global:TimedErr (the end of stderr).
# Exists because a bare `git fetch` once hung 70 min and stalled the PrAutoReview queue. Never call git/gh/python unbounded from scheduled scripts.
function Invoke-Timed([string]$Exe, [string[]]$ArgList, [int]$Secs = 120) {
  $env:GIT_TERMINAL_PROMPT = '0'; $env:GH_PROMPT_DISABLED = '1'
  $o = [IO.Path]::GetTempFileName(); $e = [IO.Path]::GetTempFileName()
  $q = ($ArgList | ForEach-Object { '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' }) -join ' '
  $p = Start-Process $Exe -ArgumentList $q -NoNewWindow -PassThru -RedirectStandardOutput $o -RedirectStandardError $e
  $null = $p.Handle
  if ($p.WaitForExit($Secs * 1000)) { $global:TimedExit = $p.ExitCode } else { taskkill /PID $p.Id /T /F 2>&1 | Out-Null; $global:TimedExit = -1 }
  $r = Get-Content $o -Raw -Encoding utf8 -ErrorAction SilentlyContinue
  $global:TimedErr = ("" + (Get-Content $e -Raw -Encoding utf8 -ErrorAction SilentlyContinue)).Trim()   # last 600 chars of stderr, for the caller's log
  if ($global:TimedErr.Length -gt 600) { $global:TimedErr = $global:TimedErr.Substring($global:TimedErr.Length - 600) }
  Remove-Item $o, $e -Force -ErrorAction SilentlyContinue
  return $r
}
# Invoke-TimedJson: Invoke-Timed + ConvertFrom-Json. On failure, timeout or invalid JSON it returns nothing and leaves $global:TimedExit non-zero and
# $global:TimedErr set. Callers wrap the result in @() and decide by $global:TimedExit, never by emptiness: an empty list is a real answer.
function Invoke-TimedJson([string]$Exe, [string[]]$ArgList, [int]$Secs = 120) {
  $r = Invoke-Timed $Exe $ArgList $Secs
  if ($global:TimedExit -ne 0) { return }
  try {
    $o = $r | ConvertFrom-Json
    # Windows PowerShell 5.1 returns a JSON array as ONE object: an empty list would reach the caller as a single empty array, which @() wraps into a list of one. Unroll it.
    if ($o -is [array]) { $o | ForEach-Object { $_ } } else { $o }
  } catch { $global:TimedExit = 1; $global:TimedErr = "invalid JSON from $Exe : $($_.Exception.Message)" }
}
# Clear-UntrustedAgentConfig: a PR checkout is untrusted, so its agent config (the names below, at any depth outside .git)
# must not reach the claude sessions started in it. Fails closed: throws when anything cannot be removed, the caller must not start a session then.
# The one list of names: sandbox/recipe.sh strips the same names (keep them identical; tests/test_scrub.py checks it).
$script:AgentConfigNames = '.claude', 'CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md', '.mcp.json', '.claude.json', '.agents', '.codex', '.codex-plugin', '.cursor', 'copilot-instructions.md'
function Clear-UntrustedAgentConfig([string]$Root) {
  $hit = @(Get-ChildItem $Root -Recurse -Force -ErrorAction Stop | Where-Object { $_.FullName -notmatch '[\\/]\.git([\\/]|$)' -and $_.Name -in $script:AgentConfigNames })
  foreach ($h in $hit) { if (Test-Path -LiteralPath $h.FullName) { Remove-Item -LiteralPath $h.FullName -Recurse -Force -ErrorAction Stop } }
  $left = @(Get-ChildItem $Root -Recurse -Force -ErrorAction Stop | Where-Object { $_.FullName -notmatch '[\\/]\.git([\\/]|$)' -and $_.Name -in $script:AgentConfigNames })
  if ($left.Count) { throw "untrusted agent config still present after removal: $($left[0].FullName)" }
}

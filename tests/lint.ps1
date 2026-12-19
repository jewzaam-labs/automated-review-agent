# Lint for the defect classes the automated review kept finding in these scripts (see docs in README "Conventions"). Uses the PowerShell AST, so
# strings and comments never trigger it. Exits 1 on any violation.
#  1. empty catch block: a failure must be logged or handled
#  2. native call to gh / git / python / node outside Invoke-Timed / Invoke-TimedJson: unbounded and its exit status is easy to drop
#     (tools/git-lib.ps1 itself is exempt: it defines the wrappers; a deliberate exception carries `# lint-ok: <why>` on the same line)
$bad = 0
$native = 'gh', 'git', 'python', 'node'
foreach ($f in Get-ChildItem -Path (Join-Path $PSScriptRoot '..\tools') -Filter *.ps1 -Recurse) {
    $tokens = $null; $err = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($f.FullName, [ref]$tokens, [ref]$err)
    if ($err -and $err.Count) { $bad++; Write-Host "FAIL $($f.Name): does not parse"; continue }
    $lines = Get-Content $f.FullName
    $skip = { param($n) $lines[$n.Extent.StartLineNumber - 1] -match '#\s*lint-ok:' }
    foreach ($c in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.CatchClauseAst] }, $true)) {
        if ($c.Body.Statements.Count -eq 0 -and -not (& $skip $c)) { $bad++; Write-Host "FAIL $($f.Name):$($c.Extent.StartLineNumber) empty catch block" }
    }
    if ($f.Name -eq 'git-lib.ps1') { continue }
    foreach ($cmd in $ast.FindAll({ $args[0] -is [System.Management.Automation.Language.CommandAst] }, $true)) {
        $name = $cmd.GetCommandName()
        if ($name -in $native -and -not (& $skip $cmd)) { $bad++; Write-Host "FAIL $($f.Name):$($cmd.Extent.StartLineNumber) unbounded native call '$name' (use Invoke-Timed / Invoke-TimedJson)" }
    }
}
#  3. literal machine path: every path comes from tools/paths.ps1 (or the same env names in pr-origin.py); plain text search, comment lines excluded
foreach ($f in Get-ChildItem -Path (Join-Path $PSScriptRoot '..\tools') -Include *.ps1, *.py -Recurse) {
    $n = 0
    foreach ($line in Get-Content $f.FullName) { $n++; if ($line -notmatch '^\s*#' -and $line -match 'Users[\\/]thele') { $bad++; Write-Host "FAIL $($f.Name):$n literal machine path (use tools/paths.ps1)" } }
}
if ($bad) { Write-Host "$bad violation(s)"; exit 1 }
Write-Host 'lint ok'

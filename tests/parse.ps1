# Parse check: every PowerShell script under tools/ must parse (PowerShell 5.1 and 7). Exits 1 on any error.
$bad = 0
foreach ($f in Get-ChildItem -Path (Join-Path $PSScriptRoot '..\tools') -Filter *.ps1 -Recurse) {
    $err = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($f.FullName, [ref]$null, [ref]$err)
    if ($err -and $err.Count) { $bad++; Write-Host "FAIL $($f.Name): $($err[0].Message) (line $($err[0].Extent.StartLineNumber))" }
    else { Write-Host "ok   $($f.Name)" }
}
if ($bad) { exit 1 }

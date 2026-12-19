# The one place for machine paths (dot-source: `. (Join-Path $PSScriptRoot 'paths.ps1')`). Defines $Paths and Get-ClaudeExe; nothing else, safe to source repeatedly.
# Env overrides: AUTOREVIEW_SOURCE_ROOT, AUTOREVIEW_LEGACY_STATE, AUTOREVIEW_ROUTER_STATE, AUTOREVIEW_NODE_EXE, AUTOREVIEW_CLAUDE_EXE (pr-origin.py reads the same names).
function Get-PathSetting([string]$EnvName, [string]$Default) { $v = [Environment]::GetEnvironmentVariable($EnvName); if ($v) { $v } else { $Default } }
$_srcRoot = Get-PathSetting 'AUTOREVIEW_SOURCE_ROOT' (Join-Path $env:USERPROFILE 'source')
$_plugins = Join-Path $env:USERPROFILE '.claude\plugins'
$Paths = @{
  SourceRoot         = $_srcRoot
  UserHome           = $env:USERPROFILE
  LegacyState        = Get-PathSetting 'AUTOREVIEW_LEGACY_STATE' (Join-Path $_srcRoot '_claude\state')                       # old orchestrator: board\, pr-review\, requests\, limit-until.txt
  RouterState        = Get-PathSetting 'AUTOREVIEW_ROUTER_STATE' (Join-Path $_srcRoot 'discord-router\state\router')
  PluginRoot         = $_plugins
  ReviewsMarketplace = Join-Path $_plugins 'marketplaces\jewzaam-reviews-marketplace'
  InstalledPlugins   = Join-Path $_plugins 'installed_plugins.json'
  StandardsRepo      = Join-Path $_srcRoot 'standards'
  NodeExe            = Get-PathSetting 'AUTOREVIEW_NODE_EXE' (Join-Path $env:ProgramFiles 'nodejs\node.exe')
}
Remove-Variable _srcRoot, _plugins
function Get-ClaudeExe {
  $e = [Environment]::GetEnvironmentVariable('AUTOREVIEW_CLAUDE_EXE'); if ($e) { return $e }
  # the winget install first (what the scripts always used), then PATH
  $w = Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages\Anthropic.ClaudeCode_*\claude.exe') -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if ($w) { return $w.FullName }
  $c = Get-Command claude.exe -ErrorAction SilentlyContinue | Select-Object -First 1; if ($c) { return $c.Source }
  throw 'claude.exe not found: set AUTOREVIEW_CLAUDE_EXE, put claude.exe on PATH, or install Anthropic.ClaudeCode with winget'
}

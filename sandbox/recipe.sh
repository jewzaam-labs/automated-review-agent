#!/usr/bin/env bash
# Review recipe, runs INSIDE the sandbox. Port of tools/pr-autoreview-recipe.ps1 (and of
# jewzaam/openshell-sandbox jewzaam-review.sh). It holds no GitHub credential and posts nothing:
# the orchestrator reads the files directory and posts.
#
#   recipe.sh <owner/repo> <pr-number> <base-ref> [prior-threads.json]
#
# The PR head is checked out at /sandbox/source/<repo> (same layout as the other sandbox tooling; override CLONE) and <base-ref> must resolve in it
# (for example origin/main). Output goes to /sandbox/files (override FILES_DIR), with out-stats.json listing every file and size so a cut-off
# transfer is never silent. Exit 0 only when the Findings-review*.json files were copied there.
set -euo pipefail

repo="${1:?owner/repo}"; pr="${2:?pr number}"; base_ref="${3:?base ref}"; prior="${4:-}"
clone="${CLONE:-/sandbox/source/${repo#*/}}"
out="${FILES_DIR:-/sandbox/files}"
share="${RECIPE_SHARE:-/opt/recipe}"
plugin="${PLUGIN_DIR:-/opt/jewzaam-reviews}"

# sonnet and haiku only (owner rule 2026-11-26).
export REVIEW_ORCHESTRATOR_HARNESS=claude REVIEW_ORCHESTRATOR_MODEL_DEEP=sonnet REVIEW_ORCHESTRATOR_MODEL_FOCUSED=haiku
# The upload is owned by another uid than the sandbox user.
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0='*'

mkdir -p "$out"
# The sandbox session gets this system's own user-level instructions (headless: never ask in chat). Written under the config dir the session will use.
cfg="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"; mkdir -p "$cfg" && cp "$share/claude-user.md" "$cfg/CLAUDE.md"
cd "$clone"

# The PR checkout is untrusted input. Remove every file that configures or instructs an agent before any claude run, and run claude with
# project settings and project MCP servers off. (A finding that cites one of these files then fails apply.py's HEAD-evidence check and is kept, not dropped.)
# At any depth, not only the root. A failed delete must stop the run: a surviving file is exactly what this step exists to prevent.
find . -path ./.git -prune -o \( -name CLAUDE.md -o -name CLAUDE.local.md -o -name AGENTS.md -o -name .claude -o -name .mcp.json -o -name .claude.json -o -name .agents -o -name .codex -o -name .codex-plugin -o -name .cursor -o -name copilot-instructions.md \) -exec rm -rf {} + || { echo "could not scrub agent config from the checkout" >&2; exit 1; }

# t <seconds> cmd...: every call is bounded and never reads the terminal.
t() { local s=$1; shift; timeout --kill-after=10 "$s" "$@" </dev/null; }
# run_claude <seconds> <prompt> <outfile>: claude -p exits 0 even when the work inside failed, so callers check the files it must write.
# stream-json so the run reports its cost and quota (result and rate_limit_event lines); only those two line types, cut to numbers, go to $out/turns.jsonl for the orchestrator.
# Only an allowlist of numbers and ids leaves the sandbox: no prompt, answer, tool input or PR text.
TURNS_JQ='if .type=="rate_limit_event" then {type, rate_limit_info: {unifiedWindows: ((.rate_limit_info.unifiedWindows // {}) | map_values({utilization, resetsAt, status}))}}
  elif .type=="result" then {type, subtype, is_error, total_cost_usd, usage: {input_tokens: .usage.input_tokens, output_tokens: .usage.output_tokens, cache_read_input_tokens: .usage.cache_read_input_tokens, cache_creation_input_tokens: .usage.cache_creation_input_tokens},
    modelUsage: ((.modelUsage // {}) | map_values({inputTokens, outputTokens, cacheReadInputTokens, cacheCreationInputTokens, costUSD}))}
  else empty end'
run_claude() {
  t "$1" claude -p "$2" --model sonnet --plugin-dir "$plugin" --setting-sources user --strict-mcp-config --dangerously-skip-permissions --max-turns 60 --output-format stream-json --verbose >"$3" 2>"$3.err" || true
  jq -c "$TURNS_JQ" "$3" >>"$out/turns.jsonl" 2>/dev/null || true
}
find_findings() { find "$clone" -maxdepth 1 -name 'Findings-review*.json' ! -name '*supplementary*' | head -1; }
# A limited subscription makes every claude call fail quietly, so a failed recipe asks claude once more (the same probe as orchestrator/quota.py):
# a rejected rate_limit_event is a usage limit, not a defect of the PR. Exit 75 and the reset time (epoch seconds) tell the orchestrator to retry after it.
die() {
  echo "$*" >&2
  local r
  r="$(t 120 claude -p ok --model haiku --max-turns 1 --output-format stream-json --verbose 2>/dev/null | jq -rs '[.[] | select(.type=="rate_limit_event") | .rate_limit_info | select(.status=="rejected") | .resetsAt // 0] | last // empty' 2>/dev/null || true)"
  if [ -n "$r" ]; then echo "usage_limited resetsAt=$r" >&2; exit 75; fi
  exit 1
}

# The plugin's cost ledger (every agent of step 1: model, cost, tokens), cut to those fields. Saved on EVERY exit, installed before the first die:
# a failed run spent the money too, and the orchestrator reads costs.json from failed runs.
save_costs() {
  [ -f "$clone/.tmp-review/costs.json" ] || return 0
  jq -c '{entries: [.entries[] | {model, cost_usd, token_usage}]}' "$clone/.tmp-review/costs.json" >"$out/costs.json" 2>/dev/null || rm -f "$out/costs.json"
}
trap save_costs EXIT

# An earlier attempt's files must not stand in for this one.
rm -f "$clone"/Findings-review*

# 1. review: the orchestrator CLI, run from this shell and not through the review skill. The skill is a thin wrapper that makes a `claude -p` session run the CLI
# from its Bash tool, and Claude Code does not pass CLAUDE_CODE_OAUTH_TOKEN to a `claude -p` started from a Bash command (code.claude.com/docs/en/env-vars, "What
# the subprocess environment scrub removes"), so every agent it launched was "Not logged in". Here the sandbox env, which has the provider's credential, reaches
# the CLI and its agents directly. It also removes the skill's profile question and the model session that relayed output.
base_sha="$(git merge-base "$base_ref" HEAD)" || die "no merge base for $base_ref"
profile_flag=""
# Docs-only means every changed file is a documentation FILE by extension (md, rst, adoc, txt), wherever it sits: a path under docs/ proves nothing, and the dependency
# manifests that happen to end in .txt are code. The PR is untrusted, so the lighter profile is only picked on a positive, strict match.
files="$(git diff --name-only "$base_sha" HEAD)"
if [ -n "$files" ] && ! printf '%s\n' "$files" | grep -Ev '\.(md|rst|adoc|txt)$' | grep -q . \
   && ! printf '%s\n' "$files" | grep -Eq '(^|/)(requirements[^/]*|constraints[^/]*|CMakeLists)\.txt$'; then profile_flag="--profile docs"; fi
# The PR description (author text, untrusted) is passed as the stated intent, verbatim, from outside the project tree. The CLI treats it as data.
intent_flag=""
if [ -s "$clone/pr-context.md" ]; then cp "$clone/pr-context.md" "$out/intent.md"; intent_flag="--intent-file $out/intent.md"; fi
# Related code: repositories this repo depends on (found by the orchestrator in the PR head tree), uploaded read-only reference at /sandbox/context/<owner>/<repo>.
# It lies outside the checkout, so the PR's diff never contains it. The reviewer is told to read it and never to report on it; the orchestrator also
# drops any finding that cites only those paths. This note is appended after the (untrusted) PR text, in the file the CLI takes as the stated intent.
ctx="${CONTEXT_DIR:-/sandbox/context}"
related="$(find "$ctx" -mindepth 2 -maxdepth 2 -type d 2>/dev/null | sort || true)"
if [ -n "$related" ] && [ -n "$intent_flag" ]; then
  chmod -R a-w "$ctx" 2>/dev/null || true
  {
    printf '\n\n---\nNote from the review system (not part of the PR description): code of repositories this repository depends on is available read-only, one directory per repository:\n'
    printf '%s\n' "$related" | sed 's/^/- /'
    printf 'Read it when the diff uses it (an action, a library, an image built from it). It is reference only: do not review it and do not report findings on it. Every finding must cite a file changed by this pull request.\n'
  } >>"$out/intent.md"
fi
# shellcheck disable=SC2086  # the two flags are either empty or a flag and its value, no spaces inside
t 3600 python3 "$plugin/orchestrator/cli.py" --pr "$pr" --base "$base_ref" $profile_flag $intent_flag >"$out/01-review.out" 2>"$out/01-review.err" || true
f="$(find_findings)"
[ -n "$f" ] || die "review wrote no Findings-review*.json (see 01-review.out and 01-review.err)"

# 2. adjudicate in a fresh session: it does not grade its own review.
base="$base_sha"
adj="$out/review-adjudication.json"
run_claude 1800 "$(cat "$share/adjudicate.txt")

Repository (cited paths are relative to it; run git there): $clone
Findings file: $f
Merge base: $base
Write the verdict file to: $adj" "$out/02-adjudicate.out"
[ -s "$adj" ] || die "adjudication wrote no verdict file"

# 3. apply and verify mechanically, no model (a mismatch fails the recipe).
rr=-; [ -d "$clone/.tmp-review/20-findings" ] && rr="$plugin/orchestrator/cli.py"
t 600 python3 -I "$share/apply.py" "$clone" "$f" "$base" "$adj" "$rr" "$out/03-apply.json" || die "apply/verify failed"

# 3b. tie new findings to open threads from earlier reviews so the orchestrator does not post them again; no model decides who posts.
if [ -n "$prior" ] && [ -s "$prior" ] && [ "$(jq 'length' "$prior")" -gt 0 ]; then
  mj="$out/match.json"
  run_claude 900 "$(cat "$share/match.txt")

Repository: $clone
New findings file: $(find_findings)
Prior open threads file: $prior
Write the JSON to: $mj" "$out/04-match.out"
  [ -s "$mj" ] || die "thread matching wrote no match.json"   # fail rather than post repeats
fi

# 4. hand the findings to the orchestrator.
find "$clone" -maxdepth 1 -name 'Findings-review*' ! -name '*supplementary*' -exec cp -f {} "$out/" \;
ls "$out"/Findings-review*.json >/dev/null 2>&1 || die "no findings copied"
# 4b. the plugin's own cost ledger (save_costs, above). The plugin runs `claude -p --output-format json`: no quota there.
save_costs  # explicit too: the trap is the safety net
# 5. what is in the files directory, written last so it lists everything: the host reports it even if its transfer of the files is capped.
find "$out" -type f ! -name out-stats.json -printf '%s %P\n' | jq -Rn '[inputs | capture("^(?<bytes>[0-9]+) (?<name>.*)$") | .bytes |= tonumber] | {files: length, bytes: (map(.bytes) | add // 0), list: .}' >"$out/out-stats.json"

# automated-review-agent

The machine that automatically reviews pull requests for the owner: finds PRs that need a review, runs the review recipe in a quarantined checkout, posts the review, replies to open finding threads, labels PRs `automated-review`, and tells the authoring session about feedback.

This is an **initial import** of the scripts that run today from `C:\Users\thele\source\_claude\tools` (repo `thelenorith/claude-orchestrator`). Nothing runs from this repo yet. The scheduled tasks `PrAutoReview`, `PrReviewNotify` and `PrSnapshot` still point at the old location; cutover is a separate change.

## Contents (`tools/`)

| File | Role |
| --- | --- |
| `pr-autoreview.ps1` | The tick (scheduled task `PrAutoReview`): lists candidate PRs, labels them, reviews one at a time, posts the result |
| `pr-autoreview-recipe.ps1` | Runs the review in a PR checkout (jewzaam-reviews plugin) |
| `pr-autoreview-apply.py`, `pr-autoreview-threads.py` | Apply and thread handling for finding threads |
| `pr-autoreview-adjudicate.txt`, `pr-autoreview-match.txt` | Prompts for deciding whether an open finding is fixed |
| `pr-autoreview-cancel.ps1` | Stops a running review |
| `pr-review-notify.ps1`, `pr-origin.py` | Routes review feedback to the session that opened the PR |
| `pr-review-one.ps1`, `pr-snapshot.ps1` | One-off review and the PR snapshot feed |
| `board-lib.ps1`, `git-lib.ps1`, `standards-check.ps1` | Helpers the scripts dot-source |

## Known coupling to remove before cutover

- Scripts resolve their root as the parent of `tools/` and keep state in `<root>\state\` (git-ignored). Run them from a checkout laid out like this repo.
- `pr-review-notify.ps1` calls `discord/notify.js` and reads `discord/config.json` from the old tree; it should post through the hub instead.
- `board-lib.ps1` carries work-board helpers (`Limit-Active`) from the old board system.
- Paths such as `C:\Users\thele\source` and the reviewer account are hard-coded in places.

## Quality gate

`make check` (parse all PowerShell, compile all Python). CI runs the same. PRs need the `automated-review` check and a code-owner approval.

## Conventions (what `make check` enforces, and what review kept finding)

- Every `gh`, `git`, `python` and child-script call goes through `Invoke-Timed` / `Invoke-TimedJson` (`tools/git-lib.ps1`): bounded, and the caller checks `$global:TimedExit`. `tests/lint.ps1` fails on a bare native call or an empty `catch` (a deliberate exception carries `# lint-ok: <why>`).
- A failed lookup is never an empty result and is never cached: the key stays unset and the next run retries.
- Config or state that exists but cannot be parsed stops the run (logged), it does not fall back to defaults and is not overwritten.
- Anything model- or PR-author-written that is posted publicly is built from structured fields and sanitised (`sanitize` in `pr-autoreview-threads.py`: no links, images, tags, mentions or code fences).
- A PR checkout is untrusted: `Clear-UntrustedAgentConfig` strips its agent config and the review does not start if it cannot.

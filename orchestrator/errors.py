"""The closed failure vocabulary: steps and reasons. One definition; the design's metric labels are exactly these."""

STEPS = ("clone", "strip", "create", "upload", "run", "collect", "validate", "post", "deadline", "search")

REASONS = (
    "clone_failed", "agent_config_strip_failed", "credential_in_tree", "sandbox_create_failed", "upload_failed",
    "recipe_nonzero_exit", "recipe_process_dead", "deadline_exceeded", "outputs_missing", "outputs_invalid",
    "outputs_over_cap", "secret_scan_hit", "post_not_visible", "gateway_unreachable", "github_api_error", "usage_limited", "other",
)


class StepError(Exception):
    """A failed step. `detail` is orchestrator-authored text; `tail` is raw tool output lines, capped and scanned only when logged."""

    def __init__(self, step: str, reason: str, detail: str = "", tail=()):
        if step not in STEPS:
            raise ValueError(f"unknown step {step!r}")
        if reason not in REASONS:
            raise ValueError(f"unknown reason {reason!r}")
        super().__init__(f"{step}: {reason}: {detail}")
        self.step, self.reason, self.detail, self.tail = step, reason, detail, list(tail)
        self.resets_at = 0.0  # usage_limited only: epoch seconds the limit lifts

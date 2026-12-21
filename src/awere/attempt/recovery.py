"""What happens after a failure: the presets and retry rules (S10 10.3-10.6, S7 7.13).

`decide` is a pure function of the failure, the instance's declarations, the
lock's preset and the retries already made. The controller writes the failure
record before it acts on the decision (S7 7.13.2).

| Preset | Engineering failure | Validity failure |
|---|---|---|
| `hold` | retry as declared, then hold | hold, never retried |
| `unattended` | retry as declared, then hold for the hold timeout, then end as failed with a failure-boundary checkpoint | end as failed |
| `strict` | end as failed | end as failed |

A retry is single-step: only the failed call, at most 3 times, with doubling
backoff. No retry for a component that is not `deterministic`, one with unmediated
external access, a call whose repeat would send again a request it had sent, a
validity failure, a failure outside a call, or a failure during catch-up.
Evaluators are not hosts: planning refuses them in a run,
so every failure here is a causal component's.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from awere.attempt.policy import MAX_RETRIES, InstancePolicy, RunPolicy, backoff
from awere.base.refusal import Refusal, RefusalClass


class Phase(StrEnum):
    """Where a failure was observed."""

    CALL = "call"
    LAUNCH = "launch"
    INITIALIZE = "initialize"
    RESTORE = "restore"
    CAPTURE = "capture"
    CATCH_UP = "catch_up"


class Action(StrEnum):
    RETRY = "retry"
    HOLD = "hold"
    END = "end"


@dataclass(frozen=True, slots=True)
class Observed:
    """A failure as recovery sees it."""

    instance: str
    failure_class: str
    phase: Phase
    validity: bool = False
    uncertain: bool = False
    retryable: bool = True
    execution: str | None = None
    repeats: str = ""
    """Why a repeat would send a request again (S10 10.5 item 3), or empty."""


@dataclass(frozen=True, slots=True)
class Decision:
    """The outcome: an action, the reason (stopped/why/fix/class) and its timing.

    `hold_timeout` is the time after which a hold ends the attempt as failed
    (`unattended`), or None for an indefinite hold.
    """

    action: Action
    reason: Refusal
    retry: int = 0
    backoff: float = 0.0
    hold_timeout: float | None = None
    resumable: bool = True
    """Whether `resume` may continue the hold. Not after a validity failure, and
    not when the component has no automatic catch-up path (S10 10.6 item 6):
    recovery then needs restore or derive."""


def no_retry_reasons(policy: InstancePolicy, failure: Observed) -> list[str]:
    """Why a failure is not retried; empty when a retry is allowed (S10 10.5)."""
    reasons: list[str] = []
    if failure.validity:
        reasons.append("it is a validity failure")
    if failure.phase is Phase.CATCH_UP:
        reasons.append("it happened during catch-up")
    elif failure.phase is not Phase.CALL:
        reasons.append(f"it happened at {failure.phase.value}, not in a call")
    if not policy.deterministic:
        reasons.append("the component is not deterministic")
    if policy.unmediated:
        reasons.append("the component has unmediated external access")
    if failure.repeats:
        reasons.append(f"{failure.repeats}; a retry would ask again")
    elif failure.uncertain:
        reasons.append("an operation of uncertain outcome was made during the call")
    if not failure.retryable:
        reasons.append("this failure is never retried")
    if policy.retry != "single_step":
        reasons.append("the lock declares retry: none")
    return reasons


def no_catch_up_reasons(policy: InstancePolicy, *, uncertain: bool) -> list[str]:
    """Why a component has no automatic catch-up path (S10 10.6 item 6)."""
    reasons: list[str] = []
    if not policy.deterministic:
        reasons.append("the component is not deterministic")
    if policy.unmediated:
        reasons.append("the component has unmediated external access")
    if uncertain:
        reasons.append(
            "an operation of uncertain outcome was made during the call, such as a "
            "request with side effects whose outcome is unresolved"
        )
    return reasons


def _what(failure: Observed) -> str:
    where = f" in call {failure.execution}" if failure.execution else ""
    return f"{failure.instance} failed with {failure.failure_class}{where} at {failure.phase.value}"


def decide(
    run: RunPolicy,
    policy: InstancePolicy,
    failure: Observed,
    *,
    retries: int = 0,
    backoff_base: float = 1.0,
) -> Decision:
    """The action after a failure, given the retries already made for the call."""
    klass = RefusalClass.VALIDITY if failure.validity else RefusalClass.ENGINEERING
    what = _what(failure)
    if run.failure_preset == "strict":
        return Decision(
            Action.END,
            Refusal(
                "strict_failure",
                what,
                "the `strict` preset excludes retries and holds, so the attempt ends",
                "restore from a checkpoint, or derive",
                klass,
            ),
        )
    reasons = no_retry_reasons(policy, failure)
    blocked = no_catch_up_reasons(policy, uncertain=failure.uncertain)
    # A failure during catch-up is never resumed (S10 10.6 item 3): recovery is a
    # restore or a derive, whichever path ran the catch-up.
    resumable = (
        not failure.validity and not blocked and failure.phase is not Phase.CATCH_UP
    )
    if not reasons and retries < MAX_RETRIES:
        k = retries + 1
        return Decision(
            Action.RETRY,
            Refusal(
                "call_retrying",
                what,
                f"the failed call is retried (retry {k} of at most {MAX_RETRIES})",
                "none needed",
                klass,
            ),
            retry=k,
            backoff=backoff(backoff_base, k),
        )
    if not reasons:
        reason = Refusal(
            "retries_exhausted",
            what,
            f"the call exhausted its {MAX_RETRIES} automatic retries",
            "fix the cause and resume, or restore from a checkpoint with a rebind",
            klass,
        )
    elif failure.validity:
        reason = Refusal(
            "validity_failure",
            what,
            "the result is not committed and never retried; continuing would "
            "make the run's conclusions invalid",
            "restore from a checkpoint with a fixed component version, or derive",
            klass,
        )
    elif blocked:
        reason = Refusal(
            "catch_up_unavailable",
            what,
            "no automatic catch-up or retry: " + "; ".join(blocked),
            "restore from a checkpoint, or derive",
            klass,
        )
    elif failure.phase is Phase.CATCH_UP:
        reason = Refusal(
            "catch_up_failed",
            what,
            "a failure during catch-up is not retried (S10 10.6)",
            "restore from a checkpoint, or derive",
            klass,
        )
    else:
        reason = Refusal(
            "call_not_retried",
            what,
            "no automatic retry: " + "; ".join(reasons),
            "fix the cause and resume, or restore from a checkpoint, or derive",
            klass,
        )
    if run.failure_preset == "unattended":
        if failure.validity:
            return Decision(Action.END, reason, resumable=False)
        timeout = 0.0 if run.reality_bound else run.hold_timeout
        return Decision(Action.HOLD, reason, hold_timeout=timeout, resumable=resumable)
    return Decision(Action.HOLD, reason, resumable=resumable)

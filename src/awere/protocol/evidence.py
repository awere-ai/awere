"""The evidence window and sequence rules (spec S5 5.7.3).

Evidence flows from the host to the framework during an `advance`. At most the
negotiated number of evidence messages may be unacknowledged; the host waits for
receipts beyond that (backpressure, not a timeout). `sequence` runs from 1 per execution.
`EvidenceLedger` is the framework's view; it counts a message as acknowledged when
it queues the receipt, so its count never runs ahead of the host's. A connection
calls `forget` when a new call starts: evidence is valid only for the advance in
flight, so the sequences of earlier executions are no longer needed and the
ledger does not grow with the run.
"""

from __future__ import annotations

from awere.base.protocol.errors import ProtocolViolation


class EvidenceLedger:
    """Checks incoming evidence against the window and the per-execution sequence."""

    def __init__(self, window: int) -> None:
        if window < 1:
            raise ValueError("the evidence window is at least 1")
        self.window = window
        self.unacknowledged = 0
        self._last_seq: dict[str, int] = {}

    def receive(self, execution: str, sequence: int) -> None:
        """Account for one evidence message, or refuse it."""
        expected = self._last_seq.get(execution, 0) + 1
        if sequence != expected:
            raise ProtocolViolation(
                "evidence_sequence", f"sequence {sequence}, expected {expected}"
            )
        if self.unacknowledged >= self.window:
            raise ProtocolViolation(
                "evidence_window_exceeded",
                f"more than {self.window} unacknowledged evidence messages",
            )
        self._last_seq[execution] = sequence
        self.unacknowledged += 1

    def forget(self) -> None:
        """Drop the sequences of finished executions (a new call starts)."""
        self._last_seq.clear()

    def acknowledge(self) -> None:
        """A receipt is being sent: one place in the window opens."""
        if self.unacknowledged < 1:
            raise ValueError("no evidence is waiting for a receipt")
        self.unacknowledged -= 1

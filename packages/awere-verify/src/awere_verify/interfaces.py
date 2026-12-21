"""The verifier's internal interfaces. Decoded JSON stays in plain Python values."""

from collections.abc import Callable

# A portable value decoded from awere-json-1 (S1 1.1 and 1.6), and a decoded JSON object.
type Value = None | bool | int | float | str | list[Value] | dict[str, Value]
type Document = dict[str, Value]
# A position [t, m] (S4 4.1), or None where the spec allows no position.
type Position = list[int]
# A JSON pointer (RFC 6901) and the fault pointers a form appends to.
type Pointer = str
type Errors = list[Pointer]
# A decoding form: form(value, pointer, errors) appends the pointer of every fault.
type Form = Callable[[Value, Pointer, Errors], object]
# A predicate on a value, and a sort key of a list's items.
type Predicate = Callable[[Value], object]
# A check callback: fail(check id, detail, key=None) records a failure (report.Results).
type Fail = Callable[..., None]
# A finding of a check that collects instead of refusing: (check id, detail).
type Finding = tuple[str, str]
# {check id: why it is not checked}; None marks a check as not applicable.
type Unchecked = dict[str, str | None]
# The fold's transient entries, beside the state document:
# instance -> (batch position, busy) of its last call with a batch (S7 7.8.4 item 6);
type LastCalls = dict[str, tuple[Position, bool]]
# a call in flight between run.called and its commit (fold.called builds it);
type Flight = dict[str, Value]
# a consequence the fold expects next: (record type, payload) (S7B 7B.4);
type Expected = tuple[str, Document]
# trace lengths at a publication, with "excluded" and "last_call" (S4 4.19);
type Mark = dict[str, object]
# the trajectory trace of one attempt up to a cut: (trace, mark or None) (S4 4.19).
type Segment = tuple[dict[str, list], Mark | None]
# A source's lineage up to a checkpoint: prefix(checkpoint digest) -> segments or None;
type Prefix = Callable[[str], list[Segment] | None]
# The report of a --source export, or an explanation of why it could not be read.
type SourceReport = Document | str
type SourceVerifier = Callable[[str], tuple[SourceReport, Prefix | None]]
# report: a --source verified once, (report or reason, prefix, folds).
type SourceLookup = Callable[[str], tuple[SourceReport, Prefix | None, object]]
# on_state(checkpoint content digest, folded state).
type StateCallback = Callable[[str, Document], None]

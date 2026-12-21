"""S4 and S7 7.8: ``apply`` over an attempt's journal under its scheduling spec (S7B
7B.8).

``Fold(spec, full)`` holds the framework state document of S7B 7B.5 and applies records
one by one; a record that differs from what the fold computes raises ``Refused``. Beside
the state the fold keeps what is open and not part of the document: the calls in flight,
the expected consequences and pending adds. ``causality``
collects K1-K7.

Names and the spec's symbols: a position is [t, m] (S4 4.1); ``q`` is an output's or
input's position, ``n`` the batch position N_j of a call, ``tau`` an instance's τ and
``t_end`` the end time t_e of a call (S4 4.5.4). ``lb(position, floor)`` is the lower
bound of S4 4.4.1 item 4, ``effective`` e_k(q) of S4 4.6.1, ``start`` O_i and
``framework_position`` F of S4 4.6.1. An item is a timer or a pending input (S4 4.1);
a flight is a call between `run.called` and its commit or rejection."""

import copy

from . import canonical, records
from .delivery import Delivery
from .dynamic import DynamicInstances
from .ends import Ends
from .foldbase import (
    CONSEQUENCES,
    CONTROL,
    DECODED,
    TRACE_KINDS,
    Refused,
    base,
    lb,
    order_senders,
    pmax,
    pmin,
    shuffle_key,
    split_position,
    state_digest,
)
from .interfaces import (
    Document,
    Expected,
    Finding,
    Flight,
    LastCalls,
    Mark,
    StateCallback,
)
from .returns import ReturnChecks

# Re-exported for the vectors, replay and derive.
__all__ = ["Fold", "Refused", "order_senders", "shuffle_key", "state_digest", "base"]

DECODED |= CONSEQUENCES


class Fold(ReturnChecks, Delivery, DynamicInstances, Ends):
    """``apply`` over one attempt. This class keeps record dispatch, the start, calls
    and commits (the sequence of state changes) together; the return checks
    (returns.py), delivery (delivery.py), dynamic instances (dynamic.py) and ends,
    framework events and settling (ends.py) are its parts, each stating what it
    changes."""

    def __init__(
        self,
        spec: Document,
        full: bool = True,
        state: Document | None = None,
        last_call: LastCalls | None = None,
    ) -> None:
        """A fold under ``spec`` (an awere.schedule-spec 1), from ``state`` or, when
        None, from the `run.initialized` that follows; ``full`` is full message
        recording. ``last_call``: the instances' last calls from the journal a
        checkpoint start continues (S7 7.8.4 item 6), or None when that journal is
        not at hand: busy placement before an instance's first call is then not
        checked."""
        self.spec = spec
        self.full = full
        self.decls = {}
        for declaration in spec["instances"]:
            self.decls[declaration["name"]] = declaration
        self.groups = {group["id"]: group for group in spec["dynamic_instances"]}
        # The framework state document of S7B 7B.5.
        self.state = copy.deepcopy(state) if state is not None else None
        # What is open and not part of the document.
        self.flights: dict[str, Flight] = {}  # instance -> its call in flight
        self.recording_failure = None
        self.expect: list[Expected] = []  # computed consequences, in journal order
        self.adds = {}  # added instance -> its add, until run.instance_initialized
        self.ended = False
        self.pending_dynamic = []
        self.pending_ends_new = []
        self.catchup = set()  # instances between run.caught_up started and its end
        # The trajectory trace (S4 4.19) and its lengths at each published checkpoint.
        self.trace = {kind: [] for kind in TRACE_KINDS}
        self.run_end = None
        self.marks: dict[str, Mark] = {}  # checkpoint content digest -> its mark
        # The base of a failure-boundary rebuild and the records since (S7B 7B.4).
        self.log = []
        self.base = None
        self.causality: list[Finding] = []
        # instance -> (batch position, busy) of its last call with a batch
        self.last_call: LastCalls = dict(last_call or {})
        self.unknown_last = last_call is None and state is not None
        self.busy_unchecked = 0
        self.retired = {}  # removal positions of retired instances
        self.released = {}  # released parked origins
        self.live_removed = set()
        # The first record, and the output keys [sender, position, emission] of the
        # History a restored start continues (S7B 7B.4).
        self.first, self.history = None, []
        # Called with (content digest, state) at each publication.
        self.on_state: StateCallback | None = None

    def finding(self, check: str, detail: str) -> None:
        """Collect a causality finding (K1-K7); the fold goes on."""
        self.causality.append((check, detail))

    # -- the spec (S7B 7B.8): lookups only, nothing changes
    def decl(self, name):
        """The Declaration of an instance, static or of its group (S7B 7B.8)."""
        if name in self.decls:
            return self.decls[name]
        group = self.group_of(name)
        return self.groups[group]["instance"] if group else None

    def group_of(self, name):
        """The group of a dynamic instance id `<group>-N` (S3 3.8)."""
        component = self.state["components"].get(name)
        if component is not None:
            return component["group"]
        group, _, n = name.rpartition("-")
        return (
            group
            if group in self.groups and n.isdigit() and not n.startswith("0")
            else None
        )

    def connections(self, sender, port):
        """(receiver, port, group) for every connection from ``sender.port``; group is
        set for $instance ends.
        """
        out = [
            (to_instance, to_port, None)
            for from_instance, from_port, to_instance, to_port in self.spec[
                "connections"
            ]
            if (from_instance, from_port) == (sender, port)
        ]
        for group in self.spec["dynamic_instances"]:
            for from_instance, from_port, to_instance, to_port in group["connections"]:
                if (
                    from_instance == "$instance"
                    and self.group_of(sender) == group["id"]
                    and from_port == port
                ):
                    out.append((to_instance, to_port, None))
                elif to_instance == "$instance" and (from_instance, from_port) == (
                    sender,
                    port,
                ):
                    out.append((None, to_port, group["id"]))
        return out

    def targets(self, sender, port):
        """S7B 7B.3 "Deliveries": the receivers of ``sender.port`` in order, and the
        groups the port feeds.
        """
        state = self.state
        out = [
            (to_instance, to_port)
            for from_instance, from_port, to_instance, to_port in self.spec[
                "connections"
            ]
            if (from_instance, from_port) == (sender, port)
        ]
        # The connections the adds made, in add order.
        for instance in state["dynamic_instances"]:
            for from_instance, from_port, to_instance, to_port in self.groups[
                state["components"][instance]["group"]
            ]["connections"]:
                if (
                    from_instance == "$instance"
                    and instance == sender
                    and from_port == port
                ):
                    out.append((to_instance, to_port))
                elif to_instance == "$instance" and (from_instance, from_port) == (
                    sender,
                    port,
                ):
                    out.append((instance, to_port))
        fed = []
        for group in self.spec["dynamic_instances"]:
            for from_instance, from_port, to_instance, to_port in group["connections"]:
                if to_instance == "$instance" and (from_instance, from_port) == (
                    sender,
                    port,
                ):
                    fed.append(group["id"])
                    count = state["dynamic_instance_counts"][group["id"]]
                    out += [
                        (instance, to_port)
                        for instance in (
                            f"{group['id']}-{n}" for n in range(1, count + 1)
                        )
                        if instance not in state["components"]
                    ]
        return out, fed

    def order(self, receiver):
        """The same-instant order for a receiver (S4 4.7.2 item 1)."""
        declaration = self.decl(receiver)
        return (declaration and declaration["same_instant_order"]) or self.spec[
            "same_instant_order"
        ]

    # -- positions (S4 4.1, 4.4.1, 4.6.1): computed from the state, nothing changes
    def effective(self, receiver, q):
        """e_k(q): q, or the next sample point of a sampled receiver (S4 4.6.1)."""
        period = self.decl(receiver)["sampled"]
        return (
            list(q)
            if not period or q[0] % period == 0
            else [-(-q[0] // period) * period, 0]
        )

    def floor(self, comp_name, item):
        """An item's floor: its own, or an input's effective time plus L (S4 4.4.1)."""
        if "floor" in item:
            return item["floor"]
        return item["effective"][0] + self.decl(comp_name)["lookahead"]

    def items(self, name):
        """The (position, floor) of an instance's timers and pending inputs (S4 4.1)."""
        component = self.state["components"][name]
        return [(t["position"], t["floor"]) for t in component["timers"]] + [
            (i["effective"], self.floor(name, i)) for i in component["pending"]
        ]

    def start(self, name):
        """O_i of S4 4.6.1 and 4.6.2, from the items and the call in flight."""
        terms = [lb(position, f) for position, f in self.items(name)]
        flight = self.flights.get(name)
        if flight and flight["batch"] is not None:
            batch, floor = flight["batch"], flight["floor"]
            if flight["measured"]:
                floor = batch[0] + max(flight.get("w", 0), self.decl(name)["lookahead"])
            terms.append(lb(batch, floor))
        return pmin(*terms)

    def framework_position(self):
        """F of S4 4.6.1."""
        state, spec = self.state, self.spec
        injections = [
            spec["injections"][i]["position"] for i in state["injections"][:1]
        ]
        terms = (
            [[t, 0] for t in state["checkpoints"][:1]]
            + injections
            + [e["position"] for e in state["pending_ends"]]
        )
        if spec["end_time"] is not None:
            terms.append([spec["end_time"], 0])
        return pmin(*[t for t in terms if t is not None])

    # -- records (S7 7.8.1): dispatch; consequences matched against ``expect``; control
    # records change only ``catchup``, ``marks``, ``base`` and ``log``
    def apply(self, record_type: str, version: int, payload: Document) -> None:
        """`apply(state, record)` (S7 7.8.1), keeping the records a rebuild needs."""
        self.first = self.first or (record_type, payload)
        if self.state is not None and record_type != "run.checkpoint_published":
            self.log.append((record_type, version, payload))
        self._apply(record_type, version, payload)
        if self.state is not None and self.base is None:
            self.base, self.log = copy.deepcopy(self.state), []

    def _apply(self, record_type, version, payload):
        """Decode a causal or consequence payload, match consequences, dispatch."""
        if record_type in DECODED and (
            errors := records.record(record_type, version, payload)
        ):
            raise Refused(f"{record_type} {version}: invalid at {errors[0]}")
        miss_stop = (
            record_type == "run.stopped" and payload.get("outcome") == "recording_miss"
        )
        if miss_stop or self.recording_failure:
            name, execution = self.recording_failure or (None, None)
            closed = miss_stop and name == payload["component"]
            if not closed or execution not in payload["excluded"]:
                raise Refused("recording miss did not stop the run")
            self.recording_failure = None
        elif record_type == "run.failed" and payload.get("code") == "recording_miss":
            execution = payload["position"]["failed_execution"]
            self.recording_failure = (payload["instance"], base(execution or ""))
        if record_type in ("run.committed", "run.rejected"):
            decl = self.decl(payload["instance"])
            if decl is None:
                raise Refused(f"{record_type}: unknown instance")
            ports = decl["ports"]
            for output in payload["result"]["outputs"]:
                exact = self.full or ports.get(output["port"]) in (
                    "dynamic_instance_request",
                    "dynamic_instance_reply",
                )
                if ("value" in output) != exact:
                    raise Refused(f"{record_type}: output differs from recording level")
        if self.expect:
            kind, want = self.expect[0]
            if record_type in CONSEQUENCES:
                if record_type != kind or not canonical.same(payload, want):
                    raise Refused(
                        f"{record_type} differs from the consequence the fold "
                        f"computed: {kind} {want}",
                        "consequences",
                    )
                self.expect.pop(0)
                if record_type == "run.ended":
                    self.ended = True
                    self.run_end = {
                        k: payload[k]
                        for k in ("ends", "held", "unanswered", "violations")
                    }
                elif (
                    record_type == "run.dropped"
                    and payload["reason"] != "before_activation"
                ):
                    self.trace["drops"].append(payload)
                elif record_type == "run.dynamic_instance":
                    self.trace["dynamic_instances"].append(payload)
                return
            if record_type not in CONTROL:
                raise Refused(
                    f"{record_type}: consequence {kind} expected first", "consequences"
                )
        elif record_type in CONSEQUENCES:
            raise Refused(
                f"{record_type}: the fold computed no such consequence", "consequences"
            )
        if record_type in CONTROL:
            return self.control(record_type, payload)
        if self.ended:
            raise Refused(f"{record_type} after the run ended")
        handler = {
            "run.initialized": self.initialized,
            "run.attempt_started": self.attempt_started,
            "run.called": self.called,
            "run.committed": self.committed,
            "run.rejected": self.rejected,
            "run.violation": self.violation,
            "run.instance_initialized": self.instance_initialized,
            "run.framework_event": self.framework_event,
            "run.stopped": self.stopped,
        }.get(record_type)
        if handler is None:
            raise Refused(f"unknown record type {record_type}")
        if (
            record_type not in ("run.initialized", "run.attempt_started")
            and self.state is None
        ):
            raise Refused(f"{record_type} before the attempt's start")
        handler(payload, version)
        if record_type not in ("run.initialized", "run.attempt_started"):
            self.settle(payload.get("elapsed", {}))

    def finish(self) -> None:
        """The end of a journal with consequences still expected is refused
        (S7B 7B.4)."""
        if self.recording_failure is not None:
            raise Refused("recording miss did not stop the run")
        if self.expect:
            raise Refused(
                f"the journal ends with consequence {self.expect[0][0]} expected",
                "consequences",
            )

    def control(self, record_type, payload):
        """Apply control record effects, including the cursor update of S7B 7B.5."""
        if record_type == "run.recording_selected":
            route = payload.get("cursor", payload["route"])
            entry = payload.get("position", payload["entry"])
            positions = self.state.setdefault("recording_positions", {})
            prefix, served = split_position(positions.get(route, 0))
            if entry < prefix or entry in served:
                raise Refused("duplicate recording selection")
            served.add(entry)
            while prefix in served:
                served.remove(prefix)
                prefix += 1
            positions[route] = [prefix, *sorted(served)] if served else prefix
        elif record_type == "run.retried":
            flight = next(
                (
                    f
                    for f in self.flights.values()
                    if f["execution"] == payload["failed"]
                ),
                None,
            )
            if flight is None:
                raise Refused(f"run.retried: {payload['failed']} is not in flight")
            flight["execution"] = payload["execution"]
        elif record_type == "run.checkpoint_published":
            if self.expect:
                raise Refused("run.checkpoint_published with a consequence outstanding")
            single = payload.get("kind") == "scheduled"
            cut = self.checkpoint_cut(
                getattr(self, "checkpoint_time", None) if single else None
            )
            if (
                "cut" in payload
                and not records.check(records.CHECKPOINT_CUT, payload["cut"])
                and not canonical.same(payload["cut"], cut)
            ):
                raise Refused(
                    "run.checkpoint_published: the cut is not that of the folded "
                    "state (S7B 7B.3)",
                    "checkpoint_state",
                )
            if payload.get("excluded"):
                rebuilt = self.rebuilt(payload["excluded"]).state
                self.published(payload, rebuilt)
                got = state_digest(rebuilt, self.full)
                if got != payload["state_digest"]:
                    raise Refused(
                        "run.checkpoint_published: state_digest "
                        f"{payload['state_digest']}, rebuilt {got}",
                        "checkpoint_state",
                    )
                marks = {k: len(v) for k, v in self.trace.items()} | {
                    "excluded": {base(x) for x in payload["excluded"]}
                }
                marks["last_call"] = dict(self.last_call)
                self.marks[payload.get("content_digest")] = marks
                return
            self.published(payload, self.state)
            self.check_digest(
                payload["state_digest"],
                f"run.checkpoint_published {payload.get('name')}",
            )
            if "content_digest" in payload:
                self.marks[payload["content_digest"]] = {
                    k: len(v) for k, v in self.trace.items()
                }
                self.marks[payload["content_digest"]]["last_call"] = dict(
                    self.last_call
                )
            if not self.flights:
                self.base, self.log = copy.deepcopy(self.state), []
        elif record_type == "run.caught_up":
            (
                self.catchup.add
                if payload["phase"] == "started"
                else self.catchup.discard
            )(payload["instance"])

    def published(self, payload, state):
        """Hand the folded state at a publication to ``on_state``."""
        if self.on_state is not None and "content_digest" in payload:
            self.on_state(payload["content_digest"], state)

    def catching_up(self, source):
        """Whether an instance is between `run.caught_up` started and its end."""
        return source in self.catchup

    # -- start (S7B 7B.5): sets ``state``
    def initialized(self, payload, version):
        """The fresh state of S7B 7B.5, checked against `state_digest`."""
        if self.state is not None:
            raise Refused("run.initialized: the attempt has started already")
        spec, start_time = self.spec, self.spec["start_time"]
        timers = payload["timers"]
        if set(timers) != set(self.decls):
            raise Refused(
                f"run.initialized: timers name {sorted(timers)}, not the static "
                "instances"
            )
        components = {}
        for name in sorted(self.decls):
            initial_timers = timers[name]
            if any(t["at"] < start_time for t in initial_timers) or len(
                {t["id"] for t in initial_timers}
            ) != len(initial_timers):
                raise Refused(f"run.initialized: invalid timers of {name}")
            components[name] = self.component([start_time, 0], None, None)
            components[name]["timers"] = sorted(
                (
                    {
                        "id": t["id"],
                        "at": t["at"],
                        "position": [t["at"], 0],
                        "floor": t["at"],
                    }
                    for t in initial_timers
                ),
                key=lambda t: t["id"],
            )
        injections = sorted(
            range(len(spec["injections"])),
            key=lambda i: (spec["injections"][i]["position"], i),
        )
        self.state = {
            "format": "awere.framework-state",
            "version": 1,
            "components": components,
            "dynamic_instances": [],
            "dynamic_instance_counts": {
                group["id"]: 0 for group in spec["dynamic_instances"]
            },
            "checkpoints": sorted(set(spec["checkpoints"])),
            "injections": injections,
            "changes": 0,
            "pending_ends": [],
            "limit_counts": {},
            "unsettled": [],
            "feed": [],
            "last_event": None,
            "latest_end": None,
        }
        self.check_digest(payload["state_digest"], "run.initialized")

    @staticmethod
    def component(tau, group, added_at, status="live"):
        """A new Component (S7B 7B.5 "The fresh state", rule 7)."""
        return {
            "status": status,
            "tau": list(tau),
            "timers": [],
            "pending": [],
            "held": [],
            "wake_on": None,
            "delivered_requests": {},
            "outstanding": {},
            "group": group,
            "added_at": added_at,
            "removal_at": None,
            "violations": 0,
            "eager_from": None,
        }

    def attempt_started(self, payload, version):
        """A restored or derived start checks the start state's digest (7B.3)."""
        if payload.get("start", {}).get("kind") == "fresh":
            return  # run.initialized follows
        if self.state is None:
            raise Refused("run.attempt_started: no start state")
        self.check_digest(payload["state_digest"], "run.attempt_started")

    def check_digest(self, recorded, what):
        """Compare a recorded state digest with the folded state (7B.5 rule 3)."""
        got = state_digest(self.state, self.full)
        if got != recorded:
            check = "checkpoint_state" if "checkpoint" in what else "start"
            raise Refused(f"{what}: state_digest {recorded}, folded {got}", check)

    # -- calls (S4 4.5.3): ``flights``, the instance's items and ``eager_from``,
    # `last_event`, ``trace`` inputs and K4-K5 ``causality``
    def live_component(self, name, what):
        """A live instance, or refusal."""
        component = self.state["components"].get(name)
        if component is None or component["status"] not in ("live",):
            raise Refused(f"{what}: {name} is not a live instance")
        return component

    def satisfies(self, wake_on, item):
        """Whether an input satisfies `wake_on` (S4 4.5.2 item 3)."""
        if wake_on is None:
            return True
        if wake_on["kind"] == "timers":
            return False
        return item.get("reply_to") in wake_on["ids"]

    def called(self, payload, version):
        """A call: t, the batch at N_j in 4.7.2 order, K4 and K5 (S4 4.5.3)."""
        name = payload["instance"]
        component = self.live_component(name, "run.called")
        if name in self.flights:
            raise Refused(f"run.called: {name} has a call in flight")
        if payload["t"] != component["tau"][0]:
            raise Refused(f"run.called: t {payload['t']}, τ.t is {component['tau'][0]}")
        declaration = self.decl(name)
        if payload["eager"]:
            if payload["batch"] is not None or payload["timers"] or payload["inputs"]:
                raise Refused("run.called: an eager call has no batch")
            if (
                declaration["duration"] != "declared"
                or declaration["routes"]
                or declaration.get("recording_routes")
                or component["wake_on"] is not None
            ):
                raise Refused(f"run.called: {name} is ineligible for eager advance")
            items = self.items(name)
            next_event = pmin(*(pos for pos, _ in items))
            limit = pmin(next_event, self.framework_position())
            bound = payload["bound"]
            if (
                bound is None
                or bound <= component["tau"]
                or (limit is not None and bound > limit)
            ):
                raise Refused(f"run.called: invalid eager bound {bound} for {name}")
            floor = min((f for _, f in items), default=component["tau"][0])
            batch, timers, inputs = None, [], []
            eager_from = component["eager_from"]
            component["eager_from"] = (
                [eager_from[0], eager_from[1] + 1]
                if eager_from and eager_from[0] == component["tau"]
                else [list(component["tau"]), 0]
            )
        else:
            n = pmin(*[pos for pos, _ in self.items(name)])
            if n is None or payload["batch"] != n:
                raise Refused(
                    f"run.called: batch {payload['batch']}, the next event is {n}",
                    "causality.batch",
                )
            timers = [t for t in component["timers"] if t["position"] == n]
            inputs = [i for i in component["pending"] if i["effective"] == n]
            w = component["wake_on"]
            satisfied = w is not None and (
                (w["kind"] == "timers" and bool(timers))
                or any(i.get("reply_to") in w.get("ids", []) for i in inputs)
            )
            if satisfied:
                released = [i for i in component["held"] if i["effective"] <= n]
                component["held"] = [i for i in component["held"] if i["effective"] > n]
                for i in released:
                    i["effective"] = list(n)
                inputs += released
            floor = min(
                [t["floor"] for t in timers]
                + [i["effective"][0] + declaration["lookahead"] for i in inputs]
            )
            self.check_bound(
                name,
                component,
                declaration,
                n,
                payload["bound"],
                {t["id"] for t in timers},
                {i["id"] for i in inputs},
                satisfied,
            )
            component["timers"] = [t for t in component["timers"] if t["position"] != n]
            ids = {i["id"] for i in inputs}
            component["pending"] = [
                i for i in component["pending"] if i["id"] not in ids
            ]
            inputs = self.batch_order(name, inputs)
            got = (
                [t["id"] for t in sorted(timers, key=lambda t: t["id"])],
                [i["id"] for i in inputs],
            )
            if got != (payload["timers"], payload["inputs"]):
                raise Refused(
                    f"run.called: batch timers and inputs {payload['timers']} "
                    f"{payload['inputs']}, folded {got}",
                    "causality.batch",
                )
            for i in inputs:
                if i.get("request_id") is not None:
                    component["delivered_requests"][i["id"]] = [
                        i["sender"],
                        i["request_id"],
                    ]
            batch = list(n)
            self.state["last_event"] = pmax(self.state["last_event"], batch)
            handed = [
                {"id": i["id"], "receiver": name, "effective": list(n)} for i in inputs
            ]
            self.trace["inputs"].append((payload["execution"], handed))
            next_event = None
        self.flights[name] = {
            "next": next_event,
            "execution": payload["execution"],
            "batch": batch,
            "floor": floor,
            "bound": payload["bound"],
            "measured": declaration["duration"] == "measured",
            "inputs": inputs,
            "timers": timers,
            "called": payload,
        }

    def check_bound(
        self, name, component, declaration, n, bound, timer_ids, input_ids, released
    ):
        """K4 and K5 (S4 4.5.3 item 2, 4.7.1): the bound against the next item and the
        framework events.
        """
        after_batch = [n[0], n[1] + 1]
        later = [t["position"] for t in component["timers"] if t["id"] not in timer_ids]
        later += [
            i["effective"] for i in component["pending"] if i["id"] not in input_ids
        ]
        later += [
            i["effective"] if released else after_batch
            for i in component["held"]
            if i["id"] not in input_ids
        ]
        next_event = pmin(*later)
        if declaration["duration"] == "measured":
            ok = bound is None
        elif declaration["routes"]:
            ok = bound == after_batch
        else:
            ok = (bound is None and next_event is None) or (
                bound is not None
                and after_batch <= bound
                and (next_event is None or bound <= next_event)
            )
        if not ok:
            self.finding(
                "causality.bound",
                f"call of {name} at {n}: bound {bound}, next item {next_event}",
            )
        framework_at = self.framework_position()
        if framework_at is not None and (
            n >= framework_at
            or (
                declaration["duration"] != "measured"
                and (bound is None or bound > framework_at)
            )
        ):
            self.finding(
                "causality.framework_event",
                f"call of {name} at {n} bound {bound}: framework event at "
                f"{framework_at}",
            )

    def batch_order(self, receiver, inputs):
        """S4 4.7.2: by original position, then senders shuffled within each tie group,
        emission order kept.
        """
        order, out = self.order(receiver), []
        for origin in sorted({tuple(i["origin"]) for i in inputs}):
            group = [i for i in inputs if tuple(i["origin"]) == origin]
            for sender in order_senders(
                order, receiver, list(origin), sorted({i["sender"] for i in group})
            ):
                out += sorted(
                    (i for i in group if i["sender"] == sender),
                    key=lambda i: (
                        ((0, 2, 1)[i["emission"][0]], i["emission"][1])
                        if sender == "awere"
                        else i["emission"]
                    ),
                )
        return out

    def flight(self, payload, what):
        """The call in flight that a commit or rejection names (S7B 7B.3)."""
        flight = self.flights.get(payload["instance"])
        if flight is None or flight["execution"] != payload["execution"]:
            raise Refused(f"{what}: {payload['execution']} is not in flight")
        return flight

    def rejected(self, payload, version):
        """A refused result names the first failing return check (S7B 7B.3)."""
        flight = self.flight(payload, "run.rejected")
        found = self.result_checks(
            payload["instance"], flight, payload["result"], payload["measured_duration"]
        )
        if found != payload["violation"]:
            raise Refused(
                f"run.rejected: violation {payload['violation']}, the first failing "
                f"return check is {found}"
            )
        self.state["components"][payload["instance"]]["violations"] += 1

    def violation(self, payload, version):
        """A counted violation (S7B 7B.3 `run.violation`)."""
        component = self.state["components"].get(payload["instance"])
        if component is None:
            raise Refused(f"run.violation: unknown instance {payload['instance']}")
        component["violations"] += 1

    # -- commits (S4 4.5.4-4.5.6): τ, timers, the busy rule, `wake_on`; delivery
    # (delivery.py) and ends (ends.py) are called from here, in this order
    def committed(self, payload, version):
        """A commit: return checks, positions, τ, timers, delivery (S4 4.5.4)."""
        name = payload["instance"]
        flight = self.flight(payload, "run.committed")
        result = payload["result"]
        component = self.state["components"][name]
        declaration = self.decl(name)
        found = self.result_checks(
            name,
            flight,
            result,
            payload["measured_duration"],
            (payload.get("charge") or 0),
        )
        if found:
            raise Refused(f"run.committed: the result fails the return check {found}")
        if not flight["measured"] and payload["measured_duration"] is not None:
            raise Refused(
                "run.committed: a declared-duration commit has a measured_duration"
            )
        batch, charge = flight["batch"], (payload.get("charge") or 0)
        if flight["measured"]:
            t_end = batch[0] + max(
                payload["measured_duration"] + charge, declaration["lookahead"]
            )
        else:
            t_end = result["t_end"] + charge
        busy = flight["measured"] or charge > 0
        if batch is None:
            tau = list(component["tau"]) if t_end == component["tau"][0] else [t_end, 0]
            pos = list(tau)
        else:
            pos = [t_end, batch[1] + 1] if t_end == batch[0] else [t_end, 1]
            # "Emitted" means outputs: an `end` alone leaves τ at (t_end, 0) when
            # t_end ≠ t_b, as for a timer set at t_end (S4 4.5.4 table).
            tau = pos if result["outputs"] or t_end == batch[0] else [t_end, 0]
        if payload["position"] != pos or payload["tau"] != tau:
            raise Refused(
                f"run.committed: position {payload['position']} τ {payload['tau']}, "
                f"folded {pos} {tau}"
            )
        if self.full and payload["result_digest"] != canonical.digest(result):
            raise Refused(
                "run.committed: result_digest differs from the result "
                f"{canonical.digest(result)}"
            )
        del self.flights[name]
        component["tau"] = tau
        self.commit_timers(name, component, result, flight, t_end, pos, tau, busy)
        if batch is not None:
            self.last_call[name] = (batch, busy)
            # An ending call drops its inputs at their own positions (S4 4.8 item 5).
            if result["end"] is None:
                self.busy_move(name, component, tau, batch, busy)
        self.wake_on(name, component, result["wake_on"], batch, busy)
        drops, added, deliveries = [], [], []
        for i, out in enumerate(result["outputs"]):
            deliveries.append(
                self.deliver_output(name, i, out, pos, busy, drops, added)
            )
            self.trace["outputs"].append(
                {
                    "sender": name,
                    "position": pos,
                    "emission": i,
                    "port": out["port"],
                    "value": out["value_digest"]
                    if "value_digest" in out
                    else canonical.digest(out["value"]),
                    "request_id": out.get("request_id"),
                    "reply_to": out.get("reply_to"),
                }
                | (
                    {"receiver": out["receiver"]}
                    if out.get("receiver") is not None
                    else {}
                )
            )
        if result["outputs"]:
            self.state["last_event"] = pmax(self.state["last_event"], pos)
        if deliveries != payload["deliveries"] or added != payload["added"]:
            raise Refused(
                f"run.committed: deliveries {payload['deliveries']} added "
                f"{payload['added']}, folded {deliveries} {added}"
            )
        ends = []
        if result["end"] is not None:
            self.end_component(name, component, pos, result["end"], drops, ends)
        self.queue(drops, ends)

    def commit_timers(self, name, component, result, flight, t_end, pos, tau, busy):
        """Cancels, then sets; positions and floors (S4 4.5.4, 4.4.1 item 3)."""
        timers = {t["id"]: t for t in component["timers"]}
        for timer_id in result["timers"]["cancel"]:
            timers.pop(timer_id, None)
        batch = flight["batch"]
        emitted = bool(result["outputs"]) or (batch is not None and t_end == batch[0])
        for t in result["timers"]["set"]:
            at, floor = t["at"], max(t["at"], flight["floor"])
            # Due at τ_j, with floor max(f, τ_j.t) (S4 4.4.1 item 3).
            if busy and at < t_end:
                position, floor = list(tau), max(floor, tau[0])
            elif at > t_end:
                position = [at, 0]
            else:
                position = list(pos) if emitted else [t_end, 0]
            timers[t["id"]] = {
                "id": t["id"],
                "at": at,
                "position": position,
                "floor": floor,
            }
        component["timers"] = sorted(timers.values(), key=lambda t: t["id"])

    def busy_move(self, name, component, tau, batch, busy):
        """S4 4.5.6 item 6 and S7 7.8.4 item 6: items before τ_j after a busy call take
        effect at τ_j.
        """
        for t in component["timers"]:
            if t["position"] < tau:
                t["position"], t["floor"] = list(tau), max(t["floor"], tau[0])
        for i in component["pending"]:
            if i["effective"] < tau:
                if not (busy and batch < i["effective"]):
                    check = "causality.busy" if busy else "causality.placement"
                    self.finding(
                        check,
                        f"{i['id']} at {i['effective']} lies before τ {tau} of {name}",
                    )
                i["effective"] = list(tau)

    def wake_on(self, name, component, new, batch, busy):
        """Hold and release by the result's `wake_on` (S4 4.5.2 item 3)."""
        old, component["wake_on"] = component["wake_on"], new
        start = [batch[0], batch[1] + 1] if batch else component["tau"]
        if busy:
            start = pmax(start, component["tau"])
        if not canonical.same(old, new):
            for i in [i for i in component["held"] if self.satisfies(new, i)]:
                component["held"].remove(i)
                i["effective"] = pmax(start, i["effective"])
                component["pending"].append(i)
        for i in [i for i in component["pending"] if not self.satisfies(new, i)]:
            component["pending"].remove(i)
            component["held"].append(i)
        self.sort_inputs(component)

    @staticmethod
    def sort_inputs(component):
        """Pending and held inputs in (effective, id) order (S7B 7B.5 rule 4)."""
        for k in ("pending", "held"):
            component[k].sort(key=lambda i: (i["effective"], i["id"]))

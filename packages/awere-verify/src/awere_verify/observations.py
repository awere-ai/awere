"""Cross-record authorities in S7B 7B.9.1, independent of scheduler decisions."""

import re

from . import canonical, records
from .foldbase import Refused, split_position
from .run_lock import valid_host
from .run_summary import TERMINAL
from .wire import as_dict as mapping

_HOP_FIELDS = frozenset(
    "connection keep-alive proxy-connection te trailer transfer-encoding upgrade "
    "content-length host expect http2-settings x-awere-network".split()
)


def same_reply(expected, actual):
    if expected is None or actual is None:
        return expected is actual
    headers = mapping(expected).get("headers")
    if type(headers) is not list or any(
        type(pair) is not list
        or len(pair) != 2
        or any(type(v) is not str for v in pair)
        for pair in headers
    ):
        return False
    removed = _HOP_FIELDS | {
        option.strip(" \t").lower()
        for name, value in headers
        if name.lower() == "connection"
        for option in value.split(",")
    }
    expected = expected | {
        "headers": [pair for pair in headers if pair[0].lower() not in removed]
    }
    if "awere.digest" in mapping(actual.get("body")):
        actual = actual | {"body": {"digest": actual["body"]["awere.digest"]}}
        expected = expected | {"body": {"digest": expected["body"]["digest"]}}
    return canonical.same(expected, actual)


def ordered_entry(entries, index, field, content, position, same_execution):
    prefix, served = split_position(position)
    if not prefix <= index or index in served:
        return False
    group = entries[prefix]["source_execution"]
    if not same_execution and (
        served or prefix and entries[prefix - 1]["source_execution"] == group
    ):
        return False
    if "order_interval" not in entries[prefix]:
        return index == prefix
    pending = []
    for i in range(prefix, len(entries)):
        row = entries[i]
        if row["source_execution"] != group or "order_interval" not in row:
            break
        begin, end = row["order_interval"]
        if end < begin:
            raise Refused("recording has an invalid source interval")
        if i not in served:
            pending.append((i, begin, end))
    end = min(end for _, _, end in pending)
    for i, start, _ in pending:
        if start <= end and entries[i]["request"].get(field) == content:
            return index == i
    return False


def recorded_stream(p, response, full):
    starts = response["segments"]
    offsets = records.listof(records.NAT, order=lambda x: x, nonempty=True)
    if records.check(offsets, starts) or starts[0] != 0:
        return False
    count = p["bytes"]["response"]
    body = mapping(response.get("body"))
    digest = records.struct({"awere.digest": records.DIGEST})
    if not full and not records.check(digest, body):
        return starts[-1] < count
    size = body.get("size")
    sized = type(size) is int and starts[-1] < size
    return sized and (p["outcome"] != "ok" or count == size)


def containment_problem(lock, containment):
    """S9 9.16.2 covers declarations, including groups with no live member yet."""
    instances = lock["instances"]
    declarations = instances | {
        group["id"]: group for group in lock["dynamic_instances"]
    }
    if (
        any(v.get("network") for v in declarations.values())
        and mapping(containment.get("network")).get("route") != "proxy"
    ):
        return "missing network proxy"
    levels = mapping(containment.get("instances"))
    if (
        len(declarations) != len(instances) + len(lock["dynamic_instances"])
        or levels.keys() != declarations.keys()
    ):
        return "containment does not cover exactly the locked instances and groups"
    for name, declaration in declarations.items():
        row = mapping(levels[name])
        level = (
            "peer"
            if declaration["launch"]["launcher"] == "peer"
            else declaration["isolation"]
        )
        if row.get("level") != level:
            return f"containment level of {name} differs from {level}"
        count = declaration["launch"]["resources"]["gpu"] if level == "L2" else 0
        if len(row.get("devices", [])) != count:
            return f"device grant of {name} differs from the lock"
        if level == "L2":
            profile = row.get("profile")
            probes = mapping(containment.get("probes"))
            backend = row.get("backend")
            if (
                records.check(records.DIGEST, profile)
                or records.check(records.DIGEST, row.get("image"))
                or records.check(records.DIGEST, probes.get("suite"))
                or type(backend) is not str
                or not mapping(mapping(containment.get("backends")).get(backend))
                or mapping(probes.get("profile_results")).get(profile)
                not in ("passed", "failed")
            ):
                return f"incomplete L2 containment of {name}"
    return None


def route_mode(route):
    if "recording" in route or "recording" in mapping(route["target"]):
        return "recorded"
    return "cached" if "cache" in route else "live"


def start_problems(run, attempt, lock, start):
    """Compare both copies against the lock before selecting any replay policy."""
    kind = attempt["start"]["kind"]
    if (
        kind == "fresh"
        and attempt["change_set"]
        or kind == "derived"
        and not canonical.same(
            attempt["change_set"], mapping(run.get("origin")).get("change_set")
        )
    ):
        yield "attempt changes differ from origin"
    choices = {
        key: dict(mode=route_mode(route))
        for key, route in lock["network"].get("routes", {}).items()
        if route["target"] != "deny"
    }
    if choices != mapping(attempt.get("route_sources")):
        yield "route source choices differ from the lock"
    static = lock["instances"]
    for row in [*static.values(), *lock["dynamic_instances"]]:
        if row["launch"]["package_digest"] != row["component"]["package_digest"]:
            yield "launch package differs from the component"
    expected = dict(
        component_versions={k: v["component"] for k, v in static.items()},
        sources=dict.fromkeys(static, "live"),
        durability=lock["durability"],
        failure_preset=lock["failure_preset"],
    )
    for key, value in expected.items():
        if not canonical.same(attempt.get(key), value):
            yield f"attempt {key} differs from the lock"
    if attempt["recording"]["messages"] != lock["recording"]["messages"]:
        yield "attempt recording differs from the lock"
    if start is None:
        return
    if attempt["number"] == 1:
        expected.update(
            {k: run.get(k) for k in ("framework_version", "framework_digest")}
        )
    expected.update(
        recording=attempt["recording"],
        engineering=attempt.get("engineering"),
        views=attempt.get("views", "all"),
        substitution_checks=attempt.get("substitution_checks", {}),
        acknowledged_effects=mapping(attempt.get("effects")).get("acknowledged", []),
    )
    for key, value in expected.items():
        if not canonical.same(start.get(key), value):
            yield f"run.attempt_started {key} differs from metadata or lock"
    if problem := containment_problem(lock, mapping(start.get("containment"))):
        yield problem


def retry_tags(doc, count):
    tags = doc.get("tags")
    expected = [f"includes {count} retried executions"] if count else []
    if type(tags) is not list:
        return False
    pattern = re.compile(r"includes .* retried executions", re.DOTALL)
    return [t for t in tags if isinstance(t, str) and pattern.fullmatch(t)] == expected


def check_records(exp, fail):
    """Check summaries against their causes even when the fold cannot finish."""
    run = mapping(exp.run_line["payload"]) if exp.run_line else {}
    previous = total = 0
    for number, line in sorted(exp.attempts.items()):
        previous = total
        attempt = line["payload"]
        stream = f"journal:{exp.run_id}:attempt-{number}"
        if stream in exp.malformed or records.check(records.ATTEMPT_RECORD, attempt):
            continue

        def problem(detail):
            fail("records", f"{stream}: {detail}", stream)

        journal = exp.journals.get(stream, ())
        end = final = None
        initialized = attempt["start"]["kind"] != "fresh"
        retries = 0
        diverged, boundaries = set(), set()
        lock = exp.lock(attempt["lock"]["digest"])
        first = next(iter(journal), None)
        if lock is not None:
            start = mapping(first.get("payload")) if first else None
            for detail in start_problems(run, attempt, lock, start):
                problem(detail)
        for row in journal:
            kind, p = row["record_type"], row["payload"]
            if final is not None or (
                kind == "run.attempt_started" and row["sequence"] != 1
            ):
                problem(f"misplaced attempt boundary at {row['sequence']}")
            if kind == "run.initialized":
                initialized = True
            elif kind == "run.ended":
                end = p
            elif kind == "run.retried":
                retries += 1
            elif kind == "run.caught_up" and p.get("phase") == "diverged":
                diverged.add(p["instance"])
            elif (
                kind == "run.checkpoint_published"
                and p.get("kind") == "failure_boundary"
            ):
                boundaries.add(p["name"])
            elif kind == "run.attempt_ended":
                final = p
        if final is not None:
            ends = mapping(end).get("ends")
            first_end = ends[0] if type(ends) is list and ends else {}
            condition = mapping(first_end).get("condition")
            state = final.get("state")
            outcomes = {"failure": "failed", "user_stop": "stopped"}
            if type(condition) is str:
                valid_state = state == outcomes.get(condition, "succeeded")
            else:
                valid_state = not initialized and state in ("failed", "stopped")
            checkpoint = final.get("checkpoint")
            expected = dict(
                condition=condition,
                not_deterministic=sorted(diverged),
                violations=mapping(end).get("violations", {}),
                retried=retries,
            )
            if (
                not valid_state
                or not retry_tags(final, retries)
                or checkpoint is not None
                and (state != "failed" or checkpoint not in boundaries)
                or not canonical.same(expected, {k: final[k] for k in expected})
            ):
                problem(
                    "final state, condition, violations or retries differ from journal"
                )
        if attempt["state"] in TERMINAL:
            total += retries
            if (
                final is None
                or attempt.get("not_deterministic", []) != sorted(diverged)
                or "end" not in attempt
                or not canonical.same(attempt["end"], end)
                or any(
                    not canonical.same(attempt.get(k), final[k])
                    for k in ("state", "retried", "tags", "violations")
                )
            ):
                problem("terminal metadata differs from journal end")
    if exp.malformed:
        return
    count = run.get("retried_executions")
    if (
        type(count) is not int
        or count not in (previous, total)
        or not retry_tags(run, count)
    ):
        fail("retry_order", "run retried_executions differs from finalized retries")
    elif count != total:
        exp.pending_retry_total = total


def live_destination(lock, decl, key, authority, credential):
    """S9 9.6.2 selects the named route before considering a wildcard."""
    routes = lock["network"].get("routes", {})
    if key not in routes or not isinstance(authority, str):
        return False
    route = routes[key]
    scheme, _, address = authority.partition("://")
    host, _, port = address.rpartition(":")
    defaults = {"https": "443", "http": "80"}
    private = route.get("private")
    valid_name = valid_host(host, private)
    if scheme not in defaults or not valid_name or private and key != host:
        return False
    if key == "*":
        return (
            port == defaults[scheme]
            and credential is None
            and not route.get("credentials")
            and not any(k.lower().rstrip(".") == host for k in routes)
        )
    expected = (key.lower().rstrip("."), route.get("scheme", "https"))
    if (host, scheme) != expected or port != str(route.get("port", defaults[scheme])):
        return False
    if not route.get("credentials"):
        return credential is None
    identity = lock["credential_identities"].get(credential, {})
    scope = identity.get("scope")
    if (
        scheme != "https"
        or "package" in mapping(route["target"])
        or credential not in route["credentials"]
        or credential not in decl.get("credentials", {}).values()
        or identity.get("use") != "mediated"
        or not isinstance(scope, str)
    ):
        return False
    domain, _, path = scope.partition("/")
    prefix = "/" + path
    return domain.lower().rstrip(".") == host and all(
        p == prefix or p.startswith(prefix if prefix.endswith("/") else prefix + "/")
        for p in route.get("paths", [])
    )


FENCES = {
    "run." + k for k in "committed rejected failed stopped ended attempt_ended".split()
}
OBSERVED = {
    "run." + k for k in "caught_up evidence failed retried committed rejected".split()
}


class Observations:
    """Bind observations to the fold immediately before their record."""

    def __init__(self, fold, lock, committed, fail, attempt, export):
        self.export = export
        self.fold, self.lock, self.committed, self.fail = fold, lock, committed, fail
        self.groups = {g["id"]: g for g in lock["dynamic_instances"]}
        self.repeating = {}
        self.failed = set()
        self.answered = set()
        self.sequences = {}
        self.failures = 0
        self.retryable = {}
        self.held_failures = set()
        self.orders = set()
        self.held = None
        self.automatic = {}
        self.segments = {}
        self.pending, self.settled = {}, set()
        self.restored = attempt["start"]["kind"] != "fresh"
        self.recording_lists = {}
        self.recording_positions = {}
        self.recording_calls = {}
        self.recording_selections = {}

    def declaration(self, name):
        if type(name) is not str:
            return None
        if self.fold.state is None:
            return self.lock["instances"].get(name)
        component = self.fold.state["components"].get(name)
        if component is None or component["status"] not in ("live", "initializing"):
            return None
        return self.lock["instances"].get(name) or self.groups.get(component["group"])

    def repeat(self, name, execution):
        """A single cursor for the evidence and network phases of a repetition."""
        count, seen, attempts = self.repeating[name]
        call = self.committed.get(execution)
        if not call or call[0] != name or call[2] not in attempts:
            return False
        last = next(reversed(seen), None)
        if execution == last:
            return True
        if last is not None and self.committed[last][3] >= call[3]:
            return False
        seen[execution] = 0
        return len(seen) <= count

    def observe(self, kind, p, where):
        if kind == "run.network":
            return self.network(p, where)
        if kind == "run.recording_selected":
            n = p["network"]
            if n in self.recording_selections or n in self.settled or n in self.pending:
                self.fail("intent", f"{where}: reused recording request number")
            cursor = p.get("cursor", p["route"])
            start = self.fold.state.get("recording_positions", {}).get(cursor, 0)
            last = self.recording_calls.get(cursor)
            self.recording_calls[cursor] = p["execution"]
            self.recording_selections[n] = p, start, last
            return
        if (self.pending or self.recording_selections) and kind in FENCES:
            execution = mapping(p.get("position")).get(
                "failed_execution", p.get("execution")
            )
            open_calls = [value[0][1] for value in self.pending.values()]
            open_calls += [
                value[0]["execution"] for value in self.recording_selections.values()
            ]
            if kind == "run.attempt_ended" or any(
                e is not None
                and (e == execution or kind in ("run.stopped", "run.ended"))
                for e in open_calls
            ):
                self.fail("fence", f"{where}: network request still open")
        name = mapping(p).get("instance")
        if kind == "run.held":
            if not p.get("while_held"):
                self.held = {k: v for k, v in p.items() if k != "while_held"}
            if p.get("failure") in self.retryable:
                self.held_failures.add(p["failure"])
        if kind == "run.resumed" and p.get("from") == "hold":
            hold = p["hold"].copy()
            orders = hold.pop("operator_reissues")
            expected = [
                e for _, e, _ in sorted(self.retryable[k] for k in self.held_failures)
            ]
            if (
                hold.get("resumable") is not True
                or not canonical.same(self.held, hold)
                or orders != expected
                or len(set(orders)) != len(orders)
                or not self.orders.isdisjoint(orders)
            ):
                self.fail("retry_order", f"{where}: invalid operator reissues")
            else:
                self.orders.update(orders)
            self.held_failures.clear()
            self.held = None
        if kind not in OBSERVED:
            if kind == "run.host_started" and (
                self.fold.ended or not self.declaration(name)
            ):
                self.fail("records", f"{where}: host outside instance lifetime")
            return
        if kind == "run.retried":
            old = p["failed"]
            base, _, prior = old.partition("/retry-")
            owner, failed, repeats = self.retryable.pop(p["failure"], (None,) * 3)
            row = self.declaration(owner) or {}
            if old in self.orders:
                self.orders.remove(old)
                eligible = p["backoff"] == 0
            else:
                self.automatic[base] = self.automatic.get(base, 0) + 1
                eligible = self.automatic[base] <= 3 and not repeats
                eligible = eligible and row.get("retry") == "single_step"
            if (
                not eligible
                or old != failed
                or p["failure"] in self.held_failures
                or not row.get("deterministic")
                or self.lock["failure_preset"] == "strict"
                or str(p["retry"] - 1) != (prior or "0")
            ):
                self.fail("retry_order", f"{where}: unauthorized retry of {old}")
            return
        flight = self.fold.flights.get(name)
        active = flight["execution"] if flight else None
        if kind == "run.failed":
            self.failures += 1
            execution = p["position"]["failed_execution"]
            if (
                p["failure"]
                != f"{self.fold.first[1]['attempt']}:failure-{self.failures}"
            ):
                self.fail("retry_order", f"{where}: wrong failure id")
            if execution is None and (
                p["inputs"] or "batch" in p["position"] or p["phase"] == "call"
            ):
                self.fail("retry_order", f"{where}: missing failed call")
            if execution is not None:
                expected = active
                if (
                    p["phase"] == "catch_up"
                    and active is not None
                    and active in self.failed
                ):
                    base, _, suffix = active.partition("/retry-")
                    expected = f"{base}/retry-{int(suffix or 0) + 1}"
                if (
                    execution != expected
                    or execution in self.failed
                    or not flight
                    or "batch" not in p["position"]
                    or p["position"]["batch"] != flight["batch"]
                    or p["inputs"] != flight["called"]["inputs"]
                ):
                    self.fail(
                        "retry_order", f"{where}: failure differs from the open call"
                    )
                self.failed.add(execution)
                if p["phase"] == "call" and not (p["validity"] or p["uncertain"]):
                    self.retryable[p["failure"]] = (name, execution, p["repeats"])
                elif p["phase"] == "catch_up":
                    self.retryable = {
                        k: v for k, v in self.retryable.items() if v[0] != name
                    }
            return
        if kind in ("run.committed", "run.rejected"):
            if p["execution"] in self.failed or p["execution"] in self.answered:
                self.fail("retry_order", f"{where}: answer after failure or rejection")
            if kind == "run.committed":
                self.committed[p["execution"]] = (
                    name,
                    flight["called"]["t"] if flight else None,
                    self.fold.first[1]["attempt"],
                    len(self.committed),
                )
            else:
                self.answered.add(p["execution"])
            return
        decl = self.declaration(name)
        if self.fold.ended or not decl or decl.get("driving") == "real":
            self.fail("records", f"{where}: invalid observation source {name}")
        if kind == "run.caught_up":
            if p["phase"] == "started":
                if name in self.repeating:
                    self.fail("records", f"{where}: nested catch-up")
                self.repeating[name] = (p["calls"], {}, p["attempts"])
            else:
                count, seen, attempts = self.repeating.pop(name, (-1, {}, []))
                executions = p["executions"]
                completed = set(executions)
                extra = [e for e in seen if e not in completed]
                diverged = p.get("execution")
                if diverged is not None and not extra:
                    extra = [diverged]
                calls = executions + extra
                valid = len(completed) == len(executions) and len(calls) <= count
                if p["phase"] == "finished":
                    valid &= not extra and len(calls) == count
                previous = -1
                for e in calls:
                    call = self.committed.get(e)
                    if (
                        not call
                        or call[0] != name
                        or call[2] not in attempts
                        or call[3] <= previous
                    ):
                        valid = False
                        break
                    previous = call[3]
                if (
                    not valid
                    or len(extra) > 1
                    or diverged is not None
                    and extra != [diverged]
                    or [e for e in calls if e in seen] != list(seen)
                ):
                    self.fail(
                        "records", f"{where}: catch-up differs from committed calls"
                    )
            return
        execution = p["execution"]
        if name in self.repeating:
            sequence = self.repeating[name][1]
            valid = p["tag"] == "caught_up" and self.repeat(name, execution)
            if not valid:
                self.fail("records", f"{where}: invalid repeated execution")
                return
        else:
            sequence = self.sequences
            execution = execution if execution is not None else active
            valid = (
                p["tag"] is None
                and active is not None
                and execution == active
                and active not in self.failed
                and active not in self.answered
            )
        if not valid or p["sequence"] != sequence.get(execution, 0) + 1:
            self.fail(
                "records",
                f"{where}: evidence source, execution, tag or sequence differs",
            )
        sequence[execution] = p["sequence"]

    def recording_matches(self, p, route, selection, replay):
        key, index, mode = (p[k] for k in ("route", "recording_entry", "source_mode"))
        strict = route.get("recording") or mapping(route.get("target")).get("recording")
        ref = route.get("cache") if mode == "cached" else strict
        if not selection:
            needs_selection = (
                strict and mode == "recorded" and not replay and p["execution"]
            )
            return index is None and mode != "cached" and not needs_selection
        selected, start, last = selection
        if not ref or mode == "live" or selected["entry"] != index:
            return False
        if selected["execution"] != p["execution"] or selected["route"] != key:
            return False
        digest = ref["list"]["digest"]
        entries = self.recording_lists.get(digest)
        if entries is None:
            entries = self.recording_lists[digest] = self.export.object_document(digest)
        if index >= len(entries):
            if mode == "recorded":
                raise Refused("recording selection skips an entry")
            return False
        entry = entries[index]
        if (
            mapping(route.get("duration_source")).get("kind") == "measured"
            and p.get("execution") is not None
            and p.get("t") is not None
            and entry.get("interval") is not None
            and not canonical.same(
                entry["interval"], mapping(p.get("charge")).get("interval")
            )
        ):
            return False
        cursor = key
        if route["target"] == "real":
            cursor += "/" + canonical.digest(ref)
        ordinal = index
        ignored = any(route.get("match_ignore", {}).values())
        has_match = mode == "cached" or "match" in entry["request"]
        field = "match" if ignored and has_match else "digest"
        content = mapping(p["request"]).get(field)
        if content is None or content != entry["request"].get(field):
            return False
        if mode == "cached":
            cursor += "/" + content
            ordinals = self.recording_positions.get((digest, field))
            if ordinals is None:
                counts, ordinals = {}, []
                for row in entries:
                    value = row["request"].get(field)
                    ordinals.append(counts.get(value, 0))
                    counts[value] = ordinals[-1] + 1
                self.recording_positions[digest, field] = ordinals
            ordinal = ordinals[index]
            if start != ordinal:
                return False
        elif not ordered_entry(
            entries, index, field, content, start, last == p["execution"]
        ):
            raise Refused(
                "recording selection skips an entry or violates its source order"
            )
        return (
            selected.get("cursor", key) == cursor
            and selected.get("position", index) == ordinal
            and same_reply(entry["response"], p["response"])
            and p.get("condition_resolved", True)
            == entry.get("condition_resolved", True)
            and all(
                p.get(f) == entry.get(f)
                for f in ("outcome", "code", "source_execution", "order_interval")
            )
        )

    def network(self, p, where):
        """One request number per attempt. Only in-progress requests retain identity."""
        n, source, e, key = (p[k] for k in ("network", "source", "execution", "route"))
        phase = p["phase"]
        packages = self.lock["network"].get("packages", {})
        package = source in packages
        decl = packages[source] if package else self.declaration(source)
        route = self.lock["network"].get("routes", {}).get(key)
        target = mapping(route).get("target")
        denied = p.get("outcome") == "denied"
        granted = key in mapping(decl).get("network", []) and route
        missing_grant = not granted and (key is not None or not denied)
        if decl is None or missing_grant or target == "deny" and not denied:
            self.fail("intent", f"{where}: request {n} has no granted route")
        replay = source in self.repeating
        if package:
            valid = e is None
        elif e is None:
            from_list = (self.restored or replay) and p.get("source_mode") == "recorded"
            valid = p["t"] is None and (
                denied or from_list and p.get("source_execution")
            )
        elif replay:
            valid = self.repeat(source, e) and self.committed[e][1] == p["t"]
        else:
            flight = mapping(self.fold.flights.get(source))
            closed = e in self.failed or e in self.answered or self.fold.ended
            current = not closed and flight.get("execution") == e
            valid = current and flight["called"]["t"] == p["t"]
        if not valid:
            self.fail("fence", f"{where}: request {n} outside its execution")
        if n in self.settled:
            self.fail("intent", f"{where}: reused network number {n}")
            return
        identity = (source, e, key, None if package else p["t"])
        previous, intent, offset = self.pending.get(n, (identity, None, 0))
        if previous != identity or phase == "intent" and n in self.pending:
            self.fail("intent", f"{where}: conflicting phases for request {n}")
        if phase == "segment":
            if (
                p["offset"] != offset
                or not p["size"]
                or ("response" in p) != (offset == 0)
                or (intent is None and "package" not in mapping(target))
            ):
                self.fail("intent", f"{where}: unexpected segment of request {n}")
            self.segments.setdefault(n, []).append(p)
            self.pending[n] = (identity, intent, offset + p["size"])
            return
        mode, origin = p["source_mode"], p["source_execution"]
        live = mode == "live"
        choice = route_mode(route) if route else None
        retry = e and "/retry-" in e and mode == "recorded" and origin is not None
        repeated = replay or retry
        wrong_mode = choice != mode and (choice, mode) != ("cached", "live")
        forbidden_live = live and (origin is not None or replay and not denied)
        from_list = repeated or e is None and not package
        if forbidden_live or wrong_mode and not (from_list or denied):
            self.fail("intent", f"{where}: request {n} contradicts its source mode")
        lost = p.get("outcome") == "mediator_lost"
        package_loss = lost and "package" in mapping(target) and offset > 0
        authority, credential = p["authority"], p["credential"]
        abandoned_package = package_loss and authority is credential is None
        upstream = live and not denied and not abandoned_package
        destination = (key, authority, credential)
        if upstream and not live_destination(self.lock, decl or {}, *destination):
            self.fail(
                "intent", f"{where}: destination or credential differs from grant"
            )
        fields = "authority request credential source_mode source_execution"
        fingerprint = canonical.digest([p[k] for k in fields.split()] + [p["wall"][0]])
        if phase == "intent":
            if not (live and target == "real") or replay:
                self.fail("intent", f"{where}: invalid live intent {n}")
            self.pending[n] = (identity, fingerprint, 0)
            return
        selection = self.recording_selections.pop(n, None)
        if not self.recording_matches(p, route or {}, selection, repeated):
            self.fail("intent", f"{where}: settlement differs from the selection")
        segments = self.segments.pop(n, [])
        full = self.lock["recording"]["messages"] == "full"
        response = mapping(p["response"])
        streamed = segments or live and "segments" in response
        if streamed and not self.export.stream_matches(p, segments, offset, full):
            self.fail("intent", f"{where}: settlement {n} differs from segments")
        cached_stream = not streamed and not live and "segments" in response
        if cached_stream and not recorded_stream(p, response, full):
            self.fail("intent", f"{where}: invalid recorded stream {n}")
        unowned_loss = not (intent or package_loss) if live else selection is None
        invalid_live_loss = live and (p["resolved"] or p["bytes"]["response"] != offset)
        changed = intent is not None and (fingerprint != intent or denied)
        if changed or lost and (unowned_loss or invalid_live_loss):
            self.fail("intent", f"{where}: settlement {n} differs from intent")
        self.pending.pop(n, None)
        self.settled.add(n)

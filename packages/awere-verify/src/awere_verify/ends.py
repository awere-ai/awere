"""S4 4.12 and S7B 7B.3-7B.4: component ends, framework events (checkpoints,
injections, settle decisions, ends), the end of the run, stops with the
failure-boundary rebuild, and settling below the frontier (S7 7.8.1 item 6)."""

from . import canonical
from .delivery import dropped
from .foldbase import END_ORDER, ENDING, Refused, base, pmax, pmin, wake_text


class Ends:
    """Ends, framework events and settling (part of ``Fold``). Changes ``state``
    (`pending_ends`, `checkpoints`, `injections`, `limit_counts`, `unsettled`,
    `latest_end`), the transient ``expect`` and ``pending_ends_new``, ``ended``,
    ``run_end`` and ``trace``."""

    def clear_inputs(self, name, component, drops):
        """End or removal drops queued inputs in effective-position order."""
        for input_ in sorted(
            component["pending"] + component["held"],
            key=lambda i: (i["effective"], i["id"]),
        ):
            drops.append(
                {
                    "id": input_["id"],
                    "receiver": name,
                    "effective": self.effective(name, input_["origin"]),
                    "reason": "receiver_removed"
                    if component["removal_at"] is not None
                    else "receiver_ended",
                }
            )
        component["pending"], component["held"], component["timers"] = [], [], []

    def end_component(self, name, component, pos, end, drops, ends):
        """A component's end: drops and a pending end (S4 4.12.1, 4.12.3)."""
        component["status"] = "ended"
        self.trace["component_ends"].append(
            {
                "component": name,
                "position": list(pos),
                "outcome": end["outcome"],
                "reason": end["reason"],
            }
        )
        self.clear_inputs(name, component, drops)
        self.state["latest_end"] = pmax(self.state["latest_end"], pos)
        if self.decl(name)["run_ending"]:
            ends.append(
                {
                    "component": name,
                    "condition": "end",
                    "outcome": end["outcome"],
                    "position": list(pos),
                    "reason": end["reason"],
                }
            )

    def pending_end(self, e):
        """A pending end, queued as a consequence (S4 4.12.3)."""
        self.pending_ends_new.append(e)

    def queue(self, drops, ends):
        """Consequences in order: drops, dynamic instances, pending ends (S7B 7B.4)."""
        self.expect += [("run.dropped", x) for x in drops]
        self.expect += [("run.dynamic_instance", x) for x in self.pending_dynamic]
        self.pending_dynamic = []
        for e in ends + self.pending_ends_new:
            self.state["pending_ends"].append(e)
            self.expect.append(("run.pending_end", e))
        self.pending_ends_new = []

    def framework_event(self, payload, version):
        """Checkpoint, injection, settle and ending events (S7B 7B.3)."""
        state, kind, drops = self.state, payload["kind"], []
        if kind == "settle":
            return self.settle_decisions(payload)
        if kind == "checkpoint":
            if not state["checkpoints"] or payload["position"] != [
                state["checkpoints"][0],
                0,
            ]:
                raise Refused(
                    f"run.framework_event: checkpoint at {payload['position']}, none "
                    "is due"
                )
            t = self.checkpoint_time = state["checkpoints"].pop(0)
            got = self.cut(t)
            if not canonical.same(payload.get("cut"), got):
                raise Refused(
                    f"run.framework_event: cut differs from the folded cut {got}"
                )
        elif kind == "injection":
            if not state["injections"]:
                raise Refused("run.framework_event: no injection is due")
            idx = state["injections"][0]
            injections = self.spec["injections"][idx]
            if payload["position"] != injections["position"]:
                raise Refused(
                    f"run.framework_event: injection at {payload['position']}, due at "
                    f"{injections['position']}"
                )
            state["injections"].pop(0)
            same = [
                k
                for k, x in enumerate(self.spec["injections"])
                if x["position"] == injections["position"]
            ]
            i = same.index(idx)  # I counts the injections at one position (S7B 7B.1)
            extra = {"name": f"injection-{i}", "value": injections["value"]}
            input_ = self.make_input(
                "awere",
                [0, i],
                injections["position"],
                injections["instance"],
                injections["port"],
                extra,
            )
            self.put(input_, drops)
        else:
            self.end_run(kind, payload["position"], drops)
        self.queue(drops, [])

    def end_run(self, kind, position, drops):
        """The end of the run and its `run.ended` (S4 4.12.1, S7B 7B.4)."""
        state = self.state
        if kind in ENDING:
            want = {
                "quiescence": state["last_event"],
                "all_ended": state["latest_end"],
                "end_time": [self.spec["end_time"], 0]
                if self.spec["end_time"] is not None
                else None,
            }[kind]
            if position != want or not self.end_holds(kind):
                raise Refused(
                    f"run.framework_event: {kind} at {position}, folded {want}; or the "
                    "condition does not hold"
                )
            ends = [
                {
                    "component": None,
                    "condition": kind,
                    "outcome": None,
                    "position": position,
                    "reason": None,
                }
            ]
        else:
            first = pmin(*[e["position"] for e in state["pending_ends"]])
            ends = [e for e in state["pending_ends"] if e["position"] == first]
            if not ends or ends[0]["condition"] != kind or position != first:
                raise Refused(
                    f"run.framework_event: {kind} at {position}, the earliest pending "
                    f"end is {first}"
                )
            ends = sorted(
                (e for e in state["pending_ends"] if e["position"] == first),
                key=lambda e: (
                    END_ORDER.index(e["condition"])
                    if e["condition"] in END_ORDER
                    else 9,
                    e["component"] or "",
                ),
            )
        self.end_record(
            ends, ends[0]["position"], drain=kind not in ("quiescence", "all_ended")
        )

    def end_holds(self, kind):
        """S4 4.12.1: quiescence has no call in flight, no item and no framework event
        but the logical end; all_ended has every component ended."""
        state, components = self.state, self.state["components"].values()
        if kind == "all_ended":
            return all(x["status"] in ("ended", "removed") for x in components)
        if kind == "quiescence":
            events = (
                state["checkpoints"] or state["injections"] or state["pending_ends"]
            )
            items = [
                x
                for x in components
                if x["status"] in ("live", "initializing")
                and (x["timers"] or x["pending"])
            ]
            return not (self.flights or events or items)
        return True

    def end_record(self, ends, end_pos, drain=False):
        """The `run.ended` document of S7B 7B.4."""
        state = self.state
        components = state["components"]
        lists = {
            k: {n: sorted(i["id"] for i in x[k]) for n, x in components.items() if x[k]}
            for k in ("held", "pending")
        }
        unanswered = {
            n: sorted(x["outstanding"])
            for n, x in components.items()
            if x["outstanding"]
        }
        after = self.after_end(end_pos if drain else None)
        ends = [e for e in ends if e["position"] == end_pos]
        record = {
            "ends": ends,
            "held": lists["held"],
            "unanswered": unanswered,
            "pending": lists["pending"],
            "violations": {
                n: x["violations"] for n, x in components.items() if x["violations"]
            },
            "final_tau": {n: x["tau"] for n, x in components.items()},
            "ran_past": sorted(
                n for n, x in components.items() if drain and x["tau"] > end_pos
            ),
            "after_end": after,
        }
        self.expect.append(("run.ended", record))

    def after_end(self, p):
        """S7B 7B.4 `after_end` at a draining end at p: the keys after p of the outputs
        committed in this attempt and the history its start continues, and of
        `unsettled`."""
        if p is None:
            return []
        old = sorted([u[1], u[0], u[2]] for u in self.state["unsettled"] if u[0] > p)
        outputs = [
            [o["sender"], o["position"], o["emission"]] for o in self.trace["outputs"]
        ]
        keys = {(s, tuple(q), e) for s, q, e in self.history + outputs if q > p}
        after = [
            [s, list(q), e]
            for s, q, e in sorted(keys | {(s, tuple(q), e) for s, q, e in old})
        ]
        return after

    def checkpoint_cut(self, t):
        """The checkpoint cut of S7B 7B.3: single at T for a scheduled checkpoint, else
        mixed.
        """
        components = {
            n: {
                "tau": x["tau"],
                "busy_until": x["tau"][0]
                if t is not None and x["tau"] > [t, 0]
                else None,
                "status": x["status"],
            }
            for n, x in self.state["components"].items()
        }
        return {
            "kind": "single" if t is not None else "mixed",
            "time": t,
            "components": components,
        }

    def cut(self, t):
        """The scheduling Cut of a checkpoint event (S7B 7B.3 Cut)."""
        components = {}
        for n, x in self.state["components"].items():
            components[n] = {
                "status": x["status"],
                "tau": x["tau"],
                "busy_until": x["tau"][0] if x["tau"] > [t, 0] else None,
                "timers": [
                    [timer["id"], timer["at"], timer["position"], timer["floor"]]
                    for timer in x["timers"]
                ],
                "pending": [[i["id"], i["effective"]] for i in x["pending"]],
                "held": [[i["id"], i["effective"]] for i in x["held"]],
                "wake_on": wake_text(x["wake_on"]),
            }
        return {"time": t, "components": components}

    def stopped(self, payload, version):
        """A stop, with failure-boundary exclusions by base id (S7B 7B.4)."""
        # An exclusion names a call by its base id (S7B 7B.4).
        excluded = {base(x) for x in payload["excluded"]}
        open_calls = {base(flight["execution"]) for flight in self.flights.values()}
        if not excluded <= open_calls:
            raise Refused(
                f"run.stopped: excluded {sorted(excluded - open_calls)} are not in "
                "flight"
            )
        if excluded:
            self.state = self.rebuilt(excluded).state
            gone = {base(x) for x in excluded}
            self.trace["inputs"] = [
                x for x in self.trace["inputs"] if base(x[0]) not in gone
            ]
            self.flights = {
                n: f
                for n, f in self.flights.items()
                if base(f["execution"]) not in excluded
            }
        end = {
            "component": payload.get("component"),
            "condition": payload["kind"],
            "outcome": payload.get("outcome"),
            "position": None,
            "reason": None,
        }
        self.end_record([end], None)

    def rebuilt(self, excluded):
        """S7B 7B.4: the state at the cut without the excluded open calls, folded again
        from the base.
        """
        bases = {base(x) for x in excluded}
        f = type(self)(self.spec, self.full, self.base)
        f.base = f.state
        for record_type, version, payload in self.log:
            # An exclusion names a call by its base id (S7B 7B.4).
            if (
                record_type in ("run.called", "run.retried")
                and base(payload.get("execution", "")) in bases
            ):
                continue  # a retry of a left-out call changes nothing
            if record_type == "run.rejected" and base(payload["execution"]) in bases:
                f.state["components"][payload["instance"]]["violations"] += 1
                continue
            if record_type in ("run.stopped",):
                continue
            f._apply(record_type, version, payload)
        return f

    def settle_decisions(self, payload):
        """S7B 7B.3: a settle applies its releases, then its removals."""
        state, drops = self.state, []
        for request_id in payload["released"]:
            owner = next(
                (
                    n
                    for n, x in state["components"].items()
                    if any(i["id"] == request_id for i in x.get("parked", []))
                ),
                None,
            )
            if owner is None:
                raise Refused(
                    f"run.framework_event: released {request_id} is not parked"
                )
            component = state["components"][owner]
            input_ = next(i for i in component["parked"] if i["id"] == request_id)
            component["parked"].remove(input_)
            if not component["parked"]:
                del component["parked"]
            if (
                component["removal_at"] is not None
                and input_["origin"] > component["removal_at"]
            ):
                drops.append(dropped(input_, "sender_removed"))
            else:
                self.released.setdefault(owner, []).append(input_["origin"])
                if (
                    input_["reply_to"] is not None
                    and input_["receiver"] in state["components"]
                ):
                    state["components"][input_["receiver"]]["outstanding"].pop(
                        input_["reply_to"], None
                    )
                self.put(input_, drops)
        for m in payload["removed"]:
            component = state["components"].get(m)
            if (
                component is None
                or component["group"] is None
                or component["removal_at"] is None
                or m in self.flights
            ):
                raise Refused(
                    f"run.framework_event: removed {m} has no committed removal, or a "
                    "call in flight"
                )
            if component["status"] != "ended" and any(
                pos < component["removal_at"] for pos, _ in self.items(m)
            ):
                raise Refused(
                    f"run.framework_event: removed {m} has an item before its removal "
                    "position"
                )
            self.clear_inputs(m, component, drops)
            if component["status"] != "ended":
                # An ended instance is retired at once: no K6 term (S7 7.8.4 item 5).
                self.live_removed.add(m)
            component["status"] = "removed"
        self.retire()
        self.queue(drops, [])

    def settle(self, elapsed):
        """Settling: message limits below the frontier, the feed (S7 7.8.1 item 6)."""
        state = self.state
        for name, w in elapsed.items():
            if name in self.flights and self.flights[name]["measured"]:
                self.flights[name]["w"] = w
        f = self.framework_position()
        starts = [self.start(n) for n in state["components"]]
        frontier = pmin(f, *starts)
        keep = []
        for u in state["unsettled"]:
            if frontier is None or u[0] < frontier:
                self.count(u)
            else:
                keep.append(u)
        state["unsettled"] = keep
        new_ends, self.pending_ends_new = self.pending_ends_new, []
        for e in new_ends:
            state["pending_ends"].append(e)
            self.expect.append(("run.pending_end", e))
        self.prune_feed()

    def count(self, u):
        """Count an output for the run's and its sender's limits (S4 4.12.4)."""
        state, (q, sender, _) = self.state, u
        limits = [
            ("*", self.spec["max_messages"]),
            (sender, self.decl(sender)["max_messages"]),
        ]
        for key, limit in limits:
            if limit is None or state["limit_counts"].get(key) == -1:
                continue
            n = state["limit_counts"].get(key, 0) + 1
            state["limit_counts"][key] = n
            if n >= limit:
                state["limit_counts"][key] = -1
                cond = "max_messages" if key == "*" else "component_max_messages"
                self.pending_ends_new.append(
                    {
                        "component": None if key == "*" else sender,
                        "condition": cond,
                        "outcome": None,
                        "position": list(q),
                        "reason": None,
                    }
                )

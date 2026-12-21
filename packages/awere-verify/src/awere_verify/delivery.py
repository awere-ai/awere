"""S7B 7B.3 "Deliveries" and S4 4.6: the inputs an output makes and where they are
placed, held, parked or dropped."""


def message_value(holder):
    """Preserve the distinction even when a full value is null."""
    key = "value_digest" if "value_digest" in holder else "value"
    return {key: holder[key]}


def dropped(input_, reason):
    """The run.dropped payload for an input at its recorded effective position."""
    return {
        "id": input_["id"],
        "receiver": input_["receiver"],
        "effective": input_["effective"],
        "reason": reason,
    }


class Delivery:
    """Delivering a committed output (part of ``Fold``). Changes ``state``
    (receivers' pending and held inputs, parked outputs, `unsettled`, `feed`,
    `outstanding`), and appends to the caller's ``drops`` and ``added`` lists and to
    ``causality``."""

    def deliver_output(self, sender, i, out, q, busy, drops, added):
        """Deliver one output (S7B 7B.3 Deliveries; S4 4.12.4 item 5). Every output
        of a result counts toward the message limits and the microstep cap, whatever
        its port, dynamic-instance requests included (S4 4.12.4 item 1)."""
        declaration = self.decl(sender)
        kind = declaration["ports"].get(out["port"])
        self.state["unsettled"].append([list(q), sender, i])
        self.state["unsettled"].sort()
        microstep_cap = self.spec["max_microsteps_per_instant"]
        if microstep_cap is not None and q[1] > microstep_cap:
            self.pending_end(
                {
                    "component": None,
                    "condition": "max_microsteps_per_instant",
                    "outcome": None,
                    "position": [q[0], microstep_cap + 1],
                    "reason": None,
                }
            )
        if kind == "dynamic_instance_request":
            return self.dynamic_request(sender, i, out, q, drops, added)
        if kind == "request":
            self.state["components"][sender]["outstanding"][out["request_id"]] = list(q)
        reply = (
            self.state["components"][sender]["delivered_requests"].pop(out["reply_to"])
            if kind == "reply"
            else None
        )
        receiver = reply[0] if reply else out.get("receiver")
        targets, fed = self.targets(sender, out["port"])
        ids = [
            self.place(sender, i, out, q, r, to_port, busy, drops, reply)
            for r, to_port in targets
            if receiver in (None, r)
        ]

        def minted(group):
            """Every id minted for a group (S7B 7B.5 rule 5)."""
            count = self.state["dynamic_instance_counts"][group]
            return [f"{group}-{n}" for n in range(1, count + 1)]

        feed = (
            bool(fed)
            and reply is None
            and (
                receiver is None
                or (
                    self.group_of(receiver) in fed
                    and receiver not in minted(self.group_of(receiver))
                )
            )
        )
        if feed:  # a later dynamic instance may receive it (S4 4.6.3 item 3)
            entry = {
                "sender": sender,
                "port": out["port"],
                "position": list(q),
                "emission": i,
                **message_value(out),
                "request_id": out.get("request_id"),
            }
            if "object_pointers" in out:
                entry["object_pointers"] = out["object_pointers"]
            if receiver is not None:
                entry["receiver"] = receiver
            self.state["feed"].append(entry)
            self.state["feed"].sort(key=lambda f: (f["sender"], f["port"]))
        return [x for x in ids if x is not None]

    def make_input(self, sender, emission, q, receiver, port, extra):
        """An Input of S7B 7B.5, with the id `in:T.M:SENDER:EMISSION:RECEIVER:PORT`
        of 7B.1."""
        name = emission[1] if sender != "awere" else extra["name"]
        input_ = {
            "id": f"in:{q[0]}.{q[1]}:{sender}:{name}:{receiver}:{port}",
            "receiver": receiver,
            "port": port,
            "sender": sender,
            "emission": list(emission),
            "origin": list(q),
            "stamp": q[0],
            "effective": self.effective(receiver, q),
            **message_value(extra),
            "reply_to": extra.get("reply_to"),
            "request_id": extra.get("request_id"),
        }
        if extra.get("object_pointers"):
            input_["object_pointers"] = extra["object_pointers"]
        return input_

    def place(self, sender, i, out, q, receiver, port, busy, drops, reply=None):
        """One input of an output at one receiver."""
        extra = out if reply is None else dict(out, reply_to=reply[1])
        input_ = self.make_input(sender, [0, i], q, receiver, port, extra)
        park = busy and self.group_of(sender) is not None
        if reply is not None and not park and receiver in self.state["components"]:
            self.state["components"][receiver]["outstanding"].pop(reply[1], None)
        return self.put(input_, drops, park=park)

    def put(self, input_, drops, park=False):
        """Place an input at its receiver, or drop it (S4 4.6.3, 4.12.1)."""
        receiving = self.state["components"].get(input_["receiver"])
        if park:
            self.state["components"][input_["sender"]].setdefault("parked", []).append(
                input_
            )
            return input_["id"]
        gone = receiving is None or (
            receiving["status"] == "removed" and input_["receiver"] in self.live_removed
        )
        if gone and input_["effective"] < self.retired.get(
            input_["receiver"], (receiving or {}).get("removal_at") or [-1, 0]
        ):
            self.finding(
                "causality.removal",
                f"{input_['id']} at {input_['effective']} arrives after the removal",
            )
        if receiving is None or receiving["status"] in ("ended", "removed"):
            ended = (
                receiving is not None
                and receiving["status"] == "ended"
                and receiving["removal_at"] is None
            )
            reason = "receiver_ended" if ended else "receiver_removed"
            drops.append(dropped(input_, reason))
            return input_["id"]
        if (
            receiving["added_at"] is not None
            and input_["effective"] < receiving["added_at"]
        ):
            drops.append(dropped(input_, "before_activation"))
            return None  # not a delivery (S3 3.8): the deliveries list leaves it out
        last, effective = self.last_call.get(input_["receiver"]), input_["effective"]
        held = not self.satisfies(receiving["wake_on"], input_)
        flight = self.flights.get(input_["receiver"])
        if (
            flight is not None
            and not flight["measured"]
            and flight["bound"] is not None
            and effective < flight["bound"]
        ):
            self.finding(
                "causality.placement",
                f"{input_['id']} at {effective} lies before the bound "
                f"{flight['bound']}",
            )
        if effective < receiving["tau"] and flight is None:
            if last is None and self.unknown_last:
                # the last call is in a journal not at hand: neither
                # checked nor refused
                self.busy_unchecked += 1
            elif not (last and last[1] and last[0] < effective):
                check = "causality.busy" if last and last[1] else "causality.placement"
                self.finding(
                    check,
                    f"{input_['id']} at {effective} lies before τ {receiving['tau']} "
                    f"of {input_['receiver']}",
                )
            input_["effective"] = list(receiving["tau"])
        (receiving["held"] if held else receiving["pending"]).append(input_)
        self.sort_inputs(receiving)
        return input_["id"]

"""S4 4.5.5 and S7B 7B.3 "Return checks": the identifier of the first check a call's
result fails. These checks read the state and the call in flight and change nothing."""

from .foldbase import lb


class ReturnChecks:
    """The return checks of a result, in the order of S7B 7B.3 (part of ``Fold``).
    They read ``state`` and the flight and change nothing."""

    def result_checks(self, name, flight, result, measured_duration, charge=0):
        """S7B 7B.3 "Return checks": the identifier of the first check the result fails,
        or None.
        """
        batch = flight["batch"]
        bound = flight["bound"]
        measured = flight["measured"]
        component = self.state["components"][name]
        if measured and result["t_end"] is not None:
            return "t_end_unexpected"
        if not measured and result["t_end"] is None:
            return "t_end_missing"
        batch_time = batch[0] if batch else component["tau"][0]
        if measured:
            t_end = batch_time + max(
                (measured_duration or 0) + charge, self.decl(name)["lookahead"]
            )
        else:
            t_end = result["t_end"]
        if t_end < batch_time:
            return "t_end_before_batch"
        if not measured and bound is not None and t_end > bound[0]:
            return "t_end_beyond_bound"
        if batch is None and result["outputs"]:
            return "eager_output"
        if batch is None and result["end"] is not None:
            return "eager_end"
        if batch is not None:
            pos = [t_end, batch[1] + 1] if t_end == batch[0] else [t_end, 1]
            if result["outputs"] and pos < lb(batch, flight["floor"]):
                return "output_below_lower_bound"
            late = (
                not measured
                and bound is not None
                and t_end != batch_time
                and t_end >= bound[0]
            )
            if (result["outputs"] or result["end"] is not None) and late:
                return "output_at_bound_time"
        seen = set()
        for t in result["timers"]["set"]:
            if t["id"] in seen:
                return "duplicate_timer_id"
            seen.add(t["id"])
            if t["at"] < (batch_time if measured else t_end):
                return "timer_before_t_end"
            if batch is None and (
                flight["next"] is None or [t["at"], 0] < flight["next"]
            ):
                return "eager_timer_before_next_event"
        return self.output_checks(name, component, result["outputs"])

    def output_checks(self, name, component, outputs):
        """Return check 8 and the port checks of S7B 7B.3 "Return checks"."""
        ports, ids, answered = self.decl(name)["ports"], set(), set()
        waiting = {
            i["reply_to"]
            for i in component["pending"] + component["held"]
            if i["reply_to"] is not None
        }
        for output in outputs:
            kind = ports.get(output["port"])
            if output.get("receiver") is not None:
                if kind:
                    return "output_receiver_not_allowed"
                if not self.receiver_known(name, output["port"], output["receiver"]):
                    return "output_receiver_unknown"
            if kind == "request":
                if "request_id" not in output:
                    return "request_without_id"
                if (
                    output["request_id"] in ids
                    or output["request_id"] in component["outstanding"]
                    or output["request_id"] in waiting
                ):
                    return "request_id_reused"
                ids.add(output["request_id"])
                if "reply_to" in output:
                    return "reply_fields_on_message_port"
            elif kind == "reply":
                if (
                    output.get("reply_to") not in component["delivered_requests"]
                    or output["reply_to"] in answered
                ):
                    return "reply_unknown_request"
                requester = component["delivered_requests"][output["reply_to"]][0]
                routes, _ = self.targets(name, output["port"])
                if sum(receiver == requester for receiver, _ in routes) != 1:
                    return "reply_unknown_request"
                answered.add(output["reply_to"])
                if "request_id" in output:
                    return "reply_fields_on_message_port"
            elif kind == "dynamic_instance_request":
                v = output["value"]
                if not _valid_dynamic_request(v):
                    return "dynamic_instance_request_invalid"
            elif kind == "dynamic_instance_reply":
                return "output_on_framework_port"
            elif "request_id" in output or "reply_to" in output:
                return "reply_fields_on_message_port"
        return None

    def receiver_known(self, sender, port, receiver):
        """S4 4.5.5 item 8: a connection to the receiver, or a group's id."""
        for to_instance, _, group in self.connections(sender, port):
            if to_instance == receiver:
                return True
            suffix = (
                receiver[len(group) + 1 :]
                if group and receiver.startswith(group + "-")
                else ""
            )
            if group and suffix.isdigit() and suffix[0] != "0":
                return True
        return False


def _valid_dynamic_request(v):
    """S7B 7B.3, the paragraph after "Return checks": only these members are checked."""
    if type(v) is not dict or ("reference" in v and type(v["reference"]) is not str):
        return False
    if v.get("kind") == "add":
        return (
            type(v.get("group", v.get("template"))) is str
            and type(v.get("name", "")) is str
        )
    return (
        v.get("kind") == "remove"
        and type(v.get("instance", v.get("member"))) is str
        and type(v.get("reason", "")) is str
    )

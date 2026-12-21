"""S3 3.8 and S4 4.6.3: dynamic-instance requests and their replies, initialization
of added instances, retirement of removed ones and the feed (S7B 7B.5 rules 5-7)."""

from . import canonical
from .foldbase import Refused


class DynamicInstances:
    """Dynamic instances (part of ``Fold``). Changes ``state`` (`components`,
    `dynamic_instances`, `dynamic_instance_counts`, `feed`) and the transient ``adds``,
    ``pending_dynamic``, ``retired``, ``released`` and ``live_removed``."""

    def dynamic_request(self, sender, i, out, q, drops, added):
        """An add or remove request and its reply (S3 3.8; S7B 7B.5 rule 7)."""
        request, state = out["value"], self.state
        request = request if type(request) is dict else {}
        activation = [q[0], q[1] + 1]
        kind = request.get("kind")
        group = request.get("group", request.get("template"))
        instance = None
        outcome = None
        reason = None
        if kind == "add":
            group_spec = self.groups.get(group)
            # The group's instances that are not removed and not being removed.
            current = 0
            for member in state["dynamic_instances"]:
                member_state = state["components"][member]
                if (
                    member_state["group"] == group
                    and member_state["status"] != "removed"
                    and member_state["removal_at"] is None
                ):
                    current += 1
            if group_spec is None:
                outcome, reason = "refused", "unknown_group"
            elif sender not in group_spec["managers"]:
                outcome, reason = "refused", "not_authorized"
            elif current >= group_spec["max_instances"]:
                outcome, reason = "refused", "max_instances"
            else:
                state["dynamic_instance_counts"][group] += 1
                instance = f"{group}-{state['dynamic_instance_counts'][group]}"
                state["components"][instance] = self.component(
                    activation, group, activation, "initializing"
                )
                state["dynamic_instances"].append(instance)
                self.adds[instance] = {
                    "group": group,
                    "name": request.get("name", ""),
                    "config": request.get("config"),
                    "add_time": q[0],
                }
                added.append(instance)
                outcome = "added"
                for f in state["feed"]:
                    for _, to_port, feed_group in self.connections(
                        f["sender"], f["port"]
                    ):
                        if (
                            feed_group == group
                            and f["position"] >= activation
                            and f.get("receiver", instance) == instance
                        ):
                            self.put(
                                self.make_input(
                                    f["sender"],
                                    [0, f["emission"]],
                                    f["position"],
                                    instance,
                                    to_port,
                                    f,
                                ),
                                drops,
                            )
        elif kind == "remove":
            instance = request.get("instance", request.get("member"))
            component = state["components"].get(instance)
            group = component["group"] if component else None
            if (
                component is None
                or group is None
                or component["removal_at"] is not None
            ):
                outcome, reason, group = "refused", "unknown_instance", group
            elif sender not in self.groups[group]["managers"]:
                outcome, reason = "refused", "not_authorized"
            else:
                component["removal_at"] = activation
                outcome = "removed"
                if any(o > activation for o in self.released.get(instance, [])):
                    self.finding(
                        "causality.release",
                        f"{instance}: a released output lies at or after removal "
                        f"{activation}",
                    )
        else:
            outcome, reason = "refused", "invalid_request"
        self.pending_dynamic.append(
            {
                "requester": sender,
                "position": list(q),
                "emission": i,
                "kind": kind,
                "group": group,
                "instance": instance,
                "outcome": outcome,
                "reason": reason,
            }
        )
        # The reply of awere.dynamic-instances 1.0 (spec/schema): added
        # {instance, name}, removed {instance},
        # refused {request, reason}; each with the request's reference.
        reply = {"kind": outcome}
        if outcome == "added":
            reply |= {"instance": instance, "name": request.get("name", "")}
        elif outcome == "removed":
            reply["instance"] = instance
        else:
            reply |= {"request": kind, "reason": reason}
        if "reference" in request:
            reply["reference"] = request["reference"]
        port = next(
            position
            for position, k in self.decl(sender)["ports"].items()
            if k == "dynamic_instance_reply"
        )
        input_ = self.make_input(
            "awere",
            [1, i],
            activation,
            sender,
            port,
            {"name": f"dynamic-instance-{i}", "value": reply},
        )
        return [self.put(input_, drops)]

    def instance_initialized(self, payload, version):
        """The initialization of an added instance (S7B 7B.3)."""
        instance = payload["instance"]
        want = self.adds.pop(instance, None)
        component = self.state["components"].get(instance)
        if want is None or component is None or component["status"] != "initializing":
            raise Refused(f"run.instance_initialized: {instance} is not initializing")
        for k in ("group", "name", "config", "add_time"):
            if not canonical.same(payload[k], want[k]):
                raise Refused(
                    f"run.instance_initialized: {k} {payload[k]!r}, the add gives "
                    f"{want[k]!r}"
                )
        component["status"] = "live"
        activation = component["added_at"]
        for t in payload["timers"]:
            timer_id, at = t["id"], t["at"]
            if at < want["add_time"]:
                raise Refused(
                    f"run.instance_initialized: timer {timer_id} before the add time"
                )
            pos = list(activation) if at == activation[0] else [at, 0]
            component["timers"].append(
                {
                    "id": timer_id,
                    "at": at,
                    "position": pos,
                    "floor": max(at, want["add_time"]),
                }
            )
        component["timers"].sort(key=lambda t: t["id"])

    def retire(self):
        """Retire removed instances without parked outputs (S7B 7B.5 rule 5)."""
        state = self.state
        for m in list(state["dynamic_instances"]):
            component = state["components"][m]
            if component["status"] == "removed" and not component.get("parked"):
                if m in self.live_removed:
                    self.retired[m] = component["removal_at"]
                del state["components"][m]
                state["dynamic_instances"].remove(m)
                state["limit_counts"].pop(m, None)

    def prune_feed(self):
        """Forget feed outputs that no later dynamic instance can receive: those before
        τ of every manager that could still add one (S7B 7B.5 rule 6)."""
        state = self.state
        keep = []
        for feed_output in state["feed"]:
            for group in {
                group
                for _, _, group in self.connections(
                    feed_output["sender"], feed_output["port"]
                )
                if group
            }:
                m = self.groups[group]["managers"][0]
                component = state["components"].get(m)
                if (
                    component is not None
                    and component["status"] == "live"
                    and feed_output["position"] >= component["tau"]
                ):
                    keep.append(feed_output)
                    break
        state["feed"] = keep

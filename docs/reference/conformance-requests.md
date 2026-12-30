---
description: Specify requests and expected recipients in a conformance scenario.
---

# Exercise requests and directed outputs

Test that your program answers requests and sends each message to the intended recipient.

## A component that answers requests

An injection is a message from the framework, so a replier (a model gateway, a tool
server) cannot answer it: a reply needs a request that the component received from a
requester, and the injection of a value on a request input port is refused. To check such
a component as a package, list `requests` in its scenario:

```json
{
  "format": "awere.conformance-scenario",
  "version": 1,
  "config": {},
  "end": "5",
  "requests": [
    {
      "at": "0",
      "port": "question",
      "value": {
        "q": 21
      }
    },
    {
      "at": "1",
      "port": "question",
      "value": {
        "q": 2
      }
    }
  ]
}
```

The suite then acts as the requester. It adds an instance named `requester` to the run,
which sends each request on its time as a proper request with an id, on a request port
wired to the named input port of the component, and receives the replies on reply ports
wired back from the component's reply output ports, as a real requester would be
(a request input port needs a reply output port in the other direction, S3 3.4). The
`port` is a request input port of the component; `at` is a duration (`"n"` or `"n/d"`, in
seconds) that is a whole number of nanoseconds and before the scenario's `end`: a request
at or after `end` would never be sent and is refused when the scenario is read. An injection on a request port is
refused with a pointer to `requests`.

The component is checked as for any scenario. Its replies are checked against the
schema of the reply port like any output (a breach fails `obligations`), they are
journaled with the requests, and a request that has no reply when the run ends fails the
`run` check: give the component time (a later `end`) or have it reply. The same check fails
when the run ended before the requester sent every request of the list (the component ended
the run, or a failure stopped it).

The requester is the framework's own host program. It does not run on any SDK, and it does not
run in your component's environment at all: the suite serves it as a task of the `awere` process,
beside the component (an in-process peer), so nothing of the Python SDK needs to be installed for
it, and it works the same whether the component runs as a plain process or in a sandbox. A
component's environment needs only what the component's own host needs.

### A request with an object

A replier whose request port requires an object in its value (a screenshot, an image, a
document) is checked with `object_pointers` on the request. They are written as in a message (S5 5.7.2):
`value` holds the object's reference at each place, and `object_pointers` lists the places as JSON
pointers:

```json
{
  "format": "awere.conformance-scenario",
  "version": 1,
  "config": {},
  "end": "5",
  "requests": [
    {
      "at": "0",
      "port": "ask",
      "value": {
        "caption": "a",
        "image": {
          "digest": "sha256:abf0...",
          "size": 13,
          "media_type": "image/png"
        }
      },
      "object_pointers": [
        "/image"
      ]
    }
  ]
}
```

The bytes are the member `sha256-<hex>` of `conformance-objects.tar` beside the scenario file
(in a package, beside its `conformance.json`), one for each reference (`abf0...` above). The
tar has the form of a bundle: regular files only, mode 0755 for an executable file and 0644
for any other file. The suite opens only that
file, without following a link at any step of the path, requires a regular file with one link,
members of at most 8 MiB (32 MiB for all the objects of a scenario), and checks each size and
digest against the reference. Packaged request objects are read by digest.
See [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance) for the requester package and its object bytes.
Review unfamiliar scenarios, their file references and the host code before running
a check. Package checks default to `debug`, which runs without a sandbox.

The pointers are RFC 6901 (read left to right), sorted by code point, without repeats and none
inside another; `""` is the whole `value`, for a port whose schema root is an object. The value of
each request, with its references in place, is checked against the schema of its port when the
scenario is read: a wrong media type or an object where the schema declares none is a scenario
error, not a failure of the subject. An injection carries no objects: the framework's inputs
are plain data, so send the object in a request instead.

While you write the test it is easier to name the file: that is the **development form**. A
request puts `null` where the object goes and lists in `objects` the place, the file and its
media type, the file a path below the scenario's directory. It is accepted wherever the
scenario is not in a package: in a development directory, where the files lie below
`conformance-objects/`, and in a scenario file outside any package:

```json
"value": {"caption": "a", "image": null},
"objects": [{"pointer": "/image", "file": "conformance-objects/pixel.png", "media_type": "image/png"}]
```

```bash
awere component check host                    # reads host/conformance-objects/pixel.png
awere component pack host -o build/host       # writes build/host/conformance-objects.tar
```

`awere component pack` converts the scenario of a development directory to the package form:
it adds each file to `conformance-objects.tar` as the member `sha256-<hex>`, writes the
reference into `value` and the pointers into `object_pointers`, and writes the scenario again
(indented, members sorted); a scenario without such objects is packed unchanged. The
development directory and its package therefore have the same package digest. In a package a
scenario that names a `file` is refused (`scenario_needs_development`). The scenario of a
component names no `package` and no `run_spec`: pack refuses one that does, and such a scenario
is a file of its own, checked with `awere component check SCENARIO`.
## A component that directs its outputs

A package scenario wires no plain output port, so a `ctx.emit(..., to="alice")` names nobody and
the check fails with `output_receiver_unknown`. `receivers` lists the instances to add, each a stub
of the suite connected from every plain output port of the component:

```json
{
  "format": "awere.conformance-scenario",
  "version": 1,
  "receivers": ["alice", "bob"]
}
```

The dynamic instances of the [group](conformance-scenarios.md#dynamic-instances) are connected
from those ports too, so a World can direct outputs to the dynamic instances it added without any
`receivers`. The stub ignores what it gets, so bound invariance, the varied handles and determinism
cover `to=` through the outputs. In an SDK project, `sdk.Scenario(World, ..., receivers=("alice",
"bob"))` writes it. A name that is not an instance name, or that is `subject` or `requester`, is
refused (`scenario_invalid`, pointer `/receivers/<n>`). A run-spec scenario needs none: its run spec
states the instances and connections.

Specification — [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [S5 §5.16](../spec/S5-host-protocol.md)

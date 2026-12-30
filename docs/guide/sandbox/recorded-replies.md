---
description: Record network replies during a run and reuse them in another run without calling the service again.
---

# Record and reuse replies

A recording contains the exchanges on one route of one run. Record the
source with `options.recording.messages` set to `full`, the default.

To use only recorded replies in a new run spec, set the route target to
`{"recording": {"run": "20261023T220658-k3v9q2m7-baseline"}}`, using the source run's
full id from `awere list runs`. Recording and cache selectors in a spec use full
ids so that adding or removing runs with the same name cannot change the source.
If the source uses a different route key, give it as `"route"` inside
`"recording"`. Keep the destination authority and `duration_source`. Remove
`timeout`, `limits`, `side_effects`, `pin` and any route-level `recording`
or `cache` selector.

Every instance using the route consumes the same list in source execution order.
Requests that were in flight together in the source run may arrive in any order.
Requests that followed one another keep their order. AWERE matches the scheme, host, port, method, path, query, forwarded headers and body.
A different source route key still requires matching request content. A
request without an eligible reply stops the run immediately with `recording_miss`.
If a call leaves a source execution partly served, every later request to the list
misses. An unused tail at the end of the run is allowed. To omit a changing JSON field from matching, for example,
set `"match_ignore": {"fields": ["/id"]}`.

For a service whose replies are independent of time and previous requests, add
`"cache": {"run": "20261023T220658-k3v9q2m7-baseline"}` to a real route. AWERE matches by content and
goes live when it has no matching reply left. With a recording or a cache,
parallel requests can arrive in a different order each time. Use distinct
request content when the requests need different replies.

## Reuse a source run

Rerun and derive use real routes live by default. Select `--source ROUTE=recorded`
or `--source ROUTE=cached` for each real route whose replies you want to reuse.
Rerun takes committed exchanges from the source run's effective history.
Derive takes the checkpoint attempt's committed exchanges after the cut.
Restore keeps each list and position unless you change that route’s mode.
Switching to live drops the list. Switching to recorded or cached takes
a new list from the checkpoint attempt after the cut. Selecting a new
list needs the source journal, which a checkpoint file alone cannot supply.

The new run stores its own list and reports how many calls reused replies or
went live. Recordings move with the run. Use `awere export run RUN -o FILE`
in the source experiment and `awere import FILE` in the destination.
See [Export and import](../reproducibility/export-and-import.md).
Use a protected destination for a protected source, and supply `--key ENV` to
open a sealed source.

## Time

Recorded replies come from the time of the source run. Use a simulated service
if results depend on how its state changes with logical time.

## External effects

Restore and derive check live requests after the checkpoint on routes marked
`side_effects: true`, including when the new continuation will use recorded
replies. AWERE also checks for package requests that may repeat at startup.
Review the listed effects before passing `--acknowledge-effects`.

[Network reference](../../reference/network-limits.md#recording-selection-and-matching)

# Set logical durations for network exchanges

Every route a component uses except `deny` declares how AWERE accounts for
logical time in `duration_source`. A declared duration can be a constant, a
value returned by the serving network package, or the result of a latency
model. A measured duration uses upstream wall time and varies with the
machine and service, so it prevents repeatable re-execution. A component with
measured duration requires measured routes. On a declared route, an exchange
without a delivered reply costs no logical time. HTTP 408, 429, 502, 503 and
504 also cost zero.

See [exchange durations](../../reference/network-limits.md#exchange-durations)
for the options and latency model example.

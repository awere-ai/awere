# Unmet hypotheses and their fixes

Identify which condition prevents a reproducibility claim and change
the next run to address it.

## The hypotheses report

Read the unmet conditions for each layer. The verifier computes some
from records and checks others against author declarations. See
[layer requirements and statuses](../../reference/guarantees-and-status.md#layer-requirements).
This report comes from the [fresh run export vector](../../spec/vectors/exports/run-export-turn-based-fresh.awere-run).

<details class="awere-output" markdown="1">
<summary>awere-verify · recorded hypotheses report</summary>

```text
--8<-- "docs/_snippets/out/hypotheses.txt"
```

</details>

[Full recorded example output](https://github.com/awere-ai/awere/blob/main/docs/_snippets/out/hypotheses.txt)

The example ran at `debug`, which is a side door (S7 7.9), so it may claim replay but not
re-execution or continuation. `--json` adds the details in `hypotheses` (each `{id, basis, status, evidence}`) and `layers` (each
`{claimable, missing}`).

## Fix an unmet hypothesis

| Hypothesis | What to change for a subsequent run |
| --- | --- |
| `logical_time` | Use a logical clock with declared timing, including route durations. |
| `deterministic_components` | Use components that declare determinism and exercise that claim in conformance. |
| `recorded_inputs` | Use recorded replies or cache hits for every settlement. A live cache miss fails the condition even in a superseded attempt, whether or not it settles. |
| `ordered_replies` | Distinguish equal requests that need different replies, or send them in sequence. |
| `no_side_doors` | Use L2 matching the lock with passing probes, bind installed data by name or digest, withhold plaintext grants and keep the code unchanged. |
| `complete_snapshots` | Use restorable components and capture the state needed to continue. |
| `route_limits_not_reached` | Check route quotas and run with limits appropriate to the expected traffic. |
| `lock_as_planned` | Export the associated planning and trajectory records intact. |

Specification — [S7 §§7.8–7.9](../../spec/S7-persistence.md)

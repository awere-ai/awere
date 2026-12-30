# S6A. Annex: the run spec document

This annex defines `awere.run-spec` version 1. Its [built-in schema](schema/awere/schemas/run-spec-1.0.json) describes the shape. [S6](S6-declarations-and-locks.md) defines planning after reading.

## A.1 Reading rules

| Rule | Text |
|---|---|
| Document | One JSON object in the [S1 value model](S1-data-model.md). Use integer literals for integer fields. |
| `format`, `version` | `"awere.run-spec"` and `1`. Other versions are refused as `version_unsupported` ([S0 0.4](S0-versioning.md#04-reader-policy)). |
| Unknown members | Refused at the member’s JSON pointer in every closed object. Map keys and free values follow their field’s rules. |
| Missing members | A required member that is absent is refused at its pointer. Optional members take the default of the tables below. |
| First error | Check the format header first. In a closed object, check unknown members in sorted name order, then missing required members in sorted order. The order of subsequent independent value errors is unspecified. The reader stops at the first error. |
| Refusal | Use a dedicated code or fix where specified. The fallback is a validity refusal `document_invalid` with stopped `reading the run spec at POINTER`, why the reason, and fix `correct the member named by the pointer`. For an unknown member, append `. Accepted members: ` and the accepted names in sorted order, separated by a comma and a space (or `none` for an empty list). Invalid JSON uses the empty pointer. |
| `null` | No member of the run spec is `null`, except the values of `watchdog`, where `null` means unbounded, and the free values. A member that is `null` elsewhere is refused. |
| Lists | Preserve order unless a field says to sort. The reader sorts `checkpoints` by exact seconds, and `managers` and each instance or group’s `network` lexically. It refuses repeats in those lists and in `connections` and `senders`. |

## A.2 Value types

| Type | Form | Rule |
|---|---|---|
| Name | text | `[A-Za-z][A-Za-z0-9_-]*`, ASCII. No dot, so `instance.port` splits at its only dot. |
| Instance name | Name | Also not `awere` (the reserved sender) or `instance` (the dynamic-instance side of a group's connections). An instance named `<group>` or `<group>-N` for a group of the run is refused at planning (`dynamic_instance_name_taken`). |
| Digest | text | `sha256:` and 64 lowercase hexadecimal digits. |
| Duration | text | `n` or `n/d` in decimal digits, `d` greater than 0, reduced on reading; no sign, point, exponent or space; never a JSON number. Seconds of logical time ([S4 4.2](S4-time-and-scheduling.md#42-time-representation)). Positive where a table says "> 0". |
| Endpoint | text | `instance.port`, both Names. In a dynamic group exactly one end has the instance `instance`. |
| Credential id | text | `[a-z][a-z0-9-]*`. |
| Seconds | integer or `null` | A whole number of seconds, at least 1, or `null` for unbounded. |
| Value | any | A portable value (S1). `config` and injection `value` are checked at planning against the component's configuration schema and the port's schema. |

## A.3 Objects

Members are required unless marked optional or given a default. See [A.4](#a4-refusals-after-reading) for the reader/planner boundary.

### Run spec (root)

| Member | Type | Default | Meaning |
|---|---|---|---|
| `format`, `version` | Text and integer | Required | `"awere.run-spec"` and `1`. Other versions are refused as `version_unsupported` ([S0 0.4](S0-versioning.md#04-reader-policy)). |
| `components` | map component key to version or Component reference | required (may be empty) | Component selections by installed name or component label |
| `instances` | map Instance name to Instance | required (may be empty) | The instances of the run |
| `credential_identities` | map Credential id to Credential identity | `{}` | Identities by id (see [Credential identity](#credential-identity)) |
| `connections` | list of Connection | `[]` | Instance connections ([S3 3.3](S3-ports-and-compatibility.md#33-connections)); no repeats |
| `dynamic_instances` | list of Dynamic group | `[]` | Dynamic groups ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)); distinct `id`s |
| `options` | Options | required | Run settings; `isolation` is required, so the member is too |
| `network` | Network | none | The routes and packages of the run's network ([S9 9.6.2](S9-containment.md#962-routes), 9.6.9; see Network). Planning checks them against S9 |
| `engineering` | Engineering | `{}` | Settings outside the lock ([S6 6.5](S6-declarations-and-locks.md#65-engineering-settings-outside-the-lock)) |
| `metadata` | Metadata | `{}` | Descriptive metadata ([S0 0.6](S0-versioning.md#06-declared-data-fields-descriptive-metadata-and-annotations)) |
| `annotations` | map to value | `{}` | Tool annotations ([S0 0.6](S0-versioning.md#06-declared-data-fields-descriptive-metadata-and-annotations)) |

The reader checks that every instance and dynamic group's `component` names a key of `components`. Each connection end names an instance of `instances`, except for a group connection's `instance` end.

### Component reference

A key containing a dot MUST be an installed component name (S2 2.3.1), and its value MUST be the exact release version as text, for example `"meeting.room": "0.1.0"`. A key without a dot MUST be a Name chosen by the author. Its value MUST be one of the objects below. Use a component label for a path or digest outside the index, or to select another version of an installed component in the same run.

| Member | Type | Meaning |
|---|---|---|
| `path` | Nonempty text without U+0000 | A package or a development directory, relative to the run spec's directory ([S6 6.2](S6-declarations-and-locks.md#62-resolution) item 6); both forms have the same package digest |
| `digest` | Digest | The package digest of a package in the experiment's component pool |
| `component` | installed component name (S2 2.3.1) | A component in the experiment index |
| `version` | release version (S2 2.3.1), optional | Selects a specific version of `component` |

The object forms are `{path}`, `{digest}` and `{component, version?}`. A component label's version can be omitted locally and must be exact when given. See [S6 6.2](S6-declarations-and-locks.md#62-resolution) item 6 for lookup and publication.

### Instance

| Member | Type | Default | Meaning |
|---|---|---|---|
| `component` | Component key | required | A key of `components` |
| `config` | Value | `{}` | The component's causal configuration, conforming to its schema |
| `launch` | Launch | `{"launcher": "local"}` | The launch spec |
| `isolation` | Isolation | `options.isolation` | The instance's isolation level; it overrides the run-wide one for this instance ([S9 9.4](S9-containment.md#94-isolation-levels-and-backends)) |
| `network` | list of text | none | Distinct route keys granted to the instance, sorted lexically by the reader. Each is a declared host or a binding value ([S9 9.6.2](S9-containment.md#962-routes)) |
| `network_bindings` | map Name to text | `{}` | Binds manifest names to non-wildcard route keys also listed in `network`; delivered as `AWERE_NETWORK_BINDINGS` ([S5 5.2.1](S5-host-protocol.md#521-launch) item 6), not duplicated in component configuration |
| `input_acceptance` | Input acceptance | `{"kind": "continuous"}` | Causal |
| `run_ending` | boolean | `false` | The instance may end the run |
| `retry` | `none` or `single_step` | resolved from the manifest | May only lower; above the manifest's value is `retry_above_manifest` |
| `watchdog` | Watchdog | `{}` | The instance's own limits per call type. A member left out takes the run-wide `options.watchdog`, and where that leaves it out too, the defaults (see Watchdog) |
| `credentials` | map Name to Credential id | `{}` | Need name to credential id ([S9 9.8](S9-containment.md#98-credentials)) |
| `allow_insecure_credentials` | boolean | `false` | Plaintext delivery to the instance ([S5 5.9](S5-host-protocol.md#59-credentials)) |
| `duration_source` | Duration source | manifest | MUST equal the manifest's kind, else `duration_source_mismatch` |
| `data_bindings` | map data entry name to Data source | `{}` | Binds only declared bound data entries |

### Launch

| Member | Type | Default | Meaning |
|---|---|---|---|
| `launcher` | Name | required | The launcher kind (`local`). Planning refuses the internal conformance launcher `peer` (`launcher_internal`) |
| `resources` | object `{cpu, gpu, memory_mib}` | `{}` | `cpu` integer at least 1 (1), `gpu` integer at least 0 (0), `memory_mib` integer at least 1 (none) |
| `environment` | map text to text | `{}` | Environment variables visible to the component (causal, [S6 6.4](S6-declarations-and-locks.md#64-causal-settings)) |
| `placement` | text, nonempty | none | Placement |

Planning adds the package digest and copies the manifest's command into `host` ([S6B Launch](S6B-lock-format.md#launch)).

### Authored data source

| Member | Type | Meaning |
|---|---|---|
| `digest` | Digest, optional | A directory of the experiment's data pool, installed with `awere install --data DIR` and verified against its digest before each attempt |
| `path` | text, optional | A host directory used in place; with `digest`, verified at every attempt |
| `name` | text matching `[a-z][a-z0-9-]*` | A data name in the experiment index |

The allowed forms are `{digest}`, `{path}`, `{path, digest}` and `{name}`. The place is declared once, by the manifest's data entry, and is absent from the source. Every `path` source is tagged "mutable data mount" at debug and L2 and lies outside the identity of re-execution, even with a digest ([S9 9.4.9](S9-containment.md#949-component-environments-at-l2)). See [S6 6.2](S6-declarations-and-locks.md#62-resolution) for binding resolution.

### Input acceptance, duration source

| Object | `kind` | Other members |
|---|---|---|
| Input acceptance | `continuous` | none |
| | `sampled` | `period`: Duration > 0, required |
| Duration source | `declared` | none |
| | `measured` | `concurrency_limit`: integer at least 1, optional |

A member that does not belong to the `kind` is refused (`period` with `continuous`, `concurrency_limit` with `declared`).

### Watchdog

A closed object of optional Seconds values. Planning overlays
`options.watchdog` on these defaults, then the instance's `watchdog` on the
run-wide values. A dynamic group uses the run-wide values over the defaults.
An explicit `null` overrides lower layers and means unbounded.

| Member | Default (seconds) |
|---|---|
| `launch` | 600 |
| `queue` | `null` |
| `initialize` | 600 |
| `restore` | 1800 |
| `advance` | 3600 |
| `capture` | 1800 |
| `close` | 300 |
| `transfer_progress` | 300 |

### Connection

| Member | Type | Meaning |
|---|---|---|
| `from`, `to` | Endpoint | Output port to input port |

### Dynamic group

| Member | Type | Default | Meaning |
|---|---|---|---|
| `id` | Name | required | Distinct among groups. Planning refuses an id equal to a static instance name |
| `component` | Component key | required | A key of `components` |
| `connections` | list of Connection | required | Exactly one end of each is `instance`; no repeats |
| `max_instances` | integer | required | At least 1 (`max_instances_invalid` at planning; the reader accepts any integer) |
| `managers` | list of Name | required | Distinct; sorted by the reader; each MUST be an instance (`dynamic_instance_manager_unknown`) and there MUST be exactly one (`dynamic_instance_managers_invalid`) |
| `launch` | Launch | `{"launcher": "local"}` | How dynamic instances launch |
| `isolation` | Isolation | `options.isolation` | The level of every dynamic instance of the group; the same rule as an instance's |
| `network` | list of text | none | As an instance's |
| `credentials` | map Name to Credential id | `{}` | Granted needs of every dynamic instance |
| `allow_insecure_credentials` | boolean | `false` | |

`network_bindings` is a map Name to route key, default `{}`, with the same rules as an instance’s. `data_bindings` is a map data entry name to Data source, default `{}`; every dynamic instance takes the group’s map.

### Credential identity

| Member | Type | Meaning |
|---|---|---|
| `use` | one of `data_decryption`, `database`, `insecure_plaintext`, `mediated`, `oauth2`, `request_signature`, `ssh`, `substitution`, `substitution_key` | Planning supports `insecure_plaintext`, `mediated`, `substitution` and `substitution_key`. See [S9 9.8](S9-containment.md#98-credentials) for refusals. |
| `scope` | nonempty text or nonempty object | What the credential grants access to; required but for `substitution` and `substitution_key`. A `mediated` scope is a host and path prefix ([S9 9.8](S9-containment.md#98-credentials)) |
| `account` | text, nonempty, optional | |
| `placeholder` | text, nonempty | Required with `mediated` and refused with any other use: what a client holds in place of the credential ([S9 9.8](S9-containment.md#98-credentials)) |

The `substitution` and `substitution_key` identities apply to route
substitutions only. Instance and group grants cannot use them.

### Network

| Member | Type | Meaning |
|---|---|---|
| `packages` | map Name to `{package, network?, names?}` | Selected network packages: `package` a Digest, `network` the routes the package lists, `names` the names it claims ([S9 9.6.9](S9-containment.md#969-network-packages)) |
| `routes` | map text to Route | Keys are host names, `*` and private addresses ([S9 9.6.2](S9-containment.md#962-routes) item 1) |

| Route member | Type | Rule |
|---|---|---|
| `target` | `real`, `deny`, `{"package": KEY}` or `{"recording": {"run": RUN, "route"?: KEY}}` | Required. RUN is the full id of a local or imported run. KEY defaults to the current route key |
| `duration_source` | `{"kind": "declared"}` with exactly one of `"duration": Duration`, `"from": "package"` (a route to a package only) or `"model": {"package": KEY, "parameters"?: {NAME: value}}` (a selected latency model and overrides of its declared parameters; [S4 4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path), [S9 9.6.9](S9-containment.md#969-network-packages) item 12); or `{"kind": "measured"}` | Required on every target but `deny`, except on a route that only packages list |
| `cache` | `{"run": RUN}` | Optional on a real route. RUN is the full source run id. Use replies from the same route by content. The route still requires all real route members. A miss goes live |
| `timeout`, `limits` | Duration; `{requests, bytes}`, each an integer or `"none"` | Required on `real` and package targets. Refused on a recording target |
| `side_effects` | boolean | Required on `real`. Refused on a recording target |
| `max_body` | integer from 1 to 67108864 | Largest body in bytes. Default 67108864 (64 MiB). The run spec and lock readers refuse larger values with `route_max_body_invalid` at `/network/routes/<key>/max_body` (escape the route key as a JSON pointer token). |
| `substitutions` | list of `{value, placeholder, request?}` or `{field, derived}` | A rule selects by value or by field: by value with a fixed `placeholder` and no `derived`, by field with no `request` ([S9 9.8](S9-containment.md#98-credentials)). `field` is a JSON pointer (RFC 6901) into the JSON body: it begins with `/`, and every `~` in it, read left to right, followed by `0` or `1`; `*` is a token like any other. Any other `field` is refused when the run spec or the lock is read (`document_invalid` at its pointer) |
| `match_ignore` | `{headers?, fields?}`, each a list of text | Each `fields` entry is a JSON pointer into the body (RFC 6901). It begins with `/` and each `~` is followed by `0` or `1`. The run spec and lock readers refuse malformed pointers with `document_invalid` at the item. See [S7 7.12.3](S7-persistence.md#7123-matching-replies) for matching. |
| `scheme`, `port`, `base`, `credentials`, `methods`, `paths`, `query`, `request_headers`, `response_headers`, `private`, `data_policy` | as the schema | [S9 9.6.2](S9-containment.md#962-routes), 9.6.4, 9.8 |

The reader checks the members of a route, the rules of this table and the form of `target`; the planning checks of [S9 9.6.2](S9-containment.md#962-routes) and 9.8 check what the other members say.
Each `match_ignore.fields` pointer starts with `/` and uses RFC 6901 escapes.
The run spec and lock readers refuse malformed pointers with `document_invalid`
at the item's pointer.
Both `target.recording.run` and `cache.run` use full run ids ([S7 7.3.2](S7-persistence.md#732-run)) so adding or removing runs cannot change which recording a saved spec refers to.
The reader refuses a name or malformed id at the `run` member's pointer and directs the author to `awere list runs`.
Planning refuses an id that the experiment has in neither `runs/` nor `sources/`.

`pin` is optional, `{address: text, port: integer 1..65535}`, both
members required. The address is canonical loopback text in `127.0.0.0/8` or `::1`.
It changes only the broker destination; the route’s scheme and port remain the
client authority. Planning applies [S9 9.6.2](S9-containment.md#962-routes)’s pin restrictions.

### Options

| Member | Type | Default | Causal | Meaning |
|---|---|---|---|---|
| `timebase` | integer at least 1 | computed ([S6 6.2](S6-declarations-and-locks.md#62-resolution) item 3) | yes | R, ticks per second |
| `clock` | Clock | logical | yes | |
| `failure_preset` | `hold`, `strict` or `unattended` | `hold`; `unattended` in a real-time run with a real component | no | S10 |
| `end` | End | `{}` | yes | [S4 4.12](S4-time-and-scheduling.md#412-end-of-a-run) |
| `seed` | integer 0 to 2^64-1 | drawn at planning below 2^63 | yes | The run-wide seed recorded in the lock |
| `same_instant_order` | Order | seeded shuffle | yes | |
| `checkpoints` | list of Duration | `[]` | no | Strictly increasing by exact seconds after reading; not after the logical end (`checkpoint_after_end`). Schedule one capture per resulting tick |
| `injections` | list of Injection | `[]` | yes | Order kept; planning sorts by tick, instance, port |
| `watchdog` | Watchdog | `{}` | no | Run-wide limits over the defaults, for every instance and dynamic instance; an instance's own `watchdog` overrides them |
| `recording` | `{messages}` | `{"messages": "full"}` | no | `messages` is `full` or `digest` |
| `durability` | `consistent_prefix` or `strict` | `consistent_prefix` | no | [S7 7.7](S7-persistence.md#77-durability) |
| `snapshot_directory_bytes` | integer at least 1 | 17179869184 (16 GiB) | no | The most that one capture of one instance's snapshot directories keeps, in bytes of regular files by apparent size; past it the capture fails with `directory_capture_refused` ([S5 5.7.4](S5-host-protocol.md#574-snapshot) item 6). Locked, so that a restore or a derive keeps the limit of the run |
| `isolation` | Isolation | required, no default | no (the lock records it per instance) | The level of every instance and group that does not set its own: `debug`, `L1`, `L2`, `L3` or `L4` ([S9 9.4](S9-containment.md#94-isolation-levels-and-backends)). The reader accepts all five; planning builds `debug` and `L2`, and refuses the others with `isolation_unavailable` (engineering), never with a downgrade |

| Object | `kind` | Other members |
|---|---|---|
| Clock | `logical` | none |
| | `real_time` | `pacing`: Duration > 0, optional (default: the smallest positive lookahead or sampling period, else 1/10 of a second) |

| End member | Type | Meaning |
|---|---|---|
| `logical_end` | Duration | Logical end time |
| `max_messages` | object `{total, per_instance}` | Integers at least 1, each optional |
| `max_microsteps_per_instant` | integer at least 1 | |

| Order member | Type | Meaning |
|---|---|---|
| `default` | Order variant | `{"kind": "seeded_shuffle"}` |
| `receivers` | map Name to Order variant | Per-receiver overrides; each key MUST be an instance (`same_instant_order_instance_unknown`) |

| Order variant `kind` | Other members |
|---|---|
| `seeded_shuffle` | none |
| `priority` | `senders`: list of Name, distinct, order kept, required; each MUST be an instance of the run |

| Injection member | Type | Meaning |
|---|---|---|
| `at` | Duration | Before the logical end, compared after rounding both to the tick grid (`injection_after_end`, [S6 6.6](S6-declarations-and-locks.md#66-planning-checks)) |
| `instance`, `port` | Name | An input port of the instance (`injection_invalid`) |
| `value` | Value | Checked against the port's schema |

See [S10 10.8.1](S10-run-control.md#1081-document-form) for injections made by a derive change set.

### Engineering

| Member | Type | Default | Meaning |
|---|---|---|---|
| `eager_advance` | object `{policy, delta_min}` | `{"policy": "never"}` | `policy` is `never`, `threshold` or `adaptive`; `delta_min` (Duration) belongs to `threshold` and is required there. The reader accepts `adaptive` and planning refuses it (`eager_advance_adaptive`). `policy` selects the variant. |
| `workers` | integer at least 1 | the framework chooses | |

### Metadata and annotations

`metadata` has the optional text members `description`, `license`, `citation`, `source` and the optional text lists `authors`, `keywords`, `categories` (nonempty texts). Apply [S0 §0.6](S0-versioning.md#06-declared-data-fields-descriptive-metadata-and-annotations) to annotation keys, size and value preservation.

## A.4 Refusals after reading

Reading checks the format, including `route_max_body_invalid` under [Network](#network).
[Planning](S6-declarations-and-locks.md#66-planning-checks) checks the resolved
run against its components, schemas, graph, containment and invocation.

## A.5 What the schema does not say

The [schema language](schema/README.md) describes the structure. A conforming
reader also applies the member and cross-member rules in A.1–A.3.

## A.6 Examples

The minimal run spec is the input of `minimal-two-instances` in the
[resolution vectors](vectors/lock-1-resolution.json). See [S6B B.5](S6B-lock-format.md#b5-examples)
for the planned lock and digest. The full example shows exact times, group
defaults and watchdog inheritance. The [run spec vectors](vectors/run-spec-1.json)
also cover refusal of invalid component references, including a component reference with an
unexpected member.

<!-- fixture: run-spec minimal -->
```json
{
  "format": "awere.run-spec",
  "version": 1,
  "components": {
    "a": {
      "path": "pkg/a"
    },
    "b": {
      "path": "pkg/b"
    }
  },
  "instances": {
    "x": {
      "component": "a",
      "config": {
        "name": "first"
      }
    },
    "y": {
      "component": "b",
      "config": {
        "name": "x"
      }
    }
  },
  "connections": [
    {
      "from": "x.out",
      "to": "y.in"
    }
  ],
  "options": {
    "end": {
      "logical_end": "10"
    },
    "isolation": "debug"
  }
}
```

<!-- fixture: run-spec full -->
```json
{
  "format": "awere.run-spec",
  "version": 1,
  "components": {
    "w": {
      "path": "pkg/w"
    },
    "m": {
      "path": "pkg/m"
    }
  },
  "instances": {
    "w": {
      "component": "w",
      "config": {
        "name": "world",
        "scale": 2
      },
      "launch": {
        "launcher": "local",
        "resources": {
          "cpu": 2,
          "memory_mib": 512
        },
        "environment": {
          "MODE": "demo"
        }
      },
      "input_acceptance": {
        "kind": "sampled",
        "period": "1/4"
      },
      "run_ending": true,
      "retry": "none",
      "watchdog": {
        "advance": 7200,
        "queue": 30
      }
    }
  },
  "connections": [],
  "dynamic_instances": [
    {
      "id": "crowd",
      "component": "m",
      "connections": [
        {
          "from": "instance.out",
          "to": "w.in"
        }
      ],
      "max_instances": 3,
      "managers": [
        "w"
      ],
      "launch": {
        "launcher": "local",
        "resources": {
          "cpu": 1
        }
      }
    }
  ],
  "options": {
    "isolation": "debug",
    "timebase": 1000,
    "clock": {
      "kind": "real_time",
      "pacing": "1/10"
    },
    "failure_preset": "unattended",
    "end": {
      "logical_end": "10",
      "max_messages": {
        "total": 1000,
        "per_instance": 500
      },
      "max_microsteps_per_instant": 64
    },
    "same_instant_order": {
      "default": {
        "kind": "priority",
        "senders": [
          "w"
        ]
      },
      "receivers": {
        "w": {
          "kind": "seeded_shuffle"
        }
      }
    },
    "checkpoints": [
      "5/2",
      "1"
    ],
    "injections": [
      {
        "at": "3",
        "instance": "w",
        "port": "in",
        "value": {
          "text": "hello"
        }
      }
    ],
    "watchdog": {
      "close": 60,
      "queue": null
    },
    "recording": {
      "messages": "digest"
    },
    "durability": "strict",
    "seed": 7
  },
  "engineering": {
    "eager_advance": {
      "policy": "threshold",
      "delta_min": "1/100"
    },
    "workers": 4
  },
  "credential_identities": {
    "api-key": {
      "use": "insecure_plaintext",
      "scope": "api.example.org",
      "account": "lab"
    }
  },
  "metadata": {
    "description": "A small demonstration run.",
    "authors": [
      "A. Researcher"
    ]
  },
  "annotations": {
    "example.org/ticket": "EX-1"
  }
}
```

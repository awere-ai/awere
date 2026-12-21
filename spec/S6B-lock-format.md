# S6B. Annex: the lock document

This annex defines `awere.lock` version 1, its canonical encoding and its digest. The schema is [lock-1.0.json](schema/awere/schemas/lock-1.0.json).

## B.1 Identity

| Item | Rule |
|---|---|
| Encoding | The lock is the `awere-json-1` canonical encoding ([S1 1.4](S1-data-model.md#14-canonical-encoding-awere-json-1)) of the document: UTF-8, no whitespace, map members sorted by key, no trailing newline. |
| Digest | `sha256:` and the lowercase hexadecimal SHA-256 of exactly those bytes. The input is the whole document, `format` and `version` included, and `metadata` and `annotations` when present. A reader snapshots the values and hashes the complete canonical document read, including explicit empty maps. A writer hashes the complete canonical document it writes. The digest is not a member. |
| Media type | `application/vnd.awere.lock+json` (the object that stores a lock in a working store, run export and checkpoint file). |
| Strict reading | `format` is `awere.lock` and `version` is the integer 1. Unsupported versions are refused with `version_unsupported`. Unknown and missing required members are invalid (S6A A.1). |

**Writing rule.** The writer records the scheduling members for every instance and group, including port kinds and group timing. Network and data bindings are present, as empty maps when unused. The writer emits `deterministic` only when true.

## B.2 Members

Every member below is required unless marked optional. There are no defaults when reading: planning has made every value explicit ([S6 6.2](S6-declarations-and-locks.md#62-resolution) item 2). "From" names where planning takes the value.

### Run level

| Member | Type | From | Causal |
|---|---|---|---|
| `format`, `version` | `"awere.lock"`, `1` | | |
| `credential_identities` | map Credential id to [Credential identity](S6A-run-spec-format.md#credential-identity) | authored identities, or `{}`. Values and local sources are excluded | no |
| `clock` | `{kind: "logical"}` or `{kind: "real_time", pacing: Locked duration}` | [S6A Options](S6A-run-spec-format.md#options); `pacing` is required with `real_time` | yes |
| `timebase` | integer at least 1 | the run spec, else computed ([S6 6.2](S6-declarations-and-locks.md#62-resolution) item 3) | yes |
| `end` | End | the run spec; `{}` when it sets nothing | yes |
| `checkpoints` | list of Locked duration | `options.checkpoints` | no |
| `injections` | list of `{at: Locked duration, instance, port, value}` | `options.injections`, values with schema defaults applied | yes |
| `same_instant_order` | `{seed, default, receivers}`, all required | the run spec; `seed` from `options.seed` or drawn when unset; `default` `{"kind": "seeded_shuffle"}`; `receivers` `{}` | yes |
| `failure_preset` | `hold`, `strict` or `unattended` | the run spec, else `hold` (`unattended` for a real-time run with a real component) | no |
| `recording` | `{messages: "full" or "digest"}` | `options.recording`, default `full` | no |
| `durability` | `consistent_prefix` or `strict` | `options.durability` | no |
| `snapshot_directory_bytes` | integer at least 1 | `options.snapshot_directory_bytes`, default 17179869184 | no |
| `instances` | map Name to Instance | B.2 below | see below |
| `network` | Network, `{}` when the run has none | the run spec's `network`, resolved: the members of S6A Network; a route without `max_body` has 67108864 bytes (64 MiB). A route's `duration_source` is the run spec's: the latency model's key and parameter overrides are locked as written, and its defaults are fixed by the package's digest in `packages` | yes |
| `connections` | list of `{from, to}` Endpoints | the run spec's | yes |
| `schemas` | map `id@major.minor` to Digest (decimal major and minor, no leading zeros) | every schema a port or configuration of a used component names, built-ins included | yes |
| `dynamic_instances` | list of Dynamic group | B.2 below | see below |
| `protocol` | `{version, features}` | the highest common `major.minor` across the framework and used components, as text such as `1.0`. `features` is the union of needs inferred from the used manifests, currently `measured` and `real_component`, as sorted Names. Each connection separately checks its own manifest’s claims ([S5 5.6](S5-host-protocol.md#56-handshake)) | yes |
| `metadata`, `annotations` | as in the run spec; optional, omitted when empty | | no |

A protocol version is `major.minor`. Each member is a nonnegative ASCII decimal integer written as `0` or starting with a nonzero digit. Check version support separately.

A `Locked duration` is `{"seconds": Duration, "ticks": integer >= 0}`: the author's exact value reduced, and its tick count at the lock's `timebase`, rounded up ([S4 4.2](S4-time-and-scheduling.md#42-time-representation) item 3). The reader refuses a pair whose ticks differ from `ceil(seconds x timebase)`.

`end` is an object with the optional members `logical_end` (Locked duration), `max_messages` (`{total?, per_instance?}`, written only when it has a member; an empty one is refused) and `max_microsteps_per_instant`.

### Instance

| Member | Type | From | Causal |
|---|---|---|---|
| `component` | `{package_digest, manifest}`, both Digests | the resolved package and its manifest document | yes |
| `category` | `causal` or `evaluator` | the manifest | yes |
| `driving` | `advance` or `real` | the manifest | yes |
| `lookahead` | Locked duration | the manifest | yes |
| `config` | Value | the run spec's, with the configuration schema's defaults applied | yes |
| `input_acceptance` | `{kind: "continuous"}` or `{kind: "sampled", period: Locked duration}` | the run spec; always written. A sampled `period` is positive | yes |
| `run_ending` | boolean | the run spec, `false` | yes |
| `retry` | `none` or `single_step` | resolved ([S6 6.3.2](S6-declarations-and-locks.md#632-per-instance)) | no |
| `watchdog` | all eight call types, each Seconds | [S6A Watchdog](S6A-run-spec-format.md#watchdog) | no |
| `launch` | Launch | below | the environment: yes; the rest: no, except for measured components |
| `credentials` | map Name to Credential id | the run spec's | no |
| `allow_insecure_credentials` | boolean | the run spec's | no |
| `duration_source` | `{kind: "declared"}` or `{kind: "measured", concurrency_limit?}` | the manifest; `concurrency_limit` from the run spec | yes |
| `isolation` | `debug`, `L1`, `L2`, `L3` or `L4` | the instance's, else `options.isolation`; always written | no (the requested level; the effective profile is in the attempt record, [S7 7.5.1](S7-persistence.md#751-journal)) |
| `network` | list of text | the run spec's, `[]` | yes |
| `network_bindings` | map Name to text | Always present on every instance and group; the run spec’s, `{}` when empty | yes |
| `data_bindings` | map data entry name (`[a-z][a-z0-9-]*`) to Locked data source | Always present; the run spec’s, `{}` when empty | yes |
| `port_kinds` | map port Name to `request`, `reply`, `dynamic_instance_request` or `dynamic_instance_reply` | Always present; the manifest's ports that are not plain message ports: an output port of role `request` or `reply` has that kind; a port whose schema is `awere.dynamic-instances` ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)) is `dynamic_instance_request` as an output and `dynamic_instance_reply` as an input, whatever its role. Every other port is a message port and is not listed; `{}` when there is none | yes |
| `deterministic` (optional) | `true` | The manifest's `deterministic` ([S2 2.3](S2-component-model.md#23-declarations)), written only when it is true. Absent means the component does not declare it. | no (recovery policy, [S10 10.5](S10-run-control.md#105-retries), 10.6) |

### Launch

| Member | Type | From |
|---|---|---|
| `launcher` | Name | the run spec |
| `package_digest` | Digest | the resolved package |
| `resources` | `{cpu, gpu, memory_mib?}`; `cpu` and `gpu` always written | defaults `cpu` 1, `gpu` 0 |
| `environment` | map text to text | the run spec's |
| `host` | nonempty list of text | the manifest's `host.command`. Validate the bundle-relative program path and fixed arguments under [S2 §2.3 item 4](S2-component-model.md#23-declarations), including the NUL refusal at the element index. Fixed arguments may be empty |
| `placement` (optional) | text | the run spec's |

### Dynamic group

All members are required: `id`, `component` (as an instance's), `connections` (list of `{from, to}`), `max_instances` (integer at least 1), `managers` (list of Name), `launch`, `credentials`, `allow_insecure_credentials`, `watchdog` (all eight call types: the defaults with `options.watchdog`), `isolation` (as an instance's: the group's, else `options.isolation`) and `network` (list of text, as an instance's). Groups require `network_bindings` and `data_bindings` as instances do, and record their component timing and recovery policy:

| Member | Type | From | Causal |
|---|---|---|---|
| `lookahead` | Locked duration | the group component's manifest, at the lock's timebase | yes |
| `duration_source` | `{kind: "declared"}` or `{kind: "measured"}`; no other member | the group component's manifest | yes |
| `port_kinds` | as an instance's | the group component's manifest | yes |
| `deterministic` (optional) | `true` | as an instance's | no |
| `retry` | `none` or `single_step` | Resolved for every group member from its manifest under S10 10.5, with no instance override | no |

A dynamic instance has continuous input acceptance, `run_ending` false and no `concurrency_limit`: the run spec has no such member for a group (S6A), so the lock records none.

### Locked data source

A locked data source is a closed object with a `digest` (a data tree digest), a
`path` (a nonempty host directory path), or both. With both, the path is verified
against that digest at each attempt. The reader refuses an empty object and any
other member.

### Locked network sources

A recording target holds `{recording: {run, route, list, created?}}`.
A real route keeps the members declared in [S6A Network](S6A-run-spec-format.md#network) and may hold a resolved `cache` or `recording`
selector with those same inner fields. The selector holds the source run ID,
source route key, and direct object reference to the copied list. `created` is the
source run's creation time in Unix nanoseconds, or null when unavailable.
An authored cache resolves its source by the same route key. The lock's list
and body references belong to the run ([S7 7.12.3](S7-persistence.md#7123-matching-replies)).
The reader checks `max_body` under [S6A Network](S6A-run-spec-format.md#network).

## B.3 Order

A lock writer uses the canonical key order for every map (B.1) and the following list order for a reproducible digest.

| List | Order |
|---|---|
| `connections` (run and group) | by `from`, then `to`, as text |
| `injections` | by ticks of `at`, then `instance`, then `port`; equal keys keep the run spec's order |
| `checkpoints` | ascending by exact seconds |
| `dynamic_instances` | by `id` |
| `managers`, `protocol.features` | ascending, no repeats |
| instance and group `network` | lexically ascending route keys, no repeats |
| `same_instant_order.default.senders`, `receivers.*.senders` | the author's order (a priority order) |
| `launch.host` | the manifest's order |

## B.4 Rules the reader checks

The [schema](schema/awere/schemas/lock-1.0.json) describes the shape. The
reader also applies B.1–B.2 and these checks.

- Each Locked duration's ticks equal `ceil(seconds × timebase)`.
- Instance names, group ids, port names, receiver names, managers and features
  are Names. No group id equals an instance name.
- Each top-level connection end names an instance of the lock. A group
  connection has one `instance` end. Membership of its other end is not
  checked by the lock reader.
- A `priority` order variant requires `senders`. A `seeded_shuffle` variant
  has none. Each `senders` list, `managers`, `protocol.features` and each
  instance and group `network` list has distinct entries.
- `checkpoints` are strictly increasing by exact seconds. Schedule one capture per resulting tick.

The reader does not check schema coverage or the relation of the lock to
a run spec. The reader sorts each instance and group’s distinct `network` route keys lexically. It does not enforce the other writer ordering rules in B.3.

## B.5 Examples

The minimal lock is the output of `minimal-two-instances` in the
[resolution vectors](vectors/lock-1-resolution.json). Its digest is
`sha256:c5eb1f107f489ed23850a57c37a1a136585a6e682468672f01b76364ae6718f3`.
The [full run spec](S6A-run-spec-format.md#a6-examples) resolves with
`pkg/w`, `pkg/m` and seed 7 to
`sha256:9690a41302640c307034324cf9ec9d0c8251757f2f411d18b32153fe1bd53028`.

<!-- fixture: lock minimal digest=sha256:c5eb1f107f489ed23850a57c37a1a136585a6e682468672f01b76364ae6718f3 -->
```json
{
  "format": "awere.lock",
  "version": 1,
  "credential_identities": {},
  "clock": {
    "kind": "logical"
  },
  "timebase": 1000000000,
  "end": {
    "logical_end": {
      "seconds": "10",
      "ticks": 10000000000
    }
  },
  "checkpoints": [],
  "injections": [],
  "same_instant_order": {
    "seed": 7,
    "default": {
      "kind": "seeded_shuffle"
    },
    "receivers": {}
  },
  "failure_preset": "hold",
  "recording": {
    "messages": "full"
  },
  "durability": "consistent_prefix",
  "snapshot_directory_bytes": 17179869184,
  "instances": {
    "x": {
      "component": {
        "package_digest": "sha256:cb1f7d0792a24bb71e41f4b652858772ca9dae98dfcf7110ac15627c09c96cc1",
        "manifest": "sha256:b94c40e9ce74cd50eab2a80db09bed9e47bfd320c05692621cddda58b7c714f7"
      },
      "category": "causal",
      "driving": "advance",
      "lookahead": {
        "seconds": "0",
        "ticks": 0
      },
      "config": {
        "name": "first",
        "scale": 1
      },
      "input_acceptance": {
        "kind": "continuous"
      },
      "run_ending": false,
      "retry": "single_step",
      "watchdog": {
        "launch": 600,
        "queue": null,
        "initialize": 600,
        "restore": 1800,
        "advance": 3600,
        "capture": 1800,
        "close": 300,
        "transfer_progress": 300
      },
      "launch": {
        "launcher": "local",
        "package_digest": "sha256:cb1f7d0792a24bb71e41f4b652858772ca9dae98dfcf7110ac15627c09c96cc1",
        "resources": {
          "cpu": 1,
          "gpu": 0
        },
        "environment": {},
        "host": [
          "awere-host"
        ]
      },
      "credentials": {},
      "allow_insecure_credentials": false,
      "isolation": "debug",
      "network": [],
      "duration_source": {
        "kind": "declared"
      },
      "network_bindings": {},
      "data_bindings": {},
      "port_kinds": {},
      "deterministic": true
    },
    "y": {
      "component": {
        "package_digest": "sha256:b669c908d30ecb74f6ad9e65c6d9a1bb4cc760dd3b0f712f25d734cafac1dc8b",
        "manifest": "sha256:ee21386330cb3983a041c36d1e1cbb1f9e4feed05f6c8a1cd422c20c7944b4bf"
      },
      "category": "causal",
      "driving": "advance",
      "lookahead": {
        "seconds": "0",
        "ticks": 0
      },
      "config": {
        "name": "x",
        "scale": 1
      },
      "input_acceptance": {
        "kind": "continuous"
      },
      "run_ending": false,
      "retry": "single_step",
      "watchdog": {
        "launch": 600,
        "queue": null,
        "initialize": 600,
        "restore": 1800,
        "advance": 3600,
        "capture": 1800,
        "close": 300,
        "transfer_progress": 300
      },
      "launch": {
        "launcher": "local",
        "package_digest": "sha256:b669c908d30ecb74f6ad9e65c6d9a1bb4cc760dd3b0f712f25d734cafac1dc8b",
        "resources": {
          "cpu": 1,
          "gpu": 0
        },
        "environment": {},
        "host": [
          "awere-host"
        ]
      },
      "credentials": {},
      "allow_insecure_credentials": false,
      "isolation": "debug",
      "network": [],
      "duration_source": {
        "kind": "declared"
      },
      "network_bindings": {},
      "data_bindings": {},
      "port_kinds": {},
      "deterministic": true
    }
  },
  "connections": [
    {
      "from": "x.out",
      "to": "y.in"
    }
  ],
  "schemas": {
    "test.config@1.0": "sha256:c196f19ecade745b3fcaec977b30ca49c3b6cd5849f6cd3a8231e8a10bbc9788",
    "test.msg@1.0": "sha256:78f48a049079d2b7a13c60f13cb79f3a7e410d03d15fe04677ff96d1235871d6"
  },
  "dynamic_instances": [],
  "network": {},
  "protocol": {
    "version": "1.0",
    "features": []
  }
}
```

<!-- fixture: lock full digest=sha256:9690a41302640c307034324cf9ec9d0c8251757f2f411d18b32153fe1bd53028 -->
```json
{
  "format": "awere.lock",
  "version": 1,
  "credential_identities": {
    "api-key": {
      "use": "insecure_plaintext",
      "scope": "api.example.org",
      "account": "lab"
    }
  },
  "clock": {
    "kind": "real_time",
    "pacing": {
      "seconds": "1/10",
      "ticks": 100
    }
  },
  "timebase": 1000,
  "end": {
    "logical_end": {
      "seconds": "10",
      "ticks": 10000
    },
    "max_messages": {
      "total": 1000,
      "per_instance": 500
    },
    "max_microsteps_per_instant": 64
  },
  "checkpoints": [
    {
      "seconds": "1",
      "ticks": 1000
    },
    {
      "seconds": "5/2",
      "ticks": 2500
    }
  ],
  "injections": [
    {
      "at": {
        "seconds": "3",
        "ticks": 3000
      },
      "instance": "w",
      "port": "in",
      "value": {
        "text": "hello"
      }
    }
  ],
  "same_instant_order": {
    "seed": 7,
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
  "failure_preset": "unattended",
  "recording": {
    "messages": "digest"
  },
  "durability": "strict",
  "snapshot_directory_bytes": 17179869184,
  "instances": {
    "w": {
      "component": {
        "package_digest": "sha256:e532fdc12e6a525dfa29af3f949de8dfaba839c980a9aea77c3fa2e4d7fd8afa",
        "manifest": "sha256:487385cb85789f8e51f98e1f79a9f6b29c61c5b6ad3af41980a06d3263d9b1b4"
      },
      "category": "causal",
      "driving": "advance",
      "lookahead": {
        "seconds": "0",
        "ticks": 0
      },
      "config": {
        "name": "world",
        "scale": 2
      },
      "input_acceptance": {
        "kind": "sampled",
        "period": {
          "seconds": "1/4",
          "ticks": 250
        }
      },
      "run_ending": true,
      "retry": "none",
      "watchdog": {
        "launch": 600,
        "queue": 30,
        "initialize": 600,
        "restore": 1800,
        "advance": 7200,
        "capture": 1800,
        "close": 60,
        "transfer_progress": 300
      },
      "launch": {
        "launcher": "local",
        "package_digest": "sha256:e532fdc12e6a525dfa29af3f949de8dfaba839c980a9aea77c3fa2e4d7fd8afa",
        "resources": {
          "cpu": 2,
          "gpu": 0,
          "memory_mib": 512
        },
        "environment": {
          "MODE": "demo"
        },
        "host": [
          "awere-host"
        ]
      },
      "credentials": {},
      "allow_insecure_credentials": false,
      "isolation": "debug",
      "network": [],
      "duration_source": {
        "kind": "declared"
      },
      "network_bindings": {},
      "data_bindings": {},
      "port_kinds": {
        "req": "dynamic_instance_request"
      },
      "deterministic": true
    }
  },
  "connections": [],
  "schemas": {
    "awere.dynamic-instances@1.0": "sha256:e249e07878d7d5c84bb421abc376afd5710bb2ed94b8e1f166de544fa983f01e",
    "test.config@1.0": "sha256:c196f19ecade745b3fcaec977b30ca49c3b6cd5849f6cd3a8231e8a10bbc9788",
    "test.msg@1.0": "sha256:78f48a049079d2b7a13c60f13cb79f3a7e410d03d15fe04677ff96d1235871d6"
  },
  "dynamic_instances": [
    {
      "network_bindings": {},
      "data_bindings": {},
      "id": "crowd",
      "component": {
        "package_digest": "sha256:3a27ad44c100b814959ffe0e6f88af3bfadf4f3fac6448cb90b2eb2a5e9d7c01",
        "manifest": "sha256:b505d1c22915cda7c20fbcfe32f10d15af7109474eb328145d4d3cd74c5c1add"
      },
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
        "package_digest": "sha256:3a27ad44c100b814959ffe0e6f88af3bfadf4f3fac6448cb90b2eb2a5e9d7c01",
        "resources": {
          "cpu": 1,
          "gpu": 0
        },
        "environment": {},
        "host": [
          "awere-host"
        ]
      },
      "credentials": {},
      "allow_insecure_credentials": false,
      "isolation": "debug",
      "network": [],
      "watchdog": {
        "launch": 600,
        "queue": null,
        "initialize": 600,
        "restore": 1800,
        "advance": 3600,
        "capture": 1800,
        "close": 60,
        "transfer_progress": 300
      },
      "lookahead": {
        "seconds": "0",
        "ticks": 0
      },
      "duration_source": {
        "kind": "declared"
      },
      "port_kinds": {},
      "deterministic": true,
      "retry": "single_step"
    }
  ],
  "network": {},
  "protocol": {
    "version": "1.0",
    "features": []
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

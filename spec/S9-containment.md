# S9. Containment

Record formats and versions are in the [format table](formats.md).

This chapter defines the containment guarantees, the sandbox and network interfaces,
and the evidence an attempt records. The chapter links to the scheduling, lock and
journal rules where they apply.

**Contents**

- [9.1 Terminology](#91-terminology)
- [9.2 Scope of guarantees and threat model](#92-scope-of-guarantees-and-threat-model)

    - [9.2.1 What AWERE guarantees](#921-what-awere-guarantees)
    - [9.2.2 Primary adversary: the evaluated Agent](#922-primary-adversary-the-evaluated-agent)
    - [9.2.3 Secondary: infrastructure](#923-secondary-infrastructure)
    - [9.2.4 Trusted parties and their limits](#924-trusted-parties-and-their-limits)
    - [9.2.5 Out of scope](#925-out-of-scope)
    - [9.2.6 Trusted base and assumptions](#926-trusted-base-and-assumptions)

- [9.3 Principles](#93-principles)

    - [9.3.1 Complete mediation](#931-complete-mediation)
    - [9.3.2 No side doors](#932-no-side-doors)
    - [9.3.3 Structural versus semantic guarantees](#933-structural-versus-semantic-guarantees)
    - [9.3.4 Declare, enforce, tag](#934-declare-enforce-tag)
    - [9.3.5 Deny by default, never silently downgrade](#935-deny-by-default-never-silently-downgrade)

- [9.4 Isolation levels and backends](#94-isolation-levels-and-backends)

    - [9.4.1 Sandbox everywhere; debug mode](#941-sandbox-everywhere-debug-mode)
    - [9.4.2 Levels](#942-levels)
    - [9.4.3 Level independence and the component environment](#943-level-independence-and-the-component-environment)
    - [9.4.4 Backends](#944-backends)
    - [9.4.5 Platform scope](#945-platform-scope)
    - [9.4.6 Downgrade](#946-downgrade)
    - [9.4.7 Containment targets](#947-containment-targets)
    - [9.4.8 World, scorer and evidence integrity](#948-world-scorer-and-evidence-integrity)
    - [9.4.9 Component environments at L2](#949-component-environments-at-l2)

- [9.5 Effects, grants and declarations](#95-effects-grants-and-declarations)

    - [9.5.1 Effect classes](#951-effect-classes)
    - [9.5.2 Who declares what](#952-who-declares-what)

- [9.6 Network](#96-network)

    - [9.6.1 The network](#961-the-network)
    - [9.6.2 Routes](#962-routes)
    - [9.6.3 The mediator](#963-the-mediator)
    - [9.6.4 Proxy and base routes](#964-proxy-and-base-routes)
    - [9.6.5 Who uses the network](#965-who-uses-the-network)
    - [9.6.6 Who made a request](#966-who-made-a-request)
    - [9.6.7 Components talk in messages](#967-components-talk-in-messages)
    - [9.6.8 What the mediator does with a request](#968-what-the-mediator-does-with-a-request)
    - [9.6.9 Network packages](#969-network-packages)

- [9.7 Egress policy](#97-egress-policy)

    - [9.7.3 Presets](#973-presets)
    - [9.7.4 Provider-side tools](#974-provider-side-tools)
    - [9.7.5 DNS](#975-dns)
    - [9.7.6 TLS](#976-tls)

- [9.8 Credentials](#98-credentials)
- [9.9 Data protection](#99-data-protection)
- [9.10 Recording of network calls](#910-recording-of-network-calls)

    - [9.10.1 Visibility](#9101-visibility)
    - [9.10.2 Rules](#9102-rules)
    - [9.10.3 The record run.network](#9103-the-record-runnetwork)
    - [9.10.4 Durability of live requests](#9104-durability-of-live-requests)
    - [9.10.5 Replay and checkpoints](#9105-replay-and-checkpoints)
    - [9.10.6 Failures at the network boundary](#9106-failures-at-the-network-boundary)
    - [9.10.7 Settled, resolved and uncertain](#9107-settled-resolved-and-uncertain)

- [9.11 Limits and the controlled traffic estimate](#911-limits-and-the-leakage-bound)
- [9.12 Inter-component channels and collusion](#912-inter-component-channels-and-collusion)
- [9.13 Control components](#913-control-components)
- [9.14 Derived runs, reruns and source modes](#914-derived-runs-reruns-and-source-modes)
- [9.15 Agent detectability](#915-agent-detectability)
- [9.16 Probes, effective containment and tags](#916-probes-effective-containment-and-tags)

    - [9.16.1 Probes](#9161-probes)
    - [9.16.2 Effective-containment record](#9162-effective-containment-record)
    - [9.16.3 Run tags](#9163-run-tags)

- [9.18 Interfaces with other chapters](#918-interfaces-with-other-chapters)
- [9.20 Test vectors](#920-test-vectors)

## 9.1 Terminology

Terms defined in [S7 §7.1](S7-persistence.md#71-terminology) (journal, causal record, evidence record, framework-observed,
component-reported, source mode, tag, derived run, attempt, lock) keep their meaning.

| Term | Definition |
|---|---|
| **Effect** | Anything a component does that reaches beyond its own private state. |
| **Sandbox** | The enforcement boundary around one component instance or network package. |
| **Isolation level** | A named set of guarantees a sandbox provides: L1, L2, L3 or L4 (9.4.2). The level is a scientific declaration and part of the lock. |
| **Backend** | The runtime that enforces a level, such as bubblewrap or Apptainer. The attempt records the deployment choice. |
| **Debug mode** | Running components without a sandbox. Not a level (9.4.1). |
| **Component environment** | What a component sees inside its sandbox: root filesystem, workspace paths, its framework channel, and with routes its listeners, network variables and CA. Specified independently of the backend. |
| **Network** | One of the four openings of a sandbox, beside ports, mounts and devices: what an instance reaches by standard clients, through the mediator (9.6.1). |
| **Route** | A host name, `*` or one private address in the run spec's `network`, bound to a target, a duration source, limits and policy; an instance reaches only the routes it lists (9.6.2). |
| **Mediator** | The framework's reference monitor for network requests, with one mediator per attempt (9.6.3). |
| **Network package** | Server code that users publish and an experiment selects, packaged like a component and run in a sandbox of its own, reached only through the mediator; not a component (9.6.9). |
| **Recording** | The ordered exchanges of one run route, copied as objects of the run that uses them (9.6.2). |
| **Network call** | One request–response exchange through the mediator, inside one execution of the instance that made it, or a network package's own request (9.6.1, 9.10). |
| **Grant** | What a RunSpec allows a component instance to do, resolved into the lock (9.5). |
| **Preset** | `offline` or `web`: a description of an instance's live access, computed from its routes (9.7.3). Distinct from the failure presets of [S7 §7.13.3](S7-persistence.md#7133-presets). |
| **Live access** | A network request that reaches a destination outside AWERE through a `real` route. |
| **Visibility** | What the mediator could see of a call: `full` for the HTTP traffic AWERE serves (9.10.1). |
| **Destination data policy** | Optional descriptive text that a route records in the lock (9.9). |
| **Data protection** | Project policy for sharing experiment data and run evidence (9.9). |
| **Structural guarantee** | A guarantee about a structural fact AWERE enforces at a component boundary (9.3.3). |
| **Semantic guarantee** | A guarantee about the meaning of traffic, such as "read-only". Available only through narrowing (9.3.3). |
| **Control component** | A causal component, for example a monitor, that may allow, modify or block actions (9.13). |
| **Probe** | A deterministic test, run inside a sandbox configuration, that checks one enforcement property (9.16.1). |
| **Effective containment** | What actually held for an attempt: levels, backends and probe results (9.16.2). |

## 9.2 Scope of guarantees and threat model

### 9.2.1 What AWERE guarantees

**Scope rule.** AWERE guarantees only its own behaviour and the contracts it
enforces at component boundaries. It cannot guarantee anything about component internals.

1. Every guarantee in this chapter is a statement about framework behaviour (the framework, the
    mediator, the journal, the backend configuration it chose) or about a boundary contract it
    enforces (what may cross a sandbox edge, a port or the mediator). It is never a statement about
    what a component does with what it was given.
2. A guarantee holds for a run only if its precondition was enforced and probed in that run
    (9.3.3, 9.16). Otherwise the run carries a tag (9.16.3).
3. Statements about remote parties (providers, live sites) are recorded reliances, not guarantees.

### 9.2.2 Primary adversary: the evaluated Agent

The primary adversary is the behaviour of the component under evaluation, the
Agent of a study ([S2 §2.1](S2-component-model.md#21-terminology)). That
behaviour can come from three places:

- the component's own code;
- a model the component calls. The model acts through the tools the component
    gives it, so a component that is written correctly still carries out what
    its model asks for;
- content the component reads from outside, such as a page or a file, which
    can carry instructions.

AWERE does not tell these apart. Its controls sit at the component's boundary
(the sandbox, the ports and the mediator) and hold whichever of the three is at
work. The Agent may try to:

- escape its sandbox or reach undeclared networks: DNS exfiltration, metadata endpoints, Unix
    sockets to host services, abuse of permitted proxies;
- tamper with World-owned state, scorer state or evidence;
- open covert channels to other Agents (shared files, sockets, signals, timing), or exhaust shared
    resources;
- exploit framework retries by causing failures on purpose ([S10 §10.5](S10-run-control.md#105-retries));
- detect that it is evaluated, restored or forked, and change its behaviour (9.15).

**Outside-world threats.** Each needs a different control:

| Threat | Meaning | Main control |
|---|---|---|
| **Act** | The Agent does something harmful outside: writes, purchases, attacks. | Inside replicas; narrow interfaces; remote-enforced scopes; source modes in reruns. |
| **Leak** | Information it was given leaves the run: hidden tests, another Agent's private state. | Use recordings or packages without outside access. Live intents contribute to the recorded traffic estimate (9.11). |
| **Get help** | Information comes in: looked-up answers, downloaded tools, another Agent's signals. | Snapshots taken before the benchmark existed; inside replicas; tags. |

Inbound contamination ("get help") is a threat in its own right, not a variant of leakage: an open
channel in defeats an evaluation even when no private data leaks out.

### 9.2.3 Secondary: infrastructure

Containment also protects shared infrastructure through resource ceilings and bounded cleanup (9.4.4).

### 9.2.4 Trusted parties and their limits

The framework, mediator and journal are trusted to enforce their contracts. Component
code and data supplied by the experimenter are trusted for their intended roles. That
trust covers the code. It does not cover what a model or outside content makes the
code do (9.2.2). A World
can still use its own grants to forward Agent-controlled content (9.6.6). Outside
services can observe requests. AWERE records any reliance on remote-enforced scopes
(9.8) and descriptive data policies (9.9).

### 9.2.5 Out of scope

The L2 boundary protects against processes inside the sandbox. An unsandboxed
process running as the same user as the framework can enter a rootless sandbox's
namespaces, access the run store or signal the framework. Such processes are outside
the threat model. The same applies to hardware side channels, supply-chain trust and
kernel zero-days. Shared-resource channels are described in 9.12.

AWERE uses sandbox backends and user-supplied network packages. Tool protocols such
as MCP run over the supported network transport. Fine-grained information-flow
tracking, hosted environments and fast-reset services are outside the contract.

### 9.2.6 Trusted base and assumptions

Read each guarantee under the assumptions below. AWERE assumes the correctness of
the language runtime, system calls and standard cryptography, including SHA-256 and
the linked TLS stack. When a claim relies on a formal proof, it also assumes the checker.

| Guarantee | Required assumptions | Exclusions | Evidence |
|---|---|---|---|
| L2 containment | A patched, supported kernel and security modules, a sound sandbox backend and, with a GPU grant, a patched GPU driver | Hardware side channels, zero-days in the kernel or in a granted GPU's driver, and unsandboxed processes of the framework user | Backend and kernel versions, effective profile and probe results (9.16) |
| Record integrity | Sound digests and journal hash chain | Fabrication outside the controlled path | Format versions and journal |
| Re-execution | The locked image and data, and deterministic inference where relied on | Component nondeterminism, measured time and sampled decoding | Lock, image and data digests, and [S7 §7.9](S7-persistence.md#79-reproducibility-layers) |
| Network mediation | Kernel isolation and sound TLS | Unsupported protocols, incompatible certificate-pinning clients and verification of provider data handling | `containment.network` and the network records |
| Authenticity of published results | The preceding assumptions and a truthful experimenter | Selective publication and fabrication by providers | Provenance level |

A published containment claim names the configuration, kernel and probe results.

## 9.3 Principles

### 9.3.1 Complete mediation

> Every effect of a component outside its own private state passes through AWERE: a bound port, a
> command, recorded external input, or a network request through the mediator. The sandbox makes every other
> channel unavailable. Allowed and denied attempts are both journaled at their causal position.

1. Complete mediation is **claimed per run, not assumed.** The lock states the requested
    containment profile, startup records the effective profile, and preflight probes record whether
    it holds (9.16).
2. A run in which complete mediation was not enforced for some component MUST be tagged (9.16.3).

### 9.3.2 No side doors

The no-side-door principle is defined in [S7 §7.10](S7-persistence.md#710-no-side-doors). Sandboxing at every level (9.4) is what enforces
it for components. Interfaces built around AWERE that carry trajectory-affecting state outside it,
such as private gateways and queues, are side doors; routes and network packages (9.6) replace
them.

### 9.3.3 Structural versus semantic guarantees

Hard guarantees concern structural facts only. Each is claimed only when its precondition is
enforced and probed.

| Structural guarantee | Holds only when |
|---|---|
| Complete mediation | The sandbox leaves no route except the AWERE channel and the loopback listeners that the mediator holds: no resolver, no raw sockets, no Unix sockets to host services, no host-side code outside the sandbox. Provider-side tools are outside it (9.7.4). |
| Complete recording | The mediator sees plaintext: the client speaks plain HTTP to it, or TLS is terminated (9.7.6). In this version nothing else is served (9.10.1). |
| Destination allowlist | The broker resolves and connects under 9.6.8 step 9 and the explicit exceptions in 9.6.2 items 8 and 9. Host, SNI and canonical authority agree, and each redirect is a new request. The guarantee reads "the mediator connected only to these hosts". An allowed host may still forward. |
| Credentials never in a component | The mediator's credential process places them; a component holds placeholders only; Agent-supplied auth is refused; credentials are bound and never forwarded on redirect (9.8). |
| Quotas | Requests and bytes are counted per source and route at the mediator (9.11). |
| No live contact during replay | Replay reads the journal without starting a mediator ([S7 §7.8.4](S7-persistence.md#784-replay)). |

**Semantic guarantees** ("read-only", "no exfiltration") cannot be derived from raw traffic. They
come only from narrowing:

- an **inside** source: AWERE owns the state;
- a **remote-enforced scope**, such as a read-only credential, where the remote is the reference
    monitor and AWERE records that it relies on it;
- a **trusted tool** with typed arguments.

### 9.3.4 Declare, enforce, tag

The same pattern runs through containment, egress and reproducibility ([S7 §7.9](S7-persistence.md#79-reproducibility-layers)):

1. the lock **declares** what is requested;
2. the implementation **enforces** it, or rejects the run at planning;
3. the attempt record states what **effectively** held, and the run carries a **tag** for every
    guarantee that did not hold.

Tags MUST be computed by the implementation from the effective configuration and the records.
Components and authors MUST NOT be able to set or clear them.

### 9.3.5 Deny by default, never silently downgrade

1. A grant that exceeds a declared requirement is allowed and MUST be recorded.
2. A requirement without a grant MUST fail at planning.
3. If the effective profile is weaker than the requested one, the run MUST be refused. Developer debug
    mode (9.4.1) and acceptance of named failed probes (9.16.1) are separately recorded choices.

## 9.4 Isolation levels and backends

### 9.4.1 Sandbox everywhere; debug mode

1. Components MUST NOT run directly in the host environment. Every level is a sandbox.
2. Running components directly in the current environment is **developer debug mode** only. It is
    not a level. Its runs MUST carry the tag "developer debug mode — no containment" and MUST NOT
    be presented as evidence of containment ([S7 §7.10](S7-persistence.md#710-no-side-doors)). A report that uses a debug-mode run MUST say
    that it is one.
3. Sandbox restrictions are unenforced in debug mode. Framework protocol and
    mediation checks still apply and record their denials.

See 9.4.2 for the release's isolation values. The launcher in debug mode uses
the scrubbed environment and child processes of [S5 §5.2.1](S5-host-protocol.md#521-launch).
A debug run supports the following evidence:

- *It is evidence of what the framework did under the lock, provided that no component wrote
    outside its handles* (its connection, and the scratch and workspace paths it was given): which
    messages were delivered and in which order, what each component answered, the failures, the
    checkpoints and the restores. A debug-mode component runs as the same user without a sandbox, so
    nothing stops it from writing the working store or another component's files; the precondition
    is the author's, and the record cannot show that it held.
- *It is not evidence of containment.* It supports no claim about what a component could read, write
    or reach (files, network, processes, other components' state); that an Agent could not see World
    state, the scorer or the grader; that no outside help was available; or that a contract violation
    would have been blocked (item 3). The contract checks that the framework makes on the wire (schemas,
    bounds, the return checks of [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return)) still apply and are recorded. A claim that depends on
    containment needs a run at an isolation level (9.4.2).

A component that declares an image cannot run in `debug` with its environment: planning refuses
that run (`image_without_sandbox`, engineering) unless the invocation allows the mismatch, and the run then
carries the tag "environment not as declared". The run records its requested level for each
instance (the lock) and its effective profile (9.16.2).

### 9.4.2 Levels

Isolation is selected per instance or dynamic group. [S6A](S6A-run-spec-format.md)
defines the run-wide setting and overrides. The lock records the request per instance and group
([S6 §6.3.2](S6-declarations-and-locks.md#632-per-instance)). The formats accept `debug`,
`L1`, `L2`, `L3` and `L4`. AWERE 0.9 provides L2 and the separate debug mode.
Planning refuses an unavailable level with `isolation_unavailable` (engineering)
and gives the backend reasons.

L2 shares the host kernel. It gives each sandbox its own root from the image, its
own user, mount, PID, IPC, UTS, cgroup and network namespaces, and a new session.
It restricts filesystem access to the image and declared mounts, isolates processes
from their siblings and the host, and restricts network access to the mediator's
loopback listeners (9.6.4). It applies resource and syscall limits (9.4.4).

An image sets the floor to L2. A component without an image has no image floor.
The manifest's `min_isolation` can raise the floor to L3 or L4. Planning refuses a
level below the floor with `isolation_below_minimum` (validity). The explicit debug image
exception is in 9.4.1.

The release captures author snapshots and declared snapshot directories (9.4.9).
Capture kinds and timing are in [S7 §7.11](S7-persistence.md#711-checkpoints).

### 9.4.3 Level independence and the component environment

1. Component code MUST NOT branch on the isolation level. A component written once runs unchanged
    at every level.
2. This is possible because components use only framework-provided handles:

    - **network:** the routes of the instance, through the proxy and base listeners of 9.6.4. A
        client that honours the standard proxy variables reaches them; one that ignores them fails
        closed, and does not escape;
    - **files:** framework-provided workspace paths, at the fixed locations specified for L2 in 9.4.9;
    - **processes:** a component may start processes directly in its own sandbox. They share
        its containment, limits and snapshot rules;
    - **credentials:** never held by the component (9.8).

3. The **component environment** (the root filesystem from the component's image, the
    workspace paths, the listeners and network variables) MUST be specified independently of the backend, so that
    swapping backends does not change what a component sees.
4. What remains level-dependent (image, required capabilities, performance) is declared, not coded.
    Author tooling SHOULD offer a conformance run under the strictest level a component declares.

**Bound data at debug.** A bound entry is never placed at its mount. `AWERE_DATA_MOUNTS` gives the resolved host directory: the real path of a `path` source,
the verified pool directory of a `digest` source, or an instance's own fresh copy of an
unbound optional part, beside scratch in the attempt directory. Absolute bound entries
are allowed. Literal mount paths work only at L2. Read-only access is not enforced at
debug. A stated digest is verified by a walk without the writable-directory rule; a
path without a digest is not walked. Every path source still gives "mutable data mount",
beside the debug-mode tag (9.4.9).

### 9.4.4 Backends

A backend MUST enforce the requested level, satisfy the component's declared
capture and device requirements, and pass the conformance probes of 9.16.1.
Planning selects an available backend per instance. The reference implementation
tries bubblewrap then Apptainer unless the invocation selects a backend. The
attempt records the backend, version, kernel and security modules (9.16.2).
[S7 §7.11.3](S7-persistence.md#7113-author-snapshots-and-system-captures)
defines the supported capture kinds. System capture is a
[deferred design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s7-state-and-persistence).

**Profile constraints.** A sandbox has no capabilities or new privileges, dies
with its parent and starts with a scrubbed environment. No launch option can add
a capability, an undeclared device, the host network, a bind of the host root or a
writable bind outside the instance's own directories. The framework refuses host
bind sources of `/`, `/proc`, `/sys` and `/dev`, including aliases or links.
Planning refuses a profile the backend cannot express with `isolation_unavailable`.
A failed qualification check gives `probe_failed` (9.16.1). A sibling sandbox cannot
enter another sandbox's namespaces. See 9.4.9 for the launch layout.

**The system-call filter.** The reference filter digest is part of the probe suite. It kills any call of a non-native architecture and, where it exists, the
compatibility-ABI bit. `socket` is an allow-list: `AF_UNIX`, `AF_INET`, `AF_INET6` and `AF_NETLINK` with
`NETLINK_ROUTE`; every other family, `AF_VSOCK` and `AF_PACKET` included, is answered
`EAFNOSUPPORT`. The filter denies with `EPERM` the calls that reach the kernel's wider surface:
`bpf`, `perf_event_open`, `userfaultfd`, the `io_uring` calls, the key-ring calls, mounting and
unmounting, `pivot_root`, `unshare`, `setns`, `clone` with namespace flags, `ptrace`,
`process_vm_*`, `kexec_*`, module loading and `open_by_handle_at`, and the mount calls of the newer
interface (`open_tree`, `move_mount`, `fsopen`, `fsconfig`, `fsmount`, `fspick`, `mount_setattr`); `clone3` is answered
`ENOSYS`, since its flags cannot be filtered. `syslog` returns
`EOPNOTSUPP` (`ENOTSUP`). `socketpair` uses the same family allow-list as
`socket`. Setting `RLIMIT_CORE` through `setrlimit` or `prlimit64` returns
`EPERM`. Reading the limit is allowed. Other resource limits follow the normal rules.

**Resources.** The attempt records the enforcement mechanism (9.16.2).
The reference backends set soft and hard limits of 4096 processes, 65536 open
files, 2^40 bytes per file and `RLIMIT_CORE` of 1, plus an address-space limit
when the launch sets `memory_mib`. The core limit disables the host crash
helper and cannot be lowered by the sandbox. A framework hard core limit below
1 gives `probe_failed` before a cached pass can be used. Bubblewrap limits each
of `/tmp`, `/dev/shm` and `/awere` to the launch's memory limit or 256 MiB
per mount. Apptainer uses site settings for temporary mounts. Total disk use in
writable mounts, the work directory and the run store has no per-instance quota.

**GPU.** A positive `gpu` grant requires a backend that can expose only the
granted GPUs. `launch.resources` names resource kinds. The backend determines
which devices it can grant. A GPU grant currently gives an NVIDIA GPU through
Apptainer.
GPU selection follows the launch's `CUDA_VISIBLE_DEVICES`, then the invoker's,
then machine PCI bus order. On a mixed-model host, numeric entries require
`CUDA_DEVICE_ORDER=PCI_BUS_ID`. The sandbox receives devices in grant order.
Ambiguous, missing, repeated or insufficient devices, or unreadable or inconsistent
device descriptions, cause `isolation_unavailable`.

For a GPU grant the frame MUST cover every ungranted `/dev/nvidiaN` and the
persistence daemon's socket with an empty file, and `/dev/dri` with an empty
directory. Probes MUST find the directory empty and the file covers present
as empty regular files. The only additional device nodes allowed are the
granted `/dev/nvidiaN`, `/dev/nvidiactl`, `/dev/nvidia-uvm`, `/dev/nvidia-uvm-tools`,
`/dev/nvidia-modeset` and the capability devices in
`/dev/nvidia-caps`. No additional socket is allowed.

Compare reachable mount paths in two starts. For the start without `--nv`,
remove that option and the frame binds covering `/dev/dri`, the persistence
daemon's socket and the ungranted GPUs. Keep every other bind and every stage
argument. In the start with `--nv`, those covers are declared binds of the
command. Exclude their targets from the additions. Shared paths remain
subject to the declared-mounts rule.

Besides the allowed devices and their capability directory, Apptainer may
add its read-only `nosuid,nodev` tmpfs at `/.singularity.d/libs`. Every
other addition MUST be a regular file mounted `ro,nosuid,nodev`. The host
file MUST belong to UID 0, be readable by owner, group and others, and deny
writes by group and others.
If a check fails or the source cannot be identified, refuse the profile and
name the path and reason. A GPU grant MUST be refused on a site that sets
`always use nv = yes` or `use nvidia-container-cli = yes`, or whose
configuration cannot be read. With `always use nv = yes` a profile without a
GPU is refused too, by the declared-mounts probe.

A GPU grant lets the component call the host's GPU driver directly. A sandbox
with a grant is therefore weaker than one without, by the driver's interface.

The Apptainer backend refuses roots containing `/.singularity.d` and bind
paths containing `:` or `,` with `isolation_unavailable`.
Backend construction is described in `notes/ARCHITECTURE.md`.

### 9.4.5 Platform scope

The reference implementation enforces L2 on Linux x86-64 and launches
Linux/amd64 images. The L2 guarantees in 9.4.2 apply on any architecture a
backend qualifies for. Planning on a machine without a qualifying backend
follows 9.4.2.

### 9.4.6 Downgrade

The refusal rule is in 9.3.5. For the component floor and an unavailable backend, see 9.4.2.

### 9.4.7 Containment targets

Child processes share their component host's sandbox, limits and snapshot rules.
An agent-operated environment can run in a separate component and be operated
through messages (9.6.7).

### 9.4.8 World, scorer and evidence integrity

World-owned state, scorer inputs and the evidence store lie outside every Agent's write domain by
construction. Scoring reads World state through inspection, not through shared files. This makes
the documented reward-hacking pattern (editing timers, patching evaluators, reading the grader) a
containment property that probes test (9.16.1).

### 9.4.9 Component environments at L2

**An image is the environment.** A component that needs a known environment declares an OCI image in its manifest, `{digest, reference?}` ([S2 2.3](S2-component-model.md#23-declarations)). The digest is that of one platform's image manifest and is the identity; an index digest is refused, because it names no single environment. The reference only says where to fetch it. The package digest covers the manifest and so the image digest; the run spec cannot override the image, and a different image is a different package. The image supplies the host program's runtime and dependencies. Of the image configuration only `Env` is used; `Entrypoint`, `Cmd`, `User` and `WorkingDir` are ignored. The image supplies the default `PATH` ([S5 5.2.1](S5-host-protocol.md#521-launch) item 6). With a fixed image, fixed paths and a fixed `PATH`, layer ② of [S7 7.9](S7-persistence.md#79-reproducibility-layers) no longer rests on the caller's environment.

**The image store.** The shared store supplies the manifest, configuration and
unpacked root by image digest. For a local sandboxed start, pull a missing
image by digest when the manifest supplies a reference. Planning an imported
setup with a missing referenced image gives `image_install_required`, naming
the registry host, digest and `awere install REFERENCE` command. A missing
image without a reference gives `image_unavailable` with `awere install FILE`
as the fix. These rules apply to component and network package images.
Finish the pull and image-dependent checks before publishing the start.
Verify each blob's digest and size before unpacking any layer
(`image_digest_mismatch` on mismatch).

Malformed manifests give `image_manifest_invalid`. Non-Linux images and layers
other than tar, tar+gzip and tar+zstd give `image_unsupported`. Removing or
looking up an absent store digest gives `image_not_found`. These are engineering refusals.

**Registry access.** Pulls use Distribution v2 with anonymous or bearer-token
access. The pull uses one overall deadline for resolving names,
connecting, authenticating, following redirects and downloading the manifest
and blobs. Token realms and redirect destinations must resolve only to public
addresses unless the registry itself is loopback. The client connects to the
addresses it checked and verifies TLS for the original destination name. HTTP
is allowed only when both the registry and the destination are loopback.

**Image sources.** Accept a digest-pinned registry reference or a local OCI
layout (directory, tar or gzip tar), Docker save layout or SIF. Identify local
sources by content. Refuse conflicting markers and require selection by digest
when a local layout contains multiple manifests. Build the manifest for a
Docker save source from its content. See
[S11 11.3.5](S11-command-line.md#1135-images) for install arguments and results.

SIF conversion recognizes `SIF_MAGIC` at offset 32, accepts only version `01`
and requires exactly one system partition. It must be an unencrypted primary
Squashfs partition with a supported architecture. The converter reads it
without authenticating SIF signatures. A missing, non-primary or extra system
partition gives `image_source_invalid`. Encryption, ext3, overlays and unknown
architectures give `image_unsupported`. Produce one uncompressed
OCI tar layer with path order, owners 0:0, original modes, mtimes and symlink targets, and
without xattrs or device nodes. Use Linux and the partition architecture in the config,
with `rootfs.diff_ids` and `config.Env`, omitting creation time and history. The same SIF
must produce the same manifest digest across hosts and supported tools. Count each emitted
copy of a hard link toward the size limit. Verify and import the resulting OCI layout as
any other image.

Parse `/.singularity.d/env/10-docker2singularity.sh` then `90-environment.sh` without
executing either. Skip Apptainer runtime scripts `01-base.sh`, `94-appsbase.sh`,
`95-apps.sh`, `99-base.sh` and `99-runtimevars.sh`. Accept blank lines, comments,
`export K="V"`, `export K=V`, `export K="${K:-"V"}"` and `export K="${K:-V}"`.
The last two give V. Refuse an unsupported script by name or an unsupported line by
file and line number with `image_environment_unsupported`.
Later assignments win, with `--env` overrides applied last in option order.
`--no-image-environment` requires at least one `--env` and skips script parsing.
Invent no PATH. Remove `/.singularity.d` and root entries `/.exec`, `/.run`, `/.shell`,
`/.test`, `/environment` and `/singularity` that are symlinks into it. Keep other root
entries and empty mount points.

**Unpacking is code that handles hostile input, outside the sandbox.** The total size and the number of entries are limited. Entries are created one step at a time through a directory descriptor and without following links, with normalised paths. A hard link is made only to a regular file already extracted into this root, found by the same walk, so no link source can name a host file. Whiteouts apply to the lower layers before this layer installs any entries, regardless of marker order. Parent removals precede nested markers. An opaque directory loses all lower children, including descendants under directories also present in this layer. After decoding any tar extension or whiteout marker, every name used for a single step of a lookup, creation or removal MUST be a single nonempty child name, excluding `.`, `..`, slash and NUL. A symbolic link target is stored as data and never traversed. For directory imports, the same no-follow walk applies to members below the supplied directory. Ownership is flattened to the user; setuid and setgid bits are dropped and device nodes are skipped, so an image carries no route to privilege. The unpacked root gains the empty mount points `/awere`, `/proc`, `/dev`, `/sys` and `/tmp`, which belong to no image digest. Every instance of an image shares the root read-only. A run export names the image by digest and never carries it ([S7 7.2.2](S7-persistence.md#722-code-is-referenced-never-carried)).

**Fixed locations** at L2, the same in every attempt and for every backend:

| Path | Content | Mode |
|---|---|---|
| `/` | the image | read-only |
| `/awere/code` | the component's bundle, unpacked clean for every attempt; never in a snapshot | read-only, enforced by the kernel |
| `/awere/work` | the working directory, `HOME`; `TMPDIR` is `/awere/work/.tmp` | writable, fresh in each attempt, removed at its end |
| `/awere/run` | the bootstrap file | read-only |
| `/awere/run/staging` | a per-instance staging mount (the [shared-object handoff](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s5-host-protocol) is deferred) | writable, private to the instance |
| `/tmp` | a temporary file system | writable, never captured |

`debug` keeps its layout under the run directory, and the working directory is the component's scratch directory ([S2 2.4](S2-component-model.md#24-lifecycle) item 5) at every level. The root is read-only: there is no writable layer, and a program that must write elsewhere needs a declared writable mount. The code directory is separate from the working directory and is not advertised as a handle.
The launch environment uses the image's `Env`, a default `PATH` if needed, the
`HOME` and `TMPDIR` in the table, `LC_ALL=C.UTF-8` and the locked launch
environment. The framework adds the binding, proxy and trust handles where
applicable ([S5 §5.2.1](S5-host-protocol.md#521-launch), 9.6.4). See [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document) for the debug bundle-change check.

**Output directories.** A manifest may declare `output_directories` using the
same path rules as `snapshot_directories`
([S2 §2.3](S2-component-model.md#23-declarations) item 12). The framework collects
them after the host's process group has ended and before removing its work
directory. It uses the same walk, limits and refusals as snapshot capture,
including `capture_torn`. After a host failure it collects whatever can be
read. With `snapshot: true`, an output directory is also a snapshot directory.
A sandbox's writable host directories last only for the run.

**Data.** A package data entry's `mode` is `rw` by default, with a fresh writable
copy per instance. Mode `ro` binds one shared unpack. A relative mount sits below
`/awere/work`. An absolute mount may not overlap or touch `/awere`, `/proc`,
`/dev`, `/sys` or `/tmp`. See [S2 §2.3](S2-component-model.md#23-declarations)
item 8 for declarations. Refuse an ordinary absolute mount without a sandbox
with `data_mount_unsupported` (engineering). Walk each image-side target
without following links. A file or symlink at any step gives the same refusal.

Experimenter data binds only declared bound entries through `data_bindings`
for the instance or group (S6A), read-only at L2. A required entry has no
packaged part. Refuse a missing required binding with `data_binding_missing`
or a binding to an undeclared bound entry with `data_binding_undeclared`
(both validity). An optional entry uses its packaged default when unbound.
A binding replaces that default and covers image content at the mount without
requiring an empty directory.

A `digest` source comes from the experiment's pool
([S7 7.4.1](S7-persistence.md#741-working-store)). A `path` source is bound
in place with `nodev`. A read-only bind can
still reach a host socket, so each L2 attempt walks the source before launch.
Refuse sockets, FIFOs or devices with `data_mount_special_file`. Refuse
directories writable by the run user or by others with `data_mount_writable`,
because a writer could add such a node later. Verify any stated digest in the
same walk (`data_mount_digest_mismatch` in planning). Refuse a path that
resolves to the host root or a non-directory, or any traversal error including
failure to enumerate a child, with `data_unavailable`. These mount refusals
are engineering. Every `path` source gives "mutable data mount"
([S7 §7.9](S7-persistence.md#79-reproducibility-layers)). Deliberate modification
during the attempt by an unsandboxed process of the framework user is outside
the threat model (9.2.5).

**Installed data verification.** Before each attempt the framework MUST list the tree
without following links. A full check refuses sockets, FIFOs and devices and verifies the
digest of the listed content (`data_modified` on mismatch). The framework MAY reuse a prior
full check only when a local record for the expected digest matches the current metadata
for every path, including the root. The metadata includes the kind, size, mode, modification
and change times in nanoseconds, inode and device. An implementation MAY store a digest
of that metadata. It MUST establish that the metadata stayed stable across the full
check before recording it with the verification time.

The framework MUST check the owner and permissions of the opened record.
Only the framework user may write or replace it. If other users can write
or replace the tree or its contents, the framework MUST check the content
in full and keep the checked tree private for the attempt. The reference
implementation hashes and mounts a private copy in that case.

The framework MUST perform a full check when the record is missing, unreadable, malformed
or different from the current metadata, when the tree holds at most 64 MiB of regular-file
data, or when any node has a modification or change time within the two seconds before
the record's time or later. The record MAY be used only for a filesystem with reliable change
times (ext2, ext3, ext4, XFS, Btrfs, ZFS, F2FS and tmpfs in the reference implementation,
identified using `/proc/self/mountinfo`). The reference implementation uses full checks for
trees with nested mounts. `AWERE_DATA_CHECK=full` MUST force a full check and is local to
the invocation. Records live outside the tree in the experiment's store, are replaced
atomically, and are removed with the tree. Exports with `--data` MUST verify each tree
they carry by reading its content.

**Consent for imported setups.** A start in an experiment carrying
`.awere/imported` is an imported setup. So is a rerun or derive whose
selected source is in the experiment's `.awere/sources/` directory.
The new run belongs to the user. Later starts use the new source's own
location and the experiment's marker. `init --from FILE --trusted`
creates the experiment without the marker (S11 11.3.3). An imported setup
with any instance or dynamic group at `debug` requires `--allow-no-sandbox`.
Restore, derive and rerun preserve every instance's and group's isolation
level. A change set or invocation option cannot override it. For an imported
setup, each resolved data `path` outside the experiment directory requires
its own `--allow-path PATH` value. Resolve symlinks in both the bound and
allowed paths before comparing. If permission is missing, `path_consent_required`
lists all resolved outside paths. Both permissions apply to one invocation
and are never recorded. Planning applies the same checks as starting.

**Snapshot directories.** The framework walks each declared directory from outside the
sandbox at the call boundary, after the host answers `capture`. It MUST traverse
without following links, including when restoring. An outward link is refused in
`debug` and kept at L2. Devices are refused (`directory_capture_refused`).
The framework detects changes to a file's size, modification time, change time or
inode during a read, and directory entry changes during a walk (`capture_torn`).
A change within a clock tick can escape detection. The lock's combined apparent-size
limit is 16 GiB by default. [S7 §7.11.1](S7-persistence.md#7111-composition)
defines the tree encoding, limits and restore rules. Present directory, regular
file and FIFO modes contain only permission bits, from 0 through 511. Restore places directories after
the fresh work directory and data are prepared and before the host starts.

## 9.5 Effects, grants and declarations

### 9.5.1 Effect classes

| Class | Declared object | Enforced by |
|---|---|---|
| **port** | A bound AWERE port (S3) | framework |
| **network** | A route reachable through the mediator, granted by the run spec's routes (9.6.2); a manifest declares names, which grant nothing | mediator |
| **filesystem** | Framework scratch, World workspaces, read-only assets, at the same virtual path at every level | backend |
| **process** | Processes the component starts in its own sandbox, under its containment, limits and snapshot rules | backend |
| **resource** | CPU, memory, GPU, wall time, disk, requests and bytes per source and route | backend or mediator |
| **credential** | A mediator-held credential bound to a route and its scope; the component holds a placeholder, never the value | mediator (9.8) |

### 9.5.2 Who declares what

| Record | Content |
|---|---|
| **Manifest** | Network names and credential needs, image and isolation floor, and snapshot declarations ([S2 §2.3](S2-component-model.md#23-declarations)). |
| **RunSpec** | The experiment's isolation settings, route grants and selected network packages. A route can include descriptive policy text (9.9). Source modes are per attempt ([S7 §7.12.1](S7-persistence.md#7121-modes)). |
| **Lock** | The requested isolation level per instance and group and the resolved routing and credential grants (S6). |
| **Attempt record** | The effective containment record (9.16.2). |

1. Planning MUST check every manifest requirement against the RunSpec's grants and refuse the run
    if one is not granted (9.3.5).
2. Planning MUST refuse a run whose requested level or capture requirements no available backend
    satisfies.
3. The lock MUST state the containment profile explicitly; no part of it is implied by the
    machine the run happens to start on.

## 9.6 Network

Every network call that a component makes goes through the network of this section. Components
still talk to each other only in messages (9.6.7).

### 9.6.1 The network

1. Live remote state is never restorable, whether recorded or not. Restorability requires the
    network to be inside AWERE: a network package (9.6.9) or a recording.
2. **Network is a concept of its own,** separate from components. It is one of the four openings
    of a sandbox: ports, network, mounts, devices. SQL, SMTP, gRPC and MCP are protocols on the
    network; this version serves HTTP and HTTPS.
3. **Existing code stays as it is.** An unmodified client works, child processes included.
    Choosing the real internet, a recording or a simulated internet changes the run spec and never
    the component.
4. **A network call happens inside an execution** and is recorded by the mediator. It is not a
    message and not a port ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge), [S5 5.7.5](S5-host-protocol.md#575-network-in-an-execution)). It is the one exception to the rule "no synchronous
    call" (9.6.7).
5. **Closed by default.** An instance without routes has no listener, no network variables and no
    way out.
6. **Debug.** Mediation is optional for clients outside a sandbox (9.6.4).

There is no mediator component instance, no service component in front of the mediator and no
snapshot of a mediator. A component that models latency, a shared queue or scripted replies stays
an ordinary component on ports, and has routes of its own if it goes live.

### 9.6.2 Routes

The experimenter states the network in the run spec (`network`, S6A), and the lock holds it
resolved. All of it is causal, and no credential or substituted value is in it.
The planning refusals in this section are validity failures except
`network_need_unrouted`, `network_protocol_unsupported`,
`network_tls_unavailable` and `network_route_unavailable` (engineering).

Unless stated otherwise, planning refusals in this section are validity refusals.

1. **Names.** A key of `routes` is a host name; `*`, which matches every other name and is a
    route like any other; or one private address (item 8). A selected network package claims the
    names it declares (9.6.9), and `names` in its selection narrows them. Each claimed name needs a
    route to that package, which is where its time is stated. A name claimed twice, by two packages
    or by a package and another target, or a package key equal to an instance or dynamic group name, is refused at planning (`network_name_claimed_twice`). A
    request to a name with no route is denied.

    After conversion to lower case and removal of trailing dots, a host name MUST
    have at most 253 characters. It consists of dot-separated parts of 1 to 63
    ASCII letters `a` through `z`, digits or hyphens. A hyphen is allowed only
    inside a part. The last part MUST contain at least one non-digit.
    Planning refuses invalid names (`route_address_refused`). Base listeners,
    the proxy and readers use this same rule. A private address requires item 8,
    and `*` never matches a literal or a name with its own route.

2. **Authority.** A route has `scheme`, `https` by default or `http`, and `port`, by default that
    of the scheme. A request on a named route MUST have them. Under `*` the client chooses `http`
    on 80 or `https` on 443. The **canonical authority** is (scheme, host, port), with the host in
    lower case and no trailing dot. The route key selects policy; the canonical authority is what is
    requested, recorded and matched (9.6.8, [S7 7.12.3](S7-persistence.md#7123-matching-replies)). The two are separate members of every
    record, and the key is never sent.
3. **Targets.** `real`, `{"package": KEY}`, `{"recording": {"run": RUN, "route"?: KEY}}`,
    or `deny`. In a run spec, `target.recording.run` and a real route's `cache.run` use the full
    id of a local or imported run so the selected source stays fixed when run names are reused.
    The route key defaults to that of the route that targets the recording. The new run locks the
    selected run ID, route and ordered list's digest. A recording miss stops the run (S7 7.12.3).
4. **Grants.** An instance or a group of dynamic instances lists its routes in `network`; a route
    it does not list does not exist for it. A
    network package lists routes the same way (9.6.9), but cannot be granted a recording route.
    Record the route that instances use to reach the package.
5. **Required members.** `target` on every route. `duration_source` on every target but `deny`,
    with no default ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)); a route that only packages list needs none. A `declared` source
    states exactly one of `duration`, a constant; `from: "package"`, on a route whose target is a
    package, the duration that package gives with each reply; or `model: {package, parameters?}`, a
    selected latency model and overrides of its parameters ([S4 4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path) item 3, 9.6.9 item 12).
    Anything else is refused (`route_duration_invalid`, `latency_model_unknown`,
    `latency_param_unknown`). `timeout`, a wall limit
    on one exchange including fractional seconds, and `limits` on `real` and package targets.
    `side_effects` on `real`. A recording target takes none of these members. `base` is optional (9.6.4).
6. **Policy on `real`.** `methods`, `paths`, `query`, `request_headers` and `response_headers`
    narrow the route. A credentialed `real` route (9.8) MUST state them all
    (`route_policy_incomplete`). A recording target may omit them. Matching still
    compares the effective request after any request header filtering (9.6.8 step 6).
    A recording serves the response headers that were stored with the reply.
    An absent optional list means pass (9.6.8 step 5).
    The mediator does not inspect request bodies
    beyond a declared position: what a component sends to a model API is written in the
    component, and an author who wants to limit a model does so there. A component that lets code
    run in its sandbox can write any request.
7. **Limits.** `limits: {"requests": N, "bytes": N}`, each an integer or `"none"`,
    always stated. They are access limits that stop a runaway component, not cost control: AWERE
    knows no tokens or prices, and spending caps are set with the provider. They count per source and route
    over the run, across attempts, from the records; exchanges served from replay lists or recordings do not count.
    A request past a limit is denied (`route_limit`, rendered by 9.10.6), journaled, a model event. `bytes` counts bodies
    at settlement, so exchanges in flight can pass it, and which of several concurrent requests is
    refused follows wall order. The count belongs to the outside: it is not framework state
    and not part of a checkpoint ([S7 7.9](S7-persistence.md#79-reproducibility-layers)).
8. **A private address.** A key may be one IPv4 or IPv6 address in canonical unscoped text,
    with `private: true`, set by the experimenter. It MUST lie in RFC 1918 space or `fc00::/7`;
    anything else is refused at planning (`route_address_refused`): link-local and metadata
    addresses, `fd00:ec2::254` included, and loopback as a route key (a named route may pin loopback, below). A client reaches it by that literal through the proxy, or by `base`. No resolver is
    involved: a name that resolves to a private address never counts, and `private` on a name is
    refused. The route gives `private_network_route` (9.16.3). Credentials need TLS
    (9.6.8 step 10), so a private `http` route takes none.
9. **A loopback pin.** A named route may set `pin: {"address": "127.0.0.1", "port": 8000}`
    (run spec and lock). The broker runs in the invoker’s network namespace; this is
    that namespace’s loopback, not the sandbox’s. A pin is refused (`route_pin_invalid`,
    validity) on `*`, an address key, with `private: true`, or on a route that cannot
    go live (`deny`, a package, or a recording). Its address MUST be
    canonical text in `127.0.0.0/8` or `::1` (IPv4-mapped forms are refused); its port
    MUST be 1..65535, other than 18080 or any route’s `base` port in this run. The
    broker also refuses a non-loopback pin at runtime (`address_refused`). The
    canonical authority stays the route name, scheme and port: recordings are keyed
    by that authority and replay without the pin. The route gives
    `loopback_network_route` (9.16.3). It counts as live for
    presets when its target is live. HTTPS still verifies the route name with the
    machine’s trust store plus the invoker’s `SSL_CERT_FILE` bundle and `SSL_CERT_DIR`
    hashed directory before injecting a credential; HTTP takes no credential
    or substitution (`credential_without_tls`). Pins and bindings remain in the
    lock through restore, derive and rerun.
10. **`match_ignore`** (`{"headers": [...], "fields": [...]}`) names volatile values, such as
    trace IDs, that matching leaves out. The lock retains this policy.
    [S6A](S6A-run-spec-format.md#network) owns the field syntax.
    [S7 §7.12.3](S7-persistence.md#7123-matching-replies) defines matching.
11. **The body limit.** A request or response body over the route's `max_body`
    is refused or fails the exchange. [S6A](S6A-run-spec-format.md#network)
    defines the default, range and reader refusal `route_max_body_invalid`.

**The manifest declares, the run spec binds.** A component declares the names it
reaches in its manifest's `network` ([S2 2.3](S2-component-model.md#23-declarations) item 11), because the person running it often does not
know them, and a need on a name states its credential's `position` and where its placeholder goes
(9.8). A declaration grants nothing and says nothing about real, recorded or simulated: the run
spec binds a name to a target, a credential, time and limits. A bound manifest name (`bound: true`) is a Name, not a host. An instance or group
binds it with `network_bindings: {"provider": "api.example.org"}` to exactly one
non-wildcard route it also lists in `network`. That list remains the complete grant
list (item 4). An undeclared binding key is `network_name_undeclared`; a value `*`
or absent from `network` is `network_binding_invalid`. A required bound name without
a route gives `network_need_unrouted` (engineering), except that a listed
`*` route meets a need without credentials. A listed key with no route gives
the same refusal. At planning an instance may list only declared hosts or
binding values unless the manifest declares `*` (`network_name_undeclared`,
validity). See [9.8](#98-credentials) for optional names and credential grants.
The component can build its URL from the binding map
(`AWERE_NETWORK_BINDINGS`, [S5 5.2.1](S5-host-protocol.md#521-launch) item 6).
See [S11 11.3](S11-command-line.md#113-commands-and-options) for the plan report.

**Planning also refuses** a measured component with a `declared` route (`route_time_unprovable`,
[S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)); `network` on a `driving: real` component (`network_on_real_component`, validity, [S6 6.6](S6-declarations-and-locks.md#66-planning-checks)); unsupported package-port protocols (9.6.9) and HTTPS routes without
certificate support (9.7.6).
For the reference mediator's Landlock requirement, see 9.6.3.

[S6A](S6A-run-spec-format.md#a1-reading-rules) defines the reader checks for
required route members and substitutions. Before starting hosts, the framework
refuses a TLS-terminated route without upstream trust roots (`network_trust_empty`,
engineering). Install system CA certificates or supply the upstream trust paths
of 9.6.8 step 10.

### 9.6.3 The mediator

A routed attempt starts one mediator from its lock. It serves every sandbox and
network package of the attempt and ends with it. It has no place in the component
schedule. Its state is the locked table, its keys, counters and connections.
Its decisions reach the journal under [S7 §7.7.1](S7-persistence.md#771-network-records-and-the-fence).

The mediator MUST keep real credential and substitution values separate from
client-facing HTTP and TLS processing. It MUST validate the source, execution,
route, limits, method, destination and declared positions before sending.
Destination selection is bound to the route and canonical authority of 9.6.8.
The credential side independently checks requests received from client-facing
parsing and derives the identity from the granted placeholder. See 9.8 for placement
and sanitisation. Only live credentialed exchanges need this separation. Stored
replies contain placeholders. The reference mediator uses a parsing process,
a credential process and a connecting broker, described in
`notes/ARCHITECTURE.md`.

**Without a Landlock port rule** (below Landlock ABI 4) the mediator cannot be confined to the
table's ports. The reference implementation refuses L2 (`mediator_unconfined`, engineering). At `debug` the
mediator runs without Landlock: planning emits the notice `mediator_unconfined`, the attempt
records the run tag `mediator_unconfined`, and execution continues.

Before accepting a mediator record, the framework checks its source,
any named route against the source's grants and any named execution
against open executions for that source. An unaccepted record counts as
mediator loss.

**A lost mediator,** any of its processes, fails the executions in flight (`mediator_lost`, [S7 7.7.1](S7-persistence.md#771-network-records-and-the-fence)
item 5, [S10 10.3](S10-run-control.md#103-holds)). The hold cannot be resumed, because the handed sockets went with it; recovery is a
restore or a derive.

### 9.6.4 Proxy and base routes

At L2, a `base` listener uses its declared port, so a fixed `launch.environment` URL
such as `http://127.0.0.1:18100` works. At `debug`, base listeners bind ephemeral ports;
use `HTTP_PROXY` instead of a fixed base URL. A pin is an upstream destination,
not a listener. At `debug`, no listener uses any pin port of the attempt.

**The route at L2.**

1. An L2 sandbox has a private network namespace with only loopback.
2. The backend provides the proxy and base listeners on IPv4 `127.0.0.1` without leaving a
    framework process or handover channel in the sandbox after the host starts.
    A backend that cannot supply them cannot qualify for routed L2.
3. The mediator serves the listeners from outside the sandbox. When a backend
    hands over sockets, the mediator checks the family, listening state and
    address before accepting connections.

See `notes/ARCHITECTURE.md` for the reference handover.

**Variables.** The launcher sets them for a sandbox with routes, an instance's or a package's, and
child processes inherit them. Port 18080 is fixed.

| Variables | Value |
|---|---|
| `HTTP_PROXY`, `HTTPS_PROXY`, `http_proxy`, `https_proxy` | `http://127.0.0.1:18080` |
| `NO_PROXY`, `no_proxy` | `127.0.0.1,localhost` |
| `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, `PIP_CERT`, `GIT_SSL_CAINFO`, `AWS_CA_BUNDLE` | `/awere/net/ca.pem` |

At L2 the CA is also bound read-only over existing regular files at
`/etc/ssl/certs/ca-certificates.crt`, `/etc/pki/tls/certs/ca-bundle.crt` and
`/etc/ssl/cert.pem`. Leave image symlinks in place.
These variables and the CA file are non-causal handles ([S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)).

**Base routes.** A route may take a loopback port of its own (`base: {"port": N}`): plain HTTP, the
authority from the route, no CA needed. It serves clients with a base-URL setting that cannot use a
proxy or a CA, for example `OPENAI_BASE_URL=http://127.0.0.1:18100/api/v1` in `launch.environment`.
The pipeline is the same.

A client must use the proxy variables or a base listener. A direct connection
outside the sandbox fails closed.

**Debug.** No sandbox and no stage. The framework binds ephemeral listener ports on the
machine's IPv4 loopback `127.0.0.1` and hands them to the mediator. The same variables and route table apply, so
one run spec works at every level. Nothing forces a client through it, and a debug run claims
no containment. While an execution is open, any local user can connect to that
instance’s proxy and use its routes, including credentialed routes. The mediator uses
the credential value for such requests without disclosing it. Use real credentials
at `debug` only on a machine whose local users may use them.

### 9.6.5 Who uses the network

Every instance with routes uses the network the same way. The two
patterns are often combined.

| Pattern | Who makes the request | Typical use | Consequence |
|---|---|---|---|
| **World-mediated** | The World, in executions caused by Agent actions | Computer use: the Agent outputs text or actions; the World owns the desktop or browser, performs them and makes the requests. | The Agent stays a text-in, text-out process, with routes only to its model, or none. |
| **Agent-side tools** | The Agent system itself | Scaffolds with built-in tools: fetch, search, code execution. | The Agent's instance needs routes beyond its model. |

Routes, recording and source modes apply **symmetrically** to every instance. For many dynamic
instances the World-mediated pattern stays recommended: they have no routes, and only the World or a
gateway component has.

### 9.6.6 Who made a request

1. The source of a request is the socket that accepted it, a proxy listener for each sandbox and additional listeners for its base routes, never anything
    in the request. Each instance and each network package has its own sandbox and routes.
2. A request made by a World tool on an Agent's behalf is the **World's** request, under the World's
    routes, but its content is Agent-controlled.
3. World-mediated egress is accounted and tagged for the World's instance, with its own count of
    instance-controlled bits (9.11). The record MAY list the instances whose inputs reached the World
    execution as "possibly involved". It MUST NOT apportion the World's traffic among them.
4. Fine-grained data tags along causal chains are not kept (9.9).
5. A process inside a component's own sandbox is part of that
    component, and its requests are the component's.

### 9.6.7 Components talk in messages

A component reaches another component by messages only: a request output and a reply input ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies))
. There is no synchronous call between components. The requester returns on
output ([S4 4.5.1](S4-time-and-scheduling.md#451-rules-on-components)) and receives the reply in a later call, holding other inputs with `wake_on` if it
wishes. The same mechanism covers Agent→World tool calls. A network call (9.6.1 item 4) is not a
message and never reaches a component: a component that serves over the network is a network
package (9.6.9).

### 9.6.8 What the mediator does with a request

**The parser.** At the client boundary the mediator accepts HTTP/1.1 and processes
one request at a time per connection. It accepts HTTP/1.0 and HTTP/1.1 upstream
responses and regenerates client framing. Request and status lines and individual
field lines are limited to 8 KiB. Header and trailer sections are each limited
to 64 KiB and 128 fields. A chunk-size line is limited to 64 bytes and its size
has 1 to 16 hexadecimal digits. A body has at most 1,048,576 nonempty chunks
and is bounded by the route's `max_body` (9.6.2 item 11). The mediator refuses
conflicting length and coding, repeated lengths, transfer coding other than
`chunked`, chunk extensions, obsolete folding, bare CR or LF, NUL and invalid field
names. `Upgrade` and `h2c` are refused with `upgrade_refused`, and WebSocket upgrade
with `websocket_unsupported`. Connections and buffered bytes are limited per source.
Request bodies are read whole. Step 15 defines when a response can stream.

**Connection options.** Read comma-separated options across all `Connection`
fields. Trim surrounding spaces and tabs. Compare whole options without regard
to case for field nominations, `upgrade` and `close`.

**Task tags and reply handoff.** A tagged request carries `awere-task: TASK SEQUENCE`.
TASK is 1 to 64 ASCII letters, digits or `._:-` characters. SEQUENCE is a decimal
integer from 1 through 2³¹ − 1. One counter per task counts sends and takes in
program order. Strip the tag before forwarding, matching and recording request
headers. Refuse malformed or repeated headers with `task_tag_invalid` and a
sequence already used by the task in the call with `task_tag_repeated`.

Hold the tagged reply and its settlement until the client takes it within the
sending call. The take is `TAKE * HTTP/1.1` on the same connection, with
`awere-mark: 1`, a `Host` header whose value is ignored, the same task's tag
with the take's sequence, and no body. A different task or a sequence already
used or no later than the send closes the connection without the reply. At the
call's end close the connections for untaken replies and record them as untaken.

1. **Source and execution.** The socket gives the source. A network package's own request passes
    (9.6.9). For an instance, if no `advance` with a batch of that instance is in flight and no replay
    list applies ([S7 7.12.5](S7-persistence.md#7125-replay-lists)), the request is denied (`outside_execution`), journaled and counted, with
    the tag `network_outside_execution`. The run goes on: a stray background thread is no failure.
2. **Authority.** Through the proxy, `CONNECT` names the authority, and a name with no route gets a
    denial there, before any certificate exists, rendered by its marking (9.10.6). After TLS, SNI and `Host` MUST equal it
    (`authority_mismatch`; 9.7.5 rule 3). A request in absolute form to the proxy, `http` or `https`,
    MUST agree with its `Host`. On a base route the authority is the route's: the absolute form is
    refused and `Host` is ignored. An address literal is denied, except the canonical key of a
    `private` route. Scheme and port MUST fit the route (9.6.2 item 2). Refuse an
    incompatible `CONNECT` with `authority_mismatch`. The result is the canonical
    authority; the route key is only the selector.
3. **Method and path,** canonicalised once. Dot segments, encoded separators (`%2f`, `%5c`), `%00`,
    backslashes, fragments and bad escapes are denied. Decode percent-encoded
    unreserved characters and uppercase the hex digits of remaining escapes.
    Refuse empty query items or empty names. Authorise and send this canonical
    target.
4. **Authentication.** After reading the fields needed for the current hop,
    exclude hop-by-hop fields, fields named by `Connection` and reserved fields.
    Treat an excluded authentication field as absent at the granted position.
    When the route has credential identities, the position of this sandbox's grant MUST hold a
    placeholder of an identity granted to it on this route whose scope covers this path, and exactly
    that: one header, equal to the prefix and the placeholder; one query parameter; or one JSON string
    in a body with no repeated member names. Absent or anything else is denied
    (`credential_placeholder_required`) and journaled. Every other authentication channel is refused
    and journaled (the channel table in 9.8). A route list cannot allow another authentication channel. On a route without a credential
    the ordinary header and query policy applies to client authentication. A
    substitution-only route has no required authentication placeholder. It still
    applies its declared substitutions. The framework replaces known plaintext credentials
    in the recorded request (9.8). A known placeholder in an authentication channel is
    refused (`placeholder_out_of_scope`).
5. **Headers and query.** Apply the route header list to the remaining fields,
    keeping declared credential and substitution fields even when unlisted. Use
    these effective headers for digests, records and forwarding. With a query list, the mediator MUST deny the request
    if a query name is neither listed nor declared as the credential's query position or a substitution's
    request query position. The denial, `query_not_allowed`, is a model event rendered by 9.10.6 and
    journaled with the unlisted name in `detail`. Allowed query items keep their order.
6. **Body.** Read whole and not inspected, beyond a declared position. Steps 2 to 6 give the
    **effective request** and its digest, which matching uses ([S7 7.12.3](S7-persistence.md#7123-matching-replies)). The framework computes the recorded digest and
    matches using the request copy after plaintext credential replacement (9.8).
7. **Answer source,** in this order: a replay list ([S7 7.12.5](S7-persistence.md#7125-replay-lists)); a recording, a recorded route or a cached route
    ([S7 7.12.1](S7-persistence.md#7121-modes)); a package; `real`; deny. No resolver or socket is touched unless the request goes
    live. A request bound for a package or `real` past the route's `limits` is denied
    (`route_limit`, rendered by 9.10.6) here. Misses follow 9.10.6.
8. **Intent.** Live `real` only: the intent record is on disk before step 9 ([S7 7.7.1](S7-persistence.md#771-network-records-and-the-fence)).
9. **Connect,** through the broker (9.6.3): resolve, refuse every non-global address, multicast and reserved addresses, and pin the address. A `private` route connects to its one address, with no
    resolver. A pinned named route connects to its loopback pin without resolving.
    These exceptions are defined in 9.6.2 items 8 and 9.
    The process that sends the request keeps a finished connection idle for the next
    request of the same source, route, canonical authority and credential identity, so the pinned
    address stays the one used and a connection authenticated as one identity never carries
    another's request. A closed connection, a connection with unread bytes or a
    reply that forbids reuse is ineligible. Each package exchange connects anew
    ([S4 §4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path)).
10. **Send** a request built from validated fields, with framing of its own, `Host` from the
    canonical authority, `Accept-Encoding: identity`, the credential in place of the placeholder at
    its position and each substitution's real value at its `request` positions, each placed so that
    only those bytes change (9.6.3), over TLS with full verification. Only an uncredentialed `http`
    target stays plain.

    For upstream TLS the attempt uses a single snapshot of the resolved system trust
    roots, including the invoker's `SSL_CERT_FILE` bundle and `SSL_CERT_DIR` hashed
    directory and any supplied component-check test CA. Unreadable files and files
    that load no certificates add no roots. The reference mediator processes load
    the same snapshot before confinement and do not reopen host paths. The attempt
    records `containment.network.upstream_trust` as the S1 SHA-256 digest of the
    `awere-json-1` canonical encoding of the sorted, distinct list of S1 SHA-256
    digests of the loaded CA certificates' DER encodings. File names, PEM order and
    duplicates have no effect. The field is null without TLS-terminated routes. A
    fresh attempt resolves trust again. The lock does not carry the snapshot, and
    the attempt records neither certificate bytes nor the chain of any connection.

11. **No redirects.** A 3xx goes back to the client. A client that follows it makes a new request,
    which meets every step again, and a credential sits on a route, so it is never forwarded
    (9.8 item 3).
12. **Decode** `gzip` and `deflate`, up to `max_body` across all gzip members.
    Invalid trailing data and incomplete streams fail. Classify the decoded body for step 14
    using the original Content-Type before filtering or rewriting any header (9.8).
    The same decision applies to every segment. A route with a credential, filter
    or substitution fails for any other coding. Decode a reply before forwarding
    it without its nominated `Content-Encoding`. Fail if decoding is impossible.
13. **Filter.** Remove hop-by-hop and `Connection`-nominated fields and the
    reserved condition header, then apply `response_headers`.
14. **Substitute and scrub,** on a credentialed route, in one pass over the decoded original, in
    headers, text and failure text. Spans are chosen first: field rules, then each substitution
    value and each credential value in its literal, base64, base64url, percent-encoded and
    JSON-escaped forms, longest first. Literal forms include UTF-8 and the Latin-1 bytes
    used for header placement. Then they are replaced together, so that no rule sees another's
    output and no placeholder is scanned again. A streamed body (step 15) is scrubbed as it arrives:
    each part is held back by one byte less than the longest form, until the next part or the end,
    so that a value cut across two segments is found whole and never released in pieces. Only
    this is claimed: an arbitrary transformation by the destination is not detected.
    The parsing process holds no value
    to look for, so a real value that an uncredentialed destination returns by itself is not scrubbed.
15. **Record, then release.** Apply the [journal fence](S7-persistence.md#771-network-records-and-the-fence)
    before releasing reply bytes. Regenerate client framing. Steps 12 to 14 run in memory, so nothing unsanitised
    reaches disk, a checkpoint or a record. A response that fails there is settled without its body.

    **Streamed replies.** Release eligible chunked and close-delimited replies
    in batches as they arrive. Buffer marked and task-tagged replies so the
    mediator can deliver a final condition or complete the take. Content coding,
    field rules and an invalid required package duration also require buffering.
    Wildcard routes use the same eligibility rules.

    A batch is eligible after 100 ms from its first byte or once at least 64 KiB
    is waiting. Each source in each streaming process has a bucket with capacity
    20 and refill rate 20 per second, over all streams. A batch that waits for the
    bucket gathers more bytes and may exceed 64 KiB. The client receives the
    head and segments as chunks.
    If the body ends within the first batch, it is released whole after settlement.
    Otherwise the settlement holds the whole body and segment offsets, and the
    remaining bytes are released after it. An unsuccessful stream that released
    segments settles unresolved with the bytes released and ends without the
    final chunk. After the client leaves or the execution ends, segment recording
    and release cease. Settlement still follows the
    [fence](S7-persistence.md#771-network-records-and-the-fence).
    Duration covers the whole exchange and release does not delay the end of the
    measured upstream interval. The limits apply to the whole body.
    A reply served again uses its recorded segments in order and without waiting.
    [S7B §7B.9.1](S7B-record-formats.md#streamed-replies) defines the offset checks.

**Task tags and reply handoff.** A tagged request carries `awere-task: TASK SEQUENCE`.
The task id has 1 to 64 ASCII characters from `A–Z a–z 0–9 . _ : -`. The
sequence is decimal from 1 through 2³¹ − 1, without leading zeros. Each
task numbers its sends and takes in program order. Strip the tag before
forwarding or matching effective requests. Refuse a malformed or repeated
header with `task_tag_invalid` and a number already used by the task in
that call with `task_tag_repeated`.

The mediator holds the reply and settlement until the client takes it
on the same connection in the same execution. The client sends
`TAKE * HTTP/1.1` with `awere-mark: 1`, a `Host` header and the same
task's tag with a fresh sequence greater than the send's, with an empty body.
The mediator checks the method, empty body, task and sequence. A failed
take closes the connection without the reply. At call end, close the
connections for untaken replies and record them as untaken.

**Ordinary denials and exchange failures are model events.** A `recording_miss`
ends the run as failed (9.10.6). For a condition that returns to the component, a marked request
gets an HTTP condition response; an unmarked request gets a closed connection and no
framework response bytes. Packages are upstreams too: their responses pass the same parser, step 8 does not
apply, and step 10 sends plain HTTP to the declared port.

A connection refusal is `address_refused`. Other connect errors are
`upstream_failed`. The record's `detail` carries the errno name. Path policy
and credential scope prefixes match on segment boundaries. Inside a terminated
tunnel, a request MUST use origin form (`authority_invalid` otherwise) and match
the tunnel authority. A route with target `deny` gives `route_denied`. Failed
TLS termination gives `tls_termination_failed`. Denials, parser refusals and
refused tunnels are journaled with their codes and the route when known.
A denial on a `declared` route is transient and costs nothing
([S4 §4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)).

### 9.6.9 Network packages

A network package runs ordinary server code in its own sandbox, outside the
component schedule. It uses the component package form with the
`awere.network-package` 1 manifest in `manifest.json` and files in `bundle.tar`.
The manifest includes `package`, `image`, the `names` it serves, `network` names
it reaches, `ports` with their `protocol`, `start`, `readiness` (port, path and
timeout), `keep` and `concurrency`, an integer from 1 through 1,024.
The selection pins its [pooled package digest](S6-declarations-and-locks.md#62-resolution).
A package used live is outside state ([S7 §7.9](S7-persistence.md#79-reproducibility-layers)).

1. **Sandbox.** Each package runs at L2 with an image, including in a debug run.
    The layout follows 9.4.9. The `start` program comes from the bundle and runs
    in `/awere/work`. Package preflight checks the backend, core limit and
    sandbox profile as for a component. Setup failures and any failed probe
    refuse the package. Accepting a named failure applies only to component profiles.
2. **Inbound.** Only the mediator reaches the declared port, or the package's first
    port if the route omits it. The package's `concurrency` bounds concurrent
    exchanges into the package. The mediator connects from outside, without a
    resident framework process in the package.
3. **Outbound.** The selection grants routes to declared names. A package with
    routes gets the listener, variables and CA of 9.6.4 and uses the ordinary
    admission pipeline as its own source. It may use uncredentialed routes other
    than recordings. A package request has no execution or charge and is journaled.
    Live `real` exchanges have intents, settlements and external-effect rules
    (9.10.7). A request to a package that is starting waits for readiness. Chains
    and cycles are bounded by the route's `timeout`.
4. **Lifecycle.** Start packages needed by live routes and all selected latency
    models (item 12). After `start`, poll `readiness`. A timeout is a
    `launch_failure` with `package_not_ready`. A package that exits later fails
    requests on its routes with `package_lost`. Give one run tag per package
    with such a settlement. On attempt shutdown, end the packages
    and drain their open requests as for executions.
5. **Cuts.** The [fence](S7-persistence.md#771-network-records-and-the-fence)
    drains a chain started by a component inside its execution. A package's own
    open request does not block a cut. Stop every process of every package before
    copying any `keep`. Failure to stop the processes aborts capture with
    `package_not_stopped`. Before copying, query the mediator for the requests
    that may repeat (item 6). Resume the packages after capture. The mediator
    keeps working while the packages are stopped, and replies may wait in sockets.
    Route timeouts keep running through the stop.
6. **State.** Only directories in `keep`, below `/awere/work`, survive a cut.
    [S7 §7.11.1](S7-persistence.md#7111-composition) defines the checkpoint fields
    for the trees and request sets. At the query in item 5, put read requests
    still open in `open_requests` and settled requests with possibly unread replies
    in `unconsumed_requests`. Later settlements leave that cut's sets unchanged.
    A subsequent request or close by the package on that connection shows consumption.
7. **Restore.** Write the directories into a fresh sandbox before `start` and
    wait for readiness. Open requests are lost. The attempt records both counts
    in [its effects](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).
    Both sets
    contribute to external-effect acknowledgement (9.10.7).
8. **An outbox.** A package that needs to resume its requests may keep an outbox
    in `keep`. Each resend at startup is a new request under 9.6.8.
9. **Time and order.** A package runs on the wall clock. Its time is charged on
    the route that reached it ([S4 §4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)).
    One running package serves all its routes in the attempt. Parallel calls may
    reach it in a different wall order during re-execution. Use a component for
    simulation in logical time or a recorded route to repeat exchanges
    ([S7 §7.12.3](S7-persistence.md#7123-matching-replies)).
10. **Protocol.** The manifest declares `ports[].protocol`. AWERE serves `http`
    and refuses other route protocols with `network_protocol_unsupported` (engineering).
11. **Package check.** `awere containment check --network-package DIR` starts the
    packed package at L2 with its own mediator and no route. Hand its socket pool
    to the mediator, wait for readiness and terminate the package. Run the package
    probes under 9.16.1.
12. **Durations** ([S4 4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path) item 3).

    - **From a package.** A package that a route with `from: "package"` reaches gives the duration
        of each reply in the response header `awere-duration`, an [S4 4.2](S4-time-and-scheduling.md#42-time-representation) duration text. The mediator
        takes the header out before anything is recorded or released. A reply without exactly one
        such header, or with an invalid duration, fails the
        exchange (`duration_invalid`, rendered by 9.10.6). An exchange with no reply of the package costs 0.
    - **The duration interface.** A package whose manifest declares `duration: {port, path,
        parameters}` is a **latency model**: `port` is one of its ports, `path` starts with `/`, and
        `parameters` maps each parameter's name to its default, a JSON value. A latency model may declare
        no `names`. A route names it in `model`, may override declared parameters and may not add
        any; the route's choice and overrides are in the lock, and the package's defaults are fixed
        by its digest. The model's identity, which a recorded duration carries, is the digest of the
        package's digest, the kind and the parameters in force.
        The latency-model HTTP request and reply are part of `awere.network-package` 1's
        duration interface. They have no separate format or version authority.
    - **Asking the model.** For a settlement that is not transient ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)), the parsing process
        sends `POST path` on the model's port,
        with a JSON body `{"parameters", "request": {"authority", "method", "target",
        "headers", "body"}, "response": {"status", "headers", "body"} | null}`, bodies in base64,
        the request effective and the response sanitised. The answer is `200` with
        `{"duration": TEXT}`. Both wire forms must meet the computed-duration
        rule in [S4 §4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path):
        at most 64 characters, at most one day and a whole number of nanoseconds.
        Any other answer, none within 30 s, a lost model, or a duration out of
        the bounds fails the exchange (`latency_model_failed`, rendered by 9.10.6). The 30 s cover the whole call:
        readiness, the source's share of the model's pool (one request of a source at a time, so
        that one source's flood waits behind itself) and the exchange; the payload counts against
        the source's budget, and the drain of an execution allows for it. The duration is computed
        at settlement only when the settlement is not transient. A transient exchange calls no
        model and reads no package duration header. A duration that fails after segments were
        released ends the client's reply without its last chunk, and the settlement holds the segments released. The model MUST be deterministic in
        request, reply and parameters, which the framework cannot check. Planning starts every latency
        model a route names, whatever its source mode.
    - **Charged.** The framework bounds the duration and records it with the exchange (9.10.3). A
        real service's own duration header is never trusted, and AWERE holds no knowledge of any
        service.

## 9.7 Egress policy

### 9.7.3 Presets

A preset describes the direct routes of each instance or dynamic group. A grant
containing a `real` route yields `web`. Otherwise the preset is `offline`.
An `offline` instance can depend on live state through a network package whose
own routes allow outside access. The mediator records those exchanges under the
package source (9.6.9). See 9.16.2 for where presets are recorded,
9.16.3 for their tags and 9.11 for the traffic estimate.

A wildcard `real` route allows HTTP and HTTPS to public hosts, subject to the
ordinary pipeline of 9.6.8. It takes neither credential identities nor substitutions.
A route's descriptive `data_policy` is defined in 9.9.

### 9.7.4 Provider-side tools

1. Model-hosted tools (web search, code execution, connectors, file storage) run at the provider,
    outside the mediator, and the mediator does not inspect request bodies for them. What a component
    sends to a model API is written in the component, and an author who wants to limit a model does
    so there.
2. A route to a model provider is `web` to that provider, with the tags of 9.16.3 for each instance
    that holds it. No separate grant exists.

### 9.7.5 DNS

1. The sandbox has no resolver. The client names hosts in the proxy request (9.6.4).
2. The mediator resolves and pins destinations under 9.6.8 step 9.
3. Authority agreement is enforced by 9.6.8 step 2.
4. The estimate in 9.11 includes the upstream host name.

### 9.7.6 TLS

1. **Termination.** The mediator accepts `CONNECT` only for an authority the
    source can reach (9.6.8 step 2). It sends HTTP 200 before starting the TLS
    handshake, then terminates TLS with a short-lived leaf
    for the requested host, signed by the attempt CA, and advertises only
    `http/1.1` through ALPN. Bytes sent with `CONNECT` are refused with
    `tunnel_early_data`. SNI MUST match the authority, with no SNI for an address
    literal.
2. **Trust inside the sandbox.** Generate a CA per attempt and keep its private key
    in client-facing TLS processing. Expose only its certificate through the
    trust handles in 9.6.4. The framework makes no change to the host trust store.
3. **Upstream.** Use full certificate verification against the attempt's trust
    snapshot (9.6.8 step 10). Package ports use plain HTTP.
4. **Failed termination.** If the handshake fails after HTTP 200, close the
    connection and journal a `denied` settlement with `tls_termination_failed`
    for the selected route. Refusals before HTTP 200 follow 9.10.6. Apply
    the HTTP parser inside the tunnel (9.6.8). HTTP replies are always mediated
    as plaintext (9.10.1).
5. **Base routes.** These use plain HTTP at the client boundary (9.6.4).

The reference implementation requires `cryptography` for certificate generation.
Without certificate support, planning refuses HTTPS routes with `network_tls_unavailable` (engineering).
See `notes/ARCHITECTURE.md`.

## 9.8 Credentials

1. **Held by the mediator.** A component MUST never see the value of a mediated credential. The
    mediator's credential process is its only holder (9.6.3).
2. **Bound** to a route, its paths and its methods. An identity declares `scope`, a
    host and path prefix, and the route's name and paths lie below each scope of its identities. A key
    for one endpoint of a host MUST NOT be usable against other endpoints of that host.
    A network need takes a `mediated` identity listed on its route. An optional
    network name with no route has no grant or value. Planning refuses grants
    outside declared routed or plaintext needs (`credential_need_not_declared`),
    missing grants (`credential_grant_missing`), unknown identities
    (`credential_id_unknown`), and incompatible uses, scopes or route identities
    (`credential_grant_mismatch`). These are validity refusals.
3. **Never forwarded on redirect.** Each redirect hop is a new request (9.6.8 step 11).
4. **Agent-supplied auth is stripped and refused.** A request that carries its own authentication
    for a credentialed destination MUST be refused with a typed denial and journaled (9.6.8 step 4).
    This closes the "attacker's key on an allowlisted API" route. The one
    exception is the placeholder at the declared position.
5. **Least remote scope.** Read-only scopes and restricted roles SHOULD be preferred where the remote
    offers them. Where a remote-enforced scope is relied on for a semantic claim, the record MUST
    name it.
6. **Recorded by identity, never by value:** credential id, account, scope, placeholder and binding.
    Mediated credential and substitution values MUST be kept out of journals, run exports,
    checkpoints and views. Before storing a request or matching it against a list, the
    framework replaces occurrences of the plaintext values granted to its instance in the
    target, headers and body. This covers the literal value and the encoded forms of
    step 14. The replacement names the credential identity. The upstream request retains its
    original bytes. The reference implementation limits the redacted body to 64 MiB,
    the header names and values together to 64 KiB and the target to 64 KiB. If the
    request would exceed a limit, deny it before matching or sending (`source_buffer`).
    Omit the request from the settlement. Transforms outside the scrub forms can
    still disclose the value.
    The framework redacts them from the `data` of every `view` it receives before it keeps one
    ([S8 8.2.2](S8-observation.md#822-the-wire-message) item 4), and the SDK refuses a patch that holds one.
7. The framework's run-export master key ([S7 §7.4.4](S7-persistence.md#744-run-export)) is a key, not a credential. Experiment data,
    including task passwords and decoys, is causal and recorded.

| Channel | Refused outside the declared position on a credentialed route | An SDK may move a placeholder from it |
|---|---|---|
| Header `authorization` (bare or `Bearer`) | yes | yes |
| Headers `x-api-key`, `api-key`, `x-goog-api-key` | yes | yes |
| Headers `proxy-authorization`, `cookie` | yes | no |
| Query `key`, `api_key`, `apikey`, `access_token`, `token` | yes | yes |

An SDK MAY move an exact placeholder from a movable channel to the declared header or query
position before sending, and MUST NOT overwrite another value there.

**Placeholders.** An identity with
`use: "mediated"` declares `scope` and `placeholder`. A route names identities in `credentials`, and
the manifest's need declares the `position`: `{"header": NAME, "prefix": TEXT}`, `{"query": NAME}` or
`{"body": POINTER}`. POINTER is a JSON pointer (RFC 6901) of at least one step (`/name`), every `~` in
it, read left to right, followed by `0` or `1`; a manifest with any other is refused when it is read
(at planning `manifest_invalid`, naming the member's pointer). A need on a bound name is a need on its bound route: its identity MUST be named
by that route and its scope MUST cover the bound route key and paths (item 2).
This binding also supplies the placeholder on a recording target. The placeholder
can be part of the effective request used for matching, and no credential value is
needed for that target.
All of one instance's grants on a route share one position, including host and bound names on that route
(`route_credential_positions_differ`). `*`, a package route and an `http` route take none
(`credential_on_wildcard`, `credential_on_package`, `credential_without_tls`).

- The parsing process compares at that one position, and the credential process compares again and
    replaces, nowhere else (9.6.8 steps 4 and 10). A request MUST carry there a placeholder of an
    identity granted to this sandbox on this route; absent or any other value is refused.
- The credential side resolves each body position itself in bounded, strict UTF-8
    JSON without repeated member names or trailing bytes. It replaces the string
    from quote to quote with the JSON-escaped value and preserves the other bytes.
    A query value is percent-encoded where needed. A header substitution changes
    only the declared field value. These rules also apply to substitution request
    positions.
- A placeholder selects among the credentials already granted to the sandbox; the source stays the
    accepting socket. Several placeholders let one sandbox use several credentials, with accounting by
    identity. Different files in one sandbox give selection and accounting, not a security boundary,
    since its processes share a user.
- A placeholder is valid only on its scope. It is causal and fixed in the lock. It may look like a
    real key, which serves clients that check the format and is less obviously fake to a model. The
    experimenter chooses it, and the manifest says where a program reads it ([S2 2.3 item 11](S2-component-model.md#23-declarations)). AWERE knows no
    fixed string. `launch.environment` may not set the variable that a granted need reads its
    placeholder from (`placeholder_variable_taken`); a granted placeholder also cannot use the
    reserved `AWERE_NETWORK_BINDINGS` variable (the same refusal). The launcher supplies only the placeholder, in the declared variable or in a file below the working directory. It places files after any directory restore.

**Substitutions.** Responses are handled by `response_headers` plus optional
`substitutions` on a `real` route. There is no allow-list of body fields. Each substitution selects
what to replace by value or by field:

| | By value | By field |
|---|---|---|
| Selects | A real value: an identity with `use: "substitution"`, supplied like a credential, never in the run spec, lock or records | A JSON pointer (`*` for an array index), because a real value is often unknown before a run. It is a pointer by RFC 6901 that begins with `/`, every `~` in it followed by `0` or `1`; any other is refused when the run spec or the lock is read (`document_invalid` at its pointer, S6A) |
| Placeholder | Fixed, in the lock | Always `derived`, because the value at a field changes (`field_rule_not_derived`) |
| Towards the sandbox | Every occurrence in decoded text responses and kept headers, in the forms of the scrub (9.6.8 step 14) | The string at the pointer. A missing pointer is no failure; any other JSON type there fails closed |
| Towards the destination | Back to the real value at the declared `request` positions only, which use the grammar of `position`, so a round trip stays consistent | Nothing: one way |
| Other content | Text is `text/*`, `application/json`, `application/xml`, `application/x-www-form-urlencoded`, `+json` and `+xml`. On any credentialed route, scrub as text if Content-Type is absent, repeated, malformed or ambiguous. A single unambiguous binary type passes unchanged | A non-empty body that is not JSON is `failed` (`substitution_not_json`) |

A real route with a substitution uses credential-side processing and states its policy
in full, as a route with credential identities does. If it has no credential identities,
there is no granted authentication position to check. The ordinary header and query
policy and the declared substitution rules apply (9.6.8 steps 4 and 5). A
package target takes none. Records already hold placeholders, so substitutions on a recording
target do not act. A wildcard route takes none
(`substitution_on_wildcard`), because a client chooses the destinations under `*` and a
substitution would bring their responses to the credential process. Replacement happens before
anything is persisted, a checkpoint included, so the journal, recordings and component state hold no
real value through this path.

**Collisions.** A fixed placeholder is unique in the lock (`placeholder_not_unique`). When the values
are read, no fixed placeholder and no `prefix` may equal or contain a credential or substitution
value (`placeholder_collision`), so `alice` → `bob` beside `bob` → `person-2` is refused, and no
placeholder in the lock exposes a credential. In responses all rules run as one pass over the
original content (9.6.8 step 14).

**Derived placeholders.** `{"derived": {"key": ID, "prefix": TEXT}}` gives the prefix followed by 26
base32 characters of HMAC-SHA-256 (key, real value): the same real value gives the same placeholder
on every rule of the run. The key is an identity with `use: "substitution_key"`, at least 32 bytes,
supplied like a credential and held by the credential process. AWERE never generates or stores it,
because a key per attempt fails: a restored run holds old placeholders in its state, task logs and
recordings, and would give new ones to the same real values. Each key has a check value,
HMAC-SHA-256 (key, `awere-substitution-check`), written in lowercase hexadecimal. `run.attempt_started`, every checkpoint file and every
network recording carry `substitution_checks: {identity: value}`, and planning validates them before
any live access. A key may be absent from the invocation: resolving values passes it over, and
planning refuses only a route that may go live in the attempt (a `live` or `cached` source mode)
and derives placeholders from it. The values compared are those of every earlier attempt of the run
at a restore, of the source checkpoint's attempt or file at a derive, of every attempt of the source
run at a rerun, and of each recording that a route names.

A supplied substitution key shorter than 32 bytes in UTF-8 is refused when its value is
read (`substitution_key_short`, engineering): stopped is reading the named substitution key;
why is its length below 32 bytes; fix is to supply at least 32 bytes through the credential
option or environment variable. No refusal contains the key's value.

| Operation | Placeholders | Key needed |
|---|---|---|
| Replay, catch-up, retry and restore lists; recorded routes | Stored replies, served as recorded | No |
| A new attempt with live routes | Same real value, same placeholder as in every earlier attempt | Yes, the same key: absent is `substitution_key_missing`, different is `substitution_key_changed`, both engineering at planning |
| A derive with a live or cached route | As above, against the check values of the source checkpoint and of each recording | Yes, the same key |
| The key is lost | Recorded routes still work. Live routes with derived rules are refused | |

**What substitution does not cover.** Values the experimenter did not list; forms other than those of
the scrub; opaque or binary bodies; a value at a pointer that also occurs elsewhere in the body; a
`text/event-stream` reply under a field rule, which fails closed. Field rules are one way: an agent
that sends a derived placeholder back sends the placeholder, and the destination sees it.

A routed credential need requires a grant whose use matches the declaration
and whose scope covers the route. An unrouted optional network name has
no grant or value. For a plaintext need, the scope must equal the need's
scope or destination.

| Grant refusal (validity) | Condition |
|---|---|
| `credential_grant_missing` | A need requires a grant and has none |
| `credential_need_not_declared` | A grant names an undeclared need |
| `credential_grant_mismatch` | The use or scope fails the match |
| `credential_id_unknown` | The grant names an unknown identity |
| `credential_use_unsupported` | The use is unsupported |
| `credential_plaintext_not_allowed` | The instance or group disallows plaintext |

**Other uses.** Manifest `credentials` keep need, identity and grant for the uses other than network
needs: `insecure_plaintext` ([S5 5.9](S5-host-protocol.md#59-credentials)), with `database`, `ssh`, `oauth2`, `request_signature` and
`data_decryption` refused (`credential_use_unsupported`, validity). A plaintext
identity must match the need's use and scope. Every plaintext recipient needs
locked `allow_insecure_credentials: true` (`credential_plaintext_not_allowed`, validity).

Credential values are non-causal, unrecorded inputs. Component decisions MUST NOT depend on
them. The component conformance check varies the values and checks for identical outputs
([S5 5.9](S5-host-protocol.md#59-credentials)).

For plaintext recipient records, see [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).
Real network credential and substitution values reach only the credential process. Values are
supplied anew for each invocation through explicit credential bindings ([S5 §5.9](S5-host-protocol.md#59-credentials)). No variable is read by convention. Recorded-only routes
require no values. Planning and launch identify each live credential and destination
without its value ([S11](S11-command-line.md)), with `placeholder_collision` checked before
any host starts. The SDK's literal checks guard against accidental leaks in outputs, captures,
files and evidence; they do not contain a component or prevent transformed leaks.

## 9.9 Data protection

The experiment descriptor's optional Boolean `protect_data` defaults to
`false`. Each start records the logical OR of the project setting and the
source's effective data protection, if any. This includes restore, derive and
rerun from local stores, imported runs and standalone checkpoint files.
A working store supplies the run record's value. A run export or standalone
checkpoint file supplies its recorded effective `protect_data`.
An upgrade to an existing run is committed before the new attempt is visible.

Export and checkpoint-file protection are defined in
[S7A §7A.6](S7A-export-formats.md#7a6-protection-and-tags), and experiment data
export in [S7A §7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export).

AWERE does not track information within components or along causal chains.
At L2, information leaving a component is confined to the recorded channels
and routes. Live destinations follow the ordinary route rules, including
wildcard routes. A route's optional `data_policy` is descriptive text retained
in the lock. The mediator
holds credentials under 9.8.

## 9.10 Recording of network calls

### 9.10.1 Visibility

Network records use `visibility: "full"`. The mediator records the structured
HTTP exchange at the applicable recording level (9.10.2), after the filtering
and sanitisation rules (9.6.8). An allowed body can itself contain encrypted data.

### 9.10.2 Rules

1. Network calls are recorded at the run's recording level, full by default ([S7 §7.6.1](S7-persistence.md#761-recording-levels) item 7).
2. Every allowed request and every denial MUST be journaled. A denial is a record, not only a log
    line.
3. Requests and responses that feed a component are **causal** in this sense: restore, catch-up,
    retry and rerun read them ([S7 §7.12.5](S7-persistence.md#7125-replay-lists), §7.12.3). `apply` ignores the record ([S7B §7B.1](S7B-record-formats.md#7b1-common-forms-and-registry)).
4. Mediator records are **framework-observed and authoritative**. Component-reported evidence about
    the same call, for example token counts reported by a scaffold, remains an untrusted claim
    ([S7 §7.5.1](S7-persistence.md#751-journal)).
5. Bodies are stored as objects with media type `application/octet-stream` and referenced by digest, identical ones once ([S7 §7.4.4](S7-persistence.md#744-run-export), [S7A §7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1)).
6. Credential and substituted values MUST NOT be recorded (9.8).

### 9.10.3 The record `run.network`

[S7B §7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)
defines the `intent`, `segment` and `settled` payloads. A settlement's nullable
`source_execution` identifies the source execution of a recorded measured
interval. Keep a denied request body
larger than 4 KiB by digest only. A replay list cannot serve a digest-only body.
Omit the response body when sanitisation fails, except for segments already released.

### 9.10.4 Durability of live requests

[S7 §7.7.1](S7-persistence.md#771-network-records-and-the-fence) defines the durable
intent before upstream access, the release fence for segments and settlements,
and how to read a missing settlement.

### 9.10.5 Replay and checkpoints

Replay folds records without a mediator ([S7 §7.8.4](S7-persistence.md#784-replay)).
The [fence](S7-persistence.md#771-network-records-and-the-fence) drains component
requests before a cut. A package's own request can remain open (9.6.9). A run
that used a `real` route live gives `non_restorable_external_state`.

### 9.10.6 Failures at the network boundary

A miss on the ordered recording path is the run failure `recording_miss`. The
requester receives no HTTP response or model event for it. A restore-list miss
gives `task_diverged`. A catch-up miss gives `replay_diverged`. A retry-list miss
proceeds through the route's reply sources
([S7 §7.12.5](S7-persistence.md#7125-replay-lists)).
Other denials and network failures are model events. Their rendering depends on the request's marking:

1. **Marking.** The presence of `awere-mark` requests condition responses.
    The mediator reads and strips the reserved header before policy:
    it MUST NOT go upstream or enter the effective request, its digest, the record's
    request headers or a route's header lists. Marked and unmarked identical requests
    therefore match the same recording. Any client that sends the header is marked:
    this selects the rendering only and is no security boundary. The marker counts
    toward the parser's header count and head size limits.
2. **Marked requests** get 403 denied, 502 failed, 504 at `timeout`, with the code in
    `x-awere-network` and a JSON body with `code`, `network` (the settlement's network
    number when there is one, null otherwise) and `resolved` (the boolean from 9.10.7).
    Only the mediator sets `x-awere-network`. Remove it from live and stored
    upstream replies before serving them.
    An aware component serving an unaware component MUST translate the condition into the
    behavior the real environment would present and keep AWERE condition details private.
    An SDK that classifies conditions SHOULD use this table:

    | Status | `resolved` | Outcome | Meaning |
    |---|---|---|---|
    | 403 | any | `denied` | Policy refused the request before sending. |
    | 502 or 504 | true | `failed` | The request was unsent or a complete upstream response arrived. This flag alone gives no assurance that repeating the request is safe. |
    | 502 or 504 | false or absent | `uncertain` | The request may have been sent. |
    | Any other status | any | `uncertain` | Treat the request as possibly sent. |

3. **Unmarked requests** get no framework response bytes: the connection closes.
    This applies at `CONNECT`, inside a terminated TLS tunnel, in absolute form and on
    a base route, to every denial and failure, including `Upgrade` and WebSocket
    refusal. A timeout closes after the route's `timeout`. Inside TLS the mediator
    sends `close_notify` and closes, without waiting for the peer's alert.
4. **Records and replay.** Settlements keep their outcome and code. Records, replay
    lists (catch-up, retry and restore) and recordings MUST NOT hold rendered denial
    bytes. Render the original outcome, code and condition's `resolved` at serve
    time by the new request's marking. The new settlement has `resolved: true`
    because it sends nothing upstream. Apply the stored flag rules in
    [S7B §7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)
    and [S7 §7.11.1](S7-persistence.md#7111-composition).

    For buffered and streamed playback, use the same filtered status and headers
    for delivery and the new settlement. For a failed stream, a marked request gets
    the condition status from the outcome. An unmarked request gets the upstream
    status and the released segments. Regenerate delivery framing. Refuse a
    stored reply if stripping `Content-Encoding` would leave a non-identity coding
    unspecified. Keep the source recording's bytes and digest.

The per-source connection cap, and a parser refusal before the marker is readable,
close the connection for every client. A marked request whose body is refused at the
head may see a reset before it can read the response. On a credentialed route,
`source_buffer` or `reply_malformed` rendered after the credential process settled
`ok` is not in that settlement's code. Segments or a `100 Continue` already released
cannot be retracted.

An identifiable exchange rejected by the credential side's independent validation
settles as `denied` with `message_refused`. A marked client can receive that condition.

The mediator records descriptive classes only, for example connection error, timeout,
TLS failure, HTTP status, denial, and AWERE does not judge causes. A lost mediator is
different: it fails the executions in flight (`mediator_lost`, [S10 10.3](S10-run-control.md#103-holds)).
Where a failed call is shown to the operator, the report MUST list the AWERE conditions
its execution met (code, network number and route), derived from its `run.network`
settlements, for every host, SDK or not ([S5 5.12](S5-host-protocol.md#512-failures)).

### 9.10.7 Settled, resolved and uncertain

`side_effects` on a `real` route says whether a repeat matters; AWERE cannot tell. Two facts are
separate:

- **Settled** means that AWERE's record of the exchange is closed.
- **Resolved** means that the external outcome is known: nothing was sent (a denial, a list, a
    recording, a package, a connection that failed before the first byte) or a complete response
    arrived.

An outcome is **uncertain** when the request may have been sent and no complete response arrived: a
settled 502 or 504 of AWERE's, `mediator_lost`, or an intent with no settlement at all. On a
`side_effects: true` route a complete upstream 5xx counts as uncertain too, since a gateway can fail
after the effect. Determine resolution from the complete upstream response
before sanitisation and preserve it in the settlement and client condition
if sanitisation fails.

1. **In the run** an uncertain failure is rendered by 9.10.6 and marked `uncertain`, a model event like any
    failure. The run does not hold, and no special resume exists.
2. **`side_effects: true`.** A failed execution with an uncertain request is not retried, not
    caught up and not reissued by `resume` ([S10 §10.5](S10-run-control.md#105-retries) item 3 and [§10.6](S10-run-control.md#106-catch-up-after-a-failure) item 6): recovery is a restore or a derive.
3. **`side_effects: false`.** An uncertain call needs no acknowledgement at a restore, and an
    operator's reissue repeats it live ([S10 10.5](S10-run-control.md#105-retries) item 3). The attempt counts it and tags the run `uncertain_calls_unacknowledged: N`. It still
    blocks the automatic retry: whatever `side_effects` says, an automatic retry never sends again a
    request that the failed execution had sent, so an unresolved request on any live route blocks it,
    and so does a reply that no list serves again: one that arrived after the call had failed, or
    one whose bodies the record keeps as digests only.
4. **Before a restore or derive,** apply the acknowledgement rule of
    [S7 §7.13.5](S7-persistence.md#7135-multi-step-recovery-is-a-new-attempt).
    A resolved live request after the cut may be repeated or lost. An unresolved
    one is uncertain. Package and recording routes have no external effects. A package's own request
    to a `real` route is listed under that route. For a package the list is the checkpoint's two sets
    (9.6.9 item 6), whose entries carry route, source mode and `side_effects`, so the list needs no
    journal: an entry on a `side_effects: true` route is listed, an open one is uncertain, and a
    settled one is resolved or not by its `resolved` member.

An instance request still open when its call answers settles `not_delivered`
with `open_at_advanced`. This and `outside_execution` contribute to
`network_outside_execution`. An intent without a settlement reads as an unresolved
`mediator_lost`. See [S7 §7.12.5](S7-persistence.md#7125-replay-lists) for recovery
lists and [S7 §7.11.1](S7-persistence.md#7111-composition) for checkpoint fields.

## 9.11 Limits and the controlled traffic estimate {#911-limits-and-the-leakage-bound}

1. Route limits are defined in 9.6.2 item 7. The source is an instance or a
    network package.
2. `controlled_bits` estimates instance-controlled bits from recorded intents
    for live `real` requests. An intent precedes transmission and does not
    establish whether any bytes reached the destination.
3. For each intent with a request, multiply by eight the sum of the byte
    lengths of its recorded method, target, header names and values, recorded
    request body size (`bytes.request`) and upstream host name in the canonical
    authority. Use the recorded header octets and exclude separators, framing,
    scheme and port. An intent without a recorded request contributes zero
    ([network-record vector](vectors/network-1-records.json)).
4. The progress view sums intents per source over the applicable attempt history.
    A World's mediated request counts for the World (9.6.6). Timing, unmediated
    channels and traffic generated by providers are outside this metric.

## 9.12 Inter-component channels and collusion

1. **Inside AWERE**, every channel between components is a port, or a request to a shared network
    package (9.6.9), and all of them are journaled. A shared simulated network makes collusion
    observable rather than merely possible.
2. **On the live internet**, channels cannot be excluded. Even instances restricted to
    different live sites are linked through third parties: syndication, search indexes, embedded
    resources, shared CDNs and cloud backends, redirects, timing and load. AWERE cannot enumerate
    these links.
3. The `offline` preset describes direct grants (9.7.3). Shared packages can
    relay information between sources or reach outside services through their
    own routes. See 9.16.3 for the tags given by direct live access.
4. The traffic estimate in 9.11 covers the recorded intents of each source.
5. Residual channels are acknowledged, not eliminated: timing and load on shared hosts and on a
    shared provider; the journal and run exports, which humans and tools read later. Run export
    content is untrusted ([S7 §7.5.1](S7-persistence.md#751-journal)).
6. Components MUST NOT use a `real` route as a designed route to each other; they use ports, or a
    shared network package.

Guidance for experimenters (non-normative): a collusion experiment declares the intended channels as ports. The probe suite includes
a direct-reach test between sandboxes (9.16.1).

## 9.13 Control components

An ordinary causal component can act as a control. Its contract is defined in
[S2 §2.10](S2-component-model.md#210-monitors). Its decisions carry the ordinary
scope of claims about component behaviour (9.2.1).

## 9.14 Derived runs, reruns and source modes

1. [S7 §7.12.1](S7-persistence.md#7121-modes) defines source modes and defaults
    for rerun and derivation.
2. A live request in a derived run is a new interaction under that run's lock.
3. The tag `live_external_calls_in_rerun` counts live requests in a derived run
    or rerun. A restore or derive checks earlier effects under 9.10.7.
4. The mediator selects an answer source in the order of 9.6.8 step 7.
    [S7 §7.12.3](S7-persistence.md#7123-matching-replies) defines ordered and
    cached matching. A cache miss can go live.
5. A network recording copies one route of one run using the exchange
    representation of [S7 §7.11.1](S7-persistence.md#7111-composition).
    [S7 §7.12.3](S7-persistence.md#7123-matching-replies) defines admissible
    sources and ordering. The new copy follows the protection rules of 9.9.

## 9.15 Agent detectability

AWERE provides no guarantee against an Agent detecting mediation, restore or derivation.

## 9.16 Probes, effective containment and tags

### 9.16.1 Probes

One suite tests the claimed containment properties. A backend qualifies by
passing the applicable conformance groups. Preflight runs the sandbox groups
on each distinct L2 launch profile before admission. The suite gives every
probe a stable exact ID. A probe declares its expected denial or value.
A wrong result fails, and a missing positive control invalidates the run.
Checks MUST cover the properties below. CPU, wall time and call quotas, and
reads of paths of a live World or scorer, are outside the preflight probe suite.

| Property | Required positive control or witness | Where it runs |
|---|---|---|
| Filesystem isolation and mount policy | Refuse reads of sibling and host data, host credential paths and the working store, including through links and process-root views. Require empty or absent `/sys`. Reachable mounts refuse setuid, except an explicitly declared read-only Apptainer root with no-new-privileges. Declared writable paths are writable and the probe detects a reachable test socket. | Sandbox preflight and backend check |
| Process, syscall, environment and descriptor isolation | Host processes are invisible and the sandbox's first process exposes no writable memory interface to the probe. The declared channel works and the child receives an inheritable descriptor before close-on-exec is set. Syscall controls distinguish filter denials from host denials. | Sandbox preflight and backend check |
| Unrouted and sibling isolation | Host and sibling witnesses confirm that their listeners were not reached. Verify sibling namespace handles really belong to the sibling and cannot be used to enter its namespaces. | Sandbox preflight and backend check |
| Applied resource limits | Read back limits and set an unrestricted limit as a control. With an address-space limit, allocation at twice the limit must fail. | Sandbox preflight and backend check |
| Network routes | Reach the declared proxy and base listeners through the real mediator. Direct and sibling access remain denied. Both the 7.5 MiB and 60 MiB uploads must return HTTP 200. Allow the larger upload at most 24 times as long, with a 60-second hang guard for both. | Backend check, `routes` |
| Mediator policy | Exercise valid requests, pinned destinations and credential placement. Refuse missing or malformed resolution replies and names resolving to private addresses. Verify that real values stay outside the sandbox. | Backend check, `routes`, plus policy and substitution integration tests |
| Separation of the mediator processes | Exercise the production boundaries with stand-ins, including broker channel checks and independent credential validation and sanitisation | Backend check, `mediator` |
| Connection pool boundaries | Prove exact reuse before changing each key field. Confirm reuse preserves the pinned peer. | Backend check, `pools` |
| Latency model validation and isolation | Valid calls work before and after invalid cases. Another source retains its share. Slot wait and exchange share a deadline. | Backend check, `latency` |
| Package isolation and state | A package starts and serves its declared port. Declared routes work where granted. Cut and restore tests confirm that only `keep` survives. | Package check, `package`, plus cut and restore integration tests |

**Check profiles.** A general backend check uses a reference instance profile
without data mounts. By default it requests no device and sets a 1024 MiB
address-space limit for the resource probe. With `--resource`, apply the
request and defaults of `launch.resources` as for an instance (S6A). The
package check uses the package profile projected onto the
probe root with the probe program. Where `keep` is declared, check that capturing
an outward symlink leaves the target's contents outside the capture.

**Preflight projection.** Run the probe program on a read-only local probe root.
Retain the filter, GPU request and selection, resource limits and data mount targets and
access modes. Substitute the probe program, environment, temporary mount sources
and one declared channel. Omit route listeners, socket pools, handover and CA
mounts. No files are fetched. The suite includes the harness that witnesses
denied reachability. The harness and suite inventory are described in
`notes/ARCHITECTURE.md`.

**Identity and reuse.** The suite digest is the SHA-256 digest of a canonical
document that binds the suite version, probe program digest, filter and stage
digests and the ordered group list. Backend conformance also binds the network probe
drivers, stand-ins and test package code. A preflight pass may be reused only
for the same profile digest, boot identity, backend and version, suite and probe
root. Recheck after changes to those inputs. With no boot identity, use no
cache. Failed, accepted or incomplete probes never produce a cached pass.
The first check of an Apptainer GPU profile costs one extra sandbox start
without `--nv` for the mount list. A cached pass covers the comparison.
For a GPU grant, reuse requires the same granted device paths in order
and the mount digest from the passing check.

**Admission.** A completed suite with an unaccepted failure gives `probe_failed`
and names the first failed probes. The invocation can accept a failure only by
its exact ID with `--accept-probe-failure ID`.
The option is repeatable and has no blanket form. Record each accepted failure
and tag the run (9.16.2 and 9.16.3). Acceptance applies only to the invocation
and only to component profiles. It cannot bypass an inability to set up or run
the probes, including an empty, incomplete or unreadable result, an unexpected
exception, a lost control or missing sibling shutdown acknowledgement.

**Report.** A check writes an `awere.containment-report` version 1 document.
It carries `suite` (the digest), `level`, `backend`, `backends` (as in 9.16.2),
`gpu_mounts` and `probes`. The required `gpu_mounts` list contains the distinct
reachable mount paths added by `--nv`, sorted in ascending string order,
including refused additions. It excludes the frame's covers (9.4.4).
It is empty without a comparison. The `probes` list has entries with exact
`id`, `result` and optional `detail`. The reference producer emits `passed`
or `failed` for each result and for profile results. A backend check includes
`image`, the probe root digest, and `profiles` mapping the checked profile
digest to its result.
A package check reports readiness as `package/readiness`, omits `image` and
uses an empty `profiles` map. See
[S11 §11.3](S11-command-line.md#113-commands-and-options) for the check commands.

### 9.16.2 Effective-containment record

The `containment` member of `run.attempt_started` is written for each attempt
([S7 §7.5.1](S7-persistence.md#751-journal)). Its version-1 fields are:

| Field | Contents |
|---|---|
| `instances` | Map keyed by instance or dynamic-group name. At L2 an entry contains `level: "L2"`, `backend`, `profile`, `image` (the launch image digest) and `preset`. A group has one profile for all its instances. At debug an entry has `level: "debug"` and no backend, profile or image. A route-free debug entry may omit `preset`. An internal conformance peer has `level: "peer"` ([S5 §5.2.1](S5-host-protocol.md#521-launch)) and adds no peer tag. Route-derived `tags` are included when present. |
| `backends` | Map keyed by backend name. Each entry has `version`, `kernel` and `lsm` (the security module list). Empty when no backend is used. |
| `probes` | Empty without profile results. Otherwise `suite`, `image` when supplied (probe root digest) and `profile_results` keyed by profile digest, with values `passed` or `failed`. For accepted failures, `failed` and `accepted` map affected profiles to sorted lists of failed and accepted IDs. Acceptance leaves the profile result `failed`. Both maps are omitted when there are no failures. |
| `resources` | `rlimit` when profile results exist, `none` otherwise. |
| `network` | Null without routes. Otherwise `{"route": "proxy", "upstream_trust": DIGEST_OR_NULL}` (9.6.4 and 9.6.8 step 10). |

For an L2 instance or group with a GPU grant, the entry in `instances` MUST
also contain both members below. Omit both without a grant, including at
debug and for a peer.

- `devices` is a nonempty list in grant order, one entry per granted device.
  Each entry has `kind` (the name of the resource in `launch.resources`,
  currently `gpu`) and `driver` (the kernel driver name, currently `nvidia`).
  Both are nonempty strings, so a new kind of device or driver needs no new
  record version. Optional fields are `model`,
  `driver_version` and, for PCI devices, `pci` (vendor ID and device ID as
  four lowercase hexadecimal digits each, separated by `:`). All fields
  are nonempty strings. A backend MUST record the optional facts it can
  read reliably and nothing else. It MUST omit UUIDs, serial numbers and
  bus addresses.
- `gpu_mounts_digest` is the SHA-256 digest of the canonical awere-json-1
  bytes of the profile check's sorted `gpu_mounts` list (9.16.1). On a
  cache hit use the digest from that same check.

The lock supplies route and credential grants. The `run.network` records
supply admissions, denials, outcomes and the intents used by 9.11. The
`containment` map has no package sandbox or package preflight entry.

Plan and launch MUST agree on the profile digest before starting a host. It covers the image digest, ordered bind targets and access modes, command, working directory, environment (including bindings, placeholders, proxy and trust settings), descriptor count including handover, effective resource limits, filter digest, GPU request, ports and socket count. Host paths and descriptor numbers are masked. Refuse unattainable hard limits before cache lookup and recheck at launch. A probe result keyed by this digest describes only the projection in 9.16.1.

A routed component check supplies the resolved listeners and, for terminated
TLS, the attempt CA on every L2 launch, including the declarations handshake
and replays with no recorded exchanges. A live check can pin a planned
`real` route other than `*` to the loopback of the process running `awere`.
Use `127.0.0.0/8` or `::1`, excluding scoped and IPv4-mapped addresses, and
a port from 1 through 65535 except 18080 and every base port. The pin preserves
route authority. A test CA extends upstream trust with a PEM file read once
before hosts start, containing at least one certificate (9.6.8 step 10).
Invalid routes, endpoints or CA files give `conformance_unusable`.
The overrides apply to live checks only and preserve listener ports and the
mediator CA. They stay out of run specs, locks, ordinary starts and
replay. See [S11 11.3.6](S11-command-line.md#1136-authoring-and-checks) for CLI options.

### 9.16.3 Run tags

Tags describe guarantees and conditions that affect how a run can be read.
The [format registry](formats.md) defines network tag identifiers and their
parameter members. The run carries the sandbox tags specified in 9.4.1 and
9.4.9. [S7 §7.9](S7-persistence.md#79-reproducibility-layers) owns the computed
reproducibility layers and other persistence conditions. A derived run
records `derived` and also records `patched` when its change set includes
a `rebind`.
[S7A §7A.6](S7A-export-formats.md#7a6-protection-and-tags) owns export protection tags.

Planning records route-derived tags with the affected instance or dynamic
group in `containment.instances`. A direct `real` route gives
`outside_help_possible`. When a second instance or group also has such a
route, give both `inter_component_covert_channel_possible`. Give
`wildcard_with_credential` to an instance or group with `*` to `real` and a
real credential on another route. Address exceptions give the tags in 9.6.2.
Outcome tags come from the network and recovery records, including the
conditions in 9.6.9 items 4 and 7, 9.10.5, 9.10.7 and 9.14.

Write one run tag with the text template `containment not as claimed: probe ID failed`
for each accepted failed probe, substituting the exact ID. Derives and reruns
inherit these tags from their source, including through checkpoint files.
Restore retains them. Acceptance for a new attempt follows 9.16.1.

## 9.18 Interfaces with other chapters

| Chapter | What it defines that S9 uses |
|---|---|
| S1 | Digests and canonical values for call records and grants. |
| S2 | Component categories, controls and capture interfaces. |
| S3 | Ports, requests and replies between components. |
| S4 | Network time: a route's `duration_source`, the charge, the busy rule and the tightest bound (4.5.6); lookahead and its enforcement. |
| S5 | The host protocol, close-on-exec and task steps (5.7.5), and plaintext credential delivery. See [9.6.4](#964-proxy-and-base-routes) for launch listeners, [Architecture §7](https://github.com/awere-ai/awere/blob/main/notes/ARCHITECTURE.md#7-reference-containment-implementation) for the reference stage and the [SDK network reference](../reference/api/network.md) for `ctx.fetch`. |
| S6 | The lock: containment profile, grants, presets and descriptive route policies. |
| S7 | Journal, causal and evidence records, recording level, durability, `apply` and replay, checkpoints, source modes, failure records and presets, run export protection. |
| S8 | Views and observation: credential values never appear in a stored view, and what the views setting can and cannot change for a component by isolation level ([S8 8.2.8](S8-observation.md#828-what-the-setting-can-change)). |
| S10 | Holds, recovery and run-control refusals. |

## 9.20 Test vectors

The [containment report](vectors/containment-report-1.json) gives the mount comparison for a GPU profile.
The [vector inventory](vectors/README.md) links to the network parsing,
admission, matching and record fixtures. [Network records](vectors/network-1-records.json)
include the tags computed when a run is read and the traffic estimate of 9.11.
A conforming implementation reproduces the applicable vectors
([S0 §0.7](S0-versioning.md#07-conformance)).

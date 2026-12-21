# Glossary

## Agent { #agent }

An agent is a component that makes decisions and acts in the modeled environment.

[More in Components, ports and messages](components/index.md#worlds-and-agents)

## Attempt { #attempt }

An attempt is one execution of a run from its start or from a checkpoint.

The run summary lists its attempts, each with its own journal and lock. Restoring adds an
attempt under the same run id, and the earlier history counts up to the checkpoint that the new
attempt uses. Pausing and resuming keeps the current attempt.

[More in Runs, attempts and checkpoints](runs/index.md)

## Batch { #batch }

A batch is the set of inputs and timers due for one instance at one position on the logical clock.

AWERE hands the batch to the host in an `advance` call, and the Python SDK dispatches the items
to their handlers. AWERE orders simultaneous inputs before sending the batch, using the policy
for that receiver. The component consumes the whole batch and can save an item in its state if
it needs to act on it later.

[More in Logical time](time/index.md)

## Binding { #binding }

A binding is the run's choice of what to supply under a name that a component declares.

Set `data_bindings` or `network_bindings` on an instance or dynamic group, using the declared
name as the key. The same component can read different inputs or reach a different route in
another run without changing its code.

[More in Experimenter data](projects/install.md#experimenter-data)

## Bound data { #bound-data }

Bound data is a directory that the person setting up the run supplies for a component's declared data entry.

Use `data_bindings` to select an installed tree by name or digest, or to give a host path. AWERE
makes the selected files available at the entry's mount, which is enforced as read-only at L2. A
host path keeps the input on the host, so install the tree if you want to carry it with an
experiment export.

[More in Experimenter data](projects/install.md#experimenter-data)

## Carrier { #carrier }

A carrier is a plaintext file in an experiment export that may contain private information.

Carriers include package files, named run specs, change sets and attachments. Sealing the run
records leaves these files readable, so inspect them separately when deciding what to share.

[More in Data protection](reproducibility/data-protection.md)

## Change set { #change-set }

A change set is a document of edits to apply when starting from a checkpoint.

Pass it with `--changes` to `awere restore` or `awere derive`. A derive can change an instance's
configuration or edit pending inputs, so two runs can take different paths from the same saved
point. Restore accepts a narrower set of edits for continuing the same run, such as a compatible
repair to a component.

[More in Run specs and change sets](projects/run-specs.md)

## Checkpoint { #checkpoint }

A checkpoint is a saved cut of a run that holds AWERE's scheduling state and the captures of its live instances.

Set times in `options.checkpoints` or request a checkpoint on a live run. AWERE saves pending
messages and timers along with the component captures, so restore or derive can start with the
work that was still due. You can inspect a checkpoint with missing captures, but an instance
that needs a missing snapshot cannot be restored from it.

[More in Runs, attempts and checkpoints](runs/index.md)

## Component { #component }

A component is a unit of behavior with a manifest that says how AWERE can run it.

In the Python SDK the component is a class, and packing writes its declaration and code to a
package. An installed component takes its name from the project and the component, joined by a
dot as in `meeting.room`, and its version from the project. Several instances can use the same
component, each with its own configuration and state.

[More in Components, ports and messages](components/index.md)

## Configuration { #configuration }

Configuration is the set of settings an instance is given to do its work.

Set it under the instance's `config` in the run spec, where AWERE checks it against the
component's config schema before starting the run. The resolved configuration goes in the lock
and can be changed for a branch with `set_config`. A component's state is the memory it builds
as the run goes on.

[More in Schemas, constraints and config checks](components/schemas-and-config.md)

## Conformance { #conformance }

Conformance is how closely a component follows AWERE's contract in the situations a check exercises.

Run `awere component check` on a package or use `awere-sdk check` on a Python component. The
checks exercise declarations such as whether the component can capture its state and restore it.
A pass applies to the scenario tested, so use your own tests for the behavior your study depends
on.

[More in Choose and interpret conformance checks](../reference/conformance-checks.md)

## Connection { #connection }

A connection is a link that carries messages from one instance's output port to an input port.

Declare the endpoints in the run spec's `connections` with `from` and `to`, each naming an
instance and a port. AWERE checks the endpoints and their schemas when it plans the lock. Even
ports with the same name need a declared connection before messages can pass between them.

[More in Components, ports and messages](components/index.md)

## Containment { #containment }

Containment is the set of limits AWERE enforces on a program's access to files, processes and the network.

Choose an isolation level in the run spec and use `awere containment check` to see which
controls work on your machine. At L2 AWERE uses a sandbox and mediates network requests, so a
route grants specific access inside a wider set of restrictions. At `debug` the program runs
with your ordinary access to the machine.

[More in Sandbox and network](sandbox/index.md)

## Content root { #content-root }

A content root is the digest that identifies the contents of an export.

Look for `content_root` in the export or read summary output and pass it with `--expect-root` to
check that you have the intended file. Sealing a run again changes its content root even when it
preserves the trajectory. The trajectory digest answers a different question about the sequence
of messages and how the run ended.

[More in Export and import](reproducibility/export-and-import.md)

## Context { #context }

A context is the object the Python SDK gives a component to get information and act during a call.

Use the handler's `ctx` to read logical time at `ctx.now`, send messages or set timers. Use the
context provided for the current call, since an earlier context can no longer act once its call
has ended. Keep information for future calls in the component's state.

[More in Implement component handlers](components/component-handlers.md#use-the-context)

## Continuation { #continuation }

Continuation is the ability to start from a checkpoint and get the same future trajectory as an uninterrupted execution.

Look for the continuation layer in the `awere-verify` report. Its conditions include the fixed
inputs and deterministic behavior needed for re-execution, along with complete snapshots and the
other conditions checked for the run. The restore command can start a new attempt even when the
record cannot support the continuation claim.

[More in Reproducibility](reproducibility/index.md)

## Credential { #credential }

A credential is a value supplied from outside an experiment that grants access to an external resource.

The component declares a credential need, the run spec grants it a credential id, and you pass
the value with `--credential ID=ENV_VAR` when going live. For a mediated credential, the
component sends a placeholder and AWERE substitutes the real value on the outgoing request. The
value stays out of the run record.

[More in Routes and credentials](sandbox/routes-and-credentials.md)

## Cut { #cut }

A cut is a boundary in a run's history between work already applied and work still pending.

A checkpoint records a cut that includes enough scheduling state to know what remains to be
delivered. A cut requested during a run can leave instances at different logical times, while
still including the send of every message already received. The same boundary tells the reader
where a restored attempt takes over.

[More in Runs, attempts and checkpoints](runs/index.md)

## Data entry { #data-entry }

A data entry is a named directory that a component needs when it runs.

Declare it with `sdk.Data` in a Python component and read its path through the declared
attribute. A packaged entry supplies files from the package, and a bound entry can use files
chosen in the run spec. Changes to ordinary writable data entries are not carried forward at
restore, so use a snapshot directory for files that must survive a checkpoint.

[More in State and data](state/index.md#files-and-data)

## Data protection { #data-protection }

Data protection is the experiment setting that controls how private run data can be shared in exports.

Enable it with `awere init --protect-data` or the `protect_data` field in
`.awere/experiment.json`. Starts record the protection, and an export of protected run records
normally requires sealing with `--key ENV`. Local reads still expose the data, and an experiment
export can contain readable carriers such as saved run specs.

[More in Data protection](reproducibility/data-protection.md)

## Debug mode { #debug-mode }

Debug mode runs components as ordinary processes on your machine.

Choose it with `options.isolation` set to `debug` in the run spec. AWERE still schedules the run
and handles requests sent through its mediator, but the processes have your regular access to
local files and the network. The verifier takes that lack of containment into account when
evaluating a run's reproducibility claims.

[More in Sandbox and network](sandbox/index.md)

## Derive { #derive }

To derive is to start a new run at a checkpoint and record where it came from.

Use `awere derive` with the source run and a checkpoint, and pass a change set if you want to
vary the setup. The branch gets its own run id and an origin recording the source and edits. The
source run keeps its history, so several branches can be compared from the same saved point.

[More in Runs, attempts and checkpoints](runs/index.md)

## Deterministic { #deterministic }

A component is deterministic if the same configuration, state, inputs and timers give the same outputs.

Declare this with `deterministic = True` on a Python component and exercise it with a
conformance check. Keep any randomness the component uses under its own control, with its seed
in configuration or state. Even a deterministic component can take a different path if a live
service gives it a different reply.

[More in Reproducibility](reproducibility/index.md)

## Digest { #digest }

A digest is a SHA-256 fingerprint of content.

AWERE reports full digests as `sha256:<hex>`, for example for a lock, package or trajectory.
Compare digests of the same kind to check whether their covered content agrees. A short digest
printed for reading is a display aid, so use the full value when a command or document asks for
a digest.

[More in The lock](projects/lock.md)

## Draft { #draft }

A draft is a run spec or change set you edit as a regular file.

AWERE examples keep drafts in `drafts/`, and you can pass the file path directly to a run or
branch command to try it. Save a version by name when you want to refer to those bytes again
independently of subsequent edits to the file.

[More in Run specs and change sets](projects/run-specs.md)

## Duration source { #duration-source }

A duration source says how AWERE decides how much logical time an operation takes.

Look for `duration_source` on the component or route. A declared duration comes from the model
or route settings, while a measured duration uses elapsed time. The distinction matters for
reproducibility because the timing of a measured run can depend on the machine or the service.

[More in Logical time](time/index.md#durations)

## Dynamic group { #dynamic-group }

A dynamic group is a set of instances of one component whose membership can change during a run.

Declare it in `dynamic_instances` in the run spec, giving it a component, a manager and a
capacity. The group supplies the connections and other settings each new member starts with, and
the manager sends the messages that add or remove members.

[More in Dynamic instances](components/dynamic-instances.md)

## Evidence { #evidence }

Evidence is an observation a component records so you can examine it after or during a run.

In Python, write it with `ctx.evidence(...)` and read it with `awere read evidence`. The journal
records who wrote it and when, including evidence from failed calls and earlier attempts, so use
the attempt and execution when deciding what to count. Send a message instead when another
component needs that information to act.

[More in Evidence and the journal](evidence/index.md)

## Experiment { #experiment }

An experiment is the directory where you assemble the inputs and keep the results of a study.

Create it with `awere init`, which writes the descriptor at `.awere/experiment.json`. Use `-e
DIR` to select an experiment explicitly when working elsewhere. One experiment can hold releases
from several projects and many runs with different setups.

[More in Component projects and experiments](projects/index.md)

## Experiment export { #experiment-export }

An experiment export is a shareable file with an experiment's records, installed content and dependency inventory.

Write one with `awere export experiment -o FILE` and load it with `awere init TARGET --from
FILE`. It can carry the packages and schemas a recipient needs to work with the runs, along with
the saved run specs and change sets. Include data and attachments explicitly, and use the
inventory to see what the recipient still needs.

[More in Export and import](reproducibility/export-and-import.md#export-and-load-a-whole-experiment)

## Export { #export }

An export is a file AWERE writes to share a run, a checkpoint or an experiment.

Choose the corresponding `awere export` command and give the output path with `-o`. A run export
is enough to read its recorded results, while an experiment export can also carry the installed
packages and inputs needed to do further work.

[More in Export and import](reproducibility/export-and-import.md)

## Grade { #grade }

A grade is the highest level of conformance a component demonstrated in its checks.

Read the grade and next step in `awere component check` or `awere-sdk check` output. Recorded,
Continuable and Deterministic build on one another, and a skipped check cannot meet a grade
requirement. The grade belongs to the report for the component and scenario, while the
verifier's layers describe a whole run.

[More in Component grades](components/grades.md)

## Handler { #handler }

A handler is a component method the Python SDK calls for an input message or a timer.

Associate the method with the port or timer declaration on the component class. The SDK passes
in the current context and the input or timer event so the method can update state, emit outputs
or schedule later work. Initialization and restore have their own methods.

[More in Implement component handlers](components/component-handlers.md)

## Hold { #hold }

A hold is a pause in a run that records why it stopped making progress and what can be done.

Look for the reason and suggested fix in the live console or run records. Depending on the
cause, you can resume, stop, or use a checkpoint to start a new attempt after a repair. A hold
keeps committed work available while you decide.

[More in Failures and holds](runs/failures.md#holds)

## Host { #host }

A host is the process that runs an instance and speaks AWERE's host protocol on its behalf.

Its package declares the launch command in `host.command` in `manifest.json`. The host receives
lifecycle calls, passes inputs to the component and reports the results. The Python SDK supplies
a host for Python components, and a hand-written host lets other languages take part.

[More in Hand-written hosts](../reference/own-host.md)

## Image { #image }

An image supplies the operating system files, interpreter and installed libraries for a component's sandbox.

Declare it by manifest digest in the component's `image` field and inspect the local image store
with `awere list images`. AWERE uses the image as the process's filesystem environment at L2 and
mounts the component's bundle separately. Changing the package therefore does not require
rebuilding an image whose environment still fits.

[More in Images](sandbox/images.md)

## Input { #input }

An input is a message presented to a receiving instance on one of its input ports.

A Python handler receives an `sdk.Input` with the decoded `value`, the `sender` and the logical
times `stamp` and `effective`. The two times can differ when a message must wait before it takes
effect. AWERE considers all inputs in the batch consumed when the call commits.

[More in Implement component handlers](components/component-handlers.md#handlers)

## Instance { #instance }

An instance is one running copy of a component, with its own configuration and state.

Give each initial instance a name under `instances` in the run spec. Connections use those names
to address inputs and outputs, and the names also take part in the default ordering of
simultaneous inputs. Several instances can run the same package in separate host processes.

[More in Components, ports and messages](components/index.md)

## Journal { #journal }

A journal is the ordered record AWERE appends to during one attempt.

Use `awere read records` to inspect calls, committed results, evidence and other entries. The
records are linked by hashes so a reader can detect changes or missing entries. The trajectory
is assembled from the effective history, while the journals also keep the records of superseded
attempts.

[More in Evidence and the journal](evidence/index.md#the-journal)

## L2 { #l2 }

L2 is the isolation level at which AWERE runs components in sandboxes and mediates their network access.

Set `options.isolation` to `L2` and check your machine with `awere containment check`. Each
instance's environment comes from its image, with the mounts and routes its setup grants. If the
required isolation is unavailable, AWERE refuses the start instead of running the component with
weaker isolation.

[More in Sandbox and network](sandbox/index.md)

## Layer { #layer }

A layer is one of AWERE's three claims about what can be reproduced from a run.

The verifier reports replay, re-execution and continuation separately, with the conditions each
still needs. A record can support replay even though measured time or live requests prevent a
stronger claim. A conformance grade describes one component in a check and cannot establish
those conditions for a whole run.

[More in Reproducibility](reproducibility/index.md)

## Lineage { #lineage }

Lineage is the chain of runs and checkpoints from which a branch descends.

Read it with `awere read lineage`, which marks the chain as partial if a source is missing from
the experiment. Pass the source export to the verifier with `--source` to check the branch
against the parent's records.

[More in Read a run](evidence/read-a-run.md)

## Lock { #lock }

A lock is the resolved setup AWERE plans for execution, including the exact component packages, inputs and settings.

Use `awere run SPEC --plan --json` to inspect the whole lock before starting. Planning fills in
defaults and resolves installed names to digests, so later edits to the draft do not change the
recorded setup. A lock can name a live route, whose service may still give different replies.

[More in The lock](projects/lock.md)

## Logical time { #logical-time }

Logical time is the study's own clock, which measures when events take effect in the model.

You see it on messages, timers, checkpoints and evidence, expressed using the run's tick rate.
In a logical run using declared durations, ten simulated seconds can pass in much less or much
more than ten seconds on the machine. Measured durations can bring elapsed time into the logical
schedule.

[More in Logical time](time/index.md)

## Lookahead { #lookahead }

Lookahead is the minimum delay an instance promises before producing an output in response to an input.

Declare it with `lookahead` on the component class or in the manifest. The scheduler uses this
promise when deciding how far other instances can safely advance. A component with zero
lookahead may answer without advancing the tick, in which case a later microstep keeps the
answer after its cause.

[More in Logical time](time/index.md)

## Manager { #manager }

A manager is the instance authorized to add and remove members of a dynamic group.

Name it as the sole entry in the group's `managers` field and give it the group's management
connection. It sends requests using the built-in `awere.dynamic-instances` schema, and AWERE
applies the group's capacity and membership rules. Having one manager gives the requests one
defined order.

[More in Dynamic instances](components/dynamic-instances.md#the-group)

## Manifest { #manifest }

A manifest is the component's declaration of how to start it and what it provides and requires.

Read `manifest.json` in the package, which `awere-sdk pack` generates from the Python class. It
declares the host command, ports, config schema, timing and capabilities such as snapshot
support. AWERE locks the package by digest and checks the running host's declarations against
the manifest at startup.

[More in A component in full](components/component.md#declarations)

## Mediator { #mediator }

The mediator is the part of AWERE that handles network requests sent through an instance's routes.

Configure its behavior through the run spec's network routes and credential grants. It checks
each request against its route, forwards it or supplies a recorded reply, and records the
exchange at the selected recording level. At L2 the sandbox makes the mediator the instance's
path to the network.

[More in Sandbox and network](sandbox/index.md)

## Message { #message }

A message is a value an instance sends through a port for another instance to receive at a logical position.

In a Python handler, use `ctx.emit` for an ordinary output. AWERE checks the value against the
output port's schema and uses the lock's connections to decide where it goes. The run's network
requests follow routes instead of port connections.

[More in Components, ports and messages](components/index.md)

## Microstep { #microstep }

A microstep is an extra turn at the same tick that puts an immediate effect after its cause.

It is the second part of a position, following the time in ticks. An immediate reply to an input
at one microstep takes effect at the next microstep of that tick. A limit on microsteps at one
instant can stop a cycle of immediate messages from running indefinitely.

[More in Logical time](time/index.md)

## Network request { #network-request }

A network request is a call a component makes through AWERE to a service outside its port connections.

Bind the instance's declared name to a route and use `awere read network` to see the exchanges.
The route can forward the call to a provider or serve a matching reply from a recording. Its
duration source determines how the exchange is charged to logical time.

[More in Sandbox and network](sandbox/index.md)

## Origin { #origin }

An origin is the record of where a derived run started and what changed at the branch.

It identifies the source run and checkpoint and includes the branch's change set. The export
carries this origin so a reader can trace the branch and a verifier with the source export can
check its starting point.

[More in Runs, attempts and checkpoints](runs/index.md)

## Output { #output }

An output is a message an instance emits on one of its output ports.

Send an ordinary output with `ctx.emit` in Python and inspect committed outputs with
`awere read trajectory`. AWERE checks the value against the sender's port schema and uses the
connections to schedule an input for each receiver. One output can reach several instances.

[More in Components, ports and messages](components/index.md#ports-and-connections)

## Pack { #pack }

To pack is to turn a component project's source into packages that can be installed.

Use `awere-sdk pack` in a Python project to write a release under `build/` by default. It
generates component manifests, bundles the code and SDK runtime, and writes the project's schema
documents alongside the packages. Install the release in the experiment afterward so the planner
can resolve its components by name.

[More in Pack and release](projects/pack-and-release.md)

## Package { #package }

A package is the installable form of one component, with its manifest and bundled files.

It contains `manifest.json`, a bundle, and any packaged data or conformance scenario. AWERE
identifies the package by a digest of its contents, which also covers optional data and scenario
files when present. A release can carry several packages and the schema documents they need.

[More in Pack and release](projects/pack-and-release.md)

## Plan { #plan }

A plan is AWERE's checked, resolved setup for starting a run or an attempt.

Append `--plan` to the start command and use `--json` to get the full lock. Planning catches
errors such as an incompatible connection before anything starts. It launches no processes,
makes no network requests and writes no run files.

[More in The lock](projects/lock.md)

## Pool { #pool }

A pool is the experiment's collection of installed packages, schemas or data trees.

The directories `components/`, `schemas/` and `data/` under `.awere/` hold them, and install
commands populate them. The planner uses these local collections to resolve references and check
that the contents a lock needs are available.

[More in Component projects and experiments](projects/index.md)

## Port { #port }

A port is a named endpoint through which an instance sends or receives messages of a declared schema.

Declare it on the component and refer to it by instance and port name when making connections in
the run spec. The port's schema constrains messages and lets AWERE reject incompatible
connections during planning. A port can carry ordinary data, control messages, requests or
replies.

[More in Components, ports and messages](components/index.md)

## Position { #position }

A position is the pair of a tick on the logical clock and a microstep at that tick.

AWERE uses it in scheduling records to say when an event takes effect. It orders by tick first
and then by microstep, so two messages at the same logical time can still take effect in
different turns.

[More in Logical time](time/index.md#positions-and-batches)

## Project { #project }

A project is the source directory from which you build a release of components and schemas.

For the Python SDK the build settings live in `pyproject.toml`, and `awere-sdk pack` uses them
to name and version the release. A project can supply more than one experiment, and the
experiment that uses it can live elsewhere.

[More in Component projects and experiments](projects/index.md)

## Provider { #provider }

A provider is a service that answers a component's network requests, such as a language model API.

Choose the service through the instance's network binding and the route's destination. With a
live route, the service supplies new replies, which can vary across runs even when the component
and setup are the same. A recorded route uses past replies without calling that provider.

[More in Routes and credentials](sandbox/routes-and-credentials.md)

## Re-execution { #re-execution }

Re-execution is the ability to execute the setup from the beginning and get the same trajectory.

The verifier reports whether a run's records support this layer. Equal trajectories require the
same messages at the same logical positions, which in turn depends on deterministic components,
fixed inputs and the other conditions for the layer. The rerun command can start an execution
even if these conditions are missing.

[More in Reproducibility](reproducibility/index.md)

## Recorded replies { #recorded-replies }

Recorded replies are earlier answers AWERE can give to a component when its requests match the source recording.

Set the route's target to a recording in a run spec, or choose `--source ROUTE=recorded` where
the start command accepts a source selector. A recorded route stops on a miss, while a cache can
call the live service on a miss. The component still makes its requests during the new
execution.

[More in Record and reuse replies](sandbox/recorded-replies.md)

## Recording { #recording }

A recording is a collection of network exchanges from one route of a run.

Keep `options.recording.messages` set to `full` if you want to use that run as a reply source.
When selecting a recording in a run spec, give the full source run id and name the source route
if its key differs. Digest recording keeps fingerprints of messages instead of the payloads
needed to serve replies.

[More in Record and reuse replies](sandbox/recorded-replies.md)

## Refusal { #refusal }

A refusal is AWERE's explanation that it could not carry out the requested operation.

Look for what stopped, why and how to fix it in the command output, or use `--json` to read its
code and fields. For example, a refusal while planning gives you a chance to correct an invalid
setup before any components start. A failure during an attempt is recorded with the run.

[More in Failures and holds](runs/failures.md)

## Release { #release }

A release is a versioned directory that supplies component packages and schema documents for installation.

For a Python project, build it with `awere-sdk pack` and install the resulting directory with
`awere install`. The file `awere-release.json` names its contents, so an experiment can install
the components together with the schemas they use.

[More in Pack and release](projects/pack-and-release.md)

## Replay { #replay }

Replay is reconstruction of a run's recorded history by reading records without executing the components.

Read the journal with `awere read records` or check the replay layer with `awere-verify`. Replay
can check a record of live service calls, though a record made at digest recording level cannot
recover the omitted payloads. Serving recorded replies in a new run still executes the
components.

[More in Reproducibility](reproducibility/index.md)

## Rerun { #rerun }

To rerun is to start a fresh run from an earlier run's lock and seed.

Use `awere rerun` with the earlier run's id or name. It starts at the beginning and records the
earlier run as `rerun_of`. Real routes default to live access, so select recorded replies when
you need the earlier answers.

[More in Runs, attempts and checkpoints](runs/index.md)

## Restore { #restore }

To restore is to continue the same run from a checkpoint in a new attempt.

Use `awere restore RUN CHECKPOINT` to start new hosts with the checkpoint's snapshots and
pending messages and timers. Records from the old attempt after the cut remain readable, while
the trajectory follows the new attempt from that point.

[More in Runs, attempts and checkpoints](runs/index.md)

## Route { #route }

A route describes a service an instance may reach and how AWERE handles requests for it.

Define routes in the run spec's network section and bind each instance's declared network names
to them. A route can specify a live destination, limits and a credential grant, or select a
recording as its source of answers. At L2 the sandbox prevents an instance from bypassing the
mediator to reach a service directly.

[More in Routes and credentials](sandbox/routes-and-credentials.md)

## Run { #run }

A run is one execution of a study setup, including any later attempts that restore it.

Start one with `awere run` and read its result with `awere read summary`. A run keeps its id when
you restore it. Deriving or rerunning gives the new execution its own id.

[More in Runs, attempts and checkpoints](runs/index.md)

## Run export { #run-export }

A run export is a shareable file containing the records for one run within its declared coverage.

Write it with `awere export run RUN -o FILE` and read it with `awere read summary --path FILE`
or check it with `awere-verify`. It carries the lock, journals and checkpoints in scope, and
names component packages and images by digest. A recipient who wants to start another execution
needs those dependencies separately.

[More in Export and import](reproducibility/export-and-import.md#export)

## Run id { #run-id }

A run id is the unique identifier AWERE assigns to a run when it starts.

Find it with `awere list runs` or in the JSON output of `awere run`. It combines a UTC timestamp,
random characters and an optional name, which you can reuse for other runs. When a name matches
several runs, use the full id or an unambiguous prefix of it to select one.

[More in Checkpoints and source selection](../reference/cli/awere.md#checkpoints-and-source-selection)

## Run spec { #run-spec }

A run spec is the document that describes the setup you want for a fresh run.

Edit a JSON file with component references, instances and their configuration, connections and
options, then pass it to `awere run`. Planning resolves references and defaults into the lock,
which is the setup the execution actually uses. Use a change set to edit a setup at a
checkpoint.

[More in Run specs and change sets](projects/run-specs.md)

## Sandbox { #sandbox }

A sandbox is the restricted environment in which AWERE runs an isolated program.

At L2 a component runs with its image and the mounts granted to its instance, with network
access mediated by AWERE. The run spec selects the isolation and `awere containment check` tests
whether the machine can provide it. Ordinary processes started in `debug` run outside these
restrictions.

[More in Sandbox and network](sandbox/index.md)

## Saved copy { #saved-copy }

A saved copy is a run spec or change set stored under a name in the experiment.

Use `awere add spec` or `awere add change` and pass the name to the relevant start command. The
named document refers to installed content by name or digest. Editing the draft leaves the saved
copy as it was.

[More in Run specs and change sets](projects/run-specs.md)

## Scenario { #scenario }

A scenario is a set of inputs and settings used to exercise a component in a conformance check.

Supply it as the package's `conformance.json` or pass a separate scenario to `awere component
check`. If you rely on a handler or recovery path the default scenario never reaches, write a
scenario with inputs that reach it.

[More in Choose and interpret conformance checks](../reference/conformance-checks.md)

## Schema { #schema }

A schema is a document in AWERE's schema language that specifies the fields and values allowed for a message or configuration.

A port declaration or `config_schema` refers to it by id and version. AWERE checks configuration
during planning and outputs before committing them. Matching schemas let AWERE check that two
ports can connect, while the components decide what a valid message means in the study.

[More in Schemas, constraints and config checks](components/schemas-and-config.md)

## SDK { #sdk }

The SDK is the Python toolkit for writing, testing and packaging AWERE components.

Use `awere_sdk` in code for declarations, contexts and test drivers, and `awere-sdk` at the
command line to create or pack a project. A packed component carries its own copy of the SDK
runtime. You can also write a host that speaks the protocol directly.

[More in A component in full](components/component.md)

## Seed { #seed }

A seed is a number that fixes the choices AWERE makes at random.

Today that is one thing: the order of messages from different senders that reach a component at
the same instant. Set it as `options.seed` in the run spec or with `--seed`; otherwise AWERE draws
one when it plans the run and records it in the lock, so a rerun uses the same seed. It does not
seed your components. AWERE gives a component no random source: one that needs randomness keeps
its own seed in its configuration or state.

[More in Ordering simultaneous messages](time/time.md#simultaneous-messages)

## Snapshot { #snapshot }

A snapshot is the state one component saves so that it can continue from a checkpoint.

In Python the SDK normally captures `self.state` and passes it back at restore. AWERE can also
capture declared snapshot directories and restore the files before calling the component's
restore method. Pending messages and timers are AWERE's own state and are saved separately in
the checkpoint.

[More in State and data](state/index.md)

## Source { #source }

A source is an imported run or checkpoint available to inspect or use as the starting point for another run.

Use `awere import FILE` and find imported sources under `.awere/sources/`. You can derive from a
suitable imported checkpoint once the dependencies its lock names are installed. Restore
continues a local run, while a source lets you branch from someone else's records.

[More in Export and import](reproducibility/export-and-import.md)

## State { #state }

State is the memory a component carries between calls.

In the Python SDK put that memory in `self.state`, which the default capture saves and the
default restore reconstructs. Save values that affect future decisions, such as what an agent
has already tried. A client or other transient attribute can be rebuilt in the new process from
the saved data.

[More in State and data](state/index.md)

## Store { #store }

The store is the `.awere/` directory where an experiment keeps installed content, saved copies and run records.

See `.awere/experiment.json` for the experiment descriptor and `.awere/runs/` for local runs.
The experiment store is created by `awere init` and discovered from the directory in which you
run the command. The working store of a particular run holds that run's records within its run
directory.

[More in Component projects and experiments](projects/index.md)

## Study { #study }

A study is an investigation that uses runs to answer a question about the programs or conditions being modeled.

Set up the comparison in an experiment with run specs and, when branching from a checkpoint,
change sets. Keep the question and the differences among conditions clear so the evidence you
read from several runs can answer it.

[More in Overview](index.md)

## Task { #task }

A task is one invocation of a coroutine handler that can suspend and resume across component calls.

Write an `async def` handler and use SDK waits such as `await ctx.sleep(...)` or `await
ctx.call(...)`. The SDK can save an open task and rebuild it by executing the handler again with
the results of earlier waits. Task waits follow logical time and the component's messages.

[More in Tasks: the coroutine style](time/tasks.md)

## Template { #template }

A template is a starter component project the SDK creates for you to edit.

Choose one with `awere-sdk init PROJECT --template NAME`. A template can include example code,
tests and a run spec to try in an enclosing experiment. Pack the resulting project to make its
component packages available for installation.

[More in Start from a template](migrate/templates.md)

## Tick { #tick }

A tick is one unit of the run's logical clock.

Set the number of ticks per second with `options.timebase` or let planning choose it and read
`timebase` in the lock. Times off the grid round up to the next tick. Microsteps distinguish
turns at the same tick without advancing logical time.

[More in Logical time](time/index.md)

## Timer { #timer }

A timer is a request to wake an instance at a chosen logical time.

In Python associate a handler with a timer and schedule it with `ctx.set_timer`. An instance can
use a timer to act first or to wait for a modeled duration without holding a process call open.
AWERE keeps pending timers in the checkpoint so they are scheduled after restore.

[More in Implement component handlers](components/component-handlers.md)

## Trajectory { #trajectory }

A trajectory is the record of messages, dynamic membership changes and endings from a run's effective history.

Use `awere read trajectory` to see it, or compare the trajectory digests of two runs. After a
restore it follows earlier attempts up to their cuts and the new attempt from its checkpoint.
Evidence, views and the order in which the machine ran host processes are outside the
trajectory.

[More in Evidence and the journal](evidence/index.md#the-trajectory)

## Verifier { #verifier }

The verifier is the independent program that checks an export and reports what its records support.

Run `awere-verify FILE` and pass a parent export with `--source` to check a branch's origin. The
report distinguishes file validity from the conditions for replay, re-execution and
continuation. It checks records without executing the study or establishing that the component's
observations are true.

[More in Verify a run or an experiment](reproducibility/verify.md)

## View { #view }

A view is a display update a component publishes for a reader watching the run.

Publish one with `ctx.view` and read it with `awere read views`. A full sync view can be
followed by patches, and a reader that encounters a gap waits for the next sync. Views can be
dropped, and the records used for verification are kept separately in the journal.

[More in Evidence and the journal](evidence/index.md)

## World { #world }

A world is a component that models the environment in which agents act.

[More in Components, ports and messages](components/index.md#worlds-and-agents)

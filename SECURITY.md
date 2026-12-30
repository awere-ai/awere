# Security policy

## Supported versions

While AWERE is pre-1.0, we provide security fixes for the latest minor release
series of `awere`, `awere-sdk` and `awere-verify`.

## Report a vulnerability

Use [GitHub private vulnerability reporting](https://github.com/awere-ai/awere/security/advisories/new).
Keep vulnerability reports out of public issues, pull requests and discussions.
Include the affected versions, platform and backend, impact, and enough
information for maintainers to investigate. Remove credentials and private
experiment data from attachments.

We acknowledge reports within seven days and coordinate public disclosure
within 90 days of receipt.

## Scope

The main adversary is the behaviour of the component under evaluation, called
the evaluated Agent in the specification. That behaviour can come from the
component's code, from a model it calls, which acts through the component's
tools, or from content it reads. AWERE's controls sit at the component's
boundary and do not depend on which of these is at work.
[S9 §9.2](spec/S9-containment.md#92-scope-of-guarantees-and-threat-model)

### In scope

- Escapes from AWERE's L2 containment on bubblewrap or Apptainer.
- Bypasses of the network mediator or its egress policy.
- Mediated credential values reaching components, journals or exports.
- Forged or altered journals, exports or sealed exports accepted by `awere import`,
  `awere read` or `awere-verify`.
- TLS and certificate-authority handling by the mediator.

### Out of scope

- The `debug` isolation level, which provides no containment.
- The reserved isolation levels L1, L3 and L4.
- Defects in the kernel, bubblewrap or Apptainer themselves, and in the GPU
  driver that a component with a GPU grant calls directly. Report these to
  the upstream project. A sandbox with a GPU grant is weaker than one without.
- Containment on hosts other than Linux x86-64.
- Third-party component supply-chain trust, hardware side channels, providers'
  behaviour beyond their recorded data policies, and timing channels between
  sandboxed components and same-user processes outside the sandbox (S9 §9.2.5).

## Release checks

The release gate runs `awere containment check --level L2`, the probe suite that
tests each containment property from inside a sandbox. Release verification covers
both bubblewrap and Apptainer, and Apptainer both without a device and with a GPU
grant. A release needs every probe to pass on both backends.

For 0.9.2 the suite passed 424 of 424 probes on bubblewrap 0.11.1 and on Apptainer
1.6.1, both on Linux 7.0.0-56-generic, and on Apptainer it also passed with a grant of
one GPU. That machine has one GPU. The grant of one GPU among several was last
verified for 0.9.1, on Apptainer 1.6.1 (Linux 6.8.0-151-generic). These results
describe those configurations; they are not a general claim that the sandbox is secure.

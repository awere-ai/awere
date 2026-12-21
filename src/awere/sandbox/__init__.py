"""Sandboxes (S9 9.4.4 and 9.4.9): what an instance sees at L2, and who builds it.

The modules: `profile` (the plain data of one sandbox, its digest and the fixed layout),
`backend` (the internal interface of a backend), `bubblewrap` (a backend), `seccomp` (the
one filter of a sandbox), `sources` (the walk of an experimenter's data) and `planning`
(which level, backend and image each instance gets, on this machine, for this attempt)."""

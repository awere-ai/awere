# AWERE and Git

Share the experiment setup in Git and restore its dependencies after cloning.

From the experiment directory, `git add .awere` stages the descriptor, index, saved copies of run specs and change sets, and AWERE's ignore files. The generated ignore rules exclude installed pools, runs, sources and transaction files. Track `drafts/` and any analysis scripts with the experiment. In the component
project, track `pyproject.toml`, source, tests and other build inputs. Leave
generated `build/` output out of Git.

A clone with the tracked descriptor already is already an experiment. From the clone, reinstall the releases and data the study uses. The index keeps missing entries’ identities and the descriptor keeps the protection setting. `awere list specs` and `awere list changes` show the names of saved copies. Compare their package versions and data names with `awere list components` and `awere list data`.

Use [export and import](../reproducibility/export-and-import.md) to share the recorded runs. Review the saved copies before publishing them because configuration can contain sensitive experimental details. Set credentials through environment variables as described in [Routes and credentials](../sandbox/routes-and-credentials.md).

Specification — [S7 §7.4](../../spec/S7-persistence.md), [S11 §11.2](../../spec/S11-command-line.md)

"""Snapshot directories (S7 7.11.1): code outside the sandbox on data an agent controls.

- `tree`: what a stored `awere.directory-tree` says, where a directory is, and the rules
  that depend on the level.
- `capture`: the walk that turns a directory into a tree, by content.
- `restore`: the write-back of a tree, which may come from an imported checkpoint.

Network packages capture and restore `keep` directories under S9 9.6.9 items 5–7.
They use the same tree format (S7 7.11.1).
"""

"""The schema layer: schema packages, the built-in schemas and an experiment's schema pool.

- `package`: checks a schema package (`awere schema check DIR`, import).
- `builtin`: the schemas the framework ships, resolved without import.
- `pool`: the `schemas/` directory of an experiment directory, filled by `awere install`.
"""

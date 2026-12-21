# Benchmarks

These are framework development tools: unlike everything else outside `src/awere`, they import the `awere` package directly, which is internal. They are not an interface and not an example of one; the `awere` command is.

For benchmarks with `--output`, give each invocation a new directory. The tool refuses
an existing path and keeps its results in the directory it creates.

# The data entry `example`

This directory is the part of the data entry `example` that manifest.json declares.
`awere component pack` packs it as data/example.tar. In every attempt of a run, each
instance of the component gets a fresh, writable copy of it at its mount, data/example
below the instance's working directory.

A component that needs no data deletes this directory and the `data` member of
manifest.json.

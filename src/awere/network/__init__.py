"""The network of an attempt (spec S9 9.6): the mediator's three processes and their
wire forms. The modules that the processes run import nothing of the framework beyond
this package, `awere.base.duration` and `awere.base.canonical`, so that each process loads little before its
confinement; `attempt` is the framework's side."""

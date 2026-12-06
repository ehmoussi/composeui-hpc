# API reference

This reference is built from the docstrings of the code. It documents the runner layer,
`composeui_hpc.runner`, which needs only `attrs` and `cattrs`. The
[architecture](../technical-guide/architecture.md) explains how the modules fit together.

```{toctree}
:caption: The domain

model
serialization
cores
machines
```

```{toctree}
:caption: Runs on a machine

transport
providers
runfolder
transfers
bookings
```

```{toctree}
:caption: Test connection

check
hooks
```

# COM adapter

[Adapter](adapter.py) and [settings](settings.py) expose allowlisted methods and
properties of local Windows COM objects. The [bridge](bridge.py) runs the
[helper](helper.py), a separate process that holds the objects and can be stopped
when a call hangs.

- [Tests](../../../../tests/adapters/com/)
- [Example](../../../../examples/com/config.template.yaml)
- [Setup and security](../../../../docs/adapters/com.md)

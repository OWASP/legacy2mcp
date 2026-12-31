# CORBA adapter

[Adapter](adapter.py) and [settings](settings.py) expose selected operations from one IDL interface.
[Bridge](bridge.py) controls a private [helper](helper.py) that loads
[IDL metadata](corba_contract.py) and [converts values](values.py).

- [Tests and loopback servant](../../../../tests/adapters/corba/)
- [Example](../../../../examples/corba/config.template.yaml)
- [Setup and security](../../../../docs/adapters/corba.md)

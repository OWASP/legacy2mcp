"""Loopback test servant, run with the isolated omniORBpy Python."""

import sys
from pathlib import Path

import omniORB
from omniORB import CORBA

omniORB.importIDL(str(Path(__file__).with_name("inventory.idl")))
import Warehouse  # noqa: E402
import Warehouse__POA  # noqa: E402


class Inventory(Warehouse__POA.Inventory):
    reserved = False

    def find(self, serial, count):
        state = Warehouse.RESERVED if self.reserved else Warehouse.AVAILABLE
        return Warehouse.Item(serial, state, b"\x00\xff"), count + 1, "demo"

    def reserve(self, serial):
        self.reserved = True


orb = CORBA.ORB_init([sys.argv[0], "-ORBendPoint", "giop:tcp:127.0.0.1:0"], CORBA.ORB_ID)
poa = orb.resolve_initial_references("RootPOA")
ref = Inventory()._this()
poa._get_the_POAManager().activate()
print(orb.object_to_string(ref), flush=True)
orb.run()

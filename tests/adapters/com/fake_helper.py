"""The real helper program with fake COM objects, so the bridge can be tested on any system."""

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

HELPER = Path(__file__).resolve().parents[3] / "src" / "legacy2mcp" / "adapters" / "com" / "helper.py"
spec = importlib.util.spec_from_file_location("com_helper", HELPER)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class Error(Exception):
    def __init__(self, hresult, strerror, excepinfo=None):
        self.hresult, self.strerror, self.excepinfo = hresult, strerror, excepinfo


class Ledger:
    """GetIDsOfNames and Invoke, as an IDispatch pointer has them."""

    def __init__(self):
        self.entries = []

    def GetIDsOfNames(self, name):
        return name

    def Invoke(self, name, _lcid, flag, _want_result, *arguments):
        if name == "Post" and flag == helper.METHOD:
            self.entries.append(arguments)
            return len(self.entries)
        if name == "Count" and flag == helper.PROPERTY_GET:
            return len(self.entries)
        if name == "Echo":
            return arguments
        if name == "Quote":
            raise Error(-2147352567, "failed", (0, "Ledger", f"Bad password {arguments[0]}", None, 0, -2146827284))
        if name == "HangWithChild":  # the child keeps the reply pipe open after we are gone
            subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"], close_fds=False)
            time.sleep(60)
        if name == "Hang":
            time.sleep(60)
        if name == "Print":
            print("noise", flush=True)
            return "printed"
        if name == "Gone":
            raise Error(-2147023174, "The RPC server is unavailable.")
        if name == "Convert":
            raise TypeError("cannot convert")
        if name == "Crash":
            os._exit(3)
        if name == "Big":
            return "x" * (helper.LIMIT + 1)
        if name == "Object":
            return self
        if name == "Environment":
            return os.environ.get("OTHER_SECRET")
        raise Error(-2147352567, "Exception occurred.", (0, "Ledger", "Period is\r\n closed", None, 0, -2146827284))


def create(prog_id):
    if prog_id == "Acme.Missing":
        raise Error(-2147221005, "Invalid class string")
    return Ledger()


def no_type_info(prog_id):
    raise helper.ComFailure(f"{prog_id} has no type library.")


helper.windows_session = lambda: helper.Session(create, no_type_info, Error, None)
helper.main()

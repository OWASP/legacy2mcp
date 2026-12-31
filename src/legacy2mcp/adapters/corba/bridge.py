"""One serialized JSON line exchange per call, with a fresh pipe after failure."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from concurrent.futures import Future, TimeoutError
from pathlib import Path

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.corba.settings import CorbaAdapterSettings

_HELPER = Path(__file__).with_name("helper.py")
_LIMIT = 1024 * 1024
_SETUP = "CORBA requires omniORBpy and omniidl with its Python backend. See docs/adapters/corba.md."
_ERRORS = {
    "setup": _SETUP,
    "contract": "Check the CORBA IDL file, interface ID and operation names.",
    "resolution": "CORBA object resolution or interface narrowing failed.",
    "invalid": "Invalid CORBA argument or result.",
    "size": "CORBA response exceeds the message limit.",
    "denied": "CORBA permission denied.",
    "unavailable": "CORBA service unavailable.",
    "timeout": "CORBA call timed out. Outcome may be unknown.",
    "user": "CORBA service raised a declared exception.",
    "remote": "CORBA invocation failed.",
}


def _exchange(process, data: bytes, result: Future) -> None:
    try:
        process.stdin.write(data)
        process.stdin.flush()
        line = process.stdout.readline(_LIMIT + 2)
        if not line.endswith(b"\n") or len(line) > _LIMIT + 1:
            raise ValueError()
        result.set_result(json.loads(line))
    except Exception:
        result.set_exception(AdapterError("Invalid CORBA helper response."))


class Bridge:
    def __init__(self, settings: CorbaAdapterSettings):
        self.settings = settings
        self.process: subprocess.Popen | None = None
        self.schemas: dict | None = None
        self.lock = threading.Lock()

    def _request(self, message: dict):
        try:
            data = json.dumps(message, allow_nan=False).encode("ascii")
        except (ValueError, TypeError, RecursionError):
            raise AdapterError(_ERRORS["invalid"]) from None
        if len(data) > _LIMIT:
            raise AdapterError("CORBA request exceeds 1 MiB.")
        # Include pipe writes and partial lines in the deadline, also on Windows.
        result = Future()
        threading.Thread(target=_exchange, args=(self.process, data + b"\n", result), daemon=True).start()
        try:
            reply = result.result(timeout=self.settings.timeout_seconds)
            if isinstance(reply, dict) and set(reply) == {"result"}:
                return reply["result"]
            if isinstance(reply, dict) and isinstance(reply.get("error"), str) and reply["error"] in _ERRORS:
                raise AdapterError(_ERRORS[reply["error"]])
            raise AdapterError("Invalid CORBA helper response.")
        except TimeoutError:
            self._stop(force=True)
            raise AdapterError(_ERRORS["timeout"]) from None
        except AdapterError:
            self._stop(force=True)
            raise

    def _start(self):
        config = self.settings.model_dump(mode="json")
        config["operations"] = [m.operation for m in self.settings.operations
                                if not m.write or self.settings.allow_write_operations]
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        key = self.settings.ior_env
        if key:
            if not os.environ.get(key):
                raise AdapterError("CORBA reference environment variable is missing.")
            env["CORBA_TARGET_IOR"] = os.environ[key]
        python = self.settings.python
        if os.path.isabs(python):
            env["PATH"] = os.path.dirname(python) + os.pathsep + os.defpath
        try:
            self.process = subprocess.Popen(
                [python, "-I", str(_HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=env, start_new_session=True,
            )
            schemas = self._request(config)
            if not isinstance(schemas, dict) or set(schemas) != set(config["operations"]):
                raise AdapterError("Invalid CORBA discovery response.")
            return schemas
        except OSError:
            self._stop(force=True)
            raise AdapterError(_SETUP) from None
        except AdapterError:
            self._stop(force=True)
            raise

    def discover(self):
        with self.lock:
            self._stop()
            self.schemas = None
            self.schemas = self._start()
            return self.schemas

    def invoke(self, operation, arguments):
        with self.lock:
            if self.schemas is None or not self.schemas.get(operation):
                raise AdapterError("Unknown CORBA operation.")
            if self.process is None:
                # Never replay the timed out request. Check for IDL drift before
                # accepting a new call on the replacement ORB.
                if self._start() != self.schemas:
                    self._stop(force=True)
                    raise AdapterError("CORBA contract changed. Run discovery again.")
            return self._request({"operation": operation, "arguments": arguments})

    def _stop(self, force=False):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if not force:
                try:
                    process.communicate(b'{"close":true}\n', timeout=2)
                    return
                except (subprocess.TimeoutExpired, OSError):
                    pass
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.wait(timeout=2)
        finally:
            process.stdin.close()
            process.stdout.close()

    def close(self):
        with self.lock:
            self.schemas = None
            self._stop()

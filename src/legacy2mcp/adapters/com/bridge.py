"""Runs the COM helper process: one JSON line each way per call, killed on timeout."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Any

from legacy2mcp.adapters.base import AdapterError

_HELPER = Path(__file__).with_name("helper.py")
_LIMIT = 1024 * 1024
_SETUP = "The COM adapter needs pywin32 in the Python that runs it: pip install 'legacy2mcp[com]'."
# What Windows and COM servers need to start. Leaves out other adapters' secrets.
_ENVIRONMENT = {
    "allusersprofile", "appdata", "commonprogramfiles", "commonprogramfiles(x86)", "commonprogramw6432",
    "computername", "comspec", "homedrive", "homepath", "localappdata", "number_of_processors", "os", "path",
    "pathext", "processor_architecture", "programdata", "programfiles", "programfiles(x86)", "programw6432",
    "public", "systemdrive", "systemroot", "temp", "tmp", "userdomain", "username", "userprofile", "windir",
}  # fmt: skip


def _exchange(process: subprocess.Popen, data: bytes, result: Future) -> None:
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(data)
        process.stdin.flush()
        line = process.stdout.readline(_LIMIT + 2)
        if not line.endswith(b"\n"):
            raise ValueError()
        result.set_result(json.loads(line))
    except Exception as exc:  # a dead helper; the caller restarts it
        result.set_exception(exc)


class Bridge:
    """Calls run one at a time: COM objects belong to the thread that made them."""

    def __init__(self, python: str, timeout_seconds: float, *, helper: Path = _HELPER):
        self.command = [python, str(helper)]
        self.needs_windows = helper is _HELPER
        self.timeout_seconds = timeout_seconds
        self.process: subprocess.Popen | None = None
        self.reader: threading.Thread | None = None
        self.closed = False
        self.lock = threading.Lock()

    def request(self, message: dict[str, Any]) -> Any:
        try:
            data = json.dumps(message, allow_nan=False).encode("ascii") + b"\n"
        except ValueError:
            raise AdapterError("COM arguments must be finite numbers.") from None
        if not self.lock.acquire(timeout=self.timeout_seconds):
            raise AdapterError("Another COM call is still running. This one was not sent.")
        try:
            if self.closed:
                raise AdapterError("The COM adapter is closed.")
            if self.process is not None and self.process.poll() is not None:
                self._kill()  # it ended between calls
            if self.process is None:
                self._start()
            if self.closed:  # close() came while the helper was starting
                self._kill()
                raise AdapterError("The COM adapter is closed.")
            return self._exchange(data)
        finally:
            self.lock.release()

    def _exchange(self, data: bytes, *, starting: bool = False) -> Any:
        # The deadline covers the pipe write and a partial reply too, also on Windows.
        result: Future = Future()
        self.reader = threading.Thread(target=_exchange, args=(self.process, data, result), daemon=True)
        self.reader.start()
        try:
            reply = result.result(timeout=self.timeout_seconds)
        except FutureTimeoutError:
            self._kill()
            if starting:
                raise AdapterError(f"The COM helper did not start in {self.timeout_seconds:g} seconds.") from None
            raise AdapterError(
                f"The COM call did not finish in {self.timeout_seconds:g} seconds and was stopped."
                " It may still have taken effect."
            ) from None
        except Exception:
            process = self.process
            self._kill()
            if starting and self.closed:  # nothing was sent yet
                raise AdapterError("The COM adapter is closed.") from None
            if starting:
                raise AdapterError(
                    f"The COM helper did not start (exit code {process.returncode})."
                    f" Is {self.command[0]} a working Python?"
                ) from None
            if self.closed:
                raise AdapterError("The COM adapter was closed during the call. It may still have taken effect.") from None
            raise AdapterError("The COM helper process stopped during the call. It may still have taken effect.") from None
        if "error" in reply:
            text = _SETUP if reply["error"] == "setup" else reply["error"]
            # An object can quote its arguments in its error, so the audit log gets the code only.
            code = re.search(r"\(0x[0-9A-F]{8}\)$", text)
            raise AdapterError(text, audit_message=f"COM call failed {code[0]}" if code else "COM call failed")
        return reply["result"]

    def _start(self) -> None:
        if self.needs_windows and sys.platform != "win32":
            raise AdapterError("The COM adapter only works on Windows.")
        env = {key: value for key, value in os.environ.items() if key.lower() in _ENVIRONMENT}
        try:
            self.process = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise AdapterError(f"Could not start the Python for the COM adapter: {exc.strerror}.") from None
        try:
            self._exchange(b"", starting=True)
        except AdapterError:
            self._kill()
            raise

    def _kill(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        process.kill()
        process.wait()
        # A program the COM object started can hold our pipe open. Closing it would then
        # wait for the reader, so leave both to that thread.
        if self.reader is not None:
            self.reader.join(timeout=1)
            if self.reader.is_alive():
                return
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:  # unsent data for a dead process
                pass

    def close(self) -> None:
        self.closed = True
        while not self.lock.acquire(timeout=1):
            process = self.process
            if process is not None:
                process.kill()  # don't wait for a call that may be stuck
        try:
            if self.process is not None:
                try:
                    self.process.stdin.close()  # end of input: release the objects and exit
                    self.process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._kill()
        finally:
            self.lock.release()

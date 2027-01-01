"""File drop adapter: CSV and fixed-width files in folders on an SFTP or FTP server.

Each drop in config is one remote folder with one file layout, and becomes:

  * `list_<drop>`: names, sizes and times of the matching files.
  * `read_<drop>`: one file, parsed into rows with the configured layout.
  * `put_<drop>`: a new file built from rows. Only with
    `allow_write_operations: true` and `write: true` on the drop. It refuses a
    name that is taken, and uploads under a temporary name first, so whatever
    polls the folder can't pick up half a file.

The model names a file, never a path, and only regular files directly in the
folder count. SFTP goes through paramiko, imported lazily, and checks the
server's key against the configured one. FTPS and FTP use the standard library.
"""

from __future__ import annotations

import asyncio
import csv
import datetime
import ftplib
import io
import logging
import math
import re
import socket
import ssl
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import unquote, urlsplit

from legacy2mcp.adapters.base import (
    AdapterError,
    BaseAdapter,
    ToolDefinition,
    missing_ca_key_usage_message,
)
from legacy2mcp.config import (
    FileDropAdapterSettings,
    FileDropSettings,
    has_control_characters,
    queue_tool_suffix,
)

logger = logging.getLogger("legacy2mcp.file_drop")

_DEFAULT_PORTS = {"sftp": 22, "ftps": 21, "ftp": 21}
_CHUNK = 32768
# A folder with more entries than this is an error, not a partial listing.
_MAX_ENTRIES = 50_000
_MAX_LISTING_BYTES = 200 * _MAX_ENTRIES
# csv refuses fields over 128 KiB by default, less than max_file_bytes allows.
csv.field_size_limit(max(csv.field_size_limit(), 52_428_800))
# Names a put may create, apart from Windows' device names.
_NEW_NAME = r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,198}[A-Za-z0-9_-]$"
_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {f"{d}{n}" for d in ("COM", "LPT") for n in range(1, 10)}
_HOST_KEY_TYPES = {
    "ssh-ed25519": ("ssh-ed25519",),
    "ecdsa-sha2-nistp256": ("ecdsa-sha2-nistp256",),
    "ecdsa-sha2-nistp384": ("ecdsa-sha2-nistp384",),
    "ecdsa-sha2-nistp521": ("ecdsa-sha2-nistp521",),
    "ssh-rsa": ("rsa-sha2-512", "rsa-sha2-256"),
}


@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    where: str  # host:port, safe to show
    username: str | None
    password: str | None


@dataclass(frozen=True)
class _Entry:
    name: str
    size: int | None  # None if the server didn't say
    modified: datetime.datetime | None
    is_file: bool  # a regular file: not a folder, link or device


class _DeliveryUnknown(Exception):
    """The connection failed while a finished upload was getting its final name."""


def _from_env(resolve: Callable[[str, str], str], env_name: str, purpose: str) -> str:
    try:
        return resolve(env_name, purpose)
    except ValueError as exc:  # unset, or not a file
        raise AdapterError(str(exc)) from exc


class _Session:
    """One connection, used for one call."""

    def __init__(
        self,
        settings: FileDropAdapterSettings,
        target: _Target,
        deadline: float,
        rename_lock: threading.Lock,
    ):
        self.settings = settings
        self.target = target
        self.deadline = deadline
        self.rename_lock = rename_lock

    def time_left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def connect(self, connect: Callable[[str, float], Any]) -> Any:
        """Try each address of the server in turn. One that doesn't answer gets
        an equal share of the time that is left, not all of it."""
        error: OSError | None = None
        infos = self._addresses()
        for position, info in enumerate(infos):
            timeout = self.time_left() / (len(infos) - position)
            address = info[4][0]
            if len(info[4]) == 4 and info[4][3] and "%" not in address:
                address += f"%{info[4][3]}"  # the zone of a link-local IPv6 address
            try:
                return connect(address, timeout)
            except OSError as exc:
                error = exc
        raise error or OSError("no address")

    def _addresses(self) -> list[Any]:
        # A name lookup can't be interrupted, only left behind.
        found: list[Any] = []

        def look_up() -> None:
            try:
                found.append(
                    socket.getaddrinfo(
                        self.target.host, self.target.port, type=socket.SOCK_STREAM
                    )
                )
            except Exception as exc:
                found.append(exc)

        thread = threading.Thread(target=look_up, daemon=True)
        thread.start()
        thread.join(self.time_left())
        if not found:
            raise TimeoutError
        if isinstance(found[0], Exception):
            raise found[0]
        return found[0]

    def entries(self, folder: str) -> Iterator[_Entry]:
        raise NotImplementedError

    def listing(self, folder: str) -> Iterator[_Entry]:
        for count, entry in enumerate(self.entries(folder), 1):
            if count > _MAX_ENTRIES:
                raise _too_many_entries()
            yield entry

    def find(self, folder: str, name: str) -> _Entry | None:
        """The entry with exactly this name. Asking the server for the name
        could find another file if it ignores case."""
        return next((entry for entry in self.listing(folder) if entry.name == name), None)

    def check_free(self, folder: str, name: str) -> None:
        if any(entry.name.casefold() == name.casefold() for entry in self.listing(folder)):
            raise AdapterError(f"A file named '{name}' already exists. Nothing was delivered.")


class _SftpSession(_Session):
    def __init__(self, *args: Any):
        super().__init__(*args)
        self._sock: socket.socket | None = None
        self._client: Any = None
        self._channel: Any = None
        self._sftp: Any = None

    def open(self) -> None:
        settings, target = self.settings, self.target
        try:
            import paramiko
        except ImportError as exc:
            raise AdapterError(
                "SFTP drops need paramiko: pip install 'legacy2mcp[sftp]'"
            ) from exc
        if not target.username:
            raise AdapterError(f"The URL in '{settings.url_env}' must include a username.")
        if (settings.private_key_env is None) == (target.password is None):
            raise AdapterError(
                f"SFTP needs either a password in the URL in '{settings.url_env}' or "
                "private_key_env, not both."
            )
        private_key = self._private_key(paramiko) if settings.private_key_env else None
        allowed = self._allowed_host_keys(paramiko)

        class PinnedKeys(paramiko.MissingHostKeyPolicy):
            # Called for every server, before the login: the client itself is
            # given no known keys, because it compares only one per type.
            def missing_host_key(self, client: Any, hostname: str, key: Any) -> None:
                if key not in allowed:
                    raise AdapterError(
                        f"The SFTP server at {target.where} presented a different host key than "
                        "the configured one. Not connecting."
                    )

        def second_factor() -> AdapterError:
            return AdapterError(
                f"The SFTP server at {target.where} wants a second factor, which is not supported."
            )

        # _with_session cuts the connection at the deadline. paramiko's own limits
        # are lifted: some are fixed, and most go by the wall clock, so they end
        # a call early when that is set forward.
        class Transport(paramiko.Transport):
            def __init__(self, *args: Any, **kwargs: Any):
                super().__init__(*args, **kwargs)
                # A timer, which can't take math.inf. It ends after the deadline.
                self.handshake_timeout = settings.timeout_seconds
                self.clear_to_send_timeout = math.inf
                # Used for the banner only, with 2 s for each line after the first.
                readline = self.packetizer.readline
                self.packetizer.readline = lambda timeout: readline(math.inf)

            def auth_interactive_dumb(self, *args: Any, **kwargs: Any) -> Any:
                # What the client does when a server wants a second factor. It
                # would print the question here and wait for a line on stdin.
                raise second_factor()

        client = self._client = paramiko.SSHClient()
        client.set_missing_host_key_policy(PinnedKeys())
        # Ask only for the types of key there is something to compare with.
        types = {key.get_name() for key in allowed}
        unwanted = [n for t, names in _HOST_KEY_TYPES.items() if t not in types for n in names]
        self._sock = self.connect(
            lambda address, timeout: socket.create_connection((address, target.port), timeout)
        )
        try:
            client.connect(
                target.host,
                port=target.port,
                username=target.username,
                password=target.password,
                pkey=private_key,
                sock=self._sock,
                timeout=math.inf,
                auth_timeout=math.inf,
                channel_timeout=math.inf,
                # Only the configured login, never keys found on this machine.
                allow_agent=False,
                look_for_keys=False,
                disabled_algorithms={"keys": unwanted},
                transport_factory=Transport,
            )
        except paramiko.ssh_exception.IncompatiblePeer as exc:
            raise AdapterError(
                f"The SFTP server at {target.where} has no host key of the configured type, or "
                "supports none of the client's ciphers. Not connecting."
            ) from exc
        except paramiko.AuthenticationException:
            if not client.get_transport().is_active():
                raise AdapterError(
                    f"The SFTP server at {target.where} closed the connection during the login. "
                    "That can be how it refuses one."
                ) from None
            raise AdapterError(
                f"The SFTP server at {target.where} refused the login."
            ) from None
        transport = client.get_transport()
        if not transport.is_authenticated():
            if not transport.is_active():
                raise paramiko.SSHException("The connection was lost after the login.")
            raise second_factor()  # the login was only half done
        # Not open_sftp(), so that abort() has the channel.
        self._channel = transport.open_session()
        self._channel.invoke_subsystem("sftp")
        self._sftp = paramiko.SFTPClient(self._channel)

    def _private_key(self, paramiko: Any) -> Any:
        settings = self.settings
        path = _from_env(settings.resolve_file, settings.private_key_env, "the SFTP private key")
        passphrase = None
        if settings.private_key_passphrase_env:
            passphrase = _from_env(
                settings.resolve_env, settings.private_key_passphrase_env, "the SFTP private key"
            )
        for key_type in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
            try:
                return key_type.from_private_key_file(path, password=passphrase)
            except paramiko.PasswordRequiredException as exc:
                raise AdapterError(
                    "The SFTP private key is encrypted: set private_key_passphrase_env."
                ) from exc
            except OSError as exc:
                raise AdapterError(
                    f"The private key file in '{settings.private_key_env}' could not be read: "
                    f"{type(exc).__name__}."
                ) from None
            except Exception:  # another key type, a wrong passphrase, a damaged file
                continue
        raise AdapterError(
            f"The private key file in '{settings.private_key_env}' could not be loaded: it needs "
            "to be an Ed25519, ECDSA or RSA key in OpenSSH or traditional PEM format, with the right "
            "passphrase."
        )

    def _allowed_host_keys(self, paramiko: Any) -> list[Any]:
        settings, target = self.settings, self.target

        def key_for(name: str, line: str) -> Any:
            """The key on a known_hosts line, if the line is for this server."""
            try:
                entry = paramiko.hostkeys.HostKeyEntry.from_line(" ".join(line.split()))
                known = paramiko.HostKeys()  # knows how to match hashed names
                for hostname in entry.hostnames:
                    # Host names ignore case, and the one from the URL is in
                    # lower case. Hashes (|1|...) don't.
                    if not hostname.startswith("|"):
                        hostname = hostname.lower()
                    known.add(hostname, entry.key.get_name(), entry.key)
                return entry.key if known.lookup(name) else None
            except Exception:  # a damaged line raises many things
                return None

        # The name known_hosts files use for a server.
        name = target.host if target.port == 22 else f"[{target.host}]:{target.port}"
        if settings.host_key_env:
            line = _from_env(settings.resolve_env, settings.host_key_env, "the SFTP host key")
            key = key_for(name, f"{name} {line}")
            if key is None:
                raise AdapterError(
                    f"The variable '{settings.host_key_env}' must hold an SSH public key "
                    "(ssh-ed25519 AAAA...)."
                )
            return [key]
        path = _from_env(settings.resolve_file, settings.known_hosts_env, "the SFTP host key")
        allowed = []
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                if line.lstrip().startswith("@"):
                    raise AdapterError(
                        f"The known_hosts file in '{settings.known_hosts_env}' has @revoked or "
                        "@cert-authority lines, which are not supported."
                    )
                key = None if line.lstrip().startswith("#") else key_for(name, line)
                if key is not None:
                    allowed.append(key)
        if not allowed:
            raise AdapterError(
                f"The known_hosts file in '{settings.known_hosts_env}' has no key for {name}. "
                "Not connecting."
            )
        return allowed

    def abort(self) -> None:
        _shut_down(self._sock)
        # On Windows that doesn't end paramiko's reads, which poll the socket. And
        # paramiko can wait for a channel until it is told that the session is over.
        if self._client is not None and (transport := self._client.get_transport()):
            transport.stop_thread()
        if self._channel is not None:
            # Wakes whatever waits on the channel, also when paramiko misses its end.
            with self._channel.lock:
                self._channel._set_closed()

    def close(self) -> None:
        if self._client is not None:
            if transport := self._client.get_transport():
                # Stops a timer that closing the client would leave running.
                transport.packetizer.complete_handshake()
            self._client.close()
        if self._sock is not None:
            self._sock.close()

    @staticmethod
    def _path(folder: str, name: str) -> str:
        return f"{folder.rstrip('/')}/{name}"

    @staticmethod
    def _attributes(message: Any) -> tuple[int | None, int | None, int | None]:
        """Read one ATTRS block: size, mode and modification time.

        Not paramiko's SFTPAttributes, which loops as often as the server's
        count of extended attributes says, up to four billion times."""
        flags = message.get_int()
        size = message.get_int64() if flags & 0x1 else None
        if flags & 0x2:
            message.get_bytes(8)  # owner and group
        mode = message.get_int() if flags & 0x4 else None
        mtime = None
        if flags & 0x8:
            message.get_int()  # access time
            mtime = message.get_int()
        if flags & 0x80000000:
            count = message.get_int()
            # Not get_remainder(), which copies the rest of the reply for every file.
            left = message.packet.getbuffer().nbytes - message.packet.tell()
            if count > left // 8:  # two lengths each, at least
                raise ValueError("extended attributes missing")
            for _ in range(count):
                message.get_binary()
                message.get_binary()
        return size, mode, mtime

    def entries(self, folder: str) -> Iterator[_Entry]:
        # Not listdir_iter, which fails on the first name that isn't UTF-8. Here
        # its odd bytes become surrogates, which _name_problem() turns down.
        from paramiko import sftp

        request = self._sftp._request
        kind, message = request(sftp.CMD_OPENDIR, folder.encode("utf-8"))
        if kind != sftp.CMD_HANDLE:
            raise sftp.SFTPError("expected a handle")
        handle = message.get_binary()
        while True:
            try:
                kind, message = request(sftp.CMD_READDIR, handle)
            except EOFError:  # the end of the folder; a lost connection is an SSHException
                break
            if kind != sftp.CMD_NAME:
                raise sftp.SFTPError("expected names")
            for _ in range(message.get_int()):
                self.time_left()  # one reply can be long, and "." isn't counted below
                name = message.get_binary().decode("utf-8", "surrogateescape")
                message.get_binary()  # the same as a line of text
                size, mode, mtime = self._attributes(message)
                if name in (".", ".."):
                    continue
                if not stat.S_IFMT(mode or 0):
                    raise AdapterError(
                        "The SFTP server doesn't say which entries are regular files, so none "
                        "can be used."
                    )
                modified = None
                if mtime is not None:
                    modified = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc)
                yield _Entry(name, size, modified, stat.S_ISREG(mode))
        request(sftp.CMD_CLOSE, handle)

    def read(self, folder: str, name: str, max_bytes: int) -> bytes:
        with self._sftp.open(self._path(folder, name), "rb") as fh:
            return _read_at_most(fh.read, max_bytes)

    def put(self, folder: str, name: str, temp_name: str, data: bytes) -> None:
        from paramiko import sftp

        temp = self._path(folder, temp_name)
        try:
            with self._sftp.open(temp, "wx") as fh:
                fh.write(data)
            # paramiko hides an error the server reports on close.
            stored = self._attributes(self._sftp._request(sftp.CMD_LSTAT, temp)[1])[0]
            if stored is not None and stored != len(data):
                raise AdapterError(
                    f"The server stored {stored} of {len(data)} bytes. Nothing was delivered."
                )
            self.time_left()  # not a rename that is already late
        except Exception:
            self._discard(temp)
            raise
        try:
            # Unlike posix_rename, this fails if the name was taken meanwhile.
            self._sftp.rename(temp, self._path(folder, name))
        except OSError as exc:
            if not self._client.get_transport().is_active() or isinstance(exc, TimeoutError):
                raise _DeliveryUnknown from exc
            self._discard(temp)
            raise AdapterError(
                f"The server refused to give the upload its final name '{name}'. Nothing was delivered."
            ) from exc
        except Exception as exc:
            raise _DeliveryUnknown from exc

    def _discard(self, path: str) -> None:
        try:
            self._sftp.remove(path)
        except Exception:
            logger.debug("Could not remove a partial upload.", exc_info=True)


class _Ftp(ftplib.FTP):
    time_left: Callable[[], float]
    address = ""

    def makepasv(self) -> tuple[str, int]:
        _, port = super().makepasv()
        self.timeout = self.time_left()  # for the connection ftplib makes next
        return self.address, port

    def _limit(self) -> None:
        # Not more than was set, which can be one address's share.
        self.sock.settimeout(min(self.sock.gettimeout(), self.time_left()))

    def getline(self) -> str:
        raw = self.file.buffer.raw

        def readinto(buffer: Any) -> int | None:
            self._limit()  # for each read, as abort() doesn't end a wait on Windows
            return type(raw).readinto(raw, buffer)

        raw.readinto = readinto
        return super().getline()


class _FtpTls(_Ftp, ftplib.FTP_TLS):
    """FTP_TLS whose data connections resume the control connection's TLS
    session, which vsftpd and others require."""

    def voidcmd(self, cmd: str) -> str:
        reply = super().voidcmd(cmd)
        if cmd.startswith("AUTH"):
            self._limit()  # for the TLS handshake that comes next
        return reply

    def ntransfercmd(self, cmd: str, rest: Any = None) -> tuple[socket.socket, int | None]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        try:
            conn.settimeout(self.time_left())
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=self.sock.session
            )
        except BaseException:
            conn.close()
            raise
        return conn, size


class _FtpSession(_Session):
    def __init__(self, *args: Any):
        super().__init__(*args)
        self._ftp: ftplib.FTP | None = None
        self._data: socket.socket | None = None
        self._folder: str | None = None

    def open(self) -> None:
        settings, target = self.settings, self.target
        has_login = target.username is not None or target.password is not None
        if settings.protocol == "ftp" and has_login and not settings.allow_insecure_credentials:
            raise AdapterError(
                f"The URL in '{settings.url_env}' has a username or password, but plain FTP would "
                "send them unencrypted. Use sftp or ftps, or allow_insecure_credentials: true for "
                "a lab or isolated network."
            )
        # Latin-1 keeps every byte of a reply; _wire() sends names as UTF-8.
        options: dict[str, Any] = {"timeout": self.time_left(), "encoding": "latin-1"}
        if settings.protocol == "ftps":
            ca_file = None
            if settings.tls_ca_file_env:
                ca_file = _from_env(settings.resolve_file, settings.tls_ca_file_env, "FTPS")
            try:
                context = ssl.create_default_context(cafile=ca_file)
            except ssl.SSLError as exc:
                raise AdapterError(
                    f"The file in '{settings.tls_ca_file_env}' is not a usable CA bundle."
                ) from exc
            ftp = self._ftp = _FtpTls(context=context, **options)
        else:
            ftp = self._ftp = _Ftp(**options)
        ftp.time_left = self.time_left

        def connect(address: str, timeout: float) -> None:
            ftp.close()  # an address tried before
            ftp.address = address
            ftp.connect(address, target.port, timeout)

        self.connect(connect)
        ftp.host = target.host  # the name the certificate must be for
        self._use_time_left()
        if isinstance(ftp, ftplib.FTP_TLS):
            try:
                ftp.auth()  # before login, so nothing is sent if TLS fails
            except ssl.SSLCertVerificationError as exc:
                message = missing_ca_key_usage_message(
                    exc, f"the FTPS server at {target.where}"
                )
                if message is not None:
                    raise AdapterError(message) from exc
                raise AdapterError(
                    f"The certificate of the FTPS server at {target.where} could not be verified."
                ) from exc
            except ftplib.error_perm as exc:
                raise AdapterError(
                    f"The FTP server at {target.where} does not offer TLS. Not logging in."
                ) from exc
        self._use_time_left()
        try:
            ftp.login(_wire(target.username or ""), _wire(target.password or ""))
        except ftplib.error_perm:  # not chained: the reply may repeat the password
            raise AdapterError(f"The FTP server at {target.where} refused the login.") from None
        if isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()

    def _use_time_left(self) -> None:
        """For the next reply and the next data connection."""
        self._ftp.timeout = self.time_left()
        self._ftp.sock.settimeout(self._ftp.timeout)

    def _transfer(self, command: str) -> socket.socket:
        self._use_time_left()
        self._data = self._ftp.transfercmd(command)
        self._data.settimeout(self.time_left())
        return self._data

    def _receive(self, size: int) -> bytes:
        self._data.settimeout(self.time_left())  # as in getline
        return self._data.recv(size)

    def abort(self) -> None:
        _shut_down(self._data)
        _shut_down(self._ftp.sock if self._ftp is not None else None)

    def close(self) -> None:
        if self._data is not None:
            self._data.close()
        if self._ftp is not None:
            self._ftp.close()

    def _enter(self, folder: str) -> None:
        if self._folder != folder:  # a relative folder can't be entered twice
            self._ftp.cwd(_wire(folder))
            self._folder = folder

    def entries(self, folder: str) -> Iterator[_Entry]:
        self._enter(folder)
        try:
            return iter(_parse_mlsd(self._lines("MLSD")))
        except ftplib.error_perm as exc:
            if str(exc)[:3] not in {"500", "501", "502", "504"}:
                raise
        # vsftpd and IIS don't have MLSD.
        return iter(_parse_list(self._lines("LIST")))

    def _lines(self, command: str) -> list[str]:
        """The lines a listing command returns. The whole reply is read, so
        that the connection can be used again."""
        self._ftp.voidcmd("TYPE A")
        with self._transfer(command):
            data = _read_at_most(self._receive, _MAX_LISTING_BYTES)
        if len(data) > _MAX_LISTING_BYTES or data.count(b"\n") > _MAX_ENTRIES + 10:
            raise _too_many_entries()
        self._ftp.voidresp()
        lines = [line.rstrip(b"\r") for line in data.split(b"\n")]
        # A name that isn't UTF-8 keeps its odd bytes as surrogates, which
        # _name_problem() turns down.
        return [line.decode("utf-8", "surrogateescape") for line in lines if line]

    def read(self, folder: str, name: str, max_bytes: int) -> bytes:
        self._enter(folder)
        self._ftp.voidcmd("TYPE I")
        with self._transfer(f"RETR {_wire(name)}"):
            data = _read_at_most(self._receive, max_bytes)
        if len(data) <= max_bytes:
            self._ftp.voidresp()  # the server's word that the file is complete
        return data

    def put(self, folder: str, name: str, temp_name: str, data: bytes) -> None:
        self._enter(folder)
        try:
            self._ftp.voidcmd("TYPE I")
            with self._transfer(f"STOR {temp_name}") as conn:
                conn.sendall(data)
                if isinstance(conn, ssl.SSLSocket):
                    conn.settimeout(self.time_left())
                    try:
                        conn.unwrap()
                    except OSError:
                        pass  # the server hung up first; its reply below is what counts
            self._ftp.voidresp()
            # Many servers let a rename replace a file, so look again, and
            # let no other put of this adapter in between.
            if not self.rename_lock.acquire(timeout=self.time_left()):
                raise TimeoutError
        except Exception:
            self._discard(temp_name)
            raise
        try:
            self._deliver(folder, name, temp_name)
        finally:
            self.rename_lock.release()

    def _deliver(self, folder: str, name: str, temp_name: str) -> None:
        try:
            self.check_free(folder, name)
        except Exception:
            self._discard(temp_name)
            raise
        renaming = False
        try:
            # As ftplib's rename(), with a look at the time in between.
            reply = self._ftp.sendcmd(f"RNFR {temp_name}")
            if not reply.startswith("3"):
                raise ftplib.error_reply(reply)
            self.time_left()  # not a rename that is already late
            renaming = True
            self._ftp.voidcmd(f"RNTO {name}")
        except (ftplib.error_perm, ftplib.error_temp) as exc:
            if renaming and str(exc).startswith("421"):  # the server is closing the connection
                raise _DeliveryUnknown from exc
            self._discard(temp_name)
            raise AdapterError(
                f"The server refused to give the upload its final name '{name}'. Nothing was delivered."
            ) from exc
        except Exception as exc:
            if renaming:
                raise _DeliveryUnknown from exc
            self._discard(temp_name)
            raise

    def _discard(self, name: str) -> None:
        try:
            self._ftp.delete(name)
        except Exception:
            logger.debug("Could not remove a partial upload.", exc_info=True)


def _wire(text: str) -> str:
    """UTF-8 bytes as the latin-1 text ftplib is set up to send."""
    return text.encode("utf-8").decode("latin-1")


def _shut_down(sock: socket.socket | None) -> None:
    """Wake up whichever thread is waiting on `sock`."""
    if sock is None:
        return
    try:
        # Not SSLSocket.shutdown, which drops the TLS state under the other thread.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


def _read_at_most(read: Callable[[int], bytes], max_bytes: int) -> bytes:
    """Up to `max_bytes`, plus one byte if there is more."""
    data = bytearray()
    while len(data) <= max_bytes:
        chunk = read(min(_CHUNK, max_bytes + 1 - len(data)))
        if not chunk:
            break
        data += chunk
    return bytes(data)


def _too_many_entries() -> AdapterError:
    return AdapterError(f"The folder has more than {_MAX_ENTRIES} entries, too many to list.")


def _unknown_listing() -> AdapterError:
    return AdapterError("The FTP server's folder listing is in a format this adapter doesn't know.")


def _parse_mlsd(lines: list[str]) -> list[_Entry]:
    entries = []
    for line in lines:
        # "type=file;size=5; name". A value can contain a space.
        facts_text, _, name = line.partition("; ")
        facts = {}
        for fact in facts_text.split(";"):
            key, _, value = fact.partition("=")
            facts[key.lower()] = value
        if "type" not in facts or not name:
            raise _unknown_listing()
        modified = None
        try:
            modified = datetime.datetime.strptime(
                facts.get("modify", "")[:14], "%Y%m%d%H%M%S"
            ).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            pass
        size = facts.get("size", "")
        entries.append(
            _Entry(
                name,
                int(size) if size.isdecimal() else None,
                modified,
                facts["type"].lower() == "file",
            )
        )
    return entries


# "-rw-r--r--   1 owner group   1234 Dec 23 12:00 name". The owner and group can
# contain spaces, and a device has "major, minor" for a size.
_UNIX_LINE = re.compile(
    r"^([a-zA-Z-])[-a-zA-Z]{9}[.+@]?\s+\d+\s+(?:\S+\s+)+?(\d+)\s+"
    r"(?:\S+\s+\d{1,2}|\d{1,2}\s+\S+|\d{4}-\d\d-\d\d)\s+(?:\d{1,2}:\d\d|\d{4})\s(.+)$"
)
# "12-23-26  09:15AM       1234 name" (IIS)
_DOS_LINE = re.compile(
    r"^\d\d-\d\d-\d\d(?:\d\d)?\s+\d\d:\d\d(?:[AP]M)?\s+(<[A-Z]+>|\d+)\s(.+)$", re.IGNORECASE
)


def _parse_list(lines: list[str]) -> list[_Entry]:
    """The two LIST formats in common use. Their times have no time zone and
    often no year, so they are left out rather than guessed."""
    entries = []
    for line in lines:
        if match := _UNIX_LINE.match(line):
            kind, size, name = match.groups()
            if kind == "l":
                name = name.partition(" -> ")[0]
            entries.append(_Entry(name, int(size), None, kind == "-"))
        elif match := _DOS_LINE.match(line):
            size, name = match.groups()
            is_file = size.isdecimal()
            entries.append(_Entry(name, int(size) if is_file else 0, None, is_file))
        elif not line.startswith("total "):
            # Skipping it could hide a file, and let a put replace it.
            raise _unknown_listing()
    return entries


def _name_problem(drop: FileDropSettings, name: str) -> str | None:
    """Why `name` can't be a file of this drop, or None."""
    if "/" in name or "\\" in name:
        return "it must be a file name without a folder"
    if not name or name.startswith(".") or has_control_characters(name):
        return "hidden files and names with control characters are not allowed"
    if not any(fnmatchcase(name, pattern) for pattern in drop.patterns):
        return "it doesn't match this drop's file name patterns"
    return None


def _decode(drop: FileDropSettings, raw: bytes) -> str:
    try:
        text = raw.decode(drop.encoding).removeprefix("\ufeff")
    except UnicodeError as exc:
        raise AdapterError(f"The file is not valid {drop.encoding} text.") from exc
    # EBCDIC files end lines with NEL. Elsewhere it is just an odd character.
    return text.replace("\x85", "\n") if _is_ebcdic(drop.encoding) else text


def _is_ebcdic(encoding: str) -> bool:
    return "a".encode(encoding) == b"\x81"


def _parse_csv(
    drop: FileDropSettings, text: str
) -> tuple[list[str], list[dict[str, str]], list[dict[str, Any]]]:
    # strict: a broken or unclosed quoted value is an error instead of a merged row.
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=drop.delimiter, strict=True)
    columns = [column.name for column in drop.columns]
    rows: list[dict[str, str]] = []
    bad_rows: list[dict[str, Any]] = []
    header_pending = drop.has_header
    try:
        for values in reader:
            if not values:
                continue
            if header_pending:
                header_pending = False
                if columns and values != columns:
                    raise AdapterError("The file's header line doesn't match the configured columns.")
                if len(set(values)) != len(values):
                    raise AdapterError("The file's header line has the same column name twice.")
                columns = values
            elif len(values) == len(columns):
                rows.append(dict(zip(columns, values)))
            else:
                bad_rows.append({"line": reader.line_num, "values": values})
    except csv.Error as exc:
        raise AdapterError(f"Line {reader.line_num} is not valid CSV: {exc}") from exc
    return columns, rows, bad_rows


def _parse_fixed_width(drop: FileDropSettings, text: str) -> tuple[list[str], list[dict[str, str]]]:
    # Not splitlines(), which also breaks on form feeds and other characters.
    rows = [
        {c.name: line[c.start - 1 : c.start - 1 + c.width].strip(" ") for c in drop.columns}
        for line in re.split(r"\r\n|\r|\n", text)
        if line
    ]
    return [column.name for column in drop.columns], rows


def _csv_field(drop: FileDropSettings, value: str, columns: int) -> str:
    # An empty value alone on its line would look like a blank line.
    if any(char in value for char in (drop.delimiter, '"', "\r", "\n")) or (not value and columns == 1):
        return '"' + value.replace('"', '""') + '"'
    return value


def _build_file(drop: FileDropSettings, rows: list[dict[str, str]]) -> bytes:
    newline = "\r\n" if drop.line_ending == "crlf" else "\n"
    names = [column.name for column in drop.columns]
    for number, row in enumerate(rows, 1):
        for name in names:
            # NUL, NEL and the byte order mark: readers drop them or split on them.
            if any(char in row[name] for char in "\0\x85\ufeff"):
                raise AdapterError(f"Row {number}: '{name}' contains an unsupported character.")
    if drop.format == "csv":
        # Not csv.writer: before 3.11.9 and 3.12.3 it leaves a lone \r unquoted.
        lines = [names] if drop.has_header else []
        lines += [[row[name] for name in names] for row in rows]
        text = "".join(
            drop.delimiter.join(_csv_field(drop, value, len(names)) for value in values) + newline
            for values in lines
        )
    else:
        length = max(c.start + c.width - 1 for c in drop.columns)
        lines = []
        for number, row in enumerate(rows, 1):
            line = [" "] * length
            for column in drop.columns:
                value = row[column.name]
                if len(value) > column.width:
                    raise AdapterError(
                        f"Row {number}: '{column.name}' is longer than its {column.width} characters."
                    )
                if "\r" in value or "\n" in value:
                    raise AdapterError(f"Row {number}: '{column.name}' contains a line break.")
                line[column.start - 1 : column.start - 1 + len(value)] = value
            lines.append("".join(line) + newline)
        text = "".join(lines)
    try:
        data = text.encode(drop.encoding)
        # Some East Asian encodings swap a character for a similar one.
        unchanged = data.decode(drop.encoding) == text
    except UnicodeError:
        unchanged = False
    if not unchanged:
        raise AdapterError(f"A value can't be written as {drop.encoding} text.")
    return data


class FileDropAdapter(BaseAdapter):
    adapter_type = "file_drop"

    def __init__(self, adapter_id: str, settings: FileDropAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._tool_index: dict[str, tuple[Callable[..., Any], FileDropSettings]] = {}
        self._rename_lock = threading.Lock()

    # --- discovery -----------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        if self.settings.protocol == "ftp":
            logger.warning(
                "File drop adapter '%s' uses plain FTP: file contents, and any username and "
                "password, cross the network unencrypted. Use sftp or ftps outside a lab or "
                "isolated network.",
                self.adapter_id,
            )
        tools = []
        for drop in self.settings.drops:
            tools += [self._list_tool(drop), self._read_tool(drop)]
            if drop.write and self.settings.allow_write_operations:
                tools.append(self._put_tool(drop))
        return tools

    def _tool(
        self,
        operation: str,
        run: Callable[..., Any],
        drop: FileDropSettings,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        **metadata: Any,
    ) -> ToolDefinition:
        name = f"{self.adapter_id}_{operation}_{queue_tool_suffix(drop.name)}"
        self._tool_index[name] = (run, drop)
        write = operation == "put"
        return ToolDefinition(
            name=name,
            description=f"{description} {drop.description}".strip(),
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            metadata={
                "adapter_type": self.adapter_type,
                "adapter_id": self.adapter_id,
                "file_drop": drop.name,
                "file_drop_operation": operation,
                "write": write,
                "side_effect": "write" if write else "read",
                **metadata,
            },
        )

    def _list_tool(self, drop: FileDropSettings) -> ToolDefinition:
        return self._tool(
            "list",
            self._list,
            drop,
            f"List the files in the '{drop.name}' file drop, newest first when the server gives "
            "their times.",
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": self.settings.max_list_results,
                    "description": "Most files to return.",
                }
            },
            [],
        )

    def _read_tool(self, drop: FileDropSettings) -> ToolDefinition:
        return self._tool(
            "read",
            self._read,
            drop,
            f"Read one file from the '{drop.name}' file drop as rows. All values are text."
            + (
                " 'bad_rows' holds lines that don't fit the columns, such as trailers."
                if drop.format == "csv"
                else ""
            ),
            {
                "filename": {
                    "type": "string",
                    "minLength": 1,
                    "description": "A file name from the list tool.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Rows to skip, to read a long file in parts.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": drop.max_rows,
                    "description": "Most rows to return.",
                },
            },
            ["filename"],
        )

    def _put_tool(self, drop: FileDropSettings) -> ToolDefinition:
        columns: dict[str, Any] = {}
        for column in drop.columns:
            columns[column.name] = {"type": "string"}
            if column.width is not None:
                columns[column.name]["maxLength"] = column.width
        return self._tool(
            "put",
            self._put,
            drop,
            f"Deliver a new file to the '{drop.name}' file drop, built from rows. Refuses a "
            "name that is taken. Other systems may process the file at once.",
            {
                "filename": {"type": "string", "pattern": _NEW_NAME},
                "rows": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": drop.max_rows,
                    "items": {
                        "type": "object",
                        "properties": columns,
                        "required": list(columns),
                        "additionalProperties": False,
                    },
                },
            },
            ["filename", "rows"],
            audit_log_arguments=["filename"],
        )

    # --- calls ---------------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        run, drop = self._tool_index[tool_name]
        return await asyncio.to_thread(run, drop, **arguments)

    def _list(self, drop: FileDropSettings, limit: int | None = None) -> dict[str, Any]:
        def scan(session: _SftpSession | _FtpSession) -> list[_Entry]:
            return [
                entry
                for entry in session.listing(drop.folder)
                if entry.is_file and _name_problem(drop, entry.name) is None
            ]

        files = self._with_session(drop, scan)
        files.sort(key=lambda e: (-e.modified.timestamp() if e.modified else 0.0, e.name))
        # A JSON integer may arrive as 5.0.
        shown = files[: int(limit or self.settings.max_list_results)]
        return {
            "drop": drop.name,
            "files": [
                {
                    "filename": entry.name,
                    "size_bytes": entry.size,
                    "modified": entry.modified.isoformat() if entry.modified else None,
                }
                for entry in shown
            ],
            "total_files": len(files),
            "truncated": len(files) > len(shown),
        }

    def _read(
        self, drop: FileDropSettings, filename: str, offset: int = 0, limit: int | None = None
    ) -> dict[str, Any]:
        self._check_name(drop, filename)

        def fetch(session: _SftpSession | _FtpSession) -> bytes:
            entry = session.find(drop.folder, filename)
            if entry is None:
                raise AdapterError(f"There is no file '{filename}' in drop '{drop.name}'.")
            if not entry.is_file:
                raise AdapterError(f"'{filename}' in drop '{drop.name}' is not a regular file.")
            # The server's size can be wrong or old, so the read has its own cap.
            if (entry.size or 0) <= drop.max_file_bytes:
                raw = session.read(drop.folder, filename, drop.max_file_bytes)
                if len(raw) <= drop.max_file_bytes:
                    return raw
            raise AdapterError(f"'{filename}' is larger than max_file_bytes ({drop.max_file_bytes}).")

        raw = self._with_session(drop, fetch)
        text = _decode(drop, raw)
        bad_rows: list[dict[str, Any]] = []
        if drop.format == "csv":
            columns, rows, bad_rows = _parse_csv(drop, text)
        else:
            columns, rows = _parse_fixed_width(drop, text)
        start = int(offset)
        page = rows[start : start + int(limit or drop.max_rows)]
        result = {
            "drop": drop.name,
            "filename": filename,
            "columns": columns,
            "rows": page,
            "offset": start,
            "total_rows": len(rows),
            "truncated": start + len(page) < len(rows),
        }
        if bad_rows:
            result["bad_rows"] = bad_rows[: drop.max_rows]
            result["total_bad_rows"] = len(bad_rows)
        return result

    def _put(
        self, drop: FileDropSettings, filename: str, rows: list[dict[str, str]]
    ) -> dict[str, Any]:
        self._check_name(drop, filename)
        stem = filename.partition(".")[0].rstrip().upper()
        if not re.match(_NEW_NAME, filename) or stem in _WINDOWS_DEVICES:
            raise AdapterError(f"'{filename}' is not a file name this adapter can create.")
        data = _build_file(drop, rows)
        if len(data) > drop.max_file_bytes:
            raise AdapterError(f"The file would be larger than max_file_bytes ({drop.max_file_bytes}).")

        def deliver(session: _SftpSession | _FtpSession) -> None:
            session.check_free(drop.folder, filename)
            session.put(drop.folder, filename, f".{uuid.uuid4().hex}.part", data)

        self._with_session(drop, deliver)
        return {
            "drop": drop.name,
            "filename": filename,
            "rows": len(rows),
            "size_bytes": len(data),
            "delivered": True,
        }

    @staticmethod
    def _check_name(drop: FileDropSettings, filename: str) -> None:
        if problem := _name_problem(drop, filename):
            raise AdapterError(f"Invalid file name for drop '{drop.name}': {problem}.")

    def _target(self) -> _Target:
        env, protocol = self.settings.url_env, self.settings.protocol
        url = _from_env(self.settings.resolve_env, env, "the file server URL")
        try:
            parsed = urlsplit(url)
            port = _DEFAULT_PORTS[protocol] if parsed.port is None else parsed.port
        except ValueError:
            port = 0
        if port == 0:  # raised here, so that the ValueError with the URL in it isn't attached
            raise AdapterError(f"The URL in '{env}' could not be parsed.")
        if parsed.scheme.lower() != protocol:
            raise AdapterError(f"The URL in '{env}' must start with {protocol}://.")
        if not parsed.hostname:
            raise AdapterError(f"The URL in '{env}' must include a host.")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise AdapterError(
                f"The URL in '{env}' must end after the host and port: folders belong in the config, "
                "and special characters in a password must be percent-encoded."
            )
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return _Target(
            host=parsed.hostname,
            port=port,
            where=f"{host}:{port}",
            username=unquote(parsed.username) if parsed.username is not None else None,
            password=unquote(parsed.password) if parsed.password is not None else None,
        )

    def _with_session(self, drop: FileDropSettings, work: Callable[[Any], Any]) -> Any:
        """Connect, run `work` and disconnect, all within timeout_seconds."""
        timeout = self.settings.timeout_seconds
        target = self._target()
        session = (_SftpSession if self.settings.protocol == "sftp" else _FtpSession)(
            self.settings, target, time.monotonic() + timeout, self._rename_lock
        )
        done = threading.Event()

        def watch() -> None:
            if done.wait(timeout):
                return
            # Again and again: the call may be between two sockets just now.
            while not done.wait(0.1):
                session.abort()

        threading.Thread(target=watch, daemon=True).start()
        connected = False
        try:
            session.open()
            connected = True
            return work(session)
        except _DeliveryUnknown as exc:
            raise AdapterError(
                f"The connection to {target.where} failed while the file was getting its final "
                "name. It may or may not have been delivered: list the drop before trying again."
            ) from exc
        except Exception as exc:
            # The clock moves in steps of 16 ms on Windows, so an error the timeout
            # caused can seem to come just before it.
            late = time.monotonic() >= session.deadline - 0.05
            if late or isinstance(exc, TimeoutError):
                raise AdapterError(
                    f"The call to {target.where} timed out after {timeout:g}s."
                ) from (exc if connected else None)  # see below
            if isinstance(exc, AdapterError):
                raise
            if not connected:
                # Only the type, and not chained: the text can quote the URL or password.
                raise AdapterError(
                    f"Could not connect to {target.where}: {type(exc).__name__}"
                ) from None
            raise AdapterError(
                f"The file server at {target.where} failed on drop '{drop.name}': {type(exc).__name__}. "
                "Check that the folder exists and the login may use it."
            ) from exc
        finally:
            session.close()
            done.set()

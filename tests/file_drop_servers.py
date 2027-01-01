"""In-process SFTP and FTP servers over a temp directory, for the file drop
adapter tests. The SFTP one is paramiko's server side. The FTP one speaks just
enough RFC 959 over real TCP (PASV, MLSD or LIST, explicit TLS) for
ftplib to run against it offline.

A name in `links` is served as a symbolic link: lstat and listings report a
link, opening it follows it. That works on systems where tests can't create
real links."""

from __future__ import annotations

import os
import socket
import socketserver
import ssl
import stat
import threading
import time
from pathlib import Path

import paramiko


class _SshAuth(paramiko.ServerInterface):
    def __init__(self, server: SftpTestServer):
        self.server = server

    def get_allowed_auths(self, username):
        return "password,publickey,keyboard-interactive"

    def check_auth_password(self, username, password):
        self.server.passwords_seen.append(password)
        if self.server.drop_at_login:
            self.server.drop_connections()
        if (username, password) != (self.server.user, self.server.password):
            return paramiko.AUTH_FAILED
        if self.server.second_factor:
            return paramiko.AUTH_PARTIALLY_SUCCESSFUL
        return paramiko.AUTH_SUCCESSFUL

    def check_auth_publickey(self, username, key):
        if username != self.server.user or key != self.server.client_key:
            return paramiko.AUTH_FAILED
        if self.server.second_factor:
            return paramiko.AUTH_PARTIALLY_SUCCESSFUL
        return paramiko.AUTH_SUCCESSFUL

    def check_auth_interactive(self, username, submethods):
        self.server.calls.append(("interactive", username))
        return paramiko.InteractiveQuery("", "", ("Code:", False))

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_subsystem_request(self, channel, name):
        time.sleep(self.server.start_delay)
        return super().check_channel_subsystem_request(channel, name)


class _Handle(paramiko.SFTPHandle):
    def stat(self):
        return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))

    def close(self):
        super().close()
        return self.close_result


class _Files(paramiko.SFTPServerInterface):
    def __init__(self, server, *args, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.files = server.server

    def _local(self, path: str) -> Path:
        return self.files.root / path.lstrip("/")

    def _attributes(self, path: Path) -> paramiko.SFTPAttributes:
        if path.name in self.files.links:
            attrs = paramiko.SFTPAttributes()
            attrs.st_mode, attrs.st_size, attrs.st_mtime = stat.S_IFLNK | 0o777, 8, 0
        else:
            attrs = paramiko.SFTPAttributes.from_stat(path.stat())
            attrs.st_size = self.files.wrong_sizes.get(path.name, attrs.st_size)
        for name in self.files.withheld:
            setattr(attrs, name, None)
        attrs.filename = path.name
        return attrs

    def list_folder(self, path):
        folder = self._local(path)
        if not folder.is_dir():
            return paramiko.SFTP_NO_SUCH_FILE
        self.files.calls.append(("list", path))
        names = [entry.name for entry in folder.iterdir()] + list(self.files.links)
        entries = [self._attributes(folder / name) for name in names]
        if self.files.raw_name is not None:
            odd = self._attributes(folder)
            odd.filename = self.files.raw_name
            entries.insert(0, odd)
        return entries

    def lstat(self, path):
        self.files.calls.append(("lstat", path))
        try:
            return self._attributes(self._local(path))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def open(self, path, flags, attr):
        self.files.calls.append(("open", path))
        self.files.open_flags.append(flags)
        if self.files.stall.is_set():
            time.sleep(3)
        local = self._local(path)
        target = self.files.links.get(local.name, local)
        writing = flags & (os.O_WRONLY | os.O_RDWR)
        try:
            fh = open(target, ("xb" if flags & os.O_EXCL else "wb") if writing else "rb")
        except FileExistsError:
            return paramiko.SFTP_FAILURE
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        handle = _Handle(flags)
        handle.readfile = handle.writefile = fh
        handle.close_result = paramiko.SFTP_OK
        if writing and self.files.disk_full:
            handle.write = lambda offset, data: paramiko.SFTP_OK
            handle.close_result = paramiko.SFTP_FAILURE
        return handle

    def remove(self, path):
        self._local(path).unlink()
        return paramiko.SFTP_OK

    def rename(self, oldpath, newpath):
        self.files.calls.append(("rename", newpath))
        action = self.files.on_rename
        if action is not None and action(self) == "drop":
            self.files.drop_connections()
            return paramiko.SFTP_FAILURE
        new = self._local(newpath)
        if new.exists():
            return paramiko.SFTP_FAILURE
        self._local(oldpath).rename(new)
        return paramiko.SFTP_OK


class SftpTestServer:
    def __init__(self, root: Path, user="agent", password="s3cret-pass"):
        self.root, self.user, self.password = root, user, password
        self.host_key = paramiko.ECDSAKey.generate()
        self.client_key = None
        self.links: dict[str, Path] = {}
        self.wrong_sizes: dict[str, int] = {}
        self.raw_name: bytes | None = None  # listed as is, before the files
        self.withheld: tuple[str, ...] = ()  # attributes left out of replies
        self.drop_at_login = False
        self.second_factor = False  # asked for after the key or password
        self.disk_full = False  # noticed only when the file is closed
        self.start_delay = 0.0  # before SFTP starts, after the login
        self.calls: list[tuple[str, str]] = []
        self.open_flags: list[int] = []
        self.more_host_keys: list[paramiko.PKey] = []
        self.passwords_seen: list[str] = []
        self.on_rename = None
        self.stall = threading.Event()
        self._transports: list[paramiko.Transport] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self) -> str:
        return f"sftp://{self.user}:{self.password}@127.0.0.1:{self.port}"

    @property
    def host_key_line(self) -> str:
        return f"{self.host_key.get_name()} {self.host_key.get_base64()}"

    @property
    def open_connections(self) -> int:
        return sum(transport.is_active() for transport in self._transports)

    def _serve(self):
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(sock)
            for key in [self.host_key, *self.more_host_keys]:
                transport.add_server_key(key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, _Files)
            self._transports.append(transport)
            try:
                transport.start_server(event=threading.Event(), server=_SshAuth(self))
            except (OSError, EOFError, paramiko.SSHException):
                pass

    def drop_connections(self):
        for transport in self._transports:
            transport.sock.close()

    def stop(self):
        self._listener.close()
        for transport in self._transports:
            transport.close()


class _FtpHandler(socketserver.StreamRequestHandler):
    server: FtpTestServer

    def setup(self):
        super().setup()
        self.server.open_connections += 1

    def finish(self):
        self.server.open_connections -= 1
        super().finish()

    def reply(self, text: str) -> None:
        self.wfile.write(text.encode("utf-8") + b"\r\n")

    def handle(self):
        server = self.server
        self.cwd = "/"
        self.user = ""
        self.passive = None
        self.private = False
        time.sleep(server.greeting_delay)
        self.reply("220 h\u00e9llo")
        while line := self.rfile.readline():
            text = line.decode("utf-8").rstrip("\r\n")
            command, _, argument = text.partition(" ")
            server.commands.append(text)
            if command == "QUIT":
                return self.reply("221 bye")
            method = getattr(self, f"do_{command.lower()}", None)
            if method is None or command in server.unsupported:
                self.reply("500 unknown command")
                continue
            try:
                if method(argument) == "drop":
                    return
            except OSError:
                self.reply("550 failed")

    def do_auth(self, _):
        if self.server.tls is None:
            return self.reply("502 no TLS")
        self.reply("234 go ahead")
        self.connection = self.server.tls.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb", buffering=0)

    def do_user(self, name):
        self.user = name
        self.reply("331 password please")

    def do_pass(self, password):
        login = (self.user, password)
        ok = self.user == "anonymous" or login == (self.server.user, self.server.password)
        self.reply("230 in" if ok else f"530 no, not {password}")

    def do_pbsz(self, _):
        self.reply("200 ok")

    def do_prot(self, level):
        self.private = level == "P"
        self.reply("200 ok")

    def do_type(self, _):
        self.reply("200 ok")

    def _local(self, path: str) -> Path:
        return self.server.root / (path if path.startswith("/") else f"{self.cwd}/{path}").lstrip("/")

    def do_cwd(self, path):
        if not self._local(path).is_dir():
            return self.reply("550 no such folder")
        self.cwd = path if path.startswith("/") else f"{self.cwd}/{path}"
        self.reply("250 ok")

    def do_pasv(self, _):
        self.passive = socket.create_server(("127.0.0.1", 0))
        port = self.passive.getsockname()[1]
        if self.server.dead_data_port:
            time.sleep(0.4)
        # A wrong host: the client must stay with the one it connected to.
        self.reply(f"227 passive (10,255,255,1,{port >> 8},{port & 255})")

    def _transfer(self, work) -> None:
        self.reply("150 here it comes")
        conn, _ = self.passive.accept()
        self.passive.close()
        if self.private:
            conn = self.server.tls.wrap_socket(conn, server_side=True)
            self.server.sessions_reused.append(conn.session_reused)
        with conn:
            work(conn)
            if self.private and not self.server.abrupt_close:
                try:
                    conn.unwrap()
                except OSError:
                    pass

    def _entries(self):
        for path in sorted(self._local("").iterdir()):
            yield path.name, "dir" if path.is_dir() else "file", path.stat()
        for name in self.server.links:
            yield name, "OS.unix=symlink", None

    def do_mlsd(self, _):
        if self.server.mlsd_lines is not None:
            return self._send_lines(self.server.mlsd_lines)
        if self.server.mlsd_reply:
            return self.reply(self.server.mlsd_reply)
        lines = [
            f"type={kind};size={info.st_size if info else 8};"
            f"modify={time.strftime('%Y%m%d%H%M%S', time.gmtime(info.st_mtime if info else 0))}; {name}"
            for name, kind, info in self._entries()
        ]
        self._send_lines(lines)

    def do_list(self, _):
        if self.server.drip:
            return self._transfer(self._drip)
        if self.server.listing is not None:
            return self._send_lines(self.server.listing)
        marks = {"dir": "d", "file": "-"}
        self._send_lines(
            ["total 4"]
            + [
                f"{marks.get(kind, 'l')}rw-r--r--    1 0        0    {info.st_size if info else 8:>8} "
                f"Dec 23 12:00 {name}{'' if info else ' -> ../secret.csv'}"
                for name, kind, info in self._entries()
            ]
        )

    def _drip(self, conn):
        try:
            for _ in range(50):
                conn.sendall(b"\r\n")
                time.sleep(0.1)
        except OSError:
            pass

    def _send_lines(self, lines):
        data = "".join(line + "\r\n" for line in lines).encode("utf-8", "surrogateescape")
        self._transfer(lambda conn: conn.sendall(data))
        self.reply("226 done")

    def do_retr(self, name):
        data = Path(self.server.links.get(name, self._local(name))).read_bytes()
        if self.server.stall.is_set():
            data = data[:5]
        self._transfer(lambda conn: conn.sendall(data))
        if self.server.stall.is_set():
            time.sleep(3)
        self.reply("426 cut off" if self.server.cut_short else "226 done")

    def do_stor(self, name):
        def receive(conn):
            with open(self._local(name), "wb") as fh:
                while chunk := conn.recv(65536):
                    fh.write(chunk)

        self._transfer(receive)
        if self.server.after_stor is not None:
            self.server.after_stor()
        self.reply("226 stored")

    def do_dele(self, name):
        self._local(name).unlink()
        self.reply("250 gone")

    def do_rnfr(self, name):
        self.rename_from = self._local(name)
        self.reply("350 to what?")

    def do_rnto(self, name):
        if self.server.drop_on_rename:
            return "drop"
        if self.server.refuse_rename:
            return self.reply(self.server.refuse_rename)
        time.sleep(self.server.rename_delay)
        os.replace(self.rename_from, self._local(name))
        self.reply("250 renamed")


class FtpTestServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, root: Path, tls: ssl.SSLContext | None = None):
        super().__init__(("127.0.0.1", 0), _FtpHandler)
        self.root, self.tls = root, tls
        self.user, self.password = "agent", "s3cret-pass"
        self.links: dict[str, Path] = {}
        self.commands: list[str] = []
        self.unsupported: set[str] = set()
        self.listing: list[str] | None = None
        self.mlsd_lines: list[str] | None = None
        self.dead_data_port = False
        self.sessions_reused: list[bool] = []
        self.stall = threading.Event()
        self.cut_short = self.drop_on_rename = self.drip = self.abrupt_close = False
        self.refuse_rename = self.mlsd_reply = ""
        self.open_connections = 0
        self.greeting_delay = self.rename_delay = 0.0
        self.after_stor = None
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def handle_error(self, request, client_address):
        pass  # a client that gives up mid-handshake is part of the tests

    def stop(self):
        self.shutdown()
        self.server_close()

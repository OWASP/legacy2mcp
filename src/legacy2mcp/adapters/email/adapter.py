
"""Read-only IMAP email adapter."""

from __future__ import annotations

import asyncio
import base64
import codecs
import email
import imaplib
import logging
import quopri
import re
import ssl
from email import policy
from email.header import decode_header, make_header
from typing import Any
from urllib.parse import urlsplit

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.email.settings import EmailAdapterSettings
from legacy2mcp.htmltext import html_to_text

logger = logging.getLogger("legacy2mcp.email")

# Never allow user input to become an IMAP command keyword.
_ALLOWED_SEARCH_FIELDS = {"from", "subject", "since", "text"}

_DEFAULT_IMAPS_PORT = 993
_DEFAULT_IMAP_PORT = 143


def _encode_mailbox_name(name: str) -> bytes:
    """Encode a mailbox name using IMAP modified UTF-7."""
    result = bytearray()
    pending = []

    def flush_pending() -> None:
        if not pending:
            return

        encoded = "".join(pending).encode("utf-16-be")
        base64_value = base64.b64encode(encoded)
        modified = base64_value.rstrip(b"=").replace(b"/", b",")
        result.extend(b"&" + modified + b"-")
        pending.clear()

    for character in name:
        codepoint = ord(character)

        if 0x20 <= codepoint <= 0x7E:
            flush_pending()

            if character == "&":
                result.extend(b"&-")
            else:
                result.extend(character.encode("ascii"))
        else:
            pending.append(character)

    flush_pending()
    return bytes(result)


def _quote_mailbox_name(name: str) -> bytes:
    """Encode and safely quote an IMAP mailbox name."""
    encoded = _encode_mailbox_name(name)
    return (
        b'"'
        + encoded.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
        + b'"'
    )


class EmailAdapter(BaseAdapter):
    """Read-only adapter for searching and reading IMAP email."""

    adapter_type = "email"

    def __init__(
        self,
        adapter_id: str,
        settings: EmailAdapterSettings,
        imap_factory: Any | None = None,
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings

        # Tests can inject a fake IMAP implementation.
        self._imap_factory = imap_factory

    def _connect(self) -> Any:
        """Create and authenticate a fresh IMAP connection."""

        try:
            imap_url, username, password = self.settings.resolve_connection()
        except ValueError as exc:
            raise AdapterError(str(exc)) from exc

        parsed = urlsplit(imap_url)

        if parsed.scheme == "imap":
            logger.warning(
                "Email adapter '%s' uses plain IMAP: email credentials and message "
                "data cross the network unencrypted. Use imaps outside a lab or "
                "isolated network.",
                self.adapter_id,
            )

        host = parsed.hostname

        if host is None:
            raise AdapterError("The IMAP server hostname is missing.")

        port = parsed.port or (
            _DEFAULT_IMAPS_PORT
            if parsed.scheme == "imaps"
            else _DEFAULT_IMAP_PORT
        )

        timeout = float(self.settings.timeout_seconds)
        client = None

        try:
            if self._imap_factory is not None:
                client = self._imap_factory(
                    host, port, timeout=timeout
                )
            elif parsed.scheme == "imaps":
                context = ssl.create_default_context()
                client = imaplib.IMAP4_SSL(
                    host,
                    port,
                    ssl_context=context,
                    timeout=timeout,
                )
            else:
                client = imaplib.IMAP4(
                    host,
                    port,
                    timeout=timeout,
                )

            # Apply the configured timeout to the actual network socket.
            sock = getattr(client, "sock", None)
            if sock is not None:
                sock.settimeout(timeout)

            status, _ = client.login(username, password)

            if status != "OK":
                raise AdapterError("IMAP authentication failed.")

            return client

        except AdapterError:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
            raise
        except Exception as exc:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass

            raise AdapterError(
                f"Could not connect to the IMAP server: {type(exc).__name__}."
            ) from exc

    @staticmethod
    def _validate_search_value(value: Any, field: str) -> str:
        """Validate untrusted text before it enters an IMAP search."""
        if not isinstance(value, str):
            raise AdapterError(f"Search field '{field}' must be text.")

        if not value.strip():
            raise AdapterError(f"Search field '{field}' cannot be empty.")

        if len(value) > 500:
            raise AdapterError(f"Search field '{field}' is too long.")

        if re.search(r"[\x00-\x1f\x7f]", value):
            raise AdapterError(
                f"Search field '{field}' contains forbidden control characters."
            )

        if not value.isascii():
            raise AdapterError(
                f"Search field '{field}' must contain ASCII characters only."
            )

        return value

    def _build_search_criteria(
        self, client: Any, arguments: dict[str, Any]
    ) -> list[Any]:
        """Build search criteria using fixed IMAP keywords and quoted values."""
        criteria: list[Any] = []

        for field in ("from", "subject", "since", "text"):
            value = arguments.get(field)

            if value is None:
                continue

            value = self._validate_search_value(value, field)

            if field == "since":
                try:
                    from datetime import datetime

                    datetime.strptime(value, "%d-%b-%Y")
                except ValueError as exc:
                    raise AdapterError(
                        "The 'since' date must use DD-Mon-YYYY format."
                    ) from exc

                criteria.extend(["SINCE", value.upper()])
            else:
                keyword = field.upper()

                # The keyword is fixed by our code. Only the value is quoted.
                quoted_value = imaplib.IMAP4._quote(client, value)
                criteria.extend([keyword, quoted_value])

        if not criteria:
            raise AdapterError(
                "Provide at least one search filter: from, subject, since, or text."
            )

        return criteria


    @staticmethod
    def _validate_uid(uid: Any) -> str:
        """Validate an IMAP message UID."""
        if not isinstance(uid, str):
            raise AdapterError("Message UID must be a string.")

        if not uid or not uid.isascii() or not uid.isdigit():
            raise AdapterError("Message UID must contain only ASCII digits.")

        if int(uid) < 1:
            raise AdapterError("Message UID must be greater than zero.")

        return uid


    def _support_search_sync(self, arguments: dict[str, Any]) -> dict[str, Any]:

        """Search an allowlisted folder and return matching message headers."""
        folder = arguments.get("folder", "INBOX")

        if folder not in self.settings.folders:
            raise AdapterError("The requested mailbox folder is not allowlisted.")

        requested_limit = arguments.get(
            "limit", self.settings.max_messages_per_call
        )

        if (
            not isinstance(requested_limit, int)
            or isinstance(requested_limit, bool)
            or requested_limit < 1
        ):
            raise AdapterError("The search limit must be a positive integer.")

        limit = min(
            requested_limit,
            self.settings.max_messages_per_call,
        )

        client = self._connect()

        try:
            status, _ = client.select(
                _quote_mailbox_name(folder), readonly=True
            )
            if status != "OK":
                raise AdapterError("Could not select the requested mailbox folder.")

            criteria = self._build_search_criteria(client, arguments)

            status, data = client.uid("SEARCH", None, *criteria)
            if status != "OK":
                raise AdapterError("The IMAP server could not complete the search.")

            raw_uids = data[0].split() if data and data[0] else []

            uids = sorted(
                (uid.decode("ascii") for uid in raw_uids),
                key=int,
                reverse=True,
            )[:limit]

            messages = []

            for uid in uids:
                status, fetched = client.uid(
                    "FETCH", uid, "(BODY.PEEK[HEADER])"
                )

                if status != "OK":
                    continue

                header_bytes = next(
                    (
                        item[1]
                        for item in fetched
                        if isinstance(item, tuple)
                        and len(item) > 1
                        and isinstance(item[1], bytes)
                    ),
                    None,
                )

                if header_bytes is None:
                    continue

                message = email.message_from_bytes(
                    header_bytes, policy=policy.default
                )

                messages.append(
                    {
                        "uid": uid,
                        "from": str(message.get("From", "")),
                        "to": str(message.get("To", "")),
                        "subject": str(message.get("Subject", "")),
                        "date": str(message.get("Date", "")),
                    }
                )

            return {
                "folder": folder,
                "count": len(messages),
                "messages": messages,
            }

        finally:
            try:
                client.logout()
            except Exception:
                logger.debug("Could not cleanly close IMAP connection.")


    @staticmethod
    def _tokenize_bodystructure(value: str) -> list[Any]:
        """Tokenize an IMAP BODYSTRUCTURE response safely."""
        pattern = re.compile(
            r'\s*(\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+)'
        )

        tokens = []
        position = 0

        for match in pattern.finditer(value):
            if value[position:match.start()].strip():
                raise AdapterError("Malformed IMAP BODYSTRUCTURE response.")

            token = match.group(1)
            position = match.end()

            if token.startswith('"'):
                token = re.sub(r'\\(.)', r'\1', token[1:-1])
                tokens.append(token)
            elif token.upper() == "NIL":
                tokens.append(None)
            elif token.isascii() and token.isdigit():
                tokens.append(int(token))
            elif token in {"(", ")"}:
                tokens.append(token)
            else:
                tokens.append(token)

        if value[position:].strip():
            raise AdapterError("Malformed IMAP BODYSTRUCTURE response.")

        return tokens

    @staticmethod
    def _parse_bodystructure_tokens(tokens: list[Any]) -> Any:
        """Convert nested IMAP tokens into Python lists."""
        position = 0

        def parse_value():
            nonlocal position

            if position >= len(tokens):
                raise AdapterError("Incomplete IMAP BODYSTRUCTURE response.")

            token = tokens[position]
            position += 1

            if token != "(":
                if token == ")":
                    raise AdapterError("Malformed IMAP BODYSTRUCTURE response.")
                return token

            result = []

            while position < len(tokens) and tokens[position] != ")":
                result.append(parse_value())

            if position >= len(tokens):
                raise AdapterError("Unclosed IMAP BODYSTRUCTURE response.")

            position += 1
            return result

        result = parse_value()

        if position != len(tokens):
            raise AdapterError("Unexpected data in IMAP BODYSTRUCTURE response.")

        if not isinstance(result, list):
            raise AdapterError("Invalid IMAP BODYSTRUCTURE structure.")

        return result

    @classmethod
    def _parse_bodystructure(cls, value: str) -> list[Any]:
        """Parse a complete IMAP BODYSTRUCTURE value."""
        tokens = cls._tokenize_bodystructure(value)
        return cls._parse_bodystructure_tokens(tokens)
    @staticmethod
    def _bodystructure_parts(
        structure: list[Any],
    ) -> list[dict[str, Any]]:
        """Extract MIME part metadata without fetching attachment contents."""

        parts: list[dict[str, Any]] = []

        def parse_params(value: Any) -> dict[str, str]:
            if not isinstance(value, list):
                return {}

            params = {}
            for index in range(0, len(value) - 1, 2):
                name = value[index]
                param_value = value[index + 1]
                if isinstance(name, str) and isinstance(param_value, str):
                    params[name.upper()] = param_value

            return params

        def parse_disposition(value: Any) -> tuple[str | None, dict[str, str]]:
            if not isinstance(value, list) or not value:
                return None, {}

            disposition = value[0]
            if not isinstance(disposition, str):
                return None, {}

            params = parse_params(value[1]) if len(value) > 1 else {}
            return disposition.lower(), params

        def walk(part: list[Any], section: str) -> None:
            if not part:
                raise AdapterError("Invalid MIME body structure.")

            # Multipart structures begin with their child body structures.
            if isinstance(part[0], list):
                children = []
                for item in part:
                    if isinstance(item, list):
                        children.append(item)
                    else:
                        break

                if not children or len(part) <= len(children):
                    raise AdapterError("Invalid multipart body structure.")

                subtype = part[len(children)]
                if not isinstance(subtype, str):
                    raise AdapterError("Invalid multipart subtype.")

                params_index = len(children) + 1
                params = (
                    parse_params(part[params_index])
                    if len(part) > params_index
                    else {}
                )

                disposition_index = len(children) + 2
                disposition, disposition_params = parse_disposition(
                    part[disposition_index]
                    if len(part) > disposition_index
                    else None
                )

                filename = (
                    disposition_params.get("FILENAME")
                    or params.get("NAME")
                )

                if disposition == "attachment" or filename:
                    parts.append({
                        "section": section or "TEXT",
                        "content_type": f"multipart/{subtype.lower()}",
                        "params": params,
                        "encoding": "7bit",
                        "size": 0,
                        "filename": filename,
                        "disposition": disposition,
                    })

                for index, child in enumerate(children, start=1):
                    child_section = (
                        f"{section}.{index}" if section else str(index)
                    )
                    walk(child, child_section)

                return

            if len(part) < 7:
                raise AdapterError("Incomplete MIME body structure.")

            content_type, subtype = part[0], part[1]
            if not isinstance(content_type, str) or not isinstance(subtype, str):
                raise AdapterError("Invalid MIME content type.")

            content_type = content_type.lower()
            subtype = subtype.lower()
            params = parse_params(part[2])

            # MD5 is optional. Find the disposition in the extension fields.
            extension_start = 8 if content_type == "text" else 7
            disposition = None
            disposition_params = {}

            for extension in part[extension_start:extension_start + 2]:
                candidate, candidate_params = parse_disposition(extension)
                if candidate in ("attachment", "inline"):
                    disposition = candidate
                    disposition_params = candidate_params
                    break

            filename = (
                disposition_params.get("FILENAME")
                or params.get("NAME")
            )

            parts.append({
                "section": section or "TEXT",
                "content_type": f"{content_type}/{subtype}",
                "params": params,
                "encoding": (
                    part[5].lower() if isinstance(part[5], str) else "7bit"
                ),
                "size": part[6] if isinstance(part[6], int) else 0,
                "filename": filename,
                "disposition": disposition,
            })

        walk(structure, "")
        return parts

    def _support_read_sync(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Read message headers, text body, and attachment metadata by UID."""

        uid = self._validate_uid(arguments.get("uid"))
        folder = arguments.get("folder", "INBOX")

        if not isinstance(folder, str) or folder not in self.settings.folders:
            raise AdapterError("The requested mailbox folder is not allowlisted.")

        max_bytes = int(self.settings.max_body_bytes)
        client = self._connect()

        def extract_bodystructure(response: Any) -> str:
            """Extract balanced BODYSTRUCTURE parentheses from FETCH metadata."""
            for item in response or []:
                if not isinstance(item, tuple) or not item:
                    continue

                metadata = item[0]
                if not isinstance(metadata, bytes):
                    continue

                match = re.search(rb"\bBODYSTRUCTURE\s+(\()", metadata, re.I)
                if not match:
                    continue

                start = match.start(1)
                depth = 0
                quoted = False
                escaped = False

                for position in range(start, len(metadata)):
                    char = metadata[position]

                    if quoted:
                        if escaped:
                            escaped = False
                        elif char == 92:
                            escaped = True
                        elif char == 34:
                            quoted = False
                        continue

                    if char == 34:
                        quoted = True
                    elif char == 40:
                        depth += 1
                    elif char == 41:
                        depth -= 1
                        if depth == 0:
                            return metadata[start:position + 1].decode("latin-1")

            raise AdapterError("The server returned no valid BODYSTRUCTURE.")

        def extract_literal(response: Any) -> bytes:
            """Extract a literal payload from an IMAP FETCH response."""
            for item in response or []:
                if isinstance(item, tuple) and len(item) == 2:
                    if isinstance(item[1], bytes):
                        return item[1]

            return b""

        def decode_part(raw: bytes, part: dict[str, Any]) -> str:
            """Decode a MIME text part using its declared transfer encoding."""
            encoding = part.get("encoding", "7bit").lower()

            try:
                if encoding == "base64":
                    raw = base64.b64decode(raw)
                elif encoding == "quoted-printable":
                    raw = quopri.decodestring(raw)
            except (ValueError, TypeError):
                raise AdapterError("Could not decode an email body part.")

            charset = part.get("params", {}).get("CHARSET", "utf-8")

            try:
                codecs.lookup(charset)
            except LookupError:
                charset = "utf-8"

            text = raw.decode(charset, errors="replace")

            if part["content_type"] == "text/html":
                text = html_to_text(text)

            return text

        try:
            status, _ = client.select(
                _quote_mailbox_name(folder), readonly=True
            )
            if status != "OK":
                raise AdapterError("Could not open the requested mailbox folder.")

            status, response = client.uid(
                "FETCH",
                uid,
                "(BODY.PEEK[HEADER] BODYSTRUCTURE)",
            )

            if status != "OK":
                raise AdapterError("Could not fetch the requested email.")

            structure_text = extract_bodystructure(response)
            structure = self._parse_bodystructure(structure_text)
            parts = self._bodystructure_parts(structure)

            header_bytes = extract_literal(response)
            message = email.message_from_bytes(
                header_bytes,
                policy=policy.default,
            )

            def decode_header_value(value: Any) -> str | None:
                if value is None:
                    return None
                try:
                    return str(make_header(decode_header(str(value))))
                except (ValueError, LookupError):
                    return str(value)

            attachments = []
            text_parts = []

            for part in parts:
                filename = part.get("filename")
                content_type = part.get("content_type", "")

                if (
                    filename
                    or part.get("disposition") == "attachment"
                    or not content_type.startswith("text/")
                ):
                    attachments.append(
                        {
                            "filename": filename,
                            "content_type": content_type,
                            "size": part.get("size", 0),
                        }
                    )
                elif content_type in ("text/plain", "text/html"):
                    text_parts.append(part)

            # Prefer plain text. Only fetch HTML if no plain-text part exists.
            selected_parts = [
                part for part in text_parts
                if part["content_type"] == "text/plain"
            ]
            if not selected_parts:
                selected_parts = [
                    part for part in text_parts
                    if part["content_type"] == "text/html"
                ]

            body_chunks = []
            remaining = max_bytes
            truncated = False

            for part in selected_parts:
                if remaining <= 0:
                    truncated = True
                    break

                section = part["section"]
                requested = min(remaining, max_bytes)

                status, body_response = client.uid(
                    "FETCH",
                    uid,
                    f"(BODY.PEEK[{section}]<0.{requested}>)",
                )

                if status != "OK":
                    raise AdapterError("Could not fetch an email text part.")

                raw = extract_literal(body_response)

                if len(raw) > remaining:
                    raw = raw[:remaining]
                    truncated = True

                body_chunks.append(decode_part(raw, part))
                remaining -= len(raw)

                if part.get("size", 0) > len(raw):
                    truncated = True

            return {
                "uid": uid,
                "folder": folder,
                "from": decode_header_value(message.get("From")),
                "to": decode_header_value(message.get("To")),
                "subject": decode_header_value(message.get("Subject")),
                "date": message.get("Date"),
                "body": "\n\n".join(body_chunks),
                "truncated": truncated,
                "attachments": attachments,
            }

        finally:
            try:
                client.logout()
            except Exception:
                logger.debug("Could not cleanly close IMAP connection.")

    def _tool_metadata(self, operation: str) -> dict[str, Any]:
        """Return consistent, inspectable metadata for an email tool."""
        return {
            "adapter_type": "email",
            "adapter_id": self.adapter_id,
            "operation": operation,
            "side_effect": "read",
            "read_only": True,
            "transport_security": (
                "insecure" if self.settings.allow_insecure else "tls"
            ),
        }

    def discover_tools(self) -> list[ToolDefinition]:
        """Register the two read-only email tools."""

        return [
            ToolDefinition(
                name=f"{self.adapter_id}_support_search",
                description=(
                    "Search email messages by sender, subject, date, or text. "
                    "Only searches allowlisted folders. Read-only."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "description": "Allowlisted mailbox folder. Defaults to INBOX.",
                        },
                        "from": {
                            "type": "string",
                            "description": "Filter by sender.",
                        },
                        "subject": {
                            "type": "string",
                            "description": "Filter by subject.",
                        },
                        "since": {
                            "type": "string",
                            "description": "Only messages since this date (DD-Mon-YYYY).",
                        },
                        "text": {
                            "type": "string",
                            "description": "Search message text.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Maximum number of messages to return.",
                        },
                    },
                    "additionalProperties": False,
                },
                metadata=self._tool_metadata("support_search"),
            ),
            ToolDefinition(
                name=f"{self.adapter_id}_support_read",
                description=(
                    "Read an email message by UID, including its body and "
                    "attachment metadata. Does not download attachments or "
                    "mark the message as read."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "description": "Allowlisted mailbox folder. Defaults to INBOX.",
                        },
                        "uid": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Unique identifier of the email message.",
                        },
                    },
                    "required": ["uid"],
                    "additionalProperties": False,
                },
                metadata=self._tool_metadata("support_read"),
            ),
        ]


    async def invoke(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> Any:
        """Execute a read-only email operation."""

        if tool_name == f"{self.adapter_id}_support_search":
            return await asyncio.to_thread(
                self._support_search_sync, arguments
            )

        if tool_name == f"{self.adapter_id}_support_read":
            return await asyncio.to_thread(
                self._support_read_sync, arguments
            )

        raise AdapterError(f"Unknown email tool: {tool_name}")

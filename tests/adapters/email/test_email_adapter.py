"""Tests for the read-only IMAP email adapter."""

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.email.adapter import (
    EmailAdapter,
    _encode_mailbox_name,
    _quote_mailbox_name,
)
from legacy2mcp.adapters.email.settings import EmailAdapterSettings


class FakeSocket:
    """Fake network socket that records its configured timeout."""

    def __init__(self):
        self.timeout = None

    def settimeout(self, timeout):
        self.timeout = timeout


class FakeIMAP:
    """Fake IMAP server for testing without a real email account."""

    def __init__(self):
        self.sock = FakeSocket()
        self._encoding = "utf-8"
        self.selected_folder = None
        self.search_arguments = None
        self.fetched_uids = []
        self.fetch_calls = []
        self.logged_out = False

        self.header = (
            b"From: customer@example.com\r\n"
            b"To: support@example.com\r\n"
            b"Subject: Help request\r\n"
            b"Date: Wed, 30 Dec 2026 10:00:00 +0000\r\n"
            b"\r\n"
        )

        self.body = b"Hello from support!"

        self.bodystructure = (
            b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") '
            b'NIL NIL "7BIT" 19 1)'
        )

    def login(self, username, password):
        return "OK", [b"Logged in"]

    def select(self, folder, readonly=False):
        self.selected_folder = folder
        assert readonly is True
        return "OK", [b"3"]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.search_arguments = args
            return "OK", [b"2 7 10"]

        if command == "FETCH":
            uid = args[0]
            fetch_spec = str(args[1])
            self.fetched_uids.append(uid)
            self.fetch_calls.append((uid, fetch_spec))

            if "BODYSTRUCTURE" in fetch_spec:
                metadata = (
                    b"1 (BODY[HEADER] {"
                    + str(len(self.header)).encode()
                    + b"} BODYSTRUCTURE "
                    + self.bodystructure
                    + b")"
                )
                return "OK", [(metadata, self.header)]

            if "BODY.PEEK[HEADER]" in fetch_spec:
                metadata = (
                    b"1 (BODY[HEADER] {"
                    + str(len(self.header)).encode()
                    + b"})"
                )
                return "OK", [(metadata, self.header)]

            if "BODY.PEEK[TEXT]" in fetch_spec:
                metadata = (
                    b"1 (BODY[TEXT] {"
                    + str(len(self.body)).encode()
                    + b"})"
                )
                return "OK", [(metadata, self.body)]

            raise AssertionError(
                f"Unexpected FETCH specification: {fetch_spec}"
            )

        raise AssertionError(f"Unexpected IMAP command: {command}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b"Logged out"]


def make_adapter(monkeypatch, fake=None, **overrides):
    """Create an email adapter using a fake IMAP server."""

    if fake is None:
        fake = FakeIMAP()

    monkeypatch.setenv(
        "TEST_IMAP_URL",
        "imaps://mail.example.com:993",
    )
    monkeypatch.setenv(
        "TEST_IMAP_USER",
        "test-user",
    )
    monkeypatch.setenv(
        "TEST_IMAP_PASSWORD",
        "test-password",
    )

    settings_data = {
        "imap_url_env": "TEST_IMAP_URL",
        "username_env": "TEST_IMAP_USER",
        "password_env": "TEST_IMAP_PASSWORD",
        "folders": ["INBOX", "Support"],
    }

    settings_data.update(overrides)

    settings = EmailAdapterSettings(**settings_data)

    adapter = EmailAdapter(
        adapter_id="mail",
        settings=settings,
        imap_factory=lambda host, port, timeout: fake,
    )

    adapter.discover_tools()

    return adapter, fake


def test_connect_applies_timeout_to_socket(monkeypatch):
    """The configured timeout must be applied to the network socket."""

    adapter, fake = make_adapter(monkeypatch)

    adapter._connect()

    assert fake.sock.timeout == adapter.settings.timeout_seconds


def test_discovers_two_read_only_tools(monkeypatch):
    """The adapter should expose exactly two read-only tools."""

    adapter, _ = make_adapter(monkeypatch)

    tools = adapter.discover_tools()
    tool_names = {tool.name for tool in tools}

    assert tool_names == {
        "mail_support_search",
        "mail_support_read",
    }

    for tool in tools:
        assert tool.metadata.get("read_only") is True


@pytest.mark.asyncio
async def test_search_uses_uid_and_returns_newest_first(monkeypatch):
    """Search should use UIDs and fetch newest messages first."""

    adapter, fake = make_adapter(monkeypatch)

    result = await adapter.invoke(
        "mail_support_search",
        {
            "folder": "INBOX",
            "subject": "Help",
            "limit": 3,
        },
    )

    assert fake.selected_folder == b'"INBOX"'
    assert fake.fetched_uids == ["10", "7", "2"]
    assert fake.search_arguments is not None

    assert isinstance(result, (list, dict))


@pytest.mark.asyncio
async def test_malicious_subject_stays_inside_one_quoted_value(monkeypatch):
    """A malicious subject must not become an additional IMAP command."""

    adapter, fake = make_adapter(monkeypatch)

    malicious_subject = '" OR ALL'

    await adapter.invoke(
        "mail_support_search",
        {
            "folder": "INBOX",
            "subject": malicious_subject,
        },
    )

    criteria = fake.search_arguments

    assert criteria is not None
    assert "ALL" not in criteria

    # The malicious value must remain quoted as one search argument.
    assert any(
        malicious_subject.encode() in str(argument).encode()
        for argument in criteria
    )


@pytest.mark.asyncio
async def test_crlf_subject_is_rejected_before_search(monkeypatch):
    """CRLF characters must be rejected to prevent command injection."""

    adapter, fake = make_adapter(monkeypatch)

    with pytest.raises(AdapterError):
        await adapter.invoke(
            "mail_support_search",
            {
                "folder": "INBOX",
                "subject": "Help\r\nALL",
            },
        )

    assert fake.search_arguments is None
@pytest.mark.asyncio
async def test_non_ascii_subject_is_rejected_before_search(monkeypatch):
    """Non-ASCII search values must be rejected clearly."""

    adapter, fake = make_adapter(monkeypatch)

    with pytest.raises(AdapterError, match="ASCII"):
        await adapter.invoke(
            "mail_support_search",
            {
                "folder": "INBOX",
                "subject": "Müller",
            },
        )

    assert fake.search_arguments is None
@pytest.mark.asyncio
async def test_search_quotes_folder_name_with_spaces(monkeypatch):
    """Mailbox names containing spaces must be quoted correctly."""

    adapter, fake = make_adapter(
        monkeypatch,
        folders=["INBOX", "Support", "Sent Items"],
    )

    await adapter.invoke(
        "mail_support_search",
        {
            "folder": "Sent Items",
            "subject": "Help",
        },
    )

    assert fake.selected_folder == b'"Sent Items"'


@pytest.mark.asyncio
async def test_unallowlisted_folder_is_rejected(monkeypatch):
    """The adapter must not access folders outside its allowlist."""

    adapter, fake = make_adapter(monkeypatch)

    with pytest.raises(AdapterError):
        await adapter.invoke(
            "mail_support_search",
            {
                "folder": "Sent",
                "subject": "Help",
            },
        )

    assert fake.selected_folder is None


@pytest.mark.asyncio
async def test_search_requires_at_least_one_filter(monkeypatch):
    """Search must have at least one search condition."""

    adapter, fake = make_adapter(monkeypatch)

    with pytest.raises(AdapterError):
        await adapter.invoke(
            "mail_support_search",
            {
                "folder": "INBOX",
            },
        )

    assert fake.search_arguments is None


@pytest.mark.asyncio
async def test_unknown_tool_is_rejected(monkeypatch):
    """Unknown tool names should raise AdapterError."""

    adapter, _ = make_adapter(monkeypatch)

    with pytest.raises(AdapterError):
        await adapter.invoke(
            "unknown_tool",
            {},
        )


@pytest.mark.parametrize(
    "uid",
    [
        "",
        "0",
        "-1",
        "abc",
        "12\r\nALL",
        "１２",
    ],
)
def test_invalid_uid_is_rejected(monkeypatch, uid):
    """Invalid UIDs must be rejected before connecting to IMAP."""

    adapter, _ = make_adapter(monkeypatch)

    with pytest.raises(AdapterError):
        adapter._validate_uid(uid)


def test_valid_uid_is_accepted(monkeypatch):
    """A valid positive ASCII UID should be accepted."""

    adapter, _ = make_adapter(monkeypatch)

    assert adapter._validate_uid("12345") == "12345"
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("INBOX", b"INBOX"),
        ("Sent Items", b"Sent Items"),
        ("A&B", b"A&-B"),
        ("Café", b"Caf&AOk-"),
    ],
)
def test_encode_mailbox_name(name, expected):
    """Mailbox names must use IMAP modified UTF-7 encoding."""

    assert _encode_mailbox_name(name) == expected

@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ('Team "A"', b'"Team \\"A\\""'),
        (r"Team\Archive", b'"Team\\\\Archive"'),
    ],
)
def test_quote_mailbox_name_escapes_special_characters(name, expected):
    """Mailbox names must safely escape quotes and backslashes."""

    assert _quote_mailbox_name(name) == expected

def test_body_size_limit_cannot_exceed_100_kb():
    """The configured email body limit must not exceed 100 KB."""

    settings = EmailAdapterSettings(
        imap_url_env="TEST_IMAP_URL",
        username_env="TEST_IMAP_USER",
        password_env="TEST_IMAP_PASSWORD",
    )

    assert settings.max_body_bytes == 102400


def test_body_size_limit_rejects_values_above_100_kb():
    """Reject body limits larger than 100 KB."""

    with pytest.raises(ValueError):
        EmailAdapterSettings(
            imap_url_env="TEST_IMAP_URL",
            username_env="TEST_IMAP_USER",
            password_env="TEST_IMAP_PASSWORD",
            max_body_bytes=102401,
        )
@pytest.mark.asyncio
async def test_support_read_truncates_large_body(monkeypatch):
    """Email bodies must be truncated at the configured byte limit."""

    adapter, fake = make_adapter(
        monkeypatch,
        max_body_bytes=10,
    )

    result = await adapter.invoke(
        "mail_support_read",
        {
            "uid": "10",
            "folder": "INBOX",
        },
    )

    assert result["body"] == "Hello from"
    assert result["truncated"] is True
    assert fake.logged_out is True


@pytest.mark.parametrize(
    "bodystructure, expected_filename",
    [
        (
            '("APPLICATION" "PDF" NIL NIL NIL "BASE64" 123 NIL '
            '("ATTACHMENT" ("FILENAME" "report.pdf")))',
            "report.pdf",
        ),
        (
            '("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" '
            '123 NIL ("ATTACHMENT" NIL))',
            None,
        ),
    ],
)
def test_bodystructure_detects_attachments(
    monkeypatch,
    bodystructure,
    expected_filename,
):
    """Detect attachments with and without a filename."""

    adapter, _ = make_adapter(monkeypatch)

    structure = adapter._parse_bodystructure(bodystructure)
    parts = adapter._bodystructure_parts(structure)

    assert len(parts) == 1
    assert parts[0]["disposition"] == "attachment"
    assert parts[0]["filename"] == expected_filename


@pytest.mark.parametrize(
    "bodystructure, expected",
    [
        (
            '(("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL '
            '"7BIT" 100 5) ("APPLICATION" "PDF" NIL NIL NIL '
            '"BASE64" 123 NIL ("ATTACHMENT" ("FILENAME" "report.pdf"))) '
            '"MIXED" NIL)',
            [
                ("1", "text/plain", None, None),
                ("2", "application/pdf", "report.pdf", "attachment"),
            ],
        ),
        (
            '(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 100 5) '
            '"MIXED" NIL ("ATTACHMENT" ("FILENAME" "bundle.mime")))',
            [
                ("TEXT", "multipart/mixed", "bundle.mime", "attachment"),
                ("1", "text/plain", None, None),
            ],
        ),
        (
            '("APPLICATION" "PDF" NIL NIL NIL "BASE64" 123 NIL '
            '("INLINE" ("FILENAME" "preview.pdf")))',
            [
                ("TEXT", "application/pdf", "preview.pdf", "inline"),
            ],
        ),
    ],
)
def test_bodystructure_handles_multipart_and_inline_attachments(
    monkeypatch,
    bodystructure,
    expected,
):
    """Extract multipart children and attachment dispositions."""

    adapter, _ = make_adapter(monkeypatch)
    structure = adapter._parse_bodystructure(bodystructure)

    parts = adapter._bodystructure_parts(structure)

    actual = [
        (
            part["section"],
            part["content_type"],
            part["filename"],
            part["disposition"],
        )
        for part in parts
    ]

    assert actual == expected


def test_bodystructure_detects_text_attachment_with_md5(monkeypatch):
    """Detect TEXT attachment disposition after optional MD5."""

    adapter, _ = make_adapter(monkeypatch)

    bodystructure = (
        '("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL '
        '"7BIT" 100 5 "md5-value" '
        '("ATTACHMENT" ("FILENAME" "notes.txt")) NIL)'
    )

    structure = adapter._parse_bodystructure(bodystructure)
    parts = adapter._bodystructure_parts(structure)

    assert len(parts) == 1
    assert parts[0]["filename"] == "notes.txt"
    assert parts[0]["disposition"] == "attachment"


def test_transport_security_metadata(monkeypatch):
    """Both tools should expose their transport security level."""

    adapter, _ = make_adapter(monkeypatch)
    tools = adapter.discover_tools()

    assert all(
        tool.metadata["transport_security"] == "tls"
        for tool in tools
    )


def test_plain_imap_warns_and_marks_metadata(monkeypatch, caplog):
    """Plain IMAP should warn and expose insecure transport metadata."""

    adapter, _ = make_adapter(monkeypatch, allow_insecure=True)
    monkeypatch.setenv("TEST_IMAP_URL", "imap://mail.example.com:143")

    tools = adapter.discover_tools()

    assert all(
        tool.metadata["transport_security"] == "insecure"
        for tool in tools
    )

    with caplog.at_level("WARNING", logger="legacy2mcp.email"):
        adapter._connect()

    assert "plain IMAP" in caplog.text

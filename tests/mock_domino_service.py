"""
A tiny fake of the HCL Domino REST API, served on localhost by the Domino
adapter's tests (see `tests/live_server.py`).

Follows the shapes in HCL's `openapi.basis.json`, version 1.3.7 (repo
HCL-TECH-SOFTWARE/Domino-rest-api, commit f4c2801): `AuthResult`, `UserInfo`,
`ListDesignItem`, `KeepForm` with `formModes`, `DominoDocument` with `Form` and
`@meta`, and `ErrorMessage`. It has never been compared with a live server.
All data is synthetic.
"""

from __future__ import annotations

import secrets
import time

from flask import Flask, g, jsonify, request

READER = "CN=MCP Reader/O=Example"
OTHER = "CN=Other User/O=Example"
ADMIN = "CN=Domino Admin/O=Example"

# What each user types as `username` at POST /auth.
LOGIN_NAMES = {"MCP Reader/Example": READER, "Other User/Example": OTHER, "Domino Admin/Example": ADMIN}

CUSTOMER_UNID = "1C62D55D75387684482588DA001F4428"
INVOICE_UNID = "2C62D55D75387684482588DA001F4428"
# A Customer whose Readers field names only Other User.
PROTECTED_UNID = "3C62D55D75387684482588DA001F4428"
# A Customer saved under the form's alias.
ALIAS_UNID = "4C62D55D75387684482588DA001F4428"

_DOCUMENTS = {
    CUSTOMER_UNID: {"Form": "Customer", "Name": "Ada Example", "Color": "Red"},
    INVOICE_UNID: {"Form": "Invoice", "Number": 7},
    PROTECTED_UNID: {"Form": "Customer", "Name": "Hidden Example", "Color": "Blue"},
    ALIAS_UNID: {"Form": "Cust", "Name": "Bob Example", "Color": "Green"},
}
_READERS = {PROTECTED_UNID: {OTHER}}

_TRUE = {"formulaType": "domino", "formula": "@True"}


def _field(name: str, type_: str = "string", access: str = "RW", **more) -> dict:
    return {"name": name, "type": type_, "fieldAccess": access, **more}


def _form(name: str, alias: list[str], **mode) -> dict:
    formulas = {"readAccessFormula": _TRUE, "writeAccessFormula": _TRUE, "deleteAccessFormula": _TRUE}
    return {"formName": name, "alias": alias, "formModes": [{"modeName": "default", **formulas, **mode}]}


_CUSTOMER_FIELDS = [
    _field("Form", access="RO"),
    _field("Name"),
    _field("Color"),
    _field("Hobbies", "array", items={"type": "string"}),
]
_FORMS = {
    "Customer": _form(
        "Customer",
        ["Cust"],
        fields=[*_CUSTOMER_FIELDS, _field("Secret", access="WO")],
        readAccessFields=_CUSTOMER_FIELDS,
    ),
    # No readAccessFields, so `fields` is the fallback.
    "Invoice": _form(
        "Invoice", [], fields=[_field("Form"), _field("Number", "number"), _field("Note", access="WO")]
    ),
}
_LISTS = [
    {"title": "($All)", "isFolder": False, "aliases": []},
    {"title": "Customers", "isFolder": False, "aliases": ["CustomersByName"]},
]


def create_app(passwords: dict[str, str], token_seconds: int = 3600, leeway: int = 5) -> Flask:
    """`passwords` maps a login name to its password. The app records every
    request in `app.config["REQUESTS"]`; `app.config["TOKENS"]` holds the valid
    tokens (clear it to revoke them all); `app.config["FAIL"]` maps a path to the
    (status, body, headers) it answers instead."""
    app = Flask(__name__)
    recorded: list[dict[str, str]] = []
    tokens: dict[str, tuple[str, float]] = {}
    failures: dict[str, tuple[int, str, dict[str, str]]] = {}
    app.config.update(REQUESTS=recorded, TOKENS=tokens, FAIL=failures)

    def error(status: int, message: str):
        return jsonify({"status": status, "message": message}), status

    @app.before_request
    def record_and_authorize():
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        g.user, expires = tokens.get(token, ("", 0.0))
        recorded.append(
            {
                "method": request.method,
                "path": request.path,
                "raw_path": request.environ["REQUEST_URI"].split("?")[0],
                "query": request.query_string.decode(),
                "user": g.user,
            }
        )
        if request.path in failures:
            status, body, headers = failures[request.path]
            return body, status, headers
        if request.path != "/api/v1/auth" and (not g.user or time.time() >= expires):
            return error(401, "Missing or expired token")
        return None

    @app.post("/api/v1/auth")
    def auth():
        body = request.get_json()
        if passwords.get(body["username"]) != body["password"]:
            return error(401, "Invalid credentials or account locked")
        token = secrets.token_urlsafe(24)
        user = LOGIN_NAMES[body["username"]]
        tokens[token] = (user, time.time() + token_seconds)
        return jsonify(
            {
                "bearer": token,
                "claims": {"iss": "FakeDomino", "sub": user, "scopes": body.get("scope", "$DATA")},
                "leeway": leeway,
                "expSeconds": token_seconds,
                "issueDate": "2026-12-16T00:00:00Z",
            }
        )

    @app.get("/api/v1/userinfo")
    def userinfo():
        return jsonify({"sub": g.user, "name": g.user, "names": [g.user, "*"]})

    def unknown_scope():
        scope = request.args.get("dataSource")
        return None if scope == "demo" else error(404, f"A scope definition with that name cannot be found: {scope}")

    @app.get("/api/v1/lists")
    def lists():
        return unknown_scope() or jsonify(_LISTS)

    @app.get("/api/v1/lists/<name>")
    def list_entries(name: str):
        if (refused := unknown_scope()) is not None:
            return refused
        if name not in {item["title"] for item in _LISTS}:
            return error(404, f"The list {name} is not configured for this database")
        entries = [
            {"@unid": unid, "@index": str(i), **document}
            for i, (unid, document) in enumerate(_DOCUMENTS.items(), start=1)
            if g.user in _READERS.get(unid, {g.user}) and (name == "($All)" or document["Form"] != "Invoice")
        ]
        if "key" in request.args:
            entries = [e for e in entries if e.get("Name") == request.args["key"]]
        start, count = int(request.args.get("start", 0)), int(request.args.get("count", 1000))
        return jsonify(entries[start : start + count])

    @app.get("/api/v1/scope/form/<name>")
    def scope_form(name: str):
        if (refused := unknown_scope()) is not None:
            return refused
        return jsonify(_FORMS[name]) if name in _FORMS else error(404, f"No configured form {name} for this scope")

    @app.get("/api/v1/document/<unid>")
    def document(unid: str):
        if (refused := unknown_scope()) is not None:
            return refused
        unid = unid.upper()
        if unid not in _DOCUMENTS:
            return error(404, f"Document {unid} not found")
        if g.user not in _READERS.get(unid, {g.user}):
            return error(403, "Nice try chap, ask before next time")
        return jsonify({"@meta": {"unid": unid, "noteid": 42, "unread": True}, **_DOCUMENTS[unid]})

    return app

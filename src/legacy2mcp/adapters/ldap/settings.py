"""Config model for the `ldap` adapter (`type: ldap` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)

# LDAP attribute descriptors (RFC 4512): a letter, then letters, digits and hyphens.
_LDAP_ATTRIBUTE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")


# Attributes that hold passwords, password hashes or keys. They are never
# searched on or returned, even when a config lists them. Compared without case,
# as LDAP attribute names are case-insensitive.
LDAP_SECRET_ATTRIBUTES = frozenset(
    name.lower()
    for name in (
        "userPassword",
        "unicodePwd",
        "dBCSPwd",
        "lmPwdHistory",
        "ntPwdHistory",
        "supplementalCredentials",
        "msDS-ManagedPassword",
        "msDS-KeyCredentialLink",
        "ms-Mcs-AdmPwd",
        "msLAPS-Password",
        "msLAPS-EncryptedPassword",
        "msLAPS-EncryptedPasswordHistory",
        "msLAPS-EncryptedDSRMPassword",
        "msLAPS-EncryptedDSRMPasswordHistory",
        "unixUserPassword",
        "sambaNTPassword",
        "sambaLMPassword",
        "krbPrincipalKey",
    )
)


LDAP_OPERATIONS = ("find_user", "find_group", "user_groups", "group_members")


def is_ldap_secret_attribute(name: str) -> bool:
    return name.lower() in LDAP_SECRET_ATTRIBUTES


class LdapAdapterSettings(BaseModel):
    """Read-only lookups in an LDAP directory or Active Directory. The model
    only ever supplies attribute values; the adapter builds every filter."""

    model_config = {"extra": "forbid"}

    # Names the environment variable holding the server URL
    # (ldaps://dc1.corp.example:636 or ldap://...) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # Environment variables holding the bind DN and its password. Leave both
    # out for an anonymous bind.
    bind_dn_env: str | None = None
    bind_password_env: str | None = None
    # Upgrade an ldap:// connection with StartTLS before binding.
    start_tls: bool = False
    # Optional environment variable naming a CA bundle file used to verify the
    # server certificate (ldaps:// or StartTLS). The system store otherwise.
    ca_file_env: str | None = None
    # A password bind over plain ldap:// without StartTLS sends the password
    # unencrypted, so it's refused unless this is set (lab or isolated network).
    allow_insecure_credentials: bool = False
    # Every search runs under this DN.
    base_dn: str = Field(min_length=1)
    # Which lookups become tools. Nothing is exposed unless listed here.
    operations: list[Literal["find_user", "find_group", "user_groups", "group_members"]] = Field(
        min_length=1
    )
    # objectClass values that mark a user and a group entry.
    user_object_class: str = "person"
    group_object_class: str = "group"
    # The group attribute that lists member DNs (groupOfNames and AD: member),
    # and the user attribute that lists the groups it belongs to (AD: memberOf;
    # OpenLDAP needs the memberof overlay). group_members searches on the latter.
    member_attribute: str = "member"
    member_of_attribute: str = "memberOf"
    # What the model may filter on (equality only), and what comes back. These
    # are separate decisions: a key you search on often shouldn't be returned.
    # Secret attributes are dropped from both.
    search_attributes: list[str] = Field(min_length=1)
    return_attributes: list[str] = Field(min_length=1)
    # No write tools exist; kept so the safe default is explicit in config.
    allow_write_operations: bool = False
    # Most entries a find_user / find_group / user_groups call returns.
    max_results: int = Field(default=50, ge=1, le=1000)
    # Most members group_members returns, read in pages of page_size.
    max_group_members: int = Field(default=200, ge=1, le=5000)
    page_size: int = Field(default=100, ge=1, le=1000)
    # Connect, receive and each search's server-side time limit.
    timeout_seconds: PositiveFiniteFloat = Field(default=10.0, le=120)

    @model_validator(mode="after")
    def _check(self) -> LdapAdapterSettings:
        if (self.bind_dn_env is None) != (self.bind_password_env is None):
            raise ValueError("bind_dn_env and bind_password_env go together; set both or neither.")
        for label, value in (
            ("user_object_class", self.user_object_class),
            ("group_object_class", self.group_object_class),
            ("member_attribute", self.member_attribute),
            ("member_of_attribute", self.member_of_attribute),
        ):
            if not _LDAP_ATTRIBUTE_NAME.match(value):
                raise ValueError(f"{label}: '{value}' is not a plain LDAP name.")
        for label in ("search_attributes", "return_attributes"):
            names = getattr(self, label)
            for name in names:
                if not _LDAP_ATTRIBUTE_NAME.match(name):
                    raise ValueError(
                        f"{label}: '{name}' is not a plain attribute name (letters, digits, hyphen)."
                    )
            lowered = [n.lower() for n in names]
            duplicates = sorted({n for n in names if lowered.count(n.lower()) > 1})
            if duplicates:
                raise ValueError(f"{label}: {', '.join(duplicates)} listed more than once.")
        if "limit" in {n.lower() for n in self.search_attributes}:
            raise ValueError("search_attributes: 'limit' is reserved for the result cap.")
        if not self.allowed_search_attributes():
            raise ValueError("search_attributes: every listed attribute is a secret one.")
        return self

    def allowed_search_attributes(self) -> list[str]:
        return [n for n in self.search_attributes if not is_ldap_secret_attribute(n)]

    def allowed_return_attributes(self) -> list[str]:
        return [n for n in self.return_attributes if not is_ldap_secret_attribute(n)]

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the LDAP server URL)."
            )
        return value

    def resolve_bind(self) -> tuple[str, str] | None:
        """(bind DN, password), or None for an anonymous bind."""
        if self.bind_dn_env is None or self.bind_password_env is None:
            return None
        values = []
        for env_name in (self.bind_dn_env, self.bind_password_env):
            value = os.environ.get(env_name)
            if not value:
                raise ValueError(
                    f"Environment variable '{env_name}' is not set (required for the LDAP bind)."
                )
            values.append(value)
        return values[0], values[1]

    def resolve_ca_file(self) -> str | None:
        if self.ca_file_env is None:
            return None
        value = os.environ.get(self.ca_file_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.ca_file_env}' is not set (required for the LDAP CA file)."
            )
        return value

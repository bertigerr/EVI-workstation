"""Configuration and `.creds/` resolution for EVI Workstation."""
from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workstation import DOMAINS, MODES

ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class ConfigError(ValueError):
    """Raised when workstation.toml or credential files are invalid."""


class PermissionModeError(PermissionError):
    """Raised when a mutating action is attempted on a read_only account."""


@dataclass(frozen=True, slots=True)
class AccountConfig:
    id: str
    domain: str
    provider: str
    base_url: str
    auth_ref: str
    label: str = ""
    mode: str = "read_only"
    default: bool = False
    ca_bundle: str | None = None
    timeout_sec: int = 15
    max_response_bytes: int = 524_288
    max_snippet_chars: int = 600
    allow_insecure_http: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def display_name(self) -> str:
        return self.label or self.id

    def require_mode(self, required: str) -> None:
        rank = {"read_only": 0, "draft": 1, "read_write": 2}
        if rank[self.mode] < rank[required]:
            raise PermissionModeError(
                f"Account {self.id!r} is in {self.mode!r} mode; action requires {required!r}"
            )


@dataclass(frozen=True, slots=True)
class Credential:
    """Loaded credential record; repr never reveals secret values."""

    type: str
    token: str = ""
    username: str = ""
    password: str = ""
    user_id: str = ""
    header: str = ""

    def __repr__(self) -> str:
        return f"Credential(type={self.type!r}, configured={self.is_configured})"

    @property
    def is_configured(self) -> bool:
        if self.type == "none":
            return True
        if self.type in {"bearer", "header"}:
            return bool(self.token)
        if self.type == "basic":
            return bool(self.username and self.password)
        if self.type == "rocketchat":
            return bool(self.user_id and self.token)
        return False


@dataclass(frozen=True, slots=True)
class WorkstationConfig:
    root: Path
    creds_dir: Path
    accounts: dict[str, AccountConfig]

    @classmethod
    def discover_root(cls, start: Path | None = None) -> Path:
        if env_root := os.environ.get("EVI_WORKSTATION_ROOT"):
            return Path(env_root).expanduser().resolve()
        if start is not None:
            return start.resolve()
        # Default to repository/workbench root (2 levels above src/workstation/config.py)
        return Path(__file__).resolve().parents[2]

    @classmethod
    def load(cls, root: Path | None = None, config_path: Path | None = None) -> WorkstationConfig:
        base = cls.discover_root(root)
        cfg_file = config_path
        if cfg_file is None:
            if env_cfg := os.environ.get("EVI_WORKSTATION_CONFIG"):
                cfg_file = Path(env_cfg).expanduser().resolve()
            else:
                cfg_file = base / "workstation.toml"
        creds_env = os.environ.get("EVI_WORKSTATION_CREDS_DIR")
        creds_dir = Path(creds_env).expanduser().resolve() if creds_env else (base / ".creds")

        if not cfg_file.is_file():
            return cls(root=base, creds_dir=creds_dir, accounts={})

        raw = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
        defaults = raw.get("defaults") or {}
        if not isinstance(defaults, dict):
            raise ConfigError("[defaults] must be a table")
        def_timeout = int(defaults.get("timeout_sec", 15))
        def_max_bytes = int(defaults.get("max_response_bytes", 524_288))
        def_max_snippet = int(defaults.get("max_snippet_chars", 600))

        raw_accounts = raw.get("accounts") or {}
        if not isinstance(raw_accounts, dict):
            raise ConfigError("[accounts] must be a table")

        accounts: dict[str, AccountConfig] = {}
        for acc_id, entry in raw_accounts.items():
            if not ACCOUNT_ID_RE.match(acc_id):
                raise ConfigError(f"Invalid account id: {acc_id!r}")
            if not isinstance(entry, dict):
                raise ConfigError(f"Account {acc_id!r} must be a table")
            domain = str(entry.get("domain", "")).strip()
            if domain not in DOMAINS:
                raise ConfigError(f"Account {acc_id!r} has unsupported domain {domain!r}")
            provider = str(entry.get("provider", "")).strip()
            if not provider:
                raise ConfigError(f"Account {acc_id!r} missing 'provider'")
            base_url = str(entry.get("base_url", "")).strip().rstrip("/")
            if not base_url:
                raise ConfigError(f"Account {acc_id!r} missing 'base_url'")
            mode = str(entry.get("mode", "read_only")).strip()
            if mode not in MODES:
                raise ConfigError(f"Account {acc_id!r} has invalid mode {mode!r}")
            auth_ref = str(entry.get("auth_ref", acc_id)).strip()
            if not ACCOUNT_ID_RE.match(auth_ref):
                raise ConfigError(f"Account {acc_id!r} has invalid auth_ref {auth_ref!r}")
            known = {
                "domain", "provider", "base_url", "auth_ref", "label", "mode", "default",
                "ca_bundle", "timeout_sec", "max_response_bytes", "max_snippet_chars",
                "allow_insecure_http",
            }
            extra = {k: v for k, v in entry.items() if k not in known}
            accounts[acc_id] = AccountConfig(
                id=acc_id,
                domain=domain,
                provider=provider,
                base_url=base_url,
                auth_ref=auth_ref,
                label=str(entry.get("label", "")).strip(),
                mode=mode,
                default=bool(entry.get("default", False)),
                ca_bundle=str(entry["ca_bundle"]).strip() if entry.get("ca_bundle") else None,
                timeout_sec=int(entry.get("timeout_sec", def_timeout)),
                max_response_bytes=int(entry.get("max_response_bytes", def_max_bytes)),
                max_snippet_chars=int(entry.get("max_snippet_chars", def_max_snippet)),
                allow_insecure_http=bool(entry.get("allow_insecure_http", False)),
                extra=extra,
            )
        return cls(root=base, creds_dir=creds_dir, accounts=accounts)

    def accounts_for_domain(self, domain: str) -> list[AccountConfig]:
        return [a for a in self.accounts.values() if a.domain == domain]

    def resolve_accounts(self, domain: str, account_selector: str | None = None) -> list[AccountConfig]:
        """Resolve one account, default account for domain, or all accounts ('all')."""
        domain_accounts = self.accounts_for_domain(domain)
        if not domain_accounts:
            raise ConfigError(f"No accounts configured for domain {domain!r}")
        if account_selector == "all":
            return domain_accounts
        if account_selector:
            acc = self.accounts.get(account_selector)
            if acc is None:
                raise ConfigError(f"Unknown account {account_selector!r}")
            if acc.domain != domain:
                raise ConfigError(
                    f"Account {account_selector!r} belongs to domain {acc.domain!r}, not {domain!r}"
                )
            return [acc]
        defaults = [a for a in domain_accounts if a.default]
        if len(defaults) == 1:
            return defaults
        if len(domain_accounts) == 1:
            return domain_accounts
        ids = ", ".join(a.id for a in domain_accounts)
        raise ConfigError(
            f"Multiple accounts configured for {domain!r} ({ids}); pass --account <id> or --account all"
        )

    def cred_path(self, auth_ref: str) -> Path:
        if not ACCOUNT_ID_RE.match(auth_ref):
            raise ConfigError(f"Invalid auth_ref: {auth_ref!r}")
        cand = (self.creds_dir / f"{auth_ref}.json").resolve()
        creds_resolved = self.creds_dir.resolve()
        if creds_resolved not in cand.parents:
            raise ConfigError(f"Credential path escapes creds_dir: {auth_ref!r}")
        return cand

    def has_credential(self, auth_ref: str) -> bool:
        try:
            cred = self.load_credential(auth_ref)
            return cred.is_configured
        except (ConfigError, OSError, ValueError):
            return False

    def load_credential(self, auth_ref: str) -> Credential:
        path = self.cred_path(auth_ref)
        if not path.is_file():
            raise ConfigError(f"Missing credential file for {auth_ref!r}: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ConfigError(f"Credential file for {auth_ref!r} must be a JSON object")
        ctype = str(raw.get("type", "bearer")).strip()
        if ctype not in {"none", "bearer", "basic", "rocketchat", "header"}:
            raise ConfigError(f"Unsupported credential type {ctype!r} for {auth_ref!r}")
        cred = Credential(
            type=ctype,
            token=str(raw.get("token", "")),
            username=str(raw.get("username", "")),
            password=str(raw.get("password", "")),
            user_id=str(raw.get("user_id", "")),
            header=str(raw.get("header", "")),
        )
        if not cred.is_configured:
            raise ConfigError(f"Incomplete credential fields for {auth_ref!r} (type={ctype!r})")
        return cred

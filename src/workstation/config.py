"""Configuration and `.creds/` resolution for EVI Workstation."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workstation import DOMAINS, MODES

ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_PASS_RE = re.compile(r"^[A-Za-z0-9._/@-]{1,200}$")
_OP_URI_RE = re.compile(r"^op://[A-Za-z0-9._ -]{1,128}/[A-Za-z0-9._ -]{1,128}/[A-Za-z0-9._ -]{1,128}$")
_SECRET_REF_SCHEMES = ("env://", "file://", "keyring://", "pass://", "op://", "systemd-creds://")
_MAX_CRED_FILE_BYTES = 65_536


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
        raw_cand = self.creds_dir / f"{auth_ref}.json"
        if raw_cand.is_symlink():
            raise ConfigError(f"Credential file for {auth_ref!r} must not be a symlink: {raw_cand}")
        cand = raw_cand.resolve()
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

    def credential_permission_issue(self, auth_ref: str) -> str:
        """Return a short security warning if a credential file is missing strict 0600/ownership."""
        try:
            path = self.cred_path(auth_ref)
        except ConfigError as exc:
            return str(exc)
        if path.is_symlink():
            return "symlink_cred"
        if not path.exists():
            return ""
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return "unsafe_cred_file"
        if os.name == "posix":
            if st.st_uid != os.getuid():
                return "wrong_owner"
            if stat.S_IMODE(st.st_mode) & 0o077:
                return f"insecure_perms:{stat.S_IMODE(st.st_mode):04o}"
        return ""

    def load_credential(self, auth_ref: str) -> Credential:
        path = self.cred_path(auth_ref)
        if path.is_symlink():
            raise ConfigError(f"Credential file for {auth_ref!r} must not be a symlink: {path}")
        if not path.exists():
            raise ConfigError(f"Missing credential file for {auth_ref!r}: {path}")
        raw_text = _read_private_file_text(path)
        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON in credential file for {auth_ref!r}: {exc.msg}") from None
        if not isinstance(raw, dict):
            raise ConfigError(f"Credential file for {auth_ref!r} must be a JSON object")
        ctype = str(raw.get("type", "bearer")).strip()
        if ctype not in {"none", "bearer", "basic", "rocketchat", "header"}:
            raise ConfigError(f"Unsupported credential type {ctype!r} for {auth_ref!r}")
        cred = Credential(
            type=ctype,
            token=_resolve_field_secret(str(raw.get("token", ""))),
            username=_resolve_field_secret(str(raw.get("username", ""))),
            password=_resolve_field_secret(str(raw.get("password", ""))),
            user_id=_resolve_field_secret(str(raw.get("user_id", ""))),
            header=str(raw.get("header", "")).strip(),
        )
        if not cred.is_configured:
            raise ConfigError(f"Incomplete credential fields for {auth_ref!r} (type={ctype!r})")
        return cred


def _read_private_file_text(path: Path) -> str:
    expanded = path.expanduser()
    if expanded.is_symlink():
        raise ConfigError(f"Secret file must not be a symlink: {expanded}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(expanded, flags)
    except OSError as exc:
        raise ConfigError(f"Cannot safely open secret file {expanded}: {exc}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ConfigError(f"Secret file must be a regular single-link file: {expanded}")
        if os.name == "posix":
            if st.st_uid != os.getuid():
                raise ConfigError(f"Secret file {expanded} is not owned by the current user")
            mode = stat.S_IMODE(st.st_mode)
            if mode & 0o077:
                raise ConfigError(
                    f"Credential file {expanded} has overly permissive mode {mode:04o}; run chmod 600 {expanded}"
                )
        if st.st_size > _MAX_CRED_FILE_BYTES:
            raise ConfigError(f"Credential file exceeds size limit: {expanded}")
        data = os.read(fd, _MAX_CRED_FILE_BYTES + 1)
        if len(data) > _MAX_CRED_FILE_BYTES:
            raise ConfigError(f"Credential file exceeds size limit: {expanded}")
        return data.decode("utf-8").strip()
    finally:
        os.close(fd)


def _run_secret_cli(argv: list[str], label: str) -> str:
    exe = shutil.which(argv[0])
    if not exe:
        raise ConfigError(f"{label} binary {argv[0]!r} is not installed")
    try:
        proc = subprocess.run(
            [exe, *argv[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ConfigError(f"{label} credential lookup failed") from None
    if proc.returncode != 0:
        raise ConfigError(f"{label} credential lookup failed (exit {proc.returncode})")
    return proc.stdout.strip()


def _resolve_field_secret(raw: str) -> str:
    val = raw.strip()
    if not val or not any(val.startswith(s) for s in _SECRET_REF_SCHEMES):
        return val
    if val.startswith("env://"):
        var = val.removeprefix("env://").strip()
        if not _ENV_VAR_RE.fullmatch(var):
            raise ConfigError(f"Invalid env:// variable name: {var!r}")
        return os.environ.get(var, "").strip()
    if val.startswith("file://"):
        return _read_private_file_text(Path(val.removeprefix("file://")))
    if val.startswith("keyring://"):
        svc, sep, acc = val.removeprefix("keyring://").partition("/")
        if not sep or not _SAFE_SEG_RE.fullmatch(svc) or not _SAFE_SEG_RE.fullmatch(acc):
            raise ConfigError("keyring:// must use keyring://<service>/<account>")
        if sys.platform == "darwin":
            return _run_secret_cli(["security", "find-generic-password", "-s", svc, "-a", acc, "-w"], "Keychain")
        return _run_secret_cli(["secret-tool", "lookup", "service", svc, "account", acc], "Secret Service")
    if val.startswith("pass://"):
        entry = val.removeprefix("pass://").strip().lstrip("/")
        if not entry or entry.startswith("-") or ".." in Path(entry).parts or not _SAFE_PASS_RE.fullmatch(entry):
            raise ConfigError("Invalid pass:// secret reference")
        out = _run_secret_cli(["pass", "show", "--", entry], "pass")
        return out.splitlines()[0].strip() if out else ""
    if val.startswith("op://"):
        if not _OP_URI_RE.fullmatch(val):
            raise ConfigError("Invalid op:// secret reference")
        return _run_secret_cli(["op", "read", "--no-newline", val], "1Password CLI")
    if val.startswith("systemd-creds://"):
        target = val.removeprefix("systemd-creds://").strip()
        if not target or ".." in Path(target).parts:
            raise ConfigError("Invalid systemd-creds:// reference")
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
        if cred_dir and "/" not in target and _SAFE_SEG_RE.fullmatch(target):
            return _read_private_file_text(Path(cred_dir) / target)
        if target.startswith("/"):
            p = Path(target)
            if p.is_symlink() or not p.is_file():
                raise ConfigError(f"Invalid systemd-creds path: {p}")
            return _run_secret_cli(["systemd-creds", "decrypt", "--", str(p), "-"], "systemd-creds")
        raise ConfigError("systemd-creds:// requires CREDENTIALS_DIRECTORY or absolute .cred path")
    return val

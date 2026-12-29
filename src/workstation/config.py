"""Configuration and `.creds/` resolution for EVI Workstation."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workstation import DOMAINS, MODES

ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SECRET_REF_SCHEMES = ("env://", "file://", "dotenv://")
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
    enabled: bool = True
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
                "domain", "provider", "base_url", "auth_ref", "label", "mode", "enabled", "default",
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
                enabled=bool(entry.get("enabled", True)),
                default=bool(entry.get("default", False)),
                ca_bundle=str(entry["ca_bundle"]).strip() if entry.get("ca_bundle") else None,
                timeout_sec=int(entry.get("timeout_sec", def_timeout)),
                max_response_bytes=int(entry.get("max_response_bytes", def_max_bytes)),
                max_snippet_chars=int(entry.get("max_snippet_chars", def_max_snippet)),
                allow_insecure_http=bool(entry.get("allow_insecure_http", False)),
                extra=extra,
            )
        return cls(root=base, creds_dir=creds_dir, accounts=accounts)

    def accounts_for_domain(self, domain: str, *, include_disabled: bool = False) -> list[AccountConfig]:
        return [a for a in self.accounts.values() if a.domain == domain and (include_disabled or a.enabled)]

    def resolve_accounts(self, domain: str, account_selector: str | None = None) -> list[AccountConfig]:
        """Resolve one account, default account for domain, or all enabled accounts ('all')."""
        if account_selector and account_selector != "all":
            acc = self.accounts.get(account_selector)
            if acc is None:
                raise ConfigError(f"Unknown account {account_selector!r}")
            if acc.domain != domain:
                raise ConfigError(
                    f"Account {account_selector!r} belongs to domain {acc.domain!r}, not {domain!r}"
                )
            if not acc.enabled:
                raise ConfigError(f"Account {account_selector!r} is disabled")
            return [acc]
        domain_accounts = self.accounts_for_domain(domain)
        if not domain_accounts:
            raise ConfigError(f"No enabled accounts configured for domain {domain!r}")
        if account_selector == "all":
            return domain_accounts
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


def _open_dotenv(path: Path) -> int:
    # Walk by directory descriptor: O_NOFOLLOW on the last component alone
    # would still allow a symlinked ancestor (or a directory swap).
    if path.anchor != "/" or ".." in path.parts or not path.name:
        raise ConfigError("dotenv:// requires an absolute file path without '..'")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open("/", flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)


def _read_private_file_text(path: Path, *, dotenv: bool = False) -> str:
    expanded = path if dotenv else path.expanduser()
    if expanded.is_symlink():
        raise ConfigError(f"Secret file must not be a symlink: {expanded}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _open_dotenv(expanded) if dotenv else os.open(expanded, flags)
    except OSError as exc:
        raise ConfigError(f"Cannot safely open secret file {expanded}: {exc}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ConfigError(f"Secret file must be a regular file without hard links: {expanded}")
        if os.name == "posix":
            if st.st_uid != os.getuid():
                raise ConfigError(f"Secret file {expanded} is not owned by the current user")
            mode = stat.S_IMODE(st.st_mode)
            if mode & 0o077:
                raise ConfigError(
                    f"Credential file {expanded} has overly permissive mode {mode:04o}; run chmod 600 {expanded}"
                )
            if dotenv and mode != 0o600:
                raise ConfigError("dotenv:// file must have mode 0600")
        if st.st_size > _MAX_CRED_FILE_BYTES:
            raise ConfigError(f"Credential file exceeds size limit: {expanded}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(_MAX_CRED_FILE_BYTES + 1)
        if len(data) > _MAX_CRED_FILE_BYTES:
            raise ConfigError(f"Credential file exceeds size limit: {expanded}")
        try:
            return data.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raise ConfigError("Credential file must use UTF-8") from None
    finally:
        os.close(fd)


def _dotenv_secret(ref: str) -> str:
    path, _, name = ref.removeprefix("dotenv://").partition("#")
    if not path.startswith("/") or "\0" in path or not _ENV_VAR_RE.fullmatch(name):
        raise ConfigError("Expected dotenv:///absolute/path/config.env#VARIABLE")
    text = _read_private_file_text(Path(path), dotenv=True)
    value: str | None = None
    for line in text.splitlines():
        key, sep, raw = line.strip().partition("=")
        if not sep or re.sub(r"^export\s+", "", key).strip() != name:
            continue
        if value is not None:
            raise ConfigError("Duplicate variable in dotenv file")
        raw = raw.strip()
        if raw.startswith(("'", '"')):
            match = re.fullmatch(r"""(['"])(.*?)\1(?:\s+#.*)?""", raw)
            if not match:
                raise ConfigError("Malformed quoted dotenv value")
            value = match[2]
        else:
            value = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
    if not value or not value.strip() or "\0" in value:
        raise ConfigError("Requested dotenv variable is missing or empty")
    return value


def _resolve_field_secret(raw: str) -> str:
    val = raw.strip()
    if val.startswith(("keyring://", "pass://", "op://", "systemd-creds://", "vault://")):
        raise ConfigError("Unsupported credential reference; use env://, file:// or dotenv://")
    if not val or not any(val.startswith(s) for s in _SECRET_REF_SCHEMES):
        return val
    if val.startswith("dotenv://"):
        return _dotenv_secret(val)
    if val.startswith("env://"):
        var = val.removeprefix("env://").strip()
        if not _ENV_VAR_RE.fullmatch(var):
            raise ConfigError(f"Invalid env:// variable name: {var!r}")
        resolved = os.environ.get(var, "").strip()
        if not resolved:
            raise ConfigError("Credential variable unavailable in this process; use an absolute file:// for brokers")
        return resolved
    if val.startswith("file://"):
        return _read_private_file_text(Path(val.removeprefix("file://")))
    return val


def set_account_permissions(
    root: Path | None,
    account_id: str,
    *,
    mode: str | None = None,
    enabled: bool | None = None,
    allow_insecure_http: bool | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically update `mode`, `enabled`, and/or `allow_insecure_http` for an account in workstation.toml."""
    clean_id = account_id.strip()
    if not ACCOUNT_ID_RE.fullmatch(clean_id):
        raise ConfigError(f"Invalid account id: {account_id!r}")
    if mode is None and enabled is None and allow_insecure_http is None:
        raise ConfigError("Provide mode, enabled, and/or allow_insecure_http")
    if mode is not None and mode not in MODES:
        raise ConfigError(f"Invalid mode {mode!r}; expected one of {sorted(MODES)}")
    if enabled is not None and type(enabled) is not bool:
        raise ConfigError("enabled must be a boolean")
    if allow_insecure_http is not None and type(allow_insecure_http) is not bool:
        raise ConfigError("allow_insecure_http must be a boolean")

    base = WorkstationConfig.discover_root(root)
    cfg_file = config_path if config_path is not None else (base / "workstation.toml")
    if cfg_file.is_symlink():
        raise ConfigError(f"workstation.toml must not be a symlink: {cfg_file}")
    if not cfg_file.is_file():
        raise ConfigError(f"Missing workstation.toml at {cfg_file}")

    cfg = WorkstationConfig.load(root=base, config_path=cfg_file)
    if clean_id not in cfg.accounts:
        raise ConfigError(f"Unknown account {clean_id!r}")

    raw_text = cfg_file.read_text(encoding="utf-8")
    table_name = f"accounts.{clean_id}"
    updates: dict[str, str] = {}
    if mode is not None:
        updates["mode"] = json.dumps(mode, ensure_ascii=False)
    if enabled is not None:
        updates["enabled"] = "true" if enabled else "false"
    if allow_insecure_http is not None:
        updates["allow_insecure_http"] = "true" if allow_insecure_http else "false"

    hdr_pat = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    lines = raw_text.splitlines()
    sec_idx: int | None = None
    end_idx = len(lines)
    for idx, line in enumerate(lines):
        if m := hdr_pat.match(line):
            if m.group(1).strip() == table_name:
                sec_idx = idx
            elif sec_idx is not None:
                end_idx = idx
                break
    if sec_idx is None:
        raise ConfigError(f"Missing [{table_name}] section in {cfg_file}")

    replaced: set[str] = set()
    new_sec: list[str] = []
    for line in lines[sec_idx + 1 : end_idx]:
        stripped = line.lstrip()
        has_kv = bool(stripped and not stripped.startswith("#") and "=" in stripped)
        key = stripped.partition("=")[0].strip() if has_kv else ""
        if key in updates:
            if key not in replaced:
                new_sec.append(f"{key} = {updates[key]}")
                replaced.add(key)
            continue
        new_sec.append(line)
    missing = [f"{k} = {v}" for k, v in updates.items() if k not in replaced]
    if missing:
        insert_at = len(new_sec)
        while insert_at > 0 and not new_sec[insert_at - 1].strip():
            insert_at -= 1
        new_sec[insert_at:insert_at] = missing
    lines[sec_idx + 1 : end_idx] = new_sec
    updated_text = "\n".join(lines).rstrip() + "\n"

    # Validate before writing
    parsed = tomllib.loads(updated_text)
    if not isinstance(parsed.get("accounts"), dict) or clean_id not in parsed["accounts"]:
        raise ConfigError("Updated workstation.toml failed validation")

    fd, tmp_name = tempfile.mkstemp(prefix=".workstation.toml.", dir=cfg_file.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated_text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, cfg_file)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    reloaded = WorkstationConfig.load(root=base, config_path=cfg_file).accounts[clean_id]
    return {
        "account": reloaded.id,
        "mode": reloaded.mode,
        "enabled": reloaded.enabled,
        "allow_insecure_http": reloaded.allow_insecure_http,
    }

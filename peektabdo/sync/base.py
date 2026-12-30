"""Base interfaces, data types, and secret storage for PeekTabDo sync plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional

from ..models import ChangeLogEntry, utc_now_iso

SYNC_SECRET_SCHEMA = "io.github.atomicdonuts.PeekTabDo.Sync"


class ConflictStrategy(Enum):
    """Strategy used when both local and remote copies of an entity changed."""

    LAST_WRITE_WINS = "last_write_wins"
    LOCAL_WINS = "local_wins"
    REMOTE_WINS = "remote_wins"
    DUPLICATE = "duplicate"


@dataclass
class RemoteItem:
    """Single entity change received from a remote sync provider."""

    entity_type: str
    remote_id: str
    operation: str  # "upsert" | "delete"
    payload: dict[str, Any] = field(default_factory=dict)
    updated_at: str = field(default_factory=utc_now_iso)
    etag: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PullResult:
    """Batch of remote changes returned by SyncProvider.pull."""

    items: list[RemoteItem] = field(default_factory=list)
    next_cursor: Optional[str] = None


@dataclass
class PushResult:
    """Outcome of pushing local change-log entries to a SyncProvider."""

    pushed: int = 0
    mappings: list[tuple[str, str, str, Optional[str]]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class SyncResult:
    """Summary of a full pull-and-push synchronization cycle."""

    provider_id: str
    pulled: int = 0
    pushed: int = 0
    conflicts: int = 0
    errors: list[str] = field(default_factory=list)
    cursor: Optional[str] = None
    synced_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SyncProvider(ABC):
    """Abstract base class implemented by all PeekTabDo sync backends."""

    @property
    @abstractmethod
    def provider_id(self) -> str:
        """Unique identifier for this provider (e.g. 'local_json', 'caldav')."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable name shown in the UI and CLI."""

    @property
    @abstractmethod
    def capabilities(self) -> dict[str, bool]:
        """Feature flags describing what this provider supports."""

    @abstractmethod
    def authenticate(self) -> bool:
        """Verify credentials or local access before syncing."""

    @abstractmethod
    def pull(self, cursor: Optional[str] = None) -> PullResult:
        """Fetch remote changes since the given opaque cursor."""

    @abstractmethod
    def push(self, changes: list[ChangeLogEntry]) -> PushResult:
        """Push local change-log entries to the remote backend."""

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Return a diagnostic status dictionary for this provider."""


class CredentialStore:
    """libsecret (Secret-1) credential store for sync providers.

    Degrades gracefully in headless environments where no Secret Service
    daemon or GI binding is available.
    """

    def __init__(self, schema_name: str = SYNC_SECRET_SCHEMA) -> None:
        self.schema_name = schema_name
        self._secret_mod: Any = None
        self._schema: Any = None
        self._load_error: Optional[str] = None
        self._ensure_loaded()

    def _ensure_loaded(self) -> bool:
        if self._secret_mod is not None and self._schema is not None:
            return True
        if self._load_error is not None:
            return False
        try:
            import gi  # type: ignore

            gi.require_version("Secret", "1")
            from gi.repository import Secret  # type: ignore

            schema = Secret.Schema.new(
                self.schema_name,
                Secret.SchemaFlags.NONE,
                {
                    "provider_id": Secret.SchemaAttributeType.STRING,
                    "key": Secret.SchemaAttributeType.STRING,
                },
            )
            self._secret_mod = Secret
            self._schema = schema
            return True
        except Exception as exc:
            self._load_error = str(exc)
            return False

    @property
    def available(self) -> bool:
        """Return True if libsecret bindings were loaded successfully."""
        return self._ensure_loaded()

    @staticmethod
    def _validate_attrs(provider_id: Any, key: Any) -> tuple[str, str]:
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider_id must be a non-empty string")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        return provider_id, key

    def store(self, provider_id: str, key: str, secret: str) -> None:
        """Store a secret value in the system keyring.

        Raises RuntimeError if the keyring is unavailable or refuses the write.
        """
        pid, k = self._validate_attrs(provider_id, key)
        if not isinstance(secret, str):
            raise ValueError("secret must be a string")
        if not self._ensure_loaded():
            raise RuntimeError(f"Keyring unavailable: {self._load_error or 'Secret-1 not loaded'}")
        Secret = self._secret_mod
        label = f"PeekTabDo Sync ({pid}: {k})"
        attrs = {"provider_id": pid, "key": k}
        try:
            ok = Secret.password_store_sync(
                self._schema,
                attrs,
                Secret.COLLECTION_DEFAULT,
                label,
                secret,
                None,
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to store secret in keyring: {exc}") from exc
        if not ok:
            raise RuntimeError("Keyring returned failure while storing secret")

    def lookup(self, provider_id: str, key: str) -> Optional[str]:
        """Look up a secret value, returning None if absent or unavailable."""
        pid, k = self._validate_attrs(provider_id, key)
        if not self._ensure_loaded():
            return None
        Secret = self._secret_mod
        attrs = {"provider_id": pid, "key": k}
        try:
            value = Secret.password_lookup_sync(self._schema, attrs, None)
            return str(value) if value is not None else None
        except Exception:
            return None

    def clear(self, provider_id: str, key: str) -> bool:
        """Remove a secret value from the keyring, returning False if absent or unavailable."""
        pid, k = self._validate_attrs(provider_id, key)
        if not self._ensure_loaded():
            return False
        Secret = self._secret_mod
        attrs = {"provider_id": pid, "key": k}
        try:
            return bool(Secret.password_clear_sync(self._schema, attrs, None))
        except Exception:
            return False

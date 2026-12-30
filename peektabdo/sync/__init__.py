"""Sync plugin architecture for PeekTabDo."""

from .base import (
    ConflictStrategy,
    CredentialStore,
    PullResult,
    PushResult,
    RemoteItem,
    SyncProvider,
    SyncResult,
)
from .engine import SyncEngine
from .local_json_provider import LocalJsonSyncProvider

__all__ = [
    "ConflictStrategy",
    "CredentialStore",
    "LocalJsonSyncProvider",
    "PullResult",
    "PushResult",
    "RemoteItem",
    "SyncEngine",
    "SyncProvider",
    "SyncResult",
]

"""Persistent normalized observations and delivery history."""

from .sqlite import StorageError, open_storage

__all__ = ["StorageError", "open_storage"]

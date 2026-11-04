"""Blob storage adapters. v1 is the filesystem (D-011)."""

from __future__ import annotations

from .local import LocalBlobStore

__all__ = ["LocalBlobStore"]

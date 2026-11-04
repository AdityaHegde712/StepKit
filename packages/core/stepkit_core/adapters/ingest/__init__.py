"""Ingest adapters. v1 is PDF via PyMuPDF (D-002)."""

from __future__ import annotations

from .pdf import PdfIngestor, UnprocessablePdf

__all__ = ["PdfIngestor", "UnprocessablePdf"]

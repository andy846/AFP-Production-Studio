"""Small native-client contracts, independent of Flask, Qt and scheduling."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def _check() -> None:
    pass


def _progress(fraction: float, message: str) -> None:
    pass


@dataclass(frozen=True)
class ServiceContext:
    check_cancelled: Callable[[], None] = _check
    progress: Callable[[float, str], None] = _progress
    publish: Callable[[Callable[[], None]], None] | None = None


@dataclass(frozen=True)
class SourceSnapshot:
    path: Path
    sha256: str
    original_path: Path | None = None

    def __post_init__(self) -> None:
        path = Path(self.path)
        if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
            raise ValueError("Use an absolute local snapshot path.")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("A snapshot needs its SHA-256 identity.")
        object.__setattr__(self, "path", path)
        if self.original_path is not None:
            original = Path(self.original_path)
            if not original.is_absolute():
                raise ValueError("Original source references must be absolute.")
            object.__setattr__(self, "original_path", original)


@dataclass(frozen=True)
class OpenOptions:
    input_format: str = "standard"
    codepage: str = "cp500"
    profile: Any = None
    form_defs: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        if self.input_format not in ("standard", "rdw"):
            raise ValueError("Select standard or RDW input explicitly.")
        if self.codepage not in ("cp037", "cp500"):
            raise ValueError("Select a supported fallback code page.")
        if len(self.form_defs) > 16:
            raise ValueError("Select no more than sixteen external form definitions.")


@dataclass(frozen=True)
class AfpDocumentHandle:
    document_id: str
    source_sha256: str
    filename: str
    page_count: int | None
    indexed_page_count: int
    input_format: str
    diagnostic_only: bool = False
    engine_build: str = "native-services-v1-development"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RenderRequest:
    dpi: int = 96

    def __post_init__(self) -> None:
        if type(self.dpi) is not int or not 72 <= self.dpi <= 300:
            raise ValueError("Preview resolution must be an integer from 72 to 300 DPI.")


@dataclass(frozen=True)
class RenderArtifact:
    png: bytes
    width: int
    height: int
    page_index0: int
    issues: tuple[dict, ...]
    preview_status: str
    fidelity: str = "preview_not_production_validated"
    page_size_mm: tuple[float, float] | None = None

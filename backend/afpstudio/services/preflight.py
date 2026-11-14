"""A shared review identity; completion is not production authorization."""
from __future__ import annotations

import hashlib
import json


def preflight_snapshot(document) -> str:
    document.check_sources()
    if not document.preflight_snapshot:
        hasher = hashlib.sha256(json.dumps(document.preflight.as_dict(), sort_keys=True).encode())
        for path in document.source_signatures:
            if path != document.path:
                with path.open("rb") as source:
                    hasher.update(hashlib.file_digest(source, "sha256").digest())
        document.check_sources()
        document.preflight_snapshot = hasher.hexdigest()
    return document.preflight_snapshot

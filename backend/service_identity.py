"""Public service identity, separate from private worker ownership tokens."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path


def project_id(project_root, data_dir):
    """The launcher and service use the same resolved, case-normalized paths."""
    payload = {
        'schema_version': 1,
        'project_root': os.path.normcase(str(Path(project_root).resolve())),
        'data_dir': os.path.normcase(str(Path(data_dir).resolve())),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class HealthInfo:
    status: str = 'ok'
    app: str = 'douyin-comments'
    app_version: str | None = None
    build_id: str | None = None
    engine_version: str | None = None
    project_id: str | None = None
    instance_id: str | None = None

"""Small JSON persistence helper shared by the API keys and subscriptions stores.

Files hold secrets (Plex tokens), so they are written atomically and readable by the owner only.
"""
import json
import threading
from pathlib import Path


def load(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def save(path: Path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.chmod(0o600)
    tmp.replace(path)


class RecordStore:
    """A list of dict records keyed by their `id`, persisted to a JSON file. Callers hold `lock` around mutations."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.records: dict[str, dict] = {r["id"]: r for r in load(path, [])}

    def save(self):
        save(self.path, list(self.records.values()))

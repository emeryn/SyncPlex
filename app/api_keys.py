"""API keys for the MCP server. A key acts as the Plex user who created it.

Only a SHA-256 hash of the key is stored. The Plex token is copied alongside it, so a key keeps
working after the web session expires; revoking the authorization in Plex stops it too.
"""
import hashlib
import secrets
import time
import uuid

import config
from jsonfile import RecordStore

PREFIX = "spx_"
LAST_USED_WRITE_INTERVAL = 60  # seconds between writes of the "last used" timestamp


class ApiKeyStore(RecordStore):
    @staticmethod
    def _hash(raw: str) -> str:
        return hashlib.sha256(raw.encode()).hexdigest()

    @staticmethod
    def public(rec: dict) -> dict:
        return {"id": rec["id"], "name": rec["name"], "created": rec["created"], "last_used": rec["last_used"]}

    def create(self, user_id, username, token, name):
        raw = PREFIX + secrets.token_urlsafe(32)
        rec = {
            "id": uuid.uuid4().hex[:12],
            "name": name,
            "user_id": user_id,
            "username": username,
            "token": token,
            "hash": self._hash(raw),
            "created": time.time(),
            "last_used": 0,
        }
        with self.lock:
            self.records[rec["id"]] = rec
            self.save()
        return self.public(rec), raw

    def verify(self, raw: str):
        """Returns the record (user_id, username, token) for a valid key, otherwise None."""
        if not raw or not raw.startswith(PREFIX):
            return None
        digest = self._hash(raw)
        with self.lock:
            for rec in self.records.values():
                if secrets.compare_digest(rec["hash"], digest):
                    now = time.time()
                    if now - rec["last_used"] > LAST_USED_WRITE_INTERVAL:
                        rec["last_used"] = now
                        self.save()
                    return dict(rec)
        return None

    def list_for(self, user_id):
        with self.lock:
            return [self.public(r) for r in self.records.values() if r["user_id"] == user_id]

    def revoke(self, key_id, user_id) -> bool:
        with self.lock:
            rec = self.records.get(key_id)
            if not rec or rec["user_id"] != user_id:
                return False
            del self.records[key_id]
            self.save()
            return True


store = ApiKeyStore(config.DATA_DIR / "api_keys.json")

"""Bearer token store and single-driver lease manager for Ghosthands KVM.

Tokens are stored strictly as SHA-256 hex digests inside a ``0600`` JSON file
(parent dir ``0700``), written atomically and verified with constant-time
``hmac.compare_digest``. Also provides a small CLI (``python3 -m ghosthands.kvm_auth``)
for minting, listing, and revoking tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

VALID_SCOPES: tuple[str, ...] = ("read", "drive", "admin")
TOKEN_PREFIX = "ghk_"
DEFAULT_TOKENS_PATH = Path.home() / ".config" / "ghosthands" / "tokens.json"


def _hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def _normalize_scopes(scopes: list[str] | tuple[str, ...]) -> list[str]:
    result: list[str] = []
    for raw in scopes:
        if not isinstance(raw, str):
            raise ValueError(f"scope must be str, got {type(raw).__name__}")
        scope = raw.strip().lower()
        if scope not in VALID_SCOPES:
            raise ValueError(f"invalid scope {raw!r}; valid scopes are {VALID_SCOPES}")
        if scope not in result:
            result.append(scope)
    if not result:
        raise ValueError("at least one scope is required")
    return result


class TokenStore:
    """Persistent SHA-256 hashed bearer token store with atomic 0600 writes."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path is not None else DEFAULT_TOKENS_PATH
        self._lock = threading.Lock()
        self._cache_sig: tuple[int, int] | None = None
        self._cached_records: list[dict[str, Any]] = []

    def _read_records_locked(self) -> list[dict[str, Any]]:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._cache_sig = None
            self._cached_records = []
            return []
        sig = (st.st_mtime_ns, st.st_size)
        if self._cache_sig == sig:
            return [dict(r) for r in self._cached_records]
        raw = self.path.read_text(encoding="utf-8")
        if not raw.strip():
            self._cache_sig = sig
            self._cached_records = []
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            tokens = data.get("tokens", [])
        elif isinstance(data, list):
            tokens = data
        else:
            raise ValueError("tokens file has unexpected top-level type")
        if not isinstance(tokens, list):
            raise ValueError("tokens field must be a list")
        self._cache_sig = sig
        self._cached_records = [r for r in tokens if isinstance(r, dict)]
        return [dict(r) for r in self._cached_records]

    def _write_records_locked(self, records: list[dict[str, Any]]) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)

        payload = json.dumps({"version": 1, "tokens": records}, indent=2) + "\n"
        fd, tmp_path = tempfile.mkstemp(prefix=".tokens.", dir=str(parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        st = self.path.stat()
        self._cache_sig = (st.st_mtime_ns, st.st_size)
        self._cached_records = [dict(r) for r in records]

    def add_token(
        self,
        caller_id: str,
        scopes: list[str] | tuple[str, ...],
        note: str = "",
    ) -> str:
        """Mint a new bearer token, store its SHA-256 hash, and return plaintext once."""
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise ValueError("caller_id must be a non-empty string")
        cid = caller_id.strip()
        norm_scopes = _normalize_scopes(scopes)
        plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
        digest = _hash_token(plaintext)
        now = time.time()

        with self._lock:
            records = self._read_records_locked()
            records.append(
                {
                    "id": cid,
                    "hash": digest,
                    "scopes": norm_scopes,
                    "created_at": now,
                    "revoked_at": None,
                    "note": str(note),
                }
            )
            self._write_records_locked(records)
        return plaintext

    def verify(self, token: str) -> dict[str, Any] | None:
        """Verify a bearer token using constant-time digest comparison."""
        if not isinstance(token, str):
            return None
        candidate = token.strip()
        if not candidate:
            return None
        candidate_hash = _hash_token(candidate)

        with self._lock:
            records = self._read_records_locked()

        matched: dict[str, Any] | None = None
        for rec in records:
            stored_hash = rec.get("hash")
            if not isinstance(stored_hash, str):
                continue
            if hmac.compare_digest(candidate_hash, stored_hash):
                matched = rec
        if matched is None or matched.get("revoked_at") is not None:
            return None
        return {
            "id": str(matched.get("id", "")),
            "scopes": list(matched.get("scopes", [])),
            "note": str(matched.get("note", "")),
        }

    def revoke(self, caller_id: str) -> bool:
        """Revoke all active tokens belonging to ``caller_id``."""
        if not isinstance(caller_id, str) or not caller_id.strip():
            return False
        cid = caller_id.strip()
        now = time.time()

        with self._lock:
            records = self._read_records_locked()
            changed = False
            for rec in records:
                if rec.get("id") == cid and rec.get("revoked_at") is None:
                    rec["revoked_at"] = now
                    changed = True
            if changed:
                self._write_records_locked(records)
            return changed

    def list_tokens(self) -> list[dict[str, Any]]:
        """List token metadata without ever exposing hashes or secrets."""
        with self._lock:
            records = self._read_records_locked()
        out: list[dict[str, Any]] = []
        for rec in records:
            revoked_at = rec.get("revoked_at")
            out.append(
                {
                    "id": str(rec.get("id", "")),
                    "scopes": list(rec.get("scopes", [])),
                    "created_at": rec.get("created_at"),
                    "revoked_at": revoked_at,
                    "active": revoked_at is None,
                    "note": str(rec.get("note", "")),
                }
            )
        return out


class LeaseManager:
    """Thread-safe single-driver lease with automatic expiry."""

    def __init__(
        self,
        default_ttl_s: float = 120.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if isinstance(default_ttl_s, bool) or not math.isfinite(default_ttl_s) or default_ttl_s <= 0:
            raise ValueError("default_ttl_s must be a positive finite number")
        self.default_ttl_s = float(default_ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._holder: str | None = None
        self._expires_at: float | None = None

    def _effective_ttl(self, ttl_s: float | None) -> float:
        if ttl_s is None:
            return self.default_ttl_s
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not math.isfinite(ttl_s) or ttl_s <= 0:
            raise ValueError("ttl_s must be a positive finite number")
        return float(ttl_s)

    def _expire_locked(self, now: float) -> None:
        if self._holder is not None and self._expires_at is not None and now >= self._expires_at:
            self._holder = None
            self._expires_at = None

    def _status_locked(self, now: float) -> dict[str, Any]:
        remaining = 0.0
        if self._holder is not None and self._expires_at is not None:
            remaining = max(0.0, self._expires_at - now)
        return {
            "holder": self._holder,
            "expires_at": self._expires_at,
            "remaining_s": remaining,
        }

    def acquire(
        self, caller_id: str, ttl_s: float | None = None
    ) -> tuple[bool, dict[str, Any]]:
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise ValueError("caller_id must be a non-empty string")
        cid = caller_id.strip()
        ttl = self._effective_ttl(ttl_s)
        with self._lock:
            now = float(self._clock())
            self._expire_locked(now)
            if self._holder is None or self._holder == cid:
                self._holder = cid
                self._expires_at = now + ttl
                return True, self._status_locked(now)
            return False, self._status_locked(now)

    def renew(
        self, caller_id: str, ttl_s: float | None = None
    ) -> tuple[bool, dict[str, Any]]:
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise ValueError("caller_id must be a non-empty string")
        cid = caller_id.strip()
        ttl = self._effective_ttl(ttl_s)
        with self._lock:
            now = float(self._clock())
            self._expire_locked(now)
            if self._holder == cid:
                self._expires_at = now + ttl
                return True, self._status_locked(now)
            return False, self._status_locked(now)

    def release(
        self, caller_id: str, force: bool = False
    ) -> tuple[bool, dict[str, Any]]:
        cid = caller_id.strip() if isinstance(caller_id, str) else ""
        with self._lock:
            now = float(self._clock())
            self._expire_locked(now)
            if self._holder is None:
                return True, self._status_locked(now)
            if self._holder == cid or force:
                self._holder = None
                self._expires_at = None
                return True, self._status_locked(now)
            return False, self._status_locked(now)

    def check_owner(self, caller_id: str) -> tuple[bool, dict[str, Any]]:
        cid = caller_id.strip() if isinstance(caller_id, str) else ""
        with self._lock:
            now = float(self._clock())
            self._expire_locked(now)
            return (self._holder is not None and self._holder == cid), self._status_locked(now)

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = float(self._clock())
            self._expire_locked(now)
            return self._status_locked(now)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m ghosthands.kvm_auth",
        description="Manage Ghosthands KVM bearer tokens.",
    )
    parser.add_argument(
        "--path",
        default=None,
        help=f"Path to tokens.json (default: {DEFAULT_TOKENS_PATH})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Mint a new bearer token")
    p_add.add_argument("caller_id", help="Logical caller identifier")
    p_add.add_argument(
        "--scopes",
        default="read,drive",
        help="Comma-separated scopes (read,drive,admin)",
    )
    p_add.add_argument("--note", default="", help="Optional description note")

    sub.add_parser("list", help="List token metadata (no secrets/hashes)")

    p_rev = sub.add_parser("revoke", help="Revoke active tokens for a caller")
    p_rev.add_argument("caller_id", help="Caller identifier to revoke")

    args = parser.parse_args(argv)
    store = TokenStore(path=args.path)

    if args.command == "add":
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        token = store.add_token(args.caller_id, scopes, note=args.note)
        print(token)
        return 0

    if args.command == "list":
        print(json.dumps(store.list_tokens(), indent=2))
        return 0

    if args.command == "revoke":
        ok = store.revoke(args.caller_id)
        print(json.dumps({"revoked": ok, "caller_id": args.caller_id}))
        return 0 if ok else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Bearer-token auth for the services on api.davidfwatson.com.

Self-contained on purpose (standard library only, no framework imports): the
same file is meant to be copied verbatim into every repo that serves part of
api.davidfwatson.com (email-podcast's newsletter archive, manifold-monitor),
so they all read one token file the same way. Change it here and copy it
there; don't fork it.

The token file (default ``/etc/dfw-api/tokens.json``, owned ``david:david``,
mode ``0640``; only ``server-ops/bin/api-token`` writes it)::

    {"tokens": [
      {"name": "mac-research-agent", "sha256": "<hex sha256 of the token>",
       "scopes": ["newsletters:read", "manifold:read"], "created": "2026-10-20"}
    ]}

Rules:

* Callers send ``Authorization: Bearer <token>``, or ``X-API-Token: <token>``.
* The presented token is hashed with SHA-256 and compared with every entry's
  ``sha256`` using ``hmac.compare_digest``; then the matching entry must list
  the scope the route needs.
* The file is re-read whenever its mtime, size or inode changes, so minting or
  revoking a token takes effect on the next request, without a restart.
* Fail closed: a missing, unreadable or malformed file is ``not_configured``
  (HTTP 503) for every request until it is fixed. An unknown token is
  ``unauthorized`` (401); a known token without the scope is ``forbidden`` (403).

Usage::

    store = TokenStore()                      # or TokenStore(path)
    result = store.check_headers(request.headers, "newsletters:read")
    if not result.ok:
        return {"error": {"code": result.code, "message": result.message}}, result.status
    who = result.name                         # the token's name, for logs

Scopes so far: ``newsletters:read``, ``manifold:read``.
"""

import hashlib
import hmac
import json
import os
import re
import threading
from typing import Any, List, Mapping, NamedTuple, Optional, Tuple

DEFAULT_TOKENS_PATH = "/etc/dfw-api/tokens.json"
TOKENS_PATH_ENV = "DFW_API_TOKENS_FILE"

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


class AuthResult(NamedTuple):
  """The outcome of one check. ``ok`` results carry the token's ``name``;
  the others carry an HTTP ``status``, an error ``code`` and a ``message``."""
  ok: bool
  status: int
  code: Optional[str]
  message: Optional[str]
  name: Optional[str]


class _Entry(NamedTuple):
  name: str
  sha256: str
  scopes: frozenset


def hash_token(token: str) -> str:
  """The hex SHA-256 of a token, as stored in the file."""
  return hashlib.sha256(token.encode("utf-8")).hexdigest()


def presented_token(headers: Mapping[str, str]) -> str:
  """The token a request carries: ``Authorization: Bearer <t>``, else
  ``X-API-Token``. Empty string when there is none."""
  auth = (headers.get("Authorization") or "").strip()
  if auth[:7].lower() == "bearer ":
    return auth[7:].strip()
  return (headers.get("X-API-Token") or "").strip()


def _parse(raw: bytes) -> Tuple[_Entry, ...]:
  """The entries of a token file. Raises ValueError on anything malformed:
  a half-understood file must not grant access."""
  data = json.loads(raw.decode("utf-8"))
  if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
    raise ValueError('expected {"tokens": [...]}')
  entries = []
  for i, entry in enumerate(data["tokens"]):
    if not isinstance(entry, dict):
      raise ValueError(f"tokens[{i}] is not an object")
    name, digest, scopes = entry.get("name"), entry.get("sha256"), entry.get("scopes")
    if not isinstance(name, str) or not name:
      raise ValueError(f"tokens[{i}] has no name")
    if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest.lower()):
      raise ValueError(f"tokens[{i}] ({name}) has no valid sha256")
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
      raise ValueError(f"tokens[{i}] ({name}) has no scopes list")
    entries.append(_Entry(name, digest.lower(), frozenset(scopes)))
  return tuple(entries)


class TokenStore:
  """The token file, re-read when it changes. Thread-safe."""

  def __init__(self, path: Optional[str] = None):
    self.path = path or os.environ.get(TOKENS_PATH_ENV) or DEFAULT_TOKENS_PATH
    self._lock = threading.Lock()
    self._signature: Optional[Tuple[int, int, int]] = None
    self._entries: Tuple[_Entry, ...] = ()
    self.load_error: Optional[str] = None

  def _current(self) -> Optional[Tuple[_Entry, ...]]:
    """The entries, reloading if the file changed; None when the file is
    missing, unreadable or malformed (fail closed)."""
    try:
      st = os.stat(self.path)
    except OSError as e:
      with self._lock:
        self._signature, self._entries = None, ()
        self.load_error = f"token file unavailable: {e.strerror or e}"
      return None
    signature = (st.st_mtime_ns, st.st_size, st.st_ino)
    with self._lock:
      if signature == self._signature:
        return self._entries
      try:
        with open(self.path, "rb") as fh:
          entries = _parse(fh.read())
      except (OSError, ValueError, UnicodeDecodeError) as e:
        # Not cached: the next request tries again, so a file caught
        # mid-write recovers as soon as the write finishes.
        self._signature, self._entries = None, ()
        self.load_error = f"token file unreadable: {type(e).__name__}"
        return None
      self._signature, self._entries, self.load_error = signature, entries, None
      return entries

  def check(self, token: str, scope: str) -> AuthResult:
    """Whether ``token`` may use ``scope``."""
    entries = self._current()
    if entries is None:
      return AuthResult(False, 503, "not_configured",
                        "API tokens are not configured on this server.", None)
    if not token:
      return AuthResult(False, 401, "unauthorized",
                        "Send a token: 'Authorization: Bearer <token>'.", None)
    digest = hash_token(token)
    match = None
    # Compare against every entry, not just until the first hit.
    for entry in entries:
      if hmac.compare_digest(digest, entry.sha256) and match is None:
        match = entry
    if match is None:
      return AuthResult(False, 401, "unauthorized", "Unknown token.", None)
    if scope not in match.scopes:
      return AuthResult(False, 403, "forbidden",
                        f"This token lacks the '{scope}' scope.", match.name)
    return AuthResult(True, 200, None, None, match.name)

  def check_headers(self, headers: Mapping[str, str], scope: str) -> AuthResult:
    """``check`` on the token a request's headers carry."""
    return self.check(presented_token(headers), scope)


def token_file_json(entries: List[Mapping[str, Any]]) -> str:
  """A token file's text for ``entries`` of {name, token, scopes[, created]}:
  hashes each plaintext token. For tests and local setups; on the server only
  ``server-ops/bin/api-token`` writes the file."""
  return json.dumps({"tokens": [
      {"name": e["name"], "sha256": hash_token(e["token"]),
       "scopes": list(e["scopes"]),
       **({"created": e["created"]} if "created" in e else {})}
      for e in entries]}, indent=2) + "\n"

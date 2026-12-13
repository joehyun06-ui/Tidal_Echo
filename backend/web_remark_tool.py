"""One internal function registered alongside selected external tools."""
from contextlib import closing
import hashlib
import json
import secrets
import sqlite3
import time

from . import web_relationship as rel
from .web_session_context import ContextError

NAME = "relationship_set_user_remark"


def parameters(relationship_id=None):
    # Codex registers definitions for the lifetime of a thread. Never persist
    # a per-turn identifier in that schema. invoke() verifies the exact scope.
    scope = {"type": "string"}
    if relationship_id is not None:
        scope["enum"] = [relationship_id]
    return {"type": "object", "additionalProperties": False,
            "properties": {"relationship_id": scope,
                           "remark": {"type": "string", "minLength": 1, "maxLength": rel.MAX_NAME}},
            "required": ["relationship_id", "remark"]}


def bind(store, sid, mid):
    # Existing queued messages, non-Web jobs and external plugins do not
    # acquire the capability just because there is now a relationship table.
    with closing(sqlite3.connect(store.path, timeout=5)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='web_relationship'").fetchone():
            return None
        frozen = rel.turn(conn, sid, mid)
    return Tool(store, sid, mid, frozen) if frozen else None


class Tool:
    def __init__(self, store, sid, mid, frozen):
        self.store, self.sid, self.mid, self.frozen = store, sid, mid, frozen
        self.used = False

    def definition(self):
        return {"name": NAME, "strict": True,
                "description": "Internal relationship action. Set your private remark for the user. "
                    "Not a required form of address. Only success means saved. approval_required "
                    "means wait for the user. Never claim a change from ordinary text.",
                "parameters": parameters(self.frozen["relationship_id"])}

    def invoke(self, args, native_job=None):
        try:
            rel._require(isinstance(args, dict) and set(args) == {"relationship_id", "remark"})
            rel._require(args["relationship_id"] == self.frozen["relationship_id"], 409)
            proposed = rel.name(args["remark"])
            with rel._LOCK, closing(sqlite3.connect(self.store.path, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                native = hasattr(self.store, "generation_path")
                if native:
                    conn.execute("ATTACH DATABASE ? AS codex", (str(self.store.generation_path),))
                conn.execute("BEGIN IMMEDIATE")
                job = self.store.current(conn, self.sid, self.mid)
                rel._require(job is not None and not self.used, 409)
                if native:
                    rel._require(native_job and all(job[k] and job[k] == native_job[k]
                                 for k in ("generation_id", "thread_id", "turn_id")), 409)
                else:
                    rel._require(native_job is None, 409)
                v = rel.read(conn)
                rel._require(v == self.frozen == rel.turn(conn, self.sid, self.mid), 409)
                if v[rel.FOR_USER] == proposed:
                    return {"status": "unchanged", "executed": False}
                # At most one accepted proposal/change per canonical generation;
                # a new call id cannot override a rejected or awaiting decision.
                source = hashlib.sha256(json.dumps([native, self.sid, self.mid]).encode()).hexdigest()
                self.used = True
                if not v[rel.ALLOW]:
                    rel._require(not rel._pending(v), 409)
                    rel._PENDING[v["relationship_id"]] = {
                        "revision": v["revision"], "request_id": secrets.token_hex(16),
                        "remark": proposed, "expires": time.monotonic() + rel.TTL,
                        "sid": self.sid, "mid": self.mid, "source": source}
                    return {"status": "approval_required", "executed": False}
                updated = rel._change(conn, v, rel.FOR_USER, proposed, source=source)
                conn.commit()
                return {"status": "success", "executed": True, "remark": updated[rel.FOR_USER],
                        "revision": updated["revision"]}
        except ContextError as error:
            return {"status": "invalid_remark" if error.status == 400 else "unavailable_or_stale",
                    "executed": False}
        except (KeyError, ValueError, TypeError, OSError, sqlite3.Error):
            return {"status": "unconfirmed", "executed": "unknown", "retry": False}

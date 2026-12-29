"""Owner-reviewed project grants shared by the workbench and linked chat turns."""
import json

from .web_worlds import check

SCHEMA = """CREATE TABLE IF NOT EXISTS desk_capabilities(
    project TEXT PRIMARY KEY REFERENCES desk_projects(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL, short INTEGER NOT NULL, skills TEXT NOT NULL, epoch TEXT NOT NULL)"""


def installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_capabilities'").fetchone()


def policy(db, pid):
    if installed(db):
        return db.execute("SELECT enabled,short,skills,epoch FROM desk_capabilities WHERE project=?", (pid,)).fetchone()


def available(db):
    from . import web_core_settings as core
    if not core.exists(db):
        return []
    return [dict(rev=r[0], title=r[1], mode=r[2]) for r in db.execute(
        f"""SELECT rev,title,skill_mode FROM (SELECT title,rev,{core.rule_fields(db)}
            FROM web_core_documents WHERE kind='skill' AND live=1 AND enabled=1) ORDER BY title,rev""")]


def view(db, pid):
    p = policy(db, pid)
    selected = json.loads(p[2]) if p else []
    skills = [dict(s, checked=s["rev"] in selected) for s in available(db)]
    return dict(managed=bool(p), enabled=bool(p[0]) if p else True, short=bool(p and p[1]), skills=skills,
                expired=len(selected)-sum(s["checked"] for s in skills))


def rotate(db, pid):
    from . import web_workspace as desk
    db.execute("DELETE FROM desk_mcp_review WHERE project=?", (pid,))
    db.execute("UPDATE desk_capabilities SET epoch=? WHERE project=?", (desk.new_id(), pid))


def save(db, pid, data):
    from . import web_workspace as desk
    skills = data["skills"]
    check(type(data["enabled"]) is bool and type(data["short"]) is bool and isinstance(skills, list)
          and all(type(r) is int for r in skills) and len(set(skills)) == len(skills))
    check(set(skills) <= {r["rev"] for r in available(db)}, "changed", 409)
    db.execute("INSERT OR REPLACE INTO desk_capabilities VALUES(?,?,?,?,?)",
               (pid, data["enabled"], data["short"], json.dumps(sorted(skills)), desk.new_id()))
    rotate(db, pid)
    desk.touch(db, pid)


def link(db, sid, mid=None):
    from . import web_worlds
    if not sid or not installed(db) or web_worlds.bound(db, sid):
        return None
    row = db.execute("""SELECT p.enabled,p.short,p.skills,p.epoch,a.project,a.token,a.after_mid
        FROM desk_access a JOIN web_relationship r ON a.scope=r.relationship_id
        JOIN desk_capabilities p ON a.project=p.project WHERE a.session_id=?""", (sid,)).fetchone()
    if row and (mid is None or mid > row[6]):
        return row
    return None


def allowed(db, sid):
    row = link(db, sid)
    return None if row is None else set(json.loads(row[2])) if row[0] else set()


def restricted(meta, sid):
    """A device may further restrict a turn. Never infer a project from its parent branch."""
    return (not isinstance(meta, dict) or meta.get("api_session", sid) != sid
            or meta.get("pending_eligible") is False
            or any(meta.get(k) for k in ("private", "whisper", "private_room", "private_inline",
                                         "temporary", "sensitive", "web_deleted", "ephemeral",
                                         "branch_origin", "version_copy", "fork_origin", "group_chat")))


def private_turn(db, sid, mid):
    from .web_session_context import META_KEY
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
        return False
    row = db.execute("SELECT meta FROM messages WHERE id=?", (mid,)).fetchone()
    if not row:
        return False
    try:
        meta = json.loads(row[0])
        return restricted(meta, sid) or bool((meta.get(META_KEY) or {}).get("world"))
    except (ValueError, TypeError, AttributeError):
        return True


def chat(db, sid, mid):
    if private_turn(db, sid, mid):
        return {}, False
    from . import workspace_mcp as m, web_mcp_chat as service
    p = link(db, sid, mid)
    if not p:
        return None
    result = {}
    pid = p[4]
    if p[0]:
        inventory = m.sources(db, pid)
        for uid, item in m.catalog(db, pid).items():
            key, tool = item["plugin"], item["tool"]
            # Installation tokens are resolved only inside the project runtime.
            if key == m.gh.PLUGIN or not service.schema_ok(tool["inputSchema"]):
                continue
            plugin, revision, credentials, _ = inventory[key]
            alias = "mcp_" + m.fingerprint([pid, uid])[:24]
            result[alias] = dict(plugin=plugin, tool=tool, config_revision=revision, selection_revision=0,
                                 credential_revision=credentials, project_grant=m.fingerprint([p[3], pid, p[5], uid]))
    return result, bool(p[1])

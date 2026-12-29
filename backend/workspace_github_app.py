"""One private, owner-installed GitHub App. Mint only repository-scoped tokens."""
import base64
import hashlib
import json
import re
import time
import secrets

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import web_workspace as d
from .web_mcp_credentials import cipher
from .web_worlds import check, Error, keys, number

SITE = "https://www.ouoalways.com"
API = "https://api.github.com/"
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_gh_auth(
       scope TEXT PRIMARY KEY, nonce TEXT, project TEXT, expires INTEGER, deploy INTEGER)""",
    """CREATE TABLE IF NOT EXISTS desk_gh_app(
       scope TEXT PRIMARY KEY, slug TEXT, app_id INTEGER, deploy INTEGER, encrypted BLOB, version TEXT)""",
)
COMMON = ("op", "id", "sid", "rev")
PLUGIN = "@github-app"


def app_row(db, scope):
    return db.execute("SELECT * FROM desk_gh_app WHERE scope=?", (scope,)).fetchone()


def bound(db, pid):
    return db.execute("""SELECT c.target,c.version,p.scope FROM desk_connection c
             JOIN desk_projects p ON c.project=p.id WHERE c.project=? AND c.kind='github'
             AND c.secret IS NULL""", (pid,)).fetchone()


def snapshot(db, p):
    app = app_row(db, p["scope"])
    if app:
        p["githubApp"] = {"slug": app["slug"], "deployment": bool(app["deploy"]),
                          "linked": bool(bound(db, p["id"]))}


def permissions(deploy):
    return dict(contents="write", pull_requests="write", checks="read", statuses="read",
                actions="read", **({"deployments": "write"} if deploy else {}))


def begin(db, scope, pid, deploy):
    check(type(deploy) is bool and not app_row(db, scope), "changed", 409)
    nonce = secrets.token_hex(32)
    db.execute("INSERT OR REPLACE INTO desk_gh_auth VALUES(?,?,?,?,?)",
               (scope, hashlib.sha256(nonce.encode()).hexdigest(), pid, d.now()+600000, int(deploy)))
    return {"state": nonce, "manifest": {
        "name": "Guiting-" + secrets.token_hex(5), "url": SITE, "public": False,
        "redirect_url": SITE+"/design-preview/github-app.html",
        "hook_attributes": {"active": False, "url": SITE+"/design-preview/"},
        "default_events": [], "default_permissions": permissions(deploy)}}


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def private_key(pem):
    key = serialization.load_pem_private_key(pem, password=None)
    check(isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048, "github_app", 502)
    return key


def jwt(path, app):
    now = int(time.time())
    payload = json.dumps(dict(iss=str(app["app_id"]), iat=now-60, exp=now+480)).encode()
    data = b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + b64(payload)
    pem = cipher(str(path)+".desk").decrypt(app["encrypted"])
    sig = private_key(pem).sign(data, padding.PKCS1v15(), hashes.SHA256())
    return (data+b"."+b64(sig)).decode("ascii")


def api(route, authorization="", body=None):
    headers = {"Accept": "application/vnd.github+json"}
    if authorization:
        headers["Authorization"] = "Bearer "+authorization
    with httpx.Client(base_url=API, headers=headers, timeout=12, trust_env=False,
                      follow_redirects=False) as client:
        r = client.request("GET" if body is None else "POST", route, json=body)
        check(r.status_code in (200, 201) and len(r.content) < 262144, "github_app", 502)
        return r.json()


def issue(path, app, repo, purpose):
    """Use a fresh installation grant. Do not persist it or send it to another origin."""
    try:
        token = jwt(path, app)
        owner, name = repo.split("/")
        installation = api("repos/"+repo+"/installation", token)
        check(installation["app_id"] == app["app_id"] and
              installation["account"]["login"].casefold() == owner.casefold()
              and not installation.get("suspended_at"), "github_app", 403)
        rights = {"contents": "read"}
        if purpose in ("repo_status", "repo_deploy", "mcp"):
            rights.update(checks="read", statuses="read", actions="read", pull_requests="read")
        if purpose == "repo_submit":
            rights.update(contents="write", pull_requests="write")
        if purpose == "repo_deploy":
            check(app["deploy"], "github_deploy", 403)
            rights.update(deployments="write")
        result = api("app/installations/%d/access_tokens" % number(installation["id"]), token,
                     {"repositories": [name], "permissions": rights})
        value = result["token"]
        check(isinstance(value, str) and 12 <= len(value) <= 8192 and value.isascii()
              and value.isprintable() and " " not in value, "github_app", 502)
        return value
    except Error:
        raise
    except Exception:
        raise Error("github_app", 502) from None


def execute(path, data):
    from . import workspace_cloud as cloud
    op, pid = data["op"], data["id"]
    fields = {"gh_begin": ("deploy",), "gh_complete": ("state", "grant"), "gh_link": ("target",),
              "gh_forget": ("slug",)}
    check(op in fields)
    keys(data, *COMMON, *fields[op])
    with d.transaction(path) as (db, scope):
        project = d.project(db, scope, pid)
        if op != "gh_complete":
            check(number(data["rev"]) == project["rev"], "changed", 409)
            d.available(db, pid)
        if op == "gh_begin":
            return begin(db, scope, pid, data["deploy"])
        app = app_row(db, scope)
        if op == "gh_complete":
            state, code = data["state"], data["grant"]
            pending = db.execute("SELECT * FROM desk_gh_auth WHERE scope=?", (scope,)).fetchone()
            check(not app and pending and pending["project"] == pid and pending["expires"] > d.now()
                  and isinstance(state, str) and re.fullmatch("[a-f0-9]{64}", state)
                  and secrets.compare_digest(pending["nonce"], hashlib.sha256(state.encode()).hexdigest())
                  and isinstance(code, str) and re.fullmatch("[a-zA-Z0-9_-]{8,512}", code), "changed", 409)
            db.execute("DELETE FROM desk_gh_auth WHERE scope=?", (scope,))
        elif op == "gh_forget":
            check(app and app["slug"] == data["slug"], "changed", 409)
            check(not db.execute("""SELECT 1 FROM desk_connection c JOIN desk_projects p ON p.id=c.project
                    WHERE p.scope=? AND c.kind='github' AND c.secret IS NULL""", (scope,)).fetchone(),
                  "github_linked", 409)
            db.execute("DELETE FROM desk_gh_app WHERE scope=?", (scope,))
            return d.snapshot(db, scope, data["sid"], pid)
        else:
            target = data["target"]
            check(app and isinstance(target, str) and re.fullmatch(cloud.REPO, target)
                  and ".." not in target and target.split("/")[1] != ".")
            check(not cloud.delivery(db, pid)["claim"], "repo_pending", 409)
    try:
        if op == "gh_complete":
            result = api("app-manifests/"+code+"/conversions", body={})
            slug, app_id = result["slug"], number(result["id"])
            check(re.fullmatch("[A-Za-z0-9-]{1,100}", slug), "github_app", 502)
            pem = result["pem"].encode("ascii")
            private_key(pem)
            encrypted = cipher(str(path)+".desk", create=True).encrypt(pem)
        else:
            issue(path, app, target, op)
    except Error:
        raise
    except Exception:
        raise Error("github_app", 502) from None
    with d.transaction(path) as (db, current):
        check(current == scope, "changed", 409)
        project = d.project(db, scope, pid)
        if op == "gh_complete":
            check(not app_row(db, scope), "changed", 409)
            db.execute("INSERT INTO desk_gh_app VALUES(?,?,?,?,?,?)",
                       (scope, slug, app_id, pending["deploy"], encrypted, d.new_id()))
        else:
            check(project["rev"] == data["rev"] and app_row(db, scope) == app, "changed", 409)
            d.available(db, pid)
            check(not cloud.delivery(db, pid)["claim"], "repo_pending", 409)
            # Preserve a PR when upgrading the same repo from a PAT to an App.
            old = db.execute("SELECT target FROM desk_connection WHERE project=? AND kind='github'", (pid,)).fetchone()
            if old and old[0].casefold() == target.casefold():
                db.execute("UPDATE desk_delivery SET preview='' WHERE project=?", (pid,))
            else:
                db.execute("DELETE FROM desk_delivery WHERE project=?", (pid,))
            db.execute("DELETE FROM desk_mcp WHERE project=? AND plugin=?", (pid, PLUGIN))
            db.execute("INSERT OR REPLACE INTO desk_connection VALUES(?,'github',?,NULL,?)",
                       (pid, target, d.new_id()))
            d.touch(db, pid)
        return d.snapshot(db, scope, data["sid"], pid)

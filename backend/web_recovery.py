"""Allow-listed, read-only exports. Never deserialize a backup into live chat/identity tables."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing

from fastapi import Request

from . import web_workspace as desk, web_relationship
from .web_companion import exists, readable
from .project_capabilities import restricted
from .web_world_routes import body_of, run
from .web_worlds import check, dump, ident, keys, label, now

LIMIT=20*1024*1024
PRIVATE=re.compile(r"(?i)(?:-----BEGIN [^\n]*PRIVATE KEY|github_pat_|(?:sk[-_]|gh[pousr]_|AKIA|AIza|xox[baprs]-)[\w-]{8,}|"
                   r"\bbearer\s+[^\s]+|(?:api[_ -]?key|secret|password|token|passwd|authorization|密码|密钥)[\"' ]*\s*[:=：]\s*\S+|"
                   r"://[^/\s]+:[^/\s]+@|[?&](?:key|token|signature|sig)=)")
PLAIN=re.compile(r"(?i)\.(?:txt|csv|md|json)$")
BINARY={"image/png","image/jpeg","image/webp","image/gif","audio/mp4","audio/mpeg","audio/webm","audio/ogg","audio/wav","application/pdf"}


def safe(value,secrets):
    return isinstance(value,str) and not PRIVATE.search(value) and not any(s and s in value for s in secrets)


def ordinary(meta,allowed):
    return (isinstance(meta,dict) and meta.get("api_session") in allowed and meta.get("channel") in (None,"web")
            and not restricted(meta,meta["api_session"]) and not any(meta.get(k) for k in ("deleted","synthetic","incomplete"))
            and not (meta.get("web_context_v1") or {}).get("world"))


def media(directory,a,secrets,budget):
    if directory is None or not isinstance(a,dict):
        return None
    m=re.fullmatch(r"(?:/relay)?/uploads/([A-Za-z0-9_-]+\.[A-Za-z0-9]{1,12})",str(a.get("url","")))
    mime=str(a.get("mime","")).partition(";")[0].lower()
    if not m or mime not in BINARY|{"text/plain","text/markdown","text/csv","application/json"}:
        return None
    name=str(a.get("name",""))[:160]
    if not safe(name,secrets):
        return None
    file=Path(directory)/m[1]
    try:
        if file.is_symlink() or not file.is_file() or not 0<file.stat().st_size<=min(8388608,budget):
            return None
        raw=file.read_bytes()
        if len(raw)>budget or any(x and x.encode() in raw for x in secrets):
            return None
        if mime not in BINARY and not safe(raw.decode("utf-8"),secrets):
            return None
    except (OSError,UnicodeError):
        return None
    return dict(name=name or "附件",mime=mime,data=base64.b64encode(raw).decode("ascii"),
                size=len(raw),hash=hashlib.sha256(raw).hexdigest())


def collect(path,directory,b,secrets=()):
    keys(b,"sid","op","sessions","files","keeps","media")
    check(isinstance(b["sessions"],list) and len(b["sessions"])<=500
          and all(type(b[k]) is bool for k in ("keeps","media","files")))
    items=[]
    skips={"message":0,"media":0,"project":0,"keep":0}
    left=LIMIT
    def add(kind,key,data):
        nonlocal left
        obj=dict(kind=kind,key=key,**data)
        left-=len(dump(obj).encode())
        check(left>=0 and len(items)<25000,"too_large",413)
        items.append(obj)
    with closing(sqlite3.connect(path,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        check(readable(db,b["sid"]),"space",403)
        allowed={sid for sid in b["sessions"] if readable(db,sid) and safe(sid,secrets)}
        message_text={}
        if allowed and exists(db,"messages"):
            sql=",".join("?" for _ in allowed)
            query=f"""SELECT id,ts,direction,kind,text,meta FROM messages WHERE kind IN ('user','voice','reply')
                AND json_extract(meta,'$.api_session') IN ({sql}) ORDER BY id"""
            for mid,ts,direction,kind,content,raw in db.execute(query,tuple(allowed)):
                meta=json.loads(raw or "{}")
                if not ordinary(meta,allowed) or not safe(content,secrets):
                    skips["message"]+=1
                    continue
                sid=meta["api_session"]
                key=f"m/{sid}/{mid}"
                receipt=meta.get("keepsake_reference") or {}
                source="k/"+str(receipt.get("id")) if b["keeps"] and receipt.get("id") else ""
                add("message",key,dict(sid=sid,mid=mid,ts=str(ts),author="我" if direction=="in" else "晏川",
                                       text=content,ref=source))
                message_text[key]=content
                if b["media"]:
                    for i,a in enumerate(meta.get("attachments") or []):
                        result=media(directory,a,secrets,left*3//4)
                        if result:
                            add("attachment",f"a/{mid}/{i}",dict(ref=key,**result))
                        else:
                            skips["media"]+=1
        file_keys={}
        if b["files"] and exists(db,"desk_projects") and exists(db,"web_relationship"):
            scope=web_relationship.read(db)["relationship_id"]
            for pid,title,brief in db.execute("SELECT id,title,brief FROM desk_projects WHERE scope=?",(scope,)):
                if not safe(title,secrets) or not safe(brief,secrets):
                    skips["project"]+=1
                    continue
                add("project","p/"+pid,dict(title=title,brief=brief))
                query="SELECT id,name,body,updated FROM desk_files WHERE project=?"
                for fid,name,raw,stamp in db.execute(query,(pid,)):
                    if not safe(name,secrets) or name.endswith(".zip"):
                        skips["project"]+=1
                        continue
                    try:
                        value=raw.decode()
                    except UnicodeError:
                        skips["project"]+=1
                        continue
                    if not safe(value,secrets):
                        skips["project"]+=1
                        continue
                    file_keys[fid]=(stamp,hashlib.sha256(raw).hexdigest())
                    add("file","f/"+fid,dict(ref="p/"+pid,title=name,text=value))
                if exists(db,"desk_source"):
                    for name,value in db.execute("SELECT path,body FROM desk_source WHERE project=?",(pid,)):
                        if safe(name,secrets) and safe(value,secrets) and not re.search(
                                r"(?i)(?:\.env|\.pem|\.p12|credentials|\.key|id_rsa|\.secrets?)",name):
                            add("tree","t/"+pid+"/"+name,dict(ref="p/"+pid,title=name,text=value))
                        else:
                            skips["project"]+=1
                if exists(db,"desk_collections"):
                    for did,title_,published in db.execute("SELECT id,title,published FROM desk_collections WHERE project=?",(pid,)):
                        for v,content,stamp in db.execute("SELECT version,content,stamp FROM desk_editions WHERE deck=?",(did,)):
                            if safe(title_,secrets) and safe(content,secrets):
                                from .workspace_editions import parse
                                grades={r[0]:[r[1],r[2]] for r in db.execute(
                                    "SELECT card,studied,known FROM desk_progress WHERE deck=?",(did,))}
                                marks=[grades.get(x["key"],[0,0]) for x in parse(content)]
                                add("deck",f"d/{did}/{v}",dict(ref="p/"+pid,title=title_,text=content,
                                    version=v,published=v==published,marks=marks))
                            else:
                                skips["project"]+=1
        if b["keeps"] and exists(db,"web_keepsakes"):
            for row in db.execute("SELECT entry FROM web_keepsakes WHERE entry IS NOT NULL"):
                item=json.loads(row[0])
                if item["space"]!="deep":
                    continue
                src=item["source"]
                ref=""
                value=item["text"]
                if src["kind"]=="favorite":
                    f=src["reference"]
                    origin=f["source"]
                    ref=f"m/{origin.get('sessionId')}/{origin.get('messageId')}"
                    if (ref not in message_text or not origin.get("textHash") or
                            hashlib.sha256(message_text[ref].encode()).hexdigest()!=origin["textHash"]):
                        skips["keep"]+=1
                        continue
                    value=f.get("text","")
                elif src["kind"]=="project":
                    if file_keys.get(src["file"])!=(src["updated"],src["hash"]):
                        skips["keep"]+=1
                        continue
                    ref="f/"+src["file"]
                elif src["kind"]!="manual":
                    skips["keep"]+=1
                    continue
                if not all(safe(x,secrets) for x in (item["title"],item["note"],value)):
                    skips["keep"]+=1
                    continue
                add("favorite","k/"+item["id"],dict(title=item["title"],text=value,note=item["note"],ref=ref))
        all_keys={x["key"] for x in items}
        for x in items:
            if x.get("ref") and x["ref"] not in all_keys:
                x["ref"]=""
        return dict(items=items,skipped=skips,created=now())



def restore_project(path,b):
    """New unlinked project only. Never recreate job grants, execute code or replace originals."""
    keys(b,"op","sid","id","title","brief","files",*(["editions"] if "editions" in b else []))
    files=b["files"]
    editions=b.get("editions",[])
    check(isinstance(files,list) and len(files)<=32 and (files or editions))
    with desk.transaction(path) as (db,scope):
        check(readable(db,b["sid"]),"space",403)
        pid=ident(b["id"])
        check(not db.execute("SELECT 1 FROM desk_projects WHERE id=?",(pid,)).fetchone(),"changed",409)
        check(db.execute("SELECT count(*) FROM desk_projects WHERE scope=?",(scope,)).fetchone()[0]<24,"full",409)
        title=label("恢复 · "+label(b["title"])[:54])
        db.execute("INSERT INTO desk_projects VALUES(?,?,?,?,1,?)",(scope,pid,title,desk.text(b["brief"],2000),desk.now()))
        unique=set()
        for f in files:
            keys(f,"name","text")
            name=desk.filename(f["name"])
            check(name.casefold() not in unique)
            unique.add(name.casefold())
            check(PLAIN.search(name) and not name.lower().endswith((".tool.txt",".app.json")))
            desk.put(db,pid,name,desk.text(f["text"],60000).encode(),"owner")
        from . import workspace_editions
        workspace_editions.restore(db,pid,editions)
        return dict(id=pid,title=title,count=len(files),versions=len(editions))


def install(relay):
    @relay.app.post("/app/recovery")
    async def recovery(request: Request):
        async def operation():
            check(request.headers.get("authorization","").startswith("Bearer "),"unauthorized",401)
            relay.check_auth(request)
            check(not request.query_params and request.headers.get("content-type","").split(";")[0]=="application/json")
            data=await body_of(request,3*1024*1024)
            if data.get("op")=="restore_project":
                return await asyncio.to_thread(restore_project,relay.DB_PATH,data)
            check(data.get("op")=="snapshot")
            return await asyncio.to_thread(collect,relay.DB_PATH,getattr(relay,"UPLOAD_DIR",None),data,
                (getattr(relay,"SECRET",""),getattr(relay,"API_LOOP_INTERNAL_TOKEN","")))
        return await run(operation)

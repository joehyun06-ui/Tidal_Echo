"""User-published study cards. An edition is immutable and never changes the source file.
Progress uses card identity, independent of both ordering and the chosen edition.
"""
import hashlib
import json
import re

from . import web_workspace as desk
from .web_worlds import check, ident, number, keys, dump, label

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_collections(
       id TEXT PRIMARY KEY,project TEXT REFERENCES desk_projects(id) ON DELETE CASCADE,
       title TEXT,published INTEGER,rev INTEGER,updated INTEGER)""",
    """CREATE TABLE IF NOT EXISTS desk_editions(
       deck TEXT REFERENCES desk_collections(id) ON DELETE CASCADE,version INTEGER,
       content TEXT,source TEXT,stamp INTEGER,PRIMARY KEY(deck,version))""",
    """CREATE TABLE IF NOT EXISTS desk_progress(
       deck TEXT REFERENCES desk_collections(id) ON DELETE CASCADE,card TEXT,
       studied INTEGER,known INTEGER,stamp INTEGER,PRIMARY KEY(deck,card))""",
)


def parse(content):
    rows={}
    for line in desk.text(content,24000).splitlines():
        if not line.strip():
            continue
        parts=re.split(r"\s*(?:\t+|[,，|]|[ ]+[—–-][ ]+)\s*|\s+",line.strip(),maxsplit=1)
        if "\t" in line:
            parts=line.strip().split("\t",1)
        term=parts[0].strip()
        detail=parts[1].strip() if len(parts)>1 else ""
        check(0<len(term)<=160 and len(detail)<=800,"cards")
        key=hashlib.sha256(dump([term,detail]).encode()).hexdigest()
        rows[key]=dict(key=key,term=term,detail=detail)
    check(0<len(rows)<=400,"cards")
    return list(rows.values())


def show(db,pid):
    return [dict(r) for r in db.execute("""SELECT d.*,
           (SELECT max(version) FROM desk_editions WHERE deck=d.id) AS latest
           FROM desk_collections d WHERE project=? ORDER BY updated DESC,rowid DESC""",(pid,))]


def handle(db,pid,data,common):
    op=data["op"]
    for sql in SCHEMA:
        db.execute(sql)
    if op=="deck_list":
        keys(data,*common)
        return dict(items=show(db,pid))
    if op=="deck_preview":
        keys(data,*common,"content")
        return dict(cards=parse(data["content"]))
    did=ident(data["deck"])
    deck=db.execute("SELECT * FROM desk_collections WHERE project=? AND id=?",(pid,did)).fetchone()
    if op!="deck_save" or data.get("revision")!=0:
        check(deck,"missing",404)
    stamp=desk.now()
    if op=="deck_save":
        keys(data,*common,"deck","revision","title","content","file","stamp","digest")
        title=label(data["title"])
        version=number(data["revision"])
        content=data["content"]
        parse(content)
        source={}
        if data["file"]:
            f=desk.file(db,pid,data["file"])
            fingerprint=hashlib.sha256(f["body"]).hexdigest()
            check(f["updated"]==data["stamp"] and fingerprint==data["digest"],"changed",409)
            source=dict(file=f["id"],name=f["name"],stamp=f["updated"],digest=fingerprint)
        if not version:
            check(not deck,"changed",409)
            check(len(show(db,pid))<32,"full",409)
            db.execute("INSERT INTO desk_collections VALUES(?,?,?,0,1,?)",(did,pid,title,stamp))
        else:
            check(deck["rev"]==version,"changed",409)
            db.execute("UPDATE desk_collections SET rev=rev+1,updated=? WHERE id=?",(stamp,did))
        n=db.execute("SELECT coalesce(max(version),0)+1 FROM desk_editions WHERE deck=?",(did,)).fetchone()[0]
        check(n<=64,"full",409)
        check(db.execute("SELECT coalesce(sum(length(CAST(content AS BLOB))),0) FROM desk_editions").fetchone()[0]
              +len(content.encode())<=32*1024*1024,"full",409)
        db.execute("INSERT INTO desk_editions VALUES(?,?,?,?,?)",(did,n,content,dump(source),stamp))
    elif op=="deck_publish":
        keys(data,*common,"deck","revision","version")
        n=number(data["version"])
        check(deck["rev"]==number(data["revision"]) and db.execute(
            "SELECT 1 FROM desk_editions WHERE deck=? AND version=?",(did,n)).fetchone(),"changed",409)
        db.execute("UPDATE desk_collections SET published=?,rev=rev+1,updated=? WHERE id=?",(n,stamp,did))
    elif op=="deck_grade":
        keys(data,*common,"deck","version","revision","card","known","studied")
        n=number(data["version"])
        check(type(data["known"]) is bool and deck["rev"]==number(data["revision"])
              and n and n==deck["published"],"changed",409)
        c=db.execute("SELECT content FROM desk_editions WHERE deck=? AND version=?",(did,n)).fetchone()
        key=data["card"]
        check(c and any(x["key"]==key for x in parse(c[0])),"changed",409)
        prev=db.execute("SELECT studied FROM desk_progress WHERE deck=? AND card=?",(did,key)).fetchone()
        count=number(data["studied"])
        check((prev[0] if prev else 0)==count,"changed",409)
        db.execute("INSERT OR REPLACE INTO desk_progress VALUES(?,?,?,?,?)",
                   (did,key,count+1,int(data["known"]),stamp))
        return dict(studied=count+1,known=data["known"])
    else:
        keys(data,*common,"deck","version")
        check(op=="deck_read")
        n=number(data["version"])
    item=dict(db.execute("SELECT * FROM desk_collections WHERE id=?",(did,)).fetchone())
    versions=[dict(r) for r in db.execute("SELECT version,stamp FROM desk_editions WHERE deck=? ORDER BY version DESC",(did,))]
    n=n or item["published"] or versions[0]["version"]
    edition=db.execute("SELECT content,source FROM desk_editions WHERE deck=? AND version=?",(did,n)).fetchone()
    check(edition,"missing",404)
    rows=parse(edition["content"])
    marks={r["card"]:r for r in db.execute("SELECT * FROM desk_progress WHERE deck=?",(did,))}
    for row in rows:
        value=marks.get(row["key"])
        row.update(studied=value["studied"] if value else 0,known=bool(value and value["known"]))
    return dict(item=item,version=n,versions=versions,content=edition["content"],source=json.loads(edition["source"]),cards=rows)


def restore(db,pid,rows):
    """Copy data to fresh deck IDs. Source links and external privileges cannot be imported."""
    check(isinstance(rows,list) and len(rows)<=32*64)
    if not rows:
        return
    for sql in SCHEMA:
        db.execute(sql)
    used=db.execute("SELECT coalesce(sum(length(CAST(content AS BLOB))),0) FROM desk_editions").fetchone()[0]
    groups={}
    stamp=desk.now()
    for row in rows:
        keys(row,"deck","version","title","content","marks","published")
        group=groups.setdefault(ident(row["deck"]),dict(id=desk.new_id(),title=label(row["title"]),live=0,marks={},seen=set()))
        version=number(row["version"])
        check(len(groups)<=32 and group["title"]==label(row["title"]) and 1<=version<=64
              and version not in group["seen"] and type(row["published"]) is bool)
        if row["published"]:
            check(not group["live"])
            group["live"]=version
        if not group["seen"]:
            db.execute("INSERT INTO desk_collections VALUES(?,?,?,0,1,?)",(group["id"],pid,group["title"],stamp))
        group["seen"].add(version)
        content=desk.text(row["content"],24000)
        used+=len(content.encode())
        check(used<=32*1024*1024,"full",409)
        cards=parse(content)
        check(isinstance(row["marks"],list) and len(cards)==len(row["marks"]))
        for card,grade in zip(cards,row["marks"]):
            check(isinstance(grade,list) and len(grade)==2 and number(grade[0])<=2**31-1 and number(grade[1])<=1
                  and (grade[0] or not grade[1]))
            check(group["marks"].setdefault(card["key"],grade)==grade)
        db.execute("INSERT INTO desk_editions VALUES(?,?,?,?,?)",(group["id"],version,content,"{}",stamp))
    for g in groups.values():
        db.execute("UPDATE desk_collections SET published=? WHERE id=?",(g["live"],g["id"]))
        db.executemany("INSERT INTO desk_progress VALUES(?,?,?,?,?)",
            [(g["id"],card,studied,known,stamp) for card,(studied,known) in g["marks"].items() if studied])

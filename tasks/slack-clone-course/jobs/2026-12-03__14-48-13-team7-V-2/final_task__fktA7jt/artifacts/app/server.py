import socket, select
#!/usr/bin/env python3
import json, os, re, secrets, sqlite3, sys, hashlib, base64, struct, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

DB = os.environ.get("HUDDLE_DB", "/app/data/huddle.sqlite3")
NODE = int(os.environ.get("NODE_ID", "0"))
os.makedirs(os.path.dirname(DB), exist_ok=True)

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")

def db():
    c=sqlite3.connect(DB, timeout=15, check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT);
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    """)
    return c

def user_obj(r):
    return {"id":r["id"],"username":r["username"],"display_name":r["display_name"],"timezone":"UTC","avatar_url":"","status_text":"","status_emoji":""}

def channel_obj(r):
    return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"] or "","is_archived":bool(r["is_archived"])}

class H(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*a): pass
    def send(self,code,obj,headers=None):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(b)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get("Content-Length","0")); return json.loads(self.rfile.read(n) or b"{}")
    def auth(self,c):
        x=self.headers.get("Authorization","")
        if not x.startswith("Bearer "): return None
        r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(x[7:],)).fetchone()
        return r
    def path(self): return urlparse(self.path).path
    def ws_frame(self,obj):
        payload=json.dumps(obj,separators=(",",":")).encode()
        n=len(payload)
        if n<126: head=bytes([0x81,n])
        elif n<65536: head=bytes([0x81,126])+struct.pack("!H",n)
        else: head=bytes([0x81,127])+struct.pack("!Q",n)
        return head+payload
    def websocket(self):
        q=urlparse(self.path)
        token=parse_qs(q.query).get("token",[""])[0]
        c=db()
        u=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(token,)).fetchone()
        if not u:return self.send(401,{"error":"unauthorized"})
        key=self.headers.get("Sec-WebSocket-Key","")
        if not key:return self.send(400,{"error":"websocket key required"})
        accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101,"Switching Protocols")
        self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade")
        self.send_header("Sec-WebSocket-Accept",accept); self.end_headers()
        sock=self.connection; sock.setblocking(False); buf=b""; channel=None; since=0
        def next_frame():
            nonlocal buf
            if len(buf)<2:return None
            b1,b2=buf[0],buf[1]; ln=b2&127; pos=2
            if ln==126:
                if len(buf)<4:return None
                ln=struct.unpack("!H",buf[2:4])[0]; pos=4
            elif ln==127:
                if len(buf)<10:return None
                ln=struct.unpack("!Q",buf[2:10])[0]; pos=10
            masked=bool(b2&128)
            need=pos+(4 if masked else 0)+ln
            if len(buf)<need:return None
            mask=buf[pos:pos+4] if masked else b""; pos+=4 if masked else 0
            data=buf[pos:pos+ln]; buf=buf[need:]
            if masked:data=bytes(x^mask[i%4] for i,x in enumerate(data))
            try:return json.loads(data.decode())
            except Exception:return {}
        try:
            while True:
                ready,_,_=select.select([sock],[],[],0.1)
                if ready:
                    part=sock.recv(65536)
                    if not part:break
                    buf+=part
                    msg=next_frame()
                    if msg and msg.get("type") in ("subscribe","resume"):
                        channel=int(msg["channel_id"]); since=int(msg.get("since_event_id",0))
                        head=c.execute("SELECT COALESCE(MAX(event_id),0) FROM messages WHERE channel_id=?",(channel,)).fetchone()[0]
                        if msg["type"]=="subscribe":
                            since=head
                            sock.sendall(self.ws_frame({"type":"subscribed","channel_id":channel,"head_event_id":head}))
                        else:
                            fresh=db()
                            replay=fresh.execute("SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id",(channel,since)).fetchall()
                            for r in replay:
                                kind="message.reply" if r["parent_id"] else "message.created"
                                sock.sendall(self.ws_frame({"type":kind,"event_id":r["event_id"],"channel_id":channel,"message":self.msg(fresh,r)}))
                                since=r["event_id"]
                            fresh.close()
                            sock.sendall(self.ws_frame({"type":"resumed","channel_id":channel,"head_event_id":head}))
                if channel:
                    fresh=db()
                    rows=fresh.execute("SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id",(channel,since)).fetchall()
                    for r in rows:
                        kind="message.reply" if r["parent_id"] else "message.created"
                        sock.sendall(self.ws_frame({"type":kind,"event_id":r["event_id"],"channel_id":channel,"message":self.msg(fresh,r)})); since=r["event_id"]
                    fresh.close()
        except (BlockingIOError,ConnectionResetError,BrokenPipeError,OSError):pass
    def do_GET(self):
        c=db(); p=urlparse(self.path).path
        if p=="/api/ws" and self.headers.get("Upgrade","").lower()=="websocket": return self.websocket()
        if p=="/api/health": return self.send(200,{"status":"ok","node_id":NODE})
        u=self.auth(c)
        if p=="/" : return self.html()
        if not u: return self.send(401,{"error":"unauthorized"})
        if p=="/api/auth/me": return self.send(200,{"user":user_obj(u)})
        if p=="/api/workspaces":
            rs=c.execute("SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?",(u["id"],)).fetchall()
            return self.send(200,{"workspaces":[dict(r) for r in rs]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not actor or actor["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            role=b.get("role")
            if role not in ("owner","admin","member","guest"):return self.send(400,{"error":"invalid role"})
            if role=="owner":return self.send(400,{"error":"use transfer_ownership"})
            target=c.execute("SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],m.group(2))).fetchone()
            if not target:return self.send(404,{"error":"not found"})
            c.execute("UPDATE members SET role=? WHERE workspace_id=? AND user_id=?",(role,w["id"],m.group(2)));c.commit()
            return self.send(200,{"member":{"user_id":int(m.group(2)),"role":role}})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            rows=c.execute("SELECT user_id,role FROM members WHERE workspace_id=?",(w["id"],)).fetchall()
            return self.send(200,{"members":[{"user_id":r["user_id"],"role":r["role"]} for r in rows]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            cs=c.execute("SELECT * FROM channels WHERE workspace_id=? AND is_archived=0",(w["id"],)).fetchall()
            return self.send(200,{"workspace":dict(w),"channels":[channel_obj(x) for x in cs],"read_state":{}})
        m=re.fullmatch(r"/api/messages/(\d+)/replies",p)
        if m:
            parent=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(m.group(1),)).fetchone()
            if not parent:return self.send(404,{"error":"not found"})
            rs=c.execute("SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.parent_id=? AND m.deleted=0 ORDER BY m.id ASC",(parent["id"],)).fetchall()
            return self.send(200,{"replies":[self.msg(c,r) for r in rs],"next_cursor":None})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            q=parse_qs(urlparse(self.path).query)
            try:
                limit=int(q.get("limit",["50"])[0])
                cursor=q.get("cursor",[None])[0]
                boundary=int(cursor) if cursor not in (None,"") else None
            except: return self.send(400,{"error":"invalid pagination"})
            if limit<1 or limit>200 or (boundary is not None and boundary<1):return self.send(400,{"error":"invalid pagination"})
            sql="SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.deleted=0"
            args=[ch["id"]]
            if boundary is not None: sql+=" AND m.id<?"; args.append(boundary)
            sql+=" ORDER BY m.id DESC LIMIT ?"; args.append(limit+1)
            rs=c.execute(sql,args).fetchall()
            more=len(rs)>limit; rs=rs[:limit]
            next_cursor=str(rs[-1]["id"]) if more and rs else None
            return self.send(200,{"messages":[self.msg(c,r) for r in rs],"next_cursor":next_cursor})
        m=re.fullmatch(r"/api/users/(\d+)",p)
        if m:
            r=c.execute("SELECT * FROM users WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"user":user_obj(r)}) if r else self.send(404,{"error":"not found"})
        m=re.fullmatch(r"/api/channels/(\d+)/pins",p)
        if m:
            rows=c.execute("SELECT p.*,m.*,u.username,u.display_name FROM pins p JOIN messages m ON m.id=p.message_id JOIN users u ON u.id=m.author_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC",(m.group(1),)).fetchall()
            return self.send(200,{"pins":[{"message":self.msg(c,r),"pinned_by":r["pinned_by"],"pinned_at":r["pinned_at"]} for r in rows],"next_cursor":None})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            rows=c.execute("SELECT code,workspace_id,created_by,expires_at,max_uses,uses FROM invitations WHERE workspace_id=?",(w["id"],)).fetchall()
            return self.send(200,{"invitations":[dict(x) for x in rows]})
        m=re.fullmatch(r"/api/files/(\d+)/download",p)
        if m:
            f=c.execute("SELECT * FROM files WHERE id=?",(m.group(1),)).fetchone()
            if not f:return self.send(404,{"error":"not found"})
            data=f["data"] or b""; self.send_response(200); self.send_header("Content-Type",f["content_type"] or "application/octet-stream"); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"'); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data); return
        m=re.fullmatch(r"/api/files/(\d+)",p)
        if m:
            f=c.execute("SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"file":dict(f)}) if f else self.send(404,{"error":"not found"})
        return self.send(404,{"error":"not found"})
    def do_POST(self):
        c=db(); p=urlparse(self.path).path
        if p=="/api/files":
            u=self.auth(c)
            if not u:return self.send(401,{"error":"unauthorized"})
            ct=self.headers.get("Content-Type","")
            if "multipart/form-data" not in ct or "boundary=" not in ct:return self.send(400,{"error":"multipart required"})
            boundary=ct.split("boundary=",1)[1].strip().strip('"').encode()
            raw=self.rfile.read(int(self.headers.get("Content-Length","0")))
            filename="upload"; ctype="application/octet-stream"; data=b""
            for part in raw.split(b"--"+boundary):
                if b"filename=" not in part or b"\r\n\r\n" not in part: continue
                head,body=part.split(b"\r\n\r\n",1); body=body.rsplit(b"\r\n",1)[0]
                mm=re.search(br'filename="([^"]*)"',head)
                if mm: filename=mm.group(1).decode(errors="replace")
                mm=re.search(br"Content-Type:\s*([^\r\n]+)",head,re.I)
                if mm: ctype=mm.group(1).decode()
                data=body
            if len(data)>10*1024*1024:return self.send(413,{"error":"file too large"})
            t=now(); cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],filename,ctype,len(data),t,data)); c.commit()
            return self.send(201,{"file":{"id":cur.lastrowid,"uploader_id":u["id"],"filename":filename,"content_type":ctype,"size":len(data),"created_at":t}})
        try: b=self.body()
        except: return self.send(400,{"error":"invalid json"})
        if p=="/api/auth/register":
            name=b.get("username",""); pw=b.get("password","")
            if not re.fullmatch(r"[A-Za-z0-9_]+",name) or len(pw)<8:return self.send(400,{"error":"invalid registration"})
            try:
                c.execute("INSERT INTO users(username,password,display_name,created_at) VALUES(?,?,?,?)",(name,hashlib.sha256(pw.encode()).hexdigest(),b.get("display_name") or name,now())); c.commit()
            except sqlite3.IntegrityError:return self.send(409,{"error":"duplicate username"})
            u=c.execute("SELECT * FROM users WHERE username=?",(name,)).fetchone(); t=secrets.token_urlsafe(24); c.execute("INSERT INTO tokens VALUES(?,?)",(t,u["id"])); c.commit()
            return self.send(201,{"user":user_obj(u),"token":t})
        if p=="/api/auth/login":
            u=c.execute("SELECT * FROM users WHERE username=? AND password=?",(b.get("username"),hashlib.sha256(b.get("password","").encode()).hexdigest())).fetchone()
            if not u:return self.send(401,{"error":"invalid credentials"})
            t=secrets.token_urlsafe(24); c.execute("INSERT INTO tokens VALUES(?,?)",(t,u["id"])); c.commit(); return self.send(200,{"user":user_obj(u),"token":t})
        u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/invitations/([^/]+)/accept",p)
        if m:
            inv=c.execute("SELECT * FROM invitations WHERE code=? AND uses<max_uses",(m.group(1),)).fetchone()
            if not inv:return self.send(404,{"error":"not found"})
            c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(m.group(1),))
            c.execute("INSERT OR IGNORE INTO members(workspace_id,user_id,role) VALUES(?,?,?)",(inv["workspace_id"],u["id"],"member"))
            c.commit()
            return self.send(200,{"workspace_id":inv["workspace_id"],"accepted":True})
        m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            t=now(); c.execute("INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)",(r["id"],u["id"],t)); c.commit()
            q=c.execute("SELECT * FROM pins WHERE message_id=?",(r["id"],)).fetchone()
            return self.send(200,{"pin":dict(q)})
        m=re.fullmatch(r"/api/channels/(\d+)/archive",p)
        if m:
            c.execute("UPDATE channels SET is_archived=1 WHERE id=?",(m.group(1),)); c.commit()
            r=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"channel":channel_obj(r)}) if r else self.send(404,{"error":"not found"})
        m=re.fullmatch(r"/api/channels/(\d+)/unarchive",p)
        if m:
            c.execute("UPDATE channels SET is_archived=0 WHERE id=?",(m.group(1),)); c.commit()
            r=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"channel":channel_obj(r)}) if r else self.send(404,{"error":"not found"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            code=secrets.token_urlsafe(12); c.execute("INSERT INTO invitations(code,workspace_id,created_by,max_uses,uses) VALUES(?,?,?,?,0)",(code,w["id"],u["id"],int(b.get("max_uses",1)))); c.commit()
            r=c.execute("SELECT code,workspace_id,created_by,expires_at,max_uses,uses FROM invitations WHERE code=?",(code,)).fetchone()
            return self.send(201,{"invitation":dict(r)})
        if p=="/api/files":
            ct=self.headers.get("Content-Type","")
            if "multipart/form-data" not in ct or "boundary=" not in ct:return self.send(400,{"error":"multipart required"})
            boundary=ct.split("boundary=",1)[1].strip().strip('"').encode(); n=int(self.headers.get("Content-Length","0")); raw=self.rfile.read(n)
            chunks=raw.split(b"--"+boundary); filename="upload"; ctype="application/octet-stream"; data=b""
            for part in chunks:
                if b"filename=" in part:
                    head,body=part.split(b"\r\n\r\n",1); body=body.rsplit(b"\r\n",1)[0]
                    mm=re.search(br'filename="([^"]*)"',head); filename=(mm.group(1).decode(errors="replace") if mm else filename)
                    mm=re.search(br"Content-Type:\s*([^\r\n]+)",head,re.I); ctype=(mm.group(1).decode() if mm else ctype); data=body
            if len(data)>10*1024*1024:return self.send(413,{"error":"file too large"})
            t=now(); cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],filename,ctype,len(data),t,data)); c.commit()
            return self.send(201,{"file":{"id":cur.lastrowid,"uploader_id":u["id"],"filename":filename,"content_type":ctype,"size":len(data),"created_at":t}})
        if not u:return self.send(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/channels",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            name=b.get("name","")
            if not re.fullmatch(r"[a-z0-9-]{1,32}",name):return self.send(400,{"error":"invalid channel"})
            try:cur=c.execute("INSERT INTO channels(workspace_id,name,topic) VALUES(?,?,?)",(w["id"],name,b.get("topic",""))); c.commit()
            except sqlite3.IntegrityError:return self.send(409,{"error":"duplicate channel"})
            ch=c.execute("SELECT * FROM channels WHERE id=?",(cur.lastrowid,)).fetchone(); c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],u["id"]));c.commit()
            return self.send(201,{"channel":channel_obj(ch)})
        if p=="/api/workspaces":
            slug=b.get("slug",""); name=b.get("name","")
            if not re.fullmatch(r"[a-z0-9-]{2,32}",slug):return self.send(400,{"error":"invalid slug"})
            try:
                cur=c.execute("INSERT INTO workspaces(slug,name,owner_id,join_mode) VALUES(?,?,?,'open')",(slug,name,u["id"])); wid=cur.lastrowid
                c.execute("INSERT INTO members VALUES(?,?,?)",(wid,u["id"],"owner")); cur=c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,'general')",(wid,)); cid=cur.lastrowid; c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"]));c.commit()
            except sqlite3.IntegrityError:return self.send(409,{"error":"duplicate workspace"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            return self.send(201,{"workspace":dict(w),"general_channel":channel_obj(ch)})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            if ch["is_archived"]:return self.send(423,{"error":"channel archived"})
            body=b.get("body","")
            if not isinstance(body,str) or not body.strip():return self.send(400,{"error":"empty message"})
            last=c.execute("SELECT COALESCE(MAX(event_id),0) FROM messages WHERE channel_id=?",(ch["id"],)).fetchone()[0]+1
            c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)",(ch["id"],u["id"],body,b.get("parent_id"),now(),last));c.commit()
            r=c.execute("SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=last_insert_rowid()").fetchone()
            return self.send(201,{"message":self.msg(c,r)})
        m=re.fullmatch(r"/api/messages/(\d+)/reactions",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            emoji=b.get("emoji","")
            if not emoji:return self.send(400,{"error":"emoji required"})
            c.execute("INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)",(r["id"],u["id"],emoji)); c.commit()
            return self.send(200,{"reactions":self.reaction_summary(c,r["id"])})
        return self.send(404,{"error":"not found"})
    def reaction_summary(self,c,message_id):
        rows=c.execute("SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(message_id,)).fetchall()
        return [{"emoji":x["emoji"],"count":x["count"],"user_ids":[int(v) for v in (x["ids"] or "").split(",") if v]} for x in rows]
    def do_DELETE(self):
        c=db(); p=urlparse(self.path).path
        u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/messages/(\d+)",p)
        if m:
            c.execute("UPDATE messages SET deleted=1 WHERE id=?",(m.group(1),)); c.commit()
            return self.send(200,{"deleted":True})
        m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
        if m:
            c.execute("DELETE FROM pins WHERE message_id=?",(m.group(1),)); c.commit()
            return self.send(200,{"unpinned":True})
        return self.send(404,{"error":"not found"})
    def do_PATCH(self):
        c=db(); p=urlparse(self.path).path
        try: b=self.body()
        except: return self.send(400,{"error":"invalid json"})
        u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not actor or actor["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            role=b.get("role")
            target=c.execute("SELECT user_id FROM members WHERE workspace_id=? AND user_id=?",(w["id"],m.group(2))).fetchone()
            if not target:return self.send(404,{"error":"not found"})
            if role not in ("admin","member","guest"):return self.send(400,{"error":"invalid role"})
            c.execute("UPDATE members SET role=? WHERE workspace_id=? AND user_id=?",(role,w["id"],m.group(2)));c.commit()
            return self.send(200,{"member":{"user_id":int(m.group(2)),"role":role}})
        m=re.fullmatch(r"/api/messages/(\d+)",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=?",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            if r["deleted"]:return self.send(409,{"error":"message deleted"})
            if r["author_id"]!=u["id"]:return self.send(403,{"error":"forbidden"})
            body=b.get("body","")
            if not isinstance(body,str) or not body.strip():return self.send(400,{"error":"empty message"})
            t=now(); c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(body,t,r["id"])); c.commit()
            r=c.execute("SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=?",(r["id"],)).fetchone()
            return self.send(200,{"message":self.msg(c,r)})
        m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            member=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not member or member["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            name=b.get("name",w["name"]); mode=b.get("join_mode",w["join_mode"])
            if mode not in ("open","invite_only"):return self.send(400,{"error":"invalid join_mode"})
            c.execute("UPDATE workspaces SET name=?,join_mode=? WHERE id=?",(name,mode,w["id"])); c.commit()
            return self.send(200,{"workspace":dict(c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone())})
        return self.send(404,{"error":"not found"})
    def msg(self,c,r):
        return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":{"id":r["author_id"],"username":r["username"],"display_name":r["display_name"]},"body":r["body"],"parent_id":r["parent_id"],"reply_count":c.execute("SELECT count(*) FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()[0],"created_at":r["created_at"],"edited_at":r["edited_at"],"files":[],"reactions":self.reaction_summary(c,r["id"]),"mentions":[],"event_id":r["event_id"]}
    def html(self):
        x=open("/app/index.html","rb").read()
        self.send_response(200); self.send_header("Content-Type","text/html"); self.send_header("Content-Length",str(len(x))); self.end_headers(); self.wfile.write(x)

if __name__=="__main__":
    port=int(sys.argv[1]) if len(sys.argv)>1 else 8000
    ThreadingHTTPServer(("127.0.0.1",port),H).serve_forever()

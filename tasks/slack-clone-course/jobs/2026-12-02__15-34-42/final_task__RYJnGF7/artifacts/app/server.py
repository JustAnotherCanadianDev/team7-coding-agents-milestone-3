#!/usr/bin/env python3
import os, re, json, sqlite3, hashlib, secrets, threading, time, base64, socket
from zoneinfo import ZoneInfo

from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
from email.parser import BytesParser
from email.policy import default


DB='/app/data/huddle.sqlite3'
os.makedirs('/app/data', exist_ok=True)
NODE=int(os.environ.get('NODE_ID','0'))

def now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB, timeout=5, check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=5000')
    return c
def init():
    c=db()
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,target_user_id INTEGER,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,created_at TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS channel_events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,created_at TEXT,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS dm_pairs(user_a INTEGER,user_b INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user_a,user_b));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS online_sockets(user_id INTEGER PRIMARY KEY,last_seen REAL);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,stored_path TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS file_attachments(file_id INTEGER PRIMARY KEY,message_id INTEGER);
    ''')
    c.commit()
    try: c.execute('ALTER TABLE messages ADD COLUMN mentions TEXT DEFAULT \'[]\''); c.commit()
    except sqlite3.OperationalError: pass
    c.close()
init()

def user_obj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def ws_obj(r):
    return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def ch_obj(r):
    return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'] or '','is_archived':bool(r['is_archived'])}
def password(p):
    return hashlib.sha256(p.encode()).hexdigest()
def file_obj(r):
    return {k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}
def msg_obj(c,r):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    replies=c.execute('SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()['n']
    fs=[file_obj(x) for x in c.execute('SELECT f.* FROM files f JOIN file_attachments a ON a.file_id=f.id WHERE a.message_id=? ORDER BY f.id',(r['id'],)).fetchall()]
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user_obj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':fs, 'reactions':[{'emoji':z['emoji'],'count':z['n'],'user_ids':[q['user_id'] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=? ORDER BY rowid',(r['id'],z['emoji'])).fetchall()]} for z in c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji ORDER BY min(rowid)', (r['id'],)).fetchall()], 'mentions':json.loads(r['mentions']) if 'mentions' in r.keys() and r['mentions'] else []}
def group_obj(c,g):
    return {'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[r['user_id'] for r in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(g['id'],)).fetchall()]}
def resolve_mentions(c, channel, author_id, body):
    w=c.execute('SELECT workspace_id FROM channels WHERE id=?',(channel,)).fetchone()
    if not w:return []
    ids=[]
    for m in re.finditer(r'(?<![\w])@([A-Za-z0-9_-]+)',body):
        h=m.group(1)
        if h=='channel':
            ids += [r['user_id'] for r in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id<>?',(channel,author_id))]
        elif h=='here':
            ids += [r['user_id'] for r in c.execute('SELECT cm.user_id FROM channel_members cm JOIN online_sockets o ON o.user_id=cm.user_id WHERE cm.channel_id=? AND cm.user_id<>? AND o.last_seen>?',(channel,author_id,time.time()-5))]
        else:
            g=c.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=?',(w['workspace_id'],h)).fetchone()
            if g:
                ids += [r['user_id'] for r in c.execute('SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id<>?',(g['id'],channel,author_id))]
            else:
                r=c.execute('SELECT id FROM users WHERE username=? AND id IN (SELECT user_id FROM members WHERE workspace_id=?)',(h,w['workspace_id'])).fetchone()
                if r and r['id']!=author_id: ids.append(r['id'])
    return list(dict.fromkeys(ids))

def read_state(c, channel_id, user_id):
    row=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(user_id,channel_id)).fetchone()
    last=row['last_read_event_id'] if row else 0
    total=c.execute("SELECT count(*) n FROM channel_events e JOIN messages m ON m.id=json_extract(e.payload,'$.message.id') WHERE e.channel_id=? AND e.event_id>? AND m.author_id<>?",(channel_id,last,user_id)).fetchone()['n']
    mentions=c.execute("SELECT count(*) n FROM channel_events e JOIN messages m ON m.id=json_extract(e.payload,'$.message.id') WHERE e.channel_id=? AND e.event_id>? AND m.author_id<>? AND EXISTS (SELECT 1 FROM json_each(m.mentions) j WHERE j.value=?)",(channel_id,last,user_id,user_id)).fetchone()['n']
    return {'channel_id':channel_id,'last_read_event_id':last,'unread_count':total,'mention_count':mentions}

def cursor_encode(n): return secrets.token_urlsafe(8)+'.'+str(n)
def cursor_decode(x):
    try:
        n=int(x.rsplit('.',1)[1])
        if n<0: raise ValueError()
        return n
    except: raise ValueError()

def append_event(channel_id, kind, payload):
    c=db()
    c.execute('BEGIN IMMEDIATE')
    row=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?',(channel_id,)).fetchone()
    eid=row['n']
    c.execute('INSERT INTO channel_events VALUES(?,?,?,?,?)',(channel_id,eid,kind,json.dumps(payload,separators=(',',':')),now()))
    c.commit(); c.close()
    return eid
def ws_frame(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+n.to_bytes(2,'big')
    else: h=bytes([0x81,127])+n.to_bytes(8,'big')
    return h+b

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def send(self,status,obj=None,headers=None):
        b=b'' if obj is None else json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(b)))
        if headers:
            for k,v in headers.items(): self.send_header(k,v)
        self.end_headers()
        if b: self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0') or 0)
        try: return json.loads(self.rfile.read(n) or b'{}')
        except: return None
    def auth(self):
        h=self.headers.get('Authorization','')
        if not h.startswith('Bearer '): return None
        c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h[7:],)).fetchone(); c.close()
        return r
    def require(self):
        u=self.auth()
        if not u: self.send(401,{'error':'unauthorized'})
        return u
    def do_GET(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/')
        if p=='/' or p.startswith('/static/'):
            fn='/app/static/index.html' if p=='/' else '/app'+p
            try:
                data=open(fn,'rb').read()
                typ='text/html' if fn.endswith('.html') else ('text/css' if fn.endswith('.css') else 'application/javascript')
                self.send_response(200); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
            except OSError: self.send_response(404); self.end_headers()
            return
        if len(parts)==4 and parts[0:2]==['api','files']:
            u=self.require()
            if not u:return
            c=db(); f=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone()
            if not f:c.close();return self.send(404,{'error':'not found'})
            if parts[3]=='download':
                try: data=open(f['stored_path'],'rb').read()
                except OSError: c.close();return self.send(404,{'error':'not found'})
                c.close(); self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
            c.close(); return self.send(404,{'error':'not found'})
        if len(parts)==3 and parts[0:2]==['api','files']:
            u=self.require()
            if not u:return
            c=db(); f=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone(); c.close()
            return self.send(404,{'error':'not found'}) if not f else self.send(200,{'file':file_obj(f)})
        if p=='/api/ws':
            token=parse_qs(urlparse(self.path).query).get('token',[''])[0]
            c=db(); valid=c.execute('SELECT 1 FROM tokens WHERE token=?',(token,)).fetchone(); c.close()
            if not valid:return self.send(401,{'error':'unauthorized'})
            key=self.headers.get('Sec-WebSocket-Key')
            if not key:return self.send(400,{'error':'websocket upgrade required'})
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers();self.close_connection=False
            subscribed=None; sent=0
            c=db(); wsuser=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone(); uid=wsuser['user_id']; global_sent=c.execute('SELECT COALESCE(MAX(id),0) n FROM global_events').fetchone()['n']; c.execute('INSERT OR REPLACE INTO online_sockets(user_id,last_seen) VALUES(?,?)',(uid,time.time())); c.commit(); c.close()
            try:
                self.connection.settimeout(0.15)
                while True:
                    try:
                        h=self.connection.recv(2)
                        if not h: break
                        ln=h[1]&127
                        if ln==126: ln=int.from_bytes(self.connection.recv(2),'big')
                        elif ln==127: ln=int.from_bytes(self.connection.recv(8),'big')
                        mask=self.connection.recv(4) if h[1]&128 else b''
                        raw=self.connection.recv(ln)
                        if mask: raw=bytes(raw[i]^mask[i%4] for i in range(ln))
                        if (h[0]&15)==8: break
                        if (h[0]&15)==1:
                            q=json.loads(raw.decode())
                            if q.get('type') in ('subscribe','resume'):
                                subscribed=int(q['channel_id'])
                                if q.get('type')=='resume': sent=int(q.get('since_event_id',0))
                                c=db(); head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM channel_events WHERE channel_id=?',(subscribed,)).fetchone()['n']; c.close()
                                if q.get('type')=='subscribe':
                                    self.connection.sendall(ws_frame({'type':'subscribed','channel_id':subscribed,'head_event_id':head}));sent=head
                                else:
                                    c=db(); rows=c.execute('SELECT event_id,kind,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id',(subscribed,sent)).fetchall(); c.close()
                                    for r in rows:
                                        e=json.loads(r['payload']);e.update({'type':r['kind'],'event_id':r['event_id'],'channel_id':subscribed});self.connection.sendall(ws_frame(e))
                                    self.connection.sendall(ws_frame({'type':'resumed','channel_id':subscribed,'head_event_id':head}));sent=head
                    except socket.timeout: pass
                    c=db()
                    grows=c.execute('SELECT id,payload FROM global_events WHERE id>? ORDER BY id',(global_sent,)).fetchall()
                    c.close()
                    for gr in grows:
                        self.connection.sendall(ws_frame(json.loads(gr['payload']))); global_sent=gr['id']
                    if subscribed:
                        c=db(); rows=c.execute('SELECT event_id,kind,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id',(subscribed,sent)).fetchall(); c.close()
                        for r in rows:
                            e=json.loads(r['payload']);e.update({'type':r['kind'],'event_id':r['event_id'],'channel_id':subscribed});self.connection.sendall(ws_frame(e));sent=r['event_id']
            except Exception: pass
            finally:
                try:
                    c=db(); c.execute('DELETE FROM online_sockets WHERE user_id=? AND last_seen<=?',(uid,time.time())); c.commit(); c.close()
                except Exception: pass
            return
        if p=='/api/health': return self.send(200,{'status':'ok','node_id':NODE})
        if p=='/': return self.page()
        if p=='/api/auth/me':
            u=self.require()
            return u and self.send(200,{'user':user_obj(u)})
        if p=='/api/workspaces':
            u=self.require()
            if not u:return
            c=db(); rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); c.close()
            return self.send(200,{'workspaces':[ws_obj(x) for x in rows]})
        if len(parts)==4 and parts[0:3]==['api','workspaces',''] : pass
        if len(parts)==4 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='invitations':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            a=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not a or a['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall();c.close()
            return self.send(200,{'invitations':[dict(x) for x in rows]})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='groups':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            m=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])) if w else None
            if not w:c.close();return self.send(404,{'error':'not found'})
            if not m.fetchone():c.close();return self.send(403,{'error':'forbidden'})
            rows=c.execute('SELECT * FROM groups WHERE workspace_id=? ORDER BY id',(w['id'],)).fetchall(); out=[group_obj(c,g) for g in rows];c.close();return self.send(200,{'groups':out})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='members':
            u=self.require()
            if not u:return
            slug=parts[2]; c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall(); c.close()
            return self.send(200,{'members':[dict(x) for x in m]})
        if len(parts)==3 and parts[0]=='api' and parts[1]=='workspaces':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not mem:return self.send(403,{'error':'forbidden'})
            include=urlparse(self.path).query in ('include_archived=1','include_archived=true')
            cs=c.execute('SELECT * FROM channels WHERE workspace_id=? AND is_archived=?',(w['id'],0 if not include else 0)).fetchall()
            if include: cs=c.execute('SELECT * FROM channels WHERE workspace_id=?',(w['id'],)).fetchall()
            cs=[x for x in cs if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone()]
            rs=read_state(c,cs[0]['id'],u['id']) if cs else {}
            c.close()
            return self.send(200,{'workspace':ws_obj(w),'channels':[ch_obj(x) for x in cs],'read_state':rs})
        if len(parts)==4 and parts[0:2]==['api','channels'] and parts[3]=='read':
            u=self.require()
            if not u:return
            c=db(); x=c.execute('SELECT id FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            r=read_state(c,x['id'],u['id']);c.close();return self.send(200,{'read_state':r})
        if len(parts)==4 and parts[0:2]==['api','channels'] and parts[3]=='members':
            u=self.require()
            if not u:return
            c=db(); x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            if x['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone(): c.close(); return self.send(403,{'error':'forbidden'})
            rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(x['id'],)).fetchall();c.close()
            return self.send(200,{'members':[user_obj(r) for r in rows]})
        if len(parts)==4 and parts[0:2]==['api','channels'] and parts[3]=='messages':
            u=self.require()
            if not u:return
            c=db(); x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            if x['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone(): c.close(); return self.send(403,{'error':'forbidden'})
            q=parse_qs(urlparse(self.path).query); lims=q.get('limit',['50'])[0]
            try: lim=int(lims)
            except: lim=0
            if lim<1 or lim>200:c.close();return self.send(400,{'error':'invalid limit'})
            try: off=cursor_decode(q['cursor'][0]) if 'cursor' in q else 0
            except: c.close();return self.send(400,{'error':'invalid cursor'})
            rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?',(x['id'],off,off,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(c,r) for r in rows]; c.close()
            return self.send(200,{'messages':out,'next_cursor':cursor_encode(rows[-1]['id']) if more else None})
        if len(parts)==4 and parts[0:2]==['api','messages'] and parts[3]=='replies':
            u=self.require()
            if not u:return
            c=db(); parent=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not parent:c.close();return self.send(404,{'error':'not found'})
            q=parse_qs(urlparse(self.path).query)
            try: lim=int(q.get('limit',['50'])[0]); off=cursor_decode(q['cursor'][0]) if 'cursor' in q else 0
            except: c.close();return self.send(400,{'error':'invalid pagination'})
            if lim<1 or lim>200:c.close();return self.send(400,{'error':'invalid limit'})
            rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id LIMIT ? OFFSET ?',(parent['id'],lim+1,off)).fetchall();more=len(rows)>lim;rows=rows[:lim]
            out=[msg_obj(c,r) for r in rows];c.close();return self.send(200,{'replies':out,'next_cursor':cursor_encode(off+lim) if more else None})
        if len(parts)==2 and parts[:2]==['api','search']:
            u=self.require()
            if not u:return
            qv=parse_qs(urlparse(self.path).query); term=qv.get('q',[''])[0]
            try: lim=int(qv.get('limit',['50'])[0]);off=cursor_decode(qv['cursor'][0]) if 'cursor' in qv else 0
            except: return self.send(400,{'error':'invalid pagination'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            c=db(); rows=c.execute('SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.body LIKE ? AND m.deleted=0 AND (ch.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?)) AND (? IS NULL OR ch.workspace_id=?) ORDER BY m.id DESC LIMIT ? OFFSET ?',('%'+term+'%',u['id'],qv.get('workspace_id',[None])[0],qv.get('workspace_id',[None])[0],lim+1,off)).fetchall();more=len(rows)>lim;rows=rows[:lim];out=[msg_obj(c,r) for r in rows];c.close()
            return self.send(200,{'results':out,'next_cursor':cursor_encode(off+lim) if more else None})
        if len(parts)==4 and parts[0:2]==['api','channels'] and parts[3]=='pins':
            u=self.require()
            if not u:return
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:c.close();return self.send(404,{'error':'not found'})
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
            q=parse_qs(urlparse(self.path).query)
            try: lim=int(q.get('limit',['50'])[0]); cut=cursor_decode(q['cursor'][0]) if 'cursor' in q else 0
            except: c.close();return self.send(400,{'error':'invalid pagination'})
            if lim<1 or lim>200:c.close();return self.send(400,{'error':'invalid limit'})
            rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? AND (?=0 OR p.message_id<?) ORDER BY p.pinned_at DESC LIMIT ?',(ch['id'],cut,cut,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            out=[{'message':msg_obj(c,r),'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']} for r in rows]
            c.close();return self.send(200,{'pins':out,'next_cursor':cursor_encode(rows[-1]['message_id']) if more else None})
        if len(parts)==3 and parts[0]=='api' and parts[1]=='users':
            u=self.require()
            if not u:return
            c=db(); x=c.execute('SELECT * FROM users WHERE id=?',(parts[2],)).fetchone(); c.close()
            return self.send(404 if not x else 200, {'error':'not found'} if not x else {'user':user_obj(x)})
        self.send(404,{'error':'not found'})
    def do_PATCH(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/'); b=self.body()
        if p=='/api/users/me':
            u=self.require()
            if not u:return
            if not isinstance(b,dict): return self.send(400,{'error':'invalid body'})
            limits={'display_name':(1,80),'status_text':(0,100),'status_emoji':(0,64),'avatar_url':(0,2048)}
            allowed=set(limits)|{'timezone'}
            if any(k not in allowed for k in b): return self.send(400,{'error':'invalid field'})
            for k,v in b.items():
                if not isinstance(v,str): return self.send(400,{'error':'invalid field'})
                if k in limits and not (limits[k][0] <= len(v) <= limits[k][1]): return self.send(400,{'error':'invalid length'})
            if 'timezone' in b:
                try: ZoneInfo(b['timezone'])
                except Exception: return self.send(400,{'error':'invalid timezone'})
            c=db()
            if b:
                cols=[k+'=?' for k in b]; vals=[b[k] for k in b]
                c.execute('UPDATE users SET '+','.join(cols)+' WHERE id=?',vals+[u['id']]); c.commit()
            x=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.execute('INSERT INTO global_events(payload,created_at) VALUES(?,?)',(json.dumps({'type':'user.updated','user':user_obj(x)},separators=(',',':')),now())); c.commit(); c.close()
            return self.send(200,{'user':user_obj(x)})
        if len(parts)==3 and parts[0:2]==['api','messages']:
            u=self.require()
            if not u:return
            c=db(); m=c.execute('SELECT m.*,ch.workspace_id FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(parts[2],)).fetchone()
            if not m:c.close();return self.send(404,{'error':'not found'})
            if m['deleted']:c.close();return self.send(409,{'error':'message deleted'})
            if m['author_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
            body=b.get('body') if isinstance(b,dict) else None
            if not isinstance(body,str) or not body.strip():c.close();return self.send(400,{'error':'body required'})
            edited=now();c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,edited,m['id']));c.commit()
            r=c.execute('SELECT * FROM messages WHERE id=?',(m['id'],)).fetchone();out=msg_obj(c,r);c.close()
            append_event(m['channel_id'],'message.updated',{'message':out})
            return self.send(200,{'message':out})
        if len(parts)==3 and parts[0:2]==['api','channels']:
            u=self.require()
            if not u:return
            c=db();x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(x['workspace_id'],)).fetchone(); m=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone()
            if not m and w['owner_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
            if x['is_archived']:c.close();return self.send(423,{'error':'archived'})
            topic=str(b.get('topic',''))
            if len(topic)>250:c.close();return self.send(400,{'error':'topic too long'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,x['id']));c.commit();x=c.execute('SELECT * FROM channels WHERE id=?',(x['id'],)).fetchone();c.close();append_event(x['id'],'channel.updated',{'channel':ch_obj(x)})
            return self.send(200,{'channel':ch_obj(x)})
        if len(parts)==3 and parts[0:2]==['api','workspaces']:
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            a=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not a or a['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
            if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'):c.close();return self.send(400,{'error':'invalid join_mode'})
            vals=[]; q=[]
            if 'name' in b: vals.append(b['name']);q.append('name=?')
            if 'join_mode' in b: vals.append(b['join_mode']);q.append('join_mode=?')
            if q:c.execute('UPDATE workspaces SET '+','.join(q)+' WHERE id=?',(*vals,w['id']))
            c.commit();w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone();c.close();return self.send(200,{'workspace':ws_obj(w)})
        # retain role PATCH implementation
        return self.do_PATCH_roles(p,b)
    def do_PATCH_roles(self,p,b=None):
        parts=p.strip('/').split('/'); b=self.body() if b is None else b
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='members':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(); target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],parts[4])).fetchone()
            if not target:c.close();return self.send(404,{'error':'not found'})
            role=b.get('role')
            if role not in ('owner','admin','member','guest'):c.close();return self.send(400,{'error':'invalid role'})
            if role=='owner':c.close();return self.send(400,{'error':'use transfer'})
            if not actor or actor['role'] not in ('owner','admin') or str(parts[4])==str(u['id']) or target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):c.close();return self.send(403,{'error':'forbidden'})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],parts[4]));c.commit();c.close();return self.send(200,{'member':{'user_id':int(parts[4]),'role':role}})
        if len(parts)==5 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='groups':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone() if w else None
            if not g:c.close();return self.send(404,{'error':'not found'})
            role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):c.close();return self.send(403,{'error':'forbidden'})
            if not isinstance(b,dict):c.close();return self.send(400,{'error':'invalid group'})
            if 'name' in b and (not isinstance(b['name'],str) or not b['name']):c.close();return self.send(400,{'error':'invalid group'})
            if 'name' in b:c.execute('UPDATE groups SET name=? WHERE id=?',(b['name'],g['id']))
            if 'user_ids' in b:
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                for uid in b['user_ids']:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone():c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid))
            c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone();out=group_obj(c,g);c.close();return self.send(200,{'group':out})
        if len(parts)==5 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='groups':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone() if w else None
            if not g:c.close();return self.send(404,{'error':'not found'})
            role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):c.close();return self.send(403,{'error':'forbidden'})
            if not isinstance(b,dict):c.close();return self.send(400,{'error':'invalid group'})
            if 'name' in b and (not isinstance(b['name'],str) or not b['name']):c.close();return self.send(400,{'error':'invalid group'})
            if 'name' in b:c.execute('UPDATE groups SET name=? WHERE id=?',(b['name'],g['id']))
            if 'user_ids' in b:
                if not isinstance(b['user_ids'],list):c.close();return self.send(400,{'error':'invalid group'})
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                for uid2 in b['user_ids']:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid2)).fetchone():c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid2))
            c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone();out=group_obj(c,g);c.close();return self.send(200,{'group':out})
        self.send(404,{'error':'not found'})
    def do_POST(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/'); b=None if p=='/api/files' else self.body()
        if p=='/api/dms':
            u=self.require()
            if not u:return
            if not isinstance(b,dict) or not b.get('user_id'): return self.send(400,{'error':'user_id required'})
            try: other=int(b['user_id'])
            except: return self.send(400,{'error':'invalid user_id'})
            if other==u['id']: return self.send(400,{'error':'invalid user_id'})
            c=db(); target=c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone()
            if not target:c.close();return self.send(404,{'error':'not found'})
            a,bb=sorted((u['id'],other)); row=c.execute('SELECT channel_id FROM dm_pairs WHERE user_a=? AND user_b=?',(a,bb)).fetchone()
            if row: cid=row['channel_id']
            else:
                cur=c.execute("INSERT INTO channels(workspace_id,name,is_private,is_dm) VALUES(0,?,?,1)",('dm-%s-%s'%(a,bb),1)); cid=cur.lastrowid
                c.execute('INSERT INTO dm_pairs VALUES(?,?,?)',(a,bb,cid))
                c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,bb)); c.commit()
            c.close(); return self.send(200,{'channel_id':cid})
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='invitations':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            a=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not a or a['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
            try: maxu=int(b.get('max_uses',1))
            except: maxu=0
            if maxu<1:c.close();return self.send(400,{'error':'invalid max_uses'})
            target=b.get('invited_user_id')
            if b.get('invited_username'):
                x=c.execute('SELECT id FROM users WHERE username=?',(b['invited_username'],)).fetchone(); target=x['id'] if x else None
            code=secrets.token_urlsafe(12); exp=time.time()+int(b['expires_in_seconds']) if b.get('expires_in_seconds') is not None else None
            if target:maxu=1
            c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],u['id'],exp,maxu,0,target));c.commit();row=c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone();c.close()
            return self.send(201,{'invitation':dict(row)})
        if len(parts)==4 and parts[0:2]==['api','invitations'] and parts[3]=='accept':
            u=self.require()
            if not u:return
            c=db();x=c.execute('SELECT * FROM invitations WHERE code=?',(parts[2],)).fetchone()
            if not x or x['revoked'] or x['uses']>=x['max_uses'] or (x['expires_at'] is not None and x['expires_at']<=time.time()):c.close();return self.send(404,{'error':'not found'})
            if x['target_user_id'] is not None and x['target_user_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
            c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(x['workspace_id'],u['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(parts[2],));c.commit();c.close();return self.send(200,{'accepted':True})
        if p=='/api/files':
            u=self.require()
            if not u:return
            n=int(self.headers.get('Content-Length','0') or 0)
            raw=self.rfile.read(n)
            if n>10485760+1048576:
                return self.send(413,{'error':'file too large'})
            try:
                msg=BytesParser(policy=default).parsebytes(b'Content-Type: '+self.headers.get('Content-Type','') .encode()+b'\r\nMIME-Version: 1.0\r\n\r\n'+raw)
                part=next((x for x in msg.walk() if x.get_content_disposition()=='form-data' and x.get_param('name',header='content-disposition')=='file'),None)
                if part is None: raise ValueError()
                data=part.get_payload(decode=True) or b''; filename=part.get_filename() or 'file'
            except Exception:
                return self.send(400,{'error':'file part required'})
            if len(data)>10485760:return self.send(413,{'error':'file too large'})
            os.makedirs('/app/data/files',exist_ok=True); path='/app/data/files/'+secrets.token_urlsafe(18)
            open(path,'wb').write(data); c=db(); cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,stored_path,created_at) VALUES(?,?,?,?,?,?)',(u['id'],filename,part.get_content_type() or 'application/octet-stream',len(data),path,now())); c.commit(); f=c.execute('SELECT * FROM files WHERE id=?',(cur.lastrowid,)).fetchone(); c.close()
            return self.send(201,{'file':file_obj(f)})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='groups':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])) if w else None
            if not w:c.close();return self.send(404,{'error':'not found'})
            if not mem.fetchone():c.close();return self.send(403,{'error':'forbidden'})
            h=str(b.get('handle','')) if isinstance(b,dict) else ''
            name=b.get('name') if isinstance(b,dict) else None
            ids=b.get('user_ids',[]) if isinstance(b,dict) else []
            if not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(name,str) or not name or not isinstance(ids,list):c.close();return self.send(400,{'error':'invalid group'})
            if c.execute('SELECT 1 FROM groups WHERE workspace_id=? AND handle=?',(w['id'],h)).fetchone():c.close();return self.send(409,{'error':'duplicate handle'})
            try:
                cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,name,u['id'])); gid=cur.lastrowid
                for uid in ids:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone(): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
                c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone();out=group_obj(c,g);c.close();return self.send(201,{'group':out})
            except sqlite3.IntegrityError:c.rollback();c.close();return self.send(409,{'error':'duplicate handle'})
        if p=='/api/auth/register':
            if not isinstance(b,dict) or not re.fullmatch(r'[A-Za-z0-9_]+',str(b.get('username',''))) or len(str(b.get('password','')))<8:return self.send(400,{'error':'invalid input'})
            c=db()
            try:
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(b['username'],password(b['password']),b.get('display_name') or b['username'])); uid=cur.lastrowid
                tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); c.commit(); u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            except sqlite3.IntegrityError: c.rollback(); c.close(); return self.send(409,{'error':'duplicate username'})
            c.close(); return self.send(201,{'user':user_obj(u),'token':tok})
        if p=='/api/auth/login':
            if not isinstance(b,dict): return self.send(401,{'error':'unauthorized'})
            c=db(); u=c.execute('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),password(str(b.get('password',''))))).fetchone()
            if not u:c.close(); return self.send(401,{'error':'unauthorized'})
            tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,u['id'])); c.commit(); c.close()
            return self.send(200,{'user':user_obj(u),'token':tok})
        if p=='/api/workspaces':
            u=self.require()
            if not u:return
            if not isinstance(b,dict) or not re.fullmatch(r'[a-z0-9-]{2,32}',str(b.get('slug',''))) or not b.get('name'):return self.send(400,{'error':'invalid workspace'})
            c=db()
            try:
                cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(b['slug'],b['name'],u['id'])); wid=cur.lastrowid
                c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit()
            except sqlite3.IntegrityError:c.rollback();c.close();return self.send(409,{'error':'duplicate slug'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();c.close()
            return self.send(201,{'workspace':ws_obj(w),'general_channel':ch_obj(ch)})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='channels':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not mem:return self.send(403,{'error':'forbidden'})
            if mem['role']=='guest' or (bool(b.get('is_private')) and mem['role'] not in ('owner','admin')): return self.send(403,{'error':'forbidden'})
            name=str(b.get('name',''))
            topic=str(b.get('topic',''))
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name) or len(topic)>250:return self.send(400,{'error':'invalid channel'})
            try:
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(bool(b.get('is_private'))),topic));cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit()
            except sqlite3.IntegrityError:c.rollback();c.close();return self.send(409,{'error':'duplicate channel'})
            x=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();c.close();return self.send(201,{'channel':ch_obj(x)})
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='transfer_ownership':
            u=self.require()
            if not u:return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            a=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            target_id=b.get('new_owner_id') if isinstance(b,dict) else None
            t=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()
            if not a or a['role']!='owner':c.close();return self.send(403,{'error':'forbidden'})
            if not t or t['role']!='admin':c.close();return self.send(400,{'error':'target must be admin'})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target_id))
            c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target_id,w['id']));c.commit()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone();c.close()
            return self.send(200,{'workspace':ws_obj(w)})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='channels' and parts[3] in ('leave','archive','unarchive'):
            u=self.require(); 
            if not u:return
            c=db();x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(x['workspace_id'],)).fetchone()
            if parts[3]=='leave':
                cur=c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id']));c.commit();c.close();
                if cur.rowcount: append_event(x['id'],'member.left',{'user_id':u['id']})
                return self.send(200,{'channel':ch_obj(x)})
            if w['owner_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
            flag=1 if parts[3]=='archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,x['id']));c.commit();x=c.execute('SELECT * FROM channels WHERE id=?',(x['id'],)).fetchone();c.close();append_event(x['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':ch_obj(x)});return self.send(200,{'channel':ch_obj(x)})
        if len(parts)==4 and parts[0:2]==['api','channels'] and parts[3]=='read':
            u=self.require()
            if not u:return
            c=db(); x=c.execute('SELECT id FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            old=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],x['id'])).fetchone()
            val=int(b.get('last_read_event_id',0)); cur=old['last_read_event_id'] if old else 0
            if val>cur:c.execute('INSERT INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(u['id'],x['id'],val));c.commit()
            r=read_state(c,x['id'],u['id']);c.close();return self.send(200,{'read_state':r})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='channels' and parts[3]=='messages':
            u=self.require()
            if not u:return
            c=db();x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:c.close();return self.send(404,{'error':'not found'})
            if x['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone(): c.close(); return self.send(403,{'error':'forbidden'})
            body=b.get('body') if isinstance(b,dict) else None
            if not isinstance(body,str) or not body.strip():c.close();return self.send(400,{'error':'body required'})
            if body.startswith('/') and not body.startswith('//'):
                cmd,_,text=body.partition(' '); text=text.strip()
                if cmd=='/me':
                    if not text:c.close();return self.send(400,{'error':'text required'})
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd in ('/topic','/archive','/unarchive','/invite'):
                    w=c.execute('SELECT * FROM workspaces WHERE id=?',(x['workspace_id'],)).fetchone()
                    member=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(x['workspace_id'],u['id'])).fetchone()
                    if not member:c.close();return self.send(403,{'error':'forbidden'})
                    if cmd=='/topic':
                        if len(text)>250:c.close();return self.send(400,{'error':'invalid topic'})
                        if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone() and w['owner_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
                        c.execute('UPDATE channels SET topic=? WHERE id=?',(text,x['id']));c.commit(); x=c.execute('SELECT * FROM channels WHERE id=?',(x['id'],)).fetchone(); c.close()
                        append_event(x['id'],'channel.updated',{'channel':ch_obj(x)}); return self.send(201,{'message':None,'channel':ch_obj(x)})
                    if cmd in ('/archive','/unarchive'):
                        if w['owner_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
                        flag=1 if cmd=='/archive' else 0
                        c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,x['id']));c.commit();x=c.execute('SELECT * FROM channels WHERE id=?',(x['id'],)).fetchone();c.close()
                        append_event(x['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':ch_obj(x)})
                        return self.send(201,{'message':None,'channel':ch_obj(x)})
                    if cmd=='/invite':
                        name=text[1:] if text.startswith('@') else text
                        target=c.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone()
                        if not target:c.close();return self.send(404,{'error':'not found'})
                        if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(x['workspace_id'],target['id'])).fetchone():c.close();return self.send(404,{'error':'not found'})
                        c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(x['id'],target['id']));c.commit();c.close()
                        append_event(x['id'],'member.joined',{'user_id':target['id']})
                        return self.send(201,{'message':None,'invited_user':user_obj(target)})
                else:
                    c.close();return self.send(400,{'error':'unknown command'})
            if x['is_archived']:c.close();return self.send(423,{'error':'archived'})
            parent=b.get('parent_id')
            if parent:
                pr=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parent,)).fetchone()
                if not pr or pr['channel_id']!=x['id']:c.close();return self.send(400,{'error':'invalid parent'})
            file_ids=b.get('file_ids',[]) if isinstance(b,dict) else []
            if not isinstance(file_ids,list) or len(file_ids)!=len(set(str(z) for z in file_ids)): c.close();return self.send(400,{'error':'invalid files'})
            for fid in file_ids:
                f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM file_attachments WHERE file_id=?',(fid,)).fetchone(): c.close();return self.send(400,{'error':'invalid file'})
            ts=now(); mentions=resolve_mentions(c,x['id'],u['id'],body); cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,mentions) VALUES(?,?,?,?,?,?)',(x['id'],u['id'],body,parent,ts,json.dumps(mentions))); mid=cur.lastrowid; [c.execute('INSERT INTO file_attachments(file_id,message_id) VALUES(?,?)',(fid,mid)) for fid in file_ids]; c.commit();r=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone();out=msg_obj(c,r);c.close();eid=append_event(x['id'],'message.reply' if parent else 'message.created',{'message':out});return self.send(201,{'message':out})
        if len(parts)==4 and parts[0:2]==['api','messages'] and parts[3]=='reactions':
            u=self.require()
            if not u:return
            emoji=b.get('emoji') if isinstance(b,dict) else None
            if not isinstance(emoji,str) or not emoji:return self.send(400,{'error':'emoji required'})
            c=db(); m=c.execute('SELECT m.*,ch.is_private,ch.id cid FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=? AND m.deleted=0',(parts[2],)).fetchone()
            if not m:c.close();return self.send(404,{'error':'not found'})
            if m['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['cid'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
            cur=c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?,?)',(m['id'],u['id'],emoji,now()));c.commit()
            out=msg_obj(c,m); c.close()
            if cur.rowcount: append_event(m['cid'],'reaction.added',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            return self.send(200,{'reactions':out['reactions']})
        if len(parts)==4 and parts[0:2]==['api','messages'] and parts[3]=='pin':
            u=self.require()
            if not u:return
            c=db();m=c.execute('SELECT m.*,ch.is_archived FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(parts[2],)).fetchone()
            if not m:c.close();return self.send(404,{'error':'not found'})
            if m['is_archived']:c.close();return self.send(423,{'error':'archived'})
            t=now();c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(m['id'],u['id'],t));c.commit();r=c.execute('SELECT * FROM pins WHERE message_id=?',(m['id'],)).fetchone();c.close()
            return self.send(200,{'pin':{'message_id':r['message_id'],'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']}})
        if len(parts)==4 and parts[0]=='api' and parts[1]=='channels' and parts[3]=='join':
            u=self.require()
            if not u:return
            c=db();x=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not x:return self.send(404,{'error':'not found'})
            if x['is_private']: 
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
            existing=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(x['workspace_id'],u['id'])).fetchone()
            wmode=c.execute('SELECT join_mode FROM workspaces WHERE id=?',(x['workspace_id'],)).fetchone()
            if not existing and wmode['join_mode']=='invite_only': c.close(); return self.send(403,{'error':'forbidden'})
            if existing and existing['role']=='guest': c.close(); return self.send(403,{'error':'forbidden'})
            c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(x['workspace_id'],u['id'],'member'));cur=c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(x['id'],u['id']));c.commit();c.close();
            if cur.rowcount: append_event(x['id'],'member.joined',{'user_id':u['id']})
            return self.send(200,{'channel':ch_obj(x)})
        self.send(404,{'error':'not found'})
    def do_DELETE(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/')
        if len(parts)==3 and parts[0:2]==['api','messages']:
            u=self.require()
            if not u:return
            c=db();m=c.execute('SELECT m.*,ch.workspace_id FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(parts[2],)).fetchone()
            if not m:c.close();return self.send(404,{'error':'not found'})
            if not m['deleted']:
                owner=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(m['workspace_id'],)).fetchone()
                if m['author_id']!=u['id'] and (not owner or owner['owner_id']!=u['id']):c.close();return self.send(403,{'error':'forbidden'})
                c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m['id'],));c.commit();c.close()
                append_event(m['channel_id'],'message.deleted',{'message_id':m['id']})
            else:c.close()
            return self.send(200,{'deleted':True})
        if len(parts)==5 and parts[0:2]==['api','messages'] and parts[3]=='reactions':
            u=self.require()
            if not u:return
            emoji=unquote(parts[4])
            c=db(); m=c.execute('SELECT m.*,ch.is_private,ch.id cid FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=? AND m.deleted=0',(parts[2],)).fetchone()
            if not m:c.close();return self.send(404,{'error':'not found'})
            if m['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['cid'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
            cur=c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji));c.commit()
            out=msg_obj(c,m); c.close()
            if cur.rowcount: append_event(m['cid'],'reaction.removed',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            return self.send(200,{'reactions':out['reactions']})
        if len(parts)==4 and parts[0:2]==['api','messages'] and parts[3]=='pin':
            u=self.require()
            if not u:return
            c=db();c.execute('DELETE FROM pins WHERE message_id=?',(parts[2],));c.commit();c.close();return self.send(200,{'unpinned':True})
        if len(parts)==5 and parts[0]=='api' and parts[1]=='workspaces' and parts[3]=='groups':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone() if w else None
            if not g:
                c.close();return self.send(200,{'deleted':True})
            role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):c.close();return self.send(403,{'error':'forbidden'})
            c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],));c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit();c.close();return self.send(200,{'deleted':True})
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='invitations':
            u=self.require()
            if not u:return
            c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();a=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:return self.send(404,{'error':'not found'})
            if not a or a['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
            c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(parts[4],w['id']));c.commit();c.close();return self.send(200,{'deleted':True})
        self.send(404,{'error':'not found'})
    def page(self):
        html='''<!doctype html><html><body><h1>Huddle</h1><div id="app">Loading</div></body></html>'''
        self.send(200,None,{'Content-Type':'text/html'})
        self.wfile.write(html.encode())
if __name__=='__main__':
    from sys import argv
    port=int(argv[1]); ThreadingHTTPServer(('127.0.0.1',port),Handler).serve_forever()

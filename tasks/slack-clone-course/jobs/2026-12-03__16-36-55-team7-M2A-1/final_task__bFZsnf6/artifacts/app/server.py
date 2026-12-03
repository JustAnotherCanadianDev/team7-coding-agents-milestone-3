#!/usr/bin/env python3
import json, os, re, sqlite3, sys, hashlib, secrets, time, base64, socket, cgi
from zoneinfo import ZoneInfo
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote
from datetime import datetime, timezone

DB='/app/huddle.db'
NODE=int(os.environ.get('NODE_ID','0'))

def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB, timeout=15, isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, password TEXT, display_name TEXT, timezone TEXT DEFAULT 'UTC', avatar_url TEXT DEFAULT '', status_text TEXT DEFAULT '', status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY, user_id INTEGER, created_at TEXT);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, name TEXT, owner_id INTEGER, join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER, name TEXT, is_private INTEGER DEFAULT 0, is_dm INTEGER DEFAULT 0, topic TEXT DEFAULT '', is_archived INTEGER DEFAULT 0, UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER, user_id INTEGER, role TEXT DEFAULT 'member', PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER, user_id INTEGER, PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY, workspace_id INTEGER, creator_id INTEGER, invited_user_id INTEGER, expires_at TEXT, max_uses INTEGER, uses INTEGER DEFAULT 0, revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, author_id INTEGER, body TEXT, parent_id INTEGER, created_at TEXT, edited_at TEXT, deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY, pinned_by INTEGER, pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS channel_seq(channel_id INTEGER PRIMARY KEY, seq INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER, event_id INTEGER, kind TEXT, payload TEXT, created_at TEXT, PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS message_mentions(message_id INTEGER, user_id INTEGER, PRIMARY KEY(message_id,user_id));
    CREATE TABLE IF NOT EXISTS read_states(channel_id INTEGER, user_id INTEGER, last_read_event_id INTEGER DEFAULT 0, PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER, user_id INTEGER, emoji TEXT, created_at TEXT, PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS dms(user_low INTEGER, user_high INTEGER, channel_id INTEGER UNIQUE, PRIMARY KEY(user_low,user_high));
    CREATE TABLE IF NOT EXISTS profile_events(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, payload TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER, handle TEXT, name TEXT, creator_id INTEGER, UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER, user_id INTEGER, PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS ws_presence(token TEXT PRIMARY KEY, user_id INTEGER, connected_at TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT, uploader_id INTEGER, filename TEXT, content_type TEXT, size INTEGER, path TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER, file_id INTEGER UNIQUE, PRIMARY KEY(message_id,file_id));
    ''')
    return c
def file_obj(r):
    return {k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}
def message_files(c, message_id):
    return [file_obj(x) for x in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=? ORDER BY f.id',(message_id,)).fetchall()]
def user_obj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def ws_obj(r):
    return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def append_event(c, channel_id, kind, payload):
    c.execute('BEGIN IMMEDIATE')
    row=c.execute('SELECT seq FROM channel_seq WHERE channel_id=?',(channel_id,)).fetchone()
    eid=(row['seq'] if row else 0)+1
    if row:c.execute('UPDATE channel_seq SET seq=? WHERE channel_id=?',(eid,channel_id))
    else:c.execute('INSERT INTO channel_seq(channel_id,seq) VALUES(?,?)',(channel_id,eid))
    c.execute('INSERT INTO events(channel_id,event_id,kind,payload,created_at) VALUES(?,?,?,?,?)',(channel_id,eid,kind,json.dumps(payload),now()))
    c.execute('COMMIT')
    return eid
def ws_frame(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126:h=bytes([129,n])
    elif n<65536:h=bytes([129,126])+n.to_bytes(2,'big')
    else:h=bytes([129,127])+n.to_bytes(8,'big')
    return h+b
def ch_obj(r):
    d={k:r[k] for k in ('id','workspace_id','name','topic')}; d['is_archived']=bool(r['is_archived'])
    d['is_private']=bool(r['is_private']); d['is_dm']=bool(r['is_dm']); return d
def cursor_encode(pos):
    import base64
    return base64.urlsafe_b64encode(('h:'+str(pos)).encode()).decode().rstrip('=')
def cursor_decode(v):
    import base64
    if not v:return 0
    try:
        x=base64.urlsafe_b64decode(v+'='*((4-len(v)%4)%4)).decode()
        if not x.startswith('h:') or int(x[2:])<0:raise ValueError()
        return int(x[2:])
    except Exception: raise ValueError()
def resolve_mentions(c, channel_id, author_id, body):
    ch=c.execute('SELECT workspace_id FROM channels WHERE id=?',(channel_id,)).fetchone()
    if not ch:return []
    ids=[]
    for m in re.finditer(r'(?<![A-Za-z0-9_@])@([A-Za-z0-9_-]+)',body):
        tag=m.group(1); low=tag.lower()
        if low=='channel':
            ids += [x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(channel_id,author_id)).fetchall()]
        elif low=='here':
            ids += [x['user_id'] for x in c.execute('SELECT DISTINCT cm.user_id FROM channel_members cm JOIN ws_presence wp ON wp.user_id=cm.user_id WHERE cm.channel_id=? AND cm.user_id!=?',(channel_id,author_id)).fetchall()]
        else:
            g=c.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=?',(ch['workspace_id'],tag)).fetchone()
            if g:
                ids += [x['user_id'] for x in c.execute('SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id!=?',(g['id'],channel_id,author_id)).fetchall()]
            else:
                x=c.execute('SELECT id FROM users WHERE username=? AND id!=? AND EXISTS (SELECT 1 FROM members WHERE workspace_id=? AND user_id=users.id)',(tag,author_id,ch['workspace_id'])).fetchone()
                if x: ids.append(x['id'])
    return list(dict.fromkeys(ids))
def group_obj(c,r):
    return {'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(r['id'],)).fetchall()]}
def read_state(c, channel_id, user_id):
    row=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(channel_id,user_id)).fetchone()
    last=row['last_read_event_id'] if row else 0
    total=c.execute('SELECT COALESCE(seq,0) seq FROM channel_seq WHERE channel_id=?',(channel_id,)).fetchone()
    head=total['seq'] if total else 0
    mentions=c.execute('SELECT count(*) n FROM events e JOIN message_mentions mm ON mm.message_id=json_extract(e.payload,"$.message.id") WHERE e.channel_id=? AND e.event_id>? AND mm.user_id=?',(channel_id,last,user_id)).fetchone()['n']
    unread=c.execute("SELECT count(*) n FROM events WHERE channel_id=? AND event_id>? AND kind IN ('message.created','message.reply') AND COALESCE(json_extract(payload,'$.author_id'),json_extract(payload,'$.message.author_id'),-1)<>?",(channel_id,last,user_id)).fetchone()['n']
    return {'channel_id':channel_id,'last_read_event_id':last,'unread_count':unread,'mention_count':mentions}
def reactions_of(c, message_id):
    rows=c.execute('SELECT emoji,user_id FROM reactions WHERE message_id=? ORDER BY rowid',(message_id,)).fetchall()
    out=[]
    for x in rows:
        z=next((v for v in out if v['emoji']==x['emoji']),None)
        if not z:
            z={'emoji':x['emoji'],'count':0,'user_ids':[]}; out.append(z)
        z['user_ids'].append(x['user_id']); z['count']+=1
    return out
def msg_obj(c,r):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    replies=c.execute('SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()['n']
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user_obj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':message_files(c,r['id']),'reactions':reactions_of(c,r['id']),'mentions':[x['user_id'] for x in c.execute('SELECT user_id FROM message_mentions WHERE message_id=?',(r['id'],)).fetchall()]}

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def send(self,code,obj=None,headers=None):
        b=b'' if obj is None else json.dumps(obj,separators=(',',':')).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(b)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        if b: self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0'))
        try: return json.loads(self.rfile.read(n) or b'{}')
        except: return None
    def auth(self,c):
        h=self.headers.get('Authorization','')
        if not h.startswith('Bearer '): return None
        r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h[7:],)).fetchone()
        return r
    def route(self):
        return [x for x in urlparse(self.path).path.split('/') if x]
    def do_GET(self):
        path=urlparse(self.path).path
        if path=='/':
            try:b=open('/app/static/index.html','rb').read()
            except OSError:return self.send_error(404)
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        if path in ('/static/app.js','/static/app.css'):
            try:b=open('/app'+path,'rb').read()
            except OSError:return self.send_error(404)
            ct='application/javascript' if path.endswith('.js') else 'text/css'
            self.send_response(200); self.send_header('Content-Type',ct); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        if urlparse(self.path).path=='/api/ws':
            q=urlparse(self.path).query
            token=''
            for part in q.split('&'):
                if part.startswith('token='): token=part[6:]
            c=db()
            valid=c.execute('SELECT u.id FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(token,)).fetchone()
            if not valid:
                self.send_error(401)
                return
            key=self.headers.get('Sec-WebSocket-Key')
            if not key or self.headers.get('Upgrade','').lower()!='websocket':
                self.send_error(400)
                return
            import hashlib as _h
            accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            crlf=chr(13)+chr(10); raw=('HTTP/1.1 101 Switching Protocols'+crlf+'Upgrade: websocket'+crlf+'Connection: Upgrade'+crlf+'Sec-WebSocket-Accept: '+accept+crlf+crlf).encode()
            self.wfile.write(raw); self.wfile.flush()
            presence_key=secrets.token_hex(16); c.execute('INSERT INTO ws_presence VALUES(?,?,?)',(presence_key,valid['id'],now()))
            self.connection.settimeout(0.2)
            subscribed={}
            pr=c.execute('SELECT COALESCE(MAX(id),0) n FROM profile_events').fetchone()['n']
            def sendws(x):
                self.connection.sendall(ws_frame(x))
            def read_frame():
                try:
                    h=self.connection.recv(2)
                    if not h:return None
                    ln=h[1]&127
                    if ln==126:ln=int.from_bytes(self.connection.recv(2),'big')
                    elif ln==127:ln=int.from_bytes(self.connection.recv(8),'big')
                    mask=self.connection.recv(4) if h[1]&128 else b''
                    data=self.connection.recv(ln)
                    if mask:data=bytes(data[i]^mask[i%4] for i in range(len(data)))
                    return json.loads(data.decode()) if data else None
                except socket.timeout:return None
                except Exception:return False
            while True:
                incoming=read_frame()
                if incoming is False:break
                if isinstance(incoming,dict):
                    typ=incoming.get('type'); cid=int(incoming.get('channel_id',0) or 0)
                    if typ=='subscribe' and cid:
                        hr=c.execute('SELECT seq FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); head=hr['seq'] if hr else 0
                        subscribed[cid]=head; sendws({'type':'subscribed','channel_id':cid,'head_event_id':head})
                    elif typ=='resume' and cid:
                        since=int(incoming.get('since_event_id',0))
                        rows=c.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                        for e in rows:
                            x=json.loads(e['payload']); x.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}); sendws(x)
                        hr=c.execute('SELECT seq FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); head=hr['seq'] if hr else 0
                        subscribed[cid]=head; sendws({'type':'resumed','channel_id':cid,'head_event_id':head})
                    elif typ=='close': break
                prows=c.execute('SELECT id,payload FROM profile_events WHERE id>? ORDER BY id',(pr,)).fetchall()
                for pe in prows:
                    sendws({'type':'user.updated','user':json.loads(pe['payload'])}); pr=pe['id']
                for cid,last in list(subscribed.items()):
                    rows=c.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall()
                    for e in rows:
                        x=json.loads(e['payload']); x.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}); sendws(x); subscribed[cid]=e['event_id']
            c.execute('DELETE FROM ws_presence WHERE token=?',(presence_key,))
            return
        c=db(); p=self.route()
        if p==['api','health']: return self.send(200,{'status':'ok','node_id':NODE})
        u=self.auth(c)
        if p[:3]==['api','auth','me']:
            return self.send(200,{'user':user_obj(u)}) if u else self.send(401,{'error':'unauthorized'})
        if not u: return self.send(401,{'error':'unauthorized'})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
            return self.send(200,{'groups':[group_obj(c,x) for x in c.execute('SELECT * FROM groups WHERE workspace_id=? ORDER BY id',(w['id'],)).fetchall()]})
        if len(p)==3 and p[1]=='files' and p[2].isdigit():
            f=c.execute('SELECT * FROM files WHERE id=?',(p[2],)).fetchone()
            if not f:return self.send(404,{'error':'not found'})
            return self.send(200,{'file':file_obj(f)})
        if len(p)==4 and p[1]=='files' and p[3]=='download':
            f=c.execute('SELECT * FROM files WHERE id=?',(p[2],)).fetchone()
            if not f:return self.send(404,{'error':'not found'})
            try: data=open(f['path'],'rb').read()
            except OSError:return self.send(404,{'error':'not found'})
            self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Length',str(len(data))); self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"'); self.end_headers(); self.wfile.write(data); return
        if len(p)==3 and p[1]=='users':
            x=c.execute('SELECT * FROM users WHERE id=?',(p[2],)).fetchone()
            return self.send(404,{'error':'not found'}) if not x else self.send(200,{'user':user_obj(x)})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?)',(w['id'],now())).fetchall()
            return self.send(200,{'invitations':[dict(x) for x in rows]})
        if p==['api','workspaces']:
            rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=? ORDER BY w.id',(u['id'],)).fetchall()
            return self.send(200,{'workspaces':[ws_obj(x) for x in rows]})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='members':
            r=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(r['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            ms=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(r['id'],)).fetchall()
            return self.send(200,{'members':[dict(x) for x in ms]})
        if len(p)==3 and p[:2]==['api','workspaces']:
            r=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(r['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            include=urlparse(self.path).query in ('include_archived=1','include_archived=true')
            cs=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(r['id'],int(include))).fetchall()
            cs=[x for x in cs if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone()]
            rst={'channel_id':0,'last_read_event_id':0,'unread_count':0,'mention_count':0}
            for x in cs:
                z=read_state(c,x['id'],u['id']); rst['unread_count']+=z['unread_count']; rst['mention_count']+=z['mention_count']; rst['last_read_event_id']=max(rst['last_read_event_id'],z['last_read_event_id'])
            return self.send(200,{'workspace':ws_obj(r),'channels':[ch_obj(x) for x in cs],'read_state':rst})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='read':
            if not c.execute('SELECT id FROM channels WHERE id=?',(p[2],)).fetchone(): return self.send(404,{'error':'not found'})
            return self.send(200,{'read_state':read_state(c,int(p[2]),u['id'])})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='members':
            r=c.execute('SELECT * FROM channels WHERE id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            if r['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            ms=c.execute('SELECT u.* FROM users u JOIN channel_members m ON m.user_id=u.id WHERE m.channel_id=?',(r['id'],)).fetchall()
            return self.send(200,{'members':[user_obj(x) for x in ms]})
        if len(p)==4 and p[:3]==['api','messages',p[2]] and p[3]=='pin':
            r=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
            if ch['is_archived']:return self.send(423,{'error':'channel archived'})
            t=now(); c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(r['id'],u['id'],t))
            x=c.execute('SELECT * FROM pins WHERE message_id=?',(r['id'],)).fetchone()
            return self.send(200,{'pin':{'message_id':x['message_id'],'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']}})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='read':
            if not c.execute('SELECT id FROM channels WHERE id=?',(p[2],)).fetchone(): return self.send(404,{'error':'not found'})
            try: x=max(0,int(d.get('last_read_event_id',0)))
            except: return self.send(400,{'error':'invalid event'})
            old=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(p[2],u['id'])).fetchone()
            cur=old['last_read_event_id'] if old else 0
            if x>cur: c.execute('INSERT OR REPLACE INTO read_states(channel_id,user_id,last_read_event_id) VALUES(?,?,?)',(p[2],u['id'],x))
            return self.send(200,{'read_state':read_state(c,int(p[2]),u['id'])})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(p[2],)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            try: off=cursor_decode(urlparse(self.path).query.split('cursor=')[1].split('&')[0] if 'cursor=' in urlparse(self.path).query else '')
            except ValueError:return self.send(400,{'error':'invalid cursor'})
            qs=urlparse(self.path).query
            try: lim=int(next((x.split('=')[1] for x in qs.split('&') if x.startswith('limit=')),'50'))
            except: return self.send(400,{'error':'invalid limit'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?',(ch['id'],off,off,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            return self.send(200,{'messages':[msg_obj(c,x) for x in rows],'next_cursor':cursor_encode(rows[-1]['id']) if more and rows else None})
        if len(p)==4 and p[:3]==['api','messages',p[2]] and p[3]=='replies':
            try: parent=int(p[2]); off=cursor_decode(urlparse(self.path).query.split('cursor=')[1].split('&')[0] if 'cursor=' in urlparse(self.path).query else '')
            except: return self.send(400,{'error':'invalid cursor'})
            qs=urlparse(self.path).query
            try: lim=int(next((x.split('=')[1] for x in qs.split('&') if x.startswith('limit=')),'50'))
            except: return self.send(400,{'error':'invalid limit'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            if not c.execute('SELECT id FROM messages WHERE id=?',(parent,)).fetchone():return self.send(404,{'error':'not found'})
            rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND (?=0 OR id>?) ORDER BY id ASC LIMIT ?',(parent,off,off,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            return self.send(200,{'replies':[msg_obj(c,x) for x in rows],'next_cursor':cursor_encode(rows[-1]['id']) if more and rows else None})
        if p[:2]==['api','search']:
            qs=urlparse(self.path).query
            try: off=cursor_decode(next((x.split('=')[1] for x in qs.split('&') if x.startswith('cursor=')),''))
            except: return self.send(400,{'error':'invalid cursor'})
            try: lim=int(next((x.split('=')[1] for x in qs.split('&') if x.startswith('limit=')),'50'))
            except: return self.send(400,{'error':'invalid limit'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            q=next((x.split('=',1)[1] for x in qs.split('&') if x.startswith('q=')),'')
            wid=next((x.split('=',1)[1] for x in qs.split('&') if x.startswith('workspace_id=')),None)
            cond=' AND (? IS NULL OR ch.workspace_id=?)'
            rows=c.execute('SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? LEFT JOIN channel_members cm ON cm.channel_id=ch.id AND cm.user_id=? WHERE m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR cm.user_id IS NOT NULL) AND (?=0 OR m.id<?)'+cond+' ORDER BY m.id DESC LIMIT ?',(u['id'],u['id'],'%'+q+'%',off,off,wid,wid,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            return self.send(200,{'results':[msg_obj(c,x) for x in rows],'next_cursor':cursor_encode(rows[-1]['id']) if more and rows else None})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='pins':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(p[2],)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
            qs=urlparse(self.path).query
            try: off=cursor_decode(next((x.split('=')[1] for x in qs.split('&') if x.startswith('cursor=')),''))
            except: return self.send(400,{'error':'invalid cursor'})
            try: lim=int(next((x.split('=')[1] for x in qs.split('&') if x.startswith('limit=')),'50'))
            except: return self.send(400,{'error':'invalid limit'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT 201 OFFSET ?',(ch['id'],off)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            pins=[{'message':msg_obj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows]
            return self.send(200,{'pins':pins,'next_cursor':cursor_encode(off+lim) if more else None})
        self.send(404,{'error':'not found'})
    def do_POST(self):
        c=db(); p=self.route()
        if p==['api','files']:
            u=self.auth(c)
            if not u:return self.send(401,{'error':'unauthorized'})
            n=int(self.headers.get('Content-Length','0')); raw=self.rfile.read(n)
            if n>10*1024*1024+1024:return self.send(413,{'error':'file too large'})
            ct=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ct:return self.send(400,{'error':'multipart required'})
            mm=re.search(r'boundary=(?:"([^"]+)"|([^;]+))',ct)
            if not mm:return self.send(400,{'error':'missing boundary'})
            boundary=(mm.group(1) or mm.group(2)).encode()
            filename=None; ctype='application/octet-stream'; data=None
            for part in raw.split(b'--'+boundary):
                if b'Content-Disposition:' not in part or b'name="file"' not in part:continue
                head,sep,partbody=part.partition(b'\r\n\r\n')
                if not sep:continue
                fm=re.search(br'filename="([^"]*)"',head)
                filename=fm.group(1).decode('utf-8','replace') if fm else ''
                tm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
                ctype=tm.group(1).decode().strip() if tm else 'application/octet-stream'
                data=partbody[:-2] if partbody.endswith(b'\r\n') else partbody
                break
            if filename is None:return self.send(400,{'error':'file part required'})
            if len(data)>10*1024*1024:return self.send(413,{'error':'file too large'})
            os.makedirs('/app/data',exist_ok=True)
            path='/app/data/'+secrets.token_hex(16)
            open(path,'wb').write(data); t=now()
            cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,path,created_at) VALUES(?,?,?,?,?,?)',(u['id'],filename,ctype,len(data),path,t))
            return self.send(201,{'file':file_obj(c.execute('SELECT * FROM files WHERE id=?',(cur.lastrowid,)).fetchone())})
        d=self.body()
        if p==['api','auth','register']:
            if not isinstance(d,dict) or not d.get('username') or not d.get('password') or not re.fullmatch(r'[A-Za-z0-9_]+',str(d['username'])) or len(d['password'])<8:return self.send(400,{'error':'invalid registration'})
            try:
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(d['username'],hashlib.sha256(d['password'].encode()).hexdigest(),d.get('display_name') or d['username']))
            except sqlite3.IntegrityError:return self.send(409,{'error':'username exists'})
            uid=cur.lastrowid; tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?,?)',(tok,uid,now()))
            return self.send(201,{'user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()),'token':tok})
        if p==['api','auth','login']:
            r=c.execute('SELECT * FROM users WHERE username=?',(d.get('username'),)).fetchone() if isinstance(d,dict) else None
            if not r or hashlib.sha256(str(d.get('password','')).encode()).hexdigest()!=r['password']:return self.send(401,{'error':'invalid credentials'})
            tok=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?,?)',(tok,r['id'],now()))
            return self.send(200,{'user':user_obj(r),'token':tok})
        u=self.auth(c)
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
            h=str(d.get('handle','')); name=d.get('name',''); ids=d.get('user_ids',[])
            if not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(name,str) or not isinstance(ids,list):return self.send(400,{'error':'invalid group'})
            try:
                cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,name,u['id']))
                for uid in ids:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone():
                        c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(cur.lastrowid,uid))
            except sqlite3.IntegrityError:return self.send(409,{'error':'group exists'})
            return self.send(201,{'group':group_obj(c,c.execute('SELECT * FROM groups WHERE id=?',(cur.lastrowid,)).fetchone())})
        if not u:return self.send(401,{'error':'unauthorized'})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='read':
            if not c.execute('SELECT id FROM channels WHERE id=?',(p[2],)).fetchone(): return self.send(404,{'error':'not found'})
            try: requested=max(0,int(d.get('last_read_event_id',0)))
            except: return self.send(400,{'error':'invalid event'})
            old=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(p[2],u['id'])).fetchone()
            current=old['last_read_event_id'] if old else 0
            if requested>current:c.execute('INSERT OR REPLACE INTO read_states(channel_id,user_id,last_read_event_id) VALUES(?,?,?)',(p[2],u['id'],requested))
            return self.send(200,{'read_state':read_state(c,int(p[2]),u['id'])})
        if p==['api','dms']:
            if not isinstance(d,dict) or not d.get('user_id'): return self.send(400,{'error':'user_id required'})
            try: other=int(d['user_id'])
            except: return self.send(400,{'error':'invalid user_id'})
            if not c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone(): return self.send(404,{'error':'not found'})
            lo,hi=sorted((u['id'],other))
            row=c.execute('SELECT channel_id FROM dms WHERE user_low=? AND user_high=?',(lo,hi)).fetchone()
            if row:return self.send(200,{'channel_id':row['channel_id']})
            c.execute('BEGIN IMMEDIATE')
            try:
                row=c.execute('SELECT channel_id FROM dms WHERE user_low=? AND user_high=?',(lo,hi)).fetchone()
                if row: cid=row['channel_id']
                else:
                    cur=c.execute("INSERT INTO channels(workspace_id,name,is_dm,topic) VALUES(NULL,?,?,?)",(f'dm-{lo}-{hi}',1,''))
                    cid=cur.lastrowid
                    c.execute('INSERT INTO dms(user_low,user_high,channel_id) VALUES(?,?,?)',(lo,hi,cid))
                    c.execute('INSERT INTO channel_members VALUES(?,?),(?,?)',(cid,lo,cid,hi))
                c.execute('COMMIT')
            except Exception:
                c.execute('ROLLBACK'); raise
            return self.send(200,{'channel_id':cid})

        if len(p)==4 and p[:3]==['api','messages',p[2]] and p[3]=='pin':
            r=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            if ch['is_archived']:return self.send(423,{'error':'channel archived'})
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
            t=now()
            c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(r['id'],u['id'],t))
            x=c.execute('SELECT * FROM pins WHERE message_id=?',(r['id'],)).fetchone()
            return self.send(200,{'pin':{'message_id':x['message_id'],'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']}})
        if len(p)==4 and p[:3]==['api','messages',p[2]] and p[3]=='reactions':
            if not isinstance(d,dict) or not isinstance(d.get('emoji'),str) or not d.get('emoji'):
                return self.send(400,{'error':'emoji required'})
            m=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not m:return self.send(404,{'error':'not found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_dm'] or ch['is_private']:
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            else:
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            emoji=d['emoji']
            exists=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji)).fetchone()
            if not exists:
                c.execute('INSERT INTO reactions VALUES(?,?,?,?)',(m['id'],u['id'],emoji,now()))
                append_event(c,m['channel_id'],'reaction.added',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            return self.send(200,{'reactions':reactions_of(c,m['id'])})
        if p==['api','workspaces','transfer_ownership'] or (len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='transfer_ownership'):
            slug=p[2] if len(p)>2 else ''
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not actor or actor['role']!='owner':return self.send(403,{'error':'forbidden'})
            target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],d.get('new_owner_id'))).fetchone()
            if not target or target['role']!='admin':return self.send(400,{'error':'target must be admin'})
            c.execute('UPDATE members SET role=\'admin\' WHERE workspace_id=? AND user_id=?',(w['id'],u['id']))
            c.execute('UPDATE members SET role=\'owner\' WHERE workspace_id=? AND user_id=?',(w['id'],d['new_owner_id']))
            c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(d['new_owner_id'],w['id']))
            return self.send(200,{'workspace':ws_obj(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            target=d.get('invited_user_id')
            if d.get('invited_username'):
                q=c.execute('SELECT id FROM users WHERE username=?',(d['invited_username'],)).fetchone()
                if not q:return self.send(404,{'error':'user not found'})
                target=q['id']
            mx=d.get('max_uses',1)
            if not isinstance(mx,int) or mx<1:return self.send(400,{'error':'invalid max_uses'})
            if target: mx=1
            exp=d.get('expires_in_seconds')
            expires=None if exp is None else datetime.fromtimestamp(time.time()+int(exp),timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
            code=secrets.token_urlsafe(18)
            c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],u['id'],target,expires,mx,0,0))
            return self.send(201,{'invitation':dict(c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone())})
        if len(p)==4 and p[:2]==['api','invitations'] and p[3]=='accept':
            inv=c.execute('SELECT * FROM invitations WHERE code=?',(p[2],)).fetchone()
            if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<=now()):return self.send(404,{'error':'not found'})
            if inv['invited_user_id'] and inv['invited_user_id']!=u['id']:return self.send(403,{'error':'wrong target'})
            c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'))
            c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(p[2],))
            return self.send(200,{'workspace':ws_obj(c.execute('SELECT * FROM workspaces WHERE id=?',(inv['workspace_id'],)).fetchone())})
        if p==['api','workspaces']:
            if not isinstance(d,dict) or not re.fullmatch(r'[a-z0-9-]{2,32}',str(d.get('slug',''))) or not d.get('name'):return self.send(400,{'error':'invalid workspace'})
            try:
                x=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(d['slug'],d['name'],u['id'])); wid=x.lastrowid
                c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'))
                x=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=x.lastrowid
                c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']))
            except sqlite3.IntegrityError:return self.send(409,{'error':'slug exists'})
            return self.send(201,{'workspace':ws_obj(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='channels':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m:return self.send(403,{'error':'forbidden'})
            private=bool(d.get('is_private')) if isinstance(d,dict) else False
            if m['role']=='guest' or (m['role']=='member' and private): return self.send(403,{'error':'forbidden'})
            name=d.get('name','') if isinstance(d,dict) else ''
            topic=d.get('topic','') if isinstance(d,dict) else ''
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.send(400,{'error':'invalid channel'})
            if len(topic)>250:return self.send(400,{'error':'topic too long'})
            try:
                x=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(private),topic)); cid=x.lastrowid
                c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']))
            except sqlite3.IntegrityError:return self.send(409,{'error':'channel exists'})
            return self.send(201,{'channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        if len(p)==4 and p[:3]==['api','channels',p[2]] and p[3]=='messages':
            r=c.execute('SELECT c.*,w.owner_id FROM channels c LEFT JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            body=str(d.get('body','')) if isinstance(d,dict) else ''
            if body.startswith('/') and not body.startswith('//'):
                bits=body[1:].split(None,1); cmd=bits[0] if bits else ''; text=bits[1].strip() if len(bits)>1 else ''
                member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
                if cmd=='me':
                    if not text:return self.send(400,{'error':'/me needs text'})
                    d['body']=body
                elif cmd=='shrug':
                    d['body']=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd=='topic':
                    if not member and r['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
                    if len(text)>250:return self.send(400,{'error':'topic too long'})
                    c.execute('UPDATE channels SET topic=? WHERE id=?',(text,r['id']))
                    append_event(c,r['id'],'channel.updated',{'topic':text})
                    return self.send(201,{'message':None,'channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(r['id'],)).fetchone())})
                elif cmd=='invite':
                    if not member and r['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
                    name=text[1:] if text.startswith('@') else text
                    target=c.execute('SELECT u.* FROM users u JOIN members m ON m.user_id=u.id WHERE u.username=? AND m.workspace_id=?',(name,r['workspace_id'])).fetchone()
                    if not target:return self.send(404,{'error':'user not found'})
                    c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(r['id'],target['id']))
                    return self.send(201,{'message':None,'invited_user':user_obj(target)})
                elif cmd in ('archive','unarchive'):
                    if r['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
                    flag=1 if cmd=='archive' else 0
                    if bool(r['is_archived']) != bool(flag):
                        c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,r['id']))
                        append_event(c,r['id'],'channel.archived' if flag else 'channel.unarchived',{'channel_id':r['id']})
                    return self.send(201,{'message':None,'channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(r['id'],)).fetchone())})
                else:
                    return self.send(400,{'error':'unknown command'})
            if r['is_archived']:return self.send(423,{'error':'channel archived'})
            if not isinstance(d,dict) or not str(d.get('body','')).strip():return self.send(400,{'error':'empty body'})
            member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
            if not member:return self.send(403,{'error':'forbidden'})
            fids=d.get('file_ids',[])
            if not isinstance(fids,list): return self.send(400,{'error':'invalid file_ids'})
            frows=[]
            for fid in fids:
                f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone(): return self.send(400,{'error':'invalid attachment'})
                frows.append(f)
            parent=d.get('parent_id')
            if parent is not None:
                pr=c.execute('SELECT channel_id FROM messages WHERE id=? AND deleted=0',(parent,)).fetchone()
                if not pr:return self.send(404,{'error':'parent not found'})
                if pr['channel_id']!=r['id']:return self.send(400,{'error':'parent channel mismatch'})
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(r['id'],u['id'],d['body'],d.get('parent_id'),now()))
            mids=resolve_mentions(c,r['id'],u['id'],d['body'])
            for mid in mids: c.execute('INSERT OR IGNORE INTO message_mentions(message_id,user_id) VALUES(?,?)',(cur.lastrowid,mid))
            x=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone()
            for f in frows: c.execute('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(x['id'],f['id']))
            eid=append_event(c,r['id'],'message.reply' if x['parent_id'] else 'message.created',{'message_id':x['id'],'body':x['body'],'author_id':x['author_id'],'parent_id':x['parent_id']})
            author=user_obj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())
            msg={'id':x['id'],'channel_id':x['channel_id'],'author_id':x['author_id'],'author':author,'body':x['body'],'parent_id':x['parent_id'],'reply_count':0,'created_at':x['created_at'],'edited_at':None,'files':message_files(c,x['id']),'reactions':reactions_of(c,x['id']),'mentions':mids}
            c.execute('UPDATE events SET payload=? WHERE channel_id=? AND event_id=?',(json.dumps({'message':msg}),r['id'],eid))
            return self.send(201,{'message':msg})
        if len(p)==4 and p[:2]==['api','channels'] and p[3]=='join':
            r=c.execute('SELECT c.*,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            existing=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(r['workspace_id'],u['id'])).fetchone()
            if existing and existing['role']=='guest': return self.send(403,{'error':'forbidden'})
            if r['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone():return self.send(403,{'error':'private'})
            if not existing:
                if r['join_mode']=='invite_only': return self.send(403,{'error':'invite required'})
                c.execute('INSERT INTO members VALUES(?,?,?)',(r['workspace_id'],u['id'],'member'))
            already=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(r['id'],u['id']))
            if not already:
                append_event(c,r['id'],'member.joined',{'user_id':u['id']})
            return self.send(200,{'channel':ch_obj(r)})
        if len(p)==4 and p[:2]==['api','channels'] and p[3] in ('leave','archive','unarchive'):
            r=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            if p[3]=='leave':
                existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id']))
                if existed:
                    append_event(c,r['id'],'member.left',{'user_id':u['id']})
                return self.send(200,{'channel':ch_obj(r)})
            if r['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
            flag=1 if p[3]=='archive' else 0
            if bool(r['is_archived']) != bool(flag):
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,r['id']))
                kind='channel.archived' if flag else 'channel.unarchived'
                append_event(c,r['id'],kind,{'channel_id':r['id']})
            return self.send(200,{'channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(r['id'],)).fetchone())})
        self.send(404,{'error':'not found'})
    def do_DELETE(self):
        c=db();p=self.route();u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        if len(p)==3 and p[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not m:return self.send(404,{'error':'not found'})
            if m['deleted']:return self.send(200,{'deleted':True})
            ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(m['channel_id'],)).fetchone()
            if m['author_id']!=u['id'] and ch['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m['id'],))
            c.execute('DELETE FROM reactions WHERE message_id=?',(m['id'],))
            append_event(c,m['channel_id'],'message.deleted',{'message_id':m['id']})
            return self.send(200,{'deleted':True})
        if len(p)==5 and p[:2]==['api','workspaces'] and p[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],p[4])).fetchone() if w else None
            if not w:return self.send(404,{'error':'not found'})
            if not g:return self.send(200,{'deleted':True})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not actor or (actor['role']!='owner' and g['creator_id']!=u['id']):return self.send(403,{'error':'forbidden'})
            c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); return self.send(200,{'deleted':True})
        if len(p)==5 and p[:3]==['api','messages',p[2]] and p[3]=='reactions':
            m=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not m:return self.send(404,{'error':'not found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
            emoji=unquote(p[4])
            row=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji)).fetchone()
            if row:
                c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji))
                append_event(c,m['channel_id'],'reaction.removed',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            return self.send(200,{'reactions':reactions_of(c,m['id'])})
        if len(p)==4 and p[:3]==['api','messages',p[2]] and p[3]=='pin':
            c.execute('DELETE FROM pins WHERE message_id=?',(p[2],))
            return self.send(200,{'unpinned':True})

        c=db();p=self.route();u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        if len(p)==5 and p[:2]==['api','workspaces'] and p[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            x=c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=? AND revoked=0',(p[4],w['id']))
            return self.send(200,{'deleted':True}) if x.rowcount else self.send(404,{'error':'not found'})
    def do_PATCH(self):
        c=db(); p=self.route(); d=self.body() or {}; u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        if len(p)==3 and p[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(p[2],)).fetchone()
            if not m:return self.send(404,{'error':'not found'})
            if m['deleted']:return self.send(409,{'error':'message deleted'})
            if m['author_id']!=u['id']:return self.send(403,{'error':'forbidden'})
            body=d.get('body') if isinstance(d,dict) else None
            if not isinstance(body,str) or not body.strip():return self.send(400,{'error':'empty body'})
            edited=now()
            c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,edited,m['id']))
            x=c.execute('SELECT * FROM messages WHERE id=?',(m['id'],)).fetchone()
            eid=append_event(c,m['channel_id'],'message.updated',{'message_id':m['id']})
            msg=msg_obj(c,x)
            c.execute('UPDATE events SET payload=? WHERE channel_id=? AND event_id=?',(json.dumps({'message':msg}),m['channel_id'],eid))
            return self.send(200,{'message':msg})
        if len(p)==5 and p[:2]==['api','workspaces'] and p[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],p[4])).fetchone() if w else None
            if not w:return self.send(404,{'error':'not found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not g:return self.send(404,{'error':'not found'})
            if not actor or (actor['role']!='owner' and g['creator_id']!=u['id']):return self.send(403,{'error':'forbidden'})
            if 'name' in d:
                if not isinstance(d['name'],str):return self.send(400,{'error':'invalid group'})
                c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
            if 'user_ids' in d:
                if not isinstance(d['user_ids'],list):return self.send(400,{'error':'invalid group'})
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                for uid in d['user_ids']:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone():c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid))
            return self.send(200,{'group':group_obj(c,c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone())})
        if len(p)==3 and p[:2]==['api','channels']:
            r=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(p[2],)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            topic=d.get('topic','')
            if r['is_archived']:return self.send(423,{'error':'channel archived'})
            if len(topic)>250:return self.send(400,{'error':'topic too long'})
            member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
            if not member and r['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,r['id']))
            append_event(c,r['id'],'channel.updated',{'topic':topic})
            return self.send(200,{'channel':ch_obj(c.execute('SELECT * FROM channels WHERE id=?',(r['id'],)).fetchone())})
        if len(p)==3 and p[:2]==['api','workspaces']:
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            if 'join_mode' in d and d['join_mode'] not in ('open','invite_only'):return self.send(400,{'error':'invalid join_mode'})
            vals=[]; args=[]
            for k in ('name','join_mode'):
                if k in d: vals.append(k+'=?'); args.append(d[k])
            if vals:c.execute('UPDATE workspaces SET '+','.join(vals)+' WHERE id=?',(*args,w['id']))
            return self.send(200,{'workspace':ws_obj(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
        if len(p)==5 and p[:2]==['api','workspaces'] and p[3]=='members':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[2],)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],p[4])).fetchone()
            role=d.get('role')
            if not target:return self.send(404,{'error':'not found'})
            if role not in ('owner','admin','member','guest'):return self.send(400,{'error':'invalid role'})
            if role=='owner':return self.send(400,{'error':'owner transfer required'})
            if not actor or actor['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            if target['user_id']==u['id'] or (actor['role']=='admin' and target['role'] in ('owner','admin')):return self.send(403,{'error':'forbidden'})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target['user_id']))
            return self.send(200,{'member':{'user_id':target['user_id'],'role':role}})
        if p==['api','users','me']:
            allowed={'display_name':(1,80),'timezone':(1,128),'avatar_url':(0,2048),'status_text':(0,100),'status_emoji':(0,64)}
            vals={}
            for k,v in d.items():
                if k not in allowed: continue
                if not isinstance(v,str): return self.send(400,{'error':'invalid profile'})
                if len(v)<allowed[k][0] or len(v)>allowed[k][1]: return self.send(400,{'error':'invalid profile'})
                if k=='timezone':
                    try: ZoneInfo(v)
                    except: return self.send(400,{'error':'invalid timezone'})
                vals[k]=v
            if vals:c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),u['id']))
            x=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.execute('INSERT INTO profile_events(user_id,payload,created_at) VALUES(?,?,?)',(u['id'],json.dumps(user_obj(x)),now()))
            return self.send(200,{'user':user_obj(x)})
        self.send(404,{'error':'not found'})
if __name__=='__main__':
    db().close()
    ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),Handler).serve_forever()

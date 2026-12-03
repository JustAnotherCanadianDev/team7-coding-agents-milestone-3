import json, os, re, sqlite3, hashlib, secrets, sys, time, base64, socket, datetime, mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
DB='/app/data/chat.db'
os.makedirs('/app/data',exist_ok=True)
def db():
    c=sqlite3.connect(DB,timeout=3,isolation_level=None); c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=10000'); return c
def init():
    c=db()
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,added_order INTEGER PRIMARY KEY AUTOINCREMENT,UNIQUE(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,created_at TEXT,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS message_mentions(message_id INTEGER,user_id INTEGER,PRIMARY KEY(message_id,user_id));
    CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT,payload TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS socket_presence(token TEXT PRIMARY KEY,user_id INTEGER,opened_at REAL);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, uploader_id INTEGER, filename TEXT, content_type TEXT, size INTEGER, created_at TEXT, path TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS dms(user_a INTEGER,user_b INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user_a,user_b));
    '''); c.commit(); c.close()
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def channelobj(r):
    d=dict(r)
    for k in ('is_private','is_dm','is_archived'):
        if k in d: d[k]=bool(d[k])
    return d
def cursor_decode(x):
    if x is None or x=='': return 0
    try:
        if not x.startswith('c:'): raise ValueError()
        return int(x[2:])
    except: raise ValueError()
def reaction_list(c,message_id):
    rows=c.execute('SELECT emoji,user_id FROM reactions WHERE message_id=? ORDER BY added_order',(message_id,)).fetchall()
    out=[]
    for row in rows:
        if not out or out[-1]['emoji']!=row['emoji']:
            out.append({'emoji':row['emoji'],'count':0,'user_ids':[]})
        out[-1]['count']+=1; out[-1]['user_ids'].append(row['user_id'])
    return out
def msgobj(c,r):
    d=dict(r); a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    d['author']=userobj(a) if a else None
    d['parent_id']=r['parent_id']; d['edited_at']=r['edited_at']; d['reply_count']=c.execute('SELECT count(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
    fs=c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()
    d['files']=[{k:x[k] for k in ('id','uploader_id','filename','content_type','size','created_at')} for x in fs]; d['reactions']=reaction_list(c,r['id']); d['mentions']=[x['user_id'] for x in c.execute('SELECT user_id FROM message_mentions WHERE message_id=? ORDER BY user_id',(r['id'],)).fetchall()]
    return d
def page_params(qs):
    try: lim=int(qs.get('limit',['50'])[0])
    except: raise ValueError()
    if lim<1 or lim>200: raise ValueError()
    cur=cursor_decode(qs.get('cursor',[None])[0])
    return lim,cur
def mentions_for(c,ch,author,body):
    w=ch['workspace_id']; out=[]
    if re.search(r'(?<![\w@])@channel(?![\w-])',body):
        out += [x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],author['id'])).fetchall()]
    if re.search(r'(?<![\w@])@here(?![\w-])',body):
        out += [x['user_id'] for x in c.execute('SELECT cm.user_id FROM channel_members cm JOIN socket_presence sp ON sp.user_id=cm.user_id WHERE cm.channel_id=? AND cm.user_id!=?',(ch['id'],author['id'])).fetchall()]
    for m in re.findall(r'(?<![\w@])@([A-Za-z0-9_-]+)(?![\w@.])',body):
        x=c.execute('SELECT u.id FROM users u JOIN members wm ON wm.user_id=u.id WHERE u.username=? AND wm.workspace_id=?',(m,w)).fetchone()
        if x and x['id']!=author['id']: out.append(x['id'])
        g=c.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=?',(w,m)).fetchone()
        if g:
            out += [x['user_id'] for x in c.execute('SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id!=?',(g['id'],ch['id'],author['id'])).fetchall()]
    return list(dict.fromkeys(out))
def readstate(c,ch,user):
    row=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(user['id'],ch['id'])).fetchone()
    last=row['last_read_event_id'] if row else 0
    head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(ch['id'],)).fetchone()['n']
    unread=c.execute("SELECT count(*) n FROM events e JOIN messages m ON m.id=json_extract(e.payload,'$.message.id') WHERE e.channel_id=? AND e.event_id>? AND m.author_id!=?",(ch['id'],last,user['id'])).fetchone()['n']
    mention=c.execute("SELECT count(*) n FROM events e JOIN message_mentions mm ON mm.message_id=json_extract(e.payload,'$.message.id') WHERE e.channel_id=? AND e.event_id>? AND mm.user_id=?",(ch['id'],last,user['id'])).fetchone()['n']
    return {'channel_id':ch['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':mention}
def send(h,status,obj):
    b=json.dumps(obj).encode(); h.send_response(status); h.send_header('Content-Type','application/json'); h.send_header('Content-Length',str(len(b))); h.end_headers(); h.wfile.write(b)
def append_event(channel_id,kind,payload):
    c=db()
    try:
        c.execute('BEGIN IMMEDIATE')
        x=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(channel_id,)).fetchone()['n']
        c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(channel_id,x,kind,json.dumps(payload),datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')))
        c.commit(); return x
    except:
        c.rollback(); raise
    finally: c.close()
def ws_frame(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: return bytes([0x81,n])+b
    if n<65536: return bytes([0x81,126])+n.to_bytes(2,'big')+b
    return bytes([0x81,127])+n.to_bytes(8,'big')+b
def ws_read(sock):
    h=sock.recv(2)
    if not h: return None
    op=h[0]&15; n=h[1]&127; masked=h[1]&128
    if n==126: n=int.from_bytes(sock.recv(2),'big')
    elif n==127: n=int.from_bytes(sock.recv(8),'big')
    mask=sock.recv(4) if masked else b''
    data=sock.recv(n) if n else b''
    if masked: data=bytes(data[i]^mask[i%4] for i in range(len(data)))
    if op==8: return None
    return json.loads(data.decode()) if op==1 else {}
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self,c):
        x=self.headers.get('Authorization','')
        if not x.startswith('Bearer '): return None
        r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(x[7:],)).fetchone()
        return r
    def do_GET(self):
        c=db(); p=urlparse(self.path).path; parts=p.strip('/').split('/')
        if p in ('/','/index.html'):
            data=open('/app/index.html','rb').read(); self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if p=='/static/app.js':
            data=open('/app/app.js','rb').read(); self.send_response(200); self.send_header('Content-Type','application/javascript'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if p=='/static/app.css':
            data=open('/app/app.css','rb').read(); self.send_response(200); self.send_header('Content-Type','text/css'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if p=='/api/ws':
            q=parse_qs(urlparse(self.path).query); tok=q.get('token',[''])[0]
            valid=c.execute('SELECT 1 FROM tokens WHERE token=?',(tok,)).fetchone()
            if not valid: self.send_error(401); return
            ws_user=c.execute('SELECT user_id FROM tokens WHERE token=?',(tok,)).fetchone()['user_id']; presence_key=tok+'-'+secrets.token_hex(8)
            c.execute('INSERT INTO socket_presence(token,user_id,opened_at) VALUES(?,?,?)',(presence_key,ws_user,time.time())); c.commit()
            key=self.headers.get('Sec-WebSocket-Key')
            if not key: self.send_error(400); return
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
            self.connection.settimeout(.15); subscriptions={}; global_last=c.execute('SELECT COALESCE(MAX(id),0) n FROM global_events').fetchone()['n']
            try:
                while True:
                    try:
                        incoming=ws_read(self.connection)
                        if incoming is None: break
                        typ=incoming.get('type'); cid=int(incoming.get('channel_id',0))
                        if typ=='subscribe':
                            head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']; subscriptions[cid]=head
                            self.connection.sendall(ws_frame({'type':'subscribed','channel_id':cid,'head_event_id':head}))
                        elif typ=='resume':
                            since=int(incoming.get('since_event_id',0)); rows=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                            for e in rows:
                                z=json.loads(e['payload']); z.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}); self.connection.sendall(ws_frame(z))
                            head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']; subscriptions[cid]=head
                            self.connection.sendall(ws_frame({'type':'resumed','channel_id':cid,'head_event_id':head}))
                    except socket.timeout: pass
                    grows=c.execute('SELECT * FROM global_events WHERE id>? ORDER BY id',(global_last,)).fetchall()
                    for ge in grows:
                        self.connection.sendall(ws_frame(json.loads(ge['payload']))); global_last=ge['id']
                    for cid,last in list(subscriptions.items()):
                        rows=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall()
                        for e in rows:
                            z=json.loads(e['payload']); z.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}); self.connection.sendall(ws_frame(z)); subscriptions[cid]=e['event_id']
            except (OSError,ValueError,sqlite3.Error): pass
            finally:
                try:
                    c.execute('DELETE FROM socket_presence WHERE token=?',(presence_key,)); c.commit()
                except Exception: pass
            return
        if p=='/api/health':
            send(self,200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))}); return
        u=self.auth(c)
        if len(parts)==3 and parts[:2]==['api','files']:
            if not u: send(self,401,{'error':'unauthorized'}); return
            try: f=c.execute('SELECT * FROM files WHERE id=?',(int(parts[2]),)).fetchone()
            except: f=None
            if not f: send(self,404,{'error':'not found'}); return
            send(self,200,{'file':{k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}}); return
        if len(parts)==4 and parts[:2]==['api','files'] and parts[3]=='download':
            if not u: send(self,401,{'error':'unauthorized'}); return
            try: f=c.execute('SELECT * FROM files WHERE id=?',(int(parts[2]),)).fetchone()
            except: f=None
            if not f: send(self,404,{'error':'not found'}); return
            try: data=open(f['path'],'rb').read()
            except: send(self,404,{'error':'not found'}); return
            self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if len(parts)==3 and parts[:2]==['api','users']:
            if not u: send(self,401,{'error':'unauthorized'}); return
            try: x=c.execute('SELECT * FROM users WHERE id=?',(int(parts[2]),)).fetchone()
            except: x=None
            if not x: send(self,404,{'error':'not found'}); return
            send(self,200,{'user':userobj(x)}); return
        if p=='/api/auth/me':
            if not u: send(self,401,{'error':'unauthorized'})
            else: send(self,200,{'user':userobj(u)})
            return
        if p=='/api/workspaces':
            if not u: send(self,401,{'error':'unauthorized'}); return
            rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall()
            send(self,200,{'workspaces':[dict(x) for x in rows]}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            send(self,200,{'read_state':readstate(c,ch,u)}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            try: lim,cur=page_params(parse_qs(urlparse(self.path).query))
            except: send(self,400,{'error':'invalid pagination'}); return
            if cur:
                rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND id<? ORDER BY id DESC LIMIT ?',(ch['id'],cur,lim+1)).fetchall()
            else:
                rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 ORDER BY id DESC LIMIT ?',(ch['id'],lim+1)).fetchall()
            nxt='c:'+str(rows[lim-1]['id']) if len(rows)>lim else None
            send(self,200,{'messages':[msgobj(c,x) for x in rows[:lim]],'next_cursor':nxt}); return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='replies':
            parent=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not parent: send(self,404,{'error':'not found'}); return
            try: lim,cur=page_params(parse_qs(urlparse(self.path).query))
            except: send(self,400,{'error':'invalid pagination'}); return
            rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ? OFFSET ?',(parent['id'],lim+1,cur)).fetchall()
            nxt='c:'+str(cur+lim) if len(rows)>lim else None
            send(self,200,{'replies':[msgobj(c,x) for x in rows[:lim]],'next_cursor':nxt}); return
        if p=='/api/search':
            if not u: send(self,401,{'error':'unauthorized'}); return
            try: lim,cur=page_params(parse_qs(urlparse(self.path).query))
            except: send(self,400,{'error':'invalid pagination'}); return
            qs=parse_qs(urlparse(self.path).query); term=qs.get('q',[''])[0]; wid=qs.get('workspace_id',[None])[0]
            rows=c.execute('SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? LEFT JOIN channel_members cm ON cm.channel_id=ch.id AND cm.user_id=? WHERE m.body LIKE ? AND m.deleted=0 AND (ch.is_private=0 OR cm.user_id IS NOT NULL) '+('AND ch.workspace_id=? ' if wid else '')+'ORDER BY m.id DESC LIMIT ? OFFSET ?',((u['id'],u['id'],'%'+term+'%',wid,lim+1,cur) if wid else (u['id'],u['id'],'%'+term+'%',lim+1,cur))).fetchall()
            nxt='c:'+str(cur+lim) if len(rows)>lim else None
            send(self,200,{'results':[msgobj(c,x) for x in rows[:lim]],'next_cursor':nxt}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='pins':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            try: lim,cur=page_params(parse_qs(urlparse(self.path).query))
            except: send(self,400,{'error':'invalid pagination'}); return
            rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT ? OFFSET ?',(ch['id'],lim+1,cur)).fetchall()
            nxt='c:'+str(cur+lim) if len(rows)>lim else None
            send(self,200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows[:lim]],'next_cursor':nxt}); return
        if len(parts)==4 and parts[:3]==['api','workspaces',parts[2]] and parts[3]=='members':
            if not u: send(self,401,{'error':'unauthorized'}); return
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='members':
            if not u: send(self,401,{'error':'unauthorized'}); return
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            ms=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall()
            send(self,200,{'members':[dict(x) for x in ms]}); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='invitations':
            if not u: send(self,401,{'error':'unauthorized'}); return
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'): send(self,403,{'error':'forbidden'}); return
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall()
            send(self,200,{'invitations':[dict(x) for x in rows]}); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            if not u: send(self,401,{'error':'unauthorized'}); return
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall()
            out=[{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]} for g in rows]
            send(self,200,{'groups':out}); return
        if len(parts)==3 and parts[:2]==['api','workspaces']:
            if not u: send(self,401,{'error':'unauthorized'}); return
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            include=parse_qs(urlparse(self.path).query).get('include_archived',['0'])[0] in ('1','true')
            chans=c.execute('SELECT c.* FROM channels c LEFT JOIN channel_members cm ON cm.channel_id=c.id AND cm.user_id=? WHERE c.workspace_id=? AND c.is_archived=0 AND (c.is_private=0 OR cm.user_id IS NOT NULL)'+(' UNION SELECT c.* FROM channels c LEFT JOIN channel_members cm ON cm.channel_id=c.id AND cm.user_id=? WHERE c.workspace_id=? AND c.is_archived=1 AND (c.is_private=0 OR cm.user_id IS NOT NULL)' if include else ''),(u['id'],w['id'],u['id'],w['id']) if include else (u['id'],w['id'])).fetchall()
            states=[readstate(c,x,u) for x in chans]
            send(self,200,{'workspace':dict(w),'channels':[channelobj(x) for x in chans],'read_state':states}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='members':
            if not u: send(self,401,{'error':'unauthorized'}); return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
            send(self,200,{'members':[userobj(x) for x in rows]}); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            if not u: send(self,401,{'error':'unauthorized'}); return
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall()
            out=[]
            for g in rows:
                ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]
                out.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids})
            send(self,200,{'groups':out}); return
        send(self,404,{'error':'not found'})
    def do_PATCH(self):
        c=db(); p=urlparse(self.path).path; parts=p.strip('/').split('/'); u=self.auth(c)
        if not u: send(self,401,{'error':'unauthorized'}); return
        if len(parts)==3 and parts[:2]==['api','channels']:
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if ch['is_archived']: send(self,423,{'error':'archived'}); return
            m=c.execute('SELECT * FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            owner=w['owner_id']==u['id']
            if not m and not owner: send(self,403,{'error':'forbidden'}); return
            d=self.body()
            if 'topic' not in d or not isinstance(d['topic'],str) or len(d['topic'])>250: send(self,400,{'error':'invalid topic'}); return
            c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],ch['id'])); c.commit()
            append_event(ch['id'],'channel.updated',{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
            send(self,200,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())}); return
        if p=='/api/users/me':
            d=self.body(); allowed={'display_name':(1,80),'status_text':(0,100),'status_emoji':(0,64),'avatar_url':(0,2048),'timezone':None}
            for k,v in d.items():
                if k not in allowed or not isinstance(v,str): send(self,400,{'error':'invalid'}); return
                if allowed[k] and not (allowed[k][0]<=len(v)<=allowed[k][1]): send(self,400,{'error':'invalid'}); return
                if k=='timezone':
                    try:
                        from zoneinfo import ZoneInfo; ZoneInfo(v)
                    except: send(self,400,{'error':'invalid timezone'}); return
            if d:
                q=','.join(k+'=?' for k in d); c.execute('UPDATE users SET '+q+' WHERE id=?',(*d.values(),u['id'])); c.commit()
                updated=userobj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())
                c.execute('INSERT INTO global_events(kind,payload,created_at) VALUES(?,?,?)',('user.updated',json.dumps({'type':'user.updated','user':updated}),datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z'))); c.commit()
            send(self,200,{'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())}); return
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone() if w else None
            if not w or not g: send(self,404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or (g['creator_id']!=u['id'] and w['owner_id']!=u['id']): send(self,403,{'error':'forbidden'}); return
            d=self.body()
            if 'name' in d:
                if not isinstance(d['name'],str): send(self,400,{'error':'invalid'}); return
                c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
            if 'user_ids' in d:
                if not isinstance(d['user_ids'],list): send(self,400,{'error':'invalid'}); return
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                for uid in d['user_ids']: c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid))
            c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone()
            ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]
            send(self,200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids}}); return
        if len(parts)==3 and parts[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not m: send(self,404,{'error':'not found'}); return
            if m['deleted']: send(self,409,{'error':'deleted'}); return
            if m['author_id']!=u['id']: send(self,403,{'error':'forbidden'}); return
            d=self.body(); body=d.get('body')
            if not isinstance(body,str) or not body.strip(): send(self,400,{'error':'empty body'}); return
            now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
            c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,now,m['id'])); c.commit()
            fresh=c.execute('SELECT * FROM messages WHERE id=?',(m['id'],)).fetchone()
            append_event(m['channel_id'],'message.updated',{'message':msgobj(c,fresh)})
            send(self,200,{'message':msgobj(c,fresh)}); return
        if len(parts)==3 and parts[0:2]==['api','workspaces']:
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'): send(self,403,{'error':'forbidden'}); return
            d=self.body()
            if 'join_mode' in d and d['join_mode'] not in ('open','invite_only'): send(self,400,{'error':'invalid join_mode'}); return
            vals=[]; q=[]
            if 'name' in d: q.append('name=?'); vals.append(d['name'])
            if 'join_mode' in d: q.append('join_mode=?'); vals.append(d['join_mode'])
            if q:
                vals.append(w['id']); c.execute('UPDATE workspaces SET '+','.join(q)+' WHERE id=?',vals); c.commit()
            send(self,200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())}); return
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='members':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            try: target_id=int(parts[4]); d=self.body()
            except: send(self,400,{'error':'invalid'}); return
            target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()
            actor=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            role=d.get('role')
            if not target: send(self,404,{'error':'not found'}); return
            if role not in ('owner','admin','member','guest'): send(self,400,{'error':'invalid role'}); return
            if role=='owner' or not actor or actor['role'] not in ('owner','admin') or target_id==u['id'] or (actor['role']=='admin' and target['role'] in ('owner','admin')): send(self,403 if role!='owner' else 400,{'error':'forbidden'}); return
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target_id)); c.commit()
            send(self,200,{'member':dict(c.execute('SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone())}); return
        send(self,404,{'error':'not found'})
    def do_DELETE(self):
        c=db(); parts=urlparse(self.path).path.strip('/').split('/'); u=self.auth(c)
        if not u: send(self,401,{'error':'unauthorized'}); return
        if len(parts)==3 and parts[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not m: send(self,404,{'error':'not found'}); return
            if m['deleted']: send(self,200,{'deleted':True}); return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone() if ch['workspace_id'] else None
            if m['author_id']!=u['id'] and (not w or w['owner_id']!=u['id']): send(self,403,{'error':'forbidden'}); return
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m['id'],))
            c.execute('DELETE FROM reactions WHERE message_id=?',(m['id'],)); c.execute('DELETE FROM pins WHERE message_id=?',(m['id'],)); c.commit()
            append_event(m['channel_id'],'message.deleted',{'message_id':m['id']})
            send(self,200,{'deleted':True}); return
        if len(parts)==5 and parts[:2]==['api','messages'] and parts[3]=='reactions':
            mid=parts[2]; emoji=unquote(parts[4])
            m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone()
            if not m: send(self,404,{'error':'not found'}); return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_archived']: send(self,423,{'error':'archived'}); return
            if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():
                send(self,403,{'error':'forbidden'}); return
            cur=c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji))
            if cur.rowcount:
                c.commit(); append_event(ch['id'],'reaction.removed',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            send(self,200,{'reactions':reaction_list(c,m['id'])}); return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin':
            c.execute('DELETE FROM pins WHERE message_id=?',(parts[2],)); c.commit(); send(self,200,{'unpinned':True}); return
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone() if w else None
            if not g: send(self,200,{'deleted':True}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or (g['creator_id']!=u['id'] and w['owner_id']!=u['id']): send(self,403,{'error':'forbidden'}); return
            c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],)); c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); c.commit()
            send(self,200,{'deleted':True}); return
        if len(parts)==5 and parts[0:2]==['api','workspaces'] and parts[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'): send(self,403,{'error':'forbidden'}); return
            x=c.execute('SELECT * FROM invitations WHERE code=? AND workspace_id=?',(parts[4],w['id'])).fetchone()
            if not x: send(self,404,{'error':'not found'}); return
            c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(parts[4],)); c.commit(); send(self,200,{'deleted':True}); return
        send(self,404,{'error':'not found'})
    def do_POST(self):
        c=db(); p=urlparse(self.path).path; parts=p.strip('/').split('/')
        if p=='/api/auth/register':
            try: d=self.body()
            except: send(self,400,{'error':'invalid'}); return
            un=d.get('username'); pw=d.get('password')
            if not isinstance(un,str) or not re.fullmatch(r'[A-Za-z0-9_]+',un or '') or not isinstance(pw,str) or len(pw)<8: send(self,400,{'error':'invalid'}); return
            try:
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),d.get('display_name') or un)); uid=cur.lastrowid
                tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); c.commit()
            except sqlite3.IntegrityError: send(self,409,{'error':'duplicate'}); return
            send(self,201,{'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()),'token':tok}); return
        if p=='/api/auth/login':
            d=self.body(); u=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),hashlib.sha256(str(d.get('password','')).encode()).hexdigest())).fetchone()
            if not u: send(self,401,{'error':'invalid credentials'}); return
            tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,u['id'])); c.commit(); send(self,200,{'user':userobj(u),'token':tok}); return
        u=self.auth(c)
        if not u: send(self,401,{'error':'unauthorized'}); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            d=self.body(); h=d.get('handle',''); ids=d.get('user_ids',[])
            if not isinstance(h,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(d.get('name'),str) or not isinstance(ids,list): send(self,400,{'error':'invalid'}); return
            try:
                gid=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,d['name'],u['id'])).lastrowid
                for uid in ids: c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
                c.commit()
            except sqlite3.IntegrityError: send(self,409,{'error':'duplicate'}); return
            send(self,201,{'group':{'id':gid,'handle':h,'name':d['name'],'member_user_ids':ids}}); return
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'): send(self,403,{'error':'forbidden'}); return
            d=self.body()
            try: maxu=int(d.get('max_uses',1))
            except: send(self,400,{'error':'invalid max_uses'}); return
            if maxu<1: send(self,400,{'error':'invalid max_uses'}); return
            target=d.get('invited_user_id')
            if d.get('invited_username'):
                x=c.execute('SELECT id FROM users WHERE username=?',(d['invited_username'],)).fetchone()
                if x: target=x['id']
            exp=None
            if d.get('expires_in_seconds') is not None:
                try: exp=time.time()+int(d['expires_in_seconds'])
                except: send(self,400,{'error':'invalid expiry'}); return
            code=secrets.token_urlsafe(12)
            c.execute('INSERT INTO invitations(code,workspace_id,creator_id,expires_at,max_uses,invited_user_id) VALUES(?,?,?,?,?,?)',(code,w['id'],u['id'],exp,1 if target else maxu,target)); c.commit()
            send(self,201,{'invitation':dict(c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone())}); return
        if len(parts)==4 and parts[:2]==['api','invitations'] and parts[3]=='accept':
            row=c.execute('SELECT * FROM invitations WHERE code=?',(parts[2],)).fetchone()
            if not row or row['revoked'] or row['uses']>=row['max_uses'] or (row['expires_at'] is not None and row['expires_at']<=time.time()): send(self,404,{'error':'not found'}); return
            if row['invited_user_id'] is not None and row['invited_user_id']!=u['id']: send(self,403,{'error':'wrong target'}); return
            c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(row['workspace_id'],u['id'],'member')); c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(parts[2],)); c.commit()
            send(self,200,{'workspace_id':row['workspace_id']}); return
        if p=='/api/dms':
            d=self.body(); other=d.get('user_id')
            try: other=int(other)
            except: send(self,400,{'error':'user_id required'}); return
            if not c.execute('SELECT 1 FROM users WHERE id=?',(other,)).fetchone() or other==u['id']: send(self,404,{'error':'not found'}); return
            a,b=sorted((u['id'],other)); row=c.execute('SELECT channel_id FROM dms WHERE user_a=? AND user_b=?',(a,b)).fetchone()
            if row: send(self,200,{'channel_id':row['channel_id']}); return
            cur=c.execute("INSERT INTO channels(workspace_id,name,is_private,is_dm) VALUES(NULL,?,?,1)",('',1)); cid=cur.lastrowid
            c.execute('INSERT INTO dms VALUES(?,?,?)',(a,b,cid)); c.execute('INSERT INTO channel_members VALUES(?,?),(?,?)',(cid,a,cid,b)); c.commit()
            send(self,200,{'channel_id':cid}); return
        if p=='/api/files':
            n=int(self.headers.get('Content-Length','0'))
            raw=self.rfile.read(n)
            if n>15*1024*1024: send(self,413,{'error':'too large'}); return
            ctype=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ctype: send(self,400,{'error':'missing file'}); return
            from email.parser import BytesParser
            from email.policy import default
            msg=BytesParser(policy=default).parsebytes(('Content-Type: '+ctype+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+raw)
            part=next((x for x in msg.walk() if x.get_param('name',header='content-disposition')=='file'),None)
            if part is None: send(self,400,{'error':'missing file'}); return
            data=part.get_payload(decode=True) or b''
            if len(data)>10485760: send(self,413,{'error':'too large'}); return
            fid=c.execute('SELECT COALESCE(MAX(id),0)+1 n FROM files').fetchone()['n']; path='/app/data/file_'+str(fid)
            open(path,'wb').write(data); now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
            fn=part.get_filename() or 'file'; ct=part.get_content_type() or 'application/octet-stream'
            c.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?)',(fid,u['id'],fn,ct,len(data),now,path)); c.commit()
            send(self,201,{'file':{'id':fid,'uploader_id':u['id'],'filename':fn,'content_type':ct,'size':len(data),'created_at':now}}); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            d=self.body(); h=d.get('handle','')
            if not isinstance(h,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(d.get('name'),str): send(self,400,{'error':'invalid'}); return
            try:
                gid=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,d['name'],u['id'])).lastrowid
                for uid in d.get('user_ids',[]): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
                c.commit()
            except sqlite3.IntegrityError: send(self,409,{'error':'duplicate'}); return
            send(self,201,{'group':{'id':gid,'handle':h,'name':d['name'],'member_user_ids':d.get('user_ids',[])}}); return
        if p=='/api/workspaces':
            d=self.body(); slug=d.get('slug','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not d.get('name'): send(self,400,{'error':'invalid'}); return
            try:
                cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,d['name'],u['id'])); wid=cur.lastrowid
                c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cc=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=cc.lastrowid
                c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit()
            except sqlite3.IntegrityError: send(self,409,{'error':'duplicate'}); return
            send(self,201,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())}); return
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='transfer_ownership':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w: send(self,404,{'error':'not found'}); return
            actor=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            d=self.body(); target_id=d.get('new_owner_id')
            if not actor or actor['role']!='owner': send(self,403,{'error':'forbidden'}); return
            target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()
            if not target or target['role']!='admin': send(self,400,{'error':'target must be admin'}); return
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target_id))
            c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target_id,w['id'])); c.commit()
            send(self,200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())}); return
        if len(parts)==4 and parts[0:2]==['api','workspaces'] and parts[3]=='channels':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone(); d=self.body()
            if not w: send(self,404,{'error':'not found'}); return
            mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not mem or mem['role']=='guest' or (d.get('is_private') and mem['role'] not in ('owner','admin')) or (not d.get('is_private') and mem['role'] not in ('owner','admin','member')):
                send(self,403,{'error':'forbidden'}); return
            name=d.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name) or len(d.get('topic',''))>250: send(self,400,{'error':'invalid'}); return
            try:
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,1 if d.get('is_private') else 0,d.get('topic',''))); cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit()
            except sqlite3.IntegrityError: send(self,409,{'error':'duplicate'}); return
            send(self,201,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            try: x=int(self.body().get('last_read_event_id',0))
            except: send(self,400,{'error':'invalid'}); return
            old=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
            curv=old['last_read_event_id'] if old else 0
            if x>curv: c.execute('INSERT INTO read_state(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(u['id'],ch['id'],x)); c.commit()
            send(self,200,{'read_state':readstate(c,ch,u)}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): send(self,403,{'error':'forbidden'}); return
            d=self.body(); body=d.get('body',''); parent_id=d.get('parent_id')
            if isinstance(body,str) and body.startswith('/') and not body.startswith('//'):
                bits=body.split(' ',1); cmd=bits[0]; text=bits[1].strip() if len(bits)>1 else ''
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone() if ch['workspace_id'] else None
                if cmd=='/me':
                    if not text: send(self,400,{'error':'/me needs text'}); return
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd=='/topic':
                    if len(text)>250: send(self,400,{'error':'topic too long'}); return
                    member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                    if not member and (not w or w['owner_id']!=u['id']): send(self,403,{'error':'forbidden'}); return
                    if ch['is_archived']: send(self,423,{'error':'archived'}); return
                    c.execute('UPDATE channels SET topic=? WHERE id=?',(text,ch['id'])); c.commit()
                    fresh=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
                    append_event(ch['id'],'channel.updated',{'channel':channelobj(fresh)})
                    send(self,201,{'message':None,'channel':channelobj(fresh)}); return
                elif cmd=='/invite':
                    if not w: send(self,400,{'error':'invalid'}); return
                    name=text[1:] if text.startswith('@') else text
                    target=c.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone()
                    if not target: send(self,404,{'error':'not found'}); return
                    wm=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target['id'])).fetchone()
                    if not wm: send(self,404,{'error':'not found'}); return
                    if ch['is_archived']: send(self,423,{'error':'archived'}); return
                    existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],target['id'])).fetchone()
                    c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],target['id'])); c.commit()
                    if not existed: append_event(ch['id'],'member.joined',{'user_id':target['id']})
                    send(self,201,{'message':None,'invited_user':userobj(target)}); return
                elif cmd in ('/archive','/unarchive'):
                    if not w or w['owner_id']!=u['id']: send(self,403,{'error':'forbidden'}); return
                    flag=1 if cmd=='/archive' else 0
                    c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id'])); c.commit()
                    fresh=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
                    append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':channelobj(fresh)})
                    send(self,201,{'message':None,'channel':channelobj(fresh)}); return
                else:
                    send(self,400,{'error':'unknown command'}); return
            if ch['is_archived']: send(self,423,{'error':'archived'}); return
            if not isinstance(body,str) or not body.strip(): send(self,400,{'error':'empty body'}); return
            parent_id=d.get('parent_id')
            if not isinstance(body,str) or not body.strip(): send(self,400,{'error':'empty body'}); return
            if parent_id is not None:
                par=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parent_id,)).fetchone()
                if not par: send(self,404,{'error':'parent not found'}); return
                if par['channel_id']!=ch['id']: send(self,400,{'error':'parent channel mismatch'}); return
            file_ids=d.get('file_ids',[])
            if not isinstance(file_ids,list): send(self,400,{'error':'invalid file_ids'}); return
            for fid in file_ids:
                f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone(): send(self,400,{'error':'invalid attachment'}); return
            now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],body,parent_id,now)); c.commit()
            for fid in file_ids: c.execute('INSERT INTO message_files VALUES(?,?)',(cur.lastrowid,fid))
            c.commit()
            r=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone()
            mids=mentions_for(c,ch,u,body)
            for mid in mids: c.execute('INSERT OR IGNORE INTO message_mentions(message_id,user_id) VALUES(?,?)',(r['id'],mid))
            c.commit()
            ev=append_event(ch['id'],'message.reply' if parent_id is not None else 'message.created',{'message':msgobj(c,r)})
            send(self,201,{'message':msgobj(c,r)}); return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='reactions':
            m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone()
            if not m: send(self,404,{'error':'not found'}); return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_archived']: send(self,423,{'error':'archived'}); return
            if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():
                send(self,403,{'error':'forbidden'}); return
            try: emoji=self.body().get('emoji')
            except: emoji=None
            if not isinstance(emoji,str) or not emoji: send(self,400,{'error':'invalid emoji'}); return
            cur=c.execute('INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)',(m['id'],u['id'],emoji))
            if cur.rowcount:
                c.commit(); append_event(ch['id'],'reaction.added',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            send(self,200,{'reactions':reaction_list(c,m['id'])}); return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin':
            m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone()
            if not m: send(self,404,{'error':'not found'}); return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_archived']: send(self,423,{'error':'archived'}); return
            now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
            c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(m['id'],u['id'],now)); c.commit()
            x=c.execute('SELECT * FROM pins WHERE message_id=?',(m['id'],)).fetchone()
            send(self,200,{'pin':dict(x)}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3] in ('leave','archive','unarchive'):
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if parts[3]=='leave':
                existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])); c.commit()
                if existed: append_event(ch['id'],'member.left',{'user_id':u['id']})
            else:
                if w['owner_id']!=u['id']: send(self,403,{'error':'forbidden'}); return
                flag=1 if parts[3]=='archive' else 0
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id'])); c.commit()
                append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
            send(self,200,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())}); return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='join':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch: send(self,404,{'error':'not found'}); return
            wm=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            mem=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(wm['id'],u['id'])).fetchone()
            if ch['is_private'] and not mem: send(self,403,{'error':'forbidden'}); return
            if mem and mem['role']=='guest': send(self,403,{'error':'forbidden'}); return
            if not mem and wm['join_mode']=='invite_only': send(self,403,{'error':'invitation required'}); return
            existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            if not mem: c.execute('INSERT INTO members VALUES(?,?,?)',(wm['id'],u['id'],'member'))
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],u['id'])); c.commit()
            if not existed: append_event(ch['id'],'member.joined',{'user_id':u['id']})
            send(self,200,{'channel':channelobj(ch)}); return
        send(self,404,{'error':'not found'})
init()
if __name__=='__main__':
    init(); ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()

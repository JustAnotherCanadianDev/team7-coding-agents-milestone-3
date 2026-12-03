import os, re, json, sqlite3, hashlib, secrets, sys, base64, select
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
def db():
    c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=30000'); return c
def init():
    c=db()
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS channel_seq(channel_id INTEGER PRIMARY KEY,event_id INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,created_at REAL,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS message_mentions(message_id INTEGER,user_id INTEGER,PRIMARY KEY(message_id,user_id));
    CREATE TABLE IF NOT EXISTS read_states(channel_id INTEGER,user_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(channel_id,user_id)); CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT); CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,created_at REAL,PRIMARY KEY(message_id,user_id,emoji)); CREATE TABLE IF NOT EXISTS dms(user1_id INTEGER,user2_id INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user1_id,user2_id)); CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT); CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE); CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,deleted INTEGER DEFAULT 0,UNIQUE(workspace_id,handle)); CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id)); CREATE TABLE IF NOT EXISTS online_users(user_id INTEGER PRIMARY KEY,last_seen REAL);''')
    try: c.execute('ALTER TABLE messages ADD COLUMN deleted INTEGER DEFAULT 0')
    except sqlite3.OperationalError: pass
    c.commit(); c.close()
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wsobj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def chobj(r): return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
def cursor_encode(pos,cutoff=None): return base64.urlsafe_b64encode(json.dumps({'p':int(pos),'c':cutoff}).encode()).decode().rstrip('=')
def cursor_decode(v):
    if not v: return (0,None)
    try:
        x=json.loads(base64.urlsafe_b64decode(v+'='*(-len(v)%4))); return (int(x['p']),x.get('c'))
    except Exception: raise ValueError()
def append_event(channel_id,kind,payload):
    c=db()
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute('INSERT OR IGNORE INTO channel_seq(channel_id,event_id) VALUES(?,0)',(channel_id,))
        c.execute('UPDATE channel_seq SET event_id=event_id+1 WHERE channel_id=?',(channel_id,))
        eid=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(channel_id,)).fetchone()[0]
        c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(channel_id,eid,kind,json.dumps(payload),__import__('time').time()))
        c.commit()
    finally: c.close()
    return eid
def wsframe(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+n.to_bytes(2,'big')
    else: h=bytes([0x81,127])+n.to_bytes(8,'big')
    return h+b
def wsread(sock):
    h=sock.recv(2)
    if len(h)<2:return None
    n=h[1]&127; masked=h[1]&128
    if n==126:n=int.from_bytes(sock.recv(2),'big')
    elif n==127:n=int.from_bytes(sock.recv(8),'big')
    key=sock.recv(4) if masked else b''
    d=b''
    while len(d)<n:
        x=sock.recv(n-len(d))
        if not x:return None
        d+=x
    if masked:d=bytes(x^key[i%4] for i,x in enumerate(d))
    if h[0]&15==8:return None
    try:return json.loads(d)
    except:return {}
def fileobj(r):
    return {k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}
def reactions_of(c,message_id):
    rows=c.execute('SELECT emoji,user_id FROM reactions WHERE message_id=? ORDER BY rowid',(message_id,)).fetchall()
    out=[]
    for x in rows:
        z=next((q for q in out if q['emoji']==x['emoji']),None)
        if not z: z={'emoji':x['emoji'],'count':0,'user_ids':[]}; out.append(z)
        z['count']+=1; z['user_ids'].append(x['user_id'])
    return out
def msgobj(c,r):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    replies=c.execute('SELECT count(*) n FROM messages WHERE parent_id=?',(r['id'],)).fetchone()['n']
    mentions=[x['user_id'] for x in c.execute('SELECT user_id FROM message_mentions WHERE message_id=? ORDER BY user_id',(r['id'],)).fetchall()]
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[fileobj(x) for x in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':reactions_of(c,r['id']),'mentions':mentions}
def groupobj(c,r):
    ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(r['id'],)).fetchall()]
    return {'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':ids}
def readstate(c,channel_id,user_id):
    row=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(channel_id,user_id)).fetchone()
    last=int(row['last_read_event_id']) if row else 0
    unread=c.execute("SELECT count(*) n FROM events e JOIN messages m ON m.id=json_extract(e.payload,'$.message_id') WHERE e.channel_id=? AND e.event_id>? AND m.author_id<>?",(channel_id,last,user_id)).fetchone()['n']
    mention=c.execute("SELECT count(*) n FROM events e JOIN message_mentions mm ON mm.message_id=json_extract(e.payload,'$.message_id') WHERE e.channel_id=? AND e.event_id>? AND mm.user_id=?",(channel_id,last,user_id)).fetchone()['n']
    return {'channel_id':channel_id,'last_read_event_id':last,'unread_count':unread,'mention_count':mention}
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self,*a): pass
    def sendj(self,code,obj):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self):
        t=self.headers.get('Authorization','')
        if not t.startswith('Bearer '): return None
        c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t[7:],)).fetchone(); c.close(); return r
    def need(self):
        u=self.auth()
        if not u: self.sendj(401,{'error':'unauthorized'})
        return u
    def do_GET(self):
        path=urlparse(self.path).path
        if path=='/':
            html=open('/app/index.html').read().encode()
            self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(html))); self.end_headers(); self.wfile.write(html); return
        if path=='/static/app.css':
            data=open('/app/app.css').read().encode()
            self.send_response(200); self.send_header('Content-Type','text/css'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if path=='/static/app.js':
            data=open('/app/app.js').read().encode()
            self.send_response(200); self.send_header('Content-Type','application/javascript'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        parsed=urlparse(self.path); p=parsed.path; seg=p.strip('/').split('/')
        if p.startswith('/api/files/') and p.endswith('/download'):
            u=self.need()
            if not u:return
            fid=p.split('/')[3]; c=db(); r=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            try:
                data=open(r['path'],'rb').read()
                self.send_response(200); self.send_header('Content-Type',r['content_type']); self.send_header('Content-Disposition','attachment; filename="'+r['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
            finally: c.close()
            return
        if len(seg)==3 and seg[:2]==['api','files']:
            u=self.need()
            if not u:return
            c=db(); r=c.execute('SELECT * FROM files WHERE id=?',(seg[2],)).fetchone(); c.close()
            if not r:return self.sendj(404,{})
            return self.sendj(200,{'file':fileobj(r)})
        if p=='/api/ws':
            token=parse_qs(parsed.query).get('token',[''])[0]
            c=db(); tr=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone(); ok=bool(tr); ws_uid=int(tr['user_id']) if tr else 0; c.close()
            if not ok:
                self.send_response(401); self.send_header('Content-Length','0'); self.end_headers(); return
            import base64,hashlib
            key=self.headers.get('Sec-WebSocket-Key','')
            if not key:
                self.send_response(400); self.send_header('Content-Length','0'); self.end_headers(); return
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols')
            self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
            self.connection.settimeout(None)
            c=db(); c.execute('INSERT INTO online_users(user_id,last_seen) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen',(ws_uid,__import__('time').time())); c.commit(); c.close()
            subscribed={}
            last_online_write=0.0
            gc=db(); global_seen=int(gc.execute('SELECT COALESCE(MAX(id),0) FROM global_events').fetchone()[0]); gc.close()
            try:
                while True:
                    try:
                        ready,_,_=select.select([self.connection],[],[],0.05)
                        incoming=wsread(self.connection) if ready else None
                    except (TimeoutError,OSError):
                        break
                    if incoming:
                        typ=incoming.get('type'); cid=incoming.get('channel_id')
                        if typ=='subscribe' and cid is not None:
                            cc=db(); head=cc.execute('SELECT COALESCE(event_id,0) FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); cc.close()
                            h=int(head[0]) if head else 0; subscribed[int(cid)]=h
                            self.connection.sendall(wsframe({'type':'subscribed','channel_id':int(cid),'head_event_id':h}))
                        elif typ=='resume' and cid is not None:
                            since=int(incoming.get('since_event_id',0)); cc=db()
                            rows=cc.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                            head=cc.execute('SELECT COALESCE(event_id,0) FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); cc.close()
                            for e in rows:
                                z=json.loads(e['payload']); z.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':int(cid)})
                                self.connection.sendall(wsframe(z))
                            hh=int(head[0]) if head else 0; subscribed[int(cid)]=hh
                            self.connection.sendall(wsframe({'type':'resumed','channel_id':int(cid),'head_event_id':hh}))
                    now_online=__import__('time').time()
                    if now_online-last_online_write >= 1.0:
                        c=db(); c.execute('UPDATE online_users SET last_seen=? WHERE user_id=?',(now_online,ws_uid)); c.commit(); c.close(); last_online_write=now_online
                    gc=db(); grows=gc.execute('SELECT id,payload FROM global_events WHERE id>? ORDER BY id',(global_seen,)).fetchall(); gc.close()
                    for ge in grows:
                        self.connection.sendall(wsframe(json.loads(ge['payload']))); global_seen=ge['id']
                    for cid,last in list(subscribed.items()):
                        cc=db(); rows=cc.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall(); cc.close()
                        for e in rows:
                            z=json.loads(e['payload']); z.update({'type':e['kind'],'event_id':e['event_id'],'channel_id':cid})
                            try:
                                self.connection.sendall(wsframe(z))
                                subscribed[cid]=e['event_id']
                            except (BrokenPipeError,ConnectionResetError,OSError):
                                raise
            except Exception as ex:
                c=db(); c.execute('DELETE FROM online_users WHERE user_id=?',(ws_uid,)); c.commit(); c.close()
                try: self.connection.close()
                except Exception: pass
            return
            return
        if p=='/api/health':
            port=int(self.server.server_port); return self.sendj(200,{'status':'ok','node_id':port-8000})
        if p=='/': return self.sendj(200,{'service':'huddle'})
        u=self.need()
        if not u:return
        c=db()
        if p=='/api/auth/me': self.sendj(200,{'user':userobj(u)}); c.close(); return
        if len(seg)==3 and seg[0:2]==['api','users']:
            try: target=c.execute('SELECT * FROM users WHERE id=?',(int(seg[2]),)).fetchone()
            except: target=None
            if not target: c.close(); return self.sendj(404,{})
            c.close(); return self.sendj(200,{'user':userobj(target)})
        if len(seg)==4 and seg[0:2]==['api','workspaces'] and seg[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            m=w and c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not m or m['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            import time
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall()
            self.sendj(200,{'invitations':[dict(x) for x in rows]}); c.close(); return
        if len(seg)==4 and seg[:3]==['api','channels',seg[2]] and seg[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            out=readstate(c,ch['id'],u['id']); c.close(); return self.sendj(200,{'read_state':out})
        if len(seg)==4 and seg[:3]==['api','channels',seg[2]] and seg[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():
                c.close(); return self.sendj(403,{})
            try: pos,cutoff=cursor_decode(parse_qs(urlparse(self.path).query).get('cursor',[''])[0]); lim=int(parse_qs(urlparse(self.path).query).get('limit',['50'])[0])
            except: c.close(); return self.sendj(400,{})
            if lim<1 or lim>200: c.close(); return self.sendj(400,{})
            if cutoff is None: cutoff=c.execute('SELECT COALESCE(MAX(id),0) x FROM messages WHERE channel_id=? AND parent_id IS NULL',(ch['id'],)).fetchone()['x']
            rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND id<=? ORDER BY id DESC LIMIT ? OFFSET ?',(ch['id'],cutoff,lim+1,pos)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msgobj(c,x) for x in rows]; nxt=cursor_encode(pos+lim,cutoff) if more else None
            c.close(); return self.sendj(200,{'messages':out,'next_cursor':nxt})
        if len(seg)==4 and seg[:3]==['api','messages',seg[2]] and seg[3]=='replies':
            try: pos,_=cursor_decode(parse_qs(urlparse(self.path).query).get('cursor',[''])[0]); lim=int(parse_qs(urlparse(self.path).query).get('limit',['50'])[0])
            except: return self.sendj(400,{})
            if lim<1 or lim>200: return self.sendj(400,{})
            rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ? OFFSET ?',(seg[2],lim+1,pos)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msgobj(c,x) for x in rows]; nxt=cursor_encode(pos+lim) if more else None
            c.close(); return self.sendj(200,{'replies':out,'next_cursor':nxt})
        if p=='/api/search':
            q=parse_qs(urlparse(self.path).query).get('q',[''])[0]; qs=parse_qs(urlparse(self.path).query)
            try: pos,_=cursor_decode(qs.get('cursor',[''])[0]); lim=int(qs.get('limit',['50'])[0])
            except: c.close(); return self.sendj(400,{})
            if lim<1 or lim>200: c.close(); return self.sendj(400,{})
            wid=qs.get('workspace_id',[None])[0]
            sql="SELECT DISTINCT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? LEFT JOIN channel_members cm ON cm.channel_id=ch.id AND cm.user_id=? WHERE m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR cm.user_id IS NOT NULL)"
            args=[u['id'],u['id'],'%'+q+'%']
            if wid: sql+=' AND ch.workspace_id=?'; args.append(wid)
            sql+=' ORDER BY m.id DESC LIMIT ? OFFSET ?'; args.extend([lim+1,pos])
            rows=c.execute(sql,args).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msgobj(c,x) for x in rows]; c.close(); return self.sendj(200,{'results':out,'next_cursor':cursor_encode(pos+lim) if more else None})
        if len(seg)==4 and seg[:3]==['api','channels',seg[2]] and seg[3]=='pins':
            qs=parse_qs(urlparse(self.path).query)
            try: pos,_=cursor_decode(qs.get('cursor',[''])[0]); lim=int(qs.get('limit',['50'])[0])
            except: c.close(); return self.sendj(400,{})
            if lim<1 or lim>200: c.close(); return self.sendj(400,{})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT ? OFFSET ?',(ch['id'],lim+1,pos)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows]; c.close(); return self.sendj(200,{'pins':out,'next_cursor':cursor_encode(pos+lim) if more else None})
        if p=='/api/workspaces':
            rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall()
            self.sendj(200,{'workspaces':[wsobj(x) for x in rows]}); c.close(); return
        if len(seg)==4 and seg[:3]==['api','workspaces',seg[2]] and seg[3]=='members':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w:return self.sendj(404,{}); 
            rows=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall()
            self.sendj(200,{'members':[dict(x) for x in rows]}); c.close(); return
        if len(seg)==3 and seg[:2]==['api','workspaces']:
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w:return self.sendj(404,{}); 
            me=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not me:return self.sendj(403,{}); 
            inc=parse_qs(urlparse(self.path).query).get('include_archived',['0'])[0] in ('1','true')
            chans=[]
            for x in c.execute('SELECT * FROM channels WHERE workspace_id=?'+('' if inc else ' AND is_archived=0'),(w['id'],)).fetchall():
                if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone(): chans.append(chobj(x))
            self.sendj(200,{'workspace':wsobj(w),'channels':chans,'read_state':readstate(c,chans[0]['id'],u['id']) if chans else {}}); c.close(); return
        if len(seg)==4 and seg[:2]==['api','channels'] and seg[3]=='members':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
            self.sendj(200,{'members':[userobj(x) for x in rows]}); c.close(); return
        if len(seg)==4 and seg[:3]==['api','workspaces',seg[2]] and seg[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            out=[groupobj(c,r) for r in c.execute('SELECT * FROM groups WHERE workspace_id=? AND deleted=0',(w['id'],)).fetchall()]
            c.close(); return self.sendj(200,{'groups':out})
        c.close(); self.sendj(404,{})
    def do_PATCH(self):
        p=urlparse(self.path).path; seg=p.strip('/').split('/')
        try: b=self.body()
        except: return self.sendj(400,{})
        u=self.need()
        if not u:return
        c=db()
        if p=='/api/users/me':
            allowed={'display_name':(1,80),'status_text':(0,100),'status_emoji':(0,64),'avatar_url':(0,2048),'timezone':None}
            vals={}
            for k,v in b.items():
                if k not in allowed or not isinstance(v,str): c.close(); return self.sendj(400,{})
                if allowed[k] is not None and not (allowed[k][0] <= len(v) <= allowed[k][1]): c.close(); return self.sendj(400,{})
                if k=='timezone':
                    try:
                        from zoneinfo import ZoneInfo
                        ZoneInfo(v)
                    except Exception: c.close(); return self.sendj(400,{})
                vals[k]=v
            if not vals: c.close(); return self.sendj(400,{})
            c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',list(vals.values())+[u['id']]); c.commit()
            r=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone()
            c.execute('INSERT INTO global_events(payload) VALUES(?)',(json.dumps({'type':'user.updated','user':userobj(r)}),)); c.commit(); c.close()
            return self.sendj(200,{'user':userobj(r)})
        if len(seg)==3 and seg[:2]==['api','messages']:
            r=c.execute('SELECT * FROM messages WHERE id=?',(seg[2],)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            if r['deleted']: c.close(); return self.sendj(409,{})
            if not isinstance(b.get('body'),str) or not b['body'].strip(): c.close(); return self.sendj(400,{})
            if r['author_id']!=u['id']: c.close(); return self.sendj(403,{})
            import datetime
            edited=datetime.datetime.utcnow().isoformat()+'Z'
            c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(b['body'],edited,r['id'])); c.commit()
            row=c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone(); out=msgobj(c,row); c.close()
            try: append_event(r['channel_id'],'message.updated',{'message':out})
            except Exception: pass
            return self.sendj(200,{'message':out})
        if len(seg)==3 and seg[0:2]==['api','channels']:
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            if not member and u['id']!=w['owner_id']: c.close(); return self.sendj(403,{})
            topic=b.get('topic')
            if ch['is_archived']: c.close(); return self.sendj(423,{})
            if not isinstance(topic,str) or len(topic)>250: c.close(); return self.sendj(400,{})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,ch['id'])); c.commit()
            r=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone(); c.close()
            return self.sendj(200,{'channel':chobj(r)})
        if len(seg)==3 and seg[0:2]==['api','workspaces']:
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            m=w and c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not m or m['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'): c.close(); return self.sendj(400,{})
            fields=[]; vals=[]
            if 'name' in b: fields.append('name=?'); vals.append(b['name'])
            if 'join_mode' in b: fields.append('join_mode=?'); vals.append(b['join_mode'])
            if not fields: c.close(); return self.sendj(400,{})
            vals.append(w['id']); c.execute('UPDATE workspaces SET '+','.join(fields)+' WHERE id=?',vals); c.commit()
            r=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone(); c.close(); return self.sendj(200,{'workspace':wsobj(r)})
        if len(seg)==5 and seg[0:2]==['api','workspaces'] and seg[3]=='members':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],seg[4])).fetchone()
            actor=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not target: c.close(); return self.sendj(404,{})
            role=b.get('role')
            if role not in ('owner','admin','member','guest'): c.close(); return self.sendj(400,{})
            if role=='owner': c.close(); return self.sendj(400,{})
            if not actor or actor['role'] not in ('owner','admin') or target['user_id']==u['id'] or target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):
                c.close(); return self.sendj(403,{})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target['user_id']))
            c.commit(); r=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target['user_id'])).fetchone()
            c.close(); return self.sendj(200,{'member':dict(r)})
        if len(seg)==5 and seg[:3]==['api','workspaces',seg[2]] and seg[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            r=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=? AND deleted=0',(w['id'],seg[4])).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() or (u['id']!=r['creator_id'] and u['id']!=w['owner_id']): c.close(); return self.sendj(403,{})
            c.execute('UPDATE groups SET name=? WHERE id=?',(b.get('name',r['name']),r['id']))
            if 'user_ids' in b:
                c.execute('DELETE FROM group_members WHERE group_id=?',(r['id'],))
                for uid in b['user_ids']:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone(): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(r['id'],uid))
            c.commit(); r=c.execute('SELECT * FROM groups WHERE id=?',(r['id'],)).fetchone(); out=groupobj(c,r); c.close(); return self.sendj(200,{'group':out})
        c.close(); return self.sendj(404,{})
    def do_DELETE(self):
        p=urlparse(self.path).path; seg=p.strip('/').split('/')
        u=self.need()
        if not u:return
        if len(seg)==5 and seg[:3]==['api','messages',seg[2]] and seg[3]=='reactions':
            mid=seg[2]; emoji=unquote(seg[4])
            c=db(); m=c.execute('SELECT m.*,ch.is_private,ch.id cid FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(mid,)).fetchone()
            if not m: c.close(); return self.sendj(404,{})
            if m['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['cid'],u['id'])).fetchone():
                c.close(); return self.sendj(403,{})
            cur=c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji)); c.commit()
            if cur.rowcount:
                append_event(m['channel_id'],'reaction.removed',{'message_id':int(mid),'emoji':emoji,'user_id':u['id']})
            out=reactions_of(c,mid); c.close(); return self.sendj(200,{'reactions':out})
        if len(seg)==3 and seg[:2]==['api','messages']:
            c=db(); r=c.execute('SELECT * FROM messages WHERE id=?',(seg[2],)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if r['deleted']:
                c.close(); return self.sendj(200,{'deleted':True})
            if r['author_id']!=u['id'] and w['owner_id']!=u['id']:
                c.close(); return self.sendj(403,{})
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],))
            c.execute('DELETE FROM reactions WHERE message_id=?',(r['id'],)); c.commit(); c.close()
            try: append_event(r['channel_id'],'message.deleted',{'message_id':int(r['id'])})
            except Exception: pass
            return self.sendj(200,{'deleted':True})
        if len(seg)==4 and seg[0:2]==['api','messages'] and seg[3]=='pin':
            c=db(); c.execute('DELETE FROM pins WHERE message_id=?',(seg[2],)); c.commit(); c.close(); return self.sendj(200,{'unpinned':True})
        if len(seg)==5 and seg[0:2]==['api','workspaces'] and seg[3]=='invitations':
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone(); m=w and c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not m or m['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(seg[4],w['id'])); c.commit(); c.close(); return self.sendj(200,{'deleted':True})
        if len(seg)==5 and seg[:3]==['api','workspaces',seg[2]] and seg[3]=='groups':
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            r=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=? AND deleted=0',(w['id'],seg[4])).fetchone()
            if not r: c.close(); return self.sendj(200,{'deleted':True})
            m=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or (u['id']!=r['creator_id'] and u['id']!=w['owner_id']): c.close(); return self.sendj(403,{})
            c.execute('UPDATE groups SET deleted=1 WHERE id=?',(r['id'],)); c.commit(); c.close()
            return self.sendj(200,{'deleted':True})
        self.sendj(404,{})
    def do_POST(self):
        p=urlparse(self.path).path; seg=p.strip('/').split('/')
        if p=='/api/files' and self.auth():
            u=self.auth()
            n=int(self.headers.get('Content-Length','0'))
            if n>12*1024*1024:
                self.rfile.read(n); return self.sendj(413,{})
            ct=self.headers.get('Content-Type','')
            m=re.search(r'boundary=([^;]+)',ct)
            if not m: return self.sendj(400,{})
            raw=self.rfile.read(n); boundary=m.group(1).strip().strip('"').encode()
            parts=raw.split(b'--'+boundary)
            data=None; filename=''; partct='application/octet-stream'
            for part in parts:
                if b'Content-Disposition:' not in part or b'name="file"' not in part: continue
                head,sep,body=part.partition(b'\r\n\r\n')
                if not sep: continue
                fm=re.search(br'filename="([^"]*)"',head)
                filename=(fm.group(1).decode('utf-8','replace') if fm else '')
                cm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
                partct=(cm.group(1).decode().strip() if cm else 'application/octet-stream')
                data=body[:-2] if body.endswith(b'\r\n') else body; break
            if data is None: return self.sendj(400,{})
            if len(data)>10*1024*1024: return self.sendj(413,{})
            import datetime
            created=datetime.datetime.utcnow().isoformat()+'Z'
            path=f'/app/data/file_{secrets.token_hex(16)}'
            with open(path,'wb') as f: f.write(data)
            c=db(); cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],filename,partct,len(data),created,path)); c.commit()
            r=c.execute('SELECT * FROM files WHERE id=?',(cur.lastrowid,)).fetchone(); c.close()
            return self.sendj(201,{'file':fileobj(r)})
        try: b=self.body()
        except: return self.sendj(400,{})
        if p=='/api/auth/register':
            un=b.get('username'); pw=b.get('password')
            if not isinstance(un,str) or not re.fullmatch(r'[A-Za-z0-9_]+',un or '') or not isinstance(pw,str) or len(pw)<8:return self.sendj(400,{'error':'invalid'})
            c=db()
            try:
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),b.get('display_name') or un)); uid=cur.lastrowid
                tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); c.commit(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); self.sendj(201,{'user':userobj(r),'token':tok})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'duplicate'})
            finally:c.close()
            return
        if p=='/api/auth/login':
            c=db(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),hashlib.sha256(str(b.get('password','')).encode()).hexdigest())).fetchone()
            if not r:c.close(); return self.sendj(401,{'error':'invalid'})
            tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,r['id'])); c.commit(); c.close(); return self.sendj(200,{'user':userobj(r),'token':tok})
        u=self.need()
        if not u:return
        c=db()
        if len(seg)==4 and seg[:3]==['api','messages',seg[2]] and seg[3]=='reactions':
            mid=seg[2]; emoji=b.get('emoji')
            if not isinstance(emoji,str) or not emoji: c.close(); return self.sendj(400,{})
            m=c.execute('SELECT m.*,ch.is_private,ch.id cid FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(mid,)).fetchone()
            if not m: c.close(); return self.sendj(404,{})
            if m['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['cid'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            cur=c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?,?)',(mid,u['id'],emoji,__import__('time').time())); c.commit()
            if cur.rowcount: append_event(m['channel_id'],'reaction.added',{'message_id':int(mid),'emoji':emoji,'user_id':u['id']})
            out=reactions_of(c,mid); c.close(); return self.sendj(200,{'reactions':out})
        if p=='/api/dms':
            other=b.get('user_id')
            try: other=int(other)
            except: c.close(); return self.sendj(400,{})
            if other==u['id'] or not c.execute('SELECT 1 FROM users WHERE id=?',(other,)).fetchone():
                c.close(); return self.sendj(404,{})
            a,bb=sorted((u['id'],other))
            row=c.execute('SELECT channel_id FROM dms WHERE user1_id=? AND user2_id=?',(a,bb)).fetchone()
            if row:
                c.close(); return self.sendj(200,{'channel_id':row['channel_id']})
            try:
                cur=c.execute('INSERT INTO channels(name,is_dm) VALUES(?,1)',(f'dm-{a}-{bb}',))
                cid=cur.lastrowid
                c.execute('INSERT INTO dms VALUES(?,?,?)',(a,bb,cid))
                c.execute('INSERT INTO channel_members VALUES(?,?),(?,?)',(cid,a,cid,bb))
                c.commit()
            except sqlite3.IntegrityError:
                c.rollback()
                row=c.execute('SELECT channel_id FROM dms WHERE user1_id=? AND user2_id=?',(a,bb)).fetchone()
                if row: c.close(); return self.sendj(200,{'channel_id':row['channel_id']})
                c.close(); return self.sendj(400,{})
            c.close(); return self.sendj(200,{'channel_id':cid})
        if len(seg)==4 and seg[0:2]==['api','invitations'] and seg[3]=='accept':
            import time
            c=db(); inv=c.execute('SELECT * FROM invitations WHERE code=?',(seg[2],)).fetchone()
            if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<=time.time()): c.close(); return self.sendj(404,{})
            if inv['invited_user_id'] and inv['invited_user_id']!=u['id']: c.close(); return self.sendj(403,{})
            if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(inv['workspace_id'],u['id'])).fetchone():
                c.close(); return self.sendj(404 if inv['invited_user_id'] else 200,{'accepted':True})
            c.execute('INSERT INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'))
            c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(seg[2],)); c.commit(); c.close(); return self.sendj(200,{'accepted':True})
        if len(seg)==4 and seg[0:2]==['api','workspaces'] and seg[3]=='invitations':
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone(); m=w and c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not m or m['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            try: maxuses=int(b.get('max_uses',1))
            except: c.close(); return self.sendj(400,{})
            if maxuses<1: c.close(); return self.sendj(400,{})
            target=b.get('invited_user_id')
            if not target and b.get('invited_username'):
                x=c.execute('SELECT id FROM users WHERE username=?',(b['invited_username'],)).fetchone(); target=x['id'] if x else None
            import time
            exp=None if b.get('expires_in_seconds') is None else time.time()+int(b['expires_in_seconds'])
            code=secrets.token_urlsafe(12)
            c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],u['id'],target,exp,maxuses,0,0)); c.commit()
            r=c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone(); c.close(); return self.sendj(201,{'invitation':dict(r)})
        if p=='/api/workspaces':
            slug=b.get('slug','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not b.get('name'): return self.sendj(400,{})
            try:
                cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,b['name'],u['id'])); wid=cur.lastrowid
                c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=cur.lastrowid; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); self.sendj(201,{'workspace':wsobj(w),'general_channel':chobj(ch)})
            except sqlite3.IntegrityError:self.sendj(409,{})
            c.close(); return
        if len(seg)==4 and seg[0:2]==['api','workspaces'] and seg[3]=='transfer_ownership':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            actor=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],b.get('new_owner_id'))).fetchone()
            if not actor or actor['role']!='owner': c.close(); return self.sendj(403,{})
            if not target or target['role']!='admin': c.close(); return self.sendj(400,{})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target['user_id']))
            c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target['user_id'],w['id']))
            c.commit(); r=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()
            c.close(); return self.sendj(200,{'workspace':wsobj(r)})
        if len(seg)==4 and seg[:3]==['api','workspaces',seg[2]] and seg[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            h=b.get('handle'); ids=b.get('user_ids',[])
            if not isinstance(h,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(b.get('name'),str) or not isinstance(ids,list): c.close(); return self.sendj(400,{})
            try:
                cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,b['name'],u['id']))
                for uid in ids:
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone(): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(cur.lastrowid,uid))
                c.commit(); r=c.execute('SELECT * FROM groups WHERE id=?',(cur.lastrowid,)).fetchone(); out=groupobj(c,r); c.close(); return self.sendj(201,{'group':out})
            except sqlite3.IntegrityError: c.rollback(); c.close(); return self.sendj(409,{})
        if len(seg)==4 and seg[:2]==['api','workspaces'] and seg[3]=='channels':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(seg[2],)).fetchone()
            m=w and c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:return self.sendj(404,{})
            if not m:return self.sendj(403,{})
            priv=1 if b.get('is_private') else 0
            if m['role']=='guest' or (priv and m['role'] not in ('owner','admin')):return self.sendj(403,{})
            name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.sendj(400,{})
            if len(str(b.get('topic','')))>250:return self.sendj(400,{})
            try:
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,priv,b.get('topic',''))); c.execute('INSERT INTO channel_members VALUES(?,?)',(cur.lastrowid,u['id'])); c.commit(); r=c.execute('SELECT * FROM channels WHERE id=?',(cur.lastrowid,)).fetchone(); self.sendj(201,{'channel':chobj(r)})
            except sqlite3.IntegrityError:self.sendj(409,{})
            c.close(); return
        if len(seg)==4 and seg[:2]==['api','channels'] and seg[3]=='join':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch:return self.sendj(404,{})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); m=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if ch['is_private'] and not m:return self.sendj(403,{})
            if m and m['role']=='guest':return self.sendj(403,{})
            if not m and w['join_mode']=='invite_only': c.close(); return self.sendj(403,{})
            if not m:c.execute('INSERT INTO members VALUES(?,?,?)',(w['id'],u['id'],'member'))
            if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.execute('INSERT INTO channel_members VALUES(?,?)',(ch['id'],u['id']))
            c.commit(); self.sendj(200,{'channel':chobj(ch)}); c.close(); return
        if len(seg)==4 and seg[:2]==['api','channels'] and seg[3] in ('leave','archive','unarchive'):
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if seg[3] in ('archive','unarchive'):
                if u['id']!=w['owner_id']: c.close(); return self.sendj(403,{})
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(1 if seg[3]=='archive' else 0,ch['id']))
            else:
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id']))
            c.commit()
            r=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
            c.close()
            return self.sendj(200,{'channel':chobj(r)})
        if len(seg)==4 and seg[:2]==['api','channels'] and seg[3] in ('leave','archive','unarchive'):
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if seg[3] in ('archive','unarchive'):
                if u['id']!=w['owner_id']: c.close(); return self.sendj(403,{})
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(1 if seg[3]=='archive' else 0,ch['id']))
            else: c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id']))
            c.commit(); r=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone(); c.close()
            return self.sendj(200,{'channel':chobj(r)})
        if len(seg)==5 and seg[:3]==['api','messages',seg[2]] and seg[3]=='reactions':
            mid=seg[2]; emoji=unquote(seg[4])
            m=c.execute('SELECT m.*,ch.is_private,ch.id cid FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(mid,)).fetchone()
            if not m: c.close(); return self.sendj(404,{})
            if m['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['cid'],u['id'])).fetchone(): c.close(); return self.sendj(403,{})
            cur=c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji))
            c.commit()
            if cur.rowcount: append_event(m['channel_id'],'reaction.removed',{'message_id':int(mid),'emoji':emoji,'user_id':u['id']})
            out=reactions_of(c,mid); c.close(); return self.sendj(200,{'reactions':out})
        if len(seg)==4 and seg[:2]==['api','messages'] and seg[3]=='pin':
            r=c.execute('SELECT * FROM messages WHERE id=?',(seg[2],)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            chpin=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
            if chpin['is_archived']: c.close(); return self.sendj(423,{})
            if chpin['is_private'] and c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['channel_id'],u['id'])).fetchone() is None: c.close(); return self.sendj(403,{})
            import datetime
            now=datetime.datetime.utcnow().isoformat()+'Z'; c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(r['id'],u['id'],now)); c.commit(); x=c.execute('SELECT * FROM pins WHERE message_id=?',(r['id'],)).fetchone(); c.close(); return self.sendj(200,{'pin':dict(x)})
        if len(seg)==4 and seg[:3]==['api','channels',seg[2]] and seg[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            try: value=int(b.get('last_read_event_id'))
            except: c.close(); return self.sendj(400,{})
            old=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            value=max(value,int(old['last_read_event_id']) if old else 0)
            c.execute('INSERT INTO read_states(channel_id,user_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(channel_id,user_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(ch['id'],u['id'],value)); c.commit()
            out=readstate(c,ch['id'],u['id']); c.close(); return self.sendj(200,{'read_state':out})
        if len(seg)==4 and seg[:2]==['api','channels'] and seg[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(seg[2],)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():
                c.close(); return self.sendj(403,{})
            body=b.get('body')
            if isinstance(body,str) and body.startswith('/') and not body.startswith('//'):
                bits=body.split(' ',1); cmd=bits[0]; text=bits[1].strip() if len(bits)>1 else ''
                if cmd=='/me':
                    if not text: c.close(); return self.sendj(400,{})
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd=='/topic':
                    if not text or len(text)>250: c.close(); return self.sendj(400,{})
                    member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                    w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                    if not member and u['id']!=w['owner_id']: c.close(); return self.sendj(403,{})
                    c.execute('UPDATE channels SET topic=? WHERE id=?',(text,ch['id'])); c.commit()
                    r=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone(); c.close()
                    append_event(ch['id'],'channel.updated',{'channel':chobj(r)})
                    return self.sendj(201,{'message':None,'channel':chobj(r)})
                elif cmd=='/invite':
                    name=text[1:] if text.startswith('@') else text
                    z=c.execute('SELECT u.* FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.username=?',(ch['workspace_id'],name)).fetchone()
                    if not z: c.close(); return self.sendj(404,{})
                    c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],z['id'])); c.commit(); c.close()
                    append_event(ch['id'],'member.joined',{'user_id':z['id']})
                    return self.sendj(201,{'message':None,'invited_user':userobj(z)})
                elif cmd in ('/archive','/unarchive'):
                    w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                    if u['id']!=w['owner_id']: c.close(); return self.sendj(403,{})
                    val=1 if cmd=='/archive' else 0
                    c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,ch['id'])); c.commit()
                    r=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone(); c.close()
                    append_event(ch['id'],'channel.archived' if val else 'channel.unarchived',{'channel':chobj(r)})
                    return self.sendj(201,{'message':None,'channel':chobj(r)})
                else:
                    c.close(); return self.sendj(400,{})
            elif not isinstance(body,str):
                c.close(); return self.sendj(400,{})
            if body.startswith('//'):
                pass
            else:
                b['body']=body
            if ch['is_archived']: c.close(); return self.sendj(423,{})
            if b.get('parent_id') and not c.execute('SELECT 1 FROM messages WHERE id=? AND channel_id=?',(b['parent_id'],ch['id'])).fetchone(): c.close(); return self.sendj(400,{})
            if not isinstance(b.get('body'),str) or not b.get('body').strip(): c.close(); return self.sendj(400,{})
            fids=b.get('file_ids',[])
            if not isinstance(fids,list): c.close(); return self.sendj(400,{})
            for fid in fids:
                fr=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                if not fr or fr['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():
                    c.close(); return self.sendj(400,{})
            import datetime
            now=datetime.datetime.utcnow().isoformat()+'Z'
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],b['body'],b.get('parent_id'),now))
            for fid in fids: c.execute('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(cur.lastrowid,fid))
            ids=set()
            if re.search(r'(?<![\w@])@channel\b',b['body']):
                ids.update(x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=?',(ch['id'],)).fetchall())
            for name in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_-]+)',b['body']):
                z=c.execute('SELECT u.id FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.username=?',(ch['workspace_id'],name)).fetchone()
                if z: ids.add(z['id'])
                g=c.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=? AND deleted=0',(ch['workspace_id'],name)).fetchone()
                if g:
                    ids.update(x['user_id'] for x in c.execute('SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=?',(g['id'],ch['id'])).fetchall())
            if re.search(r'(?<![A-Za-z0-9_])@channel\b',b['body']):
                ids.update(x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=?',(ch['id'],)).fetchall())
            if re.search(r'(?<![A-Za-z0-9_])@here\b',b['body']):
                import time
                ids.update(x['user_id'] for x in c.execute('SELECT cm.user_id FROM channel_members cm JOIN online_users o ON o.user_id=cm.user_id WHERE cm.channel_id=? AND o.last_seen>?',(ch['id'],time.time()-3)).fetchall())
            ids.discard(u['id'])
            for target in ids: c.execute('INSERT OR IGNORE INTO message_mentions VALUES(?,?)',(cur.lastrowid,target))
            c.commit(); eid=append_event(ch['id'],'message.reply' if b.get('parent_id') else 'message.created',{'message_id':cur.lastrowid,'body':b['body']})
            row=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone(); out=msgobj(c,row); c.close()
            return self.sendj(201,{'message':out})
        c.close(); self.sendj(404,{})

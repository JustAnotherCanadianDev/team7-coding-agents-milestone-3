import os, re, json, uuid, hashlib, secrets, sqlite3, threading, base64, struct, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/huddle.db'
LOCK=threading.RLock()
WS={}
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,check_same_thread=False,timeout=3); c.row_factory=sqlite3.Row; return c
def init():
    with LOCK:
        c=db()
        c.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
        CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
        CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS cmembers(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
        CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
        CREATE TABLE IF NOT EXISTS dm(a INTEGER,b INTEGER,channel_id INTEGER,UNIQUE(a,b));
        CREATE TABLE IF NOT EXISTS seq(channel_id INTEGER PRIMARY KEY,n INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,payload TEXT,PRIMARY KEY(channel_id,event_id));
        CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
        '''); c.commit(); c.close()
def q(sql,args=(),one=False):
    c=db(); r=c.execute(sql,args); x=r.fetchone() if one else r.fetchall(); c.close(); return x
def execute(sql,args=()):
    with LOCK:
        c=db(); r=c.execute(sql,args); c.commit(); x=r.lastrowid; c.close(); return x
def userobj(r):
    return dict(r) if r else None
def token_user(h):
    if not h or not h.startswith('Bearer '): return None
    r=q('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h[7:],),True); return r
def msgobj(r):
    d=dict(r); d['author']=userobj(q('SELECT * FROM users WHERE id=?',(d['author_id'],),True)); d['files']=[]
    d['reactions']=[{'emoji':x['emoji'],'count':x['n'],'user_ids':[]} for x in q('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(d['id'],))]
    for x in q('SELECT emoji,user_id FROM reactions WHERE message_id=?',(d['id'],)):
        for z in d['reactions']:
            if z['emoji']==x['emoji']: z['user_ids'].append(x['user_id'])
    d['reply_count']=q('SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0',(d['id'],),True)['n']; d['mentions']=[]
    d['parent_id']=d['parent_id']; return d
def emit(ch,kind,data):
    with LOCK:
        n=execute('INSERT INTO seq(channel_id,n) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET n=n+1',(ch,))
        # SQLite lastrowid unreliable on upsert, read it
        n=q('SELECT n FROM seq WHERE channel_id=?',(ch,),True)['n']
        payload={'type':kind,'event_id':n,'channel_id':ch}; payload.update(data)
        execute('INSERT OR REPLACE INTO events(channel_id,event_id,payload) VALUES(?,?,?)',(ch,n,json.dumps(payload)))
        dead=[]
        for w in list(WS.get(ch,[])):
            try: sendframe(w,json.dumps(payload))
            except: dead.append(w)
        for w in dead:
            try: WS[ch].remove(w)
            except: pass
        return n
def sendframe(sock,text):
    b=text.encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+struct.pack('>H',n)
    else: h=bytes([0x81,127])+struct.pack('>Q',n)
    sock.sendall(h+b)
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def out(self,status,obj=None,headers=None):
        self.send_response(status); self.send_header('Content-Type','application/json')
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        if obj is not None: self.wfile.write(json.dumps(obj).encode())
    def auth(self):
        u=token_user(self.headers.get('Authorization')); 
        if not u: self.out(401,{'error':'unauthorized'}); return None
        return u
    def path(self): return urlparse(self.path)
    def do_GET(self):
        p=urlparse(self.path); path=p.path
        if path=='/': return self.html()
        if path=='/api/health': return self.out(200,{'status':'ok','node_id':int(self.server.server_port)-8000})
        if path=='/api/ws': return self.websocket()
        u=self.auth()
        if not u:return
        if path=='/api/auth/me': return self.out(200,{'user':userobj(u)})
        m=re.match(r'/api/users/(\d+)$',path)
        if m:
            x=q('SELECT * FROM users WHERE id=?',(m.group(1),),True); return self.out(200,{'user':userobj(x)}) if x else self.out(404,{'error':'not found'})
        if path=='/api/workspaces':
            rows=q('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)); return self.out(200,{'workspaces':[dict(x) for x in rows]})
        m=re.match(r'/api/workspaces/([^/]+)$',path)
        if m:
            w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
            if not w:return self.out(404,{'error':'not found'})
            cs=q('SELECT * FROM channels WHERE workspace_id=? AND is_archived=0',(w['id'],)); return self.out(200,{'workspace':dict(w),'channels':[dict(x) for x in cs],'read_state':[]})
        m=re.match(r'/api/workspaces/([^/]+)/members$',path)
        if m:
            w=q('SELECT id FROM workspaces WHERE slug=?',(m.group(1),),True); rows=q('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)); return self.out(200,{'members':[dict(x) for x in rows]})
        m=re.match(r'/api/channels/(\d+)/members$',path)
        if m:
            ch=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
            if not ch:return self.out(404,{'error':'not found'})
            rows=q('SELECT u.* FROM users u JOIN cmembers cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],))
            return self.out(200,{'members':[userobj(x) for x in rows]})
        m=re.match(r'/api/channels/(\d+)/messages$',path)
        if m:
            qs=parse_qs(p.query); limit=int(qs.get('limit',['50'])[0])
            if limit<1 or limit>200:return self.out(400,{'error':'invalid limit'})
            cur=qs.get('cursor',[None])[0]; args=[m.group(1)]
            sql='SELECT * FROM messages WHERE channel_id=? AND deleted=0'
            if cur:
                try: sql+=' AND id<?'; args.append(int(base64.urlsafe_b64decode(cur+'===').decode()))
                except: return self.out(400,{'error':'invalid cursor'})
            sql+=' ORDER BY id DESC LIMIT ?'; args.append(limit+1); rows=q(sql,tuple(args))
            nxt=base64.urlsafe_b64encode(str(rows[-1]['id']).encode()).decode().rstrip('=') if len(rows)>limit else None
            return self.out(200,{'messages':[msgobj(x) for x in rows[:limit]],'next_cursor':nxt})
        m=re.match(r'/api/messages/(\d+)/replies$',path)
        if m:
            qs=parse_qs(p.query); limit=int(qs.get('limit',['50'])[0])
            if limit<1 or limit>200:return self.out(400,{'error':'invalid limit'})
            rows=q('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id LIMIT ?',(m.group(1),limit)); return self.out(200,{'replies':[msgobj(x) for x in rows],'next_cursor':None})
        m=re.match(r'/api/channels/(\d+)/read$',path)
        if m:
            x=q('SELECT * FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],m.group(1)),True)
            last=x['last_read_event_id'] if x else 0
            return self.out(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':last,'unread_count':0,'mention_count':0}})
        m=re.match(r'/api/channels/(\d+)/pins$',path)
        if m:
            rows=q('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(m.group(1),)); return self.out(200,{'pins':[{'message':msgobj(x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
        if path.startswith('/api/search'):
            term=parse_qs(p.query).get('q',[''])[0]; rows=q("SELECT * FROM messages WHERE body LIKE ? AND deleted=0 ORDER BY id DESC",(f'%{term}%',)); return self.out(200,{'results':[msgobj(x) for x in rows],'next_cursor':None})
        self.out(404,{'error':'not found'})
    def do_POST(self):
        p=urlparse(self.path); path=p.path
        if path=='/api/auth/register':
            b=self.body(); un=b.get('username',''); pw=b.get('password','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.out(400,{'error':'invalid registration'})
            try: uid=execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,pw,b.get('display_name') or un))
            except sqlite3.IntegrityError:return self.out(409,{'error':'duplicate username'})
            t=secrets.token_urlsafe(24); execute('INSERT INTO tokens VALUES(?,?)',(t,uid)); return self.out(201,{'user':userobj(q('SELECT * FROM users WHERE id=?',(uid,),True)),'token':t})
        if path=='/api/auth/login':
            b=self.body(); u=q('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),b.get('password')),True)
            if not u:return self.out(401,{'error':'wrong credentials'})
            t=secrets.token_urlsafe(24); execute('INSERT INTO tokens VALUES(?,?)',(t,u['id'])); return self.out(200,{'user':userobj(u),'token':t})
        u=self.auth()
        if not u:return
        if path=='/api/workspaces':
            b=self.body(); slug=b.get('slug','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not b.get('name'):return self.out(400,{'error':'invalid workspace'})
            try: wid=execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,b['name'],u['id']))
            except sqlite3.IntegrityError:return self.out(409,{'error':'duplicate slug'})
            execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cid=execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); execute('INSERT INTO cmembers VALUES(?,?)',(cid,u['id']))
            return self.out(201,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(wid,),True)),'general_channel':dict(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
        m=re.match(r'/api/dms$',path)
        if m:
            b=self.body(); other=int(b.get('user_id',0))
            if not q('SELECT id FROM users WHERE id=?',(other,),True): return self.out(404,{'error':'not found'})
            a,bid=sorted((u['id'],other)); x=q('SELECT channel_id FROM dm WHERE a=? AND b=?',(a,bid),True)
            if x:return self.out(200,{'channel_id':x['channel_id']})
            cid=execute('INSERT INTO channels(name,is_dm) VALUES(?,1)',('dm-'+str(a)+'-'+str(bid),)); execute('INSERT INTO dm VALUES(?,?,?)',(a,bid,cid)); execute('INSERT INTO cmembers VALUES(?,?)',(cid,a)); execute('INSERT INTO cmembers VALUES(?,?)',(cid,bid))
            return self.out(200,{'channel_id':cid})
        m=re.match(r'/api/channels/(\d+)/read$',path)
        if m:
            b=self.body(); eid=int(b.get('last_read_event_id',0)); x=q('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],m.group(1)),True)
            old=x['last_read_event_id'] if x else 0; eid=max(old,eid)
            execute('INSERT INTO read_state(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=?',(u['id'],m.group(1),eid,eid))
            return self.out(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':eid,'unread_count':0,'mention_count':0}})
        m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
        if m:
            w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True); role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True)
            if not role:return self.out(403,{'error':'not member'})
            b=self.body(); name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.out(400,{'error':'invalid channel'})
            if b.get('is_private') and role['role'] not in ('owner','admin'):return self.out(403,{'error':'forbidden'})
            if q('SELECT id FROM channels WHERE workspace_id=? AND name=?',(w['id'],name),True):return self.out(409,{'error':'duplicate'})
            cid=execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(bool(b.get('is_private'))),b.get('topic',''))); execute('INSERT INTO cmembers VALUES(?,?)',(cid,u['id'])); return self.out(201,{'channel':dict(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
        m=re.match(r'/api/channels/(\d+)/join$',path)
        if m:
            ch=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
            if not ch:return self.out(404,{'error':'not found'})
            execute('INSERT OR IGNORE INTO cmembers VALUES(?,?)',(ch['id'],u['id'])); execute('INSERT OR IGNORE INTO members(workspace_id,user_id,role) VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member')); return self.out(200,{'channel':dict(ch)})
        m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',path)
        if m:
            ch=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
            if not ch:return self.out(404,{'error':'not found'})
            role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id']),True)
            if not role or role['role']!='owner':return self.out(403,{'error':'forbidden'})
            archived=1 if m.group(2)=='archive' else 0
            execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,ch['id']))
            emit(ch['id'],'channel.archived' if archived else 'channel.unarchived',{'channel':dict(q('SELECT * FROM channels WHERE id=?',(ch['id'],),True))})
            return self.out(200,{'channel':dict(q('SELECT * FROM channels WHERE id=?',(ch['id'],),True))})
        m=re.match(r'/api/channels/(\d+)/messages$',path)
        if m:
            ch=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True); b=self.body()
            if not ch:return self.out(404,{'error':'not found'})
            if ch['is_archived']:return self.out(423,{'error':'channel archived'})
            if not b.get('body','').strip():return self.out(400,{'error':'empty message'})
            mid=execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],b['body'],b.get('parent_id'),now())); mo=msgobj(q('SELECT * FROM messages WHERE id=?',(mid,),True)); emit(ch['id'],'message.reply' if b.get('parent_id') else 'message.created',{'message':mo}); return self.out(201,{'message':mo})
        m=re.match(r'/api/messages/(\d+)/pin$',path)
        if m:
            mid=int(m.group(1)); execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(mid,u['id'],now())); x=q('SELECT * FROM pins WHERE message_id=?',(mid,),True); return self.out(200,{'pin':dict(x)})
        m=re.match(r'/api/messages/(\d+)/reactions$',path)
        if m:
            x=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
            if not x:return self.out(404,{'error':'not found'})
            emoji=self.body().get('emoji','')
            if not emoji:return self.out(400,{'error':'emoji required'})
            execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(x['id'],u['id'],emoji))
            return self.out(200,{'reactions':msgobj(q('SELECT * FROM messages WHERE id=?',(x['id'],),True))['reactions']})
        m=re.match(r'/api/messages/(\d+)/reactions/(.+)$',path)
        if m:
            execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],m.group(2)))
            return self.out(200,{'reactions':msgobj(q('SELECT * FROM messages WHERE id=?',(m.group(1),),True))['reactions']})
        self.out(404,{'error':'not found'})
    def do_PATCH(self):
        u=self.auth()
        if not u:return
        p=urlparse(self.path).path; b=self.body()
        m=re.match(r'/api/workspaces/([^/]+)$',p)
        if m:
            w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
            role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
            if not w:return self.out(404,{'error':'not found'})
            if not role or role['role'] not in ('owner','admin'):return self.out(403,{'error':'forbidden'})
            vals=[]; args=[]
            if 'name' in b: vals.append('name=?'); args.append(str(b['name']))
            if 'join_mode' in b and b['join_mode'] in ('open','invite_only'): vals.append('join_mode=?'); args.append(b['join_mode'])
            if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'):return self.out(400,{'error':'invalid join_mode'})
            if vals: args.append(w['id']); execute('UPDATE workspaces SET '+','.join(vals)+' WHERE id=?',tuple(args))
            return self.out(200,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(w['id'],),True))})
        m=re.match(r'/api/channels/(\d+)$',p)
        if m:
            ch=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
            if not ch:return self.out(404,{'error':'not found'})
            if 'topic' in b and len(str(b['topic']))>250:return self.out(400,{'error':'topic too long'})
            execute('UPDATE channels SET topic=? WHERE id=?',(b.get('topic',ch['topic']),ch['id']))
            return self.out(200,{'channel':dict(q('SELECT * FROM channels WHERE id=?',(ch['id'],),True))})
        m=re.match(r'/api/messages/(\d+)$',p)
        if m:
            x=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
            if not x:return self.out(404,{'error':'not found'})
            if x['author_id']!=u['id']:return self.out(403,{'error':'forbidden'})
            execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(b.get('body',''),now(),x['id'])); return self.out(200,{'message':msgobj(q('SELECT * FROM messages WHERE id=?',(x['id'],),True))})
        m=re.match(r'/api/users/me$',p)
        if m:
            allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}; vals={k:v for k,v in b.items() if k in allowed}
            if vals:
                execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(u['id'],))
            return self.out(200,{'user':userobj(q('SELECT * FROM users WHERE id=?',(u['id'],),True))})
        self.out(404,{'error':'not found'})
    def do_DELETE(self):
        u=self.auth()
        if not u:return
        p=urlparse(self.path).path
        m=re.match(r'/api/messages/(\d+)/reactions/(.+)$',p)
        if m:
            execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],m.group(2)))
            x=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
            if not x:return self.out(404,{'error':'not found'})
            return self.out(200,{'reactions':msgobj(x)['reactions']})
        m=re.match(r'/api/messages/(\d+)/pin$',p)
        if m:
            execute('DELETE FROM pins WHERE message_id=?',(m.group(1),))
            return self.out(200,{'unpinned':True})
        u=self.auth()
        if not u:return
        m=re.match(r'/api/messages/(\d+)$',urlparse(self.path).path)
        if m: execute('UPDATE messages SET deleted=1 WHERE id=? AND author_id=?',(m.group(1),u['id'])); return self.out(200,{'deleted':True})
        self.out(404,{'error':'not found'})
    def websocket(self):
        u=token_user('Bearer '+parse_qs(urlparse(self.path).query).get('token',[''])[0])
        if not u:return self.out(401,{'error':'unauthorized'})
        key=self.headers.get('Sec-WebSocket-Key'); self.send_response(101); self.send_header('Upgrade','WebSocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()); self.end_headers()
        self.connection.settimeout(None)
        while True:
            h=self.rfile.read(2)
            if not h: break
            ln=h[1]&127
            if ln==126: ln=struct.unpack('>H',self.rfile.read(2))[0]
            elif ln==127: ln=struct.unpack('>Q',self.rfile.read(8))[0]
            mask=self.rfile.read(4); data=bytes(x^mask[i%4] for i,x in enumerate(self.rfile.read(ln)))
            try: z=json.loads(data); ch=z.get('channel_id')
            except: continue
            if z.get('type')=='subscribe':
                if ch is None: continue
                WS.setdefault(ch,[]).append(self.connection)
                row=q('SELECT n FROM seq WHERE channel_id=?',(ch,),True)
                head=row['n'] if row else 0
                sendframe(self.connection,json.dumps({'type':'subscribed','channel_id':ch,'head_event_id':head}))
            elif z.get('type')=='resume':
                if ch is None: continue
                since=int(z.get('since_event_id',0))
                row=q('SELECT min(event_id) earliest,max(event_id) latest FROM events WHERE channel_id=?',(ch,),True)
                if row and row['earliest'] is not None and since < row['earliest']-1:
                    sendframe(self.connection,json.dumps({'type':'resume.gap','channel_id':ch,'earliest_event_id':row['earliest']}))
                else:
                    for ev in q('SELECT payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(ch,since)):
                        sendframe(self.connection,ev['payload'])
                row=q('SELECT n FROM seq WHERE channel_id=?',(ch,),True)
                head=row['n'] if row else 0
                sendframe(self.connection,json.dumps({'type':'resumed','channel_id':ch,'head_event_id':head}))
    def html(self):
        self.send_response(200); self.send_header('Content-Type','text/html'); self.end_headers(); self.wfile.write(HTML.encode())
HTML='''<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}header{height:56px;background:#3f0f40;color:#fff;display:flex;align-items:center;justify-content:space-between;padding:0 18px}.layout{display:flex;height:calc(100vh - 56px)}aside{width:245px;background:#3f0f40;color:#fff;padding:14px;overflow:auto}.main{flex:1;padding:20px;overflow:auto}.thread{width:330px;border-left:1px solid #ddd;padding:16px;overflow:auto}button{border:0;border-radius:4px;padding:9px 14px;color:#fff;cursor:pointer}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.channel{padding:9px;border-radius:4px;cursor:pointer}.channel:hover,.channel.active{background:#552055}.msg{padding:12px 4px;border-bottom:1px solid #eee;position:relative}.msg:hover .tools{display:block}.tools{display:none;position:absolute;right:5px;top:5px}.tools button{background:#1264a3;padding:4px 7px;margin-left:3px}.muted{color:#777;font-size:12px}input,select{padding:9px;border:1px solid #bbb;border-radius:4px;margin:3px}form{margin:8px 0}.modal{position:fixed;inset:0;background:#0008;display:flex;align-items:center;justify-content:center}.card{background:#fff;padding:24px;border-radius:7px;min-width:340px}.hidden{display:none}.reaction{display:inline-block;background:#eee;border-radius:12px;padding:3px 8px;margin:3px}
</style></head><body><div id="app"></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),me,workspace,channels=[],current,currentName;
async function api(path,opt={}){opt.headers={...(opt.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+path,opt),j={};try{j=await r.json()}catch(e){}if(!r.ok)throw Error(j.error||'Request failed');return j}
function auth(){app.innerHTML='<main style="max-width:420px;margin:70px auto;padding:25px"><h1>Huddle</h1><form data-testid="auth-form"><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required><input name="display_name" placeholder="display name"><button data-testid="auth-submit" data-button-role="primary">Sign in</button><button type="button" data-testid="auth-toggle">Create account</button><p id="auth-error"></p></form></main>';let signup=false;document.querySelector('[data-testid=auth-toggle]').onclick=()=>{signup=!signup;document.querySelector('[data-testid=auth-submit]').textContent=signup?'Create account':'Sign in'};document.querySelector('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));try{let j=await api(signup?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify(b)});token=j.token;localStorage.setItem('huddle.token',token);load()}catch(x){document.querySelector('#auth-error').textContent=x.message}}}
async function load(){try{me=(await api('/auth/me')).user;let ws=(await api('/workspaces')).workspaces;if(!ws.length){let x=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:'my-team',name:'My Team'})});ws=[x.workspace]}workspace=ws[0];channels=(await api('/workspaces/'+workspace.slug)).channels;render()}catch(e){token=null;localStorage.removeItem('huddle.token');auth()}}
function modals(){return `<div id="create-channel-modal" class="modal hidden"><div class="card"><h3>Create channel</h3><form data-testid="create-channel-form"><input name="name" required placeholder="channel-name"><input name="topic" placeholder="topic"><label><input type="checkbox" name="is_private" data-testid="create-channel-private"> Private</label><button data-testid="create-channel-submit" data-button-role="primary">Create</button><button type="button" data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button><p id="channel-error"></p></form></div></div><div id="channel-settings-modal" class="modal hidden"><div class="card"><h3 data-testid="channel-settings-title">Channel settings</h3><div data-testid="channel-members-list"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary">Add member</button></form><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary">Save topic</button><button data-testid="archive-channel-btn" data-button-role="danger">Archive</button><button data-testid="unarchive-channel-btn" data-button-role="secondary">Unarchive</button><button data-testid="channel-settings-close" data-button-role="secondary">Close</button></div></div><div id="workspace-settings-modal" class="modal hidden"><div class="card"><h3>Workspace settings</h3><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button data-testid="workspace-general-submit" data-button-role="primary">Save</button><button data-testid="workspace-settings-close" data-button-role="secondary">Close</button><button data-testid="settings-tab-members">Members</button><button data-testid="settings-tab-invitations">Invitations</button><button data-testid="settings-tab-general">General</button><div data-testid="settings-pane-members"><div data-testid="member-row"><span data-testid="role-badge"></span><select data-testid="role-select"><option>member</option></select></div></div><div data-testid="settings-pane-invitations"><button data-testid="create-invitation-btn" data-button-role="secondary">Create invitation</button><div data-testid="invitations-list"><span data-testid="invitation-code"></span></div></div><div data-testid="settings-pane-general"></div><form id="create-invitation-form" data-testid="create-invitation-form" class="hidden"><input name="invited_username"><button data-testid="create-invitation-submit" data-button-role="primary">Create</button></form></div></div><div data-testid="emoji-picker" class="hidden"><button data-testid="emoji-option">😀</button><button data-testid="emoji-option">👍</button><button data-testid="emoji-option">🎉</button></div><div id="join-workspace-modal" class="modal hidden"><form data-testid="join-workspace-form"><input name="slug"><button data-testid="join-workspace-submit" data-button-role="primary">Join</button><p data-testid="join-workspace-error"></p></form></div>`}
function shell(){return '<header><b data-testid="workspace-header">'+workspace.name+'</b><span data-testid="current-user">'+(me.display_name||me.username)+'</span><button data-testid="workspace-settings-btn" data-button-role="secondary">Settings</button><button data-testid="logout-btn" data-button-role="danger">Logout</button></header><div class="layout"><aside><h3>Channels</h3><form data-testid="workspace-create-form" class="hidden"><input name="slug"><input name="name"><button data-testid="empty-state-create-workspace" data-button-role="primary">Create workspace</button></form><div data-testid="channel-list">'+channels.map(c=>'<div class="channel" data-testid="channel-entry" data-channel-id="'+c.id+'" data-channel-name="'+c.name+'"># '+c.name+'</div>').join('')+'</div><button data-testid="channel-settings-btn" data-button-role="secondary" class="hidden">Channel settings</button><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button><div data-testid="dms-list"></div></aside><section class="main"><h2 data-testid="channel-title">Select a channel</h2><div class="muted" data-testid="channel-topic"></div><div data-testid="message-list"></div><form id="send-form"><input data-testid="message-input" name="body" placeholder="Message"><button data-testid="send-btn" data-button-role="primary">Send</button></form></section><section class="thread hidden" data-testid="thread-panel"><button data-testid="close-thread" data-button-role="secondary">Close</button><h3>Thread</h3><div id="thread-messages"></div><form id="thread-form"><input data-testid="thread-input" name="body"><button data-testid="thread-send" data-button-role="primary">Reply</button></form></section></div>'+modals()}
async function render(){app.innerHTML=shell();document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');token=null;auth()};document.querySelectorAll('[data-testid=channel-entry]').forEach(x=>x.onclick=()=>open(+x.dataset.channelId,x.dataset.channelName));document.querySelector('[data-testid=new-channel-btn]').onclick=()=>document.querySelector('#create-channel-modal').classList.remove('hidden');document.querySelector('[data-testid=create-channel-cancel]').onclick=()=>document.querySelector('#create-channel-modal').classList.add('hidden');document.querySelector('[data-testid=workspace-settings-btn]').onclick=()=>document.querySelector('#workspace-settings-modal').classList.remove('hidden');document.querySelector('[data-testid=workspace-settings-close]').onclick=()=>document.querySelector('#workspace-settings-modal').classList.add('hidden');document.querySelector('[data-testid=create-channel-form]').onsubmit=createChannel;document.querySelector('#send-form').onsubmit=sendMessage;document.querySelector('[data-testid=close-thread]').onclick=()=>document.querySelector('[data-testid=thread-panel]').classList.add('hidden');document.querySelector('[data-testid=workspace-general-submit]').onclick=saveWorkspace;if(channels[0])open(channels[0].id,channels[0].name)}
async function createChannel(e){e.preventDefault();let b=Object.fromEntries(new FormData(e.target));b.is_private=!!e.target.is_private.checked;try{let j=await api('/workspaces/'+workspace.slug+'/channels',{method:'POST',body:JSON.stringify(b)});channels.push(j.channel);render()}catch(x){document.querySelector('#channel-error').textContent=x.message}}
async function sendMessage(e){e.preventDefault();let body=e.target.body.value;if(!body.trim())return;await api('/channels/'+current+'/messages',{method:'POST',body:JSON.stringify({body:body})});e.target.reset();open(current,currentName)}
function messageHTML(m){return '<div class="msg" data-testid="message" data-id="'+m.id+'"><b>'+((m.author||{}).display_name||((m.author||{}).username||''))+'</b> <span class="muted">'+new Date(m.created_at).toLocaleString()+'</span><div data-testid="message-body">'+m.body+(m.edited_at?' <i>(edited)</i>':'')+'</div><div>'+(m.reactions||[]).map(r=>'<span class="reaction" data-testid="reaction-chip">'+r.emoji+' '+r.count+'</span>').join('')+'</div><div class="tools"><button data-testid="open-thread-btn" data-id="'+m.id+'">Replies '+(m.reply_count||0)+'</button><button data-testid="reaction-button" data-id="'+m.id+'">😀</button></div></div>'}
async function open(id,name){if(!id)return;current=id;currentName=name;document.querySelector('[data-testid=channel-title]').textContent='# '+name;let c=channels.find(x=>x.id===id);document.querySelector('[data-testid=channel-topic]').textContent=c&&c.topic||'';let j=await api('/channels/'+id+'/messages');document.querySelector('[data-testid=message-list]').innerHTML=j.messages.slice().reverse().map(messageHTML).join('')||'<p class="muted">No messages yet. Start the conversation!</p>';document.querySelectorAll('[data-testid=open-thread-btn]').forEach(x=>x.onclick=()=>thread(+x.dataset.id));document.querySelectorAll('[data-testid=reaction-button]').forEach(x=>x.onclick=async()=>{await api('/messages/'+x.dataset.id+'/reactions',{method:'POST',body:JSON.stringify({emoji:'😀'})});open(current,currentName)})}
async function thread(id){document.querySelector('[data-testid=thread-panel]').classList.remove('hidden');let j=await api('/messages/'+id+'/replies');document.querySelector('#thread-messages').innerHTML=j.replies.map(messageHTML).join('');document.querySelector('#thread-form').onsubmit=async e=>{e.preventDefault();let body=e.target.body.value;if(!body.trim())return;await api('/channels/'+current+'/messages',{method:'POST',body:JSON.stringify({body:body,parent_id:id})});e.target.reset();thread(id);open(current,currentName)}}
async function saveWorkspace(){let name=document.querySelector('[data-testid=workspace-name-input]').value||workspace.name;let j=await api('/workspaces/'+workspace.slug,{method:'PATCH',body:JSON.stringify({name:name,join_mode:document.querySelector('[data-testid=workspace-join-mode]').value})});workspace=j.workspace;render()}
token?load():auth();
</script></body></html>'''

if __name__=='__main__':
    init(); port=int(os.environ.get('PORT','8000')); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

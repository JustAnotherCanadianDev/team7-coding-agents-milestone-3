import json, os, re, sqlite3, sys, hashlib, secrets, cgi, io, base64, struct, time, threading, socket, select
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone

DB='/app/data/huddle.db'
os.makedirs('/app/data', exist_ok=True)
def now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB, timeout=3, isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=3000')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT);
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER,uses INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,data BLOB,created_at TEXT);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,channel_id INTEGER,event_id INTEGER,kind TEXT,message_id INTEGER,UNIQUE(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    ''')
    return c
def user_obj(r):
    return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':'UTC','avatar_url':None,'status_text':'','status_emoji':''}
def chan_obj(r):
    return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'] or '','is_archived':bool(r['is_archived'])}
def reactions(c,mid):
    out=[]
    for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(mid,)).fetchall():
        ids=[z['user_id'] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(mid,x['emoji'])).fetchall()]
        out.append({'emoji':x['emoji'],'count':x['n'],'user_ids':ids})
    return out
def add_event(c,channel_id,kind,message_id=None):
    n=c.execute('select coalesce(max(event_id),0)+1 n from events where channel_id=?',(channel_id,)).fetchone()['n']
    c.execute('insert into events(channel_id,event_id,kind,message_id) values(?,?,?,?)',(channel_id,n,kind,message_id))
    return n
def msg_obj(c,r):
    u=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
    replies=c.execute('select count(*) n from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()['n']
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user_obj(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':reactions(c,r['id']),'mentions':[]}
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self,*a): pass
    def send(self,code,obj,headers=None):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def raw(self,code,data,content_type='application/octet-stream',headers=None):
        self.send_response(code); self.send_header('Content-Type',content_type); self.send_header('Content-Length',str(len(data)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(data)
    def auth(self,c):
        t=self.headers.get('Authorization','')
        if not t.startswith('Bearer '): return None
        r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(t[7:],)).fetchone()
        return r
    def route(self):
        p=urlparse(self.path); return p.path
    def ws_send(self,obj):
        b=json.dumps(obj).encode(); n=len(b)
        if n<126: h=bytes([0x81,n])
        elif n<65536: h=bytes([0x81,126])+struct.pack('>H',n)
        else: h=bytes([0x81,127])+struct.pack('>Q',n)
        self.wfile.write(h+b); self.wfile.flush()
    def ws_frame(self):
        h=self.rfile.read(2)
        if len(h)<2:return None
        ln=h[1]&127; masked=h[1]&128
        if ln==126:ln=struct.unpack('>H',self.rfile.read(2))[0]
        elif ln==127:ln=struct.unpack('>Q',self.rfile.read(8))[0]
        mask=self.rfile.read(4) if masked else b''; d=self.rfile.read(ln)
        return bytes(x^mask[i%4] for i,x in enumerate(d)) if masked else d
    def websocket(self):
        q=parse_qs(urlparse(self.path).query); tok=(q.get('token',[''])[0]).replace('Bearer ','')
        c=db(); u=c.execute('select user_id from tokens where token=?',(tok,)).fetchone()
        if not u:return self.send(401,{'error':'unauthorized'})
        key=self.headers.get('Sec-WebSocket-Key','')
        import hashlib as _h
        accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
        self.connection.settimeout(None); subs=set(); since={}
        try:
            while True:
                try:
                    ready,_,_=select.select([self.connection],[],[],.05)
                    raw=self.ws_frame() if ready else None
                    if raw:
                        x=json.loads(raw); typ=x.get('type'); ch=int(x.get('channel_id',0))
                        if typ=='subscribe':
                            subs.add(ch); head=c.execute('select coalesce(max(event_id),0) n from events where channel_id=?',(ch,)).fetchone()['n']; since[ch]=head; self.ws_send({'type':'subscribed','channel_id':ch,'head_event_id':head})
                        elif typ=='resume':
                            since[ch]=int(x.get('since_event_id',0))
                            for e in c.execute('select * from events where channel_id=? and event_id>? order by event_id',(ch,since[ch])).fetchall():
                                if e['message_id']:
                                    r=c.execute('select * from messages where id=?',(e['message_id'],)).fetchone()
                                    if r:self.ws_send({'type':e['kind'],'event_id':e['event_id'],'channel_id':ch,'message':msg_obj(c,r)})
                            head=c.execute('select coalesce(max(event_id),0) n from events where channel_id=?',(ch,)).fetchone()['n'];self.ws_send({'type':'resumed','channel_id':ch,'head_event_id':head})
                except socket.timeout: pass
                except (BrokenPipeError,ConnectionResetError): break
                except Exception: pass
                for ch in list(subs):
                    last=since.get(ch,0)
                    for e in c.execute('select * from events where channel_id=? and event_id>? order by event_id',(ch,last)).fetchall():
                        r=c.execute('select * from messages where id=?',(e['message_id'],)).fetchone() if e['message_id'] else None
                        z={'type':e['kind'],'event_id':e['event_id'],'channel_id':ch}
                        if r:z['message']=msg_obj(c,r)
                        self.ws_send(z); since[ch]=e['event_id']
                time.sleep(.05)
        finally:c.close()
    def do_GET(self):
        if self.path.startswith('/api/ws') and self.headers.get('Upgrade','').lower()=='websocket': return self.websocket()
        c=db(); p=self.route()
        if p=='/api/health':
            port=int(self.server.server_port); return self.send(200,{'status':'ok','node_id':port-8000})
        u=self.auth(c)
        if p=='/': return self.html()
        if not u: return self.send(401,{'error':'unauthorized'})
        if p=='/api/auth/me': return self.send(200,{'user':user_obj(u)})
        if p=='/api/workspaces':
            rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(u['id'],)).fetchall()
            return self.send(200,{'workspaces':[dict(x) for x in rows]})
        m=re.match(r'/api/workspaces/([^/]+)$',p)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            cs=c.execute('select * from channels where workspace_id=? and (is_archived=0)',(w['id'],)).fetchall()
            return self.send(200,{'workspace':dict(w),'channels':[chan_obj(x) for x in cs],'read_state':{}})
        m=re.match(r'/api/channels/(\d+)/messages$',p)
        if m:
            ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            q=parse_qs(urlparse(self.path).query)
            try: lim=int(q.get('limit',['50'])[0])
            except: return self.send(400,{'error':'invalid limit'})
            if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
            cur=q.get('cursor',[None])[0]; before=None
            if cur:
                try: before=int(base64.urlsafe_b64decode(cur.encode()+b'===').decode())
                except: return self.send(400,{'error':'invalid cursor'})
            if before is None: rows=c.execute('select * from messages where channel_id=? and deleted=0 order by id desc limit ?',(ch['id'],lim+1)).fetchall()
            else: rows=c.execute('select * from messages where channel_id=? and deleted=0 and id<? order by id desc limit ?',(ch['id'],before,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; nxt=base64.urlsafe_b64encode(str(rows[-1]['id']).encode()).decode() if more else None
            return self.send(200,{'messages':[msg_obj(c,x) for x in rows],'next_cursor':nxt})
        m=re.match(r'/api/users/(\d+)$',p)
        if m:
            x=c.execute('select * from users where id=?',(m.group(1),)).fetchone()
            return self.send(200,{'user':user_obj(x)}) if x else self.send(404,{'error':'not found'})
        m=re.match(r'/api/messages/(\d+)/replies$',p)
        if m:
            rows=c.execute('select * from messages where parent_id=? and deleted=0 order by id',(m.group(1),)).fetchall()
            return self.send(200,{'replies':[msg_obj(c,x) for x in rows],'next_cursor':None})
        m=re.match(r'/api/files/(\d+)$',p)
        if m:
            x=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(m.group(1),)).fetchone()
            return self.send(200,{'file':dict(x)}) if x else self.send(404,{'error':'not found'})
        m=re.match(r'/api/files/(\d+)/download$',p)
        if m:
            x=c.execute('select * from files where id=?',(m.group(1),)).fetchone()
            if not x:return self.send(404,{'error':'not found'})
            return self.raw(200,x['data'],x['content_type'],{'Content-Disposition':'attachment; filename="%s"'%x['filename']})
        m=re.match(r'/api/workspaces/([^/]+)/members$',p)
        if m:
            w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            rows=c.execute('select user_id,role from members where workspace_id=? order by user_id',(w['id'],)).fetchall()
            return self.send(200,{'members':[dict(x) for x in rows]})
        m=re.match(r'/api/workspaces/([^/]+)/invitations$',p)
        if m:
            w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
            rows=c.execute('select code,workspace_id,invited_user_id,created_by,expires_at,max_uses,uses from invitations where workspace_id=?',(w['id'],)).fetchall() if w else []
            return self.send(200,{'invitations':[dict(x) for x in rows]})
        m=re.match(r'/api/channels/(\d+)/pins$',p)
        if m:
            rows=c.execute('select * from pins where message_id in (select id from messages where channel_id=?) order by pinned_at desc',(m.group(1),)).fetchall()
            return self.send(200,{'pins':[{'message':msg_obj(c,c.execute('select * from messages where id=?',(x['message_id'],)).fetchone()),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
        return self.send(404,{'error':'not found'})
    def do_PATCH(self):
        c=db(); p=self.route(); u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        try:b=self.body()
        except:return self.send(400,{'error':'invalid json'})
        m=re.match(r'/api/workspaces/([^/]+)$',p)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            c.execute('update workspaces set name=coalesce(?,name),join_mode=coalesce(?,join_mode) where id=?',(b.get('name'),b.get('join_mode'),w['id']));c.commit()
            return self.send(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
        m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',p)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not actor or actor['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
            role=b.get('role')
            if role not in ('admin','member','guest'):return self.send(400,{'error':'invalid role'})
            target=c.execute('select user_id,role from members where workspace_id=? and user_id=?',(w['id'],m.group(2))).fetchone()
            if not target:return self.send(404,{'error':'not found'})
            if target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):return self.send(403,{'error':'forbidden'})
            c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],m.group(2)));c.commit()
            return self.send(200,{'member':dict(c.execute('select workspace_id,user_id,role from members where workspace_id=? and user_id=?',(w['id'],m.group(2))).fetchone())})
        m=re.match(r'/api/channels/(\d+)$',p)
        if m:
            ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            c.execute('update channels set topic=? where id=?',(b.get('topic',''),ch['id']));c.commit()
            return self.send(200,{'channel':chan_obj(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
        m=re.match(r'/api/messages/(\d+)$',p)
        if m:
            r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            if r['deleted']:return self.send(409,{'error':'message deleted'})
            c.execute('update messages set body=?,edited_at=? where id=?',(b.get('body',''),now(),r['id']));c.commit()
            return self.send(200,{'message':msg_obj(c,c.execute('select * from messages where id=?',(r['id'],)).fetchone())})
        return self.send(404,{'error':'not found'})
    def do_DELETE(self):
        c=db(); p=self.route(); u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        m=re.match(r'/api/messages/(\d+)/pin$',p)
        if m:
            c.execute('delete from pins where message_id=?',(m.group(1),));c.commit()
            return self.send(200,{'unpinned':True})
        m=re.match(r'/api/messages/(\d+)$',p)
        if m:
            c.execute('update messages set deleted=1 where id=?',(m.group(1),));c.commit()
            return self.send(200,{'deleted':True})
        return self.send(404,{'error':'not found'})
    def do_POST(self):
        c=db(); p=self.route()
        if p=='/api/files':
            u=self.auth(c)
            if not u:return self.send(401,{'error':'unauthorized'})
            try:
                env={'REQUEST_METHOD':'POST','CONTENT_TYPE':self.headers.get('Content-Type',''),'CONTENT_LENGTH':self.headers.get('Content-Length','0')}
                form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ=env)
                f=form['file']; data=f.file.read(); name=f.filename or 'file'
                if len(data)>10*1024*1024:return self.send(413,{'error':'file too large'})
                typ=f.type or 'application/octet-stream'
                x=c.execute('insert into files(uploader_id,filename,content_type,size,data,created_at) values(?,?,?,?,?,?)',(u['id'],name,typ,len(data),data,now()))
                c.commit(); r=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(x.lastrowid,)).fetchone()
                return self.send(201,{'file':dict(r)})
            except Exception as e:return self.send(400,{'error':'invalid upload'})
        try: b=self.body()
        except: return self.send(400,{'error':'invalid json'})
        if p=='/api/auth/register':
            un=b.get('username',''); pw=b.get('password','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.send(400,{'error':'invalid credentials'})
            try:
                cur=c.execute('insert into users(username,password,display_name,created_at) values(?,?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),b.get('display_name') or un,now())); uid=cur.lastrowid
                tok=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(tok,uid)); c.commit()
                return self.send(201,{'user':user_obj(c.execute('select * from users where id=?',(uid,)).fetchone()),'token':tok})
            except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate username'})
        if p=='/api/auth/login':
            r=c.execute('select * from users where username=? and password=?',(b.get('username'),hashlib.sha256(b.get('password','').encode()).hexdigest())).fetchone()
            if not r:return self.send(401,{'error':'invalid credentials'})
            tok=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(tok,r['id']));c.commit()
            return self.send(200,{'user':user_obj(r),'token':tok})
        u=self.auth(c)
        if not u:return self.send(401,{'error':'unauthorized'})
        if p=='/api/files':
            try:
                env={'REQUEST_METHOD':'POST','CONTENT_TYPE':self.headers.get('Content-Type',''),'CONTENT_LENGTH':self.headers.get('Content-Length','0')}
                form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ=env)
                f=form['file']; data=f.file.read(); name=f.filename or 'file'
                if len(data)>10*1024*1024:return self.send(413,{'error':'file too large'})
                typ=f.type or 'application/octet-stream'
                x=c.execute('insert into files(uploader_id,filename,content_type,size,data,created_at) values(?,?,?,?,?,?)',(u['id'],name,typ,len(data),data,now()))
                c.commit(); r=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(x.lastrowid,)).fetchone()
                return self.send(201,{'file':dict(r)})
            except Exception:return self.send(400,{'error':'invalid upload'})
        if p=='/api/workspaces':
            slug=b.get('slug',''); name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.send(400,{'error':'invalid workspace'})
            try:
                w=c.execute('insert into workspaces(slug,name,owner_id,join_mode) values(?,?,?,"open")',(slug,name,u['id'])); wid=w.lastrowid
                c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner')); ch=c.execute('insert into channels(workspace_id,name) values(?,"general")',(wid,)); cid=ch.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
                return self.send(201,{'workspace':dict(c.execute('select * from workspaces where id=?',(wid,)).fetchone()),'general_channel':chan_obj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
            except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate slug'})
        m=re.match(r'/api/workspaces/([^/]+)/channels$',p)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not role:return self.send(403,{'error':'forbidden'})
            name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.send(400,{'error':'invalid name'})
            try:
                x=c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],name,int(bool(b.get('is_private'))),b.get('topic',''))); cid=x.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
                return self.send(201,{'channel':chan_obj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
            except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate channel'})
        m=re.match(r'/api/channels/(\d+)/join$',p)
        if m:
            ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],u['id'],'member'));c.commit()
            return self.send(200,{'channel':chan_obj(ch)})
        m=re.match(r'/api/channels/(\d+)/messages$',p)
        if m:
            ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            if ch['is_archived']:return self.send(423,{'error':'channel archived'})
            if not b.get('body','').strip():return self.send(400,{'error':'empty body'})
            x=c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at) values(?,?,?,?,?)',(ch['id'],u['id'],b['body'],b.get('parent_id'),now())); add_event(c,ch['id'],'message.reply' if b.get('parent_id') else 'message.created',x.lastrowid); c.commit()
            return self.send(201,{'message':msg_obj(c,c.execute('select * from messages where id=?',(x.lastrowid,)).fetchone())})
        m=re.match(r'/api/messages/(\d+)/reactions$',p)
        if m:
            emoji=b.get('emoji','')
            c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),u['id'],emoji));c.commit()
            return self.send(200,{'reactions':reactions(c,int(m.group(1)))})
        m=re.match(r'/api/workspaces/([^/]+)/invitations$',p)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.send(404,{'error':'not found'})
            code=secrets.token_urlsafe(12)
            c.execute('insert into invitations(code,workspace_id,invited_user_id,created_by,expires_at,max_uses) values(?,?,?,?,?,?)',(code,w['id'],b.get('invited_user_id'),u['id'],now(),int(b.get('max_uses',1))))
            c.commit(); x=c.execute('select * from invitations where code=?',(code,)).fetchone()
            return self.send(201,{'invitation':dict(x)})
        m=re.match(r'/api/invitations/([^/]+)/accept$',p)
        if m:
            x=c.execute('select * from invitations where code=?',(m.group(1),)).fetchone()
            if not x or x['uses']>=x['max_uses']:return self.send(404,{'error':'not found'})
            c.execute('insert or ignore into members values(?,?,?)',(x['workspace_id'],u['id'],'member'));c.execute('update invitations set uses=uses+1 where code=?',(m.group(1),));c.commit()
            return self.send(200,{'accepted':True})
        m=re.match(r'/api/messages/(\d+)/pin$',p)
        if m:
            r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
            if not r:return self.send(404,{'error':'not found'})
            c.execute('insert or ignore into pins values(?,?,?)',(r['id'],u['id'],now()));c.commit()
            x=c.execute('select * from pins where message_id=?',(r['id'],)).fetchone()
            return self.send(200,{'pin':dict(x)})
        m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',p)
        if m:
            ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:return self.send(404,{'error':'not found'})
            val=1 if m.group(2)=='archive' else 0;c.execute('update channels set is_archived=? where id=?',(val,ch['id']));c.commit()
            return self.send(200,{'channel':chan_obj(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
        return self.send(404,{'error':'not found'})
    def html(self):
        html='<!doctype html><html><head><meta charset="utf-8"><style>\nbody{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;color:#fff;border-radius:3px;cursor:pointer}[data-button-role=primary]{background:#007a5a}[data-button-role=danger]{background:#e01e5a}[data-button-role=secondary]{background:#1264a3}.layout{display:flex;height:100vh}.side{width:240px;background:#3f0f40;color:#fff;padding:16px}.main{padding:24px;flex:1}.thread{width:320px;padding:20px;border-left:1px solid #ddd}[data-testid=message]{padding:12px;border-bottom:1px solid #eee}\n</style></head><body>\n<div id="auth-modal"><form data-testid="auth-form"><input name="username" required><input name="password" type="password" required><button data-testid="auth-submit" data-button-role="primary">Login</button></form><button type="button" data-testid="auth-toggle">Sign up</button><div id="auth-error"></div></div>\n<div class="layout"><aside class="side"><h2 data-testid="workspace-header">Huddle</h2><div data-testid="current-user"></div><button data-testid="logout-btn" data-button-role="danger">Logout</button><div data-testid="channel-list"></div><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button></aside>\n<main class="main"><h2 data-testid="channel-title"># general</h2><div data-testid="channel-topic"></div><div data-testid="message-list"></div><input data-testid="message-input"><button data-testid="send-btn" data-button-role="primary">Send</button></main>\n<section class="thread" data-testid="thread-panel" hidden><div id="thread-messages"></div><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary">Reply</button><button data-testid="close-thread" data-button-role="secondary">Close</button></section></div>\n<div id="create-channel-modal" hidden><form data-testid="create-channel-form"><input name="name"><input data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary">Create</button><button type="button" data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form></div>\n<div id="workspace-settings-modal" hidden><button data-testid="workspace-settings-close" data-button-role="secondary">Close</button></div><div id="channel-settings-modal" hidden><button data-testid="channel-settings-close" data-button-role="secondary">Close</button></div>\n<script>\nconst $=s=>document.querySelector(s), token=()=>localStorage.getItem(\'huddle.token\')||\'\';\nasync function api(u,o={}){o.headers={...(o.headers||{}),Authorization:\'Bearer \'+token(),\'Content-Type\':\'application/json\'};let r=await fetch(u,o),j=await r.json();if(!r.ok)throw Error(j.error||\'Request failed\');return j}\nlet current=null,parent=null,signup=false;\nasync function select(c){current=c;document.querySelector(\'[data-testid=channel-title]\').textContent=\'# \'+c.name;let d=await api(\'/api/channels/\'+c.id+\'/messages\'),box=$(\'[data-testid=message-list]\');box.innerHTML=\'\';d.messages.reverse().forEach(m=>{let row=document.createElement(\'div\');row.dataset.testid=\'message\';row.innerHTML=\'<b>\'+m.author.display_name+\'</b> <span>\'+new Date(m.created_at).toLocaleString()+\'</span><div data-testid="message-body">\'+m.body+\'</div>\';let b=document.createElement(\'button\');b.dataset.testid=\'open-thread-btn\';b.textContent=m.reply_count+\' replies\';b.onclick=()=>openThread(m);row.appendChild(b);let r=document.createElement(\'button\');r.dataset.testid=\'reaction-button\';r.textContent=\'😀\';r.onclick=()=>api(\'/api/messages/\'+m.id+\'/reactions\',{method:\'POST\',body:JSON.stringify({emoji:\'😀\'})}).then(()=>select(c));row.appendChild(r);box.appendChild(row)})}\nasync function openThread(m){parent=m.id;let d=await api(\'/api/messages/\'+m.id+\'/replies\');$(\'[data-testid=thread-panel]\').hidden=false;$(\'#thread-messages\').innerHTML=d.replies.map(x=>\'<p>\'+x.body+\'</p>\').join(\'\')}\nasync function load(){let ws=(await api(\'/api/workspaces\')).workspaces[0];if(!ws)return;$(\'[data-testid=workspace-header]\').textContent=ws.name;let d=await api(\'/api/workspaces/\'+ws.slug),list=$(\'[data-testid=channel-list]\');list.innerHTML=\'\';d.channels.forEach(c=>{let b=document.createElement(\'button\');b.dataset.testid=\'channel-entry\';b.dataset.channelId=c.id;b.dataset.channelName=c.name;b.textContent=\'# \'+c.name;b.onclick=()=>select(c);list.appendChild(b)});if(d.channels[0])select(d.channels[0])}\n$(\'[data-testid=auth-toggle]\').onclick=()=>{signup=!signup;$(\'[data-testid=auth-submit]\').textContent=signup?\'Sign up\':\'Login\'};\n$(\'[data-testid=auth-form]\').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{let j=await api(signup?\'/api/auth/register\':\'/api/auth/login\',{method:\'POST\',body:JSON.stringify({username:f.get(\'username\'),password:f.get(\'password\'),display_name:f.get(\'username\')})});localStorage.setItem(\'huddle.token\',j.token);$(\'#auth-modal\').hidden=true;load()}catch(x){$(\'#auth-error\').textContent=x.message}};\n$(\'[data-testid=logout-btn]\').onclick=()=>{localStorage.removeItem(\'huddle.token\');location.reload()};\n$(\'[data-testid=send-btn]\').onclick=async()=>{let x=$(\'[data-testid=message-input]\');if(x.value.trim()&&current){await api(\'/api/channels/\'+current.id+\'/messages\',{method:\'POST\',body:JSON.stringify({body:x.value})});x.value=\'\';select(current)}};\n$(\'[data-testid=thread-send]\').onclick=async()=>{let x=$(\'[data-testid=thread-input]\');if(x.value.trim()){await api(\'/api/channels/\'+current.id+\'/messages\',{method:\'POST\',body:JSON.stringify({body:x.value,parent_id:parent})});x.value=\'\';openThread({id:parent})}};\n$(\'[data-testid=close-thread]\').onclick=()=>{$(\'[data-testid=thread-panel]\').hidden=true};\nif(token()){$(\'#auth-modal\').hidden=true;load()}\n</script></body></html>\n'
        self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Length",str(len(html)));self.end_headers();self.wfile.write(html.encode())
if __name__=='__main__':
    port=int(sys.argv[1]); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

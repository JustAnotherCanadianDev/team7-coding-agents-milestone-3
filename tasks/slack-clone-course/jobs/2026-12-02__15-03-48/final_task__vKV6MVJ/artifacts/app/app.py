#!/usr/bin/env python3
import os,sys,json,re,sqlite3,secrets,hashlib,base64,time,datetime,threading, socket,select,struct
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
DB='/app/data/app.db'
os.makedirs('/app/data',exist_ok=True)
db_lock=threading.RLock()
def conn():
    c=sqlite3.connect(DB,timeout=5,check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA busy_timeout=5000')
    return c
def init():
    c=conn()
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT "UTC",avatar_url TEXT DEFAULT "",status_text TEXT DEFAULT "",status_emoji TEXT DEFAULT "");
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT "open");
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT "",is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,message_id INTEGER,payload TEXT,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS counters(channel_id INTEGER PRIMARY KEY,next_id INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS read_states(channel_id INTEGER,user_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS dm_pairs(user1 INTEGER,user2 INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user1,user2));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,deleted INTEGER DEFAULT 0,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS online_users(user_id INTEGER PRIMARY KEY,updated_at REAL);
    ''');
    try: c.execute('ALTER TABLE messages ADD COLUMN mentions TEXT DEFAULT \'[]\'')
    except sqlite3.OperationalError: pass
    c.commit(); c.close()
init()
def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def workspace(r):
    return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def channel(r):
    return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'] or '','is_archived':bool(r['is_archived'])}

def msgobj(c,r):
    au=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
    replies=c.execute('select count(*) n from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()['n']
    try: mentions=json.loads(r['mentions'] or '[]')
    except: mentions=[]
    fs=[dict(x) for x in c.execute('select f.id,f.uploader_id,f.filename,f.content_type,f.size,f.created_at from files f join message_files mf on mf.file_id=f.id where mf.message_id=?',(r['id'],)).fetchall()]
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(au) if au else None,'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':fs,'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[z['user_id'] for z in c.execute('select user_id from reactions where message_id=? and emoji=? order by rowid',(r['id'],x['emoji'])).fetchall()]} for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji order by min(rowid)', (r['id'],)).fetchall()],'mentions':mentions}
def mentions_for(c,ch,author,body):
    out=[]
    if re.search(r'(?<![\w@])@channel(?![\w])',body):
        out += [x['user_id'] for x in c.execute('select user_id from channel_members where channel_id=?',(ch['id'],)).fetchall()]
    if re.search(r'(?<![\w@])@here(?![\w])',body):
        out += [x['user_id'] for x in c.execute('select cm.user_id from channel_members cm join online_users o on o.user_id=cm.user_id where cm.channel_id=? and o.updated_at>?',(ch['id'],time.time()-3)).fetchall()]
    for name in re.findall(r'(?<![\w@])@([A-Za-z0-9_-]+)(?![\w@.])',body):
        x=c.execute('select u.id from users u join members m on m.user_id=u.id where m.workspace_id=? and u.username=?',(ch['workspace_id'],name)).fetchone()
        if x: out.append(x['id'])
        g=c.execute('select id from groups where workspace_id=? and handle=? and deleted=0',(ch['workspace_id'],name)).fetchone()
        if g: out += [z['user_id'] for z in c.execute('select gm.user_id from group_members gm join channel_members cm on cm.user_id=gm.user_id where gm.group_id=? and cm.channel_id=?',(g['id'],ch['id'])).fetchall()]
    return sorted(set(x for x in out if x!=author['id']))
def readstate(c,ch,u):
    r=c.execute('select last_read_event_id from read_states where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone()
    last=r['last_read_event_id'] if r else 0
    rows=c.execute('select e.event_id,e.payload from events e where e.channel_id=? and e.event_id>?',(ch['id'],last)).fetchall()
    unread=mentions=0
    for x in rows:
        try: z=json.loads(x['payload'])
        except: z={}
        if z.get('author_id')!=u['id']: unread+=1
        if u['id'] in z.get('mentions',[]): mentions+=1
    return {'channel_id':ch['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':mentions}
def pageargs(q):
    try: lim=int(q.get('limit',['50'])[0])
    except: raise ValueError()
    if lim<1 or lim>200: raise ValueError()
    cur=q.get('cursor',[None])[0]
    if cur:
        try:
            x=json.loads(base64.urlsafe_b64decode(cur.encode()+b'===')); off=int(x['o']); snap=int(x['s'])
        except: raise ValueError()
    else: off=0; snap=10**18
    return lim,off,snap
def cursor(off,snap):
    return base64.urlsafe_b64encode(json.dumps({'o':off,'s':snap},separators=(',',':')).encode()).decode().rstrip('=')

def append_event(c,channel_id,kind,payload):
    c.execute('BEGIN IMMEDIATE')
    c.execute('insert or ignore into counters(channel_id,next_id) values(?,1)',(channel_id,))
    eid=c.execute('select next_id from counters where channel_id=?',(channel_id,)).fetchone()[0]
    c.execute('insert into events(channel_id,event_id,kind,message_id,payload) values(?,?,?,?,?)',(channel_id,eid,kind,payload.get('id') if isinstance(payload,dict) else None,json.dumps(payload,separators=(',',':'))))
    c.execute('update counters set next_id=next_id+1 where channel_id=?',(channel_id,))
    c.commit()
    return eid
def wsframe(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([129,n])
    elif n<65536: h=bytes([129,126])+struct.pack('!H',n)
    else: h=bytes([129,127])+struct.pack('!Q',n)
    return h+b
def wsread(sock):
    h=sock.recv(2)
    if len(h)<2:return None
    op=h[0]&15; n=h[1]&127
    if n==126:n=struct.unpack('!H',sock.recv(2))[0]
    elif n==127:n=struct.unpack('!Q',sock.recv(8))[0]
    masked=h[1]&128; mask=sock.recv(4) if masked else b''
    b=b''
    while len(b)<n:
        x=sock.recv(n-len(b))
        if not x: return None
        b+=x
    if masked:b=bytes(v^mask[i%4] for i,v in enumerate(b))
    if op==8:return {'type':'__close__'}
    try:return json.loads(b.decode())
    except:return {}
def getuser(uid):
    c=conn(); r=c.execute('select * from users where id=?',(uid,)).fetchone(); c.close(); return r
def auth(h):
    if not h or not h.startswith('Bearer '): return None
    c=conn(); r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(h[7:],)).fetchone(); c.close(); return r
class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def send(self,status,obj=None,headers=None):
        data=json.dumps(obj,separators=(',',':')).encode() if obj is not None else b''
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        if data: self.wfile.write(data)
    def body(self):
        n=int(self.headers.get('Content-Length','0'))
        raw=self.rfile.read(n) or b''
        if self.headers.get('Content-Type','').startswith('multipart/'):
            self._raw_body=raw
            return {}
        try:return json.loads(raw or b'{}')
        except:return {}
    def require(self):
        u=auth(self.headers.get('Authorization'))
        if not u: self.send(401,{'error':'unauthorized'})
        return u
    def do_GET(self):
        p=urlparse(self.path); path=p.path; parts=path.strip('/').split('/')
        if path=='/' or path=='/index.html':
            html=open('/app/index.html','rb').read()
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(html))); self.end_headers(); self.wfile.write(html); return
        if path=='/static/app.css' or path=='/static/app.js':
            fp='/app'+path
            try:
                data=open(fp,'rb').read()
                self.send_response(200); self.send_header('Content-Type','text/css' if path.endswith('.css') else 'application/javascript'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
            except FileNotFoundError:
                self.send(404,{'error':'not_found'}); return
        if path=='/api/health':
            self.send(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))}); return
        if path=='/api/ws':
            token=parse_qs(p.query).get('token',[''])[0]
            if not auth('Bearer '+token): self.send(401,{'error':'unauthorized'}); return
            key=self.headers.get('Sec-WebSocket-Key')
            if not key:self.send(400,{'error':'websocket_required'});return
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers();self.close_connection=True
            sock=self.connection; sock.settimeout(0.2); channel_id=None; last=0; c0=conn(); global_last=c0.execute('select coalesce(max(id),0) from global_events').fetchone()[0]; c0.execute('insert into online_users(user_id,updated_at) values(?,?) on conflict(user_id) do update set updated_at=excluded.updated_at',(auth('Bearer '+token)['id'],time.time())); c0.commit(); c0.close()
            try:
                while True:
                    try:
                        msg=wsread(sock)
                        if msg is None: break
                        if msg:
                            if msg.get('type')=='__close__':
                                sock.sendall(b'\x88\x00');break
                            if msg.get('type')=='subscribe':
                                channel_id=int(msg.get('channel_id')); c2=conn(); last=c2.execute('select coalesce(max(event_id),0) from events where channel_id=?',(channel_id,)).fetchone()[0];c2.close();sock.sendall(wsframe({'type':'subscribed','channel_id':channel_id,'head_event_id':last}))
                            elif msg.get('type')=='resume':
                                channel_id=int(msg.get('channel_id')); since=int(msg.get('since_event_id',0));c2=conn(); rows=c2.execute('select * from events where channel_id=? and event_id>? order by event_id',(channel_id,since)).fetchall(); head=since
                                for r in rows:
                                    x=json.loads(r['payload']); x.update({'type':r['kind'],'event_id':r['event_id'],'channel_id':channel_id});sock.sendall(wsframe(x));head=r['event_id']
                                last=head;c2.close();sock.sendall(wsframe({'type':'resumed','channel_id':channel_id,'head_event_id':head}))
                    except socket.timeout: pass
                    c2=conn()
                    grows=c2.execute('select * from global_events where id>? order by id',(global_last,)).fetchall()
                    for gr in grows: sock.sendall(wsframe(json.loads(gr['payload']))); global_last=gr['id']
                    c2.close()
                    if channel_id is not None:
                        c2=conn(); rows=c2.execute('select * from events where channel_id=? and event_id>? order by event_id',(channel_id,last)).fetchall()
                        for r in rows:
                            x=json.loads(r['payload']);x.update({'type':r['kind'],'event_id':r['event_id'],'channel_id':channel_id});sock.sendall(wsframe(x));last=r['event_id']
                        c2.close()
            except Exception: pass
            try:
                cc=conn(); cc.execute('delete from online_users where user_id=?',(auth('Bearer '+token)['id'],)); cc.commit(); cc.close()
            except Exception: pass
            return
        if path=='/api/auth/me':
            u=self.require()
            if u:self.send(200,{'user':userobj(u)})
            return
        if len(parts)==3 and parts[:2]==['api','users']:
            u=self.require()
            if not u:return
            r=getuser(parts[2]) if parts[2].isdigit() else None
            self.send(200,{'user':userobj(r)}) if r else self.send(404,{'error':'not_found'}); return
        u=self.require()
        if not u:return
        c=conn()
        if path=='/api/workspaces':
            rs=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=? order by w.id',(u['id'],)).fetchall()
            self.send(200,{'workspaces':[workspace(x) for x in rs]}); c.close(); return
        if len(parts)==4 and parts[1]=='files' and parts[3]=='download':
            f=c.execute('select * from files where id=?',(parts[2],)).fetchone()
            if not f:self.send(404,{'error':'not_found'});c.close();return
            data=open(f['path'],'rb').read()
            self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Length',str(len(data)));self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"');self.end_headers();self.wfile.write(data);c.close();return
        if len(parts)==3 and parts[1]=='files':
            f=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(parts[2],)).fetchone()
            if not f:self.send(404,{'error':'not_found'})
            else:self.send(200,{'file':dict(f)})
            c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='messages':
            try: lim,off,snap=pageargs(parse_qs(p.query))
            except ValueError: self.send(400,{'error':'invalid'});c.close();return
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            if ch['is_dm'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            if not parse_qs(p.query).get('cursor'): snap=c.execute('select coalesce(max(id),0)+1 from messages').fetchone()[0]
            rs=c.execute('select * from messages where channel_id=? and parent_id is null and deleted=0 and id<? order by id desc limit ? offset ?',(ch['id'],snap,lim+1,off)).fetchall()
            more=len(rs)>lim; rs=rs[:lim]; self.send(200,{'messages':[msgobj(c,x) for x in rs],'next_cursor':cursor(off+lim,snap) if more else None});c.close();return
        if len(parts)==4 and parts[1]=='messages' and parts[3]=='replies':
            try: lim,off,snap=pageargs(parse_qs(p.query))
            except ValueError:self.send(400,{'error':'invalid'});c.close();return
            parent=c.execute('select * from messages where id=? and deleted=0',(parts[2],)).fetchone()
            if not parent:self.send(404,{'error':'not_found'});c.close();return
            rs=c.execute('select * from messages where parent_id=? and deleted=0 and id<? order by id asc limit ? offset ?',(parent['id'],snap,lim+1,off)).fetchall()
            more=len(rs)>lim;rs=rs[:lim];self.send(200,{'replies':[msgobj(c,x) for x in rs],'next_cursor':cursor(off+lim,snap) if more else None});c.close();return
        if len(parts)==2 and parts[1]=='search':
            try: lim,off,snap=pageargs(parse_qs(p.query))
            except ValueError:self.send(400,{'error':'invalid'});c.close();return
            qv=parse_qs(p.query).get('q',[''])[0]; wid=parse_qs(p.query).get('workspace_id',[None])[0]
            if not parse_qs(p.query).get('cursor'): snap=c.execute('select coalesce(max(id),0)+1 from messages').fetchone()[0]
            rs=c.execute('select m.* from messages m join channels ch on ch.id=m.channel_id join members wm on wm.workspace_id=ch.workspace_id and wm.user_id=? where m.deleted=0 and m.id<? and m.body like ? and (? is null or ch.workspace_id=?) and (ch.is_private=0 or exists(select 1 from channel_members cm where cm.channel_id=ch.id and cm.user_id=?)) order by m.id desc limit ? offset ?',(u['id'],snap,'%'+qv+'%',wid,wid,u['id'],lim+1,off)).fetchall()
            more=len(rs)>lim;rs=rs[:lim];self.send(200,{'results':[msgobj(c,x) for x in rs],'next_cursor':cursor(off+lim,snap) if more else None});c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='pins':
            try: lim,off,snap=pageargs(parse_qs(p.query))
            except ValueError:self.send(400,{'error':'invalid'});c.close();return
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            if ch['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            rs=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? and p.message_id<? order by p.pinned_at desc limit ? offset ?',(ch['id'],snap,lim+1,off)).fetchall()
            more=len(rs)>lim;rs=rs[:lim];self.send(200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rs],'next_cursor':cursor(off+lim,snap) if more else None});c.close();return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='invitations':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'})
            elif not m or m['role'] not in ('owner','admin'):self.send(403,{'error':'forbidden'})
            else:
                rs=c.execute('select * from invitations where workspace_id=? and revoked=0 and (expires_at is null or expires_at>?)',(w['id'],time.time())).fetchall()
                self.send(200,{'invitations':[dict(x) for x in rs]})
            c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='members':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            if ch['is_dm'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            rs=c.execute('select u.* from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(ch['id'],)).fetchall()
            self.send(200,{'members':[userobj(x) for x in rs]});c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='read':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            self.send(200,{'read_state':readstate(c,ch,u)});c.close();return
        if path.startswith('/api/workspaces/') and path.endswith('/groups'):
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            mem=c.execute('select 1 from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'})
            elif not mem:self.send(403,{'error':'forbidden'})
            else:
                gs=c.execute('select * from groups where workspace_id=? and deleted=0',(w['id'],)).fetchall()
                out=[]
                for g in gs:
                    out.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[z['user_id'] for z in c.execute('select user_id from group_members where group_id=?',(g['id'],)).fetchall()]})
                self.send(200,{'groups':out})
            c.close();return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='members':
            r=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            if not r:
                self.send(404,{'error':'not_found'}); c.close(); return
            ms=c.execute('select m.user_id,m.role,u.username,u.display_name from members m join users u on u.id=m.user_id where m.workspace_id=?',(r['id'],)).fetchall()
            self.send(200,{'members':[dict(x) for x in ms]}); c.close(); return
        if len(parts)==3 and parts[1]=='workspaces':
            r=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            if not r:self.send(404,{'error':'not_found'})
            else:
                inc=parse_qs(p.query).get('include_archived',[''])[0] in ('1','true')
                cs=c.execute('select ch.* from channels ch where ch.workspace_id=? and (? or ch.is_archived=0) and (ch.is_private=0 or exists(select 1 from channel_members cm where cm.channel_id=ch.id and cm.user_id=?))',(r['id'],int(inc),u['id'])).fetchall()
                states=[readstate(c,x,u) for x in c.execute('select * from channels where workspace_id=?',(r['id'],)).fetchall()]
                rs={'channel_id':None,'last_read_event_id':max([x['last_read_event_id'] for x in states] or [0]),'unread_count':sum(x['unread_count'] for x in states),'mention_count':sum(x['mention_count'] for x in states)}
                self.send(200,{'workspace':workspace(r),'channels':[channel(x) for x in cs],'read_state':rs})
            c.close(); return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='invitations':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'})
            elif not m or m['role'] not in ('owner','admin'):self.send(403,{'error':'forbidden'})
            else:
                rs=c.execute('select * from invitations where workspace_id=? and revoked=0 and (expires_at is null or expires_at>?)',(w['id'],time.time())).fetchall()
                self.send(200,{'invitations':[dict(x) for x in rs]})
            c.close();return
        c.close(); self.send(404,{'error':'not_found'})
    def do_DELETE(self):
        p=urlparse(self.path); parts=[x for x in p.path.strip('/').split('/') if x]; u=self.require()
        if not u:return
        c=conn()
        if len(parts)==3 and parts[1]=='messages':
            m=c.execute('select m.*,ch.workspace_id,w.owner_id from messages m join channels ch on ch.id=m.channel_id join workspaces w on w.id=ch.workspace_id where m.id=?',(parts[2],)).fetchone()
            if not m:self.send(404,{'error':'not_found'});c.close();return
            if not m['deleted']:
                if m['author_id']!=u['id'] and m['owner_id']!=u['id']:
                    self.send(403,{'error':'forbidden'});c.close();return
                c.execute('update messages set deleted=1 where id=?',(m['id'],));c.commit()
                c.execute('delete from reactions where message_id=?',(m['id'],));c.commit()
                append_event(c,m['channel_id'],'message.deleted',{'message_id':m['id']})
            self.send(200,{'deleted':True});c.close();return
        if len(parts)==5 and parts[1]=='messages' and parts[3]=='reactions':
            m=c.execute('select m.*,ch.is_archived,ch.is_private from messages m join channels ch on ch.id=m.channel_id where m.id=? and m.deleted=0',(parts[2],)).fetchone()
            if not m:self.send(404,{'error':'not_found'});c.close();return
            if m['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(m['channel_id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            if m['is_archived']:self.send(423,{'error':'archived'});c.close();return
            emoji=unquote(parts[4])
            cur=c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(m['id'],u['id'],emoji));c.commit()
            if cur.rowcount: append_event(c,m['channel_id'],'reaction.removed',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            mm=c.execute('select * from messages where id=?',(m['id'],)).fetchone()
            self.send(200,{'reactions':msgobj(c,mm)['reactions']});c.close();return
        if len(parts)==4 and parts[1]=='messages' and parts[3]=='pin':
            c=conn()
            c.execute('delete from pins where message_id=?',(parts[2],));c.commit();self.send(200,{'unpinned':True});c.close();return
        if len(parts)==5 and parts[1]=='workspaces' and parts[3]=='groups':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone(); g=c.execute('select * from groups where workspace_id=? and handle=? and deleted=0',(w['id'],parts[4])).fetchone() if w else None
            if not g:self.send(200,{'deleted':True});c.close();return
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):self.send(403,{'error':'forbidden'});c.close();return
            c.execute('update groups set deleted=1 where id=?',(g['id'],));c.commit();self.send(200,{'deleted':True});c.close();return
        if 'workspaces' in parts and 'invitations' in parts:
            wi=parts.index('workspaces'); ii=parts.index('invitations')
            slug=parts[wi+1] if wi+1<len(parts) else ''
            code=parts[ii+1] if ii+1<len(parts) else ''
            w=c.execute('select * from workspaces where slug=?',(slug,)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'})
            elif not m or m['role'] not in ('owner','admin'):self.send(403,{'error':'forbidden'})
            else:
                inv=c.execute('select 1 from invitations where workspace_id=? and code=?',(w['id'],code)).fetchone()
                if not inv:self.send(404,{'error':'not_found'})
                else:
                    c.execute('update invitations set revoked=1 where workspace_id=? and code=?',(w['id'],code));c.commit();self.send(200,{'deleted':True})
            c.close();return
        c.close();self.send(404,{'error':'not_found'})
    def do_PATCH(self):
        p=urlparse(self.path); path=p.path; parts=path.strip('/').split('/'); b=self.body()
        u=self.require()
        if not u:return
        c=conn()
        if path=='/api/users/me':
            allowed=('display_name','timezone','avatar_url','status_text','status_emoji')
            vals=[]; fields=[]
            try:
                from zoneinfo import ZoneInfo
                for k in allowed:
                    if k in b:
                        if not isinstance(b[k],str): raise ValueError()
                        lim={'display_name':80,'timezone':256,'avatar_url':2048,'status_text':100,'status_emoji':64}[k]
                        if k=='display_name' and not 1<=len(b[k])<=lim: raise ValueError()
                        if k!='display_name' and len(b[k])>lim: raise ValueError()
                        if k=='timezone': ZoneInfo(b[k])
                        fields.append(k+'=?'); vals.append(b[k])
            except Exception:
                self.send(400,{'error':'invalid'});c.close();return
            if fields:
                vals.append(u['id']);c.execute('update users set '+','.join(fields)+' where id=?',vals);c.commit()
                fresh=c.execute('select * from users where id=?',(u['id'],)).fetchone()
                c.execute('insert into global_events(payload) values(?)',(json.dumps({'type':'user.updated','user':userobj(fresh)}),));c.commit()
            fresh=c.execute('select * from users where id=?',(u['id'],)).fetchone()
            self.send(200,{'user':userobj(fresh)});c.close();return
        if len(parts)==3 and parts[1]=='messages':
            m=c.execute('select m.*,ch.workspace_id from messages m join channels ch on ch.id=m.channel_id where m.id=?',(parts[2],)).fetchone()
            if not m:self.send(404,{'error':'not_found'});c.close();return
            if m['deleted']:self.send(409,{'error':'deleted'});c.close();return
            if m['author_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
            body=b.get('body')
            if not isinstance(body,str) or not body.strip():self.send(400,{'error':'invalid'});c.close();return
            edited=now();c.execute('update messages set body=?,edited_at=? where id=?',(body,edited,m['id']));c.commit()
            fresh=c.execute('select * from messages where id=?',(m['id'],)).fetchone(); mo=msgobj(c,fresh)
            append_event(c,m['channel_id'],'message.updated',{'message':mo})
            self.send(200,{'message':mo});c.close();return
        if len(parts)==5 and parts[1]=='workspaces' and parts[3]=='groups':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone(); g=c.execute('select * from groups where workspace_id=? and handle=? and deleted=0',(w['id'],parts[4])).fetchone() if w else None
            if not g:self.send(404,{'error':'not_found'});c.close();return
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):self.send(403,{'error':'forbidden'});c.close();return
            if 'name' in b and (not isinstance(b['name'],str) or not b['name']):self.send(400,{'error':'invalid'});c.close();return
            c.execute('update groups set name=? where id=?',(b.get('name',g['name']),g['id']))
            if 'user_ids' in b:
                if not isinstance(b['user_ids'],list):self.send(400,{'error':'invalid'});c.close();return
                c.execute('delete from group_members where group_id=?',(g['id'],))
                for uid in b['user_ids']:
                    if c.execute('select 1 from members where workspace_id=? and user_id=?',(w['id'],uid)).fetchone():c.execute('insert or ignore into group_members values(?,?)',(g['id'],uid))
            c.commit(); ng=c.execute('select * from groups where id=?',(g['id'],)).fetchone()
            self.send(200,{'group':{'id':ng['id'],'handle':ng['handle'],'name':ng['name'],'member_user_ids':[z['user_id'] for z in c.execute('select user_id from group_members where group_id=?',(g['id'],)).fetchall()]}});c.close();return
        if len(parts)==3 and parts[1]=='channels':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
            if ch['is_archived']:self.send(423,{'error':'archived'});c.close();return
            m=c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone()
            if not m and w['owner_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
            topic=b.get('topic','')
            if not isinstance(topic,str) or len(topic)>250:self.send(400,{'error':'invalid'});c.close();return
            c.execute('update channels set topic=? where id=?',(topic,ch['id']));c.commit(); append_event(c,ch['id'],'channel.updated',{'topic':topic})
            self.send(200,{'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())});c.close();return
        if len(parts)==3 and parts[1]=='workspaces':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'});c.close();return
            if not m or m['role'] not in ('owner','admin'):self.send(403,{'error':'forbidden'});c.close();return
            if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'):self.send(400,{'error':'invalid'});c.close();return
            vals=[];fields=[]
            for k in ('name','join_mode'):
                if k in b:fields.append(k+'=?');vals.append(b[k])
            if fields:
                vals.append(w['id']);c.execute('update workspaces set '+','.join(fields)+' where id=?',vals);c.commit()
            self.send(200,{'workspace':workspace(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())});c.close();return
        if len(parts)==5 and parts[1]=='workspaces' and parts[3]=='members':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            try: target_id=int(parts[4])
            except: target_id=-1
            if not w:self.send(404,{'error':'not_found'});c.close();return
            actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target_id)).fetchone()
            role=b.get('role')
            if not target:self.send(404,{'error':'not_found'});c.close();return
            if role not in ('owner','admin','member','guest'):self.send(400,{'error':'invalid_role'});c.close();return
            if role=='owner':self.send(400,{'error':'invalid_role'});c.close();return
            if not actor or actor['role'] not in ('owner','admin') or target_id==u['id'] or target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):
                self.send(403,{'error':'forbidden'});c.close();return
            c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],target_id));c.commit()
            self.send(200,{'member':{'user_id':target_id,'role':role}});c.close();return
        if len(parts)==3 and parts[1]=='users' and parts[2]=='me':
            fields=[]
            vals=[]
            for k in ('display_name','timezone','avatar_url','status_text','status_emoji'):
                if k in b: fields.append(k+'=?');vals.append(b[k])
            if fields:
                vals.append(u['id']);c.execute('update users set '+','.join(fields)+' where id=?',vals);c.commit()
            r=c.execute('select * from users where id=?',(u['id'],)).fetchone();self.send(200,{'user':userobj(r)});c.close();return
        c.close();self.send(404,{'error':'not_found'})
    def do_POST(self):
        p=urlparse(self.path); path=p.path; parts=path.strip('/').split('/'); b=self.body()
        if path=='/api/auth/register':
            name=b.get('username'); pw=b.get('password')
            if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_]+',name or '') or not isinstance(pw,str) or len(pw)<8:self.send(400,{'error':'invalid'});return
            c=conn()
            try:
                cur=c.execute('insert into users(username,password,display_name) values(?,?,?)',(name,hashlib.sha256(pw.encode()).hexdigest(),b.get('display_name') or name)); uid=cur.lastrowid
                tok=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(tok,uid));c.commit();r=c.execute('select * from users where id=?',(uid,)).fetchone();self.send(201,{'user':userobj(r),'token':tok})
            except sqlite3.IntegrityError:self.send(409,{'error':'duplicate'})
            finally:c.close()
            return
        if path=='/api/auth/login':
            c=conn();r=c.execute('select * from users where username=?',(b.get('username'),)).fetchone()
            if not r or hashlib.sha256(str(b.get('password','')).encode()).hexdigest()!=r['password']:self.send(401,{'error':'invalid'});c.close();return
            tok=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(tok,r['id']));c.commit();c.close();self.send(200,{'user':userobj(r),'token':tok});return
        u=self.require()
        if not u:return
        c=conn()
        if path.startswith('/api/workspaces/') and path.endswith('/groups'):
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            mem=c.execute('select 1 from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'});c.close();return
            if not mem:self.send(403,{'error':'forbidden'});c.close();return
            h=b.get('handle'); name=b.get('name'); ids=b.get('user_ids',[])
            if not isinstance(h,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(name,str) or not isinstance(ids,list):self.send(400,{'error':'invalid'});c.close();return
            try:
                c.execute('insert into groups(workspace_id,handle,name,creator_id) values(?,?,?,?)',(w['id'],h,name,u['id']));gid=c.execute('select last_insert_rowid()').fetchone()[0]
                for uid in ids:
                    if c.execute('select 1 from members where workspace_id=? and user_id=?',(w['id'],uid)).fetchone():c.execute('insert or ignore into group_members values(?,?)',(gid,uid))
                c.commit(); self.send(201,{'group':{'id':gid,'handle':h,'name':name,'member_user_ids':[z['user_id'] for z in c.execute('select user_id from group_members where group_id=?',(gid,)).fetchall()]}})
            except sqlite3.IntegrityError:self.send(409,{'error':'duplicate'})
            c.close();return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='members':
            r=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            if not r:self.send(404,{'error':'not_found'}); c.close(); return
            ms=c.execute('select user_id,role from members where workspace_id=?',(r['id'],)).fetchall()
            self.send(200,{'members':[dict(x) for x in ms]}); c.close(); return
        if path=='/api/files':
            ct=self.headers.get('Content-Type','')
            if not ct.startswith('multipart/') or not hasattr(self,'_raw_body'):
                self.send(400,{'error':'invalid'});c.close();return
            from email.parser import BytesParser
            from email.policy import default
            raw=(('Content-Type: '+ct+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+self._raw_body)
            msg=BytesParser(policy=default).parsebytes(raw)
            part=next((x for x in msg.walk() if x.get_content_disposition()=='form-data' and x.get_param('name',header='content-disposition')=='file'),None)
            if part is None:self.send(400,{'error':'invalid'});c.close();return
            data=part.get_payload(decode=True) or b''
            if len(data)>10485760:self.send(413,{'error':'too_large'});c.close();return
            os.makedirs('/app/data/files',exist_ok=True)
            c.execute('insert into files(uploader_id,filename,content_type,size,created_at,path) values(?,?,?,?,?,?)',(u['id'],part.get_filename() or 'file',part.get_content_type() or 'application/octet-stream',len(data),now(),''))
            fid=c.execute('select last_insert_rowid()').fetchone()[0]; fp='/app/data/files/'+str(fid)
            open(fp,'wb').write(data);c.execute('update files set path=? where id=?',(fp,fid));c.commit()
            f=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(fid,)).fetchone()
            self.send(201,{'file':dict(f)});c.close();return
        if path=='/api/dms':
            other=b.get('user_id')
            try: other=int(other)
            except: self.send(400,{'error':'invalid'});c.close();return
            if not c.execute('select 1 from users where id=?',(other,)).fetchone():self.send(404,{'error':'not_found'});c.close();return
            if other==u['id']:self.send(400,{'error':'invalid'});c.close();return
            a,z=sorted((u['id'],other)); pair=c.execute('select channel_id from dm_pairs where user1=? and user2=?',(a,z)).fetchone()
            if pair: cid=pair['channel_id']
            else:
                c.execute('insert into channels(workspace_id,name,is_dm,is_private) values(0,?,?,1)',('dm-'+str(a)+'-'+str(z),1));cid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert into dm_pairs values(?,?,?)',(a,z,cid));c.execute('insert into channel_members values(?,?),(?,?)',(cid,a,cid,z));c.commit()
            self.send(200,{'channel_id':cid});c.close();return
        if len(parts)==4 and parts[1]=='invitations' and parts[3]=='accept':
            r=c.execute('select * from invitations where code=?',(parts[2],)).fetchone()
            if not r or r['revoked'] or r['uses']>=r['max_uses'] or (r['expires_at'] is not None and r['expires_at']<=time.time()):self.send(404,{'error':'not_found'});c.close();return
            if r['invited_user_id'] is not None and r['invited_user_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
            c.execute('insert or ignore into members values(?,?,?)',(r['workspace_id'],u['id'],'member'));c.execute('update invitations set uses=uses+1,max_uses=case when invited_user_id is not null then 1 else max_uses end where code=?',(parts[2],));c.commit();self.send(200,{'workspace_id':r['workspace_id']});c.close();return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='invitations':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:self.send(404,{'error':'not_found'});c.close();return
            if not m or m['role'] not in ('owner','admin'):self.send(403,{'error':'forbidden'});c.close();return
            try:maxu=int(b.get('max_uses',1))
            except:maxu=0
            if maxu<1:self.send(400,{'error':'invalid'});c.close();return
            target=b.get('invited_user_id')
            if target is None and b.get('invited_username'):
                q=c.execute('select id from users where username=?',(b['invited_username'],)).fetchone();target=q['id'] if q else None
            exp=time.time()+int(b['expires_in_seconds']) if b.get('expires_in_seconds') is not None else None
            code=secrets.token_urlsafe(12)
            c.execute('insert into invitations values(?,?,?,?,?,?,?,?)',(code,w['id'],u['id'],target,exp,maxu,0,0));c.commit()
            self.send(201,{'invitation':dict(c.execute('select * from invitations where code=?',(code,)).fetchone())});c.close();return
        if path=='/api/workspaces':
            slug=b.get('slug'); name=b.get('name')
            if not isinstance(slug,str) or not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:self.send(400,{'error':'invalid'});c.close();return
            try:
                c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,name,u['id']));wid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'));c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'));cid=c.execute('select last_insert_rowid()').fetchone()[0];c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
                w=c.execute('select * from workspaces where id=?',(wid,)).fetchone();ch=c.execute('select * from channels where id=?',(cid,)).fetchone();self.send(201,{'workspace':workspace(w),'general_channel':channel(ch)})
            except sqlite3.IntegrityError:self.send(409,{'error':'duplicate'})
            finally:c.close()
            return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='transfer_ownership':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            if not w:self.send(404,{'error':'not_found'});c.close();return
            actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            target_id=b.get('new_owner_id')
            target=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target_id)).fetchone()
            if not actor or actor['role']!='owner':self.send(403,{'error':'forbidden'});c.close();return
            if not target or target['role']!='admin':self.send(400,{'error':'target_must_be_admin'});c.close();return
            c.execute('update members set role=? where workspace_id=? and user_id=?',('admin',w['id'],u['id']))
            c.execute('update members set role=? where workspace_id=? and user_id=?',('owner',w['id'],target_id))
            c.execute('update workspaces set owner_id=? where id=?',(target_id,w['id']));c.commit()
            self.send(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())});c.close();return
        if len(parts)==4 and parts[1]=='messages' and parts[3]=='reactions':
            m=c.execute('select m.*,ch.is_archived,ch.is_private from messages m join channels ch on ch.id=m.channel_id where m.id=? and m.deleted=0',(parts[2],)).fetchone()
            if not m:self.send(404,{'error':'not_found'});c.close();return
            if m['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(m['channel_id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            if m['is_archived']:self.send(423,{'error':'archived'});c.close();return
            emoji=b.get('emoji')
            if not isinstance(emoji,str) or not emoji:self.send(400,{'error':'invalid'});c.close();return
            cur=c.execute('insert or ignore into reactions(message_id,user_id,emoji) values(?,?,?)',(m['id'],u['id'],emoji));c.commit()
            if cur.rowcount: append_event(c,m['channel_id'],'reaction.added',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            mm=c.execute('select * from messages where id=?',(m['id'],)).fetchone()
            self.send(200,{'reactions':msgobj(c,mm)['reactions']});c.close();return
        if len(parts)==4 and parts[1]=='messages' and parts[3]=='pin':
            m=c.execute('select m.*,ch.is_archived from messages m join channels ch on ch.id=m.channel_id where m.id=? and m.deleted=0',(parts[2],)).fetchone()
            if not m:self.send(404,{'error':'not_found'});c.close();return
            if m['is_archived']:self.send(423,{'error':'archived'});c.close();return
            ts=now();c.execute('insert or ignore into pins values(?,?,?)',(m['id'],u['id'],ts));c.commit();r=c.execute('select * from pins where message_id=?',(m['id'],)).fetchone();self.send(200,{'pin':dict(r)});c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3] in ('leave','archive','unarchive'):
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
            action=parts[3]
            if action=='leave':
                cur=c.execute('delete from channel_members where channel_id=? and user_id=?',(ch['id'],u['id']));c.commit()
                if cur.rowcount: append_event(c,ch['id'],'member.left',{'user_id':u['id']})
            else:
                if w['owner_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
                c.execute('update channels set is_archived=? where id=?',(1 if action=='archive' else 0,ch['id']));c.commit(); append_event(c,ch['id'],'channel.archived' if action=='archive' else 'channel.unarchived',{})
            self.send(200,{'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())});c.close();return
        if len(parts)==4 and parts[1]=='workspaces' and parts[3]=='channels':
            w=c.execute('select * from workspaces where slug=?',(parts[2],)).fetchone()
            if not w:self.send(404,{'error':'not_found'});c.close();return
            mem=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not mem:self.send(403,{'error':'forbidden'});c.close();return
            if mem['role']=='guest' or (bool(b.get('is_private')) and mem['role']=='member'):
                self.send(403,{'error':'forbidden'});c.close();return
            name=b.get('name'); topic=b.get('topic','')
            if not isinstance(topic,str) or len(topic)>250:self.send(400,{'error':'invalid'});c.close();return
            if not isinstance(name,str) or not re.fullmatch(r'[a-z0-9-]{1,32}',name):self.send(400,{'error':'invalid'});c.close();return
            try:
                c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],name,int(bool(b.get('is_private'))),topic))
                cid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert into channel_members values(?,?)',(cid,u['id']))
                c.commit()
                created=c.execute('select * from channels where id=?',(cid,)).fetchone()
                self.send(201,{'channel':channel(created)})
            except sqlite3.IntegrityError:
                self.send(409,{'error':'duplicate'})
            finally:c.close()
            return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='read':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            cur=c.execute('select last_read_event_id from read_states where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone()
            x=max(cur['last_read_event_id'] if cur else 0,int(b.get('last_read_event_id',0)))
            c.execute('insert into read_states(channel_id,user_id,last_read_event_id) values(?,?,?) on conflict(channel_id,user_id) do update set last_read_event_id=excluded.last_read_event_id',(ch['id'],u['id'],x));c.commit()
            self.send(200,{'read_state':readstate(c,ch,u)});c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='messages':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            if ch['is_dm'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone():self.send(403,{'error':'forbidden'});c.close();return
            body=b.get('body')
            if isinstance(body,str) and body.startswith('/') and not body.startswith('//'):
                cmd,*rest=body.split(' ',1); text=rest[0].strip() if rest else ''
                if cmd=='/me':
                    if not text:self.send(400,{'error':'invalid'});c.close();return
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd=='/topic':
                    if len(text)>250:self.send(400,{'error':'invalid'});c.close();return
                    w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
                    if not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone() and w['owner_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
                    c.execute('update channels set topic=? where id=?',(text,ch['id']));c.commit();append_event(c,ch['id'],'channel.updated',{'topic':text})
                    self.send(201,{'message':None,'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())});c.close();return
                elif cmd=='/invite':
                    name=text[1:] if text.startswith('@') else text
                    x=c.execute('select * from users where username=?',(name,)).fetchone()
                    if not x:self.send(404,{'error':'not_found'});c.close();return
                    c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],x['id']));c.commit()
                    self.send(201,{'message':None,'invited_user':userobj(x)});c.close();return
                elif cmd in ('/archive','/unarchive'):
                    w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
                    if w['owner_id']!=u['id']:self.send(403,{'error':'forbidden'});c.close();return
                    val=1 if cmd=='/archive' else 0
                    c.execute('update channels set is_archived=? where id=?',(val,ch['id']));c.commit();append_event(c,ch['id'],'channel.archived' if val else 'channel.unarchived',{})
                    self.send(201,{'message':None,'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())});c.close();return
                else:
                    self.send(400,{'error':'invalid'});c.close();return
            if ch['is_archived']:self.send(423,{'error':'archived'});c.close();return
            if not isinstance(body,str) or not body.strip():self.send(400,{'error':'invalid'});c.close();return
            parent=b.get('parent_id')
            if parent is not None:
                pr=c.execute('select * from messages where id=? and deleted=0',(parent,)).fetchone()
                if not pr or pr['channel_id']!=ch['id']:self.send(400,{'error':'invalid_parent'});c.close();return
            fids=b.get('file_ids',[])
            if not isinstance(fids,list):self.send(400,{'error':'invalid'});c.close();return
            for fid in fids:
                f=c.execute('select 1 from files where id=? and uploader_id=?',(fid,u['id'])).fetchone()
                used=c.execute('select 1 from message_files where file_id=?',(fid,)).fetchone()
                if not f or used:self.send(400,{'error':'invalid'});c.close();return
            ts=now(); men=mentions_for(c,ch,u,body); c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,mentions) values(?,?,?,?,?,?)',(ch['id'],u['id'],body,parent,ts,json.dumps(men)));mid=c.execute('select last_insert_rowid()').fetchone()[0]; [c.execute('insert into message_files values(?,?)',(mid,int(fid))) for fid in fids]; c.commit(); mo=msgobj(c,c.execute('select * from messages where id=?',(mid,)).fetchone()); append_event(c,ch['id'],'message.reply' if parent is not None else 'message.created',mo)
            self.send(201,{'message':mo});c.close();return
        if len(parts)==4 and parts[1]=='channels' and parts[3]=='join':
            ch=c.execute('select * from channels where id=?',(parts[2],)).fetchone()
            if not ch:self.send(404,{'error':'not_found'});c.close();return
            w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
            m=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if m and m['role']=='guest':
                self.send(403,{'error':'forbidden'});c.close();return
            if ch['is_private'] and not m:
                self.send(403,{'error':'forbidden'});c.close();return
            if not m and w['join_mode']=='invite_only':
                self.send(403,{'error':'forbidden'});c.close();return
            before=c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone(); c.execute('insert or ignore into members values(?,?,?)',(w['id'],u['id'],'member'));c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.commit();
            if not before: append_event(c,ch['id'],'member.joined',{'user_id':u['id']})
            self.send(200,{'channel':channel(ch)});c.close();return
        c.close();self.send(404,{'error':'not_found'})

IRC_NICKS=set()
IRC_CLIENTS={}
IRC_SOURCES={}
IRC_LOCK=threading.Lock()
def irc_line(c,text):
    try: c.sendall((text+'\r\n').encode())
    except: pass
def irc_channel(c,name):
    if not name.startswith('#') or '/' not in name[1:]: return None
    slug,cn=name[1:].split('/',1)
    return c.execute('select ch.*,w.slug from channels ch join workspaces w on w.id=ch.workspace_id where w.slug=? and ch.name=?',(slug,cn)).fetchone()
def irc_client(sock,addr):
    sock.settimeout(0.5); token=None; user=None; nick=None; user_seen=False; registered=False
    joined={}; seen={}; buf=b''
    def welcome():
        nonlocal registered
        if token and user_seen and user and nick and not registered:
            registered=True
            for num,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')]:
                irc_line(sock,':huddle '+num+' '+nick+' :'+text)
    try:
        while True:
            c=conn()
            for cid in list(joined):
                rows=c.execute('select event_id,kind,payload from events where channel_id=? and event_id>? order by event_id',(cid,seen.get(cid,0))).fetchall()
                for r in rows:
                    seen[cid]=r['event_id']
                    if r['kind']!='message.created': continue
                    mo=json.loads(r['payload']); au=mo.get('author') or {}
                    source=IRC_SOURCES.get((cid,r['event_id']))
                    if source is sock: continue
                    ch=c.execute('select ch.name,w.slug from channels ch join workspaces w on w.id=ch.workspace_id where ch.id=?',(cid,)).fetchone()
                    if ch: irc_line(sock,':'+au.get('username','user')+'!'+au.get('username','user')+'@localhost PRIVMSG #'+ch['slug']+'/'+ch['name']+' :'+mo.get('body',''))
            c.close()
            try:
                data=sock.recv(4096)
                if data: buf+=data
                else: break
            except socket.timeout: data=None
            while b'\n' in buf:
                raw,buf=buf.split(b'\n',1); line=raw.rstrip(b'\r').decode('utf-8','replace')
                if not line: continue
                bits=line.split(' ',1); cmd=bits[0].upper(); rest=bits[1] if len(bits)>1 else ''
                if cmd=='PASS':
                    val=rest[1:] if rest.startswith(':') else rest
                    if auth('Bearer '+val): token=val
                    else: irc_line(sock,':huddle 464 * :Password incorrect')
                    welcome()
                elif cmd=='NICK':
                    nn=rest.split()[0] if rest else ''
                    if not nn: continue
                    with IRC_LOCK:
                        if nn.lower() in {x.lower() for x in IRC_NICKS if x!=nick}:
                            irc_line(sock,':huddle 433 * '+nn+' :Nickname is already in use'); continue
                        if nick: IRC_NICKS.discard(nick)
                        nick=nn; IRC_NICKS.add(nn)
                    welcome()
                elif cmd=='USER':
                    user_seen=True
                    if not token: irc_line(sock,':huddle 464 '+(nick or '*')+' :Password required')
                    else: user=auth('Bearer '+token); welcome()
                elif cmd=='PING':
                    x=rest[1:] if rest.startswith(':') else rest; irc_line(sock,':huddle PONG huddle :'+x)
                elif cmd=='QUIT': return
                elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE','PONG'): pass
                elif cmd=='JOIN':
                    if not registered: irc_line(sock,':huddle 451 * :You have not registered'); continue
                    name=rest.split()[0] if rest else ''; c=conn(); ch=irc_channel(c,name)
                    if not ch: irc_line(sock,':huddle 403 '+(nick or '*')+' '+name+' :No such channel'); c.close(); continue
                    if not c.execute('select 1 from members where workspace_id=? and user_id=?',(ch['workspace_id'],user['id'])).fetchone():
                        c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],user['id'],'member'))
                    c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],user['id']));c.commit(); c.close()
                    joined[ch['id']]=name; seen.setdefault(ch['id'],0)
                    with IRC_LOCK: IRC_CLIENTS.setdefault(ch['id'],set()).add(sock)
                    pref=':'+nick+'!'+user['username']+'@localhost'
                    irc_line(sock,pref+' JOIN '+name)
                    cc=conn(); ns=[x['username'] for x in cc.execute('select u.username from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(ch['id'],)).fetchall()]; cc.close()
                    irc_line(sock,':huddle 353 '+nick+' = '+name+' :'+(' '.join(ns)))
                    irc_line(sock,':huddle 366 '+nick+' '+name+' :End of /NAMES list.')
                elif cmd=='PRIVMSG':
                    if not registered: irc_line(sock,':huddle 451 * :You have not registered'); continue
                    q=rest.split(' ',1); name=q[0] if q else ''; body=q[1][1:] if len(q)>1 and q[1].startswith(':') else (q[1] if len(q)>1 else '')
                    c=conn(); ch=irc_channel(c,name)
                    if not ch or ch['id'] not in joined: irc_line(sock,':huddle 403 '+nick+' '+name+' :No such channel'); c.close(); continue
                    ts=now(); c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,mentions) values(?,?,?,?,?,?)',(ch['id'],user['id'],body,None,ts,'[]')); mid=c.execute('select last_insert_rowid()').fetchone()[0]; c.commit()
                    mo=msgobj(c,c.execute('select * from messages where id=?',(mid,)).fetchone()); eid=append_event(c,ch['id'],'message.created',mo); c.close(); IRC_SOURCES[(ch['id'],eid)]=sock
                else: irc_line(sock,':huddle 421 '+(nick or '*')+' '+cmd+' :Unknown command')
    except Exception: pass
    finally:
        with IRC_LOCK:
            if nick: IRC_NICKS.discard(nick)
            for cid in joined:
                IRC_CLIENTS.get(cid,set()).discard(sock)
        try: sock.close()
        except: pass

def irc_main():
    srv=socket.socket(socket.AF_INET,socket.SOCK_STREAM); srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); srv.bind(('0.0.0.0',6667)); srv.listen(100)
    while True:
        sock,addr=srv.accept(); threading.Thread(target=irc_client,args=(sock,addr),daemon=True).start()

if __name__=='__main__':
    init()
    if len(sys.argv)>1 and sys.argv[1]=='irc': irc_main()
    else:
        port=int(sys.argv[1]); ThreadingHTTPServer(('127.0.0.1',port),Handler).serve_forever()

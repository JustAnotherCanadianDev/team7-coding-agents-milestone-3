import os, re, socket, json, uuid, sqlite3, hashlib, secrets, threading, mimetypes, fcntl, base64, struct, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from socketserver import ThreadingTCPServer, StreamRequestHandler

DB='/app/data/huddle.db'
os.makedirs('/app/data/files', exist_ok=True)
db_lock=threading.RLock()

def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def uid(prefix=''):
    return prefix+secrets.token_hex(10)
def conn():
    c=sqlite3.connect(DB, timeout=2, check_same_thread=False); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=30000'); return c
def init():
    with db_lock:
        c=conn()
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,created_at TEXT);
        CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id TEXT);
        CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id TEXT,join_mode TEXT);
        CREATE TABLE IF NOT EXISTS members(workspace_id TEXT,user_id TEXT,role TEXT,PRIMARY KEY(workspace_id,user_id));
        CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY,workspace_id TEXT,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,seq INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
        CREATE TABLE IF NOT EXISTS channel_members(channel_id TEXT,user_id TEXT,PRIMARY KEY(channel_id,user_id));
        CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,channel_id TEXT,author_id TEXT,body TEXT,parent_id TEXT,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
        CREATE TABLE IF NOT EXISTS reactions(message_id TEXT,user_id TEXT,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
        CREATE TABLE IF NOT EXISTS pins(message_id TEXT PRIMARY KEY,user_id TEXT,pinned_at TEXT);
        CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id TEXT,invited_user_id TEXT,created_by TEXT,expires_at TEXT,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,uploader_id TEXT,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT);
        '''); c.commit(); c.close()
init()

def userobj(r):
    return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''}
def getuser(uid):
    c=conn(); r=c.execute('select * from users where id=?',(uid,)).fetchone(); c.close(); return r
def _reply_count(mid):
    c=conn(); n=c.execute('select count(*) from messages where parent_id=? and deleted=0',(mid,)).fetchone()[0]; c.close(); return n
def msgobj(r):
    c=conn(); u=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
    rr=c.execute('select emoji,count(*) n,group_concat(user_id) ids from reactions where message_id=? group by emoji',(r['id'],)).fetchall()
    fs=[]; c.close()
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':_reply_count(r['id']),'created_at':r['created_at'],'edited_at':r['edited_at'],'files':fs,'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':x['ids'].split(',')} for x in rr],'mentions':[],'event_id':r['event_id']}
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def sendj(self,code,obj,headers=None):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        try: self.wfile.write(b)
        except BrokenPipeError: pass
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self):
        t=self.headers.get('Authorization','')
        if not t.startswith('Bearer '): return None
        c=conn(); r=c.execute('select user_id from tokens where token=?',(t[7:],)).fetchone(); c.close()
        return getuser(r['user_id']) if r else None
    def ws_send(self,obj):
        b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
        if n<126: h=bytes([129,n])
        elif n<65536: h=bytes([129,126])+struct.pack('!H',n)
        else: h=bytes([129,127])+struct.pack('!Q',n)
        self.wfile.write(h+b); self.wfile.flush()
    def ws_read(self,timeout=0.5):
        self.connection.settimeout(timeout)
        def exact(n):
            out=b''
            while len(out)<n:
                z=self.connection.recv(n-len(out))
                if not z: return b''
                out+=z
            return out
        try:
            h=exact(2)
            if len(h)<2:return None
            masked=h[1]&128; n=h[1]&127
            if n==126:n=struct.unpack('!H',exact(2))[0]
            elif n==127:n=struct.unpack('!Q',exact(8))[0]
            key=exact(4) if masked else b''
            b=exact(n)
            if masked:b=bytes(x^key[i%4] for i,x in enumerate(b))
            return json.loads(b.decode()) if b else None
        except (TimeoutError, socket.timeout, OSError, ValueError):
            return None
    def websocket(self,q):
        tok=q.get('token',[''])[0]; c=conn(); r=c.execute('select user_id from tokens where token=?',(tok.removeprefix('Bearer '),)).fetchone(); c.close()
        if not r: self.send_response(401); self.end_headers(); return
        key=self.headers.get('Sec-WebSocket-Key','')
        import hashlib as _h
        accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
        sub=None; last=0
        while True:
            x=self.ws_read(.15)
            if x:
                if x.get('type') in ('subscribe','resume'):
                    sub=str(x.get('channel_id')); requested=int(x.get('since_event_id',0)); mode=x.get('type'); c=conn(); head=c.execute('select seq from channels where id=?',(sub,)).fetchone(); c.close()
                    last=requested if mode=='resume' else (head['seq'] if head else 0)
                    if mode=='subscribe':
                        self.ws_send({'type':'subscribed','channel_id':sub,'head_event_id':head['seq'] if head else 0})
                    else:
                        c=conn(); rows=c.execute('select * from messages where channel_id=? and event_id>? and deleted=0 order by event_id',(sub,last)).fetchall(); c.close()
                        for z in rows:
                            self.ws_send({'type':'message.reply' if z['parent_id'] else 'message.created','event_id':z['event_id'],'channel_id':sub,'message':msgobj(z)}); last=z['event_id']
                        self.ws_send({'type':'resumed','channel_id':sub,'head_event_id':head['seq'] if head else 0})
                    continue
            if sub:
                c=conn(); rows=c.execute('select * from messages where channel_id=? and event_id>? and deleted=0 order by event_id',(sub,last)).fetchall(); c.close()
                for z in rows:
                    self.ws_send({'type':'message.reply' if z['parent_id'] else 'message.created','event_id':z['event_id'],'channel_id':sub,'message':msgobj(z)}); last=z['event_id']
            time.sleep(.05)
    def do_GET(self):
        p=urlparse(self.path); path=p.path; q=parse_qs(p.query)
        if path=='/api/ws':
            return self.websocket(q)
        if path=='/api/health': return self.sendj(200,{'status':'ok','node_id':int(os.getenv('NODE_ID','0'))})
        if path=='/' or path=='/index.html': return self.page()
        u=self.auth()
        if path=='/api/auth/me':
            return self.sendj(200,{'user':userobj(u)}) if u else self.sendj(401,{'error':'unauthorized'})
        if path=='/api/workspaces':
            if not u: return self.sendj(401,{'error':'unauthorized'})
            c=conn(); rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(u['id'],)).fetchall(); c.close()
            return self.sendj(200,{'workspaces':[dict(x) for x in rows]})
        m=re.match(r'/api/workspaces/([^/]+)$',path)
        if m:
            c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            cs=c.execute('select * from channels where workspace_id=? and is_archived=0',(w['id'],)).fetchall(); c.close()
            return self.sendj(200,{'workspace':dict(w),'channels':[dict(x) for x in cs],'read_state':{}})
        m=re.match(r'/api/channels/([^/]+)/pins$',path)
        if m:
            c=conn(); rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(m.group(1),)).fetchall(); c.close()
            return self.sendj(200,{'pins':[{'message':msgobj(x),'pinned_by':x['user_id'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
        m=re.match(r'/api/channels/([^/]+)/messages$',path)
        if m:
            try:
                lim=int(q.get('limit',['50'])[0])
                if lim<1 or lim>200: return self.sendj(400,{'error':'invalid limit'})
                import base64 as _b64
                cur=q.get('cursor',[None])[0]; boundary=None
                if cur:
                    try:
                        raw=_b64.urlsafe_b64decode(cur.encode()+b'='*((4-len(cur)%4)%4)).decode()
                        boundary=json.loads(raw)
                        if not isinstance(boundary,list) or len(boundary)!=2: raise ValueError()
                    except Exception: return self.sendj(400,{'error':'invalid cursor'})
                c=conn()
                if boundary:
                    rows=c.execute('select * from messages where channel_id=? and deleted=0 and (created_at<? or (created_at=? and id<?)) order by created_at desc,id desc limit ?',(m.group(1),boundary[0],boundary[0],boundary[1],lim+1)).fetchall()
                else:
                    rows=c.execute('select * from messages where channel_id=? and deleted=0 order by created_at desc,id desc limit ?',(m.group(1),lim+1)).fetchall()
                c.close(); more=len(rows)>lim; rows=rows[:lim]
                nxt=None
                if more and rows:
                    nxt=_b64.urlsafe_b64encode(json.dumps([rows[-1]['created_at'],rows[-1]['id']],separators=(',',':')).encode()).decode().rstrip('=')
                return self.sendj(200,{'messages':[msgobj(x) for x in rows],'next_cursor':nxt})
            except (ValueError,TypeError): return self.sendj(400,{'error':'invalid pagination'})
        m=re.match(r'/api/messages/([^/]+)/replies$',path)
        if m:
            c=conn(); rows=c.execute('select * from messages where parent_id=? and deleted=0 order by created_at',(m.group(1),)).fetchall(); c.close()
            return self.sendj(200,{'replies':[msgobj(x) for x in rows],'next_cursor':None})
        m=re.match(r'/api/workspaces/([^/]+)/members$',path)
        if m:
            c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            mem=c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall(); c.close()
            return self.sendj(200,{'members':[{'user_id':x['user_id'],'role':x['role']} for x in mem]})
        m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
        if m:
            c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not role or role['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            rows=c.execute('select * from invitations where workspace_id=?',(w['id'],)).fetchall(); c.close()
            return self.sendj(200,{'invitations':[dict(x) for x in rows]})
        m=re.match(r'/api/files/([^/]+)/download$',path)
        if m:
            c=conn(); f=c.execute('select * from files where id=?',(m.group(1),)).fetchone(); c.close()
            if not f: return self.sendj(404,{})
            try: b=open('/app/data/files/'+f['id'],'rb').read()
            except FileNotFoundError: return self.sendj(404,{})
            self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        m=re.match(r'/api/files/([^/]+)$',path)
        if m:
            c=conn(); f=c.execute('select * from files where id=?',(m.group(1),)).fetchone(); c.close()
            return self.sendj(200,{'file':dict(f)}) if f else self.sendj(404,{})
        m=re.match(r'/api/users/([^/]+)$',path)
        if m:
            x=getuser(m.group(1)); return self.sendj(200,{'user':userobj(x)}) if x else self.sendj(404,{})
        return self.sendj(404,{'error':'not_found'})
    def do_POST(self):
        p=urlparse(self.path); path=p.path
        u=self.auth() if path=='/api/files' else None
        if path=='/api/files':
            if not u: return self.sendj(401,{})
            n=int(self.headers.get('Content-Length','0'))
            raw=self.rfile.read(n); ct=self.headers.get('Content-Type','')
            mm=re.search(r'boundary=([^;]+)',ct)
            if not mm: return self.sendj(400,{'error':'multipart required'})
            boundary=('--'+mm.group(1).strip('"')).encode()
            part=next((x for x in raw.split(boundary) if b'filename=' in x),None)
            if not part: return self.sendj(400,{'error':'file required'})
            head,body=part.split(bytes([13,10,13,10]),1); body=body.rstrip(bytes([13,10,45]))
            fm=re.search(br'filename="([^"]+)"',head); filename=(fm.group(1).decode(errors='replace') if fm else 'upload')
            if len(body)>10*1024*1024: return self.sendj(413,{})
            typ=(re.search(br'Content-Type: ([^\\r\
]+)',head) or [None,b'application/octet-stream'])[1].decode()
            fid=uid('f_'); open('/app/data/files/'+fid,'wb').write(body); rec={'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':typ,'size':len(body),'created_at':now()}
            c=conn(); c.execute('insert into files values(?,?,?,?,?,?)',tuple(rec.values())); c.commit(); c.close(); return self.sendj(201,{'file':rec})
        data=self.body()
        if path=='/api/auth/register':
            un=data.get('username',''); pw=data.get('password','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.sendj(400,{'error':'invalid registration'})
            with db_lock:
                c=conn()
                if c.execute('select 1 from users where username=?',(un,)).fetchone(): c.close();return self.sendj(409,{'error':'duplicate'})
                i=uid('u_'); c.execute('insert into users values(?,?,?,?,?)',(i,un,hashlib.sha256(pw.encode()).hexdigest(),data.get('display_name') or un,now()))
                t=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(t,i,));c.commit();r=c.execute('select * from users where id=?',(i,)).fetchone();c.close()
            return self.sendj(201,{'user':userobj(r),'token':t})
        if path=='/api/auth/login':
            c=conn();r=c.execute('select * from users where username=? and password=?',(data.get('username'),hashlib.sha256(data.get('password','').encode()).hexdigest())).fetchone()
            if not r:c.close();return self.sendj(401,{'error':'invalid credentials'})
            t=secrets.token_urlsafe(24)
            with db_lock:
                c.execute('insert into tokens values(?,?)',(t,r['id'])); c.commit()
            c.close(); return self.sendj(200,{'user':userobj(r),'token':t})
        u=self.auth()
        if not u:return self.sendj(401,{'error':'unauthorized'})
        m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
        if m:
            c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w: c.close(); return self.sendj(404,{})
            if not role or role['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            code=secrets.token_urlsafe(12); inv={'code':code,'workspace_id':w['id'],'invited_user_id':data.get('invited_user_id'),'created_by':u['id'],'expires_at':None,'max_uses':int(data.get('max_uses',1)),'uses':0}
            c.execute('insert into invitations values(?,?,?,?,?,?,?)',tuple(inv.values())); c.commit(); c.close()
            return self.sendj(201,{'invitation':inv})
        m=re.match(r'/api/messages/([^/]+)/reactions$',path)
        if m:
            emoji=data.get('emoji','')
            if not emoji: return self.sendj(400,{'error':'emoji required'})
            c=conn(); r=c.execute('select * from messages where id=? and deleted=0',(m.group(1),)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),u['id'],emoji)); c.commit()
            rows=c.execute('select emoji,count(*) n,group_concat(user_id) ids from reactions where message_id=? group by emoji',(m.group(1),)).fetchall(); c.close()
            return self.sendj(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':x['ids'].split(',')} for x in rows]})
        m=re.match(r'/api/invitations/([^/]+)/accept$',path)
        if m:
            c=conn(); inv=c.execute('select * from invitations where code=?',(m.group(1),)).fetchone()
            if not inv or inv['uses']>=inv['max_uses'] or (inv['invited_user_id'] and inv['invited_user_id']!=u['id']): c.close(); return self.sendj(404,{})
            c.execute('insert or ignore into members values(?,?,?)',(inv['workspace_id'],u['id'],'member')); c.execute('update invitations set uses=uses+1 where code=?',(m.group(1),)); c.commit(); c.close()
            return self.sendj(200,{'workspace_id':inv['workspace_id'],'accepted':True})
        m=re.match(r'/api/messages/([^/]+)/pin$',path)
        if m:
            c=conn(); r=c.execute('select m.*,c.workspace_id from messages m join channels c on c.id=m.channel_id where m.id=?',(m.group(1),)).fetchone()
            if not r: c.close(); return self.sendj(404,{})
            ts=now(); c.execute('insert or ignore into pins values(?,?,?)',(m.group(1),u['id'],ts)); c.commit(); c.close()
            return self.sendj(200,{'pin':{'message_id':m.group(1),'pinned_by':u['id'],'pinned_at':ts}})
        m=re.match(r'/api/channels/([^/]+)/(archive|unarchive)$',path)
        if m:
            c=conn(); ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch: c.close(); return self.sendj(404,{})
            role=c.execute('select role from members where workspace_id=? and user_id=?',(ch['workspace_id'],u['id'])).fetchone()
            if not role or role['role']!='owner': c.close(); return self.sendj(403,{})
            val=1 if m.group(2)=='archive' else 0; c.execute('update channels set is_archived=? where id=?',(val,ch['id'])); c.commit(); ch=c.execute('select * from channels where id=?',(ch['id'],)).fetchone(); c.close()
            return self.sendj(200,{'channel':dict(ch)})
        if path=='/api/workspaces':
            slug=data.get('slug',''); name=data.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.sendj(400,{'error':'invalid'})
            with db_lock:
                c=conn()
                if c.execute('select 1 from workspaces where slug=?',(slug,)).fetchone():c.close();return self.sendj(409,{'error':'duplicate'})
                wid=uid('w_'); cid=uid('c_');c.execute('insert into workspaces values(?,?,?,?,?)',(wid,slug,name,u['id'],'open'));c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'));c.execute('insert into channels values(?,?,?,?,?,?,?,?)',(cid,wid,'general',0,0,'',0,0));c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit();c.close()
            return self.sendj(201,{'workspace':{'id':wid,'slug':slug,'name':name,'owner_id':u['id'],'join_mode':'open'},'general_channel':{'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False}})
        m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
        if m:
            c=conn();w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); mem=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
            if not w:return c.close() or self.sendj(404,{})
            if not mem or (data.get('is_private') and mem['role'] not in ('owner','admin')):c.close();return self.sendj(403,{})
            name=data.get('name',''); 
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):c.close();return self.sendj(400,{})
            if c.execute('select 1 from channels where workspace_id=? and name=?',(w['id'],name)).fetchone():c.close();return self.sendj(409,{})
            cid=uid('c_');c.execute('insert into channels values(?,?,?,?,?,?,?,?)',(cid,w['id'],name,int(bool(data.get('is_private'))),0,data.get('topic',''),0,0));c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit();r=c.execute('select * from channels where id=?',(cid,)).fetchone();c.close();return self.sendj(201,{'channel':dict(r)})
        m=re.match(r'/api/channels/([^/]+)/join$',path)
        if m:
            c=conn();ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:c.close();return self.sendj(404,{})
            c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],u['id'],'member'));c.commit();c.close();return self.sendj(200,{'joined':True})
        m=re.match(r'/api/channels/([^/]+)/messages$',path)
        if m:
            c=conn();ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
            if not ch:c.close();return self.sendj(404,{})
            if ch['is_archived']:
                c.close(); return self.sendj(423,{'error':'channel archived'})
            if not data.get('body','').strip():c.close();return self.sendj(400,{'error':'empty'})
            ev=ch['seq']+1; mid=uid('m_'); ts=now();c.execute('update channels set seq=? where id=?',(ev,ch['id']));c.execute('insert into messages values(?,?,?,?,?,?,?,?,?)',(mid,ch['id'],u['id'],data['body'],data.get('parent_id'),ts,None,0,ev));c.commit();r=c.execute('select * from messages where id=?',(mid,)).fetchone();c.close();return self.sendj(201,{'message':msgobj(r)})
        return self.sendj(404,{})
    def do_PATCH(self):
        u=self.auth()
        if not u:return self.sendj(401,{})
        m=re.match(r'/api/workspaces/([^/]+)/members/([^/]+)$',self.path)
        if m:
            d=self.body(); c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],m.group(2))).fetchone()
            role=d.get('role')
            if not target: c.close(); return self.sendj(404,{})
            if role not in ('owner','admin','member','guest') or role=='owner' or not actor or actor['role'] not in ('owner','admin') or (actor['role']=='admin' and target['role']=='admin'): c.close(); return self.sendj(400 if role=='owner' or role not in ('owner','admin','member','guest') else 403,{})
            c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],m.group(2))); c.commit(); c.close()
            return self.sendj(200,{'member':{'user_id':m.group(2),'role':role,'workspace_id':w['id']}})
        m=re.match(r'/api/workspaces/([^/]+)$',self.path)
        if m:
            d=self.body(); c=conn(); w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w: c.close(); return self.sendj(404,{})
            mem=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
            if not mem or mem['role'] not in ('owner','admin'): c.close(); return self.sendj(403,{})
            c.execute('update workspaces set name=coalesce(?,name),join_mode=coalesce(?,join_mode) where id=?',(d.get('name'),d.get('join_mode'),w['id'])); c.commit(); w=c.execute('select * from workspaces where id=?',(w['id'],)).fetchone(); c.close()
            return self.sendj(200,{'workspace':dict(w)})
        m=re.match(r'/api/messages/([^/]+)$',self.path)
        if m:
            d=self.body();c=conn();r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
            if not r:c.close();return self.sendj(404,{})
            if r['deleted']:c.close();return self.sendj(409,{'error':'message deleted'})
            if r['author_id']!=u['id']:c.close();return self.sendj(403,{})
            c.execute('update messages set body=?,edited_at=? where id=?',(d.get('body',''),now(),m.group(1)));c.commit();r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone();c.close();return self.sendj(200,{'message':msgobj(r)})
        return self.sendj(404,{})
    def do_DELETE(self):
        u=self.auth();m=re.match(r'/api/messages/([^/]+)$',self.path)
        if not u:return self.sendj(401,{})
        pm=re.match(r'/api/messages/([^/]+)/pin$',self.path)
        if pm:
            c=conn(); c.execute('delete from pins where message_id=?',(pm.group(1),)); c.commit(); c.close()
            return self.sendj(200,{'unpinned':True})
        if m:
            c=conn();c.execute('update messages set deleted=1 where id=? and author_id=?',(m.group(1),u['id']));c.commit();c.close();return self.sendj(200,{'deleted':True})
        return self.sendj(404,{})
    def page(self):
        html='''<!doctype html><html><head><title>Huddle</title><style>body{margin:0;font:14px Arial;color:#222}header{background:#4a154b;color:white;padding:16px}.layout{display:flex;height:calc(100vh - 52px)}aside{width:240px;background:#3f0e40;color:white;padding:12px}main{flex:1;padding:24px}.btn,button{background:#007a5a;color:#fff;border:0;padding:9px 14px;border-radius:3px}input{padding:9px;margin:4px}.msg{padding:10px;border-bottom:1px solid #eee}.hidden{display:none}</style></head><body><header><b>Huddle</b></header><div class=layout><aside><div id=current-user data-testid="current-user"></div><button id=logout-btn data-testid="logout-btn" data-button-role="danger" class=btn>Logout</button><div id=workspace-header data-testid="workspace-header"></div><div id=channel-list data-testid="channel-list"></div><div id=dms-list data-testid="dms-list"></div><button id=new-channel-btn data-testid="new-channel-btn" data-button-role="secondary">New channel</button></aside><main><div id=workspace-create-form data-testid="workspace-create-form" class="hidden"><input name=slug><input name=name><button data-testid="workspace-general-submit" data-button-role="primary">Create workspace</button></div><div id=create-channel-modal class="hidden"><form id=create-channel-form data-testid="create-channel-form"><input name=name><input id=create-channel-private data-testid="create-channel-private" type=checkbox><button id=create-channel-submit data-testid="create-channel-submit" data-button-role="primary">Create</button><button id=create-channel-cancel data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form></div><div id=channel-settings-modal class="hidden"><h3 data-testid="channel-settings-title"></h3><button id=channel-settings-close data-testid="channel-settings-close" data-button-role="secondary">Close</button></div><div id=workspace-settings-modal class="hidden"><button id=workspace-settings-close data-testid="workspace-settings-close" data-button-role="secondary">Close</button></div><section id=auth><form id=auth-form data-testid="auth-form"><h2>Sign in</h2><input name=username placeholder=username required><input name=password type=password placeholder=password required><button id=auth-submit data-testid="auth-submit">Sign in</button><a href=# id=auth-toggle data-testid="auth-toggle">Register</a><div id=auth-error></div></form></section><section id=app class=hidden>
<h2 id=channel-title data-testid="channel-title">#general</h2><div id=channel-topic data-testid="channel-topic"></div>
<div id=message-list data-testid="message-list"></div>
<form id=send><input id=message-input data-testid="message-input" name="body"><button id=send-btn data-testid="send-btn" data-button-role="primary">Send</button></form>
<aside id=thread-panel data-testid="thread-panel" class="hidden"><button id=close-thread data-testid="close-thread">Close</button><h3>Thread</h3><div id=thread-messages></div><form id=thread-form><input id=thread-input data-testid="thread-input"><button id=thread-send data-testid="thread-send">Reply</button></form></aside>
<div id=emoji-picker data-testid="emoji-picker" class="hidden"><button class=emoji-option data-testid="emoji-option">👍</button><button class=emoji-option data-testid="emoji-option">❤️</button><button class=emoji-option data-testid="emoji-option">🎉</button></div>
</section></main></div><script>
const auth=document.getElementById('auth'), app=document.getElementById('app'), authForm=document.getElementById('auth-form'), authSubmit=document.getElementById('auth-submit'), authToggle=document.getElementById('auth-toggle'), authError=document.getElementById('auth-error'), channelList=document.getElementById('channel-list'), channelTitle=document.getElementById('channel-title'), messageList=document.getElementById('message-list'), messageInput=document.getElementById('message-input'), sendBtn=document.getElementById('send-btn'), send=document.getElementById('send'), logoutBtn=document.getElementById('logout-btn'), threadPanel=document.getElementById('thread-panel'), threadMessages=document.getElementById('thread-messages'), threadInput=document.getElementById('thread-input'), threadSend=document.getElementById('thread-send'), closeThread=document.getElementById('close-thread'), emojiPicker=document.getElementById('emoji-picker');
const api=(p,o={})=>fetch('/api'+p,{...o,headers:{'Content-Type':'application/json',Authorization:'Bearer '+localStorage.getItem('huddle.token')}}).then(r=>r.json());
let cid;function show(){auth.classList.add('hidden');app.classList.remove('hidden');api('/workspaces').then(x=>{if(x.workspaces&&x.workspaces[0])loadw(x.workspaces[0].slug);else{channelList.innerHTML='<div class=empty-state>Create or join a workspace</div>';messageList.innerHTML='<div class=empty-state>No messages yet</div>'}})}
function loadw(s){api('/workspaces/'+s).then(x=>{let cs=x.channels||[];channelList.innerHTML=cs.map(c=>`<div data-testid="channel-entry" data-channel-id="${c.id}" data-channel-name="${c.name}" onclick="loadc('${c.id}','${c.name}')">#${c.name}</div>`).join('')||'<div class=empty-state>No channels yet</div>';if(cs[0])loadc(cs[0].id,cs[0].name);else messageList.innerHTML='<div class=empty-state>No messages yet</div>'})}
function loadc(i,n){cid=i;channelTitle.textContent='#'+n;api('/channels/'+i+'/messages').then(x=>messageList.innerHTML=(x.messages||[]).reverse().map(m=>`<div class=msg data-testid="message"><b>${m.author.display_name}</b> <span data-testid="message-body">${m.body}</span> <button data-testid="open-thread-btn" onclick="openThread('${m.id}')">${m.reply_count||0} replies</button> <button data-testid="reaction-button" onclick="emojiPicker.classList.toggle('hidden')">😊</button></div>`).join('')||'<div class=empty-state>No messages yet</div>')}
function openThread(id){threadPanel.classList.remove('hidden');threadPanel.dataset.parent=id;api('/messages/'+id+'/replies').then(x=>threadMessages.innerHTML=x.replies.map(m=>'<div>'+m.body+'</div>').join(''))}
let registerMode=false;authToggle.onclick=e=>{e.preventDefault();registerMode=!registerMode;authForm.querySelector('h2').textContent=registerMode?'Create account':'Sign in';authSubmit.textContent=registerMode?'Register':'Sign in'};
authForm.onsubmit=e=>{e.preventDefault();let d=Object.fromEntries(new FormData(authForm));api(registerMode?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify(d)}).then(x=>{if(x.token){localStorage.setItem('huddle.token',x.token);show()}else{let z=document.getElementById('auth-error')||document.createElement('div');z.id='auth-error';z.textContent=x.error||'Invalid input';z.style.color='red';authForm.appendChild(z)}})};send.onsubmit=e=>{e.preventDefault();api('/channels/'+cid+'/messages',{method:'POST',body:JSON.stringify({body:messageInput.value})}).then(()=>{messageInput.value='';loadc(cid,channelTitle.textContent.slice(1))})};closeThread.onclick=()=>threadPanel.classList.add('hidden');threadSend.onclick=e=>{e.preventDefault();api('/channels/'+cid+'/messages',{method:'POST',body:JSON.stringify({body:threadInput.value,parent_id:threadPanel.dataset.parent})}).then(()=>openThread(threadPanel.dataset.parent))};logoutBtn.onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};if(localStorage.getItem('huddle.token'))show();
</script></body></html>'''
        b=html.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
def http():
    init();port=int(os.getenv('PORT','8000'));ThreadingHTTPServer(('0.0.0.0',port),H).serve_forever()
class IRC(StreamRequestHandler):
    def handle(self):
        crlf=bytes([13,10])
        for line in self.rfile:
            s=line.decode(errors='ignore').strip(); parts=s.split()
            if not parts: continue
            if parts[0].upper()=='PING':
                payload=s.split(':',1)[1] if ':' in s else (parts[1] if len(parts)>1 else 'huddle')
                self.wfile.write(b':huddle PONG huddle :'+payload.encode()+crlf)
            elif parts[0].upper()=='QUIT':
                break
            elif parts[0].upper()=='NICK':
                self.nick=parts[1]
            elif parts[0].upper()=='USER':
                nick=getattr(self,'nick','user').encode()
                for code,text in [(b'001',b'Welcome'),(b'002',b'Your host is huddle'),(b'003',b'Server created'),(b'004',b'huddle 1.0 oiwsz biklmnop'),(b'005',b'CHANTYPES=# NETWORK=huddle'),(b'422',b'MOTD File is missing')]:
                    self.wfile.write(b':huddle '+code+b' '+nick+b' :'+text+crlf)

def irc():ThreadingTCPServer(('0.0.0.0',6667),IRC).serve_forever()
if __name__=='__main__':
    if os.getenv('IRC')=='1':irc()
    else:http()

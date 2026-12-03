import os, re, json, sqlite3, hashlib, secrets, time, base64, traceback, socket
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
from email.parser import BytesParser
from email.policy import default
DB='/app/data/huddle.db'
PORT=int(os.environ.get('PORT','8000'))
NODE=PORT-8000
def db():
    c=sqlite3.connect(DB,timeout=5); c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA busy_timeout=5000')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0,created_at REAL);
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at REAL,edited_at REAL,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at REAL);
    CREATE TABLE IF NOT EXISTS channel_seq(channel_id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,created_at REAL,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS message_mentions(message_id INTEGER,user_id INTEGER,PRIMARY KEY(message_id,user_id));
    CREATE TABLE IF NOT EXISTS read_states(channel_id INTEGER,user_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS dm_pairs(user_a INTEGER,user_b INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user_a,user_b));
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,created_at REAL,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at REAL,path TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE,PRIMARY KEY(message_id,file_id));
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS online_sockets(user_id INTEGER,token TEXT PRIMARY KEY,seen_at REAL);
    '''); return c
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def channelobj(r):
    d=dict(r)
    for k in ('is_private','is_dm','is_archived'):
        if k in d: d[k]=bool(d[k])
    return d
def cursor_decode(v):
    import base64
    if not v: return 0
    try:
        n=int(base64.urlsafe_b64decode(v.encode()+b'===').decode())
        if n<0: raise ValueError()
        return n
    except Exception: raise ValueError()
def cursor_encode(n):
    import base64
    return base64.urlsafe_b64encode(str(n).encode()).decode().rstrip('=')
def msgobj(c,r):
    d=dict(r)
    ar=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    d['author']=userobj(ar) if ar else None
    d['parent_id']=r['parent_id']
    d['edited_at']=time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime(r['edited_at'])) if r['edited_at'] else None
    d['created_at']=time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime(r['created_at']))
    d['reply_count']=c.execute('SELECT count(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
    rr=c.execute('SELECT emoji, user_id FROM reactions WHERE message_id=? ORDER BY created_at, user_id',(r['id'],)).fetchall()
    groups=[]
    for emoji,uid in rr:
        g=next((z for z in groups if z['emoji']==emoji),None)
        if g is None: g={'emoji':emoji,'count':0,'user_ids':[]}; groups.append(g)
        g['user_ids'].append(uid); g['count']+=1
    fr=c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=? ORDER BY f.id',(r['id'],)).fetchall()
    d['files']=[{k:x[k] for k in ('id','uploader_id','filename','content_type','size','created_at')} for x in fr]
    d['reactions']=groups
    d['mentions']=[x[0] for x in c.execute('SELECT user_id FROM message_mentions WHERE message_id=? ORDER BY user_id',(r['id'],)).fetchall()]
    return d
def resolve_mentions(c,ch,author,text):
    ids=set()
    if re.search(r'(?<![\w@])@channel(?![\w@])',text):
        ids.update(x[0] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],author)).fetchall())
    online={x[0] for x in c.execute('SELECT DISTINCT user_id FROM online_sockets WHERE seen_at>?',(time.time()-2,)).fetchall()}
    if re.search(r'(?<![\w@])@here(?![\w@])',text):
        ids.update(x[0] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],author)).fetchall() if x[0] in online)
    wusers=c.execute('SELECT u.id,u.username FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.id!=?',(ch['workspace_id'],author)).fetchall()
    by={x['username']:x['id'] for x in wusers}
    handles={x['handle']:x['id'] for x in c.execute('SELECT handle,id FROM groups WHERE workspace_id=?',(ch['workspace_id'],)).fetchall()}
    for name in re.findall(r'(?<![\w@])@([A-Za-z0-9_-]+)(?![\w@])',text):
        if name in ('channel','here'): continue
        if name in by: ids.add(by[name])
        elif name in handles:
            ids.update(x[0] for x in c.execute('SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id!=?',(handles[name],ch['id'],author)).fetchall())
    return sorted(ids)
def readstate(c,ch,user):
    row=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(ch['id'],user)).fetchone()
    last=row[0] if row else 0
    rows=c.execute("SELECT event_id,payload FROM events WHERE channel_id=? AND event_id>?",(ch['id'],last)).fetchall()
    unread=mentions=0
    for e in rows:
        try:
            d=json.loads(e['payload']); msg=d.get('message',{})
            if msg.get('author_id')!=user: unread+=1
            if user in msg.get('mentions',[]): mentions+=1
        except Exception: pass
    return {'channel_id':ch['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':mentions}

def append_event(channel_id,kind,payload):
    c=db()
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute('INSERT OR IGNORE INTO channel_seq(channel_id,event_id) VALUES(?,0)',(channel_id,))
        c.execute('UPDATE channel_seq SET event_id=event_id+1 WHERE channel_id=?',(channel_id,))
        eid=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(channel_id,)).fetchone()[0]
        c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(channel_id,eid,kind,json.dumps(payload,separators=(',',':')),time.time()))
        c.commit()
        return eid
    finally: c.close()
def ws_frame(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: return bytes([0x81,n])+b
    if n<65536: return bytes([0x81,126])+n.to_bytes(2,'big')+b
    return bytes([0x81,127])+n.to_bytes(8,'big')+b
def ws_read(sock):
    h=sock.recv(2)
    if not h: return None
    n=h[1]&127
    if n==126: n=int.from_bytes(sock.recv(2),'big')
    elif n==127: n=int.from_bytes(sock.recv(8),'big')
    mask=sock.recv(4) if h[1]&128 else b''
    b=sock.recv(n); 
    if mask: b=bytes(x^mask[i%4] for i,x in enumerate(b))
    if h[0]&15==8: return {'type':'__close'}
    if h[0]&15==9: sock.sendall(bytes([0x8a,0])); return {}
    try: return json.loads(b.decode())
    except Exception: return {}
def auth(h):
    x=h.get('Authorization','')
    if not x.startswith('Bearer '): return None
    c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(x[7:],)).fetchone(); c.close()
    return r
def out(h,code,obj):
    b=json.dumps(obj,separators=(',',':')).encode(); h.send_response(code); h.send_header('Content-Type','application/json'); h.send_header('Content-Length',str(len(b))); h.end_headers(); h.wfile.write(b)
def body(h):
    n=int(h.headers.get('Content-Length','0')); return json.loads(h.rfile.read(n) or b'{}')
def fileobj(r):
    d={k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}
    d['created_at']=time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime(r['created_at']))
    return d
def multipart_file(h):
    n=int(h.headers.get('Content-Length','0'))
    raw=h.rfile.read(n)
    if not h.headers.get('Content-Type','').lower().startswith('multipart/form-data'):
        return None
    msg=BytesParser(policy=default).parsebytes(b'Content-Type: '+h.headers['Content-Type'].encode()+b'\r\n\r\n'+raw)
    for part in msg.iter_parts():
        if part.get_param('name',header='content-disposition')=='file':
            return part.get_filename() or 'file', part.get_content_type() or 'application/octet-stream', part.get_payload(decode=True) or b''
    return None
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def do_GET(self):
      try:
       self._do_GET()
      except Exception:
       traceback.print_exc()
       try: out(self,500,{'error':'internal'})
       except Exception: pass
    def _do_GET(self):
      if urlparse(self.path).path=='/api/ws':
        q=parse_qs(urlparse(self.path).query); tok=q.get('token',[''])[0]
        if tok.startswith('Bearer '): tok=tok[7:]
        c=db(); r=c.execute('SELECT user_id FROM tokens WHERE token=?',(tok,)).fetchone(); c.close()
        if not r:
          self.send_response(401); self.send_header('Content-Length','0'); self.end_headers(); return
        key=self.headers.get('Sec-WebSocket-Key')
        if not key or self.headers.get('Upgrade','').lower()!='websocket':
          self.send_response(400); self.end_headers(); return
        accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.close_connection=False
        self.send_response_only(101); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
        import select
        self.connection.settimeout(0.2)
        online_token=secrets.token_urlsafe(16)
        oc=db(); oc.execute('INSERT INTO online_sockets VALUES(?,?,?)',(r['user_id'],online_token,time.time())); oc.commit(); oc.close()
        subscribed={}
        gc=db(); grow=gc.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=0').fetchone(); global_last=grow[0] if grow else 0; gc.close()
        try:
          while True:
            now=time.time()
            ec=db()
            grows=ec.execute("SELECT event_id,kind,payload FROM events WHERE channel_id=0 AND event_id>? ORDER BY event_id",(global_last,)).fetchall()
            for er in grows:
              ev=json.loads(er['payload']); ev['type']=er['kind']
              self.connection.sendall(ws_frame(ev)); global_last=er['event_id']
            for cid,last in list(subscribed.items()):
              rows=ec.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall()
              for er in rows:
                ev=json.loads(er['payload']); ev.update({'type':er['kind'],'event_id':er['event_id'],'channel_id':cid})
                self.connection.sendall(ws_frame(ev)); subscribed[cid]=er['event_id']
            ec.close()
            try:
              if not select.select([self.connection],[],[],0.15)[0]: continue
              req=ws_read(self.connection)
              if req is None or req.get('type')=='__close':
                try: self.connection.sendall(bytes([0x88,0]))
                except Exception: pass
                break
              typ=req.get('type')
              cid=int(req.get('channel_id',0) or 0)
              if typ=='subscribe':
                ec=db(); head=ec.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); ec.close()
                h=head[0] if head else 0; subscribed[cid]=h
                self.connection.sendall(ws_frame({'type':'subscribed','channel_id':cid,'head_event_id':h}))
              elif typ=='resume':
                since=int(req.get('since_event_id',0)); ec=db()
                rows=ec.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                head=ec.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); ec.close()
                for er in rows:
                  ev=json.loads(er['payload']); ev.update({'type':er['kind'],'event_id':er['event_id'],'channel_id':cid}); self.connection.sendall(ws_frame(ev))
                h=head[0] if head else 0; subscribed[cid]=h
                self.connection.sendall(ws_frame({'type':'resumed','channel_id':cid,'head_event_id':h}))
            except (TimeoutError, socket.timeout): pass
        except Exception: pass
        try:
          oc=db(); oc.execute('DELETE FROM online_sockets WHERE token=?',(online_token,)); oc.commit(); oc.close()
        except Exception: pass
        return
      self.route('GET')
    def do_POST(self):
      try: self.route('POST')
      except Exception:
        traceback.print_exc()
        try: out(self,500,{'error':'internal'})
        except Exception: pass
    def do_PATCH(self):
      try: self.route('PATCH')
      except Exception:
        traceback.print_exc()
        try: out(self,500,{'error':'internal'})
        except Exception: pass
    def do_DELETE(self):
      try: self.route('DELETE')
      except Exception:
        traceback.print_exc()
        try: out(self,500,{'error':'internal'})
        except Exception: pass
    def route(self,m):
      p=urlparse(self.path).path; parts=p.strip('/').split('/')
      if p=='/api/health': return out(self,200,{'status':'ok','node_id':NODE})
      if p=='/': 
        try:
          b=open('/app/static/index.html','rb').read(); self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        except Exception: return self.ui()
      if p in ('/static/app.js','/static/app.css'):
        try:
          b=open('/app'+p,'rb').read(); self.send_response(200); self.send_header('Content-Type','application/javascript' if p.endswith('.js') else 'text/css'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        except FileNotFoundError: return out(self,404,{'error':'not found'})
      if p=='/api/auth/me':
        u=auth(self.headers); return out(self,200,{'user':userobj(u)}) if u else out(self,401,{'error':'unauthorized'})
      if p=='/api/auth/register' and m=='POST':
        try:
          x=body(self); un=x.get('username',''); pw=x.get('password','')
          if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8: return out(self,400,{'error':'invalid input'})
          c=db(); h=hashlib.sha256(pw.encode()).hexdigest()
          cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,h,x.get('display_name') or un)); uid=cur.lastrowid
          tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); c.commit(); u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close()
          return out(self,201,{'user':userobj(u),'token':tok})
        except sqlite3.IntegrityError:
          try: c.rollback(); c.close()
          except Exception: pass
          return out(self,409,{'error':'username exists'})
      if p=='/api/auth/login' and m=='POST':
        x=body(self); c=db(); r=c.execute('SELECT * FROM users WHERE username=?',(x.get('username',''),)).fetchone()
        if not r or r['password']!=hashlib.sha256(x.get('password','').encode()).hexdigest(): c.close(); return out(self,401,{'error':'invalid credentials'})
        tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,r['id'])); c.commit(); c.close(); return out(self,200,{'user':userobj(r),'token':tok})
      u=auth(self.headers)
      if not u: return out(self,401,{'error':'unauthorized'})
      c=db()
      if len(parts)==3 and parts[:2]==['api','users'] and m=='GET':
        r=c.execute('SELECT * FROM users WHERE id=?',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        c.close(); return out(self,200,{'user':userobj(r)})
      if p=='/api/users/me' and m=='PATCH':
        x=body(self); allowed={'display_name':(1,80),'status_text':(0,100),'status_emoji':(0,64),'avatar_url':(0,2048)}
        for k,v in x.items():
          if k=='timezone':
            try:
              from zoneinfo import ZoneInfo
              ZoneInfo(v)
            except Exception: c.close(); return out(self,400,{'error':'invalid timezone'})
          elif k not in allowed or not isinstance(v,str) or not (allowed[k][0] <= len(v) <= allowed[k][1]):
            c.close(); return out(self,400,{'error':'invalid profile'})
        if any(k not in allowed and k!='timezone' for k in x): c.close(); return out(self,400,{'error':'invalid profile'})
        if x:
          vals=[]; args=[]
          for k,v in x.items(): vals.append(k+'=?'); args.append(v)
          args.append(u['id']); c.execute('UPDATE users SET '+','.join(vals)+' WHERE id=?',args); c.commit()
        r=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.close(); append_event(0,'user.updated',{'user':userobj(r)}); return out(self,200,{'user':userobj(r)})
      if p=='/api/dms' and m=='POST':
        x=body(self); other=x.get('user_id')
        if other is None: c.close(); return out(self,400,{'error':'user_id required'})
        try: other=int(other)
        except Exception: c.close(); return out(self,400,{'error':'invalid user_id'})
        if not c.execute('SELECT 1 FROM users WHERE id=?',(other,)).fetchone(): c.close(); return out(self,404,{'error':'user not found'})
        if other==u['id']: c.close(); return out(self,400,{'error':'invalid user_id'})
        a,b=sorted((u['id'],other)); pair=c.execute('SELECT channel_id FROM dm_pairs WHERE user_a=? AND user_b=?',(a,b)).fetchone()
        if pair: cid=pair[0]
        else:
          cur=c.execute("INSERT INTO channels(workspace_id,name,is_private,is_dm) VALUES(0,?,?,1)",('dm-'+str(a)+'-'+str(b),1)); cid=cur.lastrowid
          c.execute('INSERT INTO dm_pairs VALUES(?,?,?)',(a,b,cid)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b)); c.commit()
        c.close(); return out(self,200,{'channel_id':cid})
      if len(parts)==3 and parts[:2]==['api','files'] and m=='GET':
        r=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        c.close(); return out(self,200,{'file':fileobj(r)})
      if len(parts)==4 and parts[:2]==['api','files'] and parts[3]=='download' and m=='GET':
        r=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        try:
          data=open(r['path'],'rb').read()
        except Exception:
          c.close(); return out(self,404,{'error':'not found'})
        c.close(); self.send_response(200); self.send_header('Content-Type',r['content_type']); self.send_header('Content-Disposition','attachment; filename="'+r['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
      if p=='/api/files' and m=='POST':
        item=multipart_file(self)
        if item is None: c.close(); return out(self,400,{'error':'file part required'})
        filename,ctype,data=item
        if len(data)>10485760: c.close(); return out(self,413,{'error':'file too large'})
        cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],filename,ctype,len(data),time.time(),''))
        fid=cur.lastrowid; path='/app/data/file-'+str(fid)+'.bin'
        with open(path,'wb') as f: f.write(data)
        c.execute('UPDATE files SET path=? WHERE id=?',(path,fid)); c.commit()
        r=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone(); c.close(); return out(self,201,{'file':fileobj(r)})
      if len(parts)==4 and parts[:2]==['api','invitations'] and parts[3]=='accept' and m=='POST':
        r=c.execute('SELECT * FROM invitations WHERE code=?',(parts[2],)).fetchone()
        if not r or r['revoked'] or r['uses']>=r['max_uses'] or (r['expires_at'] is not None and r['expires_at']<=time.time()):
          c.close(); return out(self,404,{'error':'invalid invitation'})
        if r['invited_user_id'] is not None and r['invited_user_id']!=u['id']:
          c.close(); return out(self,403,{'error':'targeted invitation'})
        existing=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(r['workspace_id'],u['id'])).fetchone()
        if not existing: c.execute('INSERT INTO members VALUES(?,?,?)',(r['workspace_id'],u['id'],'member'))
        c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(parts[2],)); c.commit(); c.close(); return out(self,200,{'accepted':True})
      if p=='/api/workspaces' and m=='GET':
        rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); c.close()
        return out(self,200,{'workspaces':[dict(r) for r in rows]})
      if p=='/api/workspaces' and m=='POST':
        x=body(self); slug=x.get('slug','')
        if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not x.get('name'): c.close(); return out(self,400,{'error':'invalid workspace'})
        try:
          cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,x['name'],u['id'])); wid=cur.lastrowid
          c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); chid=cur.lastrowid
          c.execute('INSERT INTO channel_members VALUES(?,?)',(chid,u['id'])); c.commit()
          w=dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()); ch=dict(c.execute('SELECT * FROM channels WHERE id=?',(chid,)).fetchone()); c.close()
          return out(self,201,{'workspace':w,'general_channel':channelobj(ch)})
        except sqlite3.IntegrityError: c.close(); return out(self,409,{'error':'slug exists'})
      if len(parts)>=3 and parts[0]=='api' and parts[1]=='workspaces':
        slug=parts[2]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
        if not w: c.close(); return out(self,404,{'error':'not found'})
        mem=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if len(parts)==4 and parts[3]=='groups' and m in ('GET','POST'):
          if not mem: c.close(); return out(self,403,{'error':'forbidden'})
          if m=='GET':
            gs=c.execute('SELECT * FROM groups WHERE workspace_id=? ORDER BY id',(w['id'],)).fetchall()
            outg=[]
            for g in gs:
              d={'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[x[0] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(g['id'],)).fetchall()]}
              outg.append(d)
            c.close(); return out(self,200,{'groups':outg})
          x=body(self); handle=x.get('handle',''); name=x.get('name','')
          if not isinstance(handle,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',handle) or not isinstance(name,str) or not name: c.close(); return out(self,400,{'error':'invalid group'})
          try:
            cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],handle,name,u['id'])); gid=cur.lastrowid
            ids=x.get('user_ids',[])
            for uid in ids:
              if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone(): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
            c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone(); d={'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[z[0] for z in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(gid,)).fetchall()]}; c.close(); return out(self,201,{'group':d})
          except sqlite3.IntegrityError: c.close(); return out(self,409,{'error':'group exists'})
        if len(parts)==5 and parts[3]=='groups' and m in ('PATCH','DELETE'):
          g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone()
          if not g:
            c.close(); return out(self,200,{'deleted':True}) if m=='DELETE' else out(self,404,{'error':'not found'})
          if not mem or (mem['role']!='owner' and g['creator_id']!=u['id']): c.close(); return out(self,403,{'error':'forbidden'})
          if m=='DELETE':
            c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],)); c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); c.commit(); c.close(); return out(self,200,{'deleted':True})
          x=body(self)
          if 'name' in x and (not isinstance(x['name'],str) or not x['name']): c.close(); return out(self,400,{'error':'invalid group'})
          if 'name' in x: c.execute('UPDATE groups SET name=? WHERE id=?',(x['name'],g['id']))
          if 'user_ids' in x:
            c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
            for uid in x['user_ids']:
              if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone(): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid))
          c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone(); d={'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[z[0] for z in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]}; c.close(); return out(self,200,{'group':d})
        if len(parts)==4 and parts[3]=='invitations' and m=='POST':
          if not mem or mem['role'] not in ('owner','admin'): c.close(); return out(self,403,{'error':'forbidden'})
          x=body(self); raw=x.get('max_uses',1)
          try: max_uses=int(raw)
          except Exception: c.close(); return out(self,400,{'error':'invalid max_uses'})
          if max_uses<1: c.close(); return out(self,400,{'error':'invalid max_uses'})
          target=x.get('invited_user_id')
          if x.get('invited_username'):
            rr=c.execute('SELECT id FROM users WHERE username=?',(x['invited_username'],)).fetchone()
            if not rr: c.close(); return out(self,404,{'error':'user not found'})
            target=rr['id']
          if target is not None: max_uses=1
          exp=x.get('expires_in_seconds'); expires=None
          if exp is not None:
            try: expires=time.time()+max(0,int(exp))
            except Exception: c.close(); return out(self,400,{'error':'invalid expiry'})
          code=secrets.token_urlsafe(18)
          c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0,?)',(code,w['id'],u['id'],target,expires,max_uses,0,time.time())); c.commit()
          r=dict(c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone()); c.close(); return out(self,201,{'invitation':r})
        if len(parts)==4 and parts[3]=='invitations' and m=='GET':
          if not mem or mem['role'] not in ('owner','admin'): c.close(); return out(self,403,{'error':'forbidden'})
          rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall(); c.close()
          return out(self,200,{'invitations':[dict(r) for r in rows]})
        if len(parts)==5 and parts[3]=='invitations' and m=='DELETE':
          if not mem or mem['role'] not in ('owner','admin'): c.close(); return out(self,403,{'error':'forbidden'})
          r=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND code=?',(w['id'],parts[4])).fetchone()
          if not r: c.close(); return out(self,404,{'error':'not found'})
          c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(parts[4],)); c.commit(); c.close(); return out(self,200,{'deleted':True})
        if len(parts)==3 and m=='PATCH':
          if not mem or mem['role'] not in ('owner','admin'): c.close(); return out(self,403,{'error':'forbidden'})
          x=body(self)
          if 'join_mode' in x and x['join_mode'] not in ('open','invite_only'): c.close(); return out(self,400,{'error':'invalid join_mode'})
          fields=[]; vals=[]
          if 'name' in x: fields.append('name=?'); vals.append(x['name'])
          if 'join_mode' in x: fields.append('join_mode=?'); vals.append(x['join_mode'])
          if fields: vals.append(w['id']); c.execute('UPDATE workspaces SET '+','.join(fields)+' WHERE id=?',vals); c.commit()
          r=dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()); c.close(); return out(self,200,{'workspace':r})
        if len(parts)==5 and parts[3]=='members' and m=='PATCH':
          target_id=int(parts[4]); target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()
          if not target: c.close(); return out(self,404,{'error':'member not found'})
          x=body(self); role=x.get('role')
          if role not in ('owner','admin','member','guest'): c.close(); return out(self,400,{'error':'invalid role'})
          if role=='owner': c.close(); return out(self,400,{'error':'owner cannot be assigned'})
          if not mem or mem['role'] not in ('owner','admin') or target_id==u['id'] or (mem['role']=='admin' and target['role'] in ('owner','admin')):
            c.close(); return out(self,403,{'error':'forbidden'})
          c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target_id)); c.commit()
          r=dict(c.execute('SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()); c.close()
          return out(self,200,{'member':r})
        if len(parts)==4 and parts[3]=='transfer_ownership' and m=='POST':
          if not mem or mem['role']!='owner': c.close(); return out(self,403,{'error':'owner only'})
          target_id=body(self).get('new_owner_id'); target=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target_id)).fetchone()
          if not target or target['role']!='admin': c.close(); return out(self,400,{'error':'target must be admin'})
          c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
          c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target_id))
          c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target_id,w['id'])); c.commit()
          w=dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()); c.close(); return out(self,200,{'workspace':w})
        if parts[-1]=='members' and m=='GET':
          if not mem: c.close(); return out(self,403,{'error':'forbidden'})
          rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall(); c.close(); return out(self,200,{'members':[dict(r) for r in rows]})
        if len(parts)==3 and m=='GET':
          inc=urlparse(self.path).query in ('include_archived=1','include_archived=true')
          q='SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)' 
          rows=c.execute(q,(w['id'],1 if inc else 0)).fetchall()
          rows=[r for r in rows if not r['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(r['id'],u['id'])).fetchone()]
          states=[readstate(c,cc,u['id']) for cc in rows]
          total={'channel_id':None,'last_read_event_id':max([z['last_read_event_id'] for z in states] or [0]),'unread_count':sum(z['unread_count'] for z in states),'mention_count':sum(z['mention_count'] for z in states)}
          c.close(); return out(self,200,{'workspace':dict(w),'channels':[channelobj(r) for r in rows],'read_state':total})
        if len(parts)==4 and parts[3]=='channels' and m=='POST':
          x=body(self); name=x.get('name','')
          if not re.fullmatch(r'[a-z0-9-]{1,32}',name) or len(x.get('topic',''))>250: c.close(); return out(self,400,{'error':'invalid channel'})
          if not mem or mem['role']=='guest' or (x.get('is_private') and mem['role'] not in ('owner','admin')): c.close(); return out(self,403,{'error':'forbidden'})
          try:
            cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,1 if x.get('is_private') else 0,x.get('topic',''))); chid=cur.lastrowid
            c.execute('INSERT INTO channel_members VALUES(?,?)',(chid,u['id'])); c.commit(); ch=dict(c.execute('SELECT * FROM channels WHERE id=?',(chid,)).fetchone()); c.close(); return out(self,201,{'channel':channelobj(ch)})
          except sqlite3.IntegrityError: c.close(); return out(self,409,{'error':'channel exists'})
      if len(parts)==3 and parts[:2]==['api','channels'] and m=='PATCH':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); mem=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
        x=body(self)
        if 'topic' not in x or len(x.get('topic',''))>250: c.close(); return out(self,400,{'error':'invalid topic'})
        if ch['is_archived']: c.close(); return out(self,423,{'error':'archived'})
        if not cm and (not mem or mem['role']!='owner'): c.close(); return out(self,403,{'error':'forbidden'})
        c.execute('UPDATE channels SET topic=? WHERE id=?',(x['topic'],ch['id'])); c.commit()
        append_event(ch['id'],'channel.updated',{'topic':x['topic']})
        r=dict(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()); c.close(); return out(self,200,{'channel':channelobj(r)})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3] in ('leave','archive','unarchive') and m=='POST':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); mem=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if parts[3]=='leave':
          before=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
          c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])); c.commit()
          if before: append_event(ch['id'],'member.left',{'user_id':u['id']})
          r=dict(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()); c.close(); return out(self,200,{'channel':channelobj(r)})
        if not mem or mem['role']!='owner': c.close(); return out(self,403,{'error':'owner only'})
        flag=1 if parts[3]=='archive' else 0
        c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id'])); c.commit()
        append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':channelobj(ch)})
        r=dict(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()); c.close(); return out(self,200,{'channel':channelobj(r)})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='members' and m=='GET':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall(); c.close(); return out(self,200,{'members':[userobj(r) for r in rows]})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='read' and m in ('GET','POST'):
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        if m=='POST':
          x=body(self)
          try: val=max(0,int(x.get('last_read_event_id',0)))
          except Exception: c.close(); return out(self,400,{'error':'invalid read state'})
          old=c.execute('SELECT last_read_event_id FROM read_states WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
          if old: val=max(val,old[0]); c.execute('UPDATE read_states SET last_read_event_id=? WHERE channel_id=? AND user_id=?',(val,ch['id'],u['id']))
          else: c.execute('INSERT INTO read_states VALUES(?,?,?)',(ch['id'],u['id'],val))
          c.commit()
        rs=readstate(c,ch,u['id']); c.close(); return out(self,200,{'read_state':rs})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages' and m=='GET':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        q=parse_qs(urlparse(self.path).query)
        try: lim=int(q.get('limit',['50'])[0]); off=cursor_decode(q.get('cursor',[''])[0])
        except Exception: c.close(); return out(self,400,{'error':'invalid pagination'})
        if lim<1 or lim>200: c.close(); return out(self,400,{'error':'invalid limit'})
        if off:
          rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND id<? ORDER BY id DESC LIMIT ?',(ch['id'],off,lim+1)).fetchall()
        else:
          rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 ORDER BY id DESC LIMIT ?',(ch['id'],lim+1)).fetchall()
        more=len(rows)>lim; rows=rows[:lim]; result=[msgobj(c,r) for r in rows]; nxt=rows[-1]['id'] if more and rows else None; c.close(); return out(self,200,{'messages':result,'next_cursor':cursor_encode(nxt) if nxt else None})
      if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='replies' and m=='GET':
        parent=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
        if not parent: c.close(); return out(self,404,{'error':'not found'})
        q=parse_qs(urlparse(self.path).query)
        try: lim=int(q.get('limit',['50'])[0]); off=cursor_decode(q.get('cursor',[''])[0])
        except Exception: c.close(); return out(self,400,{'error':'invalid pagination'})
        if lim<1 or lim>200: c.close(); return out(self,400,{'error':'invalid limit'})
        rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ? OFFSET ?',(parent['id'],lim+1,off)).fetchall(); more=len(rows)>lim; rows=rows[:lim]; result=[msgobj(c,r) for r in rows]; c.close(); return out(self,200,{'replies':result,'next_cursor':cursor_encode(off+lim) if more else None})
      if p=='/api/search' and m=='GET':
        q=parse_qs(urlparse(self.path).query); term=q.get('q',[''])[0]
        try: lim=int(q.get('limit',['50'])[0]); off=cursor_decode(q.get('cursor',[''])[0])
        except Exception: c.close(); return out(self,400,{'error':'invalid pagination'})
        if lim<1 or lim>200: c.close(); return out(self,400,{'error':'invalid limit'})
        wid=q.get('workspace_id',[None])[0]
        sql="SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))"
        args=['%'+term+'%',u['id']]
        if wid is not None: sql+=' AND ch.workspace_id=?'; args.append(wid)
        if off: sql+=' AND m.id<?'; args.append(off)
        sql+=' ORDER BY m.id DESC LIMIT ?'; args.append(lim+1)
        rows=c.execute(sql,args).fetchall(); more=len(rows)>lim; rows=rows[:lim]; result=[msgobj(c,r) for r in rows]; nxt=rows[-1]['id'] if more and rows else None; c.close(); return out(self,200,{'results':result,'next_cursor':cursor_encode(nxt) if nxt else None})
      if len(parts)==3 and parts[:2]==['api','messages'] and m=='PATCH':
        r=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        if r['deleted']: c.close(); return out(self,409,{'error':'deleted'})
        if r['author_id']!=u['id']: c.close(); return out(self,403,{'error':'author only'})
        x=body(self); text=x.get('body')
        if not isinstance(text,str) or not text.strip(): c.close(); return out(self,400,{'error':'empty body'})
        now=time.time(); c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(text,now,r['id'])); c.commit()
        rr=c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone(); result=msgobj(c,rr); ch=c.execute('SELECT channel_id FROM messages WHERE id=?',(r['id'],)).fetchone(); c.close()
        append_event(ch['channel_id'],'message.updated',{'message':result})
        return out(self,200,{'message':result})
      if len(parts)==3 and parts[:2]==['api','messages'] and m=='DELETE':
        r=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
        w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
        if r['deleted']:
          c.close(); return out(self,200,{'deleted':True})
        if r['author_id']!=u['id'] and w['owner_id']!=u['id']:
          c.close(); return out(self,403,{'error':'forbidden'})
        c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],))
        c.execute('DELETE FROM reactions WHERE message_id=?',(r['id'],))
        c.commit(); c.close()
        append_event(ch['id'],'message.deleted',{'message_id':r['id']})
        return out(self,200,{'deleted':True})
      if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='reactions' and m=='POST':
        r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
        if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        x=body(self); emoji=x.get('emoji')
        if not isinstance(emoji,str) or not emoji: c.close(); return out(self,400,{'error':'invalid emoji'})
        exists=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(r['id'],u['id'],emoji)).fetchone()
        if not exists:
          c.execute('INSERT INTO reactions VALUES(?,?,?,?)',(r['id'],u['id'],emoji,time.time())); c.commit()
          append_event(ch['id'],'reaction.added',{'message_id':r['id'],'emoji':emoji,'user_id':u['id']})
        result=msgobj(c,r)['reactions']; c.close(); return out(self,200,{'reactions':result})
      if len(parts)==5 and parts[:2]==['api','messages'] and parts[3]=='reactions' and m=='DELETE':
        from urllib.parse import unquote
        mid=parts[2]; emoji=unquote(parts[4]); r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        ch=c.execute('SELECT * FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
        if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        gone=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(r['id'],u['id'],emoji)).fetchone()
        if gone:
          c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(r['id'],u['id'],emoji)); c.commit()
          append_event(ch['id'],'reaction.removed',{'message_id':r['id'],'emoji':emoji,'user_id':u['id']})
        result=msgobj(c,r)['reactions']; c.close(); return out(self,200,{'reactions':result})
      if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin' and m=='POST':
        r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone()
        if not r: c.close(); return out(self,404,{'error':'not found'})
        ach=c.execute('SELECT is_archived FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
        if ach and ach['is_archived']: c.close(); return out(self,423,{'error':'archived'})
        c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(r['id'],u['id'],time.time())); c.commit(); pin=dict(c.execute('SELECT * FROM pins WHERE message_id=?',(r['id'],)).fetchone()); c.close(); return out(self,200,{'pin':pin})
      if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin' and m=='DELETE':
        c.execute('DELETE FROM pins WHERE message_id=?',(parts[2],)); c.commit(); c.close(); return out(self,200,{'unpinned':True})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='pins' and m=='GET':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        q=parse_qs(urlparse(self.path).query)
        try: lim=int(q.get('limit',['50'])[0]); off=cursor_decode(q.get('cursor',[''])[0])
        except Exception: c.close(); return out(self,400,{'error':'invalid pagination'})
        if lim<1 or lim>200: c.close(); return out(self,400,{'error':'invalid limit'})
        rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT ? OFFSET ?',(ch['id'],lim+1,off)).fetchall(); more=len(rows)>lim; rows=rows[:lim]
        result=[{'message':msgobj(c,r),'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']} for r in rows]; c.close(); return out(self,200,{'pins':result,'next_cursor':cursor_encode(off+lim) if more else None})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages' and m=='POST':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        if ch['is_dm'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): c.close(); return out(self,403,{'error':'forbidden'})
        x=body(self); text=x.get('body','')
        if not isinstance(text,str) or not text.strip(): c.close(); return out(self,400,{'error':'empty body'})
        if text.startswith('/') and not text.startswith('//'):
          bits=text.split(' ',1); cmd=bits[0]; arg=bits[1].strip() if len(bits)>1 else ''
          w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
          wm=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
          if cmd=='/me':
            if not arg: c.close(); return out(self,400,{'error':'/me needs text'})
          elif cmd=='/shrug':
            text=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
          elif cmd=='/topic':
            if len(arg)>250: c.close(); return out(self,400,{'error':'topic too long'})
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            if not cm and (not wm or wm['role']!='owner'): c.close(); return out(self,403,{'error':'forbidden'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(arg,ch['id'])); c.commit()
            ev=append_event(ch['id'],'channel.updated',{'topic':arg})
            rr=dict(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()); c.close()
            return out(self,201,{'message':None,'channel':channelobj(rr)})
          elif cmd=='/invite':
            name=arg[1:] if arg.startswith('@') else ''
            target=c.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone() if name else None
            if not target: c.close(); return out(self,404,{'error':'user not found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target['id'])).fetchone(): c.close(); return out(self,404,{'error':'user not found'})
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],target['id'])); c.commit()
            rr=dict(target); c.close(); return out(self,201,{'message':None,'invited_user':userobj(rr)})
          elif cmd in ('/archive','/unarchive'):
            if not wm or wm['role']!='owner': c.close(); return out(self,403,{'error':'owner only'})
            flag=1 if cmd=='/archive' else 0
            c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id'],)); c.commit()
            append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':channelobj(ch)})
            rr=dict(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()); c.close()
            return out(self,201,{'message':None,'channel':channelobj(rr)})
          else:
            c.close(); return out(self,400,{'error':'unknown command'})
        if ch['is_archived']: c.close(); return out(self,423,{'error':'archived'})
        parent=x.get('parent_id')
        if parent is not None:
          pr=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parent,)).fetchone()
          if not pr or pr['channel_id']!=ch['id']: c.close(); return out(self,400,{'error':'invalid parent'})
        mentions=resolve_mentions(c,ch,u['id'],text)
        file_ids=x.get('file_ids',[])
        if not isinstance(file_ids,list): c.close(); return out(self,400,{'error':'invalid files'})
        checked=[]
        for fid in file_ids:
          fr=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
          if not fr or fr['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():
            c.close(); return out(self,400,{'error':'invalid file'})
          checked.append(fr['id'])
        cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],text,parent,time.time()))
        for mid in mentions: c.execute('INSERT INTO message_mentions VALUES(?,?)',(cur.lastrowid,mid))
        for fid in checked: c.execute('INSERT INTO message_files VALUES(?,?)',(cur.lastrowid,fid))
        c.commit(); r=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone(); result=msgobj(c,r); c.close(); eid=append_event(ch['id'],'message.reply' if parent is not None else 'message.created',{'message':result}); return out(self,201,{'message':result})
      if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='join' and m=='POST':
        ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
        if not ch: c.close(); return out(self,404,{'error':'not found'})
        w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); mem=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if ch['is_private'] and not mem: c.close(); return out(self,403,{'error':'private'})
        if mem and mem['role']=='guest' and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():
          c.close(); return out(self,403,{'error':'guest'})
        if not mem:
          if w['join_mode']!='open': c.close(); return out(self,403,{'error':'invite required'})
          c.execute('INSERT INTO members VALUES(?,?,?)',(w['id'],u['id'],'member'))
        existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
        c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],u['id'])); c.commit()
        if not existed: append_event(ch['id'],'member.joined',{'user_id':u['id']})
        c.close(); return out(self,200,{'channel':channelobj(ch)})
      c.close(); return out(self,404,{'error':'not found'})
    def ui(self):
      html='''<!doctype html><html><body><h1>Huddle</h1><div id="app">Loading</div></body></html>'''.encode()
      self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(html))); self.end_headers(); self.wfile.write(html)
def run():
    ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
if __name__=='__main__': run()

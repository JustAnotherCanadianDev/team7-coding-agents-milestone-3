#!/usr/bin/env python3
import json, os, re, sqlite3, sys, hashlib, secrets, threading, time, base64, socket, select, email, email.policy
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
lock=threading.RLock()
def db():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0,created_at REAL);
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,mentions TEXT DEFAULT '[]');
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS reactions(id INTEGER PRIMARY KEY AUTOINCREMENT,message_id INTEGER,user_id INTEGER,emoji TEXT,UNIQUE(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,created_at REAL,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS dms(user1 INTEGER,user2 INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user1,user2));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS presence(user_id INTEGER PRIMARY KEY,last_seen REAL);''')
    try: c.execute("ALTER TABLE messages ADD COLUMN mentions TEXT DEFAULT '[]'")
    except sqlite3.OperationalError: pass
    return c
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wsobj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def chobj(r): return {k:(bool(r[k]) if k in ('is_private','is_dm','is_archived') else r[k]) for k in ('id','workspace_id','name','is_private','is_dm','topic','is_archived')}
def send(h,code,obj):
    b=json.dumps(obj).encode(); h.send_response(code); h.send_header('Content-Type','application/json'); h.send_header('Content-Length',str(len(b))); h.end_headers(); h.wfile.write(b)
def append_event(cid,kind,payload):
    with lock:
        c=db()
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(cid,)).fetchone()
        eid=row['n']
        c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(cid,eid,kind,json.dumps(payload),time.time()))
        c.commit(); c.close()
        return eid
def wsframe(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+n.to_bytes(2,'big')
    else: h=bytes([0x81,127])+n.to_bytes(8,'big')
    return h+b
def msgobj(r,c):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    rc=c.execute('SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()['n']
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':rc,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[dict(x) for x in c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id IN (SELECT file_id FROM message_files WHERE message_id=?) ORDER BY id',(r['id'],)).fetchall()],'reactions':[{'emoji':z['emoji'],'count':z['n'],'user_ids':[q['user_id'] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=? ORDER BY id',(r['id'],z['emoji'])).fetchall()]} for z in c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji ORDER BY min(id)',(r['id'],)).fetchall()],'mentions':(json.loads(r['mentions']) if 'mentions' in r.keys() and r['mentions'] else [])}
def pageargs(q):
    try: lim=int(q.get('limit',['50'])[0])
    except: raise ValueError()
    if lim<1 or lim>200: raise ValueError()
    cur=q.get('cursor',[None])[0]
    if cur is None: return lim,0
    try:
        raw=base64.urlsafe_b64decode(cur.encode()+b'='*((4-len(cur)%4)%4)).decode()
        if not raw.startswith('p:'): raise ValueError()
        return lim,int(raw[2:])
    except: raise ValueError()
def nextcur(pos,total):
    if pos<total:return base64.urlsafe_b64encode(('p:'+str(pos)).encode()).decode().rstrip('=')
    return None
def resolved_mentions(c,cid,uid,body):
    ch=c.execute('SELECT workspace_id FROM channels WHERE id=?',(cid,)).fetchone()
    if not ch:return []
    wid=ch['workspace_id']; out=set()
    users=c.execute('SELECT u.id,u.username FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=?',(wid,)).fetchall()
    for x in users:
        if x['id']!=uid and re.search(r'(?<![\w@])@'+re.escape(x['username'])+r'(?![\w@.])',body): out.add(x['id'])
    members=[x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=?',(cid,)).fetchall()]
    if re.search(r'(?<![\w@])@channel(?![\w@])',body):
        out.update(x for x in members if x!=uid)
    if re.search(r'(?<![\w@])@here(?![\w@])',body):
        online=[x['user_id'] for x in c.execute('SELECT user_id FROM presence WHERE last_seen>?',(time.time()-2,)).fetchall()]
        out.update(x for x in members if x!=uid and x in online)
    for g in c.execute('SELECT id,handle FROM groups WHERE workspace_id=?',(wid,)).fetchall():
        if re.search(r'(?<![\w@])@'+re.escape(g['handle'])+r'(?![\w@])',body):
            out.update(x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall() if x['user_id'] in members and x['user_id']!=uid)
    return list(dict.fromkeys(out))
def groupobj(c,r):
    return {'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(r['id'],)).fetchall()]}

def readobj(c,cid,uid):
    row=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(uid,cid)).fetchone()
    last=row['last_read_event_id'] if row else 0
    evs=c.execute("SELECT event_id,payload FROM events WHERE channel_id=? AND event_id>? AND kind IN ('message.created','message.reply') ORDER BY event_id",(cid,last)).fetchall()
    unread=mention=0
    for ev in evs:
        try:
            m=json.loads(ev['payload']).get('message',{})
            if m.get('author_id') != uid:
                unread += 1
                if uid in (m.get('mentions') or []): mention += 1
        except Exception: pass
    return {'channel_id':cid,'last_read_event_id':last,'unread_count':unread,'mention_count':mention}

class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*x): pass
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self):
        x=self.headers.get('Authorization','')
        if not x.startswith('Bearer '): return None
        c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(x[7:],)).fetchone(); c.close(); return r
    def do_GET(self):
        parsed=urlparse(self.path); p=parsed.path; parts=p.split('/')
        u=self.auth()
        if p=='/api/ws':
            tok=parse_qs(parsed.query).get('token',[''])[0]
            c=db(); valid=c.execute('SELECT user_id FROM tokens WHERE token=?',(tok,)).fetchone()
            if not valid:
                c.close(); send(self,401,{'error':'unauthorized'}); return
            ws_user=valid['user_id']
            c.close()
            c=db(); c.execute('INSERT OR REPLACE INTO presence(user_id,last_seen) VALUES(?,?)',(ws_user,time.time())); c.commit(); c.close()
            key=self.headers.get('Sec-WebSocket-Key')
            if not key:
                send(self,400,{'error':'websocket_required'}); return
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols')
            self.send_header('Upgrade','WebSocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
            self.wfile.flush()
            self.connection.settimeout(0.1)
            gc=db(); globalsent=gc.execute('SELECT COALESCE(MAX(id),0) n FROM global_events').fetchone()['n']; gc.close()
            subs={}
            def emit(ev):
                obj={'type':ev['kind'],'event_id':ev['event_id'],'channel_id':ev['channel_id']}
                try: obj.update(json.loads(ev['payload']))
                except: pass
                self.wfile.write(wsframe(obj)); self.wfile.flush()
            try:
                while True:
                    pc=db(); pc.execute('UPDATE presence SET last_seen=? WHERE user_id=?',(time.time(),ws_user)); pc.commit(); pc.close()
                    # Deliver global profile events to every connected socket.
                    gc=db(); ge=gc.execute('SELECT * FROM global_events WHERE id>? ORDER BY id',(globalsent if 'globalsent' in locals() else 0,)).fetchall(); gc.close()
                    for gev in ge:
                        self.wfile.write(wsframe(json.loads(gev['payload']))); self.wfile.flush(); globalsent=gev['id']
                    # Deliver durable events written by any HTTP node.
                    for cid,last in list(subs.items()):
                        c=db(); evs=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall(); c.close()
                        for ev in evs:
                            emit(ev); subs[cid]=ev['event_id']
                    try:
                        ready,_,_=select.select([self.connection],[],[],0)
                        head=self.rfile.read(2) if ready else b''
                        if head and len(head)==2:
                            n=head[1]&127
                            if n==126:n=int.from_bytes(self.rfile.read(2),'big')
                            elif n==127:n=int.from_bytes(self.rfile.read(8),'big')
                            masked=head[1]&128; mask=self.rfile.read(4) if masked else b''; data=self.rfile.read(n)
                            if masked:data=bytes(v^mask[i%4] for i,v in enumerate(data))
                            op=head[0]&15
                            if op==8:
                                self.wfile.write(b'\x88\x00'); self.wfile.flush(); break
                            if op==9:
                                self.wfile.write(bytes([0x8a,len(data)])+data); self.wfile.flush()
                            elif op==1:
                                try: req=json.loads(data.decode())
                                except: req={}
                                cid=int(req.get('channel_id',0)); typ=req.get('type')
                                c=db(); headid=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']
                                if typ=='subscribe':
                                    subs[cid]=headid
                                    self.wfile.write(wsframe({'type':'subscribed','channel_id':cid,'head_event_id':headid})); self.wfile.flush()
                                elif typ=='resume':
                                    since=int(req.get('since_event_id',0)); evs=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                                    for ev in evs: emit(ev)
                                    headid=evs[-1]['event_id'] if evs else headid; subs[cid]=headid
                                    self.wfile.write(wsframe({'type':'resumed','channel_id':cid,'head_event_id':headid})); self.wfile.flush()
                                c.close()
                    except socket.timeout:
                        pass
                    except (ConnectionError,OSError):
                        break
                    time.sleep(.03)
            except (ConnectionError,OSError):
                pass
            pc=db(); pc.execute('DELETE FROM presence WHERE user_id=?',(ws_user,)); pc.commit(); pc.close()
            return
        if p=='/':
            data=open('/app/index.html','rb').read(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if p=='/static/app.js' or p=='/static/app.css':
            fn='/app/static/'+p.rsplit('/',1)[1]; data=open(fn,'rb').read(); typ='application/javascript' if fn.endswith('.js') else 'text/css'; self.send_response(200); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if p=='/api/health': return send(self,200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
        if len(parts)==4 and parts[1:3]==['api','files']:
            if not u:return send(self,401,{'error':'unauthorized'})
            try: fid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone(); c.close()
            return send(self,404,{'error':'not_found'}) if not f else send(self,200,{'file':{k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}})
        if len(parts)==5 and parts[1:3]==['api','files'] and parts[4]=='download':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: fid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone(); c.close()
            if not f:return send(self,404,{'error':'not_found'})
            try: data=open(f['path'],'rb').read()
            except: return send(self,404,{'error':'not_found'})
            self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data); return
        if len(parts)==4 and parts[1:3]==['api','users']:
            if not u:return send(self,401,{'error':'unauthorized'})
            try: uid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close()
            return send(self,404,{'error':'not_found'}) if not r else send(self,200,{'user':userobj(r)})

        u=self.auth()
        if p=='/api/auth/me':
            return send(self,200,{'user':userobj(u)}) if u else send(self,401,{'error':'unauthorized'})
        if p=='/api/workspaces':
            if not u:return send(self,401,{'error':'unauthorized'})
            c=db(); rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); c.close(); return send(self,200,{'workspaces':[wsobj(x) for x in rows]})
        if len(parts)==5 and parts[:4]==['','api','workspaces',parts[3]] and parts[4]=='members': pass
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='invitations':
            if not u:return send(self,401,{'error':'unauthorized'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'): return send(self,403,{'error':'forbidden'})
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall()
            out=[{'code':r['code'],'workspace_id':r['workspace_id'],'invited_user_id':r['invited_user_id'],'expires_at':r['expires_at'],'max_uses':r['max_uses'],'uses':r['uses']} for r in rows]; c.close()
            return send(self,200,{'invitations':out})
        if len(parts)==5 and parts[1]=='api' and parts[2]=='workspaces' and parts[4]=='members':
            if not u:return send(self,401,{'error':'unauthorized'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): return send(self,403,{'error':'forbidden'})
            rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall(); c.close(); return send(self,200,{'members':[dict(x) for x in rows]})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='members':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall()
            c.close(); return send(self,200,{'members':[userobj(x) for x in rows]})
        if len(parts)==4 and parts[1:3]==['api','channels']:
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            d=self.body(); c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            wm=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            if ch['is_archived']:return send(self,423,{'error':'archived'})
            if len(d.get('topic',''))>250:return send(self,400,{'error':'invalid_topic'})
            if not cm and (not wm or wm['role'] != 'owner'): return send(self,403,{'error':'forbidden'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(d.get('topic',''),cid)); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close(); append_event(cid,'channel.updated',{'channel':chobj(ch)})
            return send(self,200,{'channel':chobj(ch)})
        if len(parts)==4 and parts[1:3]==['api','workspaces']:
            if not u:return send(self,401,{'error':'unauthorized'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): return send(self,403,{'error':'forbidden'})
            inc=parse_qs(urlparse(self.path).query).get('include_archived',['0'])[0] in ('1','true')
            chans=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],int(inc))).fetchall()
            visible=[]
            for x in chans:
                if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone():
                    visible.append(chobj(x))
            rs=[]
            for x in visible: rs.append(readobj(c,x['id'],u['id']))
            c.close()
            return send(self,200,{'workspace':wsobj(w),'channels':visible,'read_state':rs})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='read':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: cid=int(parts[3])
            except:return send(self,404,{'error':'not_found'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:c.close(); return send(self,404,{'error':'not_found'})
            r=readobj(c,cid,u['id']); c.close(); return send(self,200,{'read_state':r})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='read':
            d=self.body()
            try: cid=int(parts[3]); val=int(d.get('last_read_event_id'))
            except:return send(self,400,{'error':'invalid_input'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:c.close(); return send(self,404,{'error':'not_found'})
            old=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone()
            cur=old['last_read_event_id'] if old else 0
            if val>cur:c.execute('INSERT OR REPLACE INTO read_state VALUES(?,?,?)',(u['id'],cid,val)); c.commit()
            r=readobj(c,cid,u['id']); c.close(); return send(self,200,{'read_state':r})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='messages':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: cid=int(parts[3]); lim,start=pageargs(parse_qs(parsed.query))
            except: return send(self,400,{'error':'invalid_pagination'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            if ch['is_private'] and not cm: c.close(); return send(self,403,{'error':'forbidden'})
            cur=parse_qs(parsed.query).get('cursor',[None])[0]
            try:
                if cur:
                    raw=base64.urlsafe_b64decode(cur.encode()+b'='*((4-len(cur)%4)%4)).decode()
                    if not raw.startswith('p:'): raise ValueError()
                    boundary=int(raw[2:])
                    rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND id<? ORDER BY id DESC',(cid,boundary)).fetchall()
                else:
                    rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 ORDER BY id DESC',(cid,)).fetchall()
            except: c.close(); return send(self,400,{'error':'invalid_pagination'})
            sub=rows[:lim]; out=[msgobj(x,c) for x in sub]; nc=base64.urlsafe_b64encode(('p:'+str(sub[-1]['id'])).encode()).decode().rstrip('=') if len(sub)==lim and len(rows)>lim else None; c.close()
            return send(self,200,{'messages':out,'next_cursor':nc})
        if len(parts)==5 and parts[1:3]==['api','messages'] and parts[4]=='replies':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: pid=int(parts[3]); lim,start=pageargs(parse_qs(parsed.query))
            except: return send(self,400,{'error':'invalid_pagination'})
            c=db(); par=c.execute('SELECT * FROM messages WHERE id=?',(pid,)).fetchone()
            if not par:return send(self,404,{'error':'not_found'})
            rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id',(pid,)).fetchall(); total=len(rows); sub=rows[start:start+lim]; out=[msgobj(x,c) for x in sub]; c.close()
            return send(self,200,{'replies':out,'next_cursor':nextcur(start+len(sub),total)})
        if p=='/api/search':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: lim,start=pageargs(parse_qs(parsed.query))
            except: return send(self,400,{'error':'invalid_pagination'})
            q=parse_qs(parsed.query).get('q',[''])[0]; c=db()
            rows=c.execute('SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? WHERE m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))'+((' AND ch.workspace_id=?') if parse_qs(parsed.query).get('workspace_id') else '')+' ORDER BY m.id DESC', (u['id'],'%'+q+'%',u['id'])+((int(parse_qs(parsed.query)['workspace_id'][0]),) if parse_qs(parsed.query).get('workspace_id') else ())).fetchall()
            total=len(rows); sub=rows[start:start+lim]; out=[msgobj(x,c) for x in sub]; c.close()
            return send(self,200,{'results':out,'next_cursor':nextcur(start+len(sub),total)})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='pins':
            if not u:return send(self,401,{'error':'unauthorized'})
            try: cid=int(parts[3]); lim,start=pageargs(parse_qs(parsed.query))
            except: return send(self,400,{'error':'invalid_pagination'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            if ch['is_private'] and not cm:c.close(); return send(self,403,{'error':'forbidden'})
            rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC,p.message_id DESC',(cid,)).fetchall(); total=len(rows); sub=rows[start:start+lim]
            out=[{'message':msgobj(x,c),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in sub]; c.close()
            return send(self,200,{'pins':out,'next_cursor':nextcur(start+len(sub),total)})
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='groups':
            if not u:return send(self,401,{'error':'unauthorized'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():c.close(); return send(self,403,{'error':'forbidden'})
            rows=c.execute('SELECT * FROM groups WHERE workspace_id=? ORDER BY id',(w['id'],)).fetchall(); out=[groupobj(c,r) for r in rows]; c.close(); return send(self,200,{'groups':out})
        return send(self,404,{'error':'not_found'})
    def do_POST(self):
        p=urlparse(self.path).path; parts=p.split('/')
        u=self.auth()
        if p=='/api/dms':
            if not u:return send(self,401,{'error':'unauthorized'})
            d=self.body()
            try: other=int(d.get('user_id'))
            except: return send(self,400,{'error':'invalid_user'})
            c=db(); target=c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone()
            if not target:return c.close() or send(self,404,{'error':'not_found'})
            a,b=sorted((u['id'],other))
            r=c.execute('SELECT channel_id FROM dms WHERE user1=? AND user2=?',(a,b)).fetchone()
            if r:c.close(); return send(self,200,{'channel_id':r['channel_id']})
            c.execute('INSERT INTO channels(workspace_id,name,is_private,is_dm,topic) VALUES(NULL,?,1,1,?)',('dm-'+str(a)+'-'+str(b),''))
            cid=c.execute('SELECT last_insert_rowid() id').fetchone()['id']
            c.execute('INSERT INTO dms VALUES(?,?,?)',(a,b,cid)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b)); c.commit(); c.close()
            return send(self,200,{'channel_id':cid})
        if p=='/api/files':
            if not u:return send(self,401,{'error':'unauthorized'})
            ctype=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ctype:return send(self,400,{'error':'missing_file'})
            n=int(self.headers.get('Content-Length','0')); raw=self.rfile.read(n)
            if n>10*1024*1024+2*1024*1024:return send(self,413,{'error':'too_large'})
            try:
                msg=email.message_from_bytes(b'Content-Type: '+ctype.encode()+b'\r\nMIME-Version: 1.0\r\n\r\n'+raw,policy=email.policy.default)
                part=next((x for x in msg.walk() if x.get_param('name',header='content-disposition')=='file'),None)
                if part is None: return send(self,400,{'error':'missing_file'})
                data=part.get_payload(decode=True) or b''; filename=part.get_filename() or 'file'; ct=part.get_content_type()
            except Exception:return send(self,400,{'error':'invalid_multipart'})
            if len(data)>10*1024*1024:return send(self,413,{'error':'too_large'})
            os.makedirs('/app/data/files',exist_ok=True); path='/app/data/files/'+secrets.token_hex(16); open(path,'wb').write(data); now=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            c=db(); cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],filename,ct,len(data),now,path)); c.commit(); fid=cur.lastrowid; c.close()
            return send(self,201,{'file':{'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':ct,'size':len(data),'created_at':now}})
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='groups':
            if not u:return send(self,401,{'error':'unauthorized'})
            d=self.body(); handle=d.get('handle'); name=d.get('name'); ids=d.get('user_ids',[])
            if not isinstance(handle,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',handle) or not isinstance(name,str) or not isinstance(ids,list):return send(self,400,{'error':'invalid_group'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone(); m=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])) if w else None
            if not w:return c.close() or send(self,404,{'error':'not_found'})
            if not m.fetchone():c.close(); return send(self,403,{'error':'forbidden'})
            try:
                r=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],handle,name,u['id'])); gid=r.lastrowid
                for x in set(ids):
                    if c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],x)).fetchone():c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,x))
                c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone(); out=groupobj(c,g); c.close(); return send(self,201,{'group':out})
            except sqlite3.IntegrityError:c.close(); return send(self,409,{'error':'duplicate'})
        if p=='/api/auth/register':
            try: d=self.body(); un=d.get('username'); pw=d.get('password'); dn=d.get('display_name') or un
            except: return send(self,400,{'error':'invalid_json'})
            if not isinstance(un,str) or not re.fullmatch(r'[A-Za-z0-9_]+',un) or not isinstance(pw,str) or len(pw)<8:return send(self,400,{'error':'invalid_input'})
            c=db()
            try:
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),dn)); uid=cur.lastrowid; tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); c.commit(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close(); return send(self,201,{'user':userobj(r),'token':tok})
            except sqlite3.IntegrityError: c.close(); return send(self,409,{'error':'duplicate'})
        if p=='/api/auth/login':
            d=self.body(); c=db(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),hashlib.sha256(str(d.get('password','')).encode()).hexdigest())).fetchone()
            if not r:c.close(); return send(self,401,{'error':'invalid_credentials'})
            tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(tok,r['id'])); c.commit(); c.close(); return send(self,200,{'user':userobj(r),'token':tok})
        u=self.auth()
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='read':
            if not u:return send(self,401,{'error':'unauthorized'})
            d=self.body()
            try: cid=int(parts[3]); val=int(d.get('last_read_event_id'))
            except: return send(self,400,{'error':'invalid_input'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:c.close(); return send(self,404,{'error':'not_found'})
            old=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone()
            cur=old['last_read_event_id'] if old else 0
            if val>cur:
                c.execute('INSERT OR REPLACE INTO read_state VALUES(?,?,?)',(u['id'],cid,val)); c.commit()
            r=readobj(c,cid,u['id']); c.close()
            return send(self,200,{'read_state':r})
        if not u:return send(self,401,{'error':'unauthorized'})
        if p=='/api/workspaces':
            d=self.body(); slug=d.get('slug','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not d.get('name'):return send(self,400,{'error':'invalid_input'})
            c=db()
            try:
                cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,d['name'],u['id'])); wid=cur.lastrowid; c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=cur.lastrowid; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close(); return send(self,201,{'workspace':wsobj(w),'general_channel':chobj(ch)})
            except sqlite3.IntegrityError:c.close();return send(self,409,{'error':'duplicate'})
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='invitations':
            d=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return send(self,403,{'error':'forbidden'})
            try: maxu=int(d.get('max_uses',1))
            except: return send(self,400,{'error':'invalid_max_uses'})
            if maxu<1:return send(self,400,{'error':'invalid_max_uses'})
            target=d.get('invited_user_id')
            if d.get('invited_username'):
                z=c.execute('SELECT id FROM users WHERE username=?',(d['invited_username'],)).fetchone()
                if z: target=z['id']
            exp=None
            if d.get('expires_in_seconds') is not None:
                try: exp=time.time()+int(d['expires_in_seconds'])
                except: return send(self,400,{'error':'invalid_expiry'})
            if target is not None:maxu=1
            code=secrets.token_urlsafe(16)
            c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],target,exp,maxu,0,0,time.time())); c.commit(); c.close()
            return send(self,201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'expires_at':exp,'max_uses':maxu,'uses':0}})
        if len(parts)==5 and parts[1:3]==['api','invitations'] and parts[4]=='accept':
            c=db(); inv=c.execute('SELECT * FROM invitations WHERE code=?',(parts[3],)).fetchone()
            if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or (inv['expires_at'] is not None and inv['expires_at']<=time.time()): return send(self,404,{'error':'not_found'})
            if inv['invited_user_id'] is not None and inv['invited_user_id']!=u['id']: return send(self,403,{'error':'forbidden'})
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(inv['workspace_id'],u['id'])).fetchone():
                c.execute('INSERT INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'))
            c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(parts[3],)); c.commit(); c.close()
            return send(self,200,{'invitation':{'code':parts[3]},'workspace_id':inv['workspace_id']})
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='transfer_ownership':
            d=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            try: tid=int(d.get('new_owner_id'))
            except: return send(self,400,{'error':'invalid_target'})
            target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],tid)).fetchone()
            if not actor or actor['role']!='owner':return send(self,403,{'error':'forbidden'})
            if not target or target['role']!='admin':return send(self,400,{'error':'target_not_admin'})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],tid))
            c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(tid,w['id'])); c.commit(); c.close()
            return send(self,200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()) if False else {'id':w['id'],'slug':w['slug'],'name':w['name'],'owner_id':tid,'join_mode':w['join_mode']}})
        if len(parts)==5 and parts[1:3]==['api','workspaces'] and parts[4]=='channels':
            slug=parts[3]; d=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m:return send(self,403,{'error':'forbidden'})
            if m['role'] not in ('owner','admin','member') or (d.get('is_private') and m['role'] not in ('owner','admin')): return send(self,403,{'error':'forbidden'})
            if not d.get('name') or not re.fullmatch(r'[a-z0-9-]{1,32}',d['name']) or len(d.get('topic',''))>250:return send(self,400,{'error':'invalid_input'})
            try:
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d['name'],int(bool(d.get('is_private'))),d.get('topic','')))
                cid=cur.lastrowid; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
                return send(self,201,{'channel':chobj(ch)})
            except sqlite3.IntegrityError:
                c.close(); return send(self,409,{'error':'duplicate'})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='messages':
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            d=self.body(); c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            if not cm:return send(self,403,{'error':'forbidden'})
            body=d.get('body','')
            if not isinstance(body,str) or not body.strip():return send(self,400,{'error':'empty_body'})
            if body.startswith('/') and not body.startswith('//'):
                cmd,*tail=body.split(' ',1); text=tail[0].strip() if tail else ''
                if cmd=='/me':
                    if not text:return c.close() or send(self,400,{'error':'missing_text'})
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd in ('/topic','/archive','/unarchive','/invite'):
                    w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                    if not w:c.close(); return send(self,400,{'error':'invalid_command'})
                    if cmd=='/topic':
                        if len(text)>250:c.close(); return send(self,400,{'error':'invalid_topic'})
                        c.execute('UPDATE channels SET topic=? WHERE id=?',(text,cid)); c.commit()
                        ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
                        append_event(cid,'channel.updated',{'channel':chobj(ch)})
                        return send(self,201,{'message':None,'channel':chobj(ch)})
                    if cmd in ('/archive','/unarchive'):
                        own=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                        if not own or own['role']!='owner':c.close(); return send(self,403,{'error':'forbidden'})
                        flag=1 if cmd=='/archive' else 0
                        c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,cid)); c.commit()
                        ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
                        append_event(cid,'channel.archived' if flag else 'channel.unarchived',{'channel':chobj(ch)})
                        return send(self,201,{'message':None,'channel':chobj(ch)})
                    if cmd=='/invite':
                        if not re.fullmatch(r'@[A-Za-z0-9_]+',text):c.close(); return send(self,404,{'error':'not_found'})
                        target=c.execute('SELECT * FROM users WHERE username=?',(text[1:],)).fetchone()
                        if not target or not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target['id'])).fetchone():c.close(); return send(self,404,{'error':'not_found'})
                        c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,target['id'])); c.commit(); c.close()
                        return send(self,201,{'message':None,'invited_user':userobj(target)})
                else:
                    c.close(); return send(self,400,{'error':'unknown_command'})
            if ch['is_archived']:return send(self,423,{'error':'archived'})
            if d.get('parent_id') is not None:
                par=c.execute('SELECT * FROM messages WHERE id=? AND channel_id=? AND deleted=0',(d.get('parent_id'),cid)).fetchone()
                if not par:return send(self,400,{'error':'invalid_parent'})
            fileids=d.get('file_ids',[])
            if not isinstance(fileids,list): return send(self,400,{'error':'invalid_files'})
            for fid in fileids:
                f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone(): c.close(); return send(self,400,{'error':'invalid_file'})
            now=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            mentions=resolved_mentions(c,cid,u['id'],body)
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,mentions) VALUES(?,?,?,?,?,?)',(cid,u['id'],body,d.get('parent_id'),now,json.dumps(mentions))); mid=cur.lastrowid
            for fid in fileids: c.execute('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(mid,fid))
            c.commit()
            row=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            attached=[dict(x) for x in c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id IN (SELECT file_id FROM message_files WHERE message_id=?) ORDER BY id',(mid,)).fetchall()]
            c.close()
            append_event(cid,'message.reply' if d.get('parent_id') else 'message.created',{'message':{'id':mid,'channel_id':cid,'author_id':u['id'],'author':userobj(u),'body':body,'parent_id':d.get('parent_id'),'reply_count':0,'created_at':now,'edited_at':None,'files':attached,'reactions':[],'mentions':mentions}})
            mo={'id':row['id'],'channel_id':cid,'author_id':u['id'],'author':userobj(u),'body':body,'parent_id':row['parent_id'],'reply_count':0,'created_at':now,'edited_at':None,'files':attached,'reactions':[],'mentions':mentions}
            return send(self,201,{'message':mo})
        if len(parts)==5 and parts[1:3]==['api','messages'] and parts[4]=='reactions':
            try: mid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            d=self.body(); emoji=d.get('emoji')
            if not isinstance(emoji,str) or not emoji:return send(self,400,{'error':'invalid_emoji'})
            c=db(); m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone()
            if not m:c.close(); return send(self,404,{'error':'not_found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['channel_id'],u['id'])).fetchone()
            if ch['is_private'] and not cm:c.close(); return send(self,403,{'error':'forbidden'})
            cur=c.execute('INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)',(mid,u['id'],emoji)); added=cur.rowcount
            c.commit()
            if added: append_event(m['channel_id'],'reaction.added',{'message_id':mid,'emoji':emoji,'user_id':u['id']})
            rows=c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji ORDER BY min(id)',(mid,)).fetchall()
            out=[{'emoji':z['emoji'],'count':z['n'],'user_ids':[q['user_id'] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=? ORDER BY id',(mid,z['emoji'])).fetchall()]} for z in rows]; c.close()
            return send(self,200,{'reactions':out})
        if len(parts)==5 and parts[1:3]==['api','messages'] and parts[4]=='pin':
            try: mid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not m:return send(self,404,{'error':'not_found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_archived']:return send(self,423,{'error':'archived'})
            now=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()); c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(mid,u['id'],now)); c.commit(); r=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone(); c.close()
            return send(self,200,{'pin':{'message_id':mid,'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']}})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='join':
            try: cid=int(parts[3])
            except:return send(self,404,{'error':'not_found'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if not m and w['join_mode']=='invite_only': return send(self,403,{'error':'forbidden'})
            if ch['is_private'] and not m:return send(self,403,{'error':'forbidden'})
            if m and m['role'] not in ('owner','admin','member'): return send(self,403,{'error':'forbidden'})
            if not m:c.execute('INSERT INTO members VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'))
            existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit()
            c.close()
            if not existed: append_event(cid,'member.joined',{'user_id':u['id']})
            return send(self,200,{'channel':chobj(ch)})
        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4] in ('leave','members','archive','unarchive'):
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            m=c.execute('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
            if parts[4]=='members':
                rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall()
                c.close(); return send(self,200,{'members':[userobj(x) for x in rows]})
            if parts[4]=='leave':
                existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])); c.commit(); c.close()
                if existed: append_event(cid,'member.left',{'user_id':u['id']})
                return send(self,200,{'channel':chobj(ch)})
            if not m or m['role']!='owner': c.close(); return send(self,403,{'error':'forbidden'})
            flag=1 if parts[4]=='archive' else 0
            c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,cid)); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close(); append_event(cid,'channel.archived' if flag else 'channel.unarchived',{'channel':chobj(ch)})
            return send(self,200,{'channel':chobj(ch)})
        return send(self,404,{'error':'not_found'})
    def do_DELETE(self):
        p=urlparse(self.path).path; parts=p.split('/'); u=self.auth()
        if not u:return send(self,401,{'error':'unauthorized'})
        if len(parts)==6 and parts[1:3]==['api','workspaces'] and parts[4]=='invitations':
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return send(self,403,{'error':'forbidden'})
            c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(parts[5],w['id'])); c.commit(); c.close()
            return send(self,200,{'deleted':True})
        if len(parts)==4 and parts[1:3]==['api','messages']:
            try: mid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not m: c.close(); return send(self,404,{'error':'not_found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            owner=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=? AND role="owner"',(ch['workspace_id'],u['id'])).fetchone()
            if m['author_id']!=u['id'] and not owner: c.close(); return send(self,403,{'error':'forbidden'})
            if not m['deleted']:
                c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,)); c.execute('DELETE FROM reactions WHERE message_id=?',(mid,)); c.commit(); cid=m['channel_id']; c.close()
                append_event(cid,'message.deleted',{'message_id':mid})
            else: c.close()
            return send(self,200,{'deleted':True})
        if len(parts)==6 and parts[1:3]==['api','messages'] and parts[4]=='reactions':
            try: mid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            from urllib.parse import unquote
            emoji=unquote(parts[5])
            c=db(); m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone()
            if not m:c.close(); return send(self,404,{'error':'not_found'})
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['channel_id'],u['id'])).fetchone()
            if ch['is_private'] and not cm:c.close(); return send(self,403,{'error':'forbidden'})
            cur=c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji)); removed=cur.rowcount
            c.commit()
            if removed: append_event(m['channel_id'],'reaction.removed',{'message_id':mid,'emoji':emoji,'user_id':u['id']})
            rows=c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji ORDER BY min(id)',(mid,)).fetchall()
            out=[{'emoji':z['emoji'],'count':z['n'],'user_ids':[q['user_id'] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=? ORDER BY id',(mid,z['emoji'])).fetchall()]} for z in rows]; c.close()
            return send(self,200,{'reactions':out})
        if len(parts)==6 and parts[1:3]==['api','workspaces'] and parts[4]=='groups':
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[5])).fetchone() if w else None
            if g:
                role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):c.close(); return send(self,403,{'error':'forbidden'})
                c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); c.commit()
            c.close(); return send(self,200,{'deleted':True})
        if len(parts)==5 and parts[1:3]==['api','messages'] and parts[4]=='pin':
            try: mid=int(parts[3])
            except:return send(self,404,{'error':'not_found'})
            c=db(); c.execute('DELETE FROM pins WHERE message_id=?',(mid,)); c.commit(); c.close(); return send(self,200,{'unpinned':True})
        return send(self,404,{'error':'not_found'})
    def do_PATCH(self):
        p=urlparse(self.path).path; parts=p.split('/')
        u=self.auth()
        if not u:return send(self,401,{'error':'unauthorized'})
        if len(parts)==6 and parts[1:3]==['api','workspaces'] and parts[4]=='groups':
            d=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[5])).fetchone() if w else None
            if not w or not g:c.close(); return send(self,404,{'error':'not_found'})
            role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if g['creator_id']!=u['id'] and (not role or role['role']!='owner'):c.close(); return send(self,403,{'error':'forbidden'})
            if 'name' in d and (not isinstance(d['name'],str) or not d['name']):c.close(); return send(self,400,{'error':'invalid_group'})
            if 'name' in d:c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
            if 'user_ids' in d:
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                for x in set(d['user_ids']): c.execute('INSERT OR IGNORE INTO group_members SELECT ?,user_id FROM members WHERE workspace_id=? AND user_id=?',(g['id'],w['id'],x))
            c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone(); out=groupobj(c,g); c.close(); return send(self,200,{'group':out})
        if len(parts)==4 and parts[1:3]==['api','messages']:
            try: mid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            d=self.body(); body=d.get('body')
            if not isinstance(body,str) or not body.strip(): return send(self,400,{'error':'empty_body'})
            c=db(); m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not m: c.close(); return send(self,404,{'error':'not_found'})
            if m['deleted']: c.close(); return send(self,409,{'error':'deleted'})
            if m['author_id']!=u['id']: c.close(); return send(self,403,{'error':'forbidden'})
            now=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,now,mid)); c.commit()
            m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            mo=msgobj(m,c); cid=m['channel_id']; c.close()
            append_event(cid,'message.updated',{'message':mo})
            return send(self,200,{'message':mo})
        if p=='/api/users/me':
            if not u:return send(self,401,{'error':'unauthorized'})
            d=self.body(); allowed={'display_name':(1,80),'timezone':(1,128),'avatar_url':(0,2048),'status_text':(0,100),'status_emoji':(0,64)}
            from zoneinfo import ZoneInfo
            for k,v in d.items():
                if k not in allowed or not isinstance(v,str) or not (allowed[k][0]<=len(v)<=allowed[k][1]): return send(self,400,{'error':'invalid_profile'})
                if k=='timezone':
                    try: ZoneInfo(v)
                    except: return send(self,400,{'error':'invalid_timezone'})
            c=db()
            if d:
                c.execute('UPDATE users SET '+','.join(k+'=?' for k in d)+' WHERE id=?',tuple(d.values())+(u['id'],)); c.commit()
            r=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.execute('INSERT INTO global_events(payload) VALUES(?)',(json.dumps({'type':'user.updated','user':userobj(r)}),)); c.commit(); c.close()
            return send(self,200,{'user':userobj(r)})

        if len(parts)==5 and parts[1:3]==['api','channels'] and parts[4]=='members':
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall()
            c.close(); return send(self,200,{'members':[userobj(x) for x in rows]})
        if len(parts)==4 and parts[1:3]==['api','channels']:
            try: cid=int(parts[3])
            except: return send(self,404,{'error':'not_found'})
            d=self.body(); c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:return send(self,404,{'error':'not_found'})
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone(); cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
            if ch['is_archived']:return send(self,423,{'error':'archived'})
            if len(d.get('topic',''))>250:return send(self,400,{'error':'invalid_topic'})
            if not cm and (not m or m['role']!='owner'): return send(self,403,{'error':'forbidden'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(d.get('topic',''),cid)); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close(); append_event(cid,'channel.updated',{'channel':chobj(ch)})
            return send(self,200,{'channel':chobj(ch)})
        if len(parts)==4 and parts[1:3]==['api','workspaces']:
            d=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not m or m['role'] not in ('owner','admin'):return send(self,403,{'error':'forbidden'})
            if 'join_mode' in d and d['join_mode'] not in ('open','invite_only'):return send(self,400,{'error':'invalid_join_mode'})
            vals=[]; args=[]
            if 'name' in d: vals.append('name=?'); args.append(d['name'])
            if 'join_mode' in d: vals.append('join_mode=?'); args.append(d['join_mode'])
            if vals:c.execute('UPDATE workspaces SET '+','.join(vals)+' WHERE id=?',(*args,w['id']))
            c.commit(); w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone(); c.close()
            return send(self,200,{'workspace':wsobj(w)})
        if len(parts)==6 and parts[1:3]==['api','workspaces'] and parts[4]=='members':
            d=self.body(); role=d.get('role')
            if role == 'owner' or role not in ('admin','member','guest'): return send(self,400,{'error':'invalid_role'})
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[3],)).fetchone()
            if not w:return send(self,404,{'error':'not_found'})
            try: tid=int(parts[5])
            except: return send(self,404,{'error':'not_found'})
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],tid)).fetchone()
            if not target:return send(self,404,{'error':'not_found'})
            if not actor or actor['role'] not in ('owner','admin'):return send(self,403,{'error':'forbidden'})
            if tid==u['id'] or target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):return send(self,403,{'error':'forbidden'})
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],tid)); c.commit(); c.close()
            return send(self,200,{'member':{'user_id':tid,'role':role}})
        return send(self,404,{'error':'not_found'})
if __name__=='__main__':
    port=int(sys.argv[1]); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

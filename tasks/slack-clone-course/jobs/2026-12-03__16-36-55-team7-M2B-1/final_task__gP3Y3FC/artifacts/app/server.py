#!/usr/bin/env python3
import json, os, re, sqlite3, sys, hashlib, secrets
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import base64, socket, time
from datetime import datetime, timezone

DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
def now(): return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,timeout=5); c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA busy_timeout=5000'); return c
def init():
    c=db()
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,mentions TEXT DEFAULT '[]');
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS reactions(id INTEGER PRIMARY KEY AUTOINCREMENT,message_id INTEGER,user_id INTEGER,emoji TEXT,UNIQUE(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT,created_at TEXT);
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,payload TEXT,created_at TEXT,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS dms(user1_id INTEGER,user2_id INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user1_id,user2_id));
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS online_users(user_id INTEGER PRIMARY KEY,last_seen REAL);
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);
    ''')
    try:
        c.execute("ALTER TABLE messages ADD COLUMN mentions TEXT DEFAULT '[]'")
    except sqlite3.OperationalError:
        pass
    try:c.execute("ALTER TABLE messages ADD COLUMN deleted INTEGER DEFAULT 0")
    except sqlite3.OperationalError:pass
    c.commit(); c.close()
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wsobj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def chobj(r): return {k:(bool(r[k]) if k in ('is_private','is_dm','is_archived') else r[k]) for k in ('id','workspace_id','name','is_private','is_dm','topic','is_archived')}
def cursor_encode(pos,cut):
    return base64.urlsafe_b64encode(json.dumps([int(pos),int(cut)]).encode()).decode()
def cursor_decode(x):
    try:
        a=json.loads(base64.urlsafe_b64decode(x.encode()).decode())
        if not isinstance(a,list) or len(a)!=2:return None
        return int(a[0]),int(a[1])
    except:return None

def append_event(channel_id,kind,payload):
    c=db(); c.execute('BEGIN IMMEDIATE')
    n=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(channel_id,)).fetchone()[0]
    ev={'type':kind,'event_id':n,'channel_id':int(channel_id),**payload}
    c.execute('INSERT INTO events VALUES(?,?,?,?)',(channel_id,n,json.dumps(ev),now()));c.commit();c.close();return ev
def wsframe(data,opcode=1):
    b=data.encode() if isinstance(data,str) else data; n=len(b)
    if n<126:h=bytes([0x80|opcode,n])
    elif n<65536:h=bytes([0x80|opcode,126])+n.to_bytes(2,'big')
    else:h=bytes([0x80|opcode,127])+n.to_bytes(8,'big')
    return h+b
def wsread(sock):
    h=sock.recv(2)
    if len(h)<2:return None,None
    ln=h[1]&127
    if ln==126:ln=int.from_bytes(sock.recv(2),'big')
    elif ln==127:ln=int.from_bytes(sock.recv(8),'big')
    mask=sock.recv(4) if h[1]&128 else b''
    b=sock.recv(ln); 
    if mask:b=bytes(x^mask[i%4] for i,x in enumerate(b))
    return h[0]&15,b
def can_access(c,ch,uid):
    return bool(c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],uid)).fetchone())
def resolve_mentions(c,ch,author,body):
    out=[]
    if re.search(r'(?<![\w@])@channel(?![\w])',body):
        out += [x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],author['id'])).fetchall()]
    ws=ch['workspace_id']
    for name in re.findall(r'(?<![\w@])@([A-Za-z0-9_]+)(?![\w@])',body):
        r=c.execute('SELECT u.id FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.username=?',(ws,name)).fetchone()
        if r and r['id']!=author['id'] and r['id'] not in out:out.append(r['id'])
    for handle in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_-]{2,32})',body):
        gr=c.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=?',(ws,handle)).fetchone()
        if gr:
            for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(gr['id'],)).fetchall():
                if x['user_id']!=author['id'] and x['user_id'] not in out and c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],x['user_id'])).fetchone():out.append(x['user_id'])
    if re.search(r'(?<![A-Za-z0-9_])@here(?![A-Za-z0-9_])',body, re.IGNORECASE):
        for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],author['id'])).fetchall():
            if c.execute('SELECT 1 FROM online_users WHERE user_id=? AND last_seen>0',(x['user_id'],)).fetchone() and x['user_id'] not in out:out.append(x['user_id'])
    return out
def readstate(c,ch,user):
    row=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(user['id'],ch['id'])).fetchone()
    last=row['last_read_event_id'] if row else 0
    head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(ch['id'],)).fetchone()['n']
    unread=c.execute("SELECT count(*) n FROM events e JOIN messages m ON m.id=CAST(json_extract(e.payload,'$.message.id') AS INTEGER) WHERE e.channel_id=? AND e.event_id>? AND m.author_id!=?",(ch['id'],last,user['id'])).fetchone()['n']
    mentions=c.execute("SELECT count(*) n FROM messages m JOIN events e ON e.channel_id=m.channel_id AND CAST(json_extract(e.payload,'$.message.id') AS INTEGER)=m.id AND e.event_id>? WHERE m.channel_id=? AND m.author_id!=? AND EXISTS (SELECT 1 FROM json_each(m.mentions) WHERE value=?)",(last,ch['id'],user['id'],user['id'])).fetchone()['n']
    return {'channel_id':ch['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':mentions}
def fileobj(r): return {'id':r['id'],'uploader_id':r['uploader_id'],'filename':r['filename'],'content_type':r['content_type'],'size':r['size'],'created_at':r['created_at']}
def reaction_list(c,message_id):
    rows=c.execute('SELECT emoji,user_id FROM reactions WHERE message_id=? ORDER BY id',(message_id,)).fetchall()
    out=[]
    for r in rows:
        x=next((z for z in out if z['emoji']==r['emoji']),None)
        if not x:x={'emoji':r['emoji'],'count':0,'user_ids':[]};out.append(x)
        x['count']+=1;x['user_ids'].append(r['user_id'])
    return out
def msgobj(c,r):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    replies=c.execute('SELECT count(*) n FROM messages WHERE parent_id=?',(r['id'],)).fetchone()['n']
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[fileobj(x) for x in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':reaction_list(c,r['id']),'mentions':json.loads(r['mentions'] or '[]')}

class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def sendj(self,code,obj):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def readj(self):
        try: return json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
        except: return {}
    def auth(self):
        h=self.headers.get('Authorization','')
        if not h.startswith('Bearer '): return None
        c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h[7:],)).fetchone(); c.close(); return r
    def need(self):
        u=self.auth()
        if not u: self.sendj(401,{'error':'unauthorized'})
        return u
    def do_GET(self):
        parsed=urlparse(self.path); p=parsed.path; parts=p.strip('/').split('/')
        if p=='/api/ws':
            tok=parse_qs(parsed.query).get('token',[''])[0]
            if tok.startswith('Bearer '):tok=tok[7:]
            c=db();valid=c.execute('SELECT 1 FROM tokens WHERE token=?',(tok,)).fetchone();c.close()
            if not valid:self.send_response(401);self.send_header('Content-Length','0');self.end_headers();return
            key=self.headers.get('Sec-WebSocket-Key')
            if not key:self.send_response(400);self.end_headers();return
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
            subs={}; gc0=db(); global_last=gc0.execute('SELECT COALESCE(MAX(id),0) FROM global_events').fetchone()[0]; gc0.close(); self.connection.settimeout(.15)
            oc=db();ou=oc.execute('SELECT user_id FROM tokens WHERE token=?',(tok,)).fetchone();
            if ou: oc.execute('INSERT OR REPLACE INTO online_users VALUES(?,?)',(ou['user_id'],time.time()));oc.commit()
            oc.close()
            try:
                while True:
                    if ou:
                        hb=db();hb.execute('UPDATE online_users SET last_seen=? WHERE user_id=?',(time.time(),ou['user_id']));hb.commit();hb.close()
                    try:
                        op,b=wsread(self.connection)
                        if op is not None:
                            if op==8:self.connection.sendall(wsframe(b or b'',8));break
                            if op==9:self.connection.sendall(wsframe(b or b'',10))
                            if op==1:
                                q=json.loads(b.decode()); typ=q.get('type'); ch=int(q.get('channel_id'))
                                c=db(); head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch,)).fetchone()[0];c.close()
                                if typ=='subscribe':
                                    if ou:
                                        hb=db();hb.execute('INSERT OR REPLACE INTO online_users VALUES(?,?)',(ou['user_id'],time.time()));hb.commit();hb.close()
                                    subs[ch]=head;self.connection.sendall(wsframe(json.dumps({'type':'subscribed','channel_id':ch,'head_event_id':head})))
                                elif typ=='resume':
                                    since=int(q.get('since_event_id',0));c=db(); evs=c.execute('SELECT payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(ch,since)).fetchall();head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch,)).fetchone()[0];c.close()
                                    for e in evs:self.connection.sendall(wsframe(e['payload']))
                                    subs[ch]=head;self.connection.sendall(wsframe(json.dumps({'type':'resumed','channel_id':ch,'head_event_id':head})))
                    except socket.timeout: pass
                    gc=db(); ge=gc.execute('SELECT id,payload FROM global_events WHERE id>? ORDER BY id',(global_last,)).fetchall();gc.close()
                    for g in ge:
                        self.connection.sendall(wsframe(g['payload'])); global_last=g['id']
                    for ch,last in list(subs.items()):
                        c=db();evs=c.execute('SELECT payload,event_id FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(ch,last)).fetchall();c.close()
                        for e in evs:self.connection.sendall(wsframe(e['payload']));subs[ch]=e['event_id']
            except Exception:pass
            if ou:
                try:
                    dc=db();dc.execute('UPDATE online_users SET last_seen=0 WHERE user_id=?',(ou['user_id'],));dc.commit();dc.close()
                except Exception:pass
            return

        if p=='/' or p=='/static/app.js' or p=='/static/app.css':
            path='/app/static/index.html' if p=='/' else '/app'+p
            try:b=open(path,'rb').read()
            except:self.send_response(404);self.end_headers();return
            self.send_response(200);self.send_header('Content-Type','text/html' if p=='/' else ('application/javascript' if p.endswith('.js') else 'text/css'));self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
        if p=='/api/health':
            self.sendj(200,{'status':'ok','node_id':int(self.server.server_port)-8000}); return
        if p=='/api/auth/me':
            u=self.need()
            if u:self.sendj(200,{'user':userobj(u)})
            return
        u=self.need()
        if not u:return
        c=db()
        if len(parts)==3 and parts[:2]==['api','channels']:
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            elif not isinstance(d.get('topic'),str) or len(d.get('topic',''))>250:self.sendj(400,{'error':'invalid topic'})
            else:
                m=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(); ow=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                if not m and (not ow or ow['owner_id']!=u['id']):self.sendj(403,{'error':'forbidden'})
                else:c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],ch['id']));c.commit();self.sendj(200,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            else:self.sendj(200,{'read_state':readstate(c,ch,u)})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});c.close();return
            if ch['is_dm'] and not can_access(c,ch,u['id']):self.sendj(403,{'error':'forbidden'});c.close();return
            q=dict(__import__('urllib.parse',fromlist=['parse_qsl']).parse_qsl(parsed.query)); lims=q.get('limit','50')
            try: lim=int(lims)
            except: lim=0
            cur=q.get('cursor'); pos=0; cut=c.execute('SELECT COALESCE(MAX(id),0) FROM messages').fetchone()[0]
            if lim<1 or lim>200:self.sendj(400,{'error':'invalid limit'});c.close();return
            if cur:
                z=cursor_decode(cur)
                if not z:self.sendj(400,{'error':'invalid cursor'});c.close();return
                pos,cut=z
            rs=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 AND id<=? ORDER BY id DESC LIMIT ? OFFSET ?',(ch['id'],cut,lim+1,pos)).fetchall()
            out=[msgobj(c,x) for x in rs[:lim]]; nxt=cursor_encode(pos+lim,cut) if len(rs)>lim else None
            self.sendj(200,{'messages':out,'next_cursor':nxt});c.close();return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='replies':
            par=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not par:self.sendj(404,{'error':'not found'});c.close();return
            q=dict(__import__('urllib.parse',fromlist=['parse_qsl']).parse_qsl(parsed.query)); 
            try:lim=int(q.get('limit','50'))
            except:lim=0
            if lim<1 or lim>200:self.sendj(400,{'error':'invalid limit'});c.close();return
            pos=0;cut=c.execute('SELECT COALESCE(MAX(id),0) FROM messages').fetchone()[0]
            if q.get('cursor'):
                z=cursor_decode(q['cursor'])
                if not z:self.sendj(400,{'error':'invalid cursor'});c.close();return
                pos,cut=z
            rs=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND id<=? ORDER BY id ASC LIMIT ? OFFSET ?',(par['id'],cut,lim+1,pos)).fetchall()
            self.sendj(200,{'replies':[msgobj(c,x) for x in rs[:lim]],'next_cursor':cursor_encode(pos+lim,cut) if len(rs)>lim else None});c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='pins':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});c.close();return
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});c.close();return
            q=dict(__import__('urllib.parse',fromlist=['parse_qsl']).parse_qsl(parsed.query))
            try:lim=int(q.get('limit','50'))
            except:lim=0
            if lim<1 or lim>200:self.sendj(400,{'error':'invalid limit'});c.close();return
            pos=0
            if q.get('cursor'):
                z=cursor_decode(q['cursor'])
                if not z:self.sendj(400,{'error':'invalid cursor'});c.close();return
                pos=z[0]
            rs=c.execute('SELECT p.message_id,p.pinned_by,p.pinned_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? AND m.deleted=0 ORDER BY p.pinned_at DESC LIMIT ? OFFSET ?',(ch['id'],lim+1,pos)).fetchall()
            out=[{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(x['message_id'],)).fetchone()),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rs[:lim]]
            self.sendj(200,{'pins':out,'next_cursor':cursor_encode(pos+lim,0) if len(rs)>lim else None});c.close();return
        if p=='/api/search':
            q=dict(__import__('urllib.parse',fromlist=['parse_qsl']).parse_qsl(parsed.query)); text=q.get('q','')
            try:lim=int(q.get('limit','50'))
            except:lim=0
            if lim<1 or lim>200:self.sendj(400,{'error':'invalid limit'});c.close();return
            pos=0;cut=c.execute('SELECT COALESCE(MAX(id),0) FROM messages').fetchone()[0]
            if q.get('cursor'):
                z=cursor_decode(q['cursor'])
                if not z:self.sendj(400,{'error':'invalid cursor'});c.close();return
                pos,cut=z
            sql="SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? WHERE m.id<=? AND m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))"
            args=[u['id'],cut,'%'+text+'%',u['id']]
            if q.get('workspace_id'): sql+=" AND ch.workspace_id=?"; args.append(q['workspace_id'])
            sql+=" ORDER BY m.id DESC LIMIT ? OFFSET ?"; args += [lim+1,pos]
            rs=c.execute(sql,args).fetchall()
            self.sendj(200,{'results':[msgobj(c,x) for x in rs[:lim]],'next_cursor':cursor_encode(pos+lim,cut) if len(rs)>lim else None});c.close();return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m:self.sendj(403,{'error':'forbidden'})
            else:
                gs=[]
                for g in c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall():
                    ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]
                    gs.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids})
                self.sendj(200,{'groups':gs})
            c.close();return
        if len(parts)==3 and parts[:2]==['api','files']:
            r=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone()
            if not r:self.sendj(404,{'error':'not found'})
            else:self.sendj(200,{'file':fileobj(r)})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','files'] and parts[3]=='download':
            r=c.execute('SELECT * FROM files WHERE id=?',(parts[2],)).fetchone()
            if not r:self.sendj(404,{'error':'not found'});c.close();return
            data=open(r['path'],'rb').read()
            self.send_response(200);self.send_header('Content-Type',r['content_type']);self.send_header('Content-Disposition','attachment; filename="'+r['filename']+'"');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);c.close();return
        if len(parts)==3 and parts[:2]==['api','users']:
            r=c.execute('SELECT * FROM users WHERE id=?',(parts[2],)).fetchone()
            if not r:self.sendj(404,{'error':'not found'})
            else:self.sendj(200,{'user':userobj(r)})
            c.close();return
        if len(parts)==3 and parts[:2]==['api','workspaces']:
            r=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not r:self.sendj(404,{'error':'not found'});c.close();return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(r['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});c.close();return
            inc=parsed.query in ('include_archived=1','include_archived=true')
            channels=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(r['id'],int(inc))).fetchall()
            visible=[]
            for x in channels:
                if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone() or r['owner_id']==u['id']:
                    visible.append(chobj(x))
            rs=[readstate(c,x,u) for x in channels if (not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone())]; self.sendj(200,{'workspace':wsobj(r),'channels':visible,'read_state':rs});c.close();return
        if p=='/api/workspaces':
            rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall()
            self.sendj(200,{'workspaces':[wsobj(x) for x in rows]}); c.close(); return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='members':
            r=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not r:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(r['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            ms=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(r['id'],)).fetchall()
            self.sendj(200,{'members':[dict(x) for x in ms]});c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='members':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            elif ch['is_dm'] and not can_access(c,ch,u['id']):self.sendj(403,{'error':'forbidden'})
            elif ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'})
            else:
                rs=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
                self.sendj(200,{'members':[userobj(x) for x in rs]})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'})
            else:
                import time as invitation_time
                rs=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses AND (expires_at IS NULL OR expires_at>?)',(w['id'],invitation_time.time())).fetchall()
                self.sendj(200,{'invitations':[dict(x) for x in rs]})
            c.close();return
        self.sendj(404,{'error':'not found'});c.close()
    def do_PATCH(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/'); d=self.readj(); u=self.need()
        if not u:return
        c=db()
        if len(parts)==5 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();g=w and c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone()
            if not g:self.sendj(404,{'error':'not found'})
            else:
                own=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(w['id'],)).fetchone()['owner_id']
                if u['id']!=g['creator_id'] and u['id']!=own:self.sendj(403,{'error':'forbidden'})
                else:
                    if 'name' in d:c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
                    if 'user_ids' in d:
                        c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],));c.executemany('INSERT OR IGNORE INTO group_members VALUES(?,?)',[(g['id'],x) for x in d['user_ids']])
                    c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone();ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()];self.sendj(200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids}})
            c.close();return
        if p=='/api/users/me':
            allowed={'display_name':(1,80),'status_text':(0,100),'status_emoji':(0,64),'avatar_url':(0,2048),'timezone':None}
            vals={}
            try:
                from zoneinfo import ZoneInfo
                for k,v in d.items():
                    if k not in allowed or not isinstance(v,str):raise ValueError()
                    if allowed[k] and not (allowed[k][0]<=len(v)<=allowed[k][1]):raise ValueError()
                    if k=='timezone':ZoneInfo(v)
                    vals[k]=v
            except: self.sendj(400,{'error':'invalid profile'});c.close();return
            if vals:
                c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),u['id']));c.commit()
            updated=userobj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())
            c.execute('INSERT INTO global_events(payload,created_at) VALUES(?,?)',(json.dumps({'type':'user.updated','user':updated}),now()));c.commit()
            self.sendj(200,{'user':updated});c.close();return
        if len(parts)==3 and parts[:2]==['api','channels']:
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});c.close();return
            if ch['is_archived']:self.sendj(423,{'error':'channel archived'});c.close();return
            topic=d.get('topic')
            if not isinstance(topic,str) or len(topic)>250:self.sendj(400,{'error':'invalid topic'});c.close();return
            member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
            owner=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if not member and (not owner or owner['owner_id']!=u['id']):self.sendj(403,{'error':'forbidden'})
            else:
                c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,ch['id']));c.commit();append_event(ch['id'],'channel.updated',{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
                self.sendj(200,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
            c.close();return
        if len(parts)==3 and parts[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            body=d.get('body')
            if not m:self.sendj(404,{'error':'not found'})
            elif m['deleted']:self.sendj(409,{'error':'message deleted'})
            elif m['author_id']!=u['id']:self.sendj(403,{'error':'forbidden'})
            elif not isinstance(body,str) or not body.strip():self.sendj(400,{'error':'empty body'})
            else:
                ts=now();c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,ts,m['id']));c.commit();r=c.execute('SELECT * FROM messages WHERE id=?',(m['id'],)).fetchone();ev=append_event(r['channel_id'],'message.updated',{'message':msgobj(c,r)});self.sendj(200,{'message':msgobj(c,r)})
            c.close();return
        if len(parts)==3 and parts[:2]==['api','workspaces']:
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'})
            elif d.get('join_mode') is not None and d['join_mode'] not in ('open','invite_only'):self.sendj(400,{'error':'invalid join mode'})
            else:
                sets=[];vals=[]
                if 'name' in d: sets.append('name=?');vals.append(d['name'])
                if 'join_mode' in d: sets.append('join_mode=?');vals.append(d['join_mode'])
                if sets:c.execute('UPDATE workspaces SET '+','.join(sets)+' WHERE id=?',(*vals,w['id']));c.commit()
                self.sendj(200,{'workspace':wsobj(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
            c.close();return
        if len(parts)==5 and parts[:2]==['api','workspaces'] and parts[3]=='members':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            if not w:self.sendj(404,{'error':'not found'});c.close();return
            actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],parts[4])).fetchone()
            role=d.get('role')
            if not target:self.sendj(404,{'error':'not found'})
            elif role=='owner':self.sendj(400,{'error':'owner requires transfer'})
            elif role not in ('admin','member','guest'):self.sendj(400,{'error':'invalid role'})
            elif not actor or actor['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'})
            elif role=='owner' or target['role']=='owner' or str(parts[4])==str(u['id']):self.sendj(403,{'error':'forbidden'})
            elif actor['role']=='admin' and target['role']=='admin':self.sendj(403,{'error':'forbidden'})
            else:
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],parts[4]));c.commit();self.sendj(200,{'member':{'user_id':int(parts[4]),'role':role}})
            c.close();return
        self.sendj(404,{'error':'not found'});c.close()
    def do_DELETE(self):
        p=urlparse(self.path).path;parts=p.strip('/').split('/');u=self.need()
        if not u:return
        c=db()
        if len(parts)==5 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();g=w and c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],parts[4])).fetchone()
            if g:
                own=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(w['id'],)).fetchone()['owner_id']
                if u['id'] not in (g['creator_id'],own):self.sendj(403,{'error':'forbidden'});c.close();return
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],));c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit()
            self.sendj(200,{'deleted':True});c.close();return
        if len(parts)==5 and parts[:2]==['api','workspaces'] and parts[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'})
            else:c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(parts[4],w['id']));c.commit();self.sendj(200,{'deleted':True})
            c.close();return
        if len(parts)==3 and parts[:2]==['api','messages']:
            m=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not m:self.sendj(404,{'error':'not found'})
            elif m['deleted']:self.sendj(200,{'deleted':True})
            else:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone();w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                if u['id']!=m['author_id'] and u['id']!=w['owner_id']:self.sendj(403,{'error':'forbidden'})
                else:
                    c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m['id'],));c.execute('DELETE FROM reactions WHERE message_id=?',(m['id'],));c.commit();append_event(ch['id'],'message.deleted',{'message_id':m['id']});self.sendj(200,{'deleted':True})
            c.close();return
        if len(parts)==5 and parts[:2]==['api','messages'] and parts[3]=='reactions':
            from urllib.parse import unquote
            m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone();emoji=unquote(parts[4])
            if not m:self.sendj(404,{'error':'not found'});c.close();return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});c.close();return
            hit=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji)).fetchone()
            if hit:
                c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji));c.commit()
                append_event(ch['id'],'reaction.removed',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            self.sendj(200,{'reactions':reaction_list(c,m['id'])});c.close();return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin':
            c.execute('DELETE FROM pins WHERE message_id=?',(parts[2],));c.commit();self.sendj(200,{'unpinned':True});c.close();return
        self.sendj(404,{'error':'not found'});c.close()
    def do_POST(self):
        p=urlparse(self.path).path; parts=p.strip('/').split('/')
        if p=='/api/files':
            u=self.need()
            if not u:return
            import cgi, io
            length=int(self.headers.get('Content-Length','0')); raw=self.rfile.read(length)
            form=cgi.FieldStorage(fp=io.BytesIO(raw),headers=self.headers,environ={'REQUEST_METHOD':'POST','CONTENT_TYPE':self.headers.get('Content-Type',''),'CONTENT_LENGTH':str(length)})
            if 'file' not in form or not getattr(form['file'],'filename',None):self.sendj(400,{'error':'missing file'});return
            part=form['file'];data=part.file.read()
            if len(data)>10485760:self.sendj(413,{'error':'file too large'});return
            path='/app/data/upload_'+secrets.token_hex(12);open(path,'wb').write(data);c=db();ts=now();c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],part.filename,part.type or 'application/octet-stream',len(data),ts,path));fid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.commit();r=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone();c.close();self.sendj(201,{'file':fileobj(r)});return
        d=self.readj()
        if p=='/api/auth/register':
            un=d.get('username'); pw=d.get('password')
            if not isinstance(un,str) or not re.fullmatch(r'[A-Za-z0-9_-]+',un) or not isinstance(pw,str) or len(pw)<8:self.sendj(400,{'error':'invalid input'});return
            c=db()
            try:
                c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),d.get('display_name') or un));c.commit()
                r=c.execute('SELECT * FROM users WHERE username=?',(un,)).fetchone(); t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();self.sendj(201,{'user':userobj(r),'token':t})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'duplicate username'})
            finally:c.close()
            return
        if p=='/api/auth/login':
            c=db();r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),hashlib.sha256(str(d.get('password','')).encode()).hexdigest())).fetchone()
            if not r:self.sendj(401,{'error':'invalid credentials'});c.close();return
            t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();c.close();self.sendj(200,{'user':userobj(r),'token':t});return
        u=self.need()
        if not u:return
        c=db()
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='transfer_ownership':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone(); a=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(); t=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],d.get('new_owner_id'))).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not a or a['role']!='owner':self.sendj(403,{'error':'forbidden'})
            elif not t or t['role']!='admin':self.sendj(400,{'error':'target must be admin'})
            else:
                c.execute('UPDATE members SET role=\'admin\' WHERE workspace_id=? AND user_id=?',(w['id'],u['id']));c.execute('UPDATE members SET role=\'owner\' WHERE workspace_id=? AND user_id=?',(w['id'],d['new_owner_id']));c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(d['new_owner_id'],w['id']));c.commit();self.sendj(200,{'workspace':wsobj(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='members':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            elif ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'})
            else:
                rs=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
                self.sendj(200,{'members':[userobj(x) for x in rs]})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='invitations':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'})
            else:
                target=d.get('invited_user_id')
                if not target and d.get('invited_username'):
                    q=c.execute('SELECT id FROM users WHERE username=?',(d['invited_username'],)).fetchone();target=q['id'] if q else None
                try: maxu=int(d.get('max_uses',1))
                except: maxu=0
                if maxu<1:self.sendj(400,{'error':'invalid max_uses'})
                else:
                    import time
                    code=secrets.token_urlsafe(12); exp=time.time()+int(d['expires_in_seconds']) if d.get('expires_in_seconds') is not None else None
                    c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],u['id'],exp,maxu,0,target));c.commit()
                    self.sendj(201,{'invitation':{'code':code,'workspace_id':w['id'],'max_uses':maxu,'uses':0,'invited_user_id':target,'expires_at':exp}})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','invitations'] and parts[3]=='accept':
            import time
            inv=c.execute('SELECT * FROM invitations WHERE code=?',(parts[2],)).fetchone()
            if not inv or inv['revoked'] or inv['uses'] >= (1 if inv['invited_user_id'] is not None else inv['max_uses']) or (inv['expires_at'] is not None and inv['expires_at']<=time.time()):self.sendj(404,{'error':'not found'})
            elif inv['invited_user_id'] is not None and inv['invited_user_id']!=u['id']:self.sendj(403,{'error':'wrong target'})
            else:
                c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(parts[2],));c.commit();self.sendj(200,{'workspace_id':inv['workspace_id'],'accepted':True})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='groups':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone();m=w and c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone();h=d.get('handle','')
            if not w:self.sendj(404,{'error':'not found'})
            elif not m:self.sendj(403,{'error':'forbidden'})
            elif not re.fullmatch(r'[a-z0-9_-]{2,32}',h):self.sendj(400,{'error':'invalid handle'})
            else:
                try:
                    c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],h,d.get('name',''),u['id']));gid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.executemany('INSERT OR IGNORE INTO group_members VALUES(?,?)',[(gid,x) for x in d.get('user_ids',[])]);c.commit();self.sendj(201,{'group':{'id':gid,'handle':h,'name':d.get('name',''),'member_user_ids':d.get('user_ids',[])}})
                except sqlite3.IntegrityError:self.sendj(409,{'error':'duplicate handle'})
            c.close();return
        if p=='/api/dms':
            other=d.get('user_id')
            if other is None:self.sendj(400,{'error':'user_id required'});c.close();return
            otherrow=c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone()
            if not otherrow:self.sendj(404,{'error':'not found'});c.close();return
            a,b=sorted((u['id'],int(other)))
            row=c.execute('SELECT channel_id FROM dms WHERE user1_id=? AND user2_id=?',(a,b)).fetchone()
            if row: self.sendj(200,{'channel_id':row['channel_id']});c.close();return
            c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(NULL,?,1)',('',)); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
            c.execute('INSERT INTO dms VALUES(?,?,?)',(a,b,cid));c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a));c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b));c.commit()
            self.sendj(200,{'channel_id':cid});c.close();return
        if p=='/api/workspaces':
            slug=d.get('slug',''); name=d.get('name')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not isinstance(name,str) or not name:self.sendj(400,{'error':'invalid workspace'});c.close();return
            try:
                c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,name,u['id'])); wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general'));cid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone();ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();self.sendj(201,{'workspace':wsobj(w),'general_channel':chobj(ch)})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'duplicate slug'})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','workspaces'] and parts[3]=='channels':
            w=c.execute('SELECT * FROM workspaces WHERE slug=?',(parts[2],)).fetchone()
            m=w and c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not w:self.sendj(404,{'error':'not found'})
            elif not m:self.sendj(403,{'error':'forbidden'})
            elif m['role']=='guest' or (bool(d.get('is_private')) and m['role'] not in ('owner','admin')):self.sendj(403,{'error':'forbidden'})
            elif not re.fullmatch(r'[a-z0-9-]{1,32}',str(d.get('name',''))) or len(str(d.get('topic','')))>250:self.sendj(400,{'error':'invalid channel'})
            else:
                try:
                    c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d['name'],int(bool(d.get('is_private'))),d.get('topic',''))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();self.sendj(201,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
                except sqlite3.IntegrityError:self.sendj(409,{'error':'duplicate channel'})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='reactions':
            m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(parts[2],)).fetchone(); emoji=d.get('emoji')
            if not m:self.sendj(404,{'error':'not found'});c.close();return
            ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});c.close();return
            if not isinstance(emoji,str) or not emoji:self.sendj(400,{'error':'emoji required'});c.close();return
            exists=c.execute('SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m['id'],u['id'],emoji)).fetchone()
            if not exists:
                c.execute('INSERT INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)',(m['id'],u['id'],emoji));c.commit()
                append_event(ch['id'],'reaction.added',{'message_id':m['id'],'emoji':emoji,'user_id':u['id']})
            self.sendj(200,{'reactions':reaction_list(c,m['id'])});c.close();return
        if len(parts)==4 and parts[:2]==['api','messages'] and parts[3]=='pin':
            m=c.execute('SELECT * FROM messages WHERE id=?',(parts[2],)).fetchone()
            if not m:self.sendj(404,{'error':'not found'})
            else:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(m['channel_id'],)).fetchone()
                if ch['is_archived']:self.sendj(423,{'error':'channel archived'})
                else:
                    ts=now();c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(m['id'],u['id'],ts));c.commit()
                    r=c.execute('SELECT * FROM pins WHERE message_id=?',(m['id'],)).fetchone()
                    self.sendj(200,{'pin':{'message_id':r['message_id'],'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']}})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='read':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            else:
                old=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
                val=max(int(d.get('last_read_event_id',0)),old['last_read_event_id'] if old else 0)
                c.execute('INSERT OR REPLACE INTO read_states VALUES(?,?,?)',(u['id'],ch['id'],val));c.commit();self.sendj(200,{'read_state':readstate(c,ch,u)})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='messages':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if ch and ch['is_dm'] and not can_access(c,ch,u['id']):self.sendj(403,{'error':'forbidden'});c.close();return
            body=d.get('body')
            if isinstance(body,str) and body.startswith('/') and not body.startswith('//'):
                cmd,*rest=body.split(' ',1); text=rest[0].strip() if rest else ''
                if cmd=='/me':
                    if not text:self.sendj(400,{'error':'text required'});c.close();return
                elif cmd=='/shrug':
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif cmd=='/topic':
                    if len(text)>250:self.sendj(400,{'error':'invalid topic'});c.close();return
                    owner=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone();member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                    if not member and (not owner or owner['owner_id']!=u['id']):self.sendj(403,{'error':'forbidden'});c.close();return
                    if ch['is_archived']:self.sendj(423,{'error':'channel archived'});c.close();return
                    c.execute('UPDATE channels SET topic=? WHERE id=?',(text,ch['id']));c.commit();updated=chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone());append_event(ch['id'],'channel.updated',{'channel':updated});self.sendj(201,{'message':None,'channel':updated});c.close();return
                elif cmd=='/invite':
                    name=text[1:] if text.startswith('@') else text
                    target=c.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone()
                    if not target:self.sendj(404,{'error':'not found'});c.close();return
                    if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],target['id'])).fetchone():self.sendj(404,{'error':'not workspace member'});c.close();return
                    c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],target['id']));c.commit();self.sendj(201,{'message':None,'invited_user':userobj(target)});c.close();return
                elif cmd in ('/archive','/unarchive'):
                    owner=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                    if not owner or owner['owner_id']!=u['id']:self.sendj(403,{'error':'forbidden'});c.close();return
                    flag=1 if cmd=='/archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id']));c.commit();updated=chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone());append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':updated});self.sendj(201,{'message':None,'channel':updated});c.close();return
                else:self.sendj(400,{'error':'unknown command'});c.close();return
            if not ch:self.sendj(404,{'error':'not found'})
            elif ch['is_archived']:self.sendj(423,{'error':'channel archived'})
            elif not isinstance(body,str) or not body.strip():self.sendj(400,{'error':'empty body'})
            else:
                parent=d.get('parent_id')
                if parent is not None:
                    pr=c.execute('SELECT * FROM messages WHERE id=?',(parent,)).fetchone()
                    if not pr or pr['channel_id']!=ch['id']:self.sendj(400,{'error':'invalid parent'});c.close();return
                fids=d.get('file_ids',[])
                if not isinstance(fids,list):self.sendj(400,{'error':'invalid files'});c.close();return
                fr=[]
                for fid in fids:
                    rr=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
                    if not rr or rr['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():self.sendj(400,{'error':'invalid file'});c.close();return
                    fr.append(rr)
                ts=now();mentions=resolve_mentions(c,ch,u,body); c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,mentions) VALUES(?,?,?,?,?,?)',(ch['id'],u['id'],body,parent,ts,json.dumps(mentions)));mid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.executemany('INSERT INTO message_files VALUES(?,?)',[(mid,x['id']) for x in fr]);c.commit();append_event(ch['id'],'message.reply' if parent is not None else 'message.created',{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
                self.sendj(201,{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3] in ('leave','archive','unarchive'):
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'})
            elif parts[3]=='leave':
                existed=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id']));c.commit()
                if existed: append_event(ch['id'],'member.left',{'user_id':u['id']})
                self.sendj(200,{'channel':chobj(ch)})
            else:
                w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                if not w or w['owner_id']!=u['id']:self.sendj(403,{'error':'forbidden'})
                else:
                    flag=1 if parts[3]=='archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(flag,ch['id']));c.commit();append_event(ch['id'],'channel.archived' if flag else 'channel.unarchived',{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())});self.sendj(200,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
            c.close();return
        if len(parts)==4 and parts[:2]==['api','channels'] and parts[3]=='join':
            ch=c.execute('SELECT * FROM channels WHERE id=?',(parts[2],)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});c.close();return
            mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
            wr=c.execute('SELECT join_mode FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if not mem and wr and wr['join_mode']=='invite_only':self.sendj(403,{'error':'invite required'});c.close();return
            if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():self.sendj(403,{'error':'forbidden'});c.close();return
            if mem and mem['role']=='guest':self.sendj(403,{'error':'forbidden'});c.close();return
            if not mem:c.execute('INSERT INTO members VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'))
            before=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone();c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],u['id']));c.commit();
            if not before: append_event(ch['id'],'member.joined',{'user_id':u['id']})
            self.sendj(200,{'channel':chobj(ch)});c.close();return
        self.sendj(404,{'error':'not found'});c.close()
if __name__=='__main__':
    init(); port=int(sys.argv[1]); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

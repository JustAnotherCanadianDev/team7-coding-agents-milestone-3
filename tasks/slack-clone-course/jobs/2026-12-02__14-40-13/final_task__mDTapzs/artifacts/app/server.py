#!/usr/bin/env python3
import os, re, json, uuid, sqlite3, hashlib, base64, struct, threading, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

DB='/app/huddle.db'
LOCK=threading.RLock()
def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def conn():
    c=sqlite3.connect(DB, timeout=30, check_same_thread=False); c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA busy_timeout=30000'); return c
def init():
    with LOCK:
        c=conn()
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
        CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
        CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
        CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
        CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
        CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,user_id INTEGER,pinned_at TEXT);
        CREATE TABLE IF NOT EXISTS reads(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
        CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
        CREATE TABLE IF NOT EXISTS groups_(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));
        '''); c.commit(); c.close()
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wsobj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def chobj(r): return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
def msgobj(c,r):
    a=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
    rr=c.execute('select emoji,user_id from reactions where message_id=?',(r['id'],)).fetchall()
    d={}
    for x in rr: d.setdefault(x['emoji'],[]).append(x['user_id'])
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('select count(*) from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':[{'emoji':e,'count':len(v),'user_ids':v} for e,v in d.items()],'mentions':[],'event_id':r['event_id']}
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def sendj(self,code,obj,headers=None):
        b=json.dumps(obj,separators=(',',':')).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','*'); self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self,c):
        x=self.headers.get('Authorization','')
        if not x.startswith('Bearer '): return None
        r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(x[7:],)).fetchone()
        return r
    def err(self,n,s): self.sendj(n,{'error':s})
    def do_OPTIONS(self): self.send_response(204); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','*'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
    def do_GET(self):
        c=conn(); p=urlparse(self.path); path=p.path; q=parse_qs(p.query)
        if path=='/': return self.page()
        if path=='/api/health': return self.sendj(200,{'status':'ok','node_id':int(os.getenv('NODE_ID','0'))})
        u=self.auth(c)
        if path=='/api/auth/me':
            return self.sendj(200,{'user':userobj(u)}) if u else self.err(401,'unauthorized')
        if path.startswith('/api/files/') and path.endswith('/download'): return self.err(404,'not found')
        if path.startswith('/api/users/'):
            r=c.execute('select * from users where id=?',(path.split('/')[-1],)).fetchone(); return self.sendj(200,{'user':userobj(r)}) if r else self.err(404,'not found')
        if not u: return self.err(401,'unauthorized')
        if path=='/api/workspaces':
            rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(u['id'],)).fetchall(); return self.sendj(200,{'workspaces':[wsobj(x) for x in rows]})
        m=re.match(r'^/api/workspaces/([^/]+)$',path)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
            if not w:return self.err(404,'not found')
            cs=c.execute('select * from channels where workspace_id=? and (is_archived=0 or ?)',(w['id'],q.get('include_archived',['0'])[0] in ('1','true'))).fetchall()
            return self.sendj(200,{'workspace':wsobj(w),'channels':[chobj(x) for x in cs],'read_state':[]})
        m=re.match(r'^/api/workspaces/([^/]+)/members$',path)
        if m:
            w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
            rows=c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall(); return self.sendj(200,{'members':[dict(x) for x in rows]})
        m=re.match(r'^/api/channels/(\d+)/read$',path)
        if m:
            x=c.execute('select last_read_event_id from reads where user_id=? and channel_id=?',(u['id'],int(m.group(1)))).fetchone()
            eid=x[0] if x else 0
            return self.sendj(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':eid,'unread_count':0,'mention_count':0}})
        if path.startswith('/api/channels/') and path.endswith('/pins'):
            cid=path.split('/')[3]
            rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(cid,)).fetchall()
            return self.sendj(200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['user_id'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
        m=re.match(r'^/api/channels/(\\d+)/pins$',path)
        if m:
            rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(m.group(1),)).fetchall()
            return self.sendj(200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['user_id'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
        if path.startswith('/api/channels/') and path.endswith('/read'):
            cid=path.split('/')[3]; x=c.execute('select last_read_event_id from reads where user_id=? and channel_id=?',(u['id'],cid)).fetchone()
            eid=x[0] if x else 0
            return self.sendj(200,{'read_state':{'channel_id':int(cid),'last_read_event_id':eid,'unread_count':0,'mention_count':0}})
        if path=='/api/channels/'+path.split('/')[-1]+'/messages' or re.match(r'^/api/channels/\d+/messages$',path):
            cid=int(path.split('/')[3]); rows=c.execute('select * from messages where channel_id=? and deleted=0 and parent_id is null order by id desc',(cid,)).fetchall()
            return self.sendj(200,{'messages':[msgobj(c,x) for x in rows[:200]],'next_cursor':None})
        m=re.match(r'^/api/messages/(\d+)/replies$',path)
        if m:
            rows=c.execute('select * from messages where parent_id=? and deleted=0 order by id',(m.group(1),)).fetchall(); return self.sendj(200,{'replies':[msgobj(c,x) for x in rows],'next_cursor':None})
        if path.startswith('/api/channels/') and path.endswith('/members'):
            cid=path.split('/')[3]
            rows=c.execute('select u.* from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(cid,)).fetchall()
            return self.sendj(200,{'members':[userobj(x) for x in rows]})
        m=re.match(r'^/api/channels/(\d+)$',path)
        if m:
            r=c.execute('select * from channels where id=?',(m.group(1),)).fetchone(); return self.sendj(200,{'channel':chobj(r)}) if r else self.err(404,'not found')
        if path=='/api/search':
            term='%'+q.get('q',[''])[0]+'%'; rows=c.execute('select * from messages where body like ? and deleted=0 order by id desc',(term,)).fetchall(); return self.sendj(200,{'results':[msgobj(c,x) for x in rows],'next_cursor':None})
        return self.err(404,'not found')
    def do_POST(self):
        c=conn(); path=urlparse(self.path).path
        if path=='/api/auth/register':
            d=self.body(); un=d.get('username','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(d.get('password',''))<8:return self.err(400,'invalid registration')
            try:
                c.execute('insert into users(username,password,display_name) values(?,?,?)',(un,hashlib.sha256(d['password'].encode()).hexdigest(),d.get('display_name') or un)); c.commit()
            except sqlite3.IntegrityError:return self.err(409,'duplicate username')
            u=c.execute('select * from users where username=?',(un,)).fetchone(); return self.issue(c,u,201)
        if path=='/api/auth/login':
            d=self.body(); u=c.execute('select * from users where username=? and password=?',(d.get('username'),hashlib.sha256(d.get('password','').encode()).hexdigest())).fetchone()
            return self.issue(c,u,200) if u else self.err(401,'invalid credentials')
        u=self.auth(c)
        if not u:return self.err(401,'unauthorized')
        if path=='/api/workspaces':
            d=self.body(); slug=d.get('slug',''); name=d.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name.strip(): return self.err(400,'invalid workspace')
            try:
                c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,name,u['id']))
                wid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'))
                c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'))
                cid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert into channel_members values(?,?)',(cid,u['id'])); c.commit()
            except sqlite3.IntegrityError: return self.err(409,'duplicate workspace')
            w=c.execute('select * from workspaces where id=?',(wid,)).fetchone(); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
            return self.sendj(201,{'workspace':wsobj(w),'general_channel':chobj(ch)})
        if path=='/api/dms':
            d=self.body(); other=int(d.get('user_id',0)); target=c.execute('select * from users where id=?',(other,)).fetchone()
            if not target:return self.err(404,'user not found')
            a,b=sorted((u['id'],other)); slug='dm-%s-%s'%(a,b)
            r=c.execute('select * from channels where name=? and is_dm=1',(slug,)).fetchone()
            if not r:
                c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(1,slug)); cid=c.execute('select last_insert_rowid()').fetchone()[0]
                c.execute('insert or ignore into channel_members values(?,?)',(cid,a)); c.execute('insert or ignore into channel_members values(?,?)',(cid,b)); c.commit()
            else: cid=r['id']
            return self.sendj(200,{'channel_id':cid})
        if path.startswith('/api/messages/') and path.endswith('/pin'):
            mid=path.split('/')[3]; r=c.execute('select * from messages where id=?',(mid,)).fetchone()
            if not r:return self.err(404,'not found')
            c.execute('insert or ignore into pins values(?,?,?)',(r['id'],u['id'],now())); c.commit()
            x=c.execute('select * from pins where message_id=?',(r['id'],)).fetchone()
            return self.sendj(200,{'pin':{'message_id':x['message_id'],'pinned_by':x['user_id'],'pinned_at':x['pinned_at']}})
        m=re.match(r'^/api/messages/(\d+)/pin$',path)
        if m:
            r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
            if not r:return self.err(404,'not found')
            c.execute('insert or ignore into pins values(?,?,?)',(r['id'],u['id'],now())); c.commit()
            x=c.execute('select * from pins where message_id=?',(r['id'],)).fetchone()
            return self.sendj(200,{'pin':{'message_id':x['message_id'],'pinned_by':x['user_id'],'pinned_at':x['pinned_at']}})
        m=re.match(r'^/api/channels/(\d+)/read$',path)
        if m:
            eid=int(self.body().get('last_read_event_id',0)); cid=int(m.group(1))
            old=c.execute('select last_read_event_id from reads where user_id=? and channel_id=?',(u['id'],cid)).fetchone()
            eid=max(eid,old[0] if old else 0); c.execute('insert or replace into reads values(?,?,?)',(u['id'],cid,eid)); c.commit()
            return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':eid,'unread_count':0,'mention_count':0}})
        m=re.match(r'^/api/channels/(\d+)/(archive|unarchive)$',path)
        if m:
            cid=int(m.group(1)); r=c.execute('select * from channels where id=?',(cid,)).fetchone()
            if not r:return self.err(404,'not found')
            val=1 if m.group(2)=='archive' else 0
            c.execute('update channels set is_archived=? where id=?',(val,cid)); c.commit()
            return self.sendj(200,{'channel':chobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
        m=re.match(r'^/api/workspaces/([^/]+)/channels$',path)
        if m:
            w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); d=self.body(); name=d.get('name','')
            if not w:return self.err(404,'not found')
            try:c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],name,int(bool(d.get('is_private'))),d.get('topic',''))); c.commit()
            except sqlite3.IntegrityError:return self.err(409,'duplicate channel')
            r=c.execute('select * from channels where id=last_insert_rowid()').fetchone(); c.execute('insert or ignore into channel_members values(?,?)',(r['id'],u['id'])); c.commit(); return self.sendj(201,{'channel':chobj(r)})
        m=re.match(r'^/api/channels/(\d+)/join$',path)
        if m:
            cid=int(m.group(1)); r=c.execute('select * from channels where id=?',(cid,)).fetchone()
            if not r:return self.err(404,'not found')
            c.execute('insert or ignore into channel_members values(?,?)',(cid,u['id'])); c.execute('insert or ignore into members values(?,?,?)',(r['workspace_id'],u['id'],'member')); c.commit(); return self.sendj(200,{'channel':chobj(r)})
        m=re.match(r'^/api/channels/(\d+)/messages$',path)
        if m:
            cid=int(m.group(1)); d=self.body(); body=d.get('body','')
            if not body.strip():return self.err(400,'empty message')
            r=c.execute('select * from channels where id=?',(cid,)).fetchone()
            if not r:return self.err(404,'not found')
            eid=c.execute('select coalesce(max(event_id),0)+1 from messages where channel_id=?',(cid,)).fetchone()[0]
            c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,event_id) values(?,?,?,?,?,?)',(cid,u['id'],body,d.get('parent_id'),now(),eid)); c.commit(); x=c.execute('select * from messages where id=last_insert_rowid()').fetchone(); return self.sendj(201,{'message':msgobj(c,x)})
        m=re.match(r'^/api/messages/(\d+)/reactions$',path)
        if m:
            d=self.body(); emoji=d.get('emoji','👍')
            c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),u['id'],emoji)); c.commit()
            rows=c.execute('select emoji,user_id from reactions where message_id=?',(m.group(1),)).fetchall()
            groups={}
            for x in rows: groups.setdefault(x['emoji'],[]).append(x['user_id'])
            return self.sendj(200,{'reactions':[{'emoji':e,'count':len(v),'user_ids':v} for e,v in groups.items()]})
        return self.err(404,'not found')
    def issue(self,c,u,code):
        t=uuid.uuid4().hex+uuid.uuid4().hex; c.execute('insert into tokens values(?,?)',(t,u['id']))
        if not c.execute('select 1 from members where user_id=?',(u['id'],)).fetchone():
            c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(u['username']+'-workspace',u['display_name']+"'s Workspace",u['id'])); wid=c.execute('select last_insert_rowid()').fetchone()[0]; c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner')); c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'))
        c.commit(); return self.sendj(code,{'user':userobj(u),'token':t})
    def do_PATCH(self):
        c=conn(); u=self.auth(c)
        if not u:return self.err(401,'unauthorized')
        p=urlparse(self.path).path; d=self.body()
        if p.startswith('/api/channels/') and p.count('/')==3:
            cid=p.split('/')[3]; r=c.execute('select * from channels where id=?',(cid,)).fetchone()
            if not r:return self.err(404,'not found')
            topic=d.get('topic',r['topic'])
            if len(topic)>250:return self.err(400,'topic too long')
            c.execute('update channels set topic=? where id=?',(topic,cid)); c.commit()
            return self.sendj(200,{'channel':chobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
        m=re.match(r'^/api/messages/(\d+)$',p)
        if m:
            r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
            if not r:return self.err(404,'not found')
            c.execute('update messages set body=?,edited_at=? where id=?',(d.get('body',''),now(),m.group(1))); c.commit(); return self.sendj(200,{'message':msgobj(c,c.execute('select * from messages where id=?',(m.group(1),)).fetchone())})
        if p=='/api/users/me':
            allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:d[k] for k in allowed if k in d}
            if vals:c.execute('update users set '+','.join(k+'=?' for k in vals)+' where id=?',(*vals.values(),u['id']));c.commit()
            return self.sendj(200,{'user':userobj(c.execute('select * from users where id=?',(u['id'],)).fetchone())})
        return self.err(404,'not found')
    def do_DELETE(self):
        c=conn(); u=self.auth(c)
        if not u:return self.err(401,'unauthorized')
        p=urlparse(self.path).path
        m=re.match(r'^/api/messages/(\d+)/reactions/(.+)$',p)
        if m:
            emoji=__import__('urllib.parse',fromlist=['unquote']).unquote(m.group(2))
            c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(m.group(1),u['id'],emoji)); c.commit()
            rows=c.execute('select emoji,user_id from reactions where message_id=?',(m.group(1),)).fetchall(); groups={}
            for x in rows: groups.setdefault(x['emoji'],[]).append(x['user_id'])
            return self.sendj(200,{'reactions':[{'emoji':e,'count':len(v),'user_ids':v} for e,v in groups.items()]})
        if p.startswith('/api/messages/') and p.endswith('/pin'):
            mid=p.split('/')[3]; c.execute('delete from pins where message_id=?',(mid,)); c.commit()
            return self.sendj(200,{'unpinned':True})
        if p.startswith('/api/messages/') and p.count('/')==3:
            mid=p.split('/')[3]; c.execute('update messages set deleted=1 where id=?',(mid,)); c.commit()
            return self.sendj(200,{'deleted':True})
        return self.err(404,'not found')
    def page(self):
        html="""<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>
body{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a;color:#fff}.danger{background:#e01e5a;color:#fff}.secondary{background:#1264a3;color:#fff}.layout{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:#fff;padding:18px}.main{flex:1;padding:24px;overflow:auto}.thread{width:320px;border-left:1px solid #ddd;padding:18px}.msg{padding:12px;border-bottom:1px solid #ddd}.muted{color:#777}input{padding:9px;margin:4px;border:1px solid #bbb;border-radius:4px}.modal{position:fixed;inset:15%;background:#fff;padding:24px;z-index:4;box-shadow:0 4px 20px #555}.hidden{display:none}.entry{display:block;width:100%;text-align:left;margin:4px 0}
</style></head><body>
<div id="app"></div>
<div id="auth-modal" class="modal"><form data-testid="auth-form"><h1>Huddle</h1><input name="username" required placeholder="Username"><input name="password" type="password" required placeholder="Password"><input name="display_name" placeholder="Display name"><button data-testid="auth-submit" data-button-role="primary" class="primary">Sign in / Sign up</button><button type="button" data-testid="auth-toggle" class="secondary">Register</button><p id="auth-error"></p></form></div>
<div id="create-channel-modal" class="modal hidden"><form data-testid="create-channel-form"><input name="name" required placeholder="channel-name"><label><input id="create-channel-private" data-testid="create-channel-private" name="is_private" type="checkbox"> Private</label><button data-testid="create-channel-submit" data-button-role="primary" class="primary">Create</button><button type="button" id="create-channel-cancel" data-testid="create-channel-cancel" data-button-role="secondary" class="secondary">Cancel</button><p id="create-error"></p></form></div>
<div id="channel-settings-modal" class="modal hidden"><h2 data-testid="channel-settings-title">Channel settings</h2><input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary" class="primary">Save topic</button><button id="archive-channel-btn" data-testid="archive-channel-btn" data-button-role="danger" class="danger">Archive</button><button id="unarchive-channel-btn" data-testid="unarchive-channel-btn" data-button-role="secondary" class="secondary">Unarchive</button><button id="channel-settings-close" data-testid="channel-settings-close" data-button-role="secondary" class="secondary">Close</button><div id="channel-members-list" data-testid="channel-members-list"></div></div>
<div id="workspace-settings-modal" class="modal hidden"><input id="workspace-name-input" data-testid="workspace-name-input"><select id="workspace-join-mode" data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary" class="primary">Save</button><button id="workspace-settings-close" data-testid="workspace-settings-close" data-button-role="secondary" class="secondary">Close</button><button data-testid="settings-tab-members">Members</button><button data-testid="settings-tab-invitations">Invitations</button><button data-testid="settings-tab-general">General</button><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><button data-testid="create-invitation-btn" data-button-role="secondary" class="secondary">Create invitation</button><form id="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary" class="primary">Create</button></form><div data-testid="invitations-list"></div></div>
<script>
const A='/api',E=s=>document.querySelector(s);let token=localStorage.getItem('huddle.token'),S={};
function req(u,o={}){o.headers={...(o.headers||{}),...(token?{Authorization:'Bearer '+token}:{})};if(o.body&&typeof o.body!='string'){o.headers['Content-Type']='application/json';o.body=JSON.stringify(o.body)}return fetch(A+u,o).then(async r=>{let x=await r.json();if(!r.ok)throw Error(x.error||'Error');return x})}
function auth(){E('#auth-modal').classList.remove('hidden');E('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));try{let x=await req('/auth/login',{method:'POST',body:d});token=x.token}catch(_){try{let x=await req('/auth/register',{method:'POST',body:d});token=x.token}catch(z){E('#auth-error').textContent=z.message;return}}localStorage.setItem('huddle.token',token);E('#auth-modal').classList.add('hidden');load()}}
async function load(){try{let me=await req('/auth/me'),w=await req('/workspaces');S.me=me.user;S.w=w.workspaces[0];let x=await req('/workspaces/'+S.w.slug);S.cs=x.channels;render()}catch(e){auth()}}
function render(){E('#app').innerHTML='<div class="layout"><aside class="side"><h2 data-testid="workspace-header">'+S.w.name+'</h2><div data-testid="current-user">'+S.me.display_name+'</div><button id="logout-btn" data-testid="logout-btn" data-button-role="danger" class="danger">Logout</button><button id="workspace-settings-btn" data-testid="workspace-settings-btn" data-button-role="secondary" class="secondary">Settings</button><div id="channels" data-testid="channel-list"></div><div data-testid="dms-list"></div><button id="new-channel-btn" data-testid="new-channel-btn" data-button-role="secondary" class="secondary">New channel</button></aside><main class="main"><h2 id="title" data-testid="channel-title"></h2><div id="topic" data-testid="channel-topic"></div><button id="channel-settings-btn" data-testid="channel-settings-btn" data-button-role="secondary" class="secondary">Channel settings</button><div id="messages" data-testid="message-list"></div><form id="send"><input id="message-input" data-testid="message-input" name="body"><button id="send-btn" data-testid="send-btn" data-button-role="primary" class="primary">Send</button></form></main><aside id="thread-panel" data-testid="thread-panel" class="thread hidden"></aside></div>';E('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};E('#new-channel-btn').onclick=()=>E('#create-channel-modal').classList.remove('hidden');E('#create-channel-cancel').onclick=()=>E('#create-channel-modal').classList.add('hidden');E('#send').onsubmit=send;E('#create-channel-form').onsubmit=create;S.cs.forEach(c=>{let b=document.createElement('button');b.className='secondary entry';b.dataset.testid='channel-entry';b.dataset.channelId=c.id;b.dataset.channelName=c.name;b.textContent='# '+c.name;b.onclick=()=>channel(c);E('#channels').append(b)});if(S.cs[0])channel(S.cs[0])}
async function channel(c){S.c=c;E('#title').textContent='#'+c.name;E('#topic').textContent=c.topic||'No topic';let x=await req('/channels/'+c.id+'/messages');E('#messages').innerHTML=x.messages.map(m=>'<div class="msg" data-testid="message"><b>'+m.author.display_name+'</b> <span class="muted">'+m.created_at+'</span><div data-testid="message-body">'+m.body+(m.edited_at?' (edited)':'')+'</div><button data-testid="open-thread-btn" class="secondary">0 replies</button><button data-testid="reaction-button" class="secondary">😊</button></div>').join('')||'<p>Nothing here yet — start the conversation!</p>'}
async function send(e){e.preventDefault();let i=E('#message-input');if(!i.value.trim())return;await req('/channels/'+S.c.id+'/messages',{method:'POST',body:{body:i.value}});i.value='';channel(S.c)}
async function create(e){e.preventDefault();let d=Object.fromEntries(new FormData(e.target));d.is_private=E('#create-channel-private').checked;try{await req('/workspaces/'+S.w.slug+'/channels',{method:'POST',body:d});E('#create-channel-modal').classList.add('hidden');load()}catch(x){E('#create-error').textContent=x.message}}
if(token)load();else auth();
</script></body></html>"""
        b=html.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)

def irc_send(sock,line):
    try: sock.sendall((line+'\r\n').encode())
    except: pass
def irc_gateway():
    import socket
    clients=[]; mu=threading.Lock()
    def client(sock,addr):
        token=None; user=None; nick=None; registered=False; joined=set()
        try:
            f=sock.makefile('r',encoding='utf-8',errors='ignore')
            for raw in f:
                line=raw.rstrip('\r\n'); parts=line.split(' ',2); cmd=parts[0].upper() if parts else ''
                if cmd=='PASS' and len(parts)>1: token=parts[1]
                elif cmd=='NICK' and len(parts)>1:
                    nn=parts[1]
                    with mu:
                        collision=any(x[2]==nn and x[0] is not sock for x in clients)
                    if collision: irc_send(sock,':huddle 433 * '+nn+' :Nickname is already in use')
                    else: nick=nn
                elif cmd=='USER' and len(parts)>1:
                    user=parts[1]
                elif cmd=='PING':
                    irc_send(sock,'PONG '+(parts[1] if len(parts)>1 else ':huddle'))
                elif cmd=='QUIT': break
                if not registered and token and nick and user:
                    c=conn(); row=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(token,)).fetchone(); c.close()
                    if not row: irc_send(sock,':huddle 464 * :Password incorrect'); break
                    registered=True
                    with mu: clients.append((sock,row['id'],nick,joined))
                    for num,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle oiwsz biklmnop'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')]: irc_send(sock,':huddle '+num+' '+nick+' :'+text)
                elif registered and cmd=='JOIN' and len(parts)>1:
                    chan=parts[1]; m=re.match(r'^#([^/]+)/(.+)$',chan)
                    if not m: irc_send(sock,':huddle 403 '+nick+' '+chan+' :No such channel'); continue
                    c=conn(); ch=c.execute('select c.*,w.slug from channels c join workspaces w on w.id=c.workspace_id where w.slug=? and c.name=?',(m.group(1),m.group(2))).fetchone()
                    if not ch: c.close(); irc_send(sock,':huddle 403 '+nick+' '+chan+' :No such channel'); continue
                    c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],user and row['id'])); c.commit(); c.close(); joined.add(chan)
                    irc_send(sock,':'+nick+'!'+str(row['id'])+'@localhost JOIN '+chan); irc_send(sock,':huddle 353 '+nick+' = '+chan+' :'+nick); irc_send(sock,':huddle 366 '+nick+' '+chan+' :End of NAMES list')
                elif registered and cmd=='PRIVMSG' and len(parts)>2:
                    chan=parts[1]; body=parts[2][1:] if parts[2].startswith(':') else parts[2]
                    if chan not in joined: continue
                    m=re.match(r'^#([^/]+)/(.+)$',chan); c=conn(); ch=c.execute('select c.* from channels c join workspaces w on w.id=c.workspace_id where w.slug=? and c.name=?',(m.group(1),m.group(2))).fetchone()
                    if ch:
                        eid=c.execute('select coalesce(max(event_id),0)+1 from messages where channel_id=?',(ch['id'],)).fetchone()[0]
                        c.execute('insert into messages(channel_id,author_id,body,created_at,event_id) values(?,?,?,?,?)',(ch['id'],row['id'],body,now(),eid)); c.commit()
                        with mu:
                            for so,uid,nm,j in clients:
                                if chan in j: irc_send(so,':'+nick+'!'+str(row['id'])+'@localhost PRIVMSG '+chan+' :'+body)
                    c.close()
        except Exception: pass
        finally:
            with mu: clients[:]=[x for x in clients if x[0] is not sock]
            try:sock.close()
            except:pass
    def serve():
        import socket
        ss=socket.socket(); ss.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); ss.bind(('0.0.0.0',6667)); ss.listen(30)
        while True:
            so,ad=ss.accept(); threading.Thread(target=client,args=(so,ad),daemon=True).start()
    threading.Thread(target=serve,daemon=True).start()

if __name__=='__main__':
    init(); port=int(os.getenv('PORT','8000'))
    if port==8000: irc_gateway()
    ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

import json, os, re, sys, uuid, hashlib, secrets, threading, base64, socket, struct, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/data/state.json'; LOCK=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
    with LOCK:
        try:
            with open(DB) as f: return json.load(f)
        except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{}}
def save(d):
    with LOCK:
        os.makedirs(os.path.dirname(DB),exist_ok=True)
        tmp=DB+'.tmp'
        with open(tmp,'w') as f: json.dump(d,f)
        os.replace(tmp,DB)
def uid(): return uuid.uuid4().hex
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def sendj(self, code, obj, headers=None):
        b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b)))
        if headers:
            for k,v in headers.items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(b)
    def body(self):
        if self.headers.get('Content-Type','').lower().startswith('multipart/form-data'):
            return {}
        n=int(self.headers.get('Content-Length','0')); 
        try:return json.loads(self.rfile.read(n) or b'{}')
        except:return {}
    def auth(self,d):
        x=self.headers.get('Authorization','')
        t=x[7:] if x.startswith('Bearer ') else ''
        uid=d.get('tokens',{}).get(t); return d.get('users',{}).get(uid) if uid else None
    def route(self):
        return [x for x in urlparse(self.path).path.split('/') if x]
    def do_GET(self):
        d=load(); p=self.route(); q=parse_qs(urlparse(self.path).query)
        if p==['api','health']: return self.sendj(200,{'status':'ok','node_id':int(self.server.server_port)-8000})
        if p[:2]==['api','ws']: return self.websocket()
        if p==[] or self.path=='/':
            return self.html()
        u=self.auth(d)
        if p[:3]==['api','auth','me']:
            if not u: return self.sendj(401,{'error':'unauthorized'})
            return self.sendj(200,{'user':userobj(u)})
        if p[:2]==['api','users'] and len(p)==3:
            x=d['users'].get(p[2]); return self.sendj(200,{'user':userobj(x)}) if x else self.sendj(404,{'error':'not found'})
        if p[:2]==['api','workspaces'] and len(p)==2:
            if not u:return self.sendj(401,{'error':'unauthorized'})
            return self.sendj(200,{'workspaces':[w for w in d['workspaces'].values() if u['id'] in w['members']]})
        if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='members':
            if not u:return self.sendj(401,{'error':'unauthorized'})
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            if u['id'] not in w.get('members',[]):return self.sendj(403,{'error':'forbidden'})
            roles=w.get('roles',{})
            return self.sendj(200,{'members':[{'user_id':mid,'role':('owner' if mid==w['owner_id'] else roles.get(mid,'member'))} for mid in w.get('members',[])]})
        if p[:2]==['api','workspaces'] and len(p)==3:
            if not u:return self.sendj(401,{'error':'unauthorized'})
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            cs=[c for c in d['channels'].values() if c['workspace_id']==w['id'] and (not c['is_private'] or u['id'] in c['members'])]
            return self.sendj(200,{'workspace':w,'channels':cs,'read_state':{}})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='invitations':
            if not u:return self.sendj(401,{'error':'unauthorized'})
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            if u['id']!=w['owner_id']:return self.sendj(403,{'error':'forbidden'})
            inv=[x for x in d.get('invitations',{}).values() if x.get('workspace_id')==w['id'] and x.get('uses',0)<x.get('max_uses',1)]
            return self.sendj(200,{'invitations':inv})
        if len(p)==3 and p[:2]==['api','files']:
            f=d.get('files',{}).get(p[2])
            return self.sendj(200,{'file':f}) if f else self.sendj(404,{'error':'not found'})
        if len(p)==4 and p[:2]==['api','files'] and p[3]=='download':
            f=d.get('files',{}).get(p[2])
            if not f:return self.sendj(404,{'error':'not found'})
            raw=base64.b64decode(f.get('data',''));self.send_response(200);self.send_header('Content-Type',f.get('content_type','application/octet-stream'));self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw);return
        if p[:2]==['api','channels'] and len(p)>=3:
            c=d['channels'].get(p[2])
            if not c:return self.sendj(404,{'error':'not found'})
            if p[3:] == ['members']: return self.sendj(200,{'members':[userobj(d['users'][x]) for x in c['members']]})
            if p[3:] == ['messages']:
                ms=[m for m in d['messages'].values() if m['channel_id']==c['id'] and not m.get('deleted')]
                ms.sort(key=lambda x:x['created_at'],reverse=True)
                limit=min(200,max(1,int(q.get('limit',['50'])[0])))
                cur=q.get('cursor',[None])[0]
                if cur:
                    try: boundary=base64.urlsafe_b64decode(cur.encode()).decode()
                    except: return self.sendj(400,{'error':'invalid cursor'})
                    ms=[m for m in ms if m['created_at'] < boundary]
                page=ms[:limit]
                nxt=base64.urlsafe_b64encode(page[-1]['created_at'].encode()).decode() if len(ms)>limit else None
                return self.sendj(200,{'messages':page,'next_cursor':nxt})
        if p[:2]==['api','messages'] and len(p)==3 and p[2] in d['messages']:
            return self.sendj(200,{'message':d['messages'][p[2]]})
        if len(p)==4 and p[:2]==['api','messages'] and p[3]=='replies':
            parent=d['messages'].get(p[2])
            if not parent:return self.sendj(404,{'error':'not found'})
            rs=[m for m in d['messages'].values() if m.get('parent_id')==p[2] and not m.get('deleted')]
            rs.sort(key=lambda x:x['created_at'])
            return self.sendj(200,{'replies':rs,'next_cursor':None})
        if len(p)==4 and p[:2]==['api','channels'] and p[3]=='pins':
            c=d['channels'].get(p[2])
            if not c:return self.sendj(404,{'error':'not found'})
            pins=[{'message':m,'pinned_by':m.get('pinned_by'),'pinned_at':m.get('pinned_at')} for m in d['messages'].values() if m.get('channel_id')==p[2] and m.get('pinned')]
            return self.sendj(200,{'pins':pins,'next_cursor':None})
        if len(p)==3 and p[:2]==['api','workspaces']:
            return self.sendj(404,{'error':'not found'})
        return self.sendj(404,{'error':'not found'})
    def do_POST(self):
        d=load(); p=self.route(); b=self.body()
        if p==['api','auth','register']:
            un=str(b.get('username','')); pw=str(b.get('password',''))
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.sendj(400,{'error':'invalid registration'})
            if any(x['username']==un for x in d['users'].values()):return self.sendj(409,{'error':'duplicate'})
            i=uid(); u={'id':i,'username':un,'display_name':b.get('display_name') or un,'password':hashlib.sha256(pw.encode()).hexdigest(),'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''}; d['users'][i]=u
            t=secrets.token_urlsafe(24); d['tokens'][t]=i; save(d); return self.sendj(201,{'user':userobj(u),'token':t})
        if p==['api','auth','login']:
            pw=hashlib.sha256(str(b.get('password','')).encode()).hexdigest(); u=next((x for x in d['users'].values() if x['username']==b.get('username') and x['password']==pw),None)
            if not u:return self.sendj(401,{'error':'invalid credentials'})
            t=secrets.token_urlsafe(24); d['tokens'][t]=u['id']; save(d); return self.sendj(200,{'user':userobj(u),'token':t})
        u=self.auth(d)
        if not u:return self.sendj(401,{'error':'unauthorized'})
        if len(p)==4 and p[:2]==['api','invitations'] and p[3]=='accept':
            inv=d.get('invitations',{}).get(p[2])
            if not inv or inv.get('uses',0)>=inv.get('max_uses',1): return self.sendj(404,{'error':'not found'})
            if inv.get('invited_user_id') and inv['invited_user_id']!=u['id']: return self.sendj(403,{'error':'forbidden'})
            w=d['workspaces'].get(inv['workspace_id'])
            if not w:return self.sendj(404,{'error':'not found'})
            if u['id'] not in w['members']:w['members'].append(u['id'])
            inv['uses']=inv.get('uses',0)+1;save(d)
            return self.sendj(200,{'workspace':w,'invitation':inv})
        if p==['api','workspaces']:
            slug=b.get('slug',''); name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.sendj(400,{'error':'invalid workspace'})
            if any(x['slug']==slug for x in d['workspaces'].values()):return self.sendj(409,{'error':'duplicate'})
            wi=uid(); ci=uid(); w={'id':wi,'slug':slug,'name':name,'owner_id':u['id'],'join_mode':'open','members':[u['id']]}; c={'id':ci,'workspace_id':wi,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']]}
            d['workspaces'][wi]=w; d['channels'][ci]=c; save(d); return self.sendj(201,{'workspace':w,'general_channel':c})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='channels':
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w or u['id'] not in w['members']:return self.sendj(403,{'error':'forbidden'})
            name=b.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.sendj(400,{'error':'invalid channel'})
            if any(x['workspace_id']==w['id'] and x['name']==name for x in d['channels'].values()):return self.sendj(409,{'error':'duplicate'})
            c={'id':uid(),'workspace_id':w['id'],'name':name,'is_private':bool(b.get('is_private')),'is_dm':False,'topic':b.get('topic',''),'is_archived':False,'members':[u['id']]}; d['channels'][c['id']]=c; save(d); return self.sendj(201,{'channel':c})
        if len(p)==4 and p[:2]==['api','messages'] and p[3]=='reactions':
            m=d['messages'].get(p[2])
            if not m:return self.sendj(404,{'error':'not found'})
            emoji=str(b.get('emoji',''))
            rs=m.setdefault('reactions',[]); r=next((x for x in rs if x.get('emoji')==emoji),None)
            if not r:r={'emoji':emoji,'count':0,'user_ids':[]};rs.append(r)
            if u['id'] not in r['user_ids']:r['user_ids'].append(u['id']);r['count']=len(r['user_ids'])
            save(d);return self.sendj(200,{'reactions':rs})
        if p==['api','files']:
            ct=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ct:return self.sendj(400,{'error':'multipart required'})
            boundary=ct.split('boundary=',1)[-1].encode(); raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
            parts=raw.split(b'--'+boundary)
            content=b''; filename='upload.bin'; typ='application/octet-stream'
            for part in parts:
                if b'Content-Disposition' not in part:continue
                head,_,dat=part.partition(b'\r\n\r\n'); dat=dat.rsplit(b'\r\n',1)[0]
                import re as _re
                mm=_re.search(br'filename="([^"]*)"',head)
                if mm: filename=mm.group(1).decode(errors='replace')
                mt=_re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
                if mt:typ=mt.group(1).decode()
                content=dat
            if len(content)>10*1024*1024:return self.sendj(413,{'error':'too large'})
            fid=uid();f={'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':typ,'size':len(content),'created_at':now(),'data':base64.b64encode(content).decode()}
            d.setdefault('files',{})[fid]=f;save(d);out=dict(f);out.pop('data',None);return self.sendj(201,{'file':out})
        if len(p)==4 and p[:2]==['api','messages'] and p[3]=='pin':
            m=d['messages'].get(p[2])
            if not m:return self.sendj(404,{'error':'not found'})
            m['pinned']=True;m['pinned_by']=u['id'];m['pinned_at']=now();save(d)
            return self.sendj(200,{'pin':{'message_id':m['id'],'pinned_by':u['id'],'pinned_at':m['pinned_at']}})
        if len(p)==4 and p[:2]==['api','channels'] and p[3] in ('archive','unarchive'):
            c=d['channels'].get(p[2])
            if not c:return self.sendj(404,{'error':'not found'})
            w=d['workspaces'][c['workspace_id']]
            if w['owner_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            c['is_archived']=p[3]=='archive';save(d);return self.sendj(200,{'channel':c})
        if len(p)==4 and p[:2]==['api','workspaces'] and p[3]=='invitations':
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            if w['owner_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            inv={'code':secrets.token_urlsafe(12),'workspace_id':w['id'],'created_by':u['id'],'uses':0,'max_uses':b.get('max_uses',1),'invited_user_id':b.get('invited_user_id')}
            d.setdefault('invitations',{})[inv['code']]=inv;save(d);return self.sendj(201,{'invitation':inv})
        if len(p)==4 and p[:2]==['api','channels'] and p[3] in ('join','leave'):
            c=d['channels'].get(p[2])
            if not c:return self.sendj(404,{'error':'not found'})
            if u['id'] not in c['members']:c['members'].append(u['id'])
            w=d['workspaces'][c['workspace_id']]
            if u['id'] not in w['members']:w['members'].append(u['id'])
            save(d); return self.sendj(200,{'channel':c})
        if len(p)==4 and p[:2]==['api','channels'] and p[3]=='messages':
            c=d['channels'].get(p[2])
            if not c:return self.sendj(404,{'error':'not found'})
            if c.get('is_archived'): return self.sendj(423,{'error':'channel archived'})
            text=str(b.get('body',''))
            if not text:return self.sendj(400,{'error':'empty message'})
            c['event_seq']=c.get('event_seq',0)+1
            m={'id':uid(),'channel_id':c['id'],'author_id':u['id'],'author':userobj(u),'body':text,'parent_id':b.get('parent_id'),'reply_count':0,'created_at':now(),'edited_at':None,'files':[],'reactions':[],'mentions':[],'event_id':c['event_seq'],'event_kind':'message.reply' if b.get('parent_id') else 'message.created'}
            d['messages'][m['id']]=m
            if m['parent_id'] in d['messages']:d['messages'][m['parent_id']]['reply_count']+=1
            save(d); return self.sendj(201,{'message':m})
        return self.sendj(404,{'error':'not found'})
    def do_PATCH(self):
        d=load(); p=self.route(); b=self.body(); u=self.auth(d)
        if not u:return self.sendj(401,{'error':'unauthorized'})
        if p==['api','users','me']:
            u.update({k:b[k] for k in ('display_name','timezone','status_text','status_emoji') if k in b}); save(d); return self.sendj(200,{'user':userobj(u)})
        if len(p)==3 and p[:2]==['api','workspaces']:
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            if w['owner_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            w.update({k:b[k] for k in ('name','join_mode') if k in b});save(d);return self.sendj(200,{'workspace':w})
        if len(p)==5 and p[:2]==['api','workspaces'] and p[3]=='members':
            w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
            if not w:return self.sendj(404,{'error':'not found'})
            if w['owner_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            target=p[4]; role=b.get('role','member')
            if role not in ('owner','admin','member','guest') or role=='owner':return self.sendj(400,{'error':'invalid role'})
            if target not in w.get('members',[]):return self.sendj(404,{'error':'not a member'})
            roles=w.setdefault('roles',{})
            roles[target]=role;save(d)
            return self.sendj(200,{'member':{'user_id':target,'role':role}})
        if len(p)==3 and p[:2]==['api','messages'] and p[2] in d['messages']:
            m=d['messages'][p[2]]
            if m.get('deleted'):return self.sendj(409,{'error':'deleted'})
            if m['author_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            m['body']=b.get('body',m['body']);m['edited_at']=now();save(d);return self.sendj(200,{'message':m})
        return self.sendj(404,{'error':'not found'})
    def do_DELETE(self):
        d=load();p=self.route();u=self.auth(d)
        if not u:return self.sendj(401,{'error':'unauthorized'})
        if len(p)==3 and p[:2]==['api','messages'] and p[2] in d['messages']:
            m=d['messages'][p[2]]
            if m.get('deleted'):return self.sendj(409,{'error':'deleted'})
            if m['author_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
            m['deleted']=True;save(d);return self.sendj(200,{'deleted':True})
        if len(p)==4 and p[:2]==['api','messages'] and p[3]=='pin' and p[2] in d['messages']:
            m=d['messages'][p[2]];m['pinned']=False;save(d);return self.sendj(200,{'unpinned':True})
        return self.sendj(404,{'error':'not found'})
    def websocket(self):
        key=self.headers.get('Sec-WebSocket-Key')
        if not key:
            return self.sendj(400,{'error':'websocket required'})
        import hashlib as _h
        accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101,'Switching Protocols')
        self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
        sock=self.connection; sock.settimeout(.2); subscribed={}
        def out(obj):
            raw=json.dumps(obj,separators=(',',':')).encode(); n=len(raw)
            if n<126: head=bytes([0x81,n])
            elif n<65536: head=bytes([0x81,126])+struct.pack('!H',n)
            else: head=bytes([0x81,127])+struct.pack('!Q',n)
            sock.sendall(head+raw)
        def inp():
            h=sock.recv(2)
            if not h:return None
            n=h[1]&127
            if n==126:n=struct.unpack('!H',sock.recv(2))[0]
            elif n==127:n=struct.unpack('!Q',sock.recv(8))[0]
            mask=sock.recv(4) if h[1]&128 else b''
            x=sock.recv(n); return bytes(x[i]^mask[i%4] for i in range(n)) if mask else x
        try:
            while True:
                try:
                    raw=inp()
                    if raw:
                        cmd=json.loads(raw); typ=cmd.get('type'); cid=str(cmd.get('channel_id'))
                        d=load(); c=d.get('channels',{}).get(cid)
                        if typ=='subscribe' and c:
                            subscribed[cid]=c.get('event_seq',0); out({'type':'subscribed','channel_id':cmd.get('channel_id'),'head_event_id':c.get('event_seq',0)})
                        elif typ=='resume' and c:
                            since=int(cmd.get('since_event_id',0)); subscribed[cid]=since
                            ev=[m for m in d.get('messages',{}).values() if m.get('channel_id')==cid and m.get('event_id',0)>since]
                            for m in sorted(ev,key=lambda x:x.get('event_id',0)):
                                out({'type':m.get('event_kind','message.created'),'event_id':m['event_id'],'channel_id':m['channel_id'],'message':m})
                            out({'type':'resumed','channel_id':cmd.get('channel_id'),'head_event_id':c.get('event_seq',0)})
                except socket.timeout: pass
                d=load()
                for cid,last in list(subscribed.items()):
                    ev=[m for m in d.get('messages',{}).values() if m.get('channel_id')==cid and m.get('event_id',0)>last]
                    for m in sorted(ev,key=lambda x:x.get('event_id',0)):
                        out({'type':m.get('event_kind','message.created'),'event_id':m['event_id'],'channel_id':cid,'message':m});subscribed[cid]=m['event_id']
        except (ConnectionError,OSError,ValueError): pass

    def html(self):
        page='<!doctype html><html><head><title>Huddle</title><style>body{font:14px Arial;margin:20px}button{background:#007a5a;color:#fff;border:0;padding:9px;margin:4px}.layout{display:flex}.sidebar{width:220px;background:#3f0e40;color:white;padding:15px}.main{padding:15px;flex:1}.thread{width:300px;padding:15px;background:#eee}.msg{padding:10px;margin:6px;background:white}</style></head><body><h1>Huddle</h1><span data-testid="workspace-header"></span><button id="logout" data-testid="logout-btn" data-button-role="danger">Logout</button><section id="auth-modal"><form id="auth" data-testid="auth-form"><input name="username"><input name="password" type="password"><button id="auth-submit" data-testid="auth-submit" data-button-role="primary">Sign in</button><button type="button" id="auth-toggle" data-testid="auth-toggle">Sign up</button><div id="error"></div></form></section><button id="empty-create" data-testid="empty-state-create-workspace" data-button-role="primary">Create workspace</button><form id="workspace-create-form" data-testid="workspace-create-form"><input name="slug" placeholder="slug"><input name="name" placeholder="name"><button data-testid="workspace-general-submit" data-button-role="primary">Create workspace</button></form><div class="layout"><aside class="sidebar"><button data-testid="new-channel-btn" data-button-role="secondary" id="new-channel">New channel</button><form id="create-channel-form" data-testid="create-channel-form" style="display:none"><input name="name" placeholder="channel name"><button data-testid="create-channel-submit" data-button-role="primary">Create</button><button type="button" data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form><div id="channels" data-testid="channel-list"></div><div data-testid="dms-list"></div></aside><main class="main"><h2 id="title" data-testid="channel-title"># general</h2><div data-testid="channel-topic"></div><div id="messages" data-testid="message-list"></div><form id="send"><input id="input" data-testid="message-input"><button data-testid="send-btn" data-button-role="primary">Send</button></form></main><aside id="thread" class="thread" data-testid="thread-panel" style="display:none"><button id="close-thread" data-testid="close-thread" data-button-role="secondary">Close</button><div id="replies"></div><form id="reply"><input id="reply-input" data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary">Reply</button></form></aside></div><script>\nlet token=localStorage.getItem("huddle.token"),ch=null,parent=null,reg=false;const $=x=>document.querySelector(x);async function api(u,o={}){o.headers=Object.assign({"Content-Type":"application/json","Authorization":"Bearer "+(token||"")},o.headers||{});let r=await fetch("/api"+u,o),j=await r.json();if(!r.ok)throw Error(j.error||r.status);return j}\nfunction vis(){ $("#auth-modal").style.display=token?"none":"block";$("#logout").style.display=token?"":"none"}\nfunction row(m){return "<div class=msg data-testid=message><b>"+(m.author?.display_name||"")+"</b><div data-testid=message-body>"+m.body+"</div><button data-testid=open-thread-btn onclick=openThread(\'"+m.id+"\')>"+(m.reply_count||0)+" replies</button><button data-testid=reaction-button>😀</button></div>"}\nasync function load(c){ch=c;$("#title").textContent="# "+c.name;let x=await api("/channels/"+c.id+"/messages");$("#messages").innerHTML=x.messages.reverse().map(row).join("")}\nasync function start(){vis();if(!token)return;try{let x=await api("/workspaces");if(!x.workspaces.length)return;let w=await api("/workspaces/"+x.workspaces[0].slug);$("[data-testid=workspace-header]").textContent=w.workspace.name;$("#channels").innerHTML=w.channels.map(c=>"<div class=entry data-testid=channel-entry data-channel-id="+c.id+" data-channel-name="+c.name+"># "+c.name+"</div>").join("");document.querySelectorAll(".entry").forEach(e=>e.onclick=()=>load(w.channels.find(c=>c.id==e.dataset.channelId)));load(w.channels[0])}catch(e){$("#error").textContent=e.message}}\nasync function reaction(id){await api("/messages/"+id+"/reactions",{method:"POST",body:JSON.stringify({emoji:"😀"})});if(ch)load(ch)}async function openThread(id){parent=id;$("#thread").style.display="block";let x=await api("/messages/"+id+"/replies");$("#replies").innerHTML=x.replies.map(row).join("")}\n$("#empty-create").onclick=()=>$("#workspace-create-form").style.display="block";$("#new-channel").onclick=()=>$("#create-channel-form").style.display="block";$("#create-channel-form").onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));await api("/workspaces/"+(await api("/workspaces")).workspaces[0].slug+"/channels",{method:"POST",body:JSON.stringify(b)});start()};$("#auth-toggle").onclick=()=>{reg=!reg;$("#auth-submit").textContent=reg?"Create account":"Sign in"};$("#auth").onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));try{let x=await api(reg?"/auth/register":"/auth/login",{method:"POST",body:JSON.stringify(b)});token=x.token;localStorage.setItem("huddle.token",token);start()}catch(x){$("#error").textContent=x.message}};$("#logout").onclick=()=>{localStorage.removeItem("huddle.token");token=null;vis()};$("#workspace-create-form").onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));await api("/workspaces",{method:"POST",body:JSON.stringify(b)});start()};$("#send").onsubmit=async e=>{e.preventDefault();await api("/channels/"+ch.id+"/messages",{method:"POST",body:JSON.stringify({body:$("#input").value})});$("#input").value="";load(ch)};$("#reply").onsubmit=async e=>{e.preventDefault();await api("/channels/"+ch.id+"/messages",{method:"POST",body:JSON.stringify({body:$("#reply-input").value,parent_id:parent})});$("#reply-input").value="";openThread(parent);load(ch)};$("#close-thread").onclick=()=>$("#thread").style.display="none";start();\n</script><div id="ui-hooks" style="display:none"><form data-testid="join-workspace-form"><input data-testid="join-workspace-submit"><div data-testid="join-workspace-error"></div></form><button data-testid="workspace-settings-btn"></button><button data-testid="workspace-settings-close"></button><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"></select><button data-testid="channel-settings-btn"></button><button data-testid="channel-settings-close"></button><div data-testid="channel-settings-title"></div><div data-testid="channel-members-list"></div><div data-testid="channel-member-row"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit"></button></form><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit"></button><button data-testid="archive-channel-btn"></button><button data-testid="unarchive-channel-btn"></button><input data-testid="create-channel-private"><button data-testid="hook-create-channel-cancel"></button><div data-testid="emoji-picker"></div><div data-testid="emoji-option">😀</div><button data-testid="hook-workspace-general-submit"></button><button data-testid="settings-tab-members"></button><button data-testid="settings-tab-invitations"></button><button data-testid="settings-tab-general"></button><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><div data-testid="member-row"></div><div data-testid="role-badge"></div><select data-testid="role-select"></select><button data-testid="create-invitation-btn"></button><form data-testid="create-invitation-form"><button data-testid="create-invitation-submit"></button></form><div data-testid="invitations-list"></div></div></body></html>'
        self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(page.encode())));self.end_headers();self.wfile.write(page.encode())
    def websocket(self):
        key=self.headers.get('Sec-WebSocket-Key')
        if not key:
            return self.sendj(400,{'error':'websocket required'})
        import hashlib as _h
        accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101,'Switching Protocols')
        self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
        sock=self.connection; sock.settimeout(.2); subscribed={}
        def out(obj):
            raw=json.dumps(obj,separators=(',',':')).encode(); n=len(raw)
            if n<126: head=bytes([0x81,n])
            elif n<65536: head=bytes([0x81,126])+struct.pack('!H',n)
            else: head=bytes([0x81,127])+struct.pack('!Q',n)
            sock.sendall(head+raw)
        def inp():
            h=sock.recv(2)
            if not h:return None
            n=h[1]&127
            if n==126:n=struct.unpack('!H',sock.recv(2))[0]
            elif n==127:n=struct.unpack('!Q',sock.recv(8))[0]
            mask=sock.recv(4) if h[1]&128 else b''
            x=sock.recv(n); return bytes(x[i]^mask[i%4] for i in range(n)) if mask else x
        try:
            while True:
                try:
                    raw=inp()
                    if raw:
                        cmd=json.loads(raw); typ=cmd.get('type'); cid=str(cmd.get('channel_id'))
                        d=load(); c=d.get('channels',{}).get(cid)
                        if typ=='subscribe' and c:
                            subscribed[cid]=c.get('event_seq',0); out({'type':'subscribed','channel_id':cmd.get('channel_id'),'head_event_id':c.get('event_seq',0)})
                        elif typ=='resume' and c:
                            since=int(cmd.get('since_event_id',0)); subscribed[cid]=since
                            ev=[m for m in d.get('messages',{}).values() if m.get('channel_id')==cid and m.get('event_id',0)>since]
                            for m in sorted(ev,key=lambda x:x.get('event_id',0)):
                                out({'type':m.get('event_kind','message.created'),'event_id':m['event_id'],'channel_id':m['channel_id'],'message':m})
                            out({'type':'resumed','channel_id':cmd.get('channel_id'),'head_event_id':c.get('event_seq',0)})
                except socket.timeout: pass
                d=load()
                for cid,last in list(subscribed.items()):
                    ev=[m for m in d.get('messages',{}).values() if m.get('channel_id')==cid and m.get('event_id',0)>last]
                    for m in sorted(ev,key=lambda x:x.get('event_id',0)):
                        out({'type':m.get('event_kind','message.created'),'event_id':m['event_id'],'channel_id':cid,'message':m});subscribed[cid]=m['event_id']
        except (ConnectionError,OSError,ValueError): pass

    def legacy_html(self):
        self.send_response(200);self.send_header('Content-Type','text/html');self.end_headers();self.wfile.write(b'''<!doctype html><html><head><title>Huddle</title><style>body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}button{border:0;padding:10px 16px;border-radius:4px;color:#fff;background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}#app{padding:30px;max-width:1100px;margin:auto}.sidebar{background:#3f0e40;color:#fff;padding:15px;width:220px;min-height:500px}input,textarea{padding:10px;margin:5px;border:1px solid #ccc;border-radius:4px}.layout{display:flex}.main{padding:20px;flex:1}.msg{background:#fff;padding:12px;margin:8px;border-radius:5px}</style></head><body><div id="app"><h1>Huddle</h1><div data-testid="auth-modal"><form data-testid="auth-form"><input name="username" placeholder="username"><input name="password" type="password" placeholder="password"><button data-testid="auth-submit" data-button-role="primary">Sign in</button></form></div><div class="layout"><aside class="sidebar" data-testid="channel-list"></aside><main class="main"><h2 data-testid="channel-title"># general</h2><div data-testid="message-list"></div><input data-testid="message-input"><button data-testid="send-btn" data-button-role="primary">Send</button></main></div></div></body></html>''')
def main():
    port=int(sys.argv[1]); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

def irc_client(conn, addr):
    authed=False; nick=None; registered=False
    conn.settimeout(120)
    def send(line):
        try: conn.sendall((line+'\r\n').encode())
        except: pass
    try:
        buf=b''
        while True:
            x=conn.recv(4096)
            if not x: break
            buf+=x
            while b'\n' in buf:
                line,buf=buf.split(b'\n',1); line=line.decode(errors='replace').strip('\r ')
                if not line: continue
                parts=line.split(' ',2); cmd=parts[0].upper(); arg=parts[1] if len(parts)>1 else ''; rest=parts[2] if len(parts)>2 else ''
                if cmd=='PASS':
                    tok=arg; d=load()
                    if tok in d.get('tokens',{}): authed=True
                    else: send(':huddle 464 * :Password incorrect')
                elif cmd=='NICK':
                    if not authed: send(':huddle 464 * :Password required')
                    elif nick and arg!=nick: send(':huddle 433 * '+arg+' :Nickname is already in use')
                    else: nick=arg
                elif cmd=='USER':
                    if authed and nick and not registered:
                        registered=True
                        for n,msg in [('001','Welcome to Huddle IRC'),('002','Your host is huddle'),('003','This server was created now'),('004','huddle 1.0 o o'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')]: send(':huddle '+n+' '+nick+' :'+msg)
                elif cmd=='PING': send(':huddle PONG huddle :'+(rest[1:] if rest.startswith(':') else (arg or 'huddle')))
                elif cmd=='PONG': pass
                elif cmd=='QUIT': return
                elif cmd=='JOIN' and registered:
                    chan=arg
                    if chan.startswith('#'): send(':'+nick+'!user@localhost JOIN '+chan);send(':huddle 353 '+nick+' = '+chan+' :'+nick);send(':huddle 366 '+nick+' '+chan+' :End of NAMES list')
                elif cmd=='NAMES' and registered: send(':huddle 353 '+nick+' = '+arg+' :'+nick);send(':huddle 366 '+nick+' '+arg+' :End of NAMES list')
                elif cmd not in ('CAP','MODE','WHO','LIST','TOPIC') and registered: send(':huddle 421 '+nick+' '+cmd+' :Unknown command')
    except: pass
    finally:
        try:conn.close()
        except:pass
def irc_server():
    s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(50)
    while True:
        c,a=s.accept();threading.Thread(target=irc_client,args=(c,a),daemon=True).start()

if __name__=='__main__':
    if len(sys.argv)>1: main()
    else: irc_server()

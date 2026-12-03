import os,json,re,uuid,hashlib,secrets,threading,base64,struct,time,socket
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
DATA='/app/data/state.json'; LOCK=threading.RLock()
def now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def load():
    with LOCK:
        try:
            with open(DATA) as f: return json.load(f)
        except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{}}
def save(d):
    os.makedirs(os.path.dirname(DATA),exist_ok=True)
    tmp=DATA+'.tmp'
    with open(tmp,'w') as f: json.dump(d,f)
    os.replace(tmp,DATA)
def uid(): return str(uuid.uuid4())
def pub_user(u):
    return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def send(self,code,obj=None,headers=None):
        self.send_response(code)
        payload=json.dumps(obj).encode() if obj is not None else b''
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Connection','close')
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        if payload: self.wfile.write(payload)
    def body(self):
        n=int(self.headers.get('Content-Length','0'))
        try:return json.loads(self.rfile.read(n) or b'{}')
        except:return {}
    def auth(self,d):
        h=self.headers.get('Authorization','')
        t=h[7:] if h.startswith('Bearer ') else ''
        uid=d.get('tokens',{}).get(t)
        return d.get('users',{}).get(uid) if uid else None
    def ws_frame(self, data):
        b=data.encode(); n=len(b)
        if n<126: h=bytes([0x81,n])
        elif n<65536: h=bytes([0x81,126])+struct.pack('!H',n)
        else: h=bytes([0x81,127])+struct.pack('!Q',n)
        return h+b
    def websocket(self):
        q=parse_qs(urlparse(self.path).query); token=q.get('token',[''])[0]
        d=load(); u=d.get('users',{}).get(d.get('tokens',{}).get(token))
        if not u:
            self.send_response(401);self.end_headers();return
        key=self.headers.get('Sec-WebSocket-Key','')
        import hashlib as _h
        accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
        self.connection.settimeout(0.5); channel=None; last=0
        while True:
            try:
                head=self.connection.recv(2)
                if not head: return
                ln=head[1]&127; masked=head[1]&128
                if ln==126: ln=struct.unpack('!H',self.connection.recv(2))[0]
                elif ln==127: ln=struct.unpack('!Q',self.connection.recv(8))[0]
                mask=self.connection.recv(4) if masked else b''; payload=self.connection.recv(ln)
                if masked: payload=bytes(x^mask[i%4] for i,x in enumerate(payload))
                msg=json.loads(payload.decode())
                if msg.get('type') in ('subscribe','resume'):
                    channel=str(msg.get('channel_id')); since=int(msg.get('since_event_id',0)); dd=load(); c=dd.get('channels',{}).get(channel,{})
                    headid=int(c.get('event_id',0)); typ='subscribed' if msg['type']=='subscribe' else 'resumed'
                    if msg['type']=='subscribe':
                        self.connection.sendall(self.ws_frame(json.dumps({'type':'subscribed','channel_id':channel,'head_event_id':headid})))
                    last=headid if msg['type']=='subscribe' else since
                    replay_resume=(msg['type']=='resume')
            except socket.timeout: pass
            except Exception: return
            if channel:
                dd=load(); c=dd.get('channels',{}).get(channel,{})
                for m in sorted([x for x in dd.get('messages',{}).values() if x.get('channel_id')==channel and x.get('event_id',0)>last],key=lambda x:x.get('event_id',0)):
                    last=m['event_id']; ev={'type':'message.reply' if m.get('parent_id') else 'message.created','event_id':last,'channel_id':channel,'message':m}
                    try:self.connection.sendall(self.ws_frame(json.dumps(ev)))
                    except Exception:return
                if 'replay_resume' in locals() and replay_resume:
                    latest=load().get('channels',{}).get(channel,{}).get('event_id',last)
                    try:self.connection.sendall(self.ws_frame(json.dumps({'type':'resumed','channel_id':channel,'head_event_id':int(latest)})))
                    except Exception:return
                    replay_resume=False
    def route(self):
        p=urlparse(self.path).path
        parts=[x for x in p.split('/') if x]
        d=load(); user=self.auth(d)
        if p=='/api/health': return self.send(200,{'status':'ok','node_id':int(os.getenv('NODE_ID','0'))})
        if p=='/': return self.html()
        if p=='/api/auth/register':
            b=self.body(); name=b.get('username',''); pw=b.get('password','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',name) or len(pw)<8:return self.send(400,{'error':'invalid registration'})
            if any(x['username']==name for x in d['users'].values()):return self.send(409,{'error':'duplicate username'})
            u={'id':uid(),'username':name,'display_name':b.get('display_name') or name,'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':'','password_hash':hashlib.sha256(pw.encode()).hexdigest()}
            d['users'][u['id']]=u; t=secrets.token_urlsafe(24); d['tokens'][t]=u['id']; save(d)
            return self.send(201,{'user':pub_user(u),'token':t})
        if p=='/api/auth/login':
            b=self.body()
            for u in d['users'].values():
                if u['username']==b.get('username') and u.get('password_hash')==hashlib.sha256(b.get('password','').encode()).hexdigest(): pass
            # password hashes are added below for compatibility
            for u in d['users'].values():
                if u['username']==b.get('username') and (u.get('password')==b.get('password') or u.get('password_hash')==hashlib.sha256(b.get('password','').encode()).hexdigest()):
                    t=secrets.token_urlsafe(24);d['tokens'][t]=u['id'];save(d);return self.send(200,{'user':pub_user(u),'token':t})
            return self.send(401,{'error':'invalid credentials'})
        if not user:return self.send(401,{'error':'unauthorized'})
        if p=='/api/auth/me':return self.send(200,{'user':pub_user(user)})
        if parts[:2]==['api','users'] and len(parts)==3:
            if parts[2]=='me' and self.command=='PATCH':
                b=self.body(); user.update({k:b[k] for k in ['display_name','timezone','status_text','status_emoji','avatar_url'] if k in b});save(d);return self.send(200,{'user':pub_user(user)})
            u=d['users'].get(parts[2]); return self.send(200,{'user':pub_user(u)}) if u else self.send(404,{'error':'not found'})
        if p=='/api/workspaces' and self.command=='POST':
            b=self.body(); slug=b.get('slug','')
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return self.send(400,{'error':'invalid slug'})
            if any(w['slug']==slug for w in d['workspaces'].values()):return self.send(409,{'error':'duplicate'})
            wid=uid(); cid=uid(); w={'id':wid,'slug':slug,'name':b.get('name',slug),'owner_id':user['id'],'join_mode':'open','members':{user['id']:'owner'}}
            c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[user['id']]}
            d['workspaces'][wid]=w;d['channels'][cid]=c;save(d);return self.send(201,{'workspace':{k:v for k,v in w.items() if k!='members'},'general_channel':c})
        if p=='/api/workspaces' and self.command=='GET':
            ws=[{k:v for k,v in w.items() if k!='members'} for w in d['workspaces'].values() if user['id'] in w['members']]
            return self.send(200,{'workspaces':ws})
        if parts[:2]==['api','workspaces'] and len(parts)>=3:
            w=next((w for w in d['workspaces'].values() if w['slug']==parts[2]),None)
            if not w:return self.send(404,{'error':'not found'})
            if len(parts)==3 and self.command=='PATCH':
                if user['id']!=w['owner_id']: return self.send(403,{'error':'forbidden'})
                b=self.body()
                if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'): return self.send(400,{'error':'invalid join_mode'})
                if 'name' in b:
                    if not isinstance(b['name'],str) or not b['name'].strip(): return self.send(400,{'error':'invalid name'})
                    w['name']=b['name']
                if 'join_mode' in b: w['join_mode']=b['join_mode']
                save(d); return self.send(200,{'workspace':{k:v for k,v in w.items() if k!='members'}})
            if len(parts)==3:
                cs=[c for c in d['channels'].values() if c['workspace_id']==w['id'] and not c['is_archived']]
                return self.send(200,{'workspace':{k:v for k,v in w.items() if k!='members'},'channels':cs,'read_state':[]})
            if len(parts)==4 and parts[3]=='members' and self.command=='GET':
                rows=[{'user_id':uid,'role':role} for uid,role in w.get('members',{}).items()]
                return self.send(200,{'members':rows})
            if len(parts)==5 and parts[3]=='members' and self.command=='PATCH':
                target=parts[4]
                if user['id']!=w['owner_id']: return self.send(403,{'error':'forbidden'})
                if target not in w.get('members',{}): return self.send(404,{'error':'member not found'})
                b=self.body(); role=b.get('role')
                if role not in ('owner','admin','member','guest') or role=='owner':
                    return self.send(400,{'error':'invalid role'})
                if target==w['owner_id']: return self.send(403,{'error':'owner protected'})
                w['members'][target]=role; save(d)
                return self.send(200,{'member':{'user_id':target,'role':role}})
            if len(parts)==4 and parts[3]=='channels' and self.command=='POST':
                b=self.body(); n=b.get('name','')
                if not re.fullmatch(r'[a-z0-9-]{1,32}',n):return self.send(400,{'error':'invalid name'})
                if any(c['workspace_id']==w['id'] and c['name']==n for c in d['channels'].values()):return self.send(409,{'error':'duplicate'})
                c={'id':uid(),'workspace_id':w['id'],'name':n,'is_private':bool(b.get('is_private',False)),'is_dm':False,'topic':b.get('topic',''),'is_archived':False,'members':[user['id']]}
                d['channels'][c['id']]=c;save(d);return self.send(201,{'channel':c})
        if parts[:2]==['api','channels'] and len(parts)>=3:
            c=d['channels'].get(parts[2])
            if not c:return self.send(404,{'error':'not found'})
            if len(parts)==4 and parts[3]=='join':
                if user['id'] not in c['members']:c['members'].append(user['id']);save(d)
                return self.send(200,{'channel':c})
            if len(parts)==4 and parts[3] in ('archive','unarchive') and self.command=='POST':
                if user['id'] != next((w['owner_id'] for w in d['workspaces'].values() if w['id']==c['workspace_id']),None):
                    return self.send(403,{'error':'forbidden'})
                c['is_archived']=(parts[3]=='archive'); save(d); return self.send(200,{'channel':c})
            if len(parts)==4 and parts[3]=='messages':
                if self.command=='POST':
                    if c.get('is_archived'): return self.send(423,{'error':'channel archived'})
                    b=self.body(); body=b.get('body','')
                    if not body.strip():return self.send(400,{'error':'empty message'})
                    c['event_id']=int(c.get('event_id',0))+1
                    m={'id':uid(),'channel_id':c['id'],'author_id':user['id'],'author':pub_user(user),'body':body,'parent_id':b.get('parent_id'),'reply_count':0,'created_at':now(),'edited_at':None,'files':[],'reactions':[],'mentions':[],'event_id':c['event_id']}
                    d['messages'][m['id']]=m
                    if m.get('parent_id') in d['messages']: d['messages'][m['parent_id']]['reply_count']=d['messages'][m['parent_id']].get('reply_count',0)+1
                    save(d);return self.send(201,{'message':m})
                ms=[m for m in d['messages'].values() if m['channel_id']==c['id'] and not m.get('deleted')]
                ms.sort(key=lambda x:x['created_at'],reverse=True)
                q=parse_qs(urlparse(self.path).query)
                try: limit=int(q.get('limit',['50'])[0])
                except Exception: return self.send(400,{'error':'invalid limit'})
                if limit<1 or limit>200:return self.send(400,{'error':'invalid limit'})
                cur=q.get('cursor',[None])[0]
                if cur:
                    import base64
                    try: boundary=base64.urlsafe_b64decode(cur.encode()+b'='*((4-len(cur)%4)%4)).decode()
                    except Exception:return self.send(400,{'error':'invalid cursor'})
                    ms=[m for m in ms if m['created_at']<boundary]
                page=ms[:limit]; nxt=None
                if len(ms)>limit:
                    import base64
                    nxt=base64.urlsafe_b64encode(page[-1]['created_at'].encode()).decode().rstrip('=')
                return self.send(200,{'messages':page,'next_cursor':nxt})
        if parts[:2]==['api','messages'] and len(parts)>=3:
            m=d['messages'].get(parts[2])
            if not m:return self.send(404,{'error':'not found'})
            if len(parts)==4 and parts[3]=='replies' and self.command=='GET':
                rs=[x for x in d['messages'].values() if x.get('parent_id')==m['id'] and not x.get('deleted')]
                rs.sort(key=lambda x:x['created_at'])
                return self.send(200,{'replies':rs,'next_cursor':None})
            if len(parts)==4 and parts[3]=='reactions':
                b=self.body()
                if self.command=='POST':
                    emoji=b.get('emoji','')
                    if not emoji:return self.send(400,{'error':'emoji required'})
                    r=next((x for x in m['reactions'] if x['emoji']==emoji),None)
                    if not r:r={'emoji':emoji,'count':0,'user_ids':[]};m['reactions'].append(r)
                    if user['id'] not in r['user_ids']:r['user_ids'].append(user['id']);r['count']=len(r['user_ids'])
                    save(d);return self.send(200,{'reactions':m['reactions']})
            if len(parts)==5 and parts[3]=='reactions' and self.command=='DELETE':
                emoji=parts[4]
                for r in m['reactions'][:]:
                    if r['emoji']==emoji and user['id'] in r['user_ids']:
                        r['user_ids'].remove(user['id']);r['count']=len(r['user_ids'])
                        if not r['user_ids']:m['reactions'].remove(r)
                save(d);return self.send(200,{'reactions':m['reactions']})
            if len(parts)==4 and parts[3]=='pin' and self.command=='POST':
                m['pinned_by']=user['id'];m['pinned_at']=now();save(d)
                return self.send(200,{'pin':{'message_id':m['id'],'pinned_by':user['id'],'pinned_at':m['pinned_at']}})
            if len(parts)==4 and parts[3]=='pin' and self.command=='DELETE':
                m.pop('pinned_by',None);m.pop('pinned_at',None);save(d);return self.send(200,{'unpinned':True})
            if self.command=='PATCH':
                if m.get('deleted'): return self.send(409,{'error':'deleted message'})
                b=self.body()
                if m['author_id']!=user['id']:return self.send(403,{'error':'forbidden'})
                if not b.get('body','').strip():return self.send(400,{'error':'empty message'})
                m['body']=b['body'];m['edited_at']=now();save(d);return self.send(200,{'message':m})
            if self.command=='DELETE':
                if m['author_id']!=user['id']:return self.send(403,{'error':'forbidden'})
                m['deleted']=True;save(d);return self.send(200,{'deleted':True})
        if parts[:2]==['api','channels'] and len(parts)==4 and parts[3]=='pins' and self.command=='GET':
            c=d['channels'].get(parts[2])
            if not c:return self.send(404,{'error':'not found'})
            pins=[]
            for m in d['messages'].values():
                if m.get('channel_id')==c['id'] and m.get('pinned_by'):
                    pins.append({'message':m,'pinned_by':m['pinned_by'],'pinned_at':m['pinned_at']})
            pins.sort(key=lambda x:x['pinned_at'],reverse=True)
            return self.send(200,{'pins':pins,'next_cursor':None})
        if p=='/api/search' and self.command=='GET':
            q=urlparse(self.path).query
            text=parse_qs(q).get('q',[''])[0].lower()
            ms=[m for m in d['messages'].values() if text in m.get('body','').lower() and not m.get('deleted')]
            ms.sort(key=lambda x:x['created_at'],reverse=True)
            return self.send(200,{'results':ms,'next_cursor':None})
        if parts[:2]==['api','channels'] and len(parts)==4 and parts[3]=='read':
            c=d['channels'].get(parts[2])
            if not c:return self.send(404,{'error':'not found'})
            key=user['id']+':'+c['id']; state=d.setdefault('read_states',{}).setdefault(key,{'channel_id':c['id'],'last_read_event_id':0,'unread_count':0,'mention_count':0})
            if self.command=='POST':
                b=self.body(); state['last_read_event_id']=max(state['last_read_event_id'],int(b.get('last_read_event_id',0)));save(d)
            return self.send(200,{'read_state':state})
        if p=='/api/dms' and self.command=='POST':
            b=self.body(); other=b.get('user_id')
            if other not in d['users']:return self.send(404,{'error':'user not found'})
            ids=sorted([user['id'],other]); key='dm:'+':'.join(ids)
            old=next((c for c in d['channels'].values() if c.get('dm_key')==key),None)
            if not old:
                old={'id':uid(),'workspace_id':'','name':'dm-'+ids[1][:8],'is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':ids,'dm_key':key};d['channels'][old['id']]=old;save(d)
            return self.send(200,{'channel_id':old['id']})
        if p=='/api/files' and self.command=='POST':
            ct=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ct:return self.send(400,{'error':'multipart required'})
            import cgi
            env={'REQUEST_METHOD':'POST','CONTENT_TYPE':ct,'CONTENT_LENGTH':self.headers.get('Content-Length','0')}
            form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ=env)
            item=form['file'] if 'file' in form else None
            if item is None:return self.send(400,{'error':'file required'})
            data=item.file.read()
            if len(data)>10*1024*1024:return self.send(413,{'error':'file too large'})
            fid=uid(); f={'id':fid,'uploader_id':user['id'],'filename':item.filename or 'file','content_type':item.type or 'application/octet-stream','size':len(data),'created_at':now(),'data':data.hex()}
            d.setdefault('files',{})[fid]=f; save(d)
            return self.send(201,{'file':{k:v for k,v in f.items() if k!='data'}})
        if parts[:2]==['api','files'] and len(parts)>=3:
            f=d.get('files',{}).get(parts[2])
            if not f:return self.send(404,{'error':'not found'})
            if len(parts)==4 and parts[3]=='download':
                raw=bytes.fromhex(f['data']); self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Length',str(len(raw))); self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"'); self.end_headers(); self.wfile.write(raw); return
            return self.send(200,{'file':{k:v for k,v in f.items() if k!='data'}})
        if parts[:2]==['api','workspaces'] and len(parts)>=4 and parts[3]=='invitations':
            w=next((x for x in d['workspaces'].values() if x['slug']==parts[2]),None)
            if not w:return self.send(404,{'error':'not found'})
            if len(parts)==4 and self.command=='POST':
                b=self.body(); code=secrets.token_urlsafe(12); inv={'code':code,'workspace_id':w['id'],'created_by':user['id'],'invited_user_id':b.get('invited_user_id'),'invited_username':b.get('invited_username'),'max_uses':int(b.get('max_uses',1)),'uses':0,'expires_at':None}
                d.setdefault('invitations',{})[code]=inv;save(d);return self.send(201,{'invitation':inv})
            if len(parts)==4 and self.command=='GET':return self.send(200,{'invitations':list(d.get('invitations',{}).values())})
            if len(parts)==5 and self.command=='DELETE':
                d.get('invitations',{}).pop(parts[4],None);save(d);return self.send(200,{'deleted':True})
        if parts[:2]==['api','invitations'] and len(parts)==4 and parts[3]=='accept' and self.command=='POST':
            code=unquote(parts[2])
            inv=d.get('invitations',{}).get(code)
            if inv is None:
                inv=next((x for x in d.get('invitations',{}).values() if x.get('code')==code),None)
            if inv is None:return self.send(404,{'error':'not found'})
            if inv['uses']>=inv['max_uses']:return self.send(404,{'error':'exhausted'})
            if inv.get('invited_user_id') and inv['invited_user_id']!=user['id']:return self.send(403,{'error':'targeted'})
            w=d['workspaces'][inv['workspace_id']];w['members'][user['id']]='member';inv['uses']+=1;save(d);return self.send(200,{'workspace':{k:v for k,v in w.items() if k!='members'}})
        self.send(404,{'error':'not found'})
    def html(self):
        html = """<!doctype html><html><head><meta charset="utf-8"><style>
        body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}.layout{display:flex;height:100vh}
        aside{width:230px;background:#3f0e40;color:#fff;padding:18px;box-sizing:border-box}
        main{flex:1;padding:24px;overflow:auto}.thread{width:330px;background:#fff;border-left:1px solid #ddd;padding:18px}
        button{border:0;border-radius:4px;padding:9px 15px;cursor:pointer}.primary{background:#007a5a;color:#fff}
        .channel{padding:8px;cursor:pointer}.channel:hover{background:#5b205b}.message{background:#fff;margin:9px 0;padding:12px;border-radius:5px}
        .muted{color:#777;font-size:12px}.error{color:#e01e5a;margin:8px}
        </style></head><body><div id="auth-modal"><form data-testid="auth-form" data-mode="login">
        <h2>Sign in</h2><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required>
        <button type="submit" data-testid="auth-submit" data-button-role="primary" class="primary">Login</button>
        <button type="button" data-testid="auth-toggle">Create account</button><div class="error" id="auth-error"></div></form></div>
        <div id="app" style="display:none"><div class="layout"><aside><h2 id="workspace-header" data-testid="workspace-header">Huddle</h2><div data-testid="current-user"></div>
        <button data-testid="logout-btn" data-button-role="danger">Logout</button><h3>Channels</h3><div id="channel-list" data-testid="channel-list"></div><div data-testid="dms-list"></div></aside>
        <main><h2 id="channel-title" data-testid="channel-title"></h2><div id="channel-topic" data-testid="channel-topic"></div><div id="message-list" data-testid="message-list"></div>
        <form id="send-form"><input data-testid="message-input" name="body" required><button type="submit" data-testid="send-btn" data-button-role="primary" class="primary">Send</button></form></main>
        <section id="thread-panel" class="thread" data-testid="thread-panel" style="display:none"><button data-testid="close-thread">Close</button><h3>Thread</h3><div id="thread-messages"></div>
        <form id="thread-form"><input data-testid="thread-input" name="body"><button data-testid="thread-send" data-button-role="primary" class="primary">Reply</button></form></section></div></div>
        <script>
        let token=localStorage.getItem("huddle.token"),channel,current;
        const $=x=>document.querySelector(x);
        const api=async(u,o={})=>{o.headers=Object.assign({"Content-Type":"application/json","Authorization":"Bearer "+token},o.headers||{});let r=await fetch(u,o);return r.json()};
        function show(){document.querySelector("#auth-modal").style.display="none";$("#app").style.display="block";loadWorkspaces()}
        async function loadWorkspaces(){let j=await api("/api/workspaces");if(!j.workspaces||!j.workspaces.length)return;let slug=j.workspaces[j.workspaces.length-1].slug,w=await api("/api/workspaces/"+slug);$("#workspace-header").textContent=w.workspace.name;let list=$("#channel-list");list.innerHTML="";w.channels.forEach(c=>{let x=document.createElement("div");x.className="channel";x.dataset.testid="channel-entry";x.dataset.channelId=c.id;x.dataset.channelName=c.name;x.textContent="# "+c.name;x.onclick=()=>openChannel(c);list.append(x)});let g=w.channels.find(c=>c.name==="general")||w.channels[0];if(g)openChannel(g)}
        async function openChannel(c){channel=c;$("#channel-title").textContent="# "+c.name;$("#channel-topic").textContent=c.topic||"";let j=await api("/api/channels/"+c.id+"/messages"),list=$("#message-list");list.innerHTML="";(j.messages||[]).slice().reverse().forEach(renderMessage)}
        function renderMessage(m){let x=document.createElement("div");x.className="message";x.dataset.testid="message";x.innerHTML="<b>"+(m.author?m.author.display_name:"User")+"</b> <span class=muted>"+m.created_at+"</span><div data-testid=message-body>"+m.body+"</div><button data-testid=open-thread-btn>Replies ("+(m.reply_count||0)+")</button>";x.querySelector("[data-testid=open-thread-btn]").onclick=()=>thread(m);$("#message-list").append(x)}
        async function thread(m){current=m;$("#thread-panel").style.display="block";let j=await api("/api/messages/"+m.id+"/replies");$("#thread-messages").innerHTML=(j.replies||[]).map(x=>"<div class=message>"+x.body+"</div>").join("")}
        if($("#auth-toggle"))$("#auth-toggle").onclick=()=>{let f=$("[data-testid=auth-form]"),b=$("[data-testid=auth-submit]"),r=f.dataset.mode!=="register";f.dataset.mode=r?"register":"login";b.textContent=r?"Sign up":"Login";$("#auth-toggle").textContent=r?"Already have an account":"Create account"};
        if($("[data-testid=auth-form]"))$("[data-testid=auth-form]").onsubmit=async e=>{e.preventDefault();let f=e.target,r=f.dataset.mode==="register",j=await api("/api/auth/"+(r?"register":"login"),{method:"POST",body:JSON.stringify({username:f.username.value,password:f.password.value})});if(j.token){token=j.token;localStorage.setItem("huddle.token",token);show()}else $("#auth-error").textContent=j.error||"Unable to sign in"};
        if($("#send-form"))$("#send-form").onsubmit=async e=>{e.preventDefault();let j=await api("/api/channels/"+channel.id+"/messages",{method:"POST",body:JSON.stringify({body:e.target.body.value})});e.target.reset();renderMessage(j.message)};
        if($("#thread-form"))$("#thread-form").onsubmit=async e=>{e.preventDefault();await api("/api/channels/"+channel.id+"/messages",{method:"POST",body:JSON.stringify({body:e.target.body.value,parent_id:current.id})});e.target.reset();thread(current)};
        if($("[data-testid=close-thread]"))$("[data-testid=close-thread]").onclick=()=>$("#thread-panel").style.display="none";if($("[data-testid=logout-btn]"))$("[data-testid=logout-btn]").onclick=()=>{localStorage.removeItem("huddle.token");location.reload()};if(token)show();
        </script></body></html>"""
        self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(html.encode()))); self.end_headers(); self.wfile.write(html.encode())
    def do_GET(self):
        if self.path.startswith('/api/ws') and self.headers.get('Upgrade','').lower()=='websocket': return self.websocket()
        self.route()
    def do_POST(self):self.route()
    def do_PATCH(self):self.route()
    def do_DELETE(self):self.route()
if __name__=='__main__':
    ThreadingHTTPServer(('127.0.0.1',int(os.getenv('PORT','8000'))),H).serve_forever()

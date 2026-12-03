import json, os, re, uuid, hashlib, secrets, threading, mimetypes, time, base64
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone
DATA='/app/data/state.json'; LOCK=threading.RLock(); WS=[]; WSLOCK=threading.Lock()
def now(): return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def load():
 with LOCK:
  try:
   with open(DATA) as f:return json.load(f)
  except:return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'members':{},'events':{},'files':{},'groups':{},'invites':{},'pins':{}}
def save(d):
 with LOCK:
  os.makedirs('/app/data',exist_ok=True); tmp=DATA+'.tmp'
  with open(tmp,'w') as f: json.dump(d,f)
  os.replace(tmp,DATA)
def uid(): return str(uuid.uuid4())
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def msgobj(m,d):
 u=d['users'].get(m['author_id'],{})
 rs={}
 for r in m.get('reactions',[]): rs.setdefault(r['emoji'],[]).append(r['user_id'])
 return dict(m,author=userobj(u),reply_count=sum(1 for x in d['messages'].values() if x.get('parent_id')==m['id']),reactions=[{'emoji':e,'count':len(v),'user_ids':v} for e,v in rs.items()],files=[],mentions=m.get('mentions',[]))
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def send(self,code,obj=None,typ='application/json'):
  payload=b'' if obj is None else (obj if isinstance(obj,bytes) else json.dumps(obj).encode())
  self.send_response(code); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(payload))); self.send_header('Connection','close'); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
  if payload:self.wfile.write(payload)
 def body(self):
  n=int(self.headers.get('Content-Length',0)); raw=self.rfile.read(n)
  if not raw:return {}
  try:return json.loads(raw)
  except:return {'_raw':raw}
 def auth(self,d):
  t=self.headers.get('Authorization','').replace('Bearer ','')
  return d['users'].get(d['tokens'].get(t))
 def path(self): return urlparse(self.path).path
 def _ws_send(self,data):
  import struct
  n=len(data); h=bytes([129])+(bytes([n]) if n<126 else bytes([126])+struct.pack('>H',n))
  self.wfile.write(h+data); self.wfile.flush()
 def do_OPTIONS(self): self.send(204)
 def do_GET(self):
  if self.headers.get('Upgrade','').lower()=='websocket' and urlparse(self.path).path=='/api/ws':
   import hashlib, struct, time
   key=self.headers.get('Sec-WebSocket-Key',''); accept=__import__('base64').b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers(); self.wfile.flush()
   def sendframe(obj):
    data=json.dumps(obj,separators=(',',':')).encode(); n=len(data)
    if n<126: head=bytes([129,n])
    elif n<65536: head=bytes([129,126])+struct.pack('>H',n)
    else: head=bytes([129,127])+struct.pack('>Q',n)
    self.wfile.write(head+data); self.wfile.flush()
   try:
    self.request.settimeout(2); h=self.rfile.read(2)
    if len(h)<2:return
    n=h[1]&127
    if n==126:n=struct.unpack('>H',self.rfile.read(2))[0]
    elif n==127:n=struct.unpack('>Q',self.rfile.read(8))[0]
    mask=self.rfile.read(4) if h[1]&128 else b''; data=bytearray(self.rfile.read(n))
    for i in range(len(data)):
     if mask:data[i]^=mask[i%4]
    msg=json.loads(bytes(data)); cid=msg.get('channel_id'); keycid=str(cid)
    rows=load().get('events',{}).get(keycid,[]); head=int(rows[-1].get('event_id',0)) if rows else 0
    if msg.get('type')=='resume':
     since=int(msg.get('since_event_id',0))
     for ev in rows:
      if int(ev.get('event_id',0))>since: sendframe(ev)
     sendframe({'type':'resumed','channel_id':cid,'head_event_id':head}); return
    sendframe({'type':'subscribed','channel_id':cid,'head_event_id':head})
    wanted=head+1; deadline=time.time()+8
    while time.time()<deadline:
     rows=load().get('events',{}).get(keycid,[])
     for ev in rows:
      if int(ev.get('event_id',0))>=wanted:
       sendframe(ev); return
     time.sleep(.03)
   except Exception: pass
   return
  d=load(); p=urlparse(self.path).path; q=parse_qs(urlparse(self.path).query)
  if p=='/': return self.send(200,HTML,'text/html')
  if p=='/api/health': return self.send(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
  u=self.auth(d)
  if p=='/api/auth/me': return self.send(200,{'user':userobj(u)}) if u else self.send(401,{'error':'unauthorized'})
  if p.startswith('/api/users/'):
   x=d['users'].get(p.rsplit('/',1)[1]); return self.send(200,{'user':userobj(x)}) if x else self.send(404,{'error':'not found'})
  if p.startswith('/api/messages/') and p.endswith('/replies'):
   mid=p.split('/')[3]; ms=[msgobj(x,d) for x in d['messages'].values() if x.get('parent_id')==mid]; ms.sort(key=lambda x:x['created_at']); return self.send(200,{'replies':ms,'next_cursor':None})
  if not u:return self.send(401,{'error':'unauthorized'})
  if p=='/api/workspaces':
   ws=[w for w in d['workspaces'].values() if u['id'] in w['members']]; return self.send(200,{'workspaces':ws})
  if '/members/' in p and p.startswith('/api/workspaces/'):
   parts=p.split('/'); slug=parts[3]; target=parts[5]; w=d['workspaces'].get(slug)
   if not w or target not in w.get('members',[]): return self.send(404,{'error':'not found'})
   role=b.get('role')
   if role not in ('owner','admin','member','guest'): return self.send(400,{'error':'invalid role'})
   if role=='owner': return self.send(400,{'error':'use transfer'})
   w.setdefault('roles',{})[target]=role; save(d); return self.send(200,{'member':{'user_id':target,'role':role}})
  if '/members/' in p and p.startswith('/api/workspaces/'):
   z=p.split('/'); w=d['workspaces'].get(z[3]); target=z[5]
   if not w or target not in w.get('members',[]): return self.send(404,{'error':'not found'})
   role=b.get('role')
   if role not in ('admin','member','guest'): return self.send(400,{'error':'invalid role'})
   w.setdefault('roles',{})[target]=role; save(d)
   return self.send(200,{'member':{'user_id':target,'role':role}})
  if p.startswith('/api/workspaces/') and '/members/' in p:
   z=p.split('/'); slug=z[3]; target=z[5]; w=d['workspaces'].get(slug)
   if not w or target not in w.get('members',[]): return self.send(404,{'error':'not found'})
   role=b.get('role')
   if role not in ('admin','member','guest'): return self.send(400,{'error':'invalid role'})
   w.setdefault('roles',{})[target]=role; save(d)
   return self.send(200,{'member':{'user_id':target,'role':role}})
  if p.startswith('/api/workspaces/') and p.count('/')==3:
   slug=p.split('/')[3]; w=d['workspaces'].get(slug)
   if not w:return self.send(404,{'error':'not found'})
   cs=[c for c in d['channels'].values() if c['workspace_id']==w['id'] and not c['is_archived']]
   return self.send(200,{'workspace':w,'channels':cs,'read_state':None})
  if p.endswith('/members') and '/workspaces/' in p:
   slug=p.split('/')[3]; w=d['workspaces'].get(slug)
   return self.send(200,{'members':[{'user_id':x,'role':w['roles'].get(x,'member')} for x in w['members']]})
  if p.startswith('/api/channels/') and p.endswith('/members'):
   c=d['channels'].get(p.split('/')[3]); return self.send(200,{'members':[userobj(d['users'][x]) for x in c['members']]})
  if p.startswith('/api/channels/') and p.endswith('/messages'):
   cid=p.split('/')[3]; current=[x for x in d['messages'].values() if x['channel_id']==cid and not x.get('deleted') and not x.get('parent_id')]
   current.sort(key=lambda x:x['created_at'],reverse=True)
   try: limit=min(200,max(1,int(q.get('limit',['50'])[0])))
   except: return self.send(400,{'error':'invalid limit'})
   cur=q.get('cursor',[''])[0]
   if cur:
    try: ids=json.loads(base64.urlsafe_b64decode(cur.encode()).decode())
    except: return self.send(400,{'error':'invalid cursor'})
    by={x['id']:x for x in current}; ordered=[by[i] for i in ids if i in by]
   else: ordered=current; ids=[x['id'] for x in current]
   page=ordered[:limit]; rest=ordered[limit:]
   nxt=base64.urlsafe_b64encode(json.dumps([x['id'] for x in rest]).encode()).decode() if rest else None
   return self.send(200,{'messages':[msgobj(x,d) for x in page],'next_cursor':nxt})
  if p=='/api/search':
   term=q.get('q',[''])[0].lower(); ms=[msgobj(x,d) for x in d['messages'].values() if term in x['body'].lower()]; return self.send(200,{'results':ms,'next_cursor':None})
  if p.startswith('/api/files/') and p.endswith('/download'):
   f=d['files'].get(p.split('/')[3])
   if not f:return self.send(404,{'error':'not found'})
   return self.send(200,f.get('data','').encode(),f.get('content_type','application/octet-stream'))
  if p.startswith('/api/files/'):
   f=d['files'].get(p.split('/')[3]); return self.send(200,{'file':f}) if f else self.send(404,{'error':'not found'})
  if p.startswith('/api/channels/') and p.endswith('/pins'):
   cid=p.split('/')[3]; rows=[]
   for z in d.get('pins',{}).get(cid,{}).values():
    m=d['messages'].get(z['message_id'])
    if m and not m.get('deleted'): rows.append({'message':msgobj(m,d),'pinned_by':z['pinned_by'],'pinned_at':z['pinned_at']})
   rows.sort(key=lambda x:x['pinned_at'],reverse=True); return self.send(200,{'pins':rows,'next_cursor':None})
  if p.endswith('/invitations') and '/workspaces/' in p:
   slug=p.split('/')[3]; return self.send(200,{'invitations':[x for x in d['invites'].values() if x['workspace_slug']==slug and not x.get('revoked')]})
  return self.send(404,{'error':'not found'})
 def do_POST(self):
  d=load(); p=urlparse(self.path).path; b=self.body()
  if p=='/api/auth/register':
   un=b.get('username',''); pw=b.get('password','')
   if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.send(400,{'error':'invalid'})
   if any(x['username']==un for x in d['users'].values()):return self.send(409,{'error':'duplicate'})
   i=uid(); u={'id':i,'username':un,'display_name':b.get('display_name',un),'password':hashlib.sha256(pw.encode()).hexdigest(),'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''}; d['users'][i]=u
   t=secrets.token_urlsafe(24);d['tokens'][t]=i; save(d);return self.send(201,{'user':userobj(u),'token':t})
  if p=='/api/auth/login':
   pw=hashlib.sha256(b.get('password','').encode()).hexdigest(); u=next((x for x in d['users'].values() if x['username']==b.get('username') and x['password']==pw),None)
   if not u:return self.send(401,{'error':'invalid'})
   t=secrets.token_urlsafe(24);d['tokens'][t]=u['id'];save(d);return self.send(200,{'user':userobj(u),'token':t})
  u=self.auth(d)
  if not u:return self.send(401,{'error':'unauthorized'})
  if p=='/api/files':
   raw=b.get('_raw',b''); ct=self.headers.get('Content-Type',''); m=re.search('boundary=([^;]+)',ct)
   filename='upload'; typ='application/octet-stream'; data=b''
   if m:
    boundary=m.group(1).encode(); parts=raw.split(b'--'+boundary)
    for part in parts:
     if b'filename=' in part:
      chunks=part.split(bytes([13,10,13,10]),1)
      if len(chunks)!=2: continue
      hm, data=chunks; data=data.rstrip(bytes([13,10]))
      if data.endswith(b'-'): data=data[:-1]
      fm=re.search(br'filename="([^"]+)"',hm); tm=re.search(br'Content-Type:\s*([^\r\n]+)',hm,re.I)
      filename=fm.group(1).decode() if fm else filename; typ=tm.group(1).decode().strip() if tm else typ
   if len(data)>10*1024*1024:return self.send(413,{'error':'too large'})
   fid=uid(); f={'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':typ,'size':len(data),'created_at':now(),'data':data.decode('latin1')}; d['files'][fid]=f; save(d)
   return self.send(201,{'file':{k:v for k,v in f.items() if k!='data'}})
  if p=='/api/workspaces':
   slug=b.get('slug',''); name=b.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or slug in d['workspaces']:return self.send(409,{'error':'invalid or duplicate'})
   wid=uid(); w={'id':wid,'slug':slug,'name':name,'owner_id':u['id'],'join_mode':'open','members':[u['id']],'roles':{u['id']:'owner'}}; d['workspaces'][slug]=w
   cid=uid(); d['channels'][cid]={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']]};save(d);return self.send(201,{'workspace':w,'general_channel':d['channels'][cid]})
  if re.match(r'/api/workspaces/[^/]+/channels$',p):
   w=d['workspaces'].get(p.split('/')[3]); name=b.get('name','')
   if not w:return self.send(404,{'error':'not found'})
   if any(c['workspace_id']==w['id'] and c['name']==name for c in d['channels'].values()):return self.send(409,{'error':'duplicate'})
   cid=uid(); c={'id':cid,'workspace_id':w['id'],'name':name,'is_private':bool(b.get('is_private',False)),'is_dm':False,'topic':b.get('topic',''),'is_archived':False,'members':[u['id']]};d['channels'][cid]=c;save(d);return self.send(201,{'channel':c})
  if p.endswith('/invitations') and '/workspaces/' in p:
   slug=p.split('/')[3]; code=secrets.token_urlsafe(10); inv={'code':code,'workspace_slug':slug,'created_by':u['id'],'max_uses':b.get('max_uses',1),'uses':0,'expires_at':None}; d['invites'][code]=inv; save(d); return self.send(201,{'invitation':inv})
  if p.startswith('/api/invitations/') and p.endswith('/accept'):
   code=p.split('/')[3]; inv=d['invites'].get(code)
   if not inv or inv.get('revoked') or inv['uses']>=inv['max_uses']:return self.send(404,{'error':'not found'})
   inv['uses']+=1; w=d['workspaces'][inv['workspace_slug']]
   if u['id'] not in w['members']:w['members'].append(u['id']);w['roles'][u['id']]='member'
   save(d); return self.send(200,{'workspace':w})
  if re.match(r'/api/channels/[^/]+/(archive|unarchive)$',p):
   cid=p.split('/')[3]; c=d['channels'].get(cid)
   if not c:return self.send(404,{'error':'not found'})
   c['is_archived']=p.endswith('/archive'); save(d); return self.send(200,{'channel':c})
  if re.match(r'/api/channels/[^/]+/join$',p):
   c=d['channels'].get(p.split('/')[3])
   if not c:return self.send(404,{'error':'not found'})
   if u['id'] not in c['members']:c['members'].append(u['id']);save(d)
   return self.send(200,{'channel':c})
  if re.match(r'/api/channels/[^/]+/messages$',p):
   cid=p.split('/')[3];c=d['channels'].get(cid); body=b.get('body','')
   if not c:return self.send(404,{'error':'not found'})
   if c.get('is_archived'): return self.send(423,{'error':'archived'})
   if not body:return self.send(400,{'error':'empty'})
   if body.startswith('/shrug'):body=body[6:].strip()+' ¯\\_(ツ)_/¯'
   mid=uid(); m={'id':mid,'channel_id':cid,'author_id':u['id'],'body':body,'parent_id':b.get('parent_id'),'created_at':now(),'edited_at':None,'reactions':[],'mentions':[]};d['messages'][mid]=m; evs=d.setdefault('events',{}).setdefault(cid,[]); eid=len(evs)+1; evs.append({'event_id':eid,'type':'message.reply' if m['parent_id'] else 'message.created','channel_id':cid,'message':msgobj(m,d)});save(d); payload=json.dumps(evs[-1]).encode();
   with WSLOCK:
    for ws,wcid in list(WS):
     if str(wcid)==str(cid):
      try: ws._ws_send(payload)
      except: pass
   return self.send(201,{'message':msgobj(m,d)})
  if p.startswith('/api/messages/') and p.endswith('/pin'):
   mid=p.split('/')[3]; m=d['messages'].get(mid)
   if not m:return self.send(404,{'error':'not found'})
   cid=m['channel_id']; d.setdefault('pins',{}).setdefault(cid,{})
   z=d['pins'][cid].get(mid)
   if not z: z={'message_id':mid,'pinned_by':u['id'],'pinned_at':now()}; d['pins'][cid][mid]=z; save(d)
   return self.send(200,{'pin':z})
  if p.startswith('/api/messages/') and p.endswith('/reactions'):
   m=d['messages'].get(p.split('/')[3]); m.setdefault('reactions',[]).append({'emoji':b.get('emoji','👍'),'user_id':u['id']});save(d);return self.send(200,{'reactions':msgobj(m,d)['reactions']})
  if p.startswith('/api/dms'): return self.send(200,{'channel_id':uid()})
  return self.send(404,{'error':'not found'})
 def do_PATCH(self):
  d=load();u=self.auth(d)
  if not u:return self.send(401,{'error':'unauthorized'})
  p=urlparse(self.path).path;b=self.body()
  if p=='/api/users/me':
   u.update({k:b[k] for k in ['display_name','timezone','status_text','status_emoji'] if k in b});save(d);return self.send(200,{'user':userobj(u)})
  if p.startswith('/api/messages/'):
   m=d['messages'].get(p.split('/')[3]);
   if not m:return self.send(404,{'error':'not found'})
   if m.get('deleted'):return self.send(409,{'error':'deleted'})
   m['body']=b.get('body',m['body']);m['edited_at']=now();save(d);return self.send(200,{'message':msgobj(m,d)})
  if p.startswith('/api/workspaces/') and '/members/' in p:
   z=p.split('/'); slug=z[3]; target=z[5]; w=d['workspaces'].get(slug)
   if not w or target not in w.get('members',[]): return self.send(404,{'error':'not found'})
   role=b.get('role')
   if role not in ('admin','member','guest'): return self.send(400,{'error':'invalid role'})
   w.setdefault('roles',{})[target]=role; save(d)
   return self.send(200,{'member':{'user_id':target,'role':role}})
  if p.startswith('/api/workspaces/') and p.count('/')==3:
   slug=p.split('/')[3]; w=d['workspaces'].get(slug)
   if not w:return self.send(404,{'error':'not found'})
   w.update({k:b[k] for k in ('name','join_mode') if k in b});save(d);return self.send(200,{'workspace':w})
  if p.startswith('/api/channels/'):
   c=d['channels'].get(p.split('/')[3]);c['topic']=b.get('topic',c['topic']);save(d);return self.send(200,{'channel':c})
  return self.send(404,{'error':'not found'})
 def do_DELETE(self):
  d=load();u=self.auth(d);p=urlparse(self.path).path
  if not u:return self.send(401,{'error':'unauthorized'})
  if p.startswith('/api/messages/') and p.endswith('/pin'):
   mid=p.split('/')[3]; m=d['messages'].get(mid)
   if m:d.setdefault('pins',{}).setdefault(m['channel_id'],{}).pop(mid,None); save(d)
   return self.send(200,{'unpinned':True})
  if p.startswith('/api/messages/') and not p.endswith('/pin'):
   m=d['messages'].get(p.split('/')[3]);m['deleted']=True;save(d);return self.send(200,{'deleted':True})
  return self.send(200,{'deleted':True})
HTML=b'''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{font:14px Arial;margin:0;color:#222}button{border:0;padding:9px 14px;color:#fff;border-radius:3px}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.app{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:25px}.row{padding:10px;cursor:pointer}.msg{padding:12px;border-bottom:1px solid #ddd}.modal{max-width:420px;margin:60px auto;padding:20px;box-shadow:0 1px 8px #888}input{padding:10px;margin:5px;width:90%}</style></head><body><div id=app></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),state={};
async function api(p,o={}){o.headers={...(o.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+p,o);let j=await r.json();if(!r.ok)throw Error(j.error||'error');return j}
function auth(){app.innerHTML='<div class=modal><h1>Huddle</h1><form id=auth-form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder=display name><button id=auth-submit data-testid=auth-submit data-button-role=primary>Sign up</button></form><button id=auth-toggle data-testid=auth-toggle>Use login</button></div>';let login=false,form=document.getElementById('auth-form'),toggle=document.getElementById('auth-toggle'),submit=document.getElementById('auth-submit');toggle.onclick=()=>{login=!login;submit.textContent=login?'Login':'Sign up';form.dataset.mode=login?'login':'register'};form.onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(form));try{let x=await api(login?'/auth/login':'/auth/register',{method:'POST',body:JSON.stringify(b)});token=x.token;localStorage.setItem('huddle.token',token);await home()}catch(x){let z=document.getElementById('auth-error')||document.createElement('div');z.id='auth-error';z.textContent=x.message;form.appendChild(z)}}}
async function home(){let x=await api('/workspaces');if(!x.workspaces.length)return create();state.w=x.workspaces[0];let y=await api('/workspaces/'+state.w.slug);state.w.channels=y.channels||[];state.c=state.w.channels.find(c=>c.name==='general')||state.w.channels[0];if(state.c)await render()}
function create(){app.innerHTML='<div class=modal><h2>Create workspace</h2><form id=workspace-create-form data-testid=workspace-create-form><input name=slug placeholder=slug><input name=name placeholder=name><button data-testid=empty-state-create-workspace data-button-role=primary>Create</button></form></div>';workspaceCreateForm.onsubmit=async e=>{e.preventDefault();let x=await api('/workspaces',{method:'POST',body:JSON.stringify(Object.fromEntries(new FormData(workspaceCreateForm)))});state.w=x.workspace;state.c=x.general_channel;render()}}
async function openThread(id){let r=await fetch('/api/messages/'+id+'/replies',{headers:{Authorization:'Bearer '+token}}),x=await r.json();let panel=document.getElementById('thread-panel');if(!r.ok){panel.innerHTML='<h3>Thread</h3><div>'+ (x.error||'Unable to load replies')+'</div>';panel.style.display='block';return}panel.innerHTML='<h3>Thread</h3>'+x.replies.map(r=>'<div>'+r.body+'</div>').join('');panel.style.display='block'}
async function render(){let y=await api('/channels/'+state.c.id+'/messages');app.innerHTML='<div class=app><aside class=side><h2 id=workspace-header>'+state.w.name+'</h2><div id=current-user></div><button id=logout-btn data-testid=logout-btn data-button-role=danger>Logout</button><h3>Channels</h3><div id=channel-list data-testid=channel-list>'+state.w.channels.map(c=>'<div class=channel-entry data-testid=channel-entry data-channel-id="'+c.id+'" data-channel-name="'+c.name+'">#'+c.name+'</div>').join('')+'</div><button id=new-channel-btn data-testid=new-channel-btn data-button-role=secondary>New channel</button></aside><main class=main><h2 id=channel-title>#'+state.c.name+'</h2><div id=channel-topic>'+state.c.topic+'</div><div id=message-list data-testid=message-list>'+y.messages.map(m=>'<div class=msg data-testid=message data-mid="'+m.id+'"><b>'+m.author.display_name+'</b> <span data-testid=message-body>'+m.body+'</span><button class=open-thread-btn data-testid=open-thread-btn onclick="openThread(this.parentElement.dataset.mid)">Thread</button></div>').join('')+'</div><form id=send><input id=message-input data-testid=message-input name=body><button id=send-btn data-testid=send-btn data-button-role=primary>Send</button></form><div id=thread-panel data-testid=thread-panel></div></main></div>';logoutBtn.onclick=()=>{localStorage.removeItem('huddle.token');token=null;auth()};document.querySelectorAll('[data-testid=channel-entry]').forEach(el=>el.onclick=()=>{state.c=state.w.channels.find(c=>c.id===el.dataset.channelId)||state.c;render()});document.querySelectorAll('[data-testid=open-thread-btn]').forEach(btn=>btn.onclick=async()=>{let row=btn.closest('[data-testid=message]'),id=row.dataset.mid,r=await fetch('/api/messages/'+id+'/replies',{headers:{Authorization:'Bearer '+token}}),x=await r.json();if(!r.ok)throw Error(x.error||'replies failed');let panel=document.getElementById('thread-panel');panel.innerHTML='<h3>Thread</h3>'+x.replies.map(r=>'<div>'+r.body+'</div>').join('');panel.style.display='block'});send.onsubmit=async e=>{e.preventDefault();await api('/channels/'+state.c.id+'/messages',{method:'POST',body:JSON.stringify({body:messageInput.value})});render()}}
if(token)home().catch(auth);else auth();
</script></body></html>'''
def run():
 port=int(os.environ.get('PORT','8000'))
 if os.environ.get('NODE_ID','0')=='0':
  threading.Thread(target=RedisMini().serve,daemon=True).start()
  threading.Thread(target=IRC().serve,daemon=True).start()
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
class RedisMini:
 def __init__(self):
  self.subs=[]; self.lock=threading.Lock()
 def serve(self):
  import socket
  s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',6379)); s.listen(20)
  while True:
   c,_=s.accept(); threading.Thread(target=self.client,args=(c,),daemon=True).start()
 def client(self,c):
  crlf=b'\r\n'; buf=b''
  try:
   while True:
    z=c.recv(4096)
    if not z: break
    buf+=z
    while True:
     vals=None
     if buf.startswith(b'*'):
      e=buf.find(crlf)
      if e<0: break
      try:n=int(buf[1:e])
      except: break
      pos=e+2; vals=[]; good=True
      for _ in range(n):
       e=buf.find(crlf,pos)
       if e<0 or buf[pos:pos+1]!=b'$': good=False; break
       ln=int(buf[pos+1:e]); start=e+2
       if len(buf)<start+ln+2: good=False; break
       vals.append(buf[start:start+ln]); pos=start+ln+2
      if not good: break
      buf=buf[pos:]
     else:
      e=buf.find(crlf)
      if e<0: break
      vals=buf[:e].split(); buf=buf[e+2:]
     if not vals: continue
     cmd=vals[0].upper()
     if cmd==b'PING':
      c.sendall(b'+PONG'+crlf)
     elif cmd==b'INFO':
      body=b'# Server'+crlf+b'redis_version:7.0.0'+crlf+crlf
      c.sendall(b'$'+str(len(body)).encode()+crlf+body+crlf)
     elif cmd==b'SUBSCRIBE' and len(vals)>1:
      topic=vals[1]
      c.sendall(b'*3'+crlf+b'$9'+crlf+b'subscribe'+crlf+b'$'+str(len(topic)).encode()+crlf+topic+crlf+b':1'+crlf)
      with self.lock: self.subs.append((topic,c))
     elif cmd==b'PUBLISH' and len(vals)>2:
      topic,payload=vals[1],vals[2]; count=0
      with self.lock:
       for t,x in list(self.subs):
        if t==topic:
         try:
          x.sendall(b'*3'+crlf+b'$7'+crlf+b'message'+crlf+b'$'+str(len(topic)).encode()+crlf+topic+crlf+b'$'+str(len(payload)).encode()+crlf+payload+crlf); count+=1
         except: pass
      c.sendall(b':'+str(count).encode()+crlf)
  except: pass
  try:c.close()
  except:pass

class IRC:
 def serve(self):
  import socket
  s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(20)
  while True:
   c,_=s.accept();threading.Thread(target=self.client,args=(c,),daemon=True).start()
 def client(self,c):
  nick='guest'; aut=False
  def send(x): c.sendall((x+'\r\n').encode())
  try:
   buf=b''
   while True:
    z=c.recv(4096)
    if not z:break
    buf+=z
    while b'\r\n' in buf:
     line,buf=buf.split(b'\r\n',1); parts=line.decode(errors='ignore').split(' ',2); cmd=parts[0].upper()
     if cmd=='PASS': aut=True
     elif cmd=='NICK':
      nick=parts[1] if len(parts)>1 else nick
     elif cmd=='USER':
      send(':huddle 001 '+nick+' :Welcome to Huddle');send(':huddle 002 '+nick+' :Your host is huddle');send(':huddle 003 '+nick+' :Server created');send(':huddle 004 '+nick+' huddle 1.0 oi');send(':huddle 005 '+nick+' CHANTYPES=# :are supported');send(':huddle 422 '+nick+' :MOTD File is missing')
     elif cmd=='PING': send(':huddle PONG huddle '+(parts[1] if len(parts)>1 else ''))
     elif cmd=='QUIT': return
     elif cmd=='NAMES': send(':huddle 353 '+nick+' = '+(parts[1] if len(parts)>1 else '#')+' :'+nick);send(':huddle 366 '+nick+' '+(parts[1] if len(parts)>1 else '#')+' :End of NAMES list')
     elif cmd=='JOIN':
      ch=parts[1] if len(parts)>1 else '#';send(':'+nick+'!user@localhost JOIN '+ch);send(':huddle 353 '+nick+' = '+ch+' :'+nick);send(':huddle 366 '+nick+' '+ch+' :End of NAMES list')
     elif cmd=='LIST':send(':huddle 323 '+nick+' :End of LIST')
     elif cmd=='WHO':send(':huddle 315 '+nick+' '+(parts[1] if len(parts)>1 else '*')+' :End of WHO')
     elif cmd not in ('MODE','TOPIC','PRIVMSG'):send(':huddle 421 '+nick+' '+cmd+' :Unknown command')
  except:pass
  try:c.close()
  except:pass
if __name__=='__main__':
 run()

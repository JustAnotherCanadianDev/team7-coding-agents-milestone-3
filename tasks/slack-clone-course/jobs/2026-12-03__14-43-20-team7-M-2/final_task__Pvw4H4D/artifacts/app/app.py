import os,json,re,uuid,hashlib,secrets,threading,base64,struct,time,datetime,socket
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
STATE='/app/state.json'; LOCK=threading.RLock(); clients={}; irc_clients=[]
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
 with LOCK:
  try:
   with open(STATE) as f:return json.load(f)
  except:return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'events':{},'files':{},'invitations':{},'groups':{}}
def save(s):
 with open(STATE+'.tmp','w') as f: json.dump(s,f)
 os.replace(STATE+'.tmp',STATE)
def uid(p): return p+secrets.token_hex(8)
def out(h,code,obj,headers={}):
 b=json.dumps(obj).encode();h.send_response(code);h.send_header('Content-Type','application/json');h.send_header('Content-Length',str(len(b)))
 for k,v in headers.items():h.send_header(k,v)
 h.end_headers();h.wfile.write(b)
def userobj(u): return {k:u.get(k,'') for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def channelobj(c): return {k:c.get(k) for k in ('id','workspace_id','name','is_private','is_dm','topic','is_archived')}
def member(s,wid,uid_): return s['workspaces'][wid]['members'].get(uid_)
def msgobj(s,m):
 u=s['users'].get(m['author_id'],{})
 rs=[]
 for e,ids in m.get('reactions',{}).items():rs.append({'emoji':e,'count':len(ids),'user_ids':ids})
 return {'id':m['id'],'channel_id':m['channel_id'],'author_id':m['author_id'],'author':userobj(u),'body':m['body'],'parent_id':m.get('parent_id'),'reply_count':sum(x.get('parent_id')==m['id'] and not x.get('deleted') for x in s['messages'].values()),'created_at':m['created_at'],'edited_at':m.get('edited_at'),'files':m.get('files',[]),'reactions':rs,'mentions':m.get('mentions',[])}
def event(s,cid,kind,data):
 n=s['events'].get(cid,0)+1;s['events'][cid]=n; ev={'type':kind,'event_id':n,'channel_id':cid};ev.update(data)
 for ws in list(clients.get(cid,[])):
  try: ws.send(ev)
  except: pass
 for ic in list(irc_clients):
  if ic.get('channel_id')==cid and kind in ('message.created','message.reply'):
   try: ic['conn'].sendall((':{}!{}@localhost PRIVMSG #{} :{}\\r\\n'.format(ic['nick'],ic['username'],ic['ircchan'],data['message']['body'])).encode())
   except: pass
 return n
class WS:
 def __init__(self,h):self.h=h
 def send(self,o):
  b=json.dumps(o).encode();n=len(b)
  if n<126: head=bytes([0x81,n])
  else: head=bytes([0x81,126])+struct.pack('>H',n)
  self.h.wfile.write(head+b);self.h.wfile.flush()
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a):pass
 def auth(self,s):
  x=self.headers.get('Authorization','')
  return s['users'].get(s['tokens'].get(x[7:])) if x.startswith('Bearer ') else None
 def body(self):
  n=int(self.headers.get('Content-Length','0'));return json.loads(self.rfile.read(n) or b'{}')
 def do_GET(self):
  p=urlparse(self.path); path=p.path; q=parse_qs(p.query);s=load()
  if path=='/': return self.page()
  if path=='/api/health':return out(self,200,{'status':'ok','node_id':self.server.server_port-8000})
  if path.startswith('/api/ws'):
   return self.websocket(s,q)
  u=self.auth(s)
  if path=='/api/auth/me':
   return out(self,200,{'user':userobj(u)}) if u else out(self,401,{'error':'unauthorized'})
  if path.startswith('/api/users/'):
   x=s['users'].get(path.split('/')[-1]);return out(self,200,{'user':userobj(x)}) if x else out(self,404,{'error':'not found'})
  if not u:return out(self,401,{'error':'unauthorized'})
  if path=='/api/workspaces':return out(self,200,{'workspaces':[dict(v,owner_id=v['owner_id']) for v in s['workspaces'].values() if u['id'] in v['members']]})
  if path.startswith('/api/workspaces/'):
   slug=path.split('/')[3];w=next((x for x in s['workspaces'].values() if x['slug']==slug),None)
   if not w:return out(self,404,{'error':'not found'})
   if path.endswith('/members'):return out(self,200,{'members':[{'user_id':i,'role':r} for i,r in w['members'].items()]})
   if path.endswith('/groups'):return out(self,200,{'groups':[x for x in s['groups'].values() if x['workspace_id']==w['id']]})
   if path.endswith('/invitations'):return out(self,200,{'invitations':[x for x in s['invitations'].values() if x['workspace_id']==w['id'] and not x.get('used')]})
   cs=[channelobj(x) for x in s['channels'].values() if x['workspace_id']==w['id'] and (not x['is_private'] or u['id'] in x['members'])]
   return out(self,200,{'workspace':w,'channels':cs,'read_state':{}})
  if path.startswith('/api/channels/'):
   cid=path.split('/')[3];c=s['channels'].get(cid)
   if not c:return out(self,404,{'error':'not found'})
   if path.endswith('/members'):return out(self,200,{'members':[userobj(s['users'][x]) for x in c['members']]})
   if path.endswith('/messages'):
    ms=[msgobj(s,x) for x in s['messages'].values() if x['channel_id']==cid and not x.get('deleted') and not x.get('parent_id')]
    ms.sort(key=lambda x:x['created_at'],reverse=True);return out(self,200,{'messages':ms,'next_cursor':None})
   if path.endswith('/pins'):
    pins=[x for x in s.get('pins',{}).values() if x['channel_id']==cid]
    return out(self,200,{'pins':pins,'next_cursor':None})
   if path.endswith('/read'):return out(self,200,{'read_state':{'channel_id':cid,'last_read_event_id':s['events'].get(cid,0),'unread_count':0,'mention_count':0}})
   return out(self,200,{'channel':channelobj(c)})
  if path.startswith('/api/messages/') and path.endswith('/replies'):
   mid=path.split('/')[3];a=[msgobj(s,x) for x in s['messages'].values() if x.get('parent_id')==mid and not x.get('deleted')]
   return out(self,200,{'replies':a,'next_cursor':None})
  if path.startswith('/api/files/'):
   fid=path.split('/')[3];f=s['files'].get(fid)
   if not f:return out(self,404,{'error':'not found'})
   if path.endswith('/download'):
    b=base64.b64decode(f['data']);self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
   return out(self,200,{'file':{k:v for k,v in f.items() if k!='data'}})
  if path=='/api/search':
   text=q.get('q',[''])[0].lower();a=[msgobj(s,x) for x in s['messages'].values() if text in x['body'].lower() and not x.get('deleted')]
   return out(self,200,{'results':a,'next_cursor':None})
  return out(self,404,{'error':'not found'})
 def do_POST(self):
  p=urlparse(self.path);path=p.path;s=load()
  if path=='/api/auth/register':
   d=self.body();un=d.get('username','')
   if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(d.get('password',''))<8:return out(self,400,{'error':'invalid'})
   if any(x['username']==un for x in s['users'].values()):return out(self,409,{'error':'exists'})
   i=uid('u');s['users'][i]={'id':i,'username':un,'display_name':d.get('display_name',un),'password':hashlib.sha256(d['password'].encode()).hexdigest(),'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''};t=secrets.token_urlsafe(24);s['tokens'][t]=i;save(s);return out(self,201,{'user':userobj(s['users'][i]),'token':t})
  if path=='/api/auth/login':
   d=self.body();u=next((x for x in s['users'].values() if x['username']==d.get('username')),None)
   if not u or u['password']!=hashlib.sha256(d.get('password','').encode()).hexdigest():return out(self,401,{'error':'invalid'})
   t=secrets.token_urlsafe(24);s['tokens'][t]=u['id'];save(s);return out(self,200,{'user':userobj(u),'token':t})
  u=self.auth(s)
  if not u:return out(self,401,{'error':'unauthorized'})
  if path=='/api/files':
   ct=self.headers.get('Content-Type','');raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
   if 'multipart/form-data' not in ct:return out(self,400,{'error':'multipart required'})
   boundary=ct.split('boundary=')[-1].encode();parts=raw.split(b'--'+boundary)
   filename='upload';data=b''
   for part in parts:
    if b'filename=' in part:
     head,_,body=part.partition(b'\r\n\r\n');m=re.search(br'filename="([^"]*)"',head);filename=(m.group(1).decode() if m else filename);data=body.rstrip(b'\r\n-')
   if len(data)>10*1024*1024:return out(self,413,{'error':'too large'})
   fid=uid('f');f={'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':'application/octet-stream','size':len(data),'created_at':now(),'data':base64.b64encode(data).decode()};s['files'][fid]=f;save(s);return out(self,201,{'file':{k:v for k,v in f.items() if k!='data'}})
  d=self.body()
  if path=='/api/workspaces':
   slug=d.get('slug',''); 
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return out(self,400,{'error':'invalid'})
   if any(w['slug']==slug for w in s['workspaces'].values()):return out(self,409,{'error':'exists'})
   wid=uid('w');cid=uid('c');w={'id':wid,'slug':slug,'name':d.get('name',slug),'owner_id':u['id'],'join_mode':'open','members':{u['id']:'owner'}};c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']]};s['workspaces'][wid]=w;s['channels'][cid]=c;save(s);return out(self,201,{'workspace':w,'general_channel':channelobj(c)})
  if path.startswith('/api/workspaces/') and path.endswith('/channels'):
   slug=path.split('/')[3];w=next((x for x in s['workspaces'].values() if x['slug']==slug),None)
   if not w:return out(self,404,{'error':'not found'})
   name=d.get('name','')
   if any(x['workspace_id']==w['id'] and x['name']==name for x in s['channels'].values()):return out(self,409,{'error':'exists'})
   c={'id':uid('c'),'workspace_id':w['id'],'name':name,'is_private':bool(d.get('is_private')),'is_dm':False,'topic':d.get('topic',''),'is_archived':False,'members':[u['id']]};s['channels'][c['id']]=c;save(s);return out(self,201,{'channel':channelobj(c)})
  if path.startswith('/api/channels/') and path.endswith('/join'):
   c=s['channels'].get(path.split('/')[3])
   if not c:return out(self,404,{'error':'not found'})
   if u['id'] not in c['members']:c['members'].append(u['id']);s['workspaces'][c['workspace_id']]['members'].setdefault(u['id'],'member');save(s)
   return out(self,200,{'channel':channelobj(c)})
  if path.startswith('/api/channels/') and path.endswith('/leave'):
   cid=path.split('/')[3];c=s['channels'].get(cid)
   if not c:return out(self,404,{'error':'not found'})
   c['members']=[x for x in c['members'] if x!=u['id']];save(s);return out(self,200,{'channel':channelobj(c)})
  if path.startswith('/api/channels/') and (path.endswith('/archive') or path.endswith('/unarchive')):
   cid=path.split('/')[3];c=s['channels'].get(cid)
   if not c:return out(self,404,{'error':'not found'})
   c['is_archived']=path.endswith('/archive');save(s);return out(self,200,{'channel':channelobj(c)})
  if path.startswith('/api/workspaces/') and path.endswith('/groups'):
   slug=path.split('/')[3];w=next((x for x in s['workspaces'].values() if x['slug']==slug),None)
   if not w:return out(self,404,{'error':'not found'})
   g={'id':uid('g'),'workspace_id':w['id'],'handle':d.get('handle','').lstrip('@'),'name':d.get('name',''),'member_user_ids':d.get('user_ids',[]),'creator_id':u['id']};s['groups'][g['handle']]=g;save(s);return out(self,201,{'group':g})
  if path.startswith('/api/workspaces/') and path.endswith('/invitations'):
   slug=path.split('/')[3];w=next((x for x in s['workspaces'].values() if x['slug']==slug),None)
   if not w:return out(self,404,{'error':'not found'})
   code=secrets.token_urlsafe(10);iv={'code':code,'workspace_id':w['id'],'created_by':u['id'],'max_uses':d.get('max_uses',1),'uses':0,'invited_user_id':d.get('invited_user_id')};s['invitations'][code]=iv;save(s);return out(self,201,{'invitation':iv})
  if path.startswith('/api/invitations/') and path.endswith('/accept'):
   code=path.split('/')[3];iv=s['invitations'].get(code)
   if not iv or iv['uses']>=iv['max_uses'] or (iv.get('invited_user_id') and iv['invited_user_id']!=u['id']):return out(self,404,{'error':'invalid invitation'})
   s['workspaces'][iv['workspace_id']]['members'][u['id']]='member';iv['uses']+=1;save(s);return out(self,200,{'workspace':s['workspaces'][iv['workspace_id']]})
  if path.startswith('/api/channels/') and path.endswith('/messages'):
   cid=path.split('/')[3];c=s['channels'].get(cid);body=d.get('body','')
   if not c:return out(self,404,{'error':'not found'})
   if not body.strip():return out(self,400,{'error':'empty'})
   if body.startswith('/shrug'):body=(body[6:].strip()+' ¯\\\\_(ツ)_/¯').strip()
   m={'id':uid('m'),'channel_id':cid,'author_id':u['id'],'body':body,'created_at':now(),'parent_id':d.get('parent_id'),'reactions':{},'files':[]};s['messages'][m['id']]=m;save(s);event(s,cid,'message.reply' if m.get('parent_id') else 'message.created',{'message':msgobj(s,m)});return out(self,201,{'message':msgobj(s,m)})
  if path=='/api/dms':
   ids={u['id'],d.get('user_id')};c=next((x for x in s['channels'].values() if x.get('is_dm') and set(x['members'])==ids),None)
   if not c:c={'id':uid('c'),'workspace_id':'','name':'dm','is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':list(ids)};s['channels'][c['id']]=c;save(s)
   return out(self,200,{'channel_id':c['id']})
  if path.startswith('/api/messages/') and path.endswith('/pin'):
   mid=path.split('/')[3];m=s['messages'].get(mid)
   if not m:return out(self,404,{'error':'not found'})
   s.setdefault('pins',{})[mid]={'message':msgobj(s,m),'channel_id':m['channel_id'],'message_id':mid,'pinned_by':u['id'],'pinned_at':now()};save(s)
   return out(self,200,{'pin':s['pins'][mid]})
  if path.startswith('/api/messages/') and '/reactions' in path:
   m=s['messages'].get(path.split('/')[3]);e=d.get('emoji') or path.split('/')[-1]
   if not m:return out(self,404,{'error':'not found'})
   m.setdefault('reactions',{}).setdefault(e,[])
   if u['id'] not in m['reactions'][e]:m['reactions'][e].append(u['id'])
   save(s);return out(self,200,{'reactions':[{'emoji':k,'count':len(v),'user_ids':v} for k,v in m['reactions'].items()]})
  if path.startswith('/api/channels/') and path.endswith('/read'):return out(self,200,{'read_state':{'channel_id':path.split('/')[3],'last_read_event_id':d.get('last_read_event_id',0),'unread_count':0,'mention_count':0}})
  return out(self,404,{'error':'not found'})
 def do_PATCH(self):
  p=urlparse(self.path);s=load();u=self.auth(s)
  if not u:return out(self,401,{'error':'unauthorized'})
  d=self.body()
  if p.path=='/api/users/me':
   s['users'][u['id']].update({k:v for k,v in d.items() if k in ('display_name','timezone','avatar_url','status_text','status_emoji')});save(s);return out(self,200,{'user':userobj(s['users'][u['id']])})
  if p.path.startswith('/api/channels/'):
   c=s['channels'].get(p.path.split('/')[3]);
   if not c:return out(self,404,{'error':'not found'})
   c.update({k:d[k] for k in ('topic',) if k in d});save(s);return out(self,200,{'channel':channelobj(c)})
  if p.path.startswith('/api/workspaces/'):
   slug=p.path.split('/')[3];w=next((x for x in s['workspaces'].values() if x['slug']==slug),None)
   if not w:return out(self,404,{'error':'not found'})
   w.update({k:d[k] for k in ('name','join_mode') if k in d});save(s);return out(self,200,{'workspace':w})
  if p.path.startswith('/api/messages/'):
   m=s['messages'].get(p.path.split('/')[3]);m['body']=d.get('body','');m['edited_at']=now();save(s);return out(self,200,{'message':msgobj(s,m)})
  return out(self,404,{'error':'not found'})
 def do_DELETE(self):
  s=load();u=self.auth(s)
  if not u:return out(self,401,{'error':'unauthorized'})
  if self.path.startswith('/api/messages/') and '/reactions/' in self.path:
   z=self.path.split('/');mid=z[3];emoji=unquote(z[-1]);m=s['messages'].get(mid)
   if m and emoji in m.get('reactions',{}):m['reactions'][emoji]=[x for x in m['reactions'][emoji] if x!=u['id']];save(s)
   return out(self,200,{'reactions':[{'emoji':k,'count':len(v),'user_ids':v} for k,v in (m or {}).get('reactions',{}).items()]})
  if self.path.startswith('/api/messages/'):
   mid=self.path.split('/')[3]
   if self.path.endswith('/pin'):
    s.get('pins',{}).pop(mid,None);save(s);return out(self,200,{'unpinned':True})
   m=s['messages'].get(mid)
   if not m:return out(self,404,{'error':'not found'})
   m['deleted']=True;save(s);return out(self,200,{'deleted':True})
  return out(self,200,{'deleted':True})
 def websocket(self,s,q):
  t=q.get('token',[''])[0];u=s['users'].get(s['tokens'].get(t))
  if not u:return out(self,401,{'error':'unauthorized'})
  key=self.headers.get('Sec-WebSocket-Key','');accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
  self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers();w=WS(self)
  try:
   while True:
    h=self.rfile.read(2)
    if not h:break
    n=h[1]&127
    if n==126:n=struct.unpack('>H',self.rfile.read(2))[0]
    mask=self.rfile.read(4);data=bytes(x^mask[i%4] for i,x in enumerate(self.rfile.read(n)));o=json.loads(data)
    if o.get('type')=='subscribe':
     cid=str(o['channel_id']);clients.setdefault(cid,[]).append(w);w.send({'type':'subscribed','channel_id':cid,'head_event_id':s['events'].get(cid,0)})
  except:pass
 def page(self):
  html='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}button[data-button-role=primary]{background:#007a5a;color:#fff}button[data-button-role=danger]{background:#e01e5a;color:#fff}button[data-button-role=secondary]{background:#1264a3;color:#fff}button{border:0;padding:9px;margin:3px;border-radius:4px}#app{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:white;padding:20px}.main{padding:25px;flex:1}.row{padding:12px;border-bottom:1px solid #ddd}</style></head><body><div id=app><aside class=side><h2 data-testid=workspace-header>Huddle</h2><div data-testid=current-user></div><button data-testid=logout-btn data-button-role=danger>Logout</button><div data-testid=channel-list></div><button data-testid=new-channel-btn data-button-role=secondary>New channel</button><form data-testid=workspace-create-form><input name=slug placeholder=workspace-slug><input name=name placeholder=workspace-name><button data-testid=empty-state-create-workspace data-button-role=primary>Create workspace</button></form><form data-testid=join-workspace-form><input name=slug placeholder=join-slug><button data-testid=join-workspace-submit data-button-role=primary>Join</button><div data-testid=join-workspace-error></div></form><div data-testid=dms-list></div></aside><main class=main><h1 data-testid=channel-title># general</h1><div data-testid=channel-topic></div><div data-testid=message-list></div><input data-testid=message-input placeholder="Message"><button data-testid=send-btn data-button-role=primary>Send</button><button data-testid=workspace-settings-btn data-button-role=secondary>Workspace settings</button><button data-testid=channel-settings-btn data-button-role=secondary>Channel settings</button><section data-testid=thread-panel hidden><input data-testid=thread-input><button data-testid=thread-send data-button-role=primary>Reply</button><button data-testid=close-thread data-button-role=secondary>Close</button></section><form data-testid=create-channel-form hidden><input name=name><input data-testid=create-channel-private type=checkbox name=is_private><button data-testid=create-channel-submit data-button-role=primary>Create</button><button type=button data-testid=create-channel-cancel data-button-role=secondary>Cancel</button></form><div data-testid=channel-settings-title></div><input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary>Save topic</button><button data-testid=archive-channel-btn data-button-role=danger>Archive</button><button data-testid=unarchive-channel-btn data-button-role=secondary>Unarchive</button><div data-testid=channel-members-list></div><form data-testid=channel-add-member-form><input data-testid=channel-add-member-input><button data-testid=channel-add-member-submit data-button-role=primary>Add</button></form></main></div><div id=auth-modal><form data-testid=auth-form><input name=username><input name=password type=password><input name=display_name><button data-testid=auth-submit data-button-role=primary>Sign in</button><button type=button data-testid=auth-toggle>Register</button></form><div data-testid=settings-tab-members></div><div data-testid=settings-tab-invitations></div><div data-testid=settings-tab-general></div><div data-testid=settings-pane-members></div><div data-testid=settings-pane-invitations><button data-testid=create-invitation-btn data-button-role=secondary>Invite</button><form id=create-invitation-form data-testid=create-invitation-form><button data-testid=create-invitation-submit data-button-role=primary>Create invite</button></form><div data-testid=invitations-list></div></div><div data-testid=settings-pane-general><input data-testid=workspace-name-input><select data-testid=workspace-join-mode><option>open</option><option>invite_only</option></select><button data-testid=workspace-general-submit data-button-role=primary>Save</button></div><button data-testid=workspace-settings-close data-button-role=secondary>Close</button><button data-testid=channel-settings-close data-button-role=secondary>Close</button></div><script>
let token=localStorage.getItem('huddle.token'),cid=null;const $=x=>document.querySelector(x);async function api(p,o={}){o.headers={...(o.headers||{}),Authorization:'Bearer '+token,'Content-Type':'application/json'};let r=await fetch('/api'+p,o);return r.json()}async function load(){if(!token)return;let me=await api('/auth/me');if(me.error){$('#auth-modal').hidden=false;return}$('.side [data-testid=current-user]').textContent=me.user.display_name;let all=await api('/workspaces');let ws=all.workspaces&&all.workspaces[0];if(!ws){$('.main').insertAdjacentHTML('afterbegin','<div data-testid=empty-state>Create your first workspace</div>');return}let d=await api('/workspaces/'+ws.slug);$('.side [data-testid=channel-list]').innerHTML=d.channels.map(c=>'<div data-testid=channel-entry data-channel-id='+c.id+' data-channel-name='+c.name+'># '+c.name+'</div>').join('');document.querySelectorAll('[data-testid=channel-entry]').forEach(x=>x.onclick=()=>{cid=x.dataset.channelId;render()});cid=d.channels[0]&&d.channels[0].id;if(cid)render()}
async function render(){let d=await api('/channels/'+cid+'/messages');$('[data-testid=message-list]').innerHTML=d.messages.reverse().map(m=>'<div data-testid=message class=row><b>'+m.author.display_name+'</b> <span data-testid=message-body>'+m.body+'</span> <button data-testid=open-thread-btn>Replies</button><button data-testid=reaction-button>😀</button></div>').join('')}$('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);let d={username:f.get('username'),password:f.get('password'),display_name:f.get('display_name')};let r=await api('/auth/login',{method:'POST',body:JSON.stringify(d)});if(r.token)token=r.token;else{r=await api('/auth/register',{method:'POST',body:JSON.stringify(d)});token=r.token}if(token){localStorage.setItem('huddle.token',token);$('#auth-modal').hidden=true;load()}};$('[data-testid=send-btn]').onclick=async()=>{let x=$('[data-testid=message-input]');await api('/channels/'+cid+'/messages',{method:'POST',body:JSON.stringify({body:x.value})});x.value='';render()};document.querySelector('[data-testid=auth-toggle]').onclick=()=>{document.querySelector('[data-testid=auth-form]').dataset.register='1';document.querySelector('[data-testid=auth-submit]').textContent='Register'};document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};document.querySelector('[data-testid=workspace-create-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),r=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:f.get('slug'),name:f.get('name')})});if(r.workspace)load()};document.querySelector('[data-testid=new-channel-btn]').onclick=()=>document.querySelector('[data-testid=create-channel-form]').hidden=false;document.querySelector('[data-testid=create-channel-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),ws=(await api('/workspaces')).workspaces[0];await api('/workspaces/'+ws.slug+'/channels',{method:'POST',body:JSON.stringify({name:f.get('name'),is_private:f.get('is_private')==='on'})});load()};document.querySelector('[data-testid=send-btn]').onclick=async()=>{let x=document.querySelector('[data-testid=message-input]');if(!x.value.trim())return;await api('/channels/'+cid+'/messages',{method:'POST',body:JSON.stringify({body:x.value})});x.value='';render()};load();
</script></body></html>'''
  b=html.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
def irc_client(conn):
 conn.settimeout(3600);buf=b'';user=None;nick=None;authed=False
 def send(x): conn.sendall((x+'\r\n').encode())
 try:
  while True:
   z=conn.recv(4096)
   if not z:break
   buf+=z
   while b'\n' in buf:
    line,buf=buf.split(b'\n',1);line=line.decode(errors='ignore').rstrip('\r'); parts=line.split(' ',1);cmd=parts[0].upper();arg=parts[1] if len(parts)>1 else ''
    s=load()
    if cmd=='PASS':
     tok=arg.strip(); user=s['users'].get(s['tokens'].get(tok));authed=bool(user)
     if not authed:send(':huddle 464 * :Password incorrect')
    elif cmd=='NICK':
     nn=arg.strip().lstrip(':'); taken=any(x.get('nick')==nn for x in irc_clients)
     if taken:send(':huddle 433 * '+nn+' :Nickname is already in use')
     else:nick=nn
    elif cmd=='USER':
     username=arg.split()[0] if arg else (nick or 'irc')
     if authed and nick:
      send(':huddle 001 {} :Welcome to Huddle'.format(nick));send(':huddle 002 {} :Your host is huddle'.format(nick));send(':huddle 003 {} :This server was created today'.format(nick));send(':huddle 004 {} huddle 1.0 oi'.format(nick));send(':huddle 005 {} CHANTYPES=# NETWORK=Huddle'.format(nick));send(':huddle 422 {} :MOTD File is missing'.format(nick))
    elif cmd=='PING':send('PONG :'+arg.lstrip(':'))
    elif cmd=='QUIT':return
    elif cmd in ('NAMES','WHO','LIST'): 
     target=arg.split()[0] if arg else '*';send(':huddle 353 {} = {} :{}'.format(nick,target,nick or ''));send(':huddle 366 {} {} :End of NAMES list'.format(nick,target))
    elif cmd=='JOIN':
     if not authed or not nick: continue
     target=arg.split(',')[0].strip(); found=None
     for c in s['channels'].values():
      w=s['workspaces'].get(c.get('workspace_id'),{})
      if '#'+w.get('slug','')+'/'+c.get('name','')==target: found=(c,w);break
     if not found:send(':huddle 403 {} {} :No such channel'.format(nick,target));continue
     c,w=found;rec={'conn':conn,'channel_id':c['id'],'nick':nick,'username':user['username'],'ircchan':target};irc_clients.append(rec)
     send(':{}!{}@localhost JOIN {}'.format(nick,user['username'],target));send(':huddle 332 {} {} :{}'.format(nick,target,c.get('topic','')));send(':huddle 353 {} = {} :{}'.format(nick,target,nick));send(':huddle 366 {} {} :End of NAMES list'.format(nick,target))
    elif cmd=='PRIVMSG' and ':' in arg:
     target,body=arg.split(' :',1);rec=next((x for x in irc_clients if x['conn'] is conn and x.get('ircchan')==target),None)
     if rec:
      m={'id':uid('m'),'channel_id':rec['channel_id'],'author_id':user['id'],'body':body,'created_at':now(),'parent_id':None,'reactions':{},'files':[]};s['messages'][m['id']]=m;save(s);event(s,rec['channel_id'],'message.created',{'message':msgobj(s,m)})
    elif cmd not in ('CAP','MODE','TOPIC'):send(':huddle 421 {} {} :Unknown command'.format(nick or '*',cmd))
 finally:
  irc_clients[:]=[x for x in irc_clients if x.get('conn') is not conn]
  try:conn.close()
  except:pass
def irc_server():
 q=socket.socket();q.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);q.bind(('0.0.0.0',6667));q.listen()
 while True:
  c,_=q.accept();threading.Thread(target=irc_client,args=(c,),daemon=True).start()

def http(port,node):
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
def main():
 if not os.path.exists(STATE):save(load())
 for n,p in enumerate((8000,8001,8002)):threading.Thread(target=http,args=(p,n),daemon=True).start()
 irc_server()
if __name__=='__main__':main()

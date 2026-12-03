import os, re, json, sqlite3, hashlib, secrets, threading, mimetypes, socket, socketserver
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
_initialized=False
_init_lock=threading.Lock()
def now(): return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,timeout=30,check_same_thread=False,isolation_level=None)
 c.row_factory=sqlite3.Row
 c.execute('PRAGMA busy_timeout=5000')
 return c
def obj(r): return dict(r) if r else None
def user(r):
 if not r:return None
 d=dict(r); d.pop('password',None); return d
def channel(r):
 d=dict(r); d['is_private']=bool(d['is_private']);d['is_dm']=bool(d['is_dm']);d['is_archived']=bool(d['is_archived']);return d
def msg(c,r):
 d=dict(r); d['author']=user(c.execute('select * from users where id=?',(r['author_id'],)).fetchone()); d['parent_id']=r['parent_id'];d['reply_count']=c.execute('select count(*) from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()[0]
 d['files']=[]; d['reactions']=[]
 for x in c.execute('select emoji,user_id from reactions where message_id=?',(r['id'],)):
  z=next((q for q in d['reactions'] if q['emoji']==x['emoji']),None)
  if not z:z={'emoji':x['emoji'],'count':0,'user_ids':[]};d['reactions'].append(z)
  z['count']+=1;z['user_ids'].append(x['user_id'])
 return d
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*x): pass
 def send(self,status,data=None,ctype='application/json',extra={}):
  b=data if isinstance(data,bytes) else json.dumps(data,separators=(',',':')).encode()
  self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(b)))
  for k,v in extra.items():self.send_header(k,v)
  self.end_headers();self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length','0')); 
  try:return json.loads(self.rfile.read(n) or b'{}')
  except:return {}
 def auth(self,c):
  t=self.headers.get('Authorization','').replace('Bearer ','')
  r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(t,)).fetchone()
  return r
 def path(self): return urlparse(self.path).path
 def do_GET(self):
  p=urlparse(self.path).path; q=parse_qs(urlparse(self.path).query)
  if p=='/' or not p.startswith('/api/'):
   return self.send(200,HTML,'text/html')
  if p=='/api/health':
   return self.send(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
  c=db()
  u=self.auth(c)
  if p=='/api/auth/me': return self.send(200,{'user':user(u)} if u else {'error':'unauthorized'}) if u else self.send(401,{'error':'unauthorized'})
  if not u:return self.send(401,{'error':'unauthorized'})
  m=re.match(r'/api/users/(\d+)$',p)
  if m:
   r=c.execute('select * from users where id=?',(m.group(1),)).fetchone();return self.send(200,{'user':user(r)}) if r else self.send(404,{'error':'not found'})
  if p=='/api/workspaces':
   rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(u['id'],)).fetchall();return self.send(200,{'workspaces':[obj(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.send(404,{'error':'not found'})
   cs=c.execute('select * from channels where workspace_id=? and (is_archived=0 or ?)',(w['id'],q.get('include_archived',['0'])[0] in ('1','true'))).fetchall()
   return self.send(200,{'workspace':obj(w),'channels':[channel(x) for x in cs],'read_state':{}})
  m=re.match(r'/api/workspaces/([^/]+)/members$',p)
  if m:
   w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone(); rows=c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall()
   return self.send(200,{'members':[dict(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/messages$',p)
  if m:
   rows=c.execute('select * from messages where channel_id=? and deleted=0 order by id desc limit 200',(m.group(1),)).fetchall();return self.send(200,{'messages':[msg(c,x) for x in rows],'next_cursor':None})
  m=re.match(r'/api/messages/(\d+)/replies$',p)
  if m:
   rows=c.execute('select * from messages where parent_id=? and deleted=0 order by id',(m.group(1),));return self.send(200,{'replies':[msg(c,x) for x in rows],'next_cursor':None})
  m=re.match(r'/api/channels/(\d+)/members$',p)
  if m:
   rows=c.execute('select u.* from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(m.group(1),));return self.send(200,{'members':[user(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/pins$',p)
  if m:
   rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(m.group(1),));return self.send(200,{'pins':[{'message':msg(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  if p.startswith('/api/search'):
   text=q.get('q',[''])[0];rows=c.execute("select * from messages where deleted=0 and body like ? order by id desc",('%'+text+'%',));return self.send(200,{'results':[msg(c,x) for x in rows],'next_cursor':None})
  m=re.match(r'/api/files/(\d+)(/download)?$',p)
  if m:
   r=c.execute('select * from files where id=?',(m.group(1),)).fetchone()
   if not r:return self.send(404,{'error':'not found'})
   if m.group(2):return self.send(200,r['data'],r['content_type'],{'Content-Disposition':'attachment; filename="'+r['filename']+'"'})
   d=obj(r);d.pop('data',None);return self.send(200,{'file':d})
  return self.send(404,{'error':'not found'})
 def do_POST(self):
  p=urlparse(self.path).path;c=db();b=self.body()
  if p=='/api/auth/register':
   if not re.fullmatch(r'[A-Za-z0-9_]+',str(b.get('username',''))) or len(b.get('password',''))<8:return self.send(400,{'error':'invalid registration'})
   try:
    c.execute('insert into users(username,password,display_name) values(?,?,?)',(b['username'],hashlib.sha256(b['password'].encode()).hexdigest(),b.get('display_name') or b['username']));c.commit()
   except:return self.send(409,{'error':'duplicate'})
   return self.login(c,b['username'],b['password'],201)
  if p=='/api/auth/login':return self.login(c,b.get('username'),b.get('password'))
  u=self.auth(c)
  if not u:return self.send(401,{'error':'unauthorized'})
  if p=='/api/workspaces':
   slug=b.get('slug',''); 
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return self.send(400,{'error':'invalid slug'})
   try:
    cur=c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,b.get('name',slug),u['id']));wid=cur.lastrowid;c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'));cur=c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'));cid=cur.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
   except:return self.send(409,{'error':'duplicate'})
   return self.send(201,{'workspace':obj(c.execute('select * from workspaces where id=?',(wid,)).fetchone()),'general_channel':channel(c.execute('select * from channels where id=?',(cid,)).fetchone())})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
   if not role or (b.get('is_private') and role['role'] not in ('owner','admin')):return self.send(403,{'error':'forbidden'})
   if not re.fullmatch(r'[a-z0-9-]{1,32}',b.get('name','')):return self.send(400,{'error':'invalid name'})
   if c.execute('select 1 from channels where workspace_id=? and name=?',(w['id'],b['name'])).fetchone():return self.send(409,{'error':'duplicate'})
   cur=c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],b['name'],int(bool(b.get('is_private'))),b.get('topic','')));cid=cur.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit();return self.send(201,{'channel':channel(c.execute('select * from channels where id=?',(cid,)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',p)
  if m:
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return self.send(404,{'error':'not found'})
   c.execute('update channels set is_archived=? where id=?',(1 if m.group(2)=='archive' else 0,ch['id']));c.commit()
   return self.send(200,{'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/read$',p)
  if m:
   ch=c.execute('select id from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return self.send(404,{'error':'not found'})
   return self.send(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':int(b.get('last_read_event_id',0)),'unread_count':0,'mention_count':0}})
  m=re.match(r'/api/channels/(\d+)/join$',p)
  if m:
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return self.send(404,{'error':'not found'})
   c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],u['id'],'member'));c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.commit();return self.send(200,{'channel':channel(ch)})
  m=re.match(r'/api/channels/(\d+)/messages$',p)
  if m:
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch or not b.get('body','').strip():return self.send(400,{'error':'empty message'})
   c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.execute('insert or ignore into seq values(?,0)',(ch['id'],));c.execute('update seq set n=n+1 where channel_id=?',(ch['id'],));eid=c.execute('select n from seq where channel_id=?',(ch['id'],)).fetchone()[0]
   cur=c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,event_id) values(?,?,?,?,?,?)',(ch['id'],u['id'],b['body'],b.get('parent_id'),now(),eid));mid=cur.lastrowid;c.commit();return self.send(201,{'message':msg(c,c.execute('select * from messages where id=?',(mid,)).fetchone())})
  m=re.match(r'/api/messages/(\d+)/reactions$',p)
  if m:
   c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),u['id'],b.get('emoji','👍')));c.commit();r=c.execute('select emoji,count(*) count from reactions where message_id=? group by emoji',(m.group(1),));return self.send(200,{'reactions':[dict(x) for x in r]})
  m=re.match(r'/api/messages/(\d+)/pin$',p)
  if m:c.execute('insert or ignore into pins values(?,?,?)',(m.group(1),u['id'],now()));c.commit();return self.send(200,{'pin':{'message_id':int(m.group(1)),'pinned_by':u['id']}})
  m=re.match(r'/api/dms$',p)
  if m:
   other=b.get('user_id');key='dm-'+str(min(u['id'],other))+'-'+str(max(u['id'],other));ch=c.execute('select * from channels where name=? and is_dm=1',(key,)).fetchone()
   if not ch:cur=c.execute('insert into channels(name,is_dm) values(?,1)',(key,));cid=cur.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.execute('insert into channel_members values(?,?)',(cid,other));c.commit()
   else:cid=ch['id']
   return self.send(200,{'channel_id':cid})
  return self.send(404,{'error':'not found'})
 def login(self,c,name,pw,status=200):
  r=c.execute('select * from users where username=? and password=?',(name,hashlib.sha256((pw or '').encode()).hexdigest())).fetchone()
  if not r:return self.send(401,{'error':'invalid credentials'})
  t=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(t,r['id']));c.commit();return self.send(status,{'user':user(r),'token':t})
 def do_PATCH(self):
  c=db();u=self.auth(c)
  if not u:return self.send(401,{'error':'unauthorized'})
  b=self.body();p=urlparse(self.path).path
  if p=='/api/users/me':
   allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:b[k] for k in allowed if k in b}
   if vals:c.execute('update users set '+','.join(k+'=?' for k in vals)+' where id=?',tuple(vals.values())+(u['id'],));c.commit()
   return self.send(200,{'user':user(c.execute('select * from users where id=?',(u['id'],)).fetchone())})
  m=re.match(r'/api/channels/(\d+)$',p)
  if m:
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return self.send(404,{'error':'not found'})
   if 'topic' in b:
    if len(str(b['topic']))>250:return self.send(400,{'error':'topic too long'})
    c.execute('update channels set topic=? where id=?',(b['topic'],ch['id']));c.commit()
   return self.send(200,{'channel':channel(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
  m=re.match(r'/api/messages/(\d+)$',p)
  if m:
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not r:return self.send(404,{'error':'not found'})
   if r['author_id']!=u['id']:return self.send(403,{'error':'forbidden'})
   c.execute('update messages set body=?,edited_at=? where id=?',(b.get('body',''),now(),m.group(1)));c.commit();return self.send(200,{'message':msg(c,c.execute('select * from messages where id=?',(m.group(1),)).fetchone())})
  return self.send(404,{'error':'not found'})
 def do_DELETE(self):
  c=db();u=self.auth(c)
  if not u:return self.send(401,{'error':'unauthorized'})
  m=re.match(r'/api/messages/(\d+)$',urlparse(self.path).path)
  if m:c.execute('update messages set deleted=1 where id=?',(m.group(1),));c.commit();return self.send(200,{'deleted':True})
  return self.send(404,{'error':'not found'})
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}button{border:0;padding:10px 15px;color:#fff;border-radius:4px}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.layout{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:white;padding:20px}.main{flex:1;padding:30px}.row{padding:10px;border-bottom:1px solid #ddd}.modal{max-width:500px;margin:auto}input,textarea{padding:10px;margin:5px;width:90%}</style></head><body><div id=app><div class=layout><aside class=side><h2 data-testid=workspace-header>Huddle</h2><div data-testid=current-user></div><button data-testid=logout-btn data-button-role=danger>Logout</button><h3>Channels</h3><div data-testid=channel-list></div><button data-testid=new-channel-btn data-button-role=secondary>New channel</button></aside><main class=main><h1 data-testid=channel-title># general</h1><div data-testid=channel-topic></div><div data-testid=message-list></div><form id=message-form><input data-testid=message-input id=message-input placeholder="Message"><button data-testid=send-btn data-button-role=primary>Send</button></form><div data-testid=thread-panel hidden></div></main></div></div><div id=auth-modal class=modal><h1>Sign in</h1><form data-testid=auth-form><input name=username placeholder=username><input name=password type=password placeholder=password><button data-testid=auth-submit data-button-role=primary>Sign in</button><button type=button data-testid=auth-toggle>Sign up</button></form></div><script>const $=s=>document.querySelector(s);let token=localStorage.getItem('huddle.token');let signup=false;let authError=document.createElement('div');authError.id='auth-error';authError.style='color:#e01e5a;padding:8px';$('[data-testid=auth-form]').prepend(authError);$('[data-testid=auth-toggle]').onclick=()=>{signup=!signup;$('[data-testid=auth-submit]').textContent=signup?'Sign up':'Sign in';authError.textContent='';};async function api(u,o={}){o.headers={...(o.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch('/api'+u,o);return [r,await r.json().catch(()=>({}))]}async function load(){if(!token)return;$('#auth-modal').hidden=true;let [r,me]=await api('/auth/me');if(!r.ok)return; $('[data-testid=current-user]').textContent=me.user.display_name;let [x,w]=await api('/workspaces');if(w.workspaces?.length){let [z,d]=await api('/workspaces/'+w.workspaces[0].slug);let list=$('[data-testid=channel-list]');d.channels.forEach(ch=>{let e=document.createElement('div');e.className='row';e.dataset.testid='channel-entry';e.dataset.channelId=ch.id;e.dataset.channelName=ch.name;e.textContent='# '+ch.name;e.onclick=()=>messages(ch);list.append(e)});if(d.channels[0])messages(d.channels[0])}}async function messages(ch){$('[data-testid=channel-title]').textContent='# '+ch.name;let [r,d]=await api('/channels/'+ch.id+'/messages');let box=$('[data-testid=message-list]');box.innerHTML='';(d.messages||[]).reverse().forEach(m=>{let e=document.createElement('div');e.dataset.testid='message';e.innerHTML='<b>'+m.author.display_name+'</b> <span data-testid=message-body>'+m.body+'</span>';box.append(e)});$('#message-form').onsubmit=async e=>{e.preventDefault();let v=$('#message-input').value;if(v){await api('/channels/'+ch.id+'/messages',{method:'POST',body:JSON.stringify({body:v})});$('#message-input').value='';messages(ch)}}} $('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),data=Object.fromEntries(f);if(signup)data.display_name=data.username;let [r,d]=await api(signup?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify(data)});if(r.ok){token=d.token;localStorage.setItem('huddle.token',token);window.__huddle_token=token;load()}else authError.textContent=d.error||'Unable to authenticate'};$('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};load()</script></body></html>'''

IRC_CLIENTS=[]
IRC_LOCK=threading.Lock()
def irc_send(sock,line):
 try: sock.sendall((line+'\r\n').encode())
 except: pass
class IRCHandler(socketserver.BaseRequestHandler):
 def handle(self):
  sock=self.request; self.nick=None; self.user=None; self.uid=None; self.token=None; self.joined={}
  buf=b''
  while True:
   try:
    data=sock.recv(4096)
    if not data: break
    buf+=data
    while b'\n' in buf:
     raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
     if not line: continue
     parts=line.split(' ',2); cmd=parts[0].upper(); rest=parts[1:]
     if cmd=='PASS':
      self.token=rest[0] if rest else ''
     elif cmd=='NICK':
      nick=rest[0] if rest else ''
      c=db(); exists=c.execute('select id from users where username=?',(nick,)).fetchone()
      authenticated=False
      if self.token:
       authenticated=bool(c.execute('select 1 from tokens t join users u on u.id=t.user_id where t.token=? and u.username=?',(self.token,nick)).fetchone())
      if exists and not authenticated and self.nick is None: irc_send(sock,':huddle 433 * '+nick+' :Nickname in use')
      else:self.nick=nick
     elif cmd=='USER':
      self.user=rest[0] if rest else 'irc'
      if self.nick:
       irc_send(sock,':huddle 001 '+self.nick+' :Welcome to Huddle')
       for n in ('002','003','004','005'): irc_send(sock,':huddle '+n+' '+self.nick+' :Huddle')
       irc_send(sock,':huddle 422 '+self.nick+' :MOTD File is missing')
     elif cmd=='PING':
      irc_send(sock,':huddle PONG '+(rest[-1] if rest else 'huddle'))
     elif cmd=='QUIT':
      return
     elif cmd=='JOIN':
      if not self.nick or not self.token:
       irc_send(sock,':huddle 451 * :You have not registered'); continue
      c=db(); u=c.execute('select * from users u join tokens t on t.user_id=u.id where t.token=?',(self.token,)).fetchone()
      if not u:
       irc_send(sock,':huddle 464 * :Password incorrect'); continue
      self.uid=u['id']
      for name in (rest[0] if rest else '').split(','):
       if not name.startswith('#') or '/' not in name:
        irc_send(sock,':huddle 403 '+self.nick+' '+name+' :No such channel'); continue
       slug,chname=name[1:].split('/',1)
       ch=c.execute('select ch.*,w.slug from channels ch join workspaces w on w.id=ch.workspace_id where w.slug=? and ch.name=?',(slug,chname)).fetchone()
       if not ch:
        irc_send(sock,':huddle 403 '+self.nick+' '+name+' :No such channel'); continue
       self.joined[ch['id']]=name
       c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],u['id'],'member'));c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],u['id']));c.commit()
       irc_send(sock,':'+self.nick+'!'+u['username']+'@localhost JOIN '+name)
       names=[x['username'] for x in c.execute('select u.username from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(ch['id'],))]
       irc_send(sock,':huddle 353 '+self.nick+' = '+name+' : '+' '.join(names))
       irc_send(sock,':huddle 366 '+self.nick+' '+name+' :End of NAMES list')
     elif cmd=='NAMES':
      irc_send(sock,':huddle 366 '+(self.nick or '*')+' '+(rest[0] if rest else '*')+' :End of NAMES list')
     elif cmd=='PRIVMSG':
      if len(rest)<2: continue
      target=rest[0]; body=rest[1].lstrip(':')
      if target not in self.joined.values(): irc_send(sock,':huddle 404 '+(self.nick or '*')+' '+target+' :Cannot send to channel'); continue
      cid=next(k for k,v in self.joined.items() if v==target); c=db()
      ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
      if not ch or not self.uid: continue
      c.execute('insert or ignore into seq values(?,0)',(cid,));c.execute('update seq set n=n+1 where channel_id=?',(cid,))
      eid=c.execute('select n from seq where channel_id=?',(cid,)).fetchone()[0]
      c.execute('insert into messages(channel_id,author_id,body,created_at,event_id) values(?,?,?,?,?)',(cid,self.uid,body,now(),eid));c.commit()
      with IRC_LOCK:
       for other in IRC_CLIENTS:
        if other is not self and cid in other.joined:
         irc_send(other.request,':'+self.nick+'!'+(u['username'] if 'u' in locals() else self.nick)+'@localhost PRIVMSG '+target+' :'+body)
     elif cmd in ('MOTD','WHO','LIST','TOPIC','MODE'):
      if cmd=='TOPIC': irc_send(sock,':huddle 331 '+(self.nick or '*')+' '+(rest[0] if rest else '*')+' :No topic is set')
     elif self.nick is not None:
      irc_send(sock,':huddle 421 '+self.nick+' '+cmd+' :Unknown command')
   except Exception: break
 def setup(self):
  super().setup()
  with IRC_LOCK: IRC_CLIENTS.append(self)
  # registration numerics are sent after NICK/USER in a lightweight delayed manner
  old_handle=self.handle
 def finish(self):
  with IRC_LOCK:
   if self in IRC_CLIENTS: IRC_CLIENTS.remove(self)
  super().finish()
class IRCTCP(socketserver.ThreadingTCPServer):
 allow_reuse_address=True

if __name__=='__main__':
 port=int(os.environ.get('PORT','8000'))
 if os.environ.get('NODE_ID','0')=='0':
  try: threading.Thread(target=lambda: IRCTCP(('0.0.0.0',6667),IRCHandler).serve_forever(),daemon=True).start()
  except OSError: pass
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

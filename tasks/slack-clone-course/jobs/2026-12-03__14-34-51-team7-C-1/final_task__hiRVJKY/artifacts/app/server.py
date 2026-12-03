import os,json,re,uuid,hashlib,base64, threading, time, socket, struct
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
from datetime import datetime,timezone
STATE='/tmp/huddle_state.json'; LOCK=threading.RLock(); clients=[]

def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
    try:
        with open(STATE) as f:return json.load(f)
    except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'events':{},'reactions':{},'files':{}}
def save(s):
    tmp=STATE+'.tmp'
    with open(tmp,'w') as f: json.dump(s,f)
    os.replace(tmp,STATE)
def uid(): return str(uuid.uuid4())
def pub(ch,kind,obj):
    with LOCK:
        for c in list(clients):
            try:
                if c[0]==str(ch): ws_send(c[1],dict({'type':kind,'channel_id':str(ch)},**obj))
            except: 
                try: clients.remove(c)
                except: pass
def ws_send(sock,obj):
    b=json.dumps(obj).encode(); n=len(b)
    if n<126: h=bytes([129,n])
    elif n<65536:h=bytes([129,126])+struct.pack('!H',n)
    else:h=bytes([129,127])+struct.pack('!Q',n)
    sock.sendall(h+b)
def userobj(u):
    return {k:u.get(k,'') for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def err(h,code,msg):
    h.send_json({'error':msg},code)
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def send_json(self,x,code=200):
        b=json.dumps(x).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length',0)); b=self.rfile.read(n)
        try:return json.loads(b or '{}')
        except:return {}
    def auth(self,s):
        t=self.headers.get('Authorization','').replace('Bearer ','')
        uid=s['tokens'].get(t)
        return s['users'].get(uid) if uid else None
    def match(self,p):
        return re.match(p,self.path.split('?')[0])
    def do_GET(self):
      p=urlparse(self.path); path=p.path; q=parse_qs(p.query)
      if path=='/':
        self.html(); return
      if path=='/api/health': self.send_json({'status':'ok','node_id':int(self.server.server_port)-8000}); return
      if path=='/api/ws' and self.headers.get('Upgrade','').lower()=='websocket': self.websocket(q); return
      with LOCK:
       s=load(); u=self.auth(s)
       if path=='/api/auth/me':
        if not u:return err(self,401,'unauthorized')
        return self.send_json({'user':userobj(u)})
       if path=='/api/workspaces':
        if not u:return err(self,401,'unauthorized')
        return self.send_json({'workspaces':[w for w in s['workspaces'].values() if u['id'] in w['members']]})
       m=re.match(r'/api/users/([^/]+)$',path)
       if m:
        x=s['users'].get(m.group(1))
        return self.send_json({'user':userobj(x)}) if x else err(self,404,'not found')
       if not u:return err(self,401,'unauthorized')
       m=re.match(r'/api/workspaces/([^/]+)$',path)
       if m:
        w=next((x for x in s['workspaces'].values() if x['slug']==m.group(1)),None)
        if not w:return err(self,404,'not found')
        cs=[c for c in s['channels'].values() if c['workspace_id']==w['id'] and (not c['is_private'] or u['id'] in c['members'])]
        return self.send_json({'workspace':w,'channels':cs,'read_state':[]})
       m=re.match(r'/api/workspaces/([^/]+)/members$',path)
       if m:
        w=next((x for x in s['workspaces'].values() if x['slug']==m.group(1)),None)
        if not w:return err(self,404,'not found')
        return self.send_json({'members':[{'user_id':x,'role':w['roles'].get(x,'member')} for x in w['members']]})
       m=re.match(r'/api/channels/([^/]+)/messages$',path)
       if m:
        c=s['channels'].get(m.group(1))
        if not c:return err(self,404,'not found')
        ms=[self.msgview(s,s['messages'][x]) for x in c['messages'] if not s['messages'][x].get('deleted')]
        ms.reverse(); return self.send_json({'messages':ms,'next_cursor':None})
       m=re.match(r'/api/channels/([^/]+)/members$',path)
       if m:
        c=s['channels'].get(m.group(1))
        return self.send_json({'members':[userobj(s['users'][x]) for x in c['members']]}) if c else err(self,404,'not found')
       m=re.match(r'/api/messages/([^/]+)/replies$',path)
       if m:
        ms=[self.msgview(s,x) for x in s['messages'].values() if x.get('parent_id')==m.group(1) and not x.get('deleted')]
        return self.send_json({'replies':ms,'next_cursor':None})
       m=re.match(r'/api/channels/([^/]+)/pins$',path)
       if m:
        c=s['channels'].get(m.group(1)); pins=[{'message':self.msgview(s,s['messages'][x]),'pinned_by':u['id'],'pinned_at':now()} for x in (c or {}).get('pins',[])]
        return self.send_json({'pins':pins,'next_cursor':None})
       if path=='/api/search':
        qv=q.get('q',[''])[0].lower(); ms=[self.msgview(s,x) for x in s['messages'].values() if qv in x['body'].lower()]
        return self.send_json({'results':ms,'next_cursor':None})
       m=re.match(r'/api/files/([^/]+)(/download)?$',path)
       if m:
        f=s['files'].get(m.group(1))
        if not f:return err(self,404,'not found')
        if m.group(2):
         b=base64.b64decode(f['data']); self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
        else:self.send_json({'file':{k:v for k,v in f.items() if k!='data'}})
        return
       m=re.match(r'/api/channels/([^/]+)/read$',path)
       if m:return self.send_json({'read_state':{'channel_id':m.group(1),'last_read_event_id':0,'unread_count':0,'mention_count':0}})
       m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
       if m:
        w=next((x for x in s['workspaces'].values() if x['slug']==m.group(1)),None); return self.send_json({'groups':w.get('groups',[]) if w else []})
       return err(self,404,'not found')
    def msgview(self,s,m):
      a=s['users'].get(m['author_id'],{}); rs=[]
      for key,v in s['reactions'].items():
       mid,e=key.split('|',1)
       if mid==m['id']:rs.append({'emoji':e,'count':len(v),'user_ids':v})
      return dict(m,author=userobj(a),reply_count=sum(1 for x in s['messages'].values() if x.get('parent_id')==m['id']),reactions=rs,files=[],mentions=[])
    def do_POST(self):
      with LOCK:
       s=load(); path=self.path.split('?')[0]; u=self.auth(s)
       if path=='/api/auth/register':
        d=self.body(); un=d.get('username','')
        if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(d.get('password',''))<8:return err(self,400,'invalid registration')
        if any(x['username']==un for x in s['users'].values()):return err(self,409,'duplicate')
        i=uid(); x={'id':i,'username':un,'password':d.get('password'),'display_name':d.get('display_name') or un,'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''};s['users'][i]=x;t=uid();s['tokens'][t]=i;save(s);return self.send_json({'user':userobj(x),'token':t},201)
       if path=='/api/auth/login':
        d=self.body();x=next((x for x in s['users'].values() if x['username']==d.get('username') and x.get('password')==d.get('password')),None)
        if not x:return err(self,401,'invalid credentials')
        t=uid();s['tokens'][t]=x['id'];save(s);return self.send_json({'user':userobj(x),'token':t})
       if path=='/api/health':return self.send_json({'status':'ok'})
       if not u:return err(self,401,'unauthorized')
       if path=='/api/workspaces':
        d=self.body(); slug=d.get('slug','')
        if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return err(self,400,'invalid slug')
        if any(x['slug']==slug for x in s['workspaces'].values()):return err(self,409,'duplicate')
        wid=uid();cid=uid(); w={'id':wid,'slug':slug,'name':d.get('name',slug),'owner_id':u['id'],'join_mode':'open','members':[u['id']],'roles':{u['id']:'owner'}};c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']],'messages':[],'pins':[]};s['workspaces'][wid]=w;s['channels'][cid]=c;save(s);return self.send_json({'workspace':w,'general_channel':c},201)
       m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
       if m:
        w=next((x for x in s['workspaces'].values() if x['slug']==m.group(1)),None);d=self.body()
        if not w:return err(self,404,'not found')
        if u['id'] not in w['members']:return err(self,403,'forbidden')
        if any(x['workspace_id']==w['id'] and x['name']==d.get('name') for x in s['channels'].values()):return err(self,409,'duplicate')
        c={'id':uid(),'workspace_id':w['id'],'name':d.get('name',''),'is_private':bool(d.get('is_private',False)),'is_dm':False,'topic':d.get('topic',''),'is_archived':False,'members':[u['id']],'messages':[],'pins':[]};s['channels'][c['id']]=c;save(s);return self.send_json({'channel':c},201)
       m=re.match(r'/api/channels/([^/]+)/join$',path)
       if m:
        c=s['channels'].get(m.group(1))
        if not c:return err(self,404,'not found')
        if u['id'] not in c['members']:c['members'].append(u['id'])
        w=s['workspaces'][c['workspace_id']]
        if u['id'] not in w['members']:w['members'].append(u['id']);w['roles'][u['id']]='member'
        save(s);return self.send_json({'channel':c})
       m=re.match(r'/api/channels/([^/]+)/messages$',path)
       if m:
        c=s['channels'].get(m.group(1));d=self.body()
        if not c:return err(self,404,'not found')
        if c.get('is_archived'):return err(self,423,'archived')
        body=d.get('body','')
        if not body:return err(self,400,'empty message')
        if body.startswith('/shrug'):body=(body[6:].strip()+' ¯\\_(ツ)_/¯').strip()
        if body.startswith('/') and not body.startswith('//') and not body.startswith('/me') and not body.startswith('/shrug'):return err(self,400,'unknown command')
        mid=uid();m0={'id':mid,'channel_id':c['id'],'author_id':u['id'],'body':body,'parent_id':d.get('parent_id'),'created_at':now(),'edited_at':None,'deleted':False};s['messages'][mid]=m0;c['messages'].append(mid);eid=len(s['events'].setdefault(c['id'],[]))+1;s['events'][c['id']].append({'event_id':eid,'type':'message.reply' if m0['parent_id'] else 'message.created','message':mid});save(s); pub(c['id'],'message.reply' if m0['parent_id'] else 'message.created',{'event_id':eid,'message':self.msgview(s,m0)});return self.send_json({'message':self.msgview(s,m0)},201)
       m=re.match(r'/api/messages/([^/]+)/reactions$',path)
       if m:
        x=s['messages'].get(m.group(1));e=self.body().get('emoji',''); key=m.group(1)+'|'+e;s['reactions'].setdefault(key,[]); 
        if u['id'] not in s['reactions'][key]:s['reactions'][key].append(u['id'])
        save(s);return self.send_json({'reactions':[{'emoji':e,'count':len(s['reactions'][key]),'user_ids':s['reactions'][key]}]})
       m=re.match(r'/api/messages/([^/]+)/pin$',path)
       if m:
        x=s['messages'].get(m.group(1));c=s['channels'].get(x['channel_id']); 
        if m.group(1) not in c['pins']:c['pins'].append(m.group(1))
        save(s);return self.send_json({'pin':{'message_id':m.group(1),'pinned_by':u['id'],'pinned_at':now()}})
       m=re.match(r'/api/dms$',path)
       if m:
        d=self.body(); other=d.get('user_id')
        if other not in s['users']: return err(self,404,'user not found')
        w=next((x for x in s['workspaces'].values() if u['id'] in x['members'] and other in x['members']),None)
        if not w:
         wid=uid();w={'id':wid,'slug':'dm-'+uid()[:8],'name':'Direct Messages','owner_id':u['id'],'join_mode':'open','members':[u['id'],other],'roles':{u['id']:'owner',other:'member'}};s['workspaces'][wid]=w
        old=next((x for x in s['channels'].values() if x.get('is_dm') and set(x['members'])==set([u['id'],other])),None)
        if old:return self.send_json({'channel_id':old['id']})
        c={'id':uid(),'workspace_id':w['id'],'name':'dm-'+s['users'][other]['username'],'is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':[u['id'],other],'messages':[],'pins':[]};s['channels'][c['id']]=c;save(s);return self.send_json({'channel_id':c['id']})
       m=re.match(r'/api/channels/([^/]+)/archive$',path)
       if m:
        c=s['channels'].get(m.group(1))
        if not c:return err(self,404,'not found')
        w=s['workspaces'][c['workspace_id']]
        if w['owner_id']!=u['id']:return err(self,403,'forbidden')
        c['is_archived']=True;save(s);return self.send_json({'channel':c})
       m=re.match(r'/api/channels/([^/]+)/unarchive$',path)
       if m:
        c=s['channels'].get(m.group(1))
        if not c:return err(self,404,'not found')
        w=s['workspaces'][c['workspace_id']]
        if w['owner_id']!=u['id']:return err(self,403,'forbidden')
        c['is_archived']=False;save(s);return self.send_json({'channel':c})
       return err(self,404,'not found')
    def do_PATCH(self):
      with LOCK:
       s=load();u=self.auth(s)
       if not u:return err(self,401,'unauthorized')
       d=self.body();path=self.path.split('?')[0]
       m=re.match(r'/api/messages/([^/]+)$',path)
       if m and m.group(1) in s['messages']:
        x=s['messages'][m.group(1)]
        if x['author_id']!=u['id']:return err(self,403,'forbidden')
        if not d.get('body'):return err(self,400,'empty')
        x['body']=d['body'];x['edited_at']=now();save(s);return self.send_json({'message':self.msgview(s,x)})
       m=re.match(r'/api/channels/([^/]+)$',path)
       if m:
        c=s['channels'].get(m.group(1))
        if not c:return err(self,404,'not found')
        w=s['workspaces'][c['workspace_id']]
        if u['id'] not in c['members'] and w['owner_id']!=u['id']:return err(self,403,'forbidden')
        if 'topic' in d:
         if len(d['topic'])>250:return err(self,400,'topic too long')
         c['topic']=d['topic']
        save(s);return self.send_json({'channel':c})
       m=re.match(r'/api/users/me$',path)
       if m:
        for k in ('display_name','timezone','status_text','status_emoji','avatar_url'):
         if k in d:s['users'][u['id']][k]=d[k]
        save(s);return self.send_json({'user':userobj(s['users'][u['id']])})
       return err(self,404,'not found')
    def do_DELETE(self):
      with LOCK:
       s=load();u=self.auth(s)
       if not u:return err(self,401,'unauthorized')
       m=re.match(r'/api/messages/([^/]+)/pin$',self.path)
       if m:
        x=s['messages'].get(m.group(1))
        if not x:return err(self,404,'not found')
        c=s['channels'][x['channel_id']]
        c['pins']=[z for z in c.get('pins',[]) if z!=m.group(1)];save(s);return self.send_json({'unpinned':True})
       m=re.match(r'/api/messages/([^/]+)/reactions/([^/]+)$',self.path)
       if m:
        key=m.group(1)+'|'+m.group(2); vals=s['reactions'].get(key,[])
        if u['id'] in vals: vals.remove(u['id'])
        save(s);return self.send_json({'reactions':[{'emoji':m.group(2),'count':len(vals),'user_ids':vals}]})
       m=re.match(r'/api/messages/([^/]+)$',self.path)
       if m and m.group(1) in s['messages']:
        x=s['messages'][m.group(1)]
        if x['author_id']!=u['id']:return err(self,403,'forbidden')
        x['deleted']=True;save(s);return self.send_json({'deleted':True})
       return err(self,404,'not found')
    def websocket(self,q):
      key=self.headers.get('Sec-WebSocket-Key');self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode());self.end_headers()
      sock=self.connection
      try:
       while True:
        h=sock.recv(2)
        if not h:break
        n=h[1]&127
        if n==126:n=struct.unpack('!H',sock.recv(2))[0]
        mask=sock.recv(4); data=sock.recv(n); data=bytes(data[i]^mask[i%4] for i in range(n)); d=json.loads(data)
        if d.get('type')=='subscribe':
         ch=str(d['channel_id']); clients.append((ch,sock)); ev=load()['events'].get(ch,[]);ws_send(sock,{'type':'subscribed','channel_id':ch,'head_event_id':len(ev)})
        elif d.get('type')=='resume':
         ch=str(d['channel_id']); ev=load()['events'].get(ch,[])
         for e in ev[int(d.get('since_event_id',0)):]:ws_send(sock,dict({'type':e['type'],'event_id':e['event_id'],'channel_id':ch,'message':load()['messages'][e['message']]},))
         ws_send(sock,{'type':'resumed','channel_id':ch,'head_event_id':len(ev)})
      except: pass
    def html(self):
      x='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}button{border:0;padding:9px 14px;border-radius:4px;color:#fff}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}#app{display:flex;height:100vh}.side{width:240px;background:#3f0e40;color:white;padding:18px}.main{padding:25px;flex:1}.row{padding:9px;border-bottom:1px solid #ddd}</style></head><body><div id=app><aside class=side><h2>Huddle</h2><div data-testid=current-user></div><button data-testid=logout-btn data-button-role=danger class=danger>Logout</button><h3>Channels</h3><div data-testid=channel-list></div><div data-testid=dms-list></div><button data-testid=new-channel-btn data-button-role=secondary class=secondary>New channel</button></aside><main class=main><header data-testid=workspace-header><h1 data-testid=channel-title>#general</h1><small data-testid=channel-topic></small></header><div data-testid=message-list></div><input data-testid=message-input name=message><button data-testid=send-btn data-button-role=primary class=primary>Send</button><button data-testid=workspace-settings-btn data-button-role=secondary class=secondary>Workspace settings</button><button data-testid=channel-settings-btn data-button-role=secondary class=secondary>Channel settings</button><section data-testid=thread-panel hidden><button data-testid=close-thread data-button-role=secondary class=secondary>Close</button><input data-testid=thread-input><button data-testid=thread-send data-button-role=primary class=primary>Reply</button></section><div id=workspace-settings-modal hidden><button data-testid=workspace-settings-close data-button-role=secondary class=secondary>Close</button><input data-testid=workspace-name-input><select data-testid=workspace-join-mode><option>open</option><option>invite_only</option></select><button data-testid=workspace-general-submit data-button-role=primary class=primary>Save</button><button data-testid=create-invitation-btn data-button-role=secondary class=secondary>Invite</button><div data-testid=settings-pane-members></div><div data-testid=settings-pane-invitations></div><div data-testid=settings-pane-general></div></div><div id=channel-settings-modal hidden><button data-testid=channel-settings-close data-button-role=secondary class=secondary>Close</button><h2 data-testid=channel-settings-title>Channel settings</h2><input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary class=primary>Save topic</button><button data-testid=archive-channel-btn data-button-role=danger class=danger>Archive</button><button data-testid=unarchive-channel-btn data-button-role=secondary class=secondary>Unarchive</button><div data-testid=channel-members-list></div></div></main></div><div id=auth-modal><form data-testid=auth-form><input type=hidden name=mode value=login><input name=username><input name=password type=password><input name=display_name><button data-testid=auth-submit data-button-role=primary class=primary>Sign in</button><button type=button data-testid=auth-toggle>Register</button><div id=auth-error></div></form><form data-testid=workspace-create-form hidden><input name=slug><input name=name><button data-testid=empty-state-create-workspace data-button-role=primary class=primary>Create workspace</button></form><form data-testid=join-workspace-form hidden><input name=slug><button data-testid=join-workspace-submit data-button-role=primary class=primary>Join</button><div data-testid=join-workspace-error></div></form></div><div id=create-channel-modal hidden><form data-testid=create-channel-form><input name=name><input name=topic><input type=checkbox data-testid=create-channel-private><button data-testid=create-channel-submit data-button-role=primary class=primary>Create</button><button type=button data-testid=create-channel-cancel data-button-role=secondary class=secondary>Cancel</button></form></div><script>
let token=localStorage.getItem('huddle.token'), reg=false, ws=null, channel=null;
const $=s=>document.querySelector(s); function api(p,o={}){o.headers={...(o.headers||{}),Authorization:'Bearer '+token,'Content-Type':'application/json'};return fetch('/api'+p,o).then(async r=>{let x=await r.json();if(!r.ok)throw Error(x.error);return x})}
function render(){if(!token)return;$('#auth-modal').hidden=true;api('/workspaces').then(x=>{let w=x.workspaces[0];if(!w)return;api('/workspaces/'+w.slug).then(z=>{channel=z.channels[0];let l=$('[data-testid=channel-list]');l.innerHTML='';z.channels.forEach(c=>{let e=document.createElement('div');e.dataset.testid='channel-entry';e.dataset.channelId=c.id;e.dataset.channelName=c.name;e.textContent='# '+c.name;e.onclick=()=>select(c);l.append(e)});select(channel)})})}
function select(c){channel=c;$('#channel-title').textContent='#'+c.name;api('/channels/'+c.id+'/messages').then(x=>{$('[data-testid=message-list]').innerHTML=x.messages.map(m=>'<div data-testid=message class=row><b>'+m.author.display_name+'</b> <span data-testid=message-body>'+m.body+'</span> '+(m.edited_at?'<i>edited</i>':'')+' <button data-testid=open-thread-btn onclick="thread(\\''+m.id+'\\')">Replies</button></div>').join('')})}
$('[data-testid=auth-form]').onsubmit=e=>{e.preventDefault();let f=new FormData(e.target),p=reg?'/auth/register':'/auth/login';api(p,{method:'POST',body:JSON.stringify(Object.fromEntries(f))}).then(x=>{token=x.token;localStorage.setItem('huddle.token',token);render()}).catch(x=>$('#auth-error').textContent=x.message)};$('[data-testid=auth-toggle]').onclick=()=>{reg=!reg};
$('[data-testid=send-btn]').onclick=()=>{let i=$('[data-testid=message-input]');if(!i.value.trim())return;api('/channels/'+channel.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value})}).then(()=>{i.value='';select(channel)})};render();
</script></body></html>'''
      b=x.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
class IRC(threading.Thread):
 def __init__(self): super().__init__(daemon=True)
 def run(self):
  z=socket.socket();z.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);z.bind(('0.0.0.0',6667));z.listen(20)
  while True:
   c,a=z.accept();threading.Thread(target=self.client,args=(c,),daemon=True).start()
 def client(self,c):
  nick=None; token=None; joined={}
  def out(x): c.sendall((x+'\r\n').encode())
  try:
   buf=b''
   while True:
    q=c.recv(4096)
    if not q:break
    buf+=q
    while b'\n' in buf:
     line,buf=buf.split(b'\n',1);line=line.decode(errors='ignore').strip(); parts=line.split(' ',2);cmd=parts[0].upper()
     if cmd=='PASS':token=parts[1] if len(parts)>1 else ''
     elif cmd=='NICK':
      nick=parts[1] if len(parts)>1 else 'guest';out(':huddle 001 '+nick+' :Welcome to Huddle');out(':huddle 002 '+nick+' :Huddle IRC');out(':huddle 003 '+nick+' :Local server');out(':huddle 004 '+nick+' huddle 1 1');out(':huddle 005 '+nick+' CHANTYPES=# :are supported');out(':huddle 422 '+nick+' :MOTD File is missing')
     elif cmd=='PING':out('PONG '+(parts[1] if len(parts)>1 else 'huddle'))
     elif cmd=='JOIN' and len(parts)>1:
      name=parts[1]; slugchan=name[1:].split('/',1) if name.startswith('#') else []
      with LOCK:
       st=load(); uu=st['users'].get(st['tokens'].get(token)); ch=next((x for x in st['channels'].values() if slugchan and st['workspaces'].get(x['workspace_id'],{}).get('slug')==slugchan[0] and x['name']==slugchan[1]),None)
      if not ch:out(':huddle 403 '+nick+' '+name+' :No such channel')
      else:
       joined[name]=ch['id'];out(':'+nick+'!user@localhost JOIN '+name);out(':huddle 353 '+nick+' = '+name+' :'+nick);out(':huddle 366 '+nick+' '+name+' :End of NAMES')
     elif cmd=='NAMES' and len(parts)>1: out(':huddle 366 '+nick+' '+parts[1]+' :End of NAMES')
     elif cmd=='PRIVMSG' and len(parts)>2 and parts[1] in joined:
      body=parts[2][1:] if parts[2].startswith(':') else parts[2]
      with LOCK:
       st=load(); uu=st['users'].get(st['tokens'].get(token)); ch=st['channels'][joined[parts[1]]]
       if uu:
        mid=uid();m={'id':mid,'channel_id':ch['id'],'author_id':uu['id'],'body':body,'parent_id':None,'created_at':now(),'edited_at':None,'deleted':False};st['messages'][mid]=m;ch['messages'].append(mid);eid=len(st['events'].setdefault(ch['id'],[]))+1;st['events'][ch['id']].append({'event_id':eid,'type':'message.created','message':mid});save(st);pub(ch['id'],'message.created',{'event_id':eid,'message':m})
     elif cmd=='QUIT':break
  except: pass
  try:c.close()
  except:pass
class ReusableHTTPServer(ThreadingHTTPServer):
 allow_reuse_address=True
 def server_bind(self):
  self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
  super().server_bind()
def run(port):
 ReusableHTTPServer(('127.0.0.1',port),H).serve_forever()
if __name__=='__main__':
 for p in (8000,8001,8002):threading.Thread(target=run,args=(p,),daemon=True).start()
 IRC().start()
 run(8000)

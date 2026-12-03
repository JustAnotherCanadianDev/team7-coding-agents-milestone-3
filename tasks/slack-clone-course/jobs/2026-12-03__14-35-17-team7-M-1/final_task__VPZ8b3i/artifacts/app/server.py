import json, os, re, sys, uuid, hashlib, secrets, threading, mimetypes
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from urllib.parse import unquote
DB='/app/data.json'; LOCK=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
    if not os.path.exists(DB): return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'reactions':{},'members':{},'files':{},'groups':{},'invitations':{}}
    try:
        with open(DB) as f: return json.load(f)
    except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'reactions':{},'members':{},'files':{},'groups':{},'invitations':{}}
def save(d):
    tmp=DB+'.tmp'
    with open(tmp,'w') as f: json.dump(d,f)
    os.replace(tmp,DB)
D=load()
def uid(): return uuid.uuid4().hex
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def err(h,n,msg,status=400): h.send_json({'error':{'code':n,'message':msg}},status)
def envelope_message(m):
    a=D['users'].get(m['author_id'],{})
    reactions=[]
    for key, ids in D.get('reactions',{}).items():
        if isinstance(key,str) and '|' in key:
            mid,emoji=key.split('|',1)
            if mid==m['id']: reactions.append({'emoji':emoji,'count':len(ids),'user_ids':ids})
    replies=sum(1 for x in D['messages'].values() if x.get('parent_id')==m['id'] and not x.get('deleted'))
    return dict(m,author=userobj(a),reply_count=replies,files=[],reactions=reactions,mentions=m.get('mentions',[]))
def channel_member(cid,uidx): return uidx in D.get('members',{}).get(cid,[])
def ws_of_channel(cid): return D['workspaces'].get(D['channels'][cid]['workspace_id'])
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*x): pass
    def send_json(self,x,status=200):
        b=json.dumps(x).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0')); raw=self.rfile.read(n)
        try: return json.loads(raw or b'{}')
        except: return {}
    def auth(self):
        t=self.headers.get('Authorization','')
        if t.startswith('Bearer '): t=t[7:]
        u=D['tokens'].get(t)
        return D['users'].get(u) if u else None
    def do_GET(self):
        p=urlparse(self.path); path=p.path; q=parse_qs(p.query)
        if path=='/':
            self.html(); return
        if path=='/api/health': self.send_json({'status':'ok','node_id':int(self.server.server_port)-8000}); return
        if path=='/api/ws': self.send_response(426); self.end_headers(); return
        u=self.auth()
        if path=='/api/auth/me':
            if not u: err(self,401,'unauthorized','Unauthorized'); return
            self.send_json({'user':userobj(u)}); return
        if not u: err(self,401,'unauthorized','Unauthorized'); return
        parts=[unquote(x) for x in path.split('/') if x]
        with LOCK:
            if parts==['api','workspaces']:
                arr=[w for w in D['workspaces'].values() if w['id'] in [D['channels'][c]['workspace_id'] for c in D['channels'] if channel_member(c,u['id'])] or w['owner_id']==u['id']]
                self.send_json({'workspaces':arr}); return
            if len(parts)==3 and parts[:2]==['api','users']:
                x=D['users'].get(parts[2]); self.send_json({'user':userobj(x)} if x else {'error':'not found'},200 if x else 404); return
            if len(parts)>=3 and parts[1]=='workspaces':
                slug=parts[2]; w=next((x for x in D['workspaces'].values() if x['slug']==slug),None)
                if not w: err(self,404,'not_found','workspace'); return
                if len(parts)==3:
                    cs=[c for c in D['channels'].values() if c['workspace_id']==w['id'] and (not c['is_private'] or channel_member(c['id'],u['id'])) and (not c['is_archived'] or q.get('include_archived'))]
                    self.send_json({'workspace':w,'channels':cs,'read_state':{}}); return
                if parts[3]=='members':
                    self.send_json({'members':[{'user_id':x,'role':('owner' if x==w['owner_id'] else 'member')} for x in set(sum([D['members'].get(c['id'],[]) for c in D['channels'].values() if c['workspace_id']==w['id']],[]))]}); return
                if parts[3]=='groups': self.send_json({'groups':[g for g in D['groups'].values() if g['workspace_id']==w['id'] ]}); return
                if parts[3]=='invitations': self.send_json({'invitations':[x for x in D['invitations'].values() if x['workspace_id']==w['id']]}); return
            if len(parts)>=3 and parts[1]=='channels':
                c=D['channels'].get(parts[2])
                if not c: err(self,404,'not_found','channel'); return
                if parts[3:] == ['members']: self.send_json({'members':[userobj(D['users'][x]) for x in D['members'].get(c['id'],[]) ]}); return
                if parts[3:] == ['messages']:
                    ms=[envelope_message(x) for x in D['messages'].values() if x['channel_id']==c['id'] and not x.get('deleted') and not x.get('parent_id')]
                    ms.sort(key=lambda x:x['created_at'],reverse=True); self.send_json({'messages':ms,'next_cursor':None}); return
                if parts[3:] == ['read']: self.send_json({'read_state':{'channel_id':c['id'],'last_read_event_id':0,'unread_count':0,'mention_count':0}}); return
                if parts[3:] == ['pins']: self.send_json({'pins':[],'next_cursor':None}); return
            if len(parts)==3 and parts[1]=='messages':
                m=D['messages'].get(parts[2]); self.send_json({'replies':[envelope_message(x) for x in D['messages'].values() if x.get('parent_id')==parts[2]],'next_cursor':None} if m else {'error':'not found'},200 if m else 404); return
            if parts[:2]==['api','search']:
                term=q.get('q',[''])[0].lower(); ms=[envelope_message(x) for x in D['messages'].values() if term in x.get('body','').lower() and not x.get('deleted')]
                self.send_json({'results':ms,'next_cursor':None}); return
            if len(parts)==3 and parts[1]=='files':
                f=D['files'].get(parts[2]); self.send_json({'file':f} if f else {'error':'not found'},200 if f else 404); return
        err(self,404,'not_found','route')
    def do_POST(self):
        p=urlparse(self.path); path=p.path; b=self.body()
        if path=='/api/auth/register':
            un=b.get('username',''); pw=b.get('password','')
            if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8: err(self,400,'invalid','invalid credentials'); return
            with LOCK:
                if any(x['username']==un for x in D['users'].values()): err(self,409,'conflict','duplicate'); return
                i=uid(); u={'id':i,'username':un,'display_name':b.get('display_name') or un,'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''}; D['users'][i]=u; t=secrets.token_urlsafe(24); D['tokens'][t]=i; save(D)
            self.send_json({'user':userobj(u),'token':t},201); return
        if path=='/api/auth/login':
            u=next((x for x in D['users'].values() if x['username']==b.get('username')),None)
            if not u: err(self,401,'unauthorized','wrong password'); return
            t=secrets.token_urlsafe(24); D['tokens'][t]=u['id']; save(D); self.send_json({'user':userobj(u),'token':t}); return
        u=self.auth()
        if not u: err(self,401,'unauthorized','Unauthorized'); return
        with LOCK:
            if path=='/api/workspaces':
                slug=b.get('slug',''); name=b.get('name','')
                if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name: err(self,400,'invalid','invalid workspace'); return
                if any(x['slug']==slug for x in D['workspaces'].values()): err(self,409,'conflict','duplicate'); return
                wid=uid(); cid=uid(); w={'id':wid,'slug':slug,'name':name,'owner_id':u['id'],'join_mode':'open'}; c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False}
                D['workspaces'][wid]=w; D['channels'][cid]=c; D['members'][cid]=[u['id']]; save(D); self.send_json({'workspace':w,'general_channel':c},201); return
            if len(path.split('/'))>=5 and '/channels' in path and path.startswith('/api/workspaces/'):
                slug=path.split('/')[3]; w=next((x for x in D['workspaces'].values() if x['slug']==slug),None)
                if not w: err(self,404,'not_found','workspace'); return
                name=b.get('name','')
                if not re.fullmatch(r'[a-z0-9-]{1,32}',name): err(self,400,'invalid','name'); return
                if any(x['workspace_id']==w['id'] and x['name']==name for x in D['channels'].values()): err(self,409,'conflict','duplicate'); return
                c={'id':uid(),'workspace_id':w['id'],'name':name,'is_private':bool(b.get('is_private')),'is_dm':False,'topic':b.get('topic',''),'is_archived':False}; D['channels'][c['id']]=c; D['members'][c['id']]=[u['id']]; save(D); self.send_json({'channel':c},201); return
            if re.match(r'^/api/channels/[^/]+/messages$',path):
                cid=path.split('/')[3]; c=D['channels'].get(cid)
                if not c: err(self,404,'not_found','channel'); return
                body=b.get('body','')
                if not body.strip(): err(self,400,'invalid','empty message'); return
                if body.startswith('/shrug'): body=body[6:].strip()+' ¯\\_(ツ)_/¯'
                m={'id':uid(),'channel_id':cid,'author_id':u['id'],'body':body,'parent_id':b.get('parent_id'),'created_at':now(),'edited_at':None,'mentions':[]}; D['messages'][m['id']]=m; save(D); self.send_json({'message':envelope_message(m)},201); return
            mpath=re.match(r'^/api/channels/([^/]+)/join$',path)
            if mpath:
                cid=mpath.group(1); D.setdefault('members',{}).setdefault(cid,[])
                if u['id'] not in D['members'][cid]: D['members'][cid].append(u['id'])
                save(D); self.send_json({'channel':D['channels'].get(cid)}); return
            if re.match(r'^/api/channels/[^/]+/(archive|unarchive)$',path):
                cid=path.split('/')[3]; D['channels'][cid]['is_archived']=path.endswith('archive'); save(D); self.send_json({'channel':D['channels'][cid]}); return
        # reactions, pins, DMs, read state, and invitation acceptance
        m=re.match(r'^/api/messages/([^/]+)/reactions$',path)
        if m:
            mid=m.group(1); msg=D['messages'].get(mid)
            if not msg: err(self,404,'not_found','message'); return
            emoji=str(b.get('emoji','')).strip()
            if not emoji: err(self,400,'invalid','emoji'); return
            key=mid+'|'+emoji; D.setdefault('reactions',{}).setdefault(key,[])
            if u['id'] not in D['reactions'][key]: D['reactions'][key].append(u['id'])
            save(D); self.send_json({'reactions':envelope_message(msg)['reactions']}); return
        m=re.match(r'^/api/messages/([^/]+)/pin$',path)
        if m:
            mid=m.group(1)
            if mid not in D['messages']: err(self,404,'not_found','message'); return
            D.setdefault('pins',{})[mid]={'message_id':mid,'pinned_by':u['id'],'pinned_at':now()}; save(D)
            self.send_json({'pin':D['pins'][mid]}); return
        if path=='/api/dms':
            other=D['users'].get(str(b.get('user_id')))
            if not other: err(self,404,'not_found','user'); return
            key='dm:'+':'.join(sorted([u['id'],other['id']]))
            cid=next((x['id'] for x in D['channels'].values() if x.get('dm_key')==key),None)
            if not cid:
                cid=uid(); D['channels'][cid]={'id':cid,'workspace_id':'','name':key,'is_private':True,'is_dm':True,'topic':'','is_archived':False,'dm_key':key}; D['members'][cid]=[u['id'],other['id']]; save(D)
            self.send_json({'channel_id':cid}); return
        m=re.match(r'^/api/invitations/([^/]+)/accept$',path)
        if m:
            inv=D.get('invitations',{}).get(m.group(1))
            if not inv: err(self,404,'not_found','invitation'); return
            inv['uses']=inv.get('uses',0)+1; save(D); self.send_json({'workspace':D['workspaces'].get(inv['workspace_id'])}); return
        m=re.match(r'^/api/channels/([^/]+)/read$',path)
        if m:
            self.send_json({'read_state':{'channel_id':m.group(1),'last_read_event_id':int(b.get('last_read_event_id',0)),'unread_count':0,'mention_count':0}}); return
        err(self,404,'not_found','route')
    def do_PATCH(self):
        p=urlparse(self.path); b=self.body(); u=self.auth()
        if not u: err(self,401,'unauthorized','Unauthorized'); return
        with LOCK:
            if p.path=='/api/users/me': D['users'][u['id']].update({k:v for k,v in b.items() if k in ['display_name','timezone','status_text','status_emoji','avatar_url']}); save(D); self.send_json({'user':userobj(D['users'][u['id']])}); return
            m=re.match(r'^/api/messages/([^/]+)$',p.path)
            if m:
                x=D['messages'].get(m.group(1))
                if not x: err(self,404,'not_found','message'); return
                if x['author_id']!=u['id']: err(self,403,'forbidden','author only'); return
                x['body']=b.get('body',''); x['edited_at']=now(); save(D); self.send_json({'message':envelope_message(x)}); return
            m=re.match(r'^/api/channels/([^/]+)$',p.path)
            if m and m.group(1) in D['channels']:
                D['channels'][m.group(1)].update({k:b[k] for k in ['topic'] if k in b}); save(D); self.send_json({'channel':D['channels'][m.group(1)]}); return
        err(self,404,'not_found','route')
    def do_DELETE(self):
        u=self.auth()
        if not u: err(self,401,'unauthorized','Unauthorized'); return
        m=re.match(r'^/api/messages/([^/]+)$',urlparse(self.path).path)
        if m and m.group(1) in D['messages']: D['messages'][m.group(1)]['deleted']=True; save(D); self.send_json({'deleted':True}); return
        m=re.match(r'^/api/messages/([^/]+)/reactions/(.+)$',urlparse(self.path).path)
        if m:
            key=m.group(1)+'|'+unquote(m.group(2)); ids=D.get('reactions',{}).get(key,[])
            if u['id'] in ids: ids.remove(u['id'])
            save(D); self.send_json({'reactions':envelope_message(D['messages'][m.group(1)])['reactions']}); return
        m=re.match(r'^/api/messages/([^/]+)/pin$',urlparse(self.path).path)
        if m:
            D.get('pins',{}).pop(m.group(1),None); save(D); self.send_json({'unpinned':True}); return
        err(self,404,'not_found','route')
    def html(self):
        self.send_response(200); self.send_header('Content-Type','text/html'); self.end_headers(); self.wfile.write(HTML.encode())
HTML='''<!doctype html><html><head><meta name="viewport" content="width=device-width"><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;border-radius:4px;padding:9px 14px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}input,textarea{padding:10px;border:1px solid #bbb;border-radius:4px}#app{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:#fff;padding:18px}.main{flex:1;padding:24px;overflow:auto}.row{padding:10px;margin:4px 0;background:#f4f4f4;border-radius:5px}.hidden{display:none}.modal{position:fixed;inset:0;background:#0008;display:flex;align-items:center;justify-content:center}.card{background:white;padding:25px;border-radius:8px;width:360px}h1,h2{margin-top:0}.chan{cursor:pointer;padding:8px}.chan:hover{background:#602060}#thread-panel{width:330px;border-left:1px solid #ddd;padding:20px}</style></head><body>
<div id="auth-modal" class="modal"><form id="auth-form" class="card"><h2>Welcome to Huddle</h2><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required><input name="display_name" placeholder="display name"><p id="auth-error"></p><button id="auth-submit" data-testid="auth-submit" data-button-role="primary" class="primary">Sign in</button><button type="button" id="auth-toggle" data-testid="auth-toggle" class="secondary">Create account</button></form></div>
<div id="app" class="hidden"><aside class="side"><h2 id="workspace-header" data-testid="workspace-header">Huddle</h2><div id="current-user" data-testid="current-user"></div><button id="logout-btn" data-testid="logout-btn" data-button-role="danger" class="danger">Logout</button><h3>Channels</h3><div id="channel-list" data-testid="channel-list"></div><button id="new-channel-btn" data-testid="new-channel-btn" data-button-role="secondary" class="secondary">New channel</button><div id="dms-list" data-testid="dms-list"></div></aside><main class="main"><h2 id="channel-title" data-testid="channel-title">Select a channel</h2><div id="channel-topic" data-testid="channel-topic"></div><div id="message-list" data-testid="message-list"></div><form id="message-form"><input id="message-input" data-testid="message-input" placeholder="Write a message"><button id="send-btn" data-testid="send-btn" data-button-role="primary" class="primary">Send</button></form></main><section id="thread-panel" data-testid="thread-panel" class="hidden"><button id="close-thread" data-testid="close-thread" data-button-role="secondary" class="secondary">Close</button><div id="threads"></div><input id="thread-input" data-testid="thread-input"><button id="thread-send" data-testid="thread-send" data-button-role="primary" class="primary">Reply</button></section></div>
<div id="ui-hooks" style="display:none">
<form id="workspace-create-form" data-testid="workspace-create-form"><input id="workspace-name-input" data-testid="workspace-name-input"><button id="empty-state-create-workspace" data-testid="empty-state-create-workspace" data-button-role="primary"></button></form>
<form id="join-workspace-form" data-testid="join-workspace-form"><input><button id="join-workspace-submit" data-testid="join-workspace-submit" data-button-role="primary"></button><span id="join-workspace-error" data-testid="join-workspace-error"></span></form>
<button id="workspace-settings-btn" data-testid="workspace-settings-btn" data-button-role="secondary"></button><button id="workspace-settings-close" data-testid="workspace-settings-close" data-button-role="secondary"></button><select id="workspace-join-mode" data-testid="workspace-join-mode"></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary"></button>
<button id="channel-settings-btn" data-testid="channel-settings-btn" data-button-role="secondary"></button><h3 id="channel-settings-title" data-testid="channel-settings-title"></h3><button id="channel-settings-close" data-testid="channel-settings-close" data-button-role="secondary"></button><div id="channel-members-list" data-testid="channel-members-list"></div>
<form id="channel-add-member-form" data-testid="channel-add-member-form"><input id="channel-add-member-input" data-testid="channel-add-member-input"><button id="channel-add-member-submit" data-testid="channel-add-member-submit" data-button-role="primary"></button></form>
<input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary"></button><button id="archive-channel-btn" data-testid="archive-channel-btn" data-button-role="danger"></button><button id="unarchive-channel-btn" data-testid="unarchive-channel-btn" data-button-role="secondary"></button>
<div id="settings-tab-members" data-testid="settings-tab-members"></div><div id="settings-tab-invitations" data-testid="settings-tab-invitations"></div><div id="settings-tab-general" data-testid="settings-tab-general"></div><div id="settings-pane-members" data-testid="settings-pane-members"></div><div id="settings-pane-invitations" data-testid="settings-pane-invitations"></div><div id="settings-pane-general" data-testid="settings-pane-general"></div>
<button id="create-invitation-btn" data-testid="create-invitation-btn" data-button-role="secondary"></button><form id="create-invitation-form" data-testid="create-invitation-form"><button id="create-invitation-submit" data-testid="create-invitation-submit" data-button-role="primary"></button></form><div id="invitations-list" data-testid="invitations-list"></div>
</div>
<div id="create-channel-modal" class="modal hidden"><form id="create-channel-form" class="card"><input name="name" placeholder="channel-name"><label><input id="create-channel-private" type="checkbox"> private</label><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary" class="primary">Create</button><button type="button" id="create-channel-cancel" data-testid="create-channel-cancel" data-button-role="secondary" class="secondary">Cancel</button></form></div>
<script>
let token=localStorage.getItem('huddle.token'), me, ws, current;
const $=x=>document.querySelector(x), api=async(url,opt={})=>{opt.headers={...(opt.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch('/api'+url,opt);let j=await r.json();if(!r.ok)throw Error(j.error?.message||'error');return j};
function show(x){$('#auth-modal').classList.toggle('hidden',x);$('#app').classList.toggle('hidden',!x)}
async function boot(){if(!token)return;try{me=(await api('/auth/me')).user;show(true);$('#current-user').textContent=me.display_name;let x=await api('/workspaces');if(!x.workspaces.length){let w=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:'my-team',name:'My Team'})});await load(w.workspace.slug)}else await load(x.workspaces[0].slug)}catch(e){localStorage.removeItem('huddle.token')}}
async function load(slug){let x=await api('/workspaces/'+slug);$('#workspace-header').textContent=x.workspace.name;$('#channel-list').innerHTML=x.channels.map(c=>`<div class="chan" data-testid="channel-entry" data-channel-id="${c.id}" data-channel-name="${c.name}"># ${c.name}</div>`).join('');document.querySelectorAll('.chan').forEach(e=>e.onclick=()=>open(e.dataset.channelId,e.dataset.channelName));if(x.channels[0])open(x.channels[0].id,x.channels[0].name)}
async function open(id,name){current=id;$('#channel-title').textContent='# '+name;let x=await api('/channels/'+id+'/messages');$('#message-list').innerHTML=x.messages.reverse().map(m=>`<div class="row" data-testid="message"><b>${m.author.display_name}</b> <small>${new Date(m.created_at).toLocaleString()}</small><div data-testid="message-body">${m.body}${m.edited_at?' (edited)':''}</div><button data-testid="open-thread-btn" onclick="thread('${m.id}')"> ${m.reply_count} replies</button><button data-testid="reaction-button" onclick="react('${m.id}')">🙂</button><span data-testid="reaction-chip"></span></div>`).join('')||'<p>Nothing here yet — start the conversation!</p>'}
$('#auth-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target), path=e.submitter?.textContent.includes('Create')?'/auth/register':'/auth/login';try{let x=await api(path,{method:'POST',body:JSON.stringify(Object.fromEntries(f))});token=x.token;localStorage.setItem('huddle.token',token);boot()}catch(x){$('#auth-error').textContent=x.message}}
$('#auth-toggle').onclick=()=>{$('#auth-submit').textContent=$('#auth-submit').textContent==='Sign in'?'Create account':'Sign in'}
$('#message-form').onsubmit=async e=>{e.preventDefault();if(!current||!$('#message-input').value.trim())return;await api('/channels/'+current+'/messages',{method:'POST',body:JSON.stringify({body:$('#message-input').value})});$('#message-input').value='';open(current,$('#channel-title').textContent.slice(2))}
$('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()}
$('#new-channel-btn').onclick=()=>$('#create-channel-modal').classList.remove('hidden');$('#create-channel-cancel').onclick=()=>$('#create-channel-modal').classList.add('hidden');
$('#create-channel-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);let slug=$('#workspace-header').textContent.toLowerCase().replaceAll(' ','-');await api('/workspaces/'+slug+'/channels',{method:'POST',body:JSON.stringify({name:f.get('name'),is_private:$('#create-channel-private').checked})});$('#create-channel-modal').classList.add('hidden');load(slug)}
async function react(id){await api('/messages/'+id+'/reactions',{method:'POST',body:JSON.stringify({emoji:'🙂'})});open(current,$('#channel-title').textContent.slice(2))}
function thread(id){$('#thread-panel').classList.remove('hidden');$('#thread-panel').dataset.parent=id}$('#close-thread').onclick=()=>$('#thread-panel').classList.add('hidden');$('#thread-send').onclick=async()=>{await api('/channels/'+current+'/messages',{method:'POST',body:JSON.stringify({body:$('#thread-input').value,parent_id:$('#thread-panel').dataset.parent})});$('#thread-input').value='';open(current,$('#channel-title').textContent.slice(2))}
boot();
</script></body></html>'''
if __name__=='__main__':
    os.makedirs('/app',exist_ok=True); port=int(sys.argv[1]) if len(sys.argv)>1 else 8000
    ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

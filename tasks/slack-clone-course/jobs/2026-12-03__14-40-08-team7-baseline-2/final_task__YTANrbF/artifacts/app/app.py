import asyncio, json, os, re, sqlite3, secrets, hashlib, uuid, threading
from datetime import datetime, timezone
from aiohttp import web, WSMsgType

DB='/app/huddle.db'
lock=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,check_same_thread=False); c.row_factory=sqlite3.Row
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,user_id INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,data BLOB,created_at TEXT);
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,expires_at TEXT);
    CREATE TABLE IF NOT EXISTS groups_(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS seq(channel_id INTEGER PRIMARY KEY,n INTEGER DEFAULT 0)''')
    return c
def userobj(r):
    return {k:r[k] for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def auth(req,c):
    t=req.headers.get('Authorization','').replace('Bearer ','')
    r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t,)).fetchone()
    return r
def out(x,status=200): return web.json_response(x,status=status)
def body(req): return req.json()
def chanobj(r): return {k:(bool(r[k]) if k in ('is_private','is_dm','is_archived') else r[k]) for k in ['id','workspace_id','name','is_private','is_dm','topic','is_archived']}
def msgobj(c,r):
    a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    rs=c.execute('SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall()
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':[{'emoji':x['emoji'],'count':x['count'],'user_ids':[int(i) for i in x['ids'].split(',')]} for x in rs],'mentions':[]}
async def api(req):
    p=req.path; c=db()
    if p=='/api/health': return out({'status':'ok','node_id':int(os.getenv('NODE_ID','0'))})
    if p=='/api/auth/register' and req.method=='POST':
        try: d=await body(req); u=d['username']; pw=d['password']
        except: return out({'error':'invalid'},400)
        if not re.fullmatch(r'[A-Za-z0-9_]+',u) or len(pw)<8:return out({'error':'invalid credentials'},400)
        try:
            cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(u,hashlib.sha256(pw.encode()).hexdigest(),d.get('display_name') or u)); uid=cur.lastrowid
            t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,uid)); c.commit()
            return out({'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()),'token':t},201)
        except sqlite3.IntegrityError:return out({'error':'duplicate'},409)
    if p=='/api/auth/login' and req.method=='POST':
        d=await body(req); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),hashlib.sha256(d.get('password','').encode()).hexdigest())).fetchone()
        if not r:return out({'error':'unauthorized'},401)
        t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();return out({'user':userobj(r),'token':t})
    u=auth(req,c)
    if not u:return out({'error':'unauthorized'},401)
    if p=='/api/auth/me':return out({'user':userobj(u)})
    if p=='/api/users/me' and req.method=='PATCH':
        d=await body(req); allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; sets=[x+'=?' for x in allowed if x in d]
        if sets:c.execute('UPDATE users SET '+','.join(sets)+' WHERE id=?',[d[x] for x in allowed if x in d]+[u['id']]);c.commit()
        return out({'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
    m=re.fullmatch(r'/api/users/(\d+)',p)
    if m:
        r=c.execute('SELECT * FROM users WHERE id=?',(m.group(1),)).fetchone()
        return out({'user':userobj(r)}) if r else out({'error':'not found'},404)
    if p=='/api/workspaces' and req.method=='POST':
        d=await body(req)
        if not re.fullmatch(r'[a-z0-9-]{2,32}',d.get('slug','')):return out({'error':'invalid slug'},400)
        try:
            cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(d['slug'],d['name'],u['id'])); wid=cur.lastrowid
            c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); ch=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')).lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(ch,u['id']));c.commit()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone();return out({'workspace':dict(w),'general_channel':chanobj(c.execute('SELECT * FROM channels WHERE id=?',(ch,)).fetchone())},201)
        except sqlite3.IntegrityError:return out({'error':'duplicate'},409)
    if p=='/api/workspaces':
        rows=c.execute('SELECT DISTINCT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=? OR w.owner_id=?',(u['id'],u['id'])).fetchall();return out({'workspaces':[dict(x) for x in rows]})
    wm=re.fullmatch(r'/api/workspaces/([^/]+)',p)
    if wm and req.method=='GET':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(wm.group(1),)).fetchone()
        if not w:return out({'error':'not found'},404)
        cs=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],req.query.get('include_archived') in ('1','true'))).fetchall()
        return out({'workspace':dict(w),'channels':[chanobj(x) for x in cs],'read_state':[]})
    wc=re.fullmatch(r'/api/workspaces/([^/]+)/channels',p)
    if wc and req.method=='POST':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(wc.group(1),)).fetchone();d=await body(req)
        if not w:return out({'error':'not found'},404)
        if not re.fullmatch(r'[a-z0-9-]{1,32}',d.get('name','')):return out({'error':'invalid name'},400)
        role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if d.get('is_private') and (not role or role['role'] not in ('owner','admin')):return out({'error':'forbidden'},403)
        try:
            cid=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d['name'],int(bool(d.get('is_private'))),d.get('topic',''))).lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return out({'channel':chanobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())},201)
        except sqlite3.IntegrityError:return out({'error':'duplicate'},409)
    cm=re.fullmatch(r'/api/channels/(\d+)(?:/(.*))?',p)
    if cm:
        cid=int(cm.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
        if not ch:return out({'error':'not found'},404)
        sub=cm.group(2) or ''
        if sub=='join' and req.method=='POST':
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone();mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
            if not mem and w['join_mode']=='invite_only':return out({'error':'forbidden'},403)
            if not mem:c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(w['id'],u['id'],'member'))
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return out({'channel':chanobj(ch)})
        if sub=='leave' and req.method=='POST':c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id']));c.commit();return out({'channel':chanobj(ch)})
        if sub=='members':return out({'members':[userobj(x) for x in c.execute('SELECT u.* FROM users u JOIN channel_members m ON m.user_id=u.id WHERE m.channel_id=?',(cid,)).fetchall()]})
        if sub=='messages' and req.method=='GET':
            rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL ORDER BY id DESC LIMIT 200',(cid,)).fetchall();return out({'messages':[msgobj(c,x) for x in rows],'next_cursor':None})
        if sub=='messages' and req.method=='POST':
            d=await body(req)
            if not d.get('body'):return out({'error':'empty'},400)
            if ch['is_archived']:return out({'error':'archived'},423)
            eid=(c.execute('SELECT n FROM seq WHERE channel_id=?',(cid,)).fetchone() or {'n':0})['n']+1;c.execute('INSERT OR REPLACE INTO seq VALUES(?,?)',(cid,eid))
            mid=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(cid,u['id'],d['body'],d.get('parent_id'),now(),eid)).lastrowid;c.commit();return out({'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())},201)
        if sub=='read':return out({'read_state':{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0}})
    mm=re.fullmatch(r'/api/messages/(\d+)(?:/(.*))?',p)
    if mm:
        mid=int(mm.group(1)); r=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
        if not r:return out({'error':'not found'},404)
        sub=mm.group(2) or ''
        if sub=='replies':return out({'replies':[msgobj(c,x) for x in c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id',(mid,)).fetchall()],'next_cursor':None})
        if sub=='reactions' and req.method=='POST':
            d=await body(req);c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,u['id'],d.get('emoji','')));c.commit();return out({'reactions':msgobj(c,r)['reactions']})
        if req.method=='PATCH':
            d=await body(req);c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=? AND author_id=?',(d.get('body'),now(),mid,u['id']));c.commit();return out({'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
        if req.method=='DELETE':c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,));c.commit();return out({'deleted':True})
    if p=='/api/search':
        q=req.query.get('q','');rows=c.execute('SELECT * FROM messages WHERE body LIKE ? AND deleted=0 ORDER BY id DESC LIMIT 200',('%'+q+'%',)).fetchall();return out({'results':[msgobj(c,x) for x in rows],'next_cursor':None})
    if p.startswith('/api/workspaces/') and p.endswith('/members') and req.method=='GET':
        slug=p.split('/')[3]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
        if not w:return out({'error':'not found'},404)
        rows=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall()
        return out({'members':[dict(x) for x in rows]})
    if p.startswith('/api/channels/') and req.method=='PATCH':
        cid=int(p.split('/')[3]); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
        if not ch:return out({'error':'not found'},404)
        d=await body(req)
        if 'topic' in d and len(d['topic'])>250:return out({'error':'topic too long'},400)
        if 'topic' in d:c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],cid));c.commit()
        return out({'channel':chanobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
    if p=='/api/dms' and req.method=='POST':
        d=await body(req); other=int(d.get('user_id',0)); target=sorted([u['id'],other])
        key='dm-'+ '-'.join(map(str,target)); w=c.execute('SELECT id FROM workspaces WHERE slug=?',(key,)).fetchone()
        if not w:
            wid=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(key,'Direct Message',u['id'])).lastrowid
            c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(wid,other,'member'))
            cid=c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(wid,'direct')).lastrowid
            c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,other));c.commit()
        else: cid=c.execute('SELECT id FROM channels WHERE workspace_id=?',(w['id'],)).fetchone()['id']
        return out({'channel_id':cid})
    pm=re.fullmatch(r'/api/channels/(\d+)/pins',p)
    if pm and req.method=='GET':
        cid=int(pm.group(1)); rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall()
        return out({'pins':[{'message':msgobj(c,x),'pinned_by':x['user_id'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
    pinm=re.fullmatch(r'/api/messages/(\d+)/pin',p)
    if pinm and req.method=='POST':
        mid=int(pinm.group(1)); c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(mid,u['id'],now()));c.commit()
        x=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone();return out({'pin':{'message_id':mid,'pinned_by':x['user_id'],'pinned_at':x['pinned_at']}})
    if pinm and req.method=='DELETE':
        c.execute('DELETE FROM pins WHERE message_id=?',(int(pinm.group(1)),));c.commit();return out({'unpinned':True})
    rm=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',p)
    if rm and req.method=='DELETE':
        c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(int(rm.group(1)),u['id'],rm.group(2)));c.commit()
        r=c.execute('SELECT * FROM messages WHERE id=?',(int(rm.group(1)),)).fetchone();return out({'reactions':msgobj(c,r)['reactions']})
    if p=='/api/files' and req.method=='POST':
        reader=await req.multipart(); part=await reader.next()
        if not part:return out({'error':'missing file'},400)
        data=await part.read(decode=False)
        if len(data)>10*1024*1024:return out({'error':'too large'},413)
        fn=part.filename or 'upload'; ct=part.headers.get('Content-Type','application/octet-stream')
        fid=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,data,created_at) VALUES(?,?,?,?,?,?)',(u['id'],fn,ct,len(data),data,now())).lastrowid;c.commit()
        return out({'file':{'id':fid,'uploader_id':u['id'],'filename':fn,'content_type':ct,'size':len(data),'created_at':c.execute('SELECT created_at FROM files WHERE id=?',(fid,)).fetchone()[0]}},201)
    fm=re.fullmatch(r'/api/files/(\d+)(/download)?',p)
    if fm:
        f=c.execute('SELECT * FROM files WHERE id=?',(int(fm.group(1)),)).fetchone()
        if not f:return out({'error':'not found'},404)
        if fm.group(2):return web.Response(body=f['data'],content_type=f['content_type'],headers={'Content-Disposition':f'attachment; filename="{f["filename"]}"'})
        return out({'file':{k:f[k] for k in ['id','uploader_id','filename','content_type','size','created_at']}})
    return out({'error':'not found'},404)
async def ws_handler(req):
    ws=web.WebSocketResponse();await ws.prepare(req); c=db()
    async for m in ws:
        if m.type==WSMsgType.TEXT:
            d=json.loads(m.data)
            if d.get('type') in ('subscribe','resume'):
                cid=d.get('channel_id'); head=(c.execute('SELECT n FROM seq WHERE channel_id=?',(cid,)).fetchone() or {'n':0})['n']
                await ws.send_json({'type':'resumed' if d['type']=='resume' else 'subscribed','channel_id':cid,'head_event_id':head})
    return ws
async def irc_client(reader,writer):
    nick=None; user=None; token=None; registered=False; joined={}
    async def send(x):
        writer.write((x+'\r\n').encode()); await writer.drain()
    try:
        while True:
            line=await reader.readline()
            if not line: break
            line=line.decode(errors='ignore').strip('\r\n')
            if not line: continue
            parts=line.split(' ',2); cmd=parts[0].upper(); arg=parts[1] if len(parts)>1 else ''; rest=parts[2] if len(parts)>2 else ''
            if cmd=='PASS': token=arg
            elif cmd=='NICK':
                n=arg
                if nick and n!=nick: await send(f':huddle 433 * {n} :Nickname is already in use')
                else: nick=n
            elif cmd=='USER': user=arg
            elif cmd=='PING': await send('PONG :'+(rest.lstrip(':') or arg))
            elif cmd=='QUIT': break
            if nick and user and token and not registered:
                c=db(); r=auth(type('R',(),{'headers':{'Authorization':'Bearer '+token}})(),c)
                if not r: await send(':huddle 464 * :Password incorrect'); token=None; continue
                registered=True
                for n,t in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1 1'),('005','CHANTYPES=# :are supported by this server')]: await send(f':huddle {n} {nick} :{t}')
                await send(f':huddle 422 {nick} :MOTD File is missing')
            if not registered: continue
            if cmd=='JOIN':
                name=arg.lstrip(':'); c=db(); slugch=name[1:] if name.startswith('#') else name
                if '/' not in slugch: await send(f':huddle 403 {nick} {name} :No such channel'); continue
                slug,chname=slugch.split('/',1); ch=c.execute('SELECT ch.* FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=?',(slug,chname)).fetchone()
                if not ch: await send(f':huddle 403 {nick} {name} :No such channel'); continue
                joined[ch['id']]=name; await send(f':{nick}!{r["username"]}@localhost JOIN :{name}')
                names=[x['username'] for x in c.execute('SELECT u.username FROM users u JOIN channel_members m ON m.user_id=u.id WHERE m.channel_id=?',(ch['id'],)).fetchall()]
                await send(f':huddle 353 {nick} = {name} :{" ".join(names)}'); await send(f':huddle 366 {nick} {name} :End of /NAMES list')
            elif cmd=='PRIVMSG':
                name=arg; text=rest.lstrip(':'); cid=next((k for k,v in joined.items() if v==name),None)
                if cid and text:
                    c=db(); r=auth(type('R',(),{'headers':{'Authorization':'Bearer '+token}})(),c); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                    eid=(c.execute('SELECT n FROM seq WHERE channel_id=?',(cid,)).fetchone() or {'n':0})['n']+1;c.execute('INSERT OR REPLACE INTO seq VALUES(?,?)',(cid,eid));c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,event_id) VALUES(?,?,?,?,?)',(cid,r['id'],text,now(),eid));c.commit()
    finally:
        writer.close(); await writer.wait_closed()
async def irc_server():
    return await asyncio.start_server(irc_client,'0.0.0.0',6667)
async def main():
    port=int(os.getenv('PORT','8000')); app=web.Application();app.router.add_route('*','/api/ws',ws_handler);app.router.add_route('*','/api/{tail:.*}',api)
    app.router.add_get('/',lambda r:web.Response(text=HTML,content_type='text/html'))
    app.router.add_static('/static','/app/static') if os.path.isdir('/app/static') else None
    runner=web.AppRunner(app); await runner.setup(); site=web.TCPSite(runner,'127.0.0.1',port); await site.start()
    if port==8000: server=await irc_server()
    else: server=None
    try: await asyncio.Event().wait()
    finally:
        if server: server.close(); await server.wait_closed()
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222;background:#f8f8f8}button{border:0;border-radius:4px;padding:10px 16px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.layout{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:white;padding:20px}.main{flex:1;padding:28px;max-width:900px}.card{background:white;padding:24px;border-radius:8px;box-shadow:0 1px 4px #ccc;margin-bottom:16px}input,textarea{padding:11px;border:1px solid #bbb;border-radius:4px;margin:5px;width:100%}.channel{padding:9px;cursor:pointer}.channel:hover{background:#5b245d}.msg{padding:14px;border-bottom:1px solid #eee}.muted{color:#777}.error{color:#d22;margin:8px}#app{display:none}</style></head><body><div id=auth-modal class=card style="max-width:420px;margin:80px auto"><h1>Huddle</h1><form data-testid=auth-form id=auth><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder="display name"><button data-testid=auth-submit data-button-role=primary class=primary>Sign up</button><button type=button data-testid=auth-toggle class=secondary>Switch to login</button><div id=err class=error></div></form></div><div id=app class=layout><aside class=side><h2 data-testid=workspace-header>Huddle</h2><div data-testid=current-user></div><button data-testid=logout-btn data-button-role=danger class=danger>Logout</button><h3>Channels</h3><div data-testid=channel-list id=channels></div><button data-testid=new-channel-btn data-button-role=secondary class=secondary>New channel</button></aside><main class=main><h2 data-testid=channel-title># general</h2><div data-testid=channel-topic class=muted></div><div data-testid=message-list id=messages></div><form id=send><input data-testid=message-input id=mi placeholder="Message"><button data-testid=send-btn data-button-role=primary class=primary>Send</button></form></main></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),login=true,current=null;const $=x=>document.querySelector(x);
async function api(p,o={}){o.headers={...(o.headers||{}),Authorization:'Bearer '+token,'Content-Type':'application/json'};let r=await fetch(A+p,o);return [r.status,await r.json()]}
function show(){if(token){$('#auth-modal').style.display='none';$('#app').style.display='flex';load()}else{$('#auth-modal').style.display='block';$('#app').style.display='none'}}
$('#auth').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let [s,x]=await api('/auth/'+(login?'login':'register'),{method:'POST',body:JSON.stringify(d)});if(s<300){token=x.token;localStorage.setItem('huddle.token',token);show()}else $('#err').textContent=x.error||'Invalid input'};
$('[data-testid=auth-toggle]').onclick=()=>{login=!login;$('[data-testid=auth-submit]').textContent=login?'Login':'Sign up'};
$('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');token=null;show()};
async function load(){let [s,u]=await api('/auth/me');$('[data-testid=current-user]').textContent=u.user.display_name;let [z,w]=await api('/workspaces');if(!w.workspaces.length){let x=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:'team',name:'My Team'})});current=x[1].general_channel}else{let q=await api('/workspaces/'+w.workspaces[0].slug);current=q[1].channels[0]}renderChannels(w);renderMessages()}
function renderChannels(w){$('#channels').innerHTML='';(w.workspaces||[]).forEach(async x=>{let q=await api('/workspaces/'+x.slug);q[1].channels.forEach(c=>{let d=document.createElement('div');d.className='channel';d.dataset.channelId=c.id;d.dataset.channelName=c.name;d.textContent='# '+c.name;d.onclick=()=>{current=c;renderMessages()};$('#channels').append(d)})})}
async function renderMessages(){if(!current)return;$('[data-testid=channel-title]').textContent='# '+current.name;let [s,x]=await api('/channels/'+current.id+'/messages');$('#messages').innerHTML=x.messages.length?x.messages.map(m=>`<div data-testid=message class=msg><b>${m.author.display_name}</b> <span class=muted>${new Date(m.created_at).toLocaleString()}</span><div data-testid=message-body>${m.body}</div></div>`).join(''):'<div class=card>Nothing here yet. Start the conversation!</div>'}
$('#send').onsubmit=async e=>{e.preventDefault();let v=$('#mi').value.trim();if(!v)return;await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:v})});$('#mi').value='';renderMessages()};show();
</script></body></html>'''
if __name__=='__main__':asyncio.run(main())

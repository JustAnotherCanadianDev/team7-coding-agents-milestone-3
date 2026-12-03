import socket, threading, sqlite3, time, json, os
DB='/app/data/huddle.db'; SERVER='huddle'
nick_lock=threading.Lock(); clients=set(); active_nicks={}; clients_lock=threading.Lock(); origins={}

def db():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
def send(c,line):
    try: c.sendall((line.replace('\n',' ')+'\r\n').encode())
    except OSError: pass
def irc_name(ch,c):
    w=c.execute('SELECT slug FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
    return '#'+w['slug']+'/'+ch['name'] if w else ''
def find_channel(name):
    if not name.startswith('#') or '/' not in name[1:]: return None
    slug,cn=name[1:].split('/',1); c=db()
    r=c.execute('SELECT ch.* FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=?',(slug,cn)).fetchone(); c.close(); return r
def append_event(cid,kind,payload):
    c=db(); c.execute('BEGIN IMMEDIATE')
    eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']
    c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(cid,eid,kind,json.dumps(payload),time.time())); c.commit(); c.close(); return eid
def event_loop():
    last={}
    try:
        c=db()
        for r in c.execute('SELECT channel_id,COALESCE(MAX(event_id),0) n FROM events GROUP BY channel_id'): last[r['channel_id']]=r['n']
        c.close()
    except Exception: pass
    while True:
        try:
            c=db(); rows=c.execute("SELECT e.* FROM events e WHERE e.kind IN ('message.created','message.reply') ORDER BY e.channel_id,e.event_id").fetchall(); c.close()
            with clients_lock: cs=list(clients)
            for e in rows:
                if e['event_id']<=last.get(e['channel_id'],0): continue
                last[e['channel_id']]=e['event_id']; p=json.loads(e['payload']); m=p.get('message',{})
                for cl in cs:
                    if e['channel_id'] not in cl.joined: continue
                    if origins.get((e['channel_id'],e['event_id'])) is cl: continue
                    author=m.get('author',{}).get('username','irc')
                    name=cl.joined[e['channel_id']]
                    send(cl.c,f':{author}!{author}@host PRIVMSG {name} :{m.get("body","")}')
                origins.pop((e['channel_id'],e['event_id']),None)
        except Exception: pass
        time.sleep(.05)

class Client:
    def __init__(self,conn,addr):
        self.c=conn; self.addr=addr; self.token=None; self.nick=None; self.account=None
        self.registered=False; self.pass_bad=False; self.joined={}
    def numeric(self,n,text): send(self.c,f':{SERVER} {n:03d} {self.nick or "*"} {text}')
    def try_register(self):
        if self.registered or not self.nick or not getattr(self,'user_sent',False): return
        if not self.token:
            if not self.pass_bad: self.numeric(464,':Password required'); self.pass_bad=True
            return
        c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(self.token,)).fetchone(); c.close()
        if not r:
            if not self.pass_bad:self.numeric(464,':Password incorrect'); self.pass_bad=True
            return
        self.account=r; self.registered=True
        for n,t in [(1,':Welcome to Huddle IRC'),(2,':Your host is huddle'),(3,':This server was created today'),(4,'huddle 1.0 oiwsz biklmnop'),(5,'CHANTYPES=# PREFIX=(ov)@+ NETWORK=Huddle'),(422,':MOTD File is missing')]: self.numeric(n,t)
    def prefix(self): return f':{self.nick}!{self.account["username"]}@host'
    def handle(self,line):
        if not line:return True
        a=line.split(' ',1); cmd=a[0].upper(); rest=a[1] if len(a)>1 else ''
        if ' :' in rest:
            x,y=rest.split(' :',1); ps=x.split()+[y]
        elif rest.startswith(':'): ps=[rest[1:]]
        else: ps=rest.split()
        if cmd=='PASS':
            self.token=ps[0] if ps else ''; c=db(); ok=c.execute('SELECT 1 FROM tokens WHERE token=?',(self.token,)).fetchone(); c.close()
            if not ok:self.numeric(464,':Password incorrect'); self.pass_bad=True
            return True
        if cmd=='NICK':
            n=ps[0] if ps else ''
            with nick_lock:
                if n in active_nicks and active_nicks[n] is not self:self.numeric(433,f'{n} :Nickname is already in use'); return True
                if self.nick:active_nicks.pop(self.nick,None)
                self.nick=n; active_nicks[n]=self
            self.try_register(); return True
        if cmd=='USER':
            self.user_sent=True; self.try_register(); return True
        if cmd=='PING':send(self.c,f':{SERVER} PONG {SERVER} :{ps[-1] if ps else ""}'); return True
        if cmd=='QUIT':return False
        if not self.registered:
            if cmd not in ('PONG','NAMES','WHO','LIST','TOPIC','MODE'):self.numeric(464,':Password required')
            return True
        if cmd in ('PONG','MODE'): return True
        if cmd=='JOIN':
            name=ps[0] if ps else ''; ch=find_channel(name)
            if not ch:self.numeric(403,f'{name} :No such channel'); return True
            c=db(); mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],self.account['id'])).fetchone()
            if not mem:self.numeric(403,f'{name} :No such channel'); c.close(); return True
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],self.account['id'])); c.commit()
            nicks=[self.nick]
            for r in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)): nicks.append(r['username'])
            c.close(); self.joined[ch['id']]=name; send(self.c,f'{self.prefix()} JOIN {name}'); self.numeric(353,f'= {name} :{" ".join(dict.fromkeys(nicks))}'); self.numeric(366,f'{name} :End of NAMES list'); return True
        if cmd=='NAMES':
            name=ps[0] if ps else ''; ch=find_channel(name)
            if ch:
                c=db(); ns=[self.nick]+[r['username'] for r in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],))]; c.close(); self.numeric(353,f'= {name} :{" ".join(dict.fromkeys(ns))}'); self.numeric(366,f'{name} :End of NAMES list')
            return True
        if cmd=='PRIVMSG':
            name=ps[0] if ps else ''; body=ps[1] if len(ps)>1 else ''; ch=find_channel(name)
            if not ch:self.numeric(403,f'{name} :No such channel'); return True
            if ch['id'] not in self.joined:self.numeric(442,f'{name} :You are not on that channel'); return True
            c=db(); now=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,mentions) VALUES(?,?,?,?,?,?)',(ch['id'],self.account['id'],body,None,now,'[]')); mid=cur.lastrowid; c.commit(); row=c.execute('SELECT * FROM users WHERE id=?',(self.account['id'],)).fetchone(); c.close()
            msg={'id':mid,'channel_id':ch['id'],'author_id':self.account['id'],'author':dict(row),'body':body,'parent_id':None,'reply_count':0,'created_at':now,'edited_at':None,'files':[],'reactions':[],'mentions':[]}
            eid=append_event(ch['id'],'message.created',{'message':msg})
            origins[(ch['id'],eid)]=self
            return True
        if cmd in ('WHO','LIST','TOPIC'): 
            if cmd=='WHO':self.numeric(315,(ps[0] if ps else '*')+' :End of WHO list')
            elif cmd=='LIST':self.numeric(323,':End of LIST')
            else:self.numeric(331,(ps[0] if ps else '*')+' :No topic is set')
            return True
        self.numeric(421,f'{cmd} :Unknown command'); return True
    def run(self):
        with clients_lock:clients.add(self)
        self.c.settimeout(1); buf=b''
        try:
            while True:
                try:x=self.c.recv(4096)
                except socket.timeout:continue
                if not x:break
                buf+=x
                while b'\n' in buf:
                    raw,buf=buf.split(b'\n',1)
                    if not self.handle(raw.rstrip(b'\r').decode(errors='replace')):return
        finally:
            with clients_lock:clients.discard(self)
            with nick_lock:
                if self.nick and active_nicks.get(self.nick) is self:active_nicks.pop(self.nick,None)
            try:self.c.close()
            except OSError:pass
def main():
    threading.Thread(target=event_loop,daemon=True).start()
    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',6667)); s.listen(100)
    while True:
        c,a=s.accept(); threading.Thread(target=Client(c,a).run,daemon=True).start()
if __name__=='__main__':main()

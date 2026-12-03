import socket, threading, sqlite3, os, time
DB='/app/data/huddle.sqlite3'
NICKS=set(); CLIENTS=[]; LOCK=threading.Lock(); LAST_EVENTS={}
def db():
    c=sqlite3.connect(DB,timeout=5); c.row_factory=sqlite3.Row; return c
def send(c,line):
    try: c.sendall((line+'\r\n').encode())
    except OSError: pass
def channel_for(name):
    if not name.startswith('#') or '/' not in name[1:]: return None
    slug,cn=name[1:].split('/',1); c=db()
    r=c.execute('SELECT ch.*,w.slug,w.owner_id FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=?',(slug,cn)).fetchone(); c.close(); return r
def channel_name(cid):
    c=db(); r=c.execute('SELECT w.slug,ch.name FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE ch.id=?',(cid,)).fetchone(); c.close()
    return '#'+r['slug']+'/'+r['name'] if r else ''
def token_user(tok):
    c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone(); c.close(); return r
def broadcaster():
    while True:
        try:
            c=db()
            rows=c.execute("SELECT e.channel_id,e.event_id,e.kind,e.payload,m.body,u.username,m.author_id FROM channel_events e JOIN messages m ON m.id=json_extract(e.payload,'$.message.id') JOIN users u ON u.id=m.author_id WHERE e.kind IN ('message.created','message.reply') ORDER BY e.channel_id,e.event_id").fetchall()
            c.close()
            for r in rows:
                cid=r['channel_id']; eid=r['event_id']
                if eid <= LAST_EVENTS.get(cid,0): continue
                LAST_EVENTS[cid]=eid
                name=channel_name(cid)
                with LOCK: clients=list(CLIENTS)
                for cl in clients:
                    if cid in cl['channels'] and cl.get('user') != r['author_id']:
                        send(cl['sock'],f":{r['username']}!{r['username']}@host PRIVMSG {name} :{r['body']}")
        except Exception:
            pass
        time.sleep(.1)

def client(c):
    nick=None; user=None; registered=False; user_sent=False; buf=b''; joined=set(); state={'sock':c,'channels':joined,'user':None}
    with LOCK: CLIENTS.append(state)
    try:
        c.settimeout(1)
        while True:
            try:
                z=c.recv(4096)
                if not z: break
                buf+=z
            except socket.timeout: continue
            while b'\n' in buf:
                raw,buf=buf.split(b'\n',1); line=raw.rstrip(b'\r').decode(errors='replace')
                if not line: continue
                bits=line.split(' ',1); cmd=bits[0].upper(); rest=bits[1] if len(bits)>1 else ''
                if cmd=='PASS':
                    user=token_user(rest[1:] if rest.startswith(':') else rest)
                    state['user']=user['id'] if user else None
                    if not user: send(c,':huddle 464 * :Password incorrect')
                elif cmd=='NICK':
                    n=rest.split()[0] if rest else ''
                    with LOCK: taken=n in NICKS and n!=nick
                    if taken: send(c,f':huddle 433 {nick or "*"} {n} :Nickname is already in use'); continue
                    with LOCK:
                        if nick: NICKS.discard(nick)
                        nick=n; NICKS.add(nick)
                    if user and user_sent and not registered:
                        registered=True
                        for num,text in (('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0 oi'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')): send(c,f':huddle {num} {nick} :{text}')
                elif cmd=='USER':
                    user_sent=True
                    if not user: send(c,':huddle 464 * :Password required'); continue
                    if nick and not registered:
                        registered=True
                        for num,text in (('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0 oi'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')): send(c,f':huddle {num} {nick} :{text}')
                elif cmd=='JOIN':
                    name=rest.split()[0] if rest else ''; ch=channel_for(name)
                    if not ch: send(c,f':huddle 403 {nick or "*"} {name} :No such channel'); continue
                    if not user: send(c,f':huddle 403 {nick or "*"} {name} :No such channel'); continue
                    dc=db(); dc.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],user['id'],'member')); dc.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],user['id'])); dc.commit()
                    ns=[x['username'] for x in dc.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()]; dc.close(); joined.add(ch['id']); state['user']=user['id']
                    send(c,f':{nick}!{user["username"]}@host JOIN {name}'); send(c,f':huddle 353 {nick} = {name} :{" ".join(ns)}'); send(c,f':huddle 366 {nick} {name} :End of NAMES list')
                elif cmd=='PRIVMSG':
                    target,sep,text=rest.partition(' :'); text=text if sep else target
                    ch=channel_for(target)
                    if not ch or ch['id'] not in joined: send(c,f':huddle 403 {nick or "*"} {target} :No such channel'); continue
                    dc=db(); ts=__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'); cur=dc.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],user['id'],text,None,ts)); dc.commit(); dc.close()
                    # event creation uses the same dense per-channel sequence as HTTP
                    dc=db(); eid=dc.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?',(ch['id'],)).fetchone()['n']; msg={'id':cur.lastrowid,'channel_id':ch['id'],'author_id':user['id'],'body':text,'parent_id':None,'created_at':ts,'edited_at':None}; dc.execute('INSERT INTO channel_events VALUES(?,?,?,?,?)',(ch['id'],eid,'message.created',__import__('json').dumps({'message':msg}),ts)); dc.commit(); dc.close()
                elif cmd=='PING':
                    v=rest[1:] if rest.startswith(':') else rest; send(c,f':huddle PONG huddle :{v}')
                elif cmd=='QUIT': return
                elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE','PONG'):
                    if cmd=='NAMES': send(c,f':huddle 366 {nick or "*"} * :End of NAMES list')
                else: send(c,f':huddle 421 {nick or "*"} {cmd} :Unknown command')
    finally:
        with LOCK:
            if nick: NICKS.discard(nick)
            if state in CLIENTS: CLIENTS.remove(state)
        c.close()
def main():
    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',6667)); s.listen(100)
    threading.Thread(target=broadcaster,daemon=True).start()
    while True:
        c,a=s.accept(); threading.Thread(target=client,args=(c,),daemon=True).start()
if __name__=='__main__': main()

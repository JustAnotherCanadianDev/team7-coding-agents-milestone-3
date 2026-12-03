#!/usr/bin/env python3
import socket, threading, sqlite3, json, time

DB='/app/huddle.db'; HOST='0.0.0.0'; PORT=6667
lock=threading.RLock(); clients={}; nicks=set(); event_cursor=0

def db():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
def send(c,line):
    try: c.sendall((line.replace('\n',' ')+'\r\n').encode())
    except OSError: pass
def num(c,n,k,text): send(c,':huddle %03d %s %s'%(k,n or '*',text))
def token_user(t):
    c=db()
    try:return c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t,)).fetchone()
    finally:c.close()
def channel(name):
    if not name.startswith('#') or '/' not in name[1:]: return None
    slug,cn=name[1:].split('/',1); c=db()
    try:return c.execute('SELECT ch.*,w.slug,w.owner_id FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=? AND ch.is_dm=0',(slug,cn)).fetchone()
    finally:c.close()
def cname(ch): return '#%s/%s'%(ch['slug'],ch['name'])
def prefix(st):
    return '%s!%s@localhost'%(st['nick'],st['user']['username'])
def broadcast(channel_id,line,skip=None):
    with lock:
        for st in list(clients.get(int(channel_id),[])):
            if st is not skip: send(st['conn'],line)
def poll():
    global event_cursor
    while True:
        try:
            c=db(); rows=c.execute("SELECT e.rowid AS rid,e.*,ch.name,w.slug FROM events e JOIN channels ch ON ch.id=e.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE e.rowid>? ORDER BY e.rowid",(event_cursor,)).fetchall()
            for e in rows:
                event_cursor=e['rid']
                if e['kind'] not in ('message.created','message.reply'): continue
                p=json.loads(e['payload']); m=p.get('message',p)
                author_id=m.get('author_id'); u=c.execute('SELECT username FROM users WHERE id=?',(author_id,)).fetchone()
                if not u: continue
                line=':%s!%s@localhost PRIVMSG #%s/%s :%s'%(u['username'],u['username'],e['slug'],e['name'],str(m.get('body','')).replace('\n',' '))
                broadcast(e['channel_id'],line)
            c.close()
        except Exception: pass
        time.sleep(.05)
def register(st):
    if st['registered']: return
    if not st['user'] or not st['nick']: return
    st['registered']=True; n=st['nick']; c=st['conn']
    for k,t in [(1,':Welcome to the Huddle Internet Relay Chat Network '+n),(2,':Your host is huddle'),(3,':This server was created locally'),(4,':huddle 1.0 oiwsz biklmnopst'),(5,':CHANTYPES=# PREFIX=(ov)@+ NETWORK=huddle'),(422,':MOTD File is missing')]: num(c,n,k,t)
def post_irc(st,ch,body):
    c=db()
    try:
        c.execute('BEGIN IMMEDIATE')
        if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],st['user']['id'])).fetchone(): return
        cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,datetime("now"))',(ch['id'],st['user']['id'],body,None))
        mid=cur.lastrowid
        row=c.execute('SELECT seq FROM channel_seq WHERE channel_id=?',(ch['id'],)).fetchone(); eid=(row['seq'] if row else 0)+1
        if row:c.execute('UPDATE channel_seq SET seq=? WHERE channel_id=?',(eid,ch['id']))
        else:c.execute('INSERT INTO channel_seq(channel_id,seq) VALUES(?,?)',(ch['id'],eid))
        payload={'message_id':mid,'body':body,'author_id':st['user']['id'],'parent_id':None}
        c.execute('INSERT INTO events(channel_id,event_id,kind,payload,created_at) VALUES(?,?,?,?,datetime("now"))',(ch['id'],eid,'message.created',json.dumps(payload)))
        c.commit()
        broadcast(ch['id'],':%s PRIVMSG %s :%s'%(prefix(st),cname(ch),body),st)
    except Exception:
        try:c.rollback()
        except:pass
    finally:c.close()
def client(conn,addr):
    st={'conn':conn,'user':None,'nick':None,'registered':False,'joined':set()}; buf=b''
    conn.settimeout(1)
    try:
      while True:
        try:
          x=conn.recv(4096)
          if not x:break
          buf+=x
        except socket.timeout:continue
        while b'\n' in buf:
          raw,buf=buf.split(b'\n',1); line=raw.rstrip(b'\r').decode(errors='replace')
          if not line:continue
          z=line.split(' ',1); cmd=z[0].upper(); rest=z[1] if len(z)>1 else ''
          if cmd=='PASS':
            u=token_user(rest.lstrip(':').strip())
            if u:st['user']=u
            else:num(conn,st['nick'],464,':Password incorrect')
          elif cmd=='NICK':
            nn=rest.split()[0] if rest.split() else ''
            with lock:
              if nn.lower() in {x['nick'].lower() for x in clients.get(-1,set()) if x is not st}: num(conn,st['nick'],433,nn+' :Nickname is already in use'); continue
              if st['nick']: nicks.discard(st['nick'])
              st['nick']=nn; nicks.add(nn)
            register(st)
          elif cmd=='USER':
            if not st['user']:num(conn,st['nick'],464,':Password required')
            else:register(st)
          elif cmd=='PING': send(conn,':huddle PONG huddle :'+(rest[1:] if rest.startswith(':') else rest))
          elif cmd=='QUIT': return
          elif cmd=='JOIN' and st['registered']:
            name=rest.split()[0] if rest.split() else ''; ch=channel(name)
            if not ch:num(conn,st['nick'],403,name+' :No such channel'); continue
            c=db(); member=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],st['user']['id'])).fetchone()
            if not member:num(conn,st['nick'],403,name+' :No such channel'); c.close(); continue
            c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],st['user']['id'])); c.commit(); c.close()
            with lock: clients.setdefault(ch['id'],[]).append(st)
            st['joined'].add(ch['id']); send(conn,':%s JOIN %s'%(prefix(st),name)); num(conn,st['nick'],353,'= %s :%s'%(name,st['nick'])); num(conn,st['nick'],366,name+ ' :End of /NAMES list.')
          elif cmd=='PRIVMSG' and st['registered']:
            q=rest.split(' ',1); name=q[0] if q else ''; body=q[1][1:] if len(q)>1 and q[1].startswith(':') else (q[1] if len(q)>1 else '')
            ch=channel(name)
            if ch and ch['id'] in st['joined']:post_irc(st,ch,body)
          elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE','PONG'): 
            if cmd=='NAMES':num(conn,st['nick'],366,'* :End of /NAMES list.')
          else:num(conn,st['nick'],421,cmd+' :Unknown command')
    finally:
      with lock:
        for cid in st['joined']: clients[cid]=[x for x in clients.get(cid,[]) if x is not st]
        nicks.discard(st['nick'])
      conn.close()
def main():
    global event_cursor
    c=db(); event_cursor=c.execute('SELECT COALESCE(MAX(rowid),0) n FROM events').fetchone()['n']; c.close()
    threading.Thread(target=poll,daemon=True).start()
    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind((HOST,PORT)); s.listen(100)
    while True:
      c,a=s.accept(); threading.Thread(target=client,args=(c,a),daemon=True).start()
if __name__=='__main__':main()

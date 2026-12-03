import socket, threading, sqlite3, json, datetime, time
DB='/app/data/chat.db'; lock=threading.Lock(); clients=[]; nicks={}
def db():
 c=sqlite3.connect(DB,timeout=10,isolation_level=None); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=10000'); return c
def send(c,s):
 try: c.sendall((s+'\r\n').encode())
 except: pass
def user_name(uid):
 c=db(); r=c.execute('SELECT username FROM users WHERE id=?',(uid,)).fetchone(); c.close(); return r['username'] if r else 'user'
def chan(name):
 if not name.startswith('#') or '/' not in name[1:]: return None
 slug,nm=name[1:].split('/',1); c=db(); r=c.execute('SELECT ch.*,w.slug FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=? AND ch.is_dm=0',(slug,nm)).fetchone(); c.close(); return r
def append(cid,kind,payload):
 c=db()
 try:
  c.execute('BEGIN IMMEDIATE'); eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']
  now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
  c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(cid,eid,kind,json.dumps(payload),now)); c.commit(); return eid
 except: c.rollback(); return 0
 finally: c.close()
def cname(ch): return '#'+ch['slug']+'/'+ch['name']
def broadcast_event(e):
 if e['kind']!='message.created': return
 p=json.loads(e['payload']); m=p.get('message',{}); uid=m.get('author_id'); un=user_name(uid); name=cname(e['ch'])
 with lock: targets=list(clients)
 for x in targets:
  if x['conn'] is e.get('source'): continue
  if e['cid'] in x['joined']: send(x['conn'],':%s!%s@host PRIVMSG %s :%s'%(un,un,name,m.get('body','')))
def poller():
 last={}
 while True:
  try:
   c=db(); rows=c.execute('SELECT e.*,ch.name,w.slug FROM events e JOIN channels ch ON ch.id=e.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE e.kind="message.created" ORDER BY e.channel_id,e.event_id').fetchall(); c.close()
   for r in rows:
    k=(r['channel_id'],r['event_id'])
    if k in last: continue
    last[k]=1; broadcast_event({'kind':r['kind'],'payload':r['payload'],'cid':r['channel_id'],'ch':r,'source':None})
  except: pass
  time.sleep(.1)
def serve(conn,addr):
 st={'conn':conn,'nick':None,'uid':None,'passed':False,'registered':False,'seen':False,'joined':set()}; buf=b''
 with lock: clients.append(st)
 def finish():
  if st['passed'] and st['nick'] and st['seen'] and not st['registered']:
   st['registered']=True
   for n in ('001','002','003','004','005'): send(conn,':irc %s %s :Welcome'%(n,st['nick']))
   send(conn,':irc 422 %s :MOTD File is missing'%st['nick'])
 try:
  conn.settimeout(.15)
  while True:
   try: data=conn.recv(4096)
   except socket.timeout: data=b''
   if data: buf+=data
   if data==b'': pass
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.rstrip(b'\r').decode(errors='replace'); z=line.split(' ',1); cmd=z[0].upper(); rest=z[1] if len(z)>1 else ''
    if cmd=='PASS':
     c=db(); r=c.execute('SELECT user_id FROM tokens WHERE token=?',(rest.lstrip(':').strip(),)).fetchone(); c.close()
     if r: st['passed']=True; st['uid']=r['user_id']
     else: send(conn,':irc 464 * :Password incorrect')
    elif cmd=='NICK':
     nn=rest.strip().lstrip(':')
     with lock:
      if nn in nicks and nicks[nn] is not conn: send(conn,':irc 433 * %s :Nickname is already in use'%nn); continue
      st['nick']=nn; nicks[nn]=conn
     finish()
    elif cmd=='USER':
     st['seen']=True
     if not st['passed']: send(conn,':irc 464 %s :Password required'%(st['nick'] or '*'))
     else: finish()
    elif cmd=='PING': send(conn,':irc PONG irc :'+(rest[1:] if rest.startswith(':') else rest))
    elif cmd=='QUIT': return
    elif cmd=='JOIN':
     nm=rest.split()[0] if rest else ''; ch=chan(nm)
     if not ch: send(conn,':irc 403 %s %s :No such channel'%(st['nick'] or '*',nm)); continue
     c=db(); ok=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],st['uid'])).fetchone()
     if not ok: send(conn,':irc 403 %s %s :Not a member'%(st['nick'],nm)); c.close(); continue
     c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],st['uid'])); c.commit(); c.close(); st['joined'].add(ch['id'])
     send(conn,':%s!%s@host JOIN %s'%(st['nick'],user_name(st['uid']),nm))
     with lock: ns=[x['nick'] for x in clients if ch['id'] in x['joined']]
     send(conn,':irc 353 %s = %s :%s'%(st['nick'],nm,' '.join(ns))); send(conn,':irc 366 %s %s :End of NAMES list'%(st['nick'],nm))
    elif cmd=='PRIVMSG':
     if ' :' not in rest: continue
     target,text=rest.split(' :',1); ch=chan(target.strip())
     if not ch: continue
     c=db(); ok=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],st['uid'])).fetchone()
     if not ok: c.close(); continue
     now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
     cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],st['uid'],text,None,now)); mid=cur.lastrowid
     c.commit(); r=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
     payload={'message':{'id':mid,'channel_id':ch['id'],'author_id':st['uid'],'body':text,'parent_id':None,'created_at':now,'edited_at':None,'reply_count':0,'files':[],'reactions':[],'mentions':[]}}
     eid=append(ch['id'],'message.created',payload); c.close()
     with lock: targets=list(clients)
     for x in targets:
      if x is not st and ch['id'] in x['joined']: send(x['conn'],':%s!%s@host PRIVMSG %s :%s'%(st['nick'],user_name(st['uid']),target.strip(),text))
    elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE','PONG'): pass
    else: send(conn,':irc 421 %s %s :Unknown command'%(st['nick'] or '*',cmd))
   if not data and not buf: continue
 finally:
  with lock:
   if st in clients: clients.remove(st)
   if st['nick'] in nicks and nicks[st['nick']] is conn: del nicks[st['nick']]
  try: conn.close()
  except: pass
def main():
 threading.Thread(target=poller,daemon=True).start()
 s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',6667)); s.listen(100)
 while True:
  c,a=s.accept(); threading.Thread(target=serve,args=(c,a),daemon=True).start()
if __name__=='__main__': main()

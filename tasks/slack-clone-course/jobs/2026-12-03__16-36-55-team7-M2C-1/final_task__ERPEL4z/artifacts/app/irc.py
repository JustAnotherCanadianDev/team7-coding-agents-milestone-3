import socket,threading,sqlite3,time,json
DB='/app/data/huddle.db'
clients={}; lock=threading.Lock()
def con():
 c=sqlite3.connect(DB,timeout=5); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=5000'); return c
def token_user(tok):
 try:
  c=con(); r=c.execute('SELECT u.id,u.username FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone(); c.close(); return r
 except Exception:return None
def line(s,x):
 try:s.sendall((x+'\r\n').encode())
 except Exception:pass
def channel(name):
 if not name.startswith('#') or '/' not in name[1:]: return None
 slug,cn=name[1:].split('/',1); c=con(); r=c.execute('SELECT c.*,w.slug,w.owner_id,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(slug,cn)).fetchone(); c.close(); return r
def commit(ch,user,text):
 c=con()
 try:
  c.execute('BEGIN IMMEDIATE'); c.execute('INSERT OR IGNORE INTO channel_seq(channel_id,event_id) VALUES(?,0)',(ch['id'],))
  cur=c.execute('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(ch['id'],user['id'],text,time.time())); mid=cur.lastrowid
  c.execute('UPDATE channel_seq SET event_id=event_id+1 WHERE channel_id=?',(ch['id'],)); eid=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(ch['id'],)).fetchone()[0]
  payload={'message':{'id':mid,'channel_id':ch['id'],'author_id':user['id'],'body':text,'parent_id':None,'reply_count':0,'files':[],'reactions':[],'mentions':[]}}
  c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(ch['id'],eid,'message.created',json.dumps(payload,separators=(',',':')),time.time())); c.commit(); return mid,eid
 finally:c.close()
def broadcaster():
 seen={}
 while True:
  try:
   c=con(); rows=c.execute("SELECT e.channel_id,e.event_id,e.payload,w.slug,ch.name FROM events e JOIN channels ch ON ch.id=e.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE e.kind='message.created' ORDER BY e.created_at,e.channel_id,e.event_id").fetchall(); c.close()
   for r in rows:
    key=(r['channel_id'],r['event_id'])
    if key in seen: continue
    seen[key]=1; msg=json.loads(r['payload']).get('message',{}); body=str(msg.get('body','')).replace('\r',' ').replace('\n',' ')
    c2=con(); au=c2.execute('SELECT username FROM users WHERE id=?',(msg.get('author_id'),)).fetchone(); c2.close(); un=au['username'] if au else 'user'; target='#'+r['slug']+'/'+r['name']
    with lock: dest=list(clients.values())
    for x in dest:
     if r['channel_id'] in x['joined'] and x['user']['id']!=msg.get('author_id'): line(x['sock'],':'+un+'!'+un+'@host PRIVMSG '+target+' :'+body)
  except Exception: pass
  time.sleep(.08)
def welcome(x):
 n=x['nick']
 for num,text in [('001',':Welcome to Huddle'),('002',':Your host is huddle'),('003',':This server was created now'),('004','huddle 1.0 oi'),('005','CHANTYPES=# :are supported'),('422',':MOTD File is missing')]: line(x['sock'],':huddle '+num+' '+n+' '+text)
def client(sock,addr):
 x={'sock':sock,'user':None,'nick':None,'joined':set()}; passed=False; userseen=False; registered=False; buf=b''
 def register():
  nonlocal registered
  if passed and userseen and x['nick'] and not registered:
   with lock: clients[x['nick']]=x
   registered=True; welcome(x)
 try:
  sock.settimeout(1)
  while True:
   try:d=sock.recv(4096)
   except socket.timeout:continue
   if not d:break
   buf+=d
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); z=raw.rstrip(b'\r').decode(errors='replace'); a=z.split(' ',1); cmd=a[0].upper(); rest=a[1] if len(a)>1 else ''
    if cmd=='PASS':
     x['user']=token_user(rest.lstrip(':').strip()); passed=bool(x['user'])
     if not passed: line(sock,':huddle 464 * :Password incorrect')
    elif cmd=='NICK':
     nn=rest.split()[0] if rest.split() else ''
     with lock:taken=nn in clients and clients[nn] is not x
     if taken: line(sock,':huddle 433 * '+nn+' :Nickname is already in use')
     elif nn:
      with lock:
       if x['nick'] in clients and clients[x['nick']] is x: del clients[x['nick']]
      x['nick']=nn; register()
    elif cmd=='USER':
     if not passed: line(sock,':huddle 464 * :Password incorrect'); continue
     userseen=True; register()
    elif cmd=='PING': line(sock,':huddle PONG huddle :'+(rest[1:] if rest.startswith(':') else rest))
    elif cmd=='PONG': pass
    elif cmd=='QUIT': return
    elif cmd=='JOIN' and registered:
     target=rest.split()[0] if rest.split() else ''; ch=channel(target)
     if not ch: line(sock,':huddle 403 '+x['nick']+' '+target+' :No such channel'); continue
     c=con(); mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],x['user']['id'])).fetchone()
     if not mem and ch['join_mode']=='open': c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],x['user']['id'],'member'))
     if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],x['user']['id'])).fetchone(): c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],x['user']['id']))
     c.commit(); ns=[r[0] for r in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()]; c.close()
     x['joined'].add(ch['id']); line(sock,':'+x['nick']+'!'+x['user']['username']+'@host JOIN '+target); line(sock,':huddle 353 '+x['nick']+' = '+target+' :'+ ' '.join(ns)); line(sock,':huddle 366 '+x['nick']+' '+target+' :End of NAMES list')
    elif cmd=='PRIVMSG' and registered:
     q=rest.split(' ',1); target=q[0] if q else ''; text=q[1][1:] if len(q)>1 and q[1].startswith(':') else (q[1] if len(q)>1 else '')
     ch=channel(target)
     if ch and ch['id'] in x['joined']: commit(ch,x['user'],text)
    elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE') and registered:
     if cmd=='NAMES': line(sock,':huddle 366 '+x['nick']+' * :End of NAMES list')
     elif cmd=='WHO': line(sock,':huddle 315 '+x['nick']+' * :End of WHO list')
     elif cmd=='LIST': line(sock,':huddle 323 '+x['nick']+' :End of LIST')
     elif cmd=='TOPIC': line(sock,':huddle 331 '+x['nick']+' * :No topic is set')
     else: line(sock,':huddle 324 '+x['nick']+' * +')
    else: line(sock,':huddle 421 '+(x['nick'] or '*')+' '+cmd+' :Unknown command')
 finally:
  with lock:
   if x['nick'] in clients and clients[x['nick']] is x: del clients[x['nick']]
  try:sock.close()
  except Exception:pass
def main():
 threading.Thread(target=broadcaster,daemon=True).start()
 s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',6667)); s.listen(100)
 while True:
  q,a=s.accept(); threading.Thread(target=client,args=(q,a),daemon=True).start()
if __name__=='__main__':main()

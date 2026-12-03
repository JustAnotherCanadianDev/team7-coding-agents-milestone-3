#!/usr/bin/env python3
import socket,threading,sqlite3,json,time
DB='/app/data/huddle.db'; clients={}; nicks=set(); lock=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=5);c.row_factory=sqlite3.Row;c.execute('PRAGMA busy_timeout=5000');return c
def send(c,x):
 try:c.sendall((x+'\r\n').encode())
 except: pass
def uid(tok):
 c=db();r=c.execute('select user_id from tokens where token=?',(tok,)).fetchone();c.close();return r['user_id'] if r else None
def channel(name):
 if not name.startswith('#') or '/' not in name:return None
 slug,cn=name[1:].split('/',1);c=db();r=c.execute('select ch.*,w.slug,w.owner_id from channels ch join workspaces w on w.id=ch.workspace_id where w.slug=? and ch.name=? and ch.is_dm=0',(slug,cn)).fetchone();c.close();return r
def append(ch,body,author):
 c=db();c.execute('BEGIN IMMEDIATE');eid=c.execute('select coalesce(max(event_id),0)+1 n from events where channel_id=?',(ch,)).fetchone()['n'];ts=time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime());c.execute('insert into messages(channel_id,author_id,body,created_at,mentions) values(?,?,?,?,?)',(ch,author,body,ts,'[]'));mid=c.execute('select last_insert_rowid() id').fetchone()['id'];msg={'id':mid,'channel_id':ch,'author_id':author,'body':body,'parent_id':None,'reply_count':0,'created_at':ts,'edited_at':None,'files':[],'reactions':[],'mentions':[]};ev={'type':'message.created','event_id':eid,'channel_id':ch,'message':msg};c.execute('insert into events values(?,?,?,?)',(ch,eid,json.dumps(ev),ts));c.commit();c.close();return ev
def poll():
 seen={}
 while True:
  try:
   c=db();rows=c.execute("select e.channel_id,e.event_id,e.payload,ch.name,w.slug,m.author_id,u.username from events e join channels ch on ch.id=e.channel_id join workspaces w on w.id=ch.workspace_id left join messages m on m.id=cast(json_extract(e.payload,'$.message.id') as integer) left join users u on u.id=m.author_id where e.event_id>0 and e.created_at>? order by e.created_at,e.event_id",(time.strftime('%Y-%m-%dT%H:%M:%S',time.gmtime(time.time()-3)),)).fetchall();c.close()
   for r in rows:
    if r['event_id']<=seen.get(r['channel_id'],0):continue
    seen[r['channel_id']]=max(seen.get(r['channel_id'],0),r['event_id'])
    try: ev=json.loads(r['payload'])
    except:continue
    if ev.get('type')!='message.created':continue
    body=ev.get('message',{}).get('body','');author=r['username'] or 'huddle';name='#'+r['slug']+'/'+r['name']
    with lock:
     for cl in list(clients.values()):
      if r['channel_id'] in cl['joined'] and cl['uid']!=r['author_id']:send(cl['sock'],':'+author+'!'+author+'@host PRIVMSG '+name+' :'+body)
  except:pass
  time.sleep(.1)
def client(sock,addr):
 nick=None;user=None;passed=False;registered=False;seenuser=False;joined=set();buf=b''
 try:
  sock.settimeout(120)
  while True:
   x=sock.recv(4096)
   if not x:break
   buf+=x
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1);line=raw.decode(errors='replace').rstrip('\r');a=line.split(' ',1);cmd=a[0].upper();rest=a[1] if len(a)>1 else ''
    if cmd=='PASS':
     user=uid(rest.strip())
     if not user:send(sock,':huddle 464 * :Password incorrect')
     else:passed=True
    elif cmd=='NICK':
     nn=rest.split()[0] if rest.split() else ''
     with lock:busy=nn in nicks and nn!=nick
     if busy:send(sock,':huddle 433 * '+nn+' :Nickname is already in use')
     elif nn:
      with lock:
       if nick:nicks.discard(nick)
       nicks.add(nn)
      nick=nn
      if passed and seenuser and not registered: registered=True; welcome(sock,nick)
    elif cmd=='USER':
     seenuser=True
     if not passed:send(sock,':huddle 464 * :Password required')
     elif nick and not registered:registered=True;welcome(sock,nick)
    elif cmd=='PING':send(sock,':huddle PONG huddle :'+(rest[1:] if rest.startswith(':') else rest))
    elif cmd=='QUIT':return
    elif cmd=='JOIN' and registered:
     nm=rest.split()[0] if rest.split() else '';ch=channel(nm)
     if not ch:send(sock,':huddle 403 '+nick+' '+nm+' :No such channel');continue
     c=db();ok=bool(c.execute('select 1 from members where workspace_id=? and user_id=?',(ch['workspace_id'],user)).fetchone())
     if not ok:c.close();send(sock,':huddle 403 '+nick+' '+nm+' :Not a member');continue
     c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],user));c.commit();c.close();joined.add(ch['id'])
     with lock:clients[id(sock)]={'sock':sock,'uid':user,'nick':nick,'joined':joined}
     send(sock,':'+nick+'!'+str(user)+'@host JOIN '+nm);send(sock,':huddle 353 '+nick+' = '+nm+' :'+nick);send(sock,':huddle 366 '+nick+' '+nm+' :End of /NAMES list')
    elif cmd=='PRIVMSG' and registered:
     z=rest.split(' ',1);nm=z[0] if z else '';body=z[1][1:] if len(z)>1 and z[1].startswith(':') else (z[1] if len(z)>1 else '');ch=channel(nm)
     if ch and user in [x['user_id'] for x in db().execute('select user_id from channel_members where channel_id=?',(ch['id'],)).fetchall()]:
      ev=append(ch['id'],body,user)
      with lock:
       for cl in clients.values():
        if cl['sock'] is not sock and ch['id'] in cl['joined']:send(cl['sock'],':'+nick+'!'+str(user)+'@host PRIVMSG '+nm+' :'+body)
    elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE','PONG'): pass
    else:send(sock,':huddle 421 '+(nick or '*')+' '+cmd+' :Unknown command')
 except:pass
 finally:
  with lock:
   if nick:nicks.discard(nick)
   clients.pop(id(sock),None)
  try:sock.close()
  except:pass
def welcome(s,n):
 for x,t in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0 oi'),('005','CHANTYPES=# PREFIX=(ov)@+'),('422','MOTD File is missing')]:send(s,':huddle '+x+' '+n+' :'+t)
def main():
 threading.Thread(target=poll,daemon=True).start();s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(100)
 while True:
  c,a=s.accept();threading.Thread(target=client,args=(c,a),daemon=True).start()
main()

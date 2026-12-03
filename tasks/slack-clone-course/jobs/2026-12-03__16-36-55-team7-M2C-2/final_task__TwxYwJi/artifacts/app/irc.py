import socket
import socketserver,sqlite3,threading,time,json,sys,os
sys.path.insert(0,'/app')
from app import append_event
DB='/app/data/huddle.db'
clients=set(); lock=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=30000'); return c
def token_user(t):
 c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t,)).fetchone(); c.close(); return r
def channel(name):
 if not name.startswith('#') or '/' not in name:return None
 slug,cn=name[1:].split('/',1); c=db(); r=c.execute('SELECT ch.*,w.slug,w.name wname FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=?',(slug,cn)).fetchone(); c.close(); return r
def ircname(ch): return '#'+ch['slug']+'/'+ch['name']
class IRC(socketserver.StreamRequestHandler):
 def send(self,x):
  try:self.wfile.write((x+'\r\n').encode()); self.wfile.flush()
  except: pass
 def handle(self):
  self.sock=self.request; self.nick=None; self.webuser=None; self.joined=set(); self.registered=False; self.seen={}; buf=b''
  with lock: clients.add(self)
  try:
   while True:
    ready,_,_=__import__("select").select([self.request],[],[],.1)
    if ready:
     data=self.request.recv(4096)
     if not data: break
     buf+=data
     while b'\n' in buf:
      raw,buf=buf.split(b'\n',1)
      line=raw.decode(errors='ignore').rstrip('\r')
      if line:self.command(line)
    self.deliver()
  except (OSError,EOFError):
   pass
  finally:
   with lock: clients.discard(self)
 def command(self,line):
  a=line.split(' ',1); cmd=a[0].upper(); rest=a[1] if len(a)>1 else ''; parts=rest.split()
  if cmd=='PASS':
   self.webuser=token_user(rest[1:] if rest.startswith(':') else rest.strip())
   if not self.webuser:self.send(':huddle 464 * :Password incorrect')
  elif cmd=='NICK':
   n=parts[0] if parts else ''
   with lock: busy=any(x is not self and x.nick and x.nick.lower()==n.lower() for x in clients)
   if busy:self.send(':huddle 433 * '+n+' :Nickname is already in use')
   else:
    self.nick=n
    if self.webuser and not self.registered and self.nick:self.register()
  elif cmd=='USER':
   if parts:self.username=parts[0]
   if self.webuser and self.nick and not self.registered:self.register()
  elif cmd=='PING':
   x=rest[1:] if rest.startswith(':') else rest; self.send(':huddle PONG huddle :'+x)
  elif cmd=='PONG': pass
  elif cmd=='QUIT': raise EOFError()
  elif not self.registered:
   if cmd in ('NAMES','WHO','LIST','TOPIC','MODE'): pass
   else:self.send(':huddle 464 '+(self.nick or '*')+' :Password incorrect')
  elif cmd=='JOIN': self.join(parts[0] if parts else '')
  elif cmd=='PRIVMSG': self.privmsg(rest)
  elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE'):
   if cmd=='NAMES' and parts:self.names(parts[0])
  else:self.send(':huddle 421 '+(self.nick or '*')+' '+cmd+' :Unknown command')
 def register(self):
  self.registered=True
  for num,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0 oi'),('005','CHANTYPES=# :are supported'),('422','MOTD File is missing')]:self.send(':huddle '+num+' '+self.nick+' :'+text)
 def join(self,name):
  ch=channel(name)
  if not ch:self.send(':huddle 403 '+self.nick+' '+name+' :No such channel');return
  c=db(); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],self.webuser['id'])); c.commit()
  rows=c.execute('SELECT u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(ch['id'],)).fetchall(); c.close()
  self.joined.add(ch['id']); self.seen[ch['id']]=0
  self.send(':'+self.nick+'!'+self.webuser['username']+'@localhost JOIN '+name)
  self.send(':huddle 353 '+self.nick+' = '+name+' :'+(' '.join(x['username'] for x in rows)))
  self.send(':huddle 366 '+self.nick+' '+name+' :End of NAMES list')
 def names(self,name):
  ch=channel(name)
  if ch:self.join(name)
  else:self.send(':huddle 403 '+self.nick+' '+name+' :No such channel')
 def privmsg(self,rest):
  if ' :' not in rest:return
  name,body=rest.split(' :',1); ch=channel(name.strip())
  if not ch or ch['id'] not in self.joined:return
  body=body.replace('\n',' ')
  c=db(); now=time.strftime('%Y-%m-%dT%H:%M:%S.')+('%06d'%(time.time_ns()%1000000))+'Z'
  cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],self.webuser['id'],body,None,now)); c.commit(); c.close()
  append_event(ch['id'],'message.created',{'message_id':cur.lastrowid,'body':body,'irc_source':self.nick})
 def deliver(self):
  for cid in list(self.joined):
   c=db(); rows=c.execute('SELECT e.*,m.body,u.username FROM events e JOIN messages m ON m.id=json_extract(e.payload,"$.message_id") JOIN users u ON u.id=m.author_id WHERE e.channel_id=? AND e.event_id>? AND e.kind="message.created" ORDER BY e.event_id',(cid,self.seen.get(cid,0))).fetchall(); ch=c.execute('SELECT ch.*,w.slug FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE ch.id=?',(cid,)).fetchone(); c.close()
   for r in rows:
    p=json.loads(r['payload']); self.seen[cid]=r['event_id']
    if p.get('irc_source')==self.nick:continue
    self.send(':'+r['username']+'!'+r['username']+'@localhost PRIVMSG '+ircname(ch)+' :'+r['body'])
class Server(socketserver.ThreadingTCPServer):
 allow_reuse_address=True; daemon_threads=True
if __name__=='__main__': Server(('0.0.0.0',6667),IRC).serve_forever()

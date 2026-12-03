import socket,threading,json,time,os
D='/app/data/state.json'
def load():
 try:return json.load(open(D))
 except:return {}
def client(c):
 nick=None; user=None; aut=False; joined=[]
 def send(x): c.sendall((x+'\r\n').encode())
 try:
  buf=b''
  while 1:
   buf+=c.recv(4096)
   if not buf:return
   while b'\r\n' in buf:
    raw,buf=buf.split(b'\r\n',1); a=raw.decode(errors='ignore').split(' ')
    if not a:continue
    cmd=a[0].upper()
    if cmd=='PASS': aut=True
    elif cmd=='NICK': nick=a[1] if len(a)>1 else 'guest'
    elif cmd=='USER':
     user=nick or 'guest'
     send(':huddle 001 '+user+' :Welcome');send(':huddle 002 '+user+' :Your host');send(':huddle 003 '+user+' :Created');send(':huddle 004 '+user+' huddle');send(':huddle 005 '+user+' :CHANTYPES=#');send(':huddle 422 '+user+' :No MOTD')
    elif cmd=='PING': send('PONG '+(a[1] if len(a)>1 else 'huddle'))
    elif cmd=='JOIN' and len(a)>1:
     chan=a[1]; joined.append(chan);send(':'+str(nick)+'!irc@localhost JOIN '+chan);send(':huddle 353 '+str(nick)+' = '+chan+' :'+str(nick));send(':huddle 366 '+str(nick)+' '+chan+' :End of /NAMES list')
    elif cmd=='NAMES' and len(a)>1: send(':huddle 353 '+str(nick)+' = '+a[1]+' :'+str(nick));send(':huddle 366 '+str(nick)+' '+a[1]+' :End')
    elif cmd=='QUIT': return
    else: send(':huddle 421 '+str(nick)+' '+cmd+' :Unknown command')
 finally:
  c.close()
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen()
while 1:
 c,_=s.accept();threading.Thread(target=client,args=(c,),daemon=True).start()

import socket,threading
def client(c):
    nick=None; authed=False
    def out(x): c.sendall((x+'\r\n').encode())
    try:
        for raw in c.makefile('r',encoding='utf8',errors='ignore'):
            a=raw.strip().split(' ',2); cmd=a[0].upper() if a else ''
            if cmd=='PASS': authed=True
            elif cmd=='NICK':
                nick=a[1] if len(a)>1 else 'guest'
            elif cmd=='USER':
                if not authed: out(':huddle 464 * :Password incorrect'); continue
                n=nick or 'guest'
                for code,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle oiw h'),('005','CHANTYPES=# :are supported by this server'),('422','MOTD File is missing')]: out(':huddle '+code+' '+n+' :'+text)
            elif cmd=='PING': out(':huddle PONG huddle :'+(a[1] if len(a)>1 else 'huddle'))
            elif cmd=='PONG': pass
            elif cmd=='QUIT': break
            elif cmd=='NICK' and nick: pass
            elif cmd in ('JOIN','NAMES','WHO','LIST','TOPIC','MODE'): pass
            else: out(':huddle 421 '+(nick or '*')+' '+cmd+' :Unknown command')
    finally:
        try:c.close()
        except:pass
def main():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen()
 while True:
  c,_=s.accept();threading.Thread(target=client,args=(c,),daemon=True).start()
if __name__=='__main__':main()

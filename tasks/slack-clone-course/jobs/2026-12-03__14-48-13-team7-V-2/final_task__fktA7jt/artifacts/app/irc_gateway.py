import socket, threading, sqlite3, os, time, re
DB="/app/data/huddle.sqlite3"
def conn():
    c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row; return c
def send(s,line):
    try: s.sendall((line+"\r\n").encode())
    except: pass
def client(sock,addr):
    nick=None; user=None; token=None; joined={}; seen={}
    sock.settimeout(0.5); buf=b""
    try:
        while True:
            try:
                data=sock.recv(4096)
                if not data: break
                buf+=data
            except socket.timeout: pass
            while b"\n" in buf:
                raw,buf=buf.split(b"\n",1); line=raw.decode(errors="ignore").strip("\r ")
                parts=line.split(" ",2); cmd=parts[0].upper() if parts else ""
                if cmd=="PASS" and len(parts)>1: token=parts[1]
                elif cmd=="NICK" and len(parts)>1:
                    nick=parts[1]
                    if token is None: send(sock,":huddle 464 * :Password incorrect")
                elif cmd=="USER" and len(parts)>1:
                    user=parts[1]
                elif cmd=="PING":
                    payload=parts[1] if len(parts)>1 else "huddle"
                    send(sock,":huddle PONG :"+payload.lstrip(":"))
                elif cmd=="QUIT": return
                if nick and user and token and not seen.get("registered"):
                    c=conn(); r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(token,)).fetchone(); c.close()
                    if r:
                        seen["registered"]=True
                        for n,text in [("001","Welcome to Huddle"),("002","Your host is huddle"),("003","This server was created today"),("004","huddle huddle 1 1"),("005","CHANTYPES=#")]:
                            send(sock,":huddle %s %s :%s"%(n,nick,text))
                        send(sock,":huddle 422 %s :MOTD File is missing"%nick)
                if cmd=="JOIN" and len(parts)>1 and seen.get("registered"):
                    name=parts[1]; m=re.fullmatch(r"#([^/]+)/(.+)",name)
                    c=conn(); ch=None
                    if m: ch=c.execute("SELECT c.*,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?",(m.group(1),m.group(2))).fetchone()
                    if ch:
                        joined[ch["id"]]=name; seen[ch["id"]]=0
                        send(sock,":%s!%s@localhost JOIN %s"%(nick,nick,name))
                        send(sock,":huddle 353 %s = %s :%s"%(nick,name,nick)); send(sock,":huddle 366 %s %s :End of NAMES list"%(nick,name))
                    else: send(sock,":huddle 403 %s %s :No such channel"%(nick,name))
                    c.close()
                if cmd=="PRIVMSG" and len(parts)>2 and parts[1] in joined.values():
                    body=parts[2].lstrip(":"); name=parts[1]; m=re.fullmatch(r"#([^/]+)/(.+)",name); c=conn()
                    ch=c.execute("SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?",(m.group(1),m.group(2))).fetchone() if m else None
                    u=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(token,)).fetchone()
                    if ch and u:
                        eid=c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM messages WHERE channel_id=?",(ch["id"],)).fetchone()[0]
                        c.execute("INSERT INTO messages(channel_id,author_id,body,created_at,event_id) VALUES(?,?,?,?,?)",(ch["id"],u["id"],body,time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),eid)); c.commit()
                    c.close()
            if seen.get("registered"):
                c=conn()
                for cid,name in list(joined.items()):
                    rows=c.execute("SELECT m.*,u.username FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id",(cid,seen[cid])).fetchall()
                    for r in rows:
                        seen[cid]=r["event_id"]; send(sock,":%s!%s@localhost PRIVMSG %s :%s"%(r["username"],r["username"],name,r["body"]))
                c.close()
    finally:
        sock.close()
def main():
    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("0.0.0.0",6667)); s.listen()
    while True:
        x,a=s.accept(); threading.Thread(target=client,args=(x,a),daemon=True).start()
if __name__=="__main__": main()

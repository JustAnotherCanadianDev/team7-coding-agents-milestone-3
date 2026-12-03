(()=>{
  const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
  let token=localStorage.getItem('huddle.token')||new URLSearchParams(location.search).get('token');
  if(token)localStorage.setItem('huddle.token',token);
  let me=null, workspace=null, channel=null, ws=null;
  const auth=$('[data-testid=auth-form]'), alert=(()=>{let x=auth.querySelector('[role=alert]');if(!x){x=document.createElement('p');x.setAttribute('role','alert');x.style.color='#e01e5a';auth.append(x)}return x})();
  const api=async(path,opt={})=>{
    opt.headers=Object.assign({'Content-Type':'application/json'},opt.headers||{});
    if(token)opt.headers.Authorization='Bearer '+token;
    const r=await fetch('/api'+path,opt), text=await r.text(); let data={};
    try{data=JSON.parse(text)}catch{}
    if(!r.ok)throw Object.assign(new Error(data.error||'Request failed'),{status:r.status,data});
    return data;
  };
  const setAuthMode=mode=>{auth.dataset.mode=mode;auth.querySelector('[data-testid=auth-submit]').textContent=mode==='register'?'Create account':'Sign in';auth.querySelector('[data-testid=auth-toggle]').textContent=mode==='register'?'Already have an account? Sign in':'Need an account? Sign up';auth.querySelector('[name=display_name]').style.display=mode==='register'?'':'none';alert.textContent=''};
  setAuthMode('register');
  $('[data-testid=auth-toggle]').onclick=()=>setAuthMode(auth.dataset.mode==='register'?'login':'register');
  auth.onsubmit=async e=>{
    e.preventDefault(); alert.textContent='';
    const f=new FormData(auth), mode=auth.dataset.mode;
    try{
      const d=await api('/auth/'+(mode==='register'?'register':'login'),{method:'POST',body:JSON.stringify({username:f.get('username'),password:f.get('password'),display_name:f.get('display_name')||undefined})});
      token=d.token;localStorage.setItem('huddle.token',token);me=d.user;
      $('[data-testid=current-user]').textContent=me.username;
      $('#auth-modal').style.display='none';
      try{await loadWorkspace()}catch(_){}
    }catch(x){alert.textContent=x.message;alert.style.display='block'}
  };
  $('[data-testid=logout-btn]').onclick=()=>{token=null;me=null;localStorage.removeItem('huddle.token');$('#auth-modal').style.display='';setAuthMode('register')};
  function showApp(){ $('#auth-modal').style.display='none'; }
  function renderMessages(list){
    const box=$('[data-testid=message-list]'); box.innerHTML='';
    if(!list.length){box.innerHTML='<p class="empty-copy">No messages yet. Say hello!</p>';return}
    list.slice().reverse().forEach(m=>addMessage(m,false));
  }
  function addMessage(m,top=true){
    if(m.deleted){const old=document.querySelector(`[data-message-id="${m.id}"]`);if(old)old.remove();return}
    const box=$('[data-testid=message-list]'), old=box.querySelector(`[data-message-id="${m.id}"]`);
    if(old){updateMessage(old,m);return}
    const row=document.createElement('article'); row.setAttribute('data-testid','message'); row.dataset.messageId=m.id;
    const author=m.author||{}; const name=author.display_name||author.username||'User';
    row.innerHTML=`<span data-testid="message-avatar" class="avatar">${name.slice(0,1).toUpperCase()}</span><strong data-testid="message-author"></strong><time data-testid="message-time"></time><div data-testid="message-body"></div><div class="toolbar"><button data-testid="open-thread-btn">Thread</button><button data-testid="reaction-button">React</button><button data-testid="edit-message-btn">Edit</button><button data-testid="delete-message-btn">Delete</button></div><div class="reaction-list"></div><div class="reply-count"></div>`;
    row.querySelector('[data-testid=message-author]').textContent=name;
    row.querySelector('[data-testid=message-time]').textContent=new Date(m.created_at).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'});
    row.querySelector('[data-testid=message-body]').textContent=m.body;
    updateMessage(row,m);
    row.querySelector('[data-testid=open-thread-btn]').onclick=()=>openThread(m);
    row.querySelector('[data-testid=reaction-button]').onclick=()=>showPicker(row,m);
    row.querySelector('[data-testid=delete-message-btn]').onclick=async()=>{try{await api('/messages/'+m.id,{method:'DELETE'});row.remove()}catch{}};
    row.querySelector('[data-testid=edit-message-btn]').onclick=()=>beginEdit(row,m);
    top?box.prepend(row):box.append(row);
  }
  function updateMessage(row,m){
    const body=row.querySelector('[data-testid=message-body]'); if(!body)return;
    body.textContent=m.body;
    let ed=row.querySelector('[data-testid=edited-indicator]');
    if(m.edited_at&&!ed){ed=document.createElement('small');ed.setAttribute('data-testid','edited-indicator');ed.textContent=' (edited)';body.after(ed)}
    if(!m.edited_at&&ed)ed.remove();
    const rc=row.querySelector('.reply-count'); if(rc){rc.textContent=m.reply_count?(m.reply_count+' repl'+(m.reply_count===1?'y':'ies')):'';rc.setAttribute('data-testid','reply-count');}
    const rl=row.querySelector('.reaction-list'); if(rl){rl.innerHTML='';(m.reactions||[]).forEach(x=>{const chip=document.createElement('button');chip.setAttribute('data-testid','reaction-chip');chip.textContent=x.emoji+' '+x.count;chip.onclick=(ev)=>{event=ev;removeReaction(m,x.emoji,chip)};rl.append(chip)})}
  }
  function beginEdit(row,m){
    const body=row.querySelector('[data-testid=message-body]'); if(row.querySelector('[data-testid=edit-message-input]'))return;
    const input=document.createElement('input');input.setAttribute('data-testid','edit-message-input');input.value=m.body;input.className='edit-input';body.after(input);body.style.display='none';input.focus();
    const cancel=()=>{input.remove();body.style.display='';};
    input.onkeydown=async e=>{if(e.key==='Escape'){cancel();return}if(e.key==='Enter'){if(!input.value.trim())return;try{const d=await api('/messages/'+m.id,{method:'PATCH',body:JSON.stringify({body:input.value})});input.remove();body.style.display='';updateMessage(row,d.message)}catch{}}};
  }
  function showPicker(row,m){
    let p=row.querySelector('[data-testid=emoji-picker]');if(p){p.remove();return}
    p=document.createElement('div');p.setAttribute('data-testid','emoji-picker');p.className='emoji-picker';
    ['😀','👍','❤️','🎉','🚀','😂','🔥','✅'].forEach(e=>{const b=document.createElement('button');b.setAttribute('data-testid','emoji-option');b.textContent=e;b.onclick=async()=>{try{const d=await api('/messages/'+m.id+'/reactions',{method:'POST',body:JSON.stringify({emoji:e})});m.reactions=d.reactions;updateMessage(row,m)}catch{}p.remove()};p.append(b)});row.append(p);
  }
  async function removeReaction(m,x,chip){
    if(event)event.stopPropagation();
    try{
      const d=await api('/messages/'+String(m.id)+'/reactions/'+encodeURIComponent(String(x)),{method:'DELETE'});
      const row=chip.closest('[data-testid=message]');
      m.reactions=d.reactions||[];
      if(!m.reactions.some(r=>r.emoji===x)) chip.remove();
      updateMessage(row,m);
    }catch(err){console.error(err)}
  }
  async function openThread(m){
    const panel=$('[data-testid=thread-panel]');panel.classList.remove('hidden');panel.style.display='block';panel.dataset.parentId=m.id;
    const box=$('#thread-messages');box.innerHTML='<h3>Thread</h3><p>'+escapeHtml(m.body)+'</p>';
    try{const d=await api('/messages/'+m.id+'/replies');(d.replies||[]).forEach(r=>{const x=document.createElement('p');x.textContent=(r.author?.username||'User')+': '+r.body;box.append(x)})}catch{}
  }
  function escapeHtml(x){const d=document.createElement('div');d.textContent=x;return d.innerHTML}
  $('[data-testid=close-thread]').onclick=()=>{$('[data-testid=thread-panel]').classList.add('hidden');$('[data-testid=thread-panel]').style.display='none'};
  $('[data-testid=thread-send]').onclick=async()=>{const panel=$('[data-testid=thread-panel]'),i=$('[data-testid=thread-input]');if(!i.value.trim()||!channel)return;try{const d=await api('/channels/'+channel.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value,parent_id:Number(panel.dataset.parentId)})});i.value='';const x=document.createElement('p');x.textContent=(d.message.author?.username||me.username)+': '+d.message.body;$('#thread-messages').append(x);const row=document.querySelector(`[data-message-id="${panel.dataset.parentId}"]`);if(row){const rc=row.querySelector('.reply-count');rc.setAttribute('data-testid','reply-count');rc.textContent=((Number((rc.textContent||'').match(/\d+/)?.[0]||0)+1)+' reply').replace('1 reply','1 reply')}}catch{}};
  async function openChannel(c){
    channel=c;$('[data-testid=channel-title]').textContent='#'+c.name;$('[data-testid=channel-topic]').textContent=c.topic||'';
    $$('.channel-entry').forEach(x=>x.classList.toggle('selected',x.dataset.channelId==c.id));
    try{const d=await api(`/channels/${c.id}/messages?limit=200`);renderMessages(d.messages||[])}catch(e){}
    if(ws)try{ws.close()}catch{}
    const proto=location.protocol==='https:'?'wss':'ws';
    ws=new WebSocket(`${proto}://${location.host}/api/ws?token=${encodeURIComponent(token)}`);
    ws.onopen=()=>ws.send(JSON.stringify({type:'subscribe',channel_id:c.id}));
    ws.onmessage=e=>{try{const m=JSON.parse(e.data);if(m.channel_id==c.id&&(m.type==='message.created'||m.type==='message.reply'))addMessage(m.message,true);if(m.channel_id==c.id&&m.type==='message.updated')addMessage(m.message,false);if(m.channel_id==c.id&&m.type==='message.deleted'){const x=document.querySelector(`[data-message-id="${m.message_id}"]`);if(x)x.remove()}}catch{}};
  }
  async function loadWorkspace(){
    const d=await api('/workspaces');workspace=(d.workspaces||[])[0];
    if(!workspace){$('[data-testid=workspace-header]').textContent='Create a workspace';return}
    const detail=await api('/workspaces/'+encodeURIComponent(workspace.slug));
    workspace=detail.workspace;$('[data-testid=workspace-header]').textContent=workspace.name;
    const list=$('[data-testid=channel-list]');list.innerHTML='';
    (detail.channels||[]).forEach(c=>{const b=document.createElement('button');b.setAttribute('data-testid','channel-entry');b.dataset.channelId=c.id;b.dataset.channelName=c.name;b.textContent='#'+c.name;b.onclick=()=>openChannel(c);list.append(b)});
    const first=(detail.channels||[])[0];if(first)await openChannel(first);
  }
  async function boot(){
    try{const d=await api('/auth/me');me=d.user;$('[data-testid=current-user]').textContent=me.username;showApp();try{await loadWorkspace()}catch(_){}}
    catch(e){token=null;localStorage.removeItem('huddle.token');$('#auth-modal').style.display='';setAuthMode('register')}
  }
  const input=$('[data-testid=message-input]');
  async function post(){const body=input.value;if(!body.trim()||!channel)return;input.value='';try{const d=await api(`/channels/${channel.id}/messages`,{method:'POST',body:JSON.stringify({body})});addMessage(d.message,true)}catch(e){}}
  $('[data-testid=send-btn]').onclick=post;input.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();post()}};

  function modal(id,show){const x=$(id);if(x)x.style.display=show?'block':'none'}
  function formError(form,text){let x=form.querySelector('[role=alert]');if(!x){x=document.createElement('p');x.setAttribute('role','alert');form.append(x)}x.textContent=text;x.style.display=text?'block':'none'}
  $('[data-testid=workspace-create-form]').onsubmit=async e=>{
    e.preventDefault();const f=new FormData(e.target);
    try{await api('/workspaces',{method:'POST',body:JSON.stringify({slug:f.get('slug'),name:f.get('name')})});await loadWorkspace()}
    catch(x){formError(e.target,x.message)}
  };
  $('[data-testid=join-workspace-form]').onsubmit=async e=>{
    e.preventDefault();const f=new FormData(e.target),err=$('[data-testid=join-workspace-error]');
    try{await api('/invitations/'+encodeURIComponent(f.get('code'))+'/accept',{method:'POST',body:'{}'});err.textContent='';await loadWorkspace()}
    catch(x){err.textContent=x.message;err.style.display='block'}
  };
  $('[data-testid=new-channel-btn]').onclick=()=>modal('#create-channel-modal',true);
  $('[data-testid=create-channel-cancel]').onclick=()=>modal('#create-channel-modal',false);
  $('[data-testid=create-channel-form]').onsubmit=async e=>{
    e.preventDefault();const f=new FormData(e.target);
    try{const d=await api('/workspaces/'+encodeURIComponent(workspace.slug)+'/channels',{method:'POST',body:JSON.stringify({name:f.get('name'),is_private:$('[data-testid=create-channel-private]').checked})});modal('#create-channel-modal',false);await loadWorkspace();await openChannel(d.channel)}
    catch(x){formError(e.target,x.message)}
  };
  $('[data-testid=channel-settings-btn]').onclick=()=>{modal('#channel-settings-modal',true);$('[data-testid=channel-topic-input]').value=channel?.topic||''};
  $('[data-testid=channel-settings-close]').onclick=()=>modal('#channel-settings-modal',false);
  $('[data-testid=channel-topic-submit]').onclick=async()=>{try{const d=await api('/channels/'+channel.id,{method:'PATCH',body:JSON.stringify({topic:$('[data-testid=channel-topic-input]').value})});channel=d.channel;$('[data-testid=channel-topic]').textContent=channel.topic||''}catch(e){}};
  $('[data-testid=workspace-settings-btn]').onclick=async()=>{modal('#workspace-settings-modal',true);await renderMembers()};
  $('[data-testid=workspace-settings-close]').onclick=()=>modal('#workspace-settings-modal',false);
  async function renderMembers(){
    if(!workspace)return;const d=await api('/workspaces/'+encodeURIComponent(workspace.slug)+'/members'),box=$('[data-testid=settings-pane-members]');box.innerHTML='';
    (d.members||[]).forEach(m=>{const r=document.createElement('div');r.setAttribute('data-testid','member-row');r.innerHTML='<span data-testid="role-badge"></span><select data-testid="role-select"><option>owner</option><option>admin</option><option>member</option><option>guest</option></select>';r.querySelector('[data-testid=role-badge]').textContent=m.role;r.querySelector('[data-testid=role-select]').value=m.role;r.querySelector('[data-testid=role-select]').onchange=async e=>{await api('/workspaces/'+workspace.slug+'/members/'+m.user_id,{method:'PATCH',body:JSON.stringify({role:e.target.value})})};box.append(r)})
  }
  $('[data-testid=settings-tab-members]').onclick=()=>{$('[data-testid=settings-pane-members]').style.display='block';$('[data-testid=settings-pane-invitations]').style.display='none';renderMembers()};
  $('[data-testid=settings-tab-invitations]').onclick=async()=>{const pane=$('[data-testid=settings-pane-invitations]');pane.style.display='block';$('[data-testid=settings-pane-members]').style.display='none';try{const d=await api('/workspaces/'+workspace.slug+'/invitations');$('[data-testid=invitation-code]').textContent=(d.invitations||[])[0]?.code||''}catch{}};
  $('[data-testid=create-invitation-btn]').onclick=()=>{$('[data-testid=create-invitation-form]').style.display='block'};
  $('[data-testid=create-invitation-form]').onsubmit=async e=>{e.preventDefault();try{const d=await api('/workspaces/'+workspace.slug+'/invitations',{method:'POST',body:'{}'});$('[data-testid=invitation-code]').textContent=d.invitation.code}catch(x){formError(e.target,x.message)}};
  if(token)boot();
})();

(() => {
  const $ = s => document.querySelector(s);
  const token = () => localStorage.getItem('huddle.token');
  const state = { workspace:null, channel:null, ws:null, messages:[] };
  const api = async (path, opts={}) => {
    const o = {...opts, headers:{...(opts.headers||{})}};
    if (token()) o.headers.Authorization = 'Bearer ' + token();
    if (o.body && typeof o.body !== 'string') {
      o.headers['Content-Type']='application/json';
      o.body=JSON.stringify(o.body);
    }
    return fetch('/api'+path,o);
  };
  const json = async r => { try{return await r.json()}catch{return {}} };
  const authForm = $('[data-testid="auth-form"]');
  const authSubmit = $('[data-testid="auth-submit"]');
  const authToggle = $('[data-testid="auth-toggle"]');
  const authError = authForm.querySelector('[role="alert"]') || (() => {
    const x=document.createElement('div'); x.className='error'; x.setAttribute('role','alert'); authForm.append(x); return x;
  })();
  let mode='register';
  function setMode(m) {
    mode=m; authForm.dataset.mode=m;
    authSubmit.textContent=m==='register'?'Sign up':'Sign in';
    authToggle.textContent=m==='register'?'Log in':'Sign up';
    authError.textContent='';
  }
  function showAuth() {
    $('#auth-modal').hidden=!!token();
    if (!token()) { setMode('register'); $('[data-testid="current-user"]').textContent=''; }
  }
  function renderMessages() {
    const box=$('#message-list'); box.innerHTML='';
    if(!state.messages.length){const e=document.createElement('div');e.className='empty';e.textContent='No messages yet. Say hello!';box.append(e);return}
    state.messages.slice().reverse().forEach(m=>{
      const e=document.createElement('div');e.className='message';e.dataset.testid='message';e.dataset.messageId=m.id;
      const av=document.createElement('span');av.dataset.testid='message-avatar';av.className='avatar';av.textContent=((m.author&& (m.author.display_name||m.author.username))||'U')[0].toUpperCase();
      const au=document.createElement('span');au.dataset.testid='message-author';au.textContent=(m.author&&(m.author.display_name||m.author.username))||'User';
      const tm=document.createElement('span');tm.dataset.testid='message-time';tm.textContent=new Date(m.created_at).toLocaleTimeString([], {hour:'numeric',minute:'2-digit'});
      const body=document.createElement('div');body.dataset.testid='message-body';body.textContent=m.body;
      if(m.edited_at){const ed=document.createElement('span');ed.dataset.testid='edited-indicator';ed.textContent=' (edited)';body.append(ed)}
      const tools=document.createElement('div');tools.className='message-tools';
      const edit=document.createElement('button');edit.dataset.testid='edit-message-btn';edit.textContent='Edit';edit.onclick=()=>editMessage(e,m);
      const del=document.createElement('button');del.dataset.testid='delete-message-btn';del.textContent='Delete';del.onclick=async()=>{const r=await api('/messages/'+m.id,{method:'DELETE'});if(r.ok){state.messages=state.messages.filter(x=>x.id!==m.id);renderMessages()}};
      const count=document.createElement('span');count.dataset.testid='reply-count';count.textContent=m.reply_count?(m.reply_count+' '+(m.reply_count===1?'reply':'replies')):'';count.hidden=!m.reply_count; const thread=document.createElement('button');thread.dataset.testid='open-thread-btn';thread.textContent='Thread';thread.onclick=()=>openThread(m);
      const react=document.createElement('button');react.dataset.testid='reaction-button';react.textContent='😀';react.onclick=()=>picker(e,m);
      tools.append(edit,del,thread,react);
      const rs=document.createElement('div');(m.reactions||[]).forEach(x=>chip(rs,m,x));
      e.append(av,au,tm,body,count,tools,rs);box.append(e);
    });
  }
  function editMessage(row,m){
    let input=row.querySelector('[data-testid="edit-message-input"]');
    const body=row.querySelector('[data-testid="message-body"]');
    if(!input){
      input=document.createElement('input');
      input.dataset.testid='edit-message-input';
      input.value=m.body;
      input.style.display='block';
      body.style.display='none';
      body.parentNode.insertBefore(input,body);
    } else { input.style.display='block'; body.style.display='none'; input.focus(); }
    input.focus(); input.select();
    input.onkeydown=async ev=>{
      if(ev.key==='Escape'){renderMessages();return}
      if(ev.key==='Enter'){
        const r=await api('/messages/'+m.id,{method:'PATCH',body:{body:input.value}});
        if(r.ok){const x=await json(r);const i=state.messages.findIndex(v=>v.id===m.id);if(i>=0)state.messages[i]=x.message;renderMessages()}
      }
    };
  }
  function picker(row,m){
    let p=row.querySelector('[data-testid="emoji-picker"]');if(p){p.remove();return}
    p=document.createElement('div');p.dataset.testid='emoji-picker';['😀','👍','❤️','🎉','😂','🚀','👀','✅'].forEach(em=>{const b=document.createElement('button');b.dataset.testid='emoji-option';b.textContent=em;b.onclick=async()=>{const r=await api('/messages/'+m.id+'/reactions',{method:'POST',body:{emoji:em}});if(r.ok){const x=await json(r);m.reactions=x.reactions;renderMessages()}};p.append(b)});row.append(p);
  }
  function chip(box,m,x){
    const c=document.createElement('button');c.dataset.testid='reaction-chip';c.textContent=x.emoji+' '+x.count;
    c.onclick=async()=>{const r=await api('/messages/'+m.id+'/reactions/'+encodeURIComponent(x.emoji),{method:'DELETE'});if(r.ok){const z=await json(r);m.reactions=z.reactions;renderMessages()}};
    box.append(c);
  }
  async function openThread(m){
    const panel=$('[data-testid="thread-panel"]');panel.hidden=false;panel.dataset.parentId=m.id;
    const tm=await api('/messages/'+m.id+'/replies');const x=await json(tm);
    let area=$('#thread-messages');area.innerHTML='<div class="message"><b>'+((m.author&&m.author.display_name)||'User')+'</b><div>'+m.body+'</div></div>';
    (x.replies||[]).forEach(r=>{const d=document.createElement('div');d.className='message';d.textContent=((r.author&&r.author.display_name)||'User')+': '+r.body;area.append(d)});
    $('[data-testid="thread-send"]').onclick=async ev=>{ev.preventDefault();const i=$('[data-testid="thread-input"]');if(!i.value.trim())return;const r=await api('/channels/'+state.channel.id+'/messages',{method:'POST',body:{body:i.value,parent_id:m.id}});if(r.ok){i.value='';openThread(m);const q=state.messages.find(v=>v.id===m.id);if(q)q.reply_count=(q.reply_count||0)+1;renderMessages()}};
    $('[data-testid="close-thread"]').onclick=()=>panel.hidden=true;
  }
  async function openChannel(ch) {
    state.channel=ch; $('[data-testid="channel-title"]').textContent='#'+ch.name; $('[data-testid="channel-topic"]').textContent=ch.topic||'';
    const r=await api('/channels/'+ch.id+'/messages'); if(!r.ok)return;
    state.messages=(await json(r)).messages||[]; renderMessages(); connectWS();
  }
  async function load() {
    const me=await api('/auth/me');
    if(!me.ok){localStorage.removeItem('huddle.token'); showAuth(); return}
    const mu=await json(me); $('[data-testid="current-user"]').textContent=mu.user.username;
    const r=await api('/workspaces'); if(!r.ok)return;
    const x=await json(r); state.workspace=(x.workspaces||[])[0];
    if(!state.workspace){
      const empty=$('[data-testid="empty-state-create-workspace"]');
      empty.hidden=false;
      if(createWs) createWs.hidden=false;
      if(joinWs) joinWs.hidden=false;
      empty.onclick=async()=>{
        const me=await api('/auth/me'); const mx=await json(me);
        const base=((mx.user&&mx.user.username)||'my-team').toLowerCase().replace(/[^a-z0-9-]/g,'-').slice(0,24);
        const cr=await api('/workspaces',{method:'POST',body:{slug:base.length>=2?base:'my-team',name:(mx.user&&mx.user.display_name?mx.user.display_name+' workspace':'My workspace')}});
        if(cr.ok) load(); else { const er=document.createElement('div'); er.setAttribute('role','alert'); er.textContent='Unable to create workspace'; empty.parentNode.append(er); }
      };
      return;
    }
    $('[data-testid="empty-state-create-workspace"]').hidden=true;
    $('[data-testid="workspace-header"]').textContent=state.workspace.name;
    const wr=await api('/workspaces/'+state.workspace.slug); const d=await json(wr);
    const list=$('[data-testid="channel-list"]'); list.innerHTML='';
    (d.channels||[]).forEach(ch=>{
      const e=document.createElement('div'); e.className='channel-entry'; e.dataset.testid='channel-entry';
      e.dataset.channelId=ch.id; e.dataset.channelName=ch.name; e.textContent='#'+ch.name;
      e.onclick=()=>openChannel(ch); list.append(e);
    });
    if(d.channels&&d.channels[0]) openChannel(d.channels[0]);
  }
  function connectWS() {
    if(!state.channel||!token())return;
    if(state.ws)try{state.ws.close()}catch{}
    const proto=location.protocol==='https:'?'wss:':'ws:';
    state.ws=new WebSocket(proto+'//'+location.host+'/api/ws?token='+encodeURIComponent(token()));
    state.ws.onopen=()=>state.ws.send(JSON.stringify({type:'subscribe',channel_id:state.channel.id}));
    state.ws.onmessage=ev=>{
      let x; try{x=JSON.parse(ev.data)}catch{return}
      if(x.channel_id!==state.channel.id)return;
      if(x.type==='message.created'||x.type==='message.reply') {
        const m=x.message||x; if(!state.messages.some(v=>v.id===m.id)){state.messages.unshift(m);renderMessages()}
      } else if(x.type==='message.updated') {
        const m=x.message; const i=state.messages.findIndex(v=>v.id===m.id); if(i>=0){state.messages[i]=m;renderMessages()}
      } else if(x.type==='reaction.added'||x.type==='reaction.removed') { const m=state.messages.find(v=>v.id===x.message_id); if(m){openChannel(state.channel)}
      } else if(x.type==='message.deleted') { state.messages=state.messages.filter(v=>v.id!==x.message_id); renderMessages(); }
    };
  }
  authToggle.onclick=()=>setMode(mode==='register'?'login':'register');
  authForm.onsubmit=async ev=>{
    ev.preventDefault(); authError.textContent='';
    const f=new FormData(authForm), username=String(f.get('username')||''), password=String(f.get('password')||'');
    const r=await fetch('/api/auth/'+(mode==='register'?'register':'login'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username,password,display_name:f.get('display_name')||undefined})});
    const x=await json(r); if(!r.ok){authError.textContent=x.error||'Unable to continue';return}
    localStorage.setItem('huddle.token',x.token); if(x.user) $('[data-testid="current-user"]').textContent=x.user.username; showAuth(); load();
  };
  $('[data-testid="logout-btn"]').onclick=()=>{if(state.ws)state.ws.close();localStorage.removeItem('huddle.token');showAuth()};
  $('#message-form').onsubmit=async ev=>{
    ev.preventDefault(); const input=$('#message-input'); const body=input.value;
    if(!state.channel||!body.trim())return;
    const r=await api('/channels/'+state.channel.id+'/messages',{method:'POST',body:{body}});
    if(r.ok){const x=await json(r);if(x.message&&!state.messages.some(m=>m.id===x.message.id)){state.messages.unshift(x.message);renderMessages()} input.value='';}
  };
  function alertIn(form,text){
    let a=form.querySelector('[role="alert"]');
    if(!a){a=document.createElement('div');a.setAttribute('role','alert');form.append(a)}
    a.textContent=text||''; a.hidden=!text;
  }
  const createWs=$('[data-testid="workspace-create-form"]'), joinWs=$('[data-testid="join-workspace-form"]');
  const emptyCreate=$('[data-testid="empty-state-create-workspace"]');
  if(createWs) createWs.onsubmit=async ev=>{
    ev.preventDefault(); const f=new FormData(createWs);
    const r=await api('/workspaces',{method:'POST',body:{name:f.get('name'),slug:f.get('slug')}}); const x=await json(r);
    if(!r.ok){alertIn(createWs,x.error||'Unable to create workspace');return}
    createWs.hidden=true;joinWs.hidden=true;load();
  };
  if(joinWs) joinWs.onsubmit=async ev=>{
    ev.preventDefault(); const f=new FormData(joinWs), code=f.get('code');
    const r=await api('/invitations/'+encodeURIComponent(code)+'/accept',{method:'POST'}); const x=await json(r);
    if(!r.ok){const er=$('[data-testid="join-workspace-error"]');er.textContent=x.error||'Invalid invitation';er.hidden=false;return}
    joinWs.hidden=true;createWs.hidden=true;load();
  };
  if(emptyCreate) emptyCreate.onclick=()=>{createWs.hidden=false;joinWs.hidden=false};
  const newChannel=$('[data-testid="new-channel-btn"]'), channelModal=$('#create-channel-modal'), channelForm=$('[data-testid="create-channel-form"]');
  if(newChannel)newChannel.onclick=()=>channelModal.hidden=false;
  $('[data-testid="create-channel-cancel"]').onclick=()=>channelModal.hidden=true;
  channelForm.onsubmit=async ev=>{
    ev.preventDefault();const f=new FormData(channelForm);
    if(!state.workspace){const rr=await api('/workspaces');const xx=await json(rr);state.workspace=(xx.workspaces||[])[0]}
    if(!state.workspace){alertIn(channelForm,'Create a workspace first');return}
    const r=await api('/workspaces/'+state.workspace.slug+'/channels',{method:'POST',body:{name:f.get('name'),is_private:$('#create-channel-private').checked}});
    const x=await json(r);if(!r.ok){alertIn(channelForm,x.error||'Unable to create channel');return}
    channelModal.hidden=true;alertIn(channelForm,'');await load();
    const e=[...document.querySelectorAll('[data-testid="channel-entry"]')].find(v=>v.dataset.channelName===f.get('name'));if(e)e.click();
  };
  const csm=$('#channel-settings-modal');
  $('[data-testid="channel-settings-btn"]').onclick=()=>{if(state.channel)csm.hidden=false};
  $('[data-testid="channel-settings-close"]').onclick=()=>csm.hidden=true;
  $('[data-testid="channel-topic-submit"]').onclick=async()=>{
    if(!state.channel)return;const topic=$('[data-testid="channel-topic-input"]').value;
    const r=await api('/channels/'+state.channel.id,{method:'PATCH',body:{topic}});
    if(r.ok){$('[data-testid="channel-topic"]').textContent=topic;state.channel.topic=topic}
  };
  $('[data-testid="archive-channel-btn"]').onclick=async()=>{if(state.channel)await api('/channels/'+state.channel.id+'/archive',{method:'POST'})};
  $('[data-testid="unarchive-channel-btn"]').onclick=async()=>{if(state.channel)await api('/channels/'+state.channel.id+'/unarchive',{method:'POST'})};
  const wsm=$('#workspace-settings-modal');
  $('[data-testid="workspace-settings-btn"]').onclick=async()=>{
    wsm.hidden=false;const r=await api('/workspaces/'+state.workspace.slug+'/members');const x=await json(r);
    const pane=$('[data-testid="settings-pane-members"]');pane.innerHTML='';
    (x.members||[]).forEach(m=>{const row=document.createElement('div');row.dataset.testid='member-row';row.innerHTML='<span data-testid="role-badge">'+m.role+'</span><select data-testid="role-select"><option>owner</option><option>admin</option><option>member</option><option>guest</option></select>';pane.append(row)});
  };
  $('[data-testid="workspace-settings-close"]').onclick=()=>wsm.hidden=true;
  $('[data-testid="settings-tab-members"]').onclick=()=>{$('[data-testid="settings-pane-members"]').hidden=false;$('[data-testid="settings-pane-invitations"]').hidden=true};
  $('[data-testid="settings-tab-general"]').onclick=()=>{$('[data-testid="settings-pane-general"]').hidden=false;$('[data-testid="settings-pane-members"]').hidden=true;$('[data-testid="settings-pane-invitations"]').hidden=true};
  $('[data-testid="settings-tab-invitations"]').onclick=()=>{$('[data-testid="settings-pane-invitations"]').hidden=false;$('[data-testid="settings-pane-members"]').hidden=true;$('[data-testid="settings-pane-general"]').hidden=true};
  $('[data-testid="create-invitation-btn"]').onclick=async()=>{$('[data-testid="create-invitation-form"]').hidden=false};
  $('[data-testid="create-invitation-form"]').onsubmit=async ev=>{
    ev.preventDefault();const r=await api('/workspaces/'+state.workspace.slug+'/invitations',{method:'POST',body:{}});
    const x=await json(r);
    if(r.ok){
      const z=$('[data-testid="invitation-code"]');
      z.textContent=(x.invitation&&x.invitation.code)||x.code||'';
      z.hidden=false;
    } else {
      alertIn($('[data-testid="create-invitation-form"]'),x.error||'Unable to create invitation');
    }
  };
  const q=new URLSearchParams(location.search); if(q.get('token'))localStorage.setItem('huddle.token',q.get('token'));
  setMode('register'); showAuth(); if(token())load();
})();

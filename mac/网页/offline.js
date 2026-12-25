// 老师在无网教室点名、写上课内容。重连后逐条决定是否入账。先看到待核对数和课程时间。
window.codaOffline=(ui,api,refresh)=>{
 const {list,box,row,node,button,modal,sheet,field}=ui;
 const top=box('cgroup disconnected');
 list.before(top);
 const p=t=>node('p','',t);
 let me,space,away=false;
 const device='coda.offline.device';
 const get=k=>JSON.parse(localStorage.getItem(k)||'null');
 const put=(k,v)=>localStorage.setItem(k,JSON.stringify(v));
 const keys=prefix=>Object.keys(localStorage).filter(k=>k.startsWith(prefix));
 const jobs=()=>me?keys(space+'job.').map(get).filter(Boolean).sort((a,b)=>a.at-b.at):[];
 const isNote=j=>j.kind==='note';
 const labels={lesson:'上课',leave:'请假',noshow:'旷课',note:'上课内容'};
 const title=j=>j.student+' · '+labels[j.kind];
 const when=j=>j.date+' '+j.time+(isNote(j)?'':' · '+j.units+' 节');
 function paint(){
  top.replaceChildren();
  const todo=jobs();
  if(away)top.append(row('离线 · 上次课表',reconnect,'重新连接'));
  if(todo.length)top.append(row('待核对',show,todo.length+' 条'));
  top.hidden=!top.childElementCount;
 }
 function reset(){
  keys('coda.offline.').filter(k=>k.includes('.day.')).forEach(k=>localStorage.removeItem(k));
  localStorage.removeItem(device);
 }
 function bind(user){
  me=user;space='coda.offline.'+me.instance+'.'+me.no+'.';
  if(!away)try{put(device,{user,at:Date.now()})}catch{}
  paint();
 }
 function recover(){
  const saved=get(device);
  if(!saved||Date.now()-saved.at>7*86400000)return;
  away=true;bind(saved.user);
  return me;
 }
 function remember(data,date){
  if(!me||!data.sessions||!get(device))return;
  try{
   const prefix=space+'day.';
   for(const k of keys(prefix))if(Date.now()-get(k).at>7*86400000)localStorage.removeItem(k);
   put(prefix+date,{at:Date.now(),sessions:data.sessions.map(x=>{
    const {student,time,course,units,teacher,status,tx,name}=x;
    return {student,date,time,course,units,teacher,status,tx,name};
   })});
  }catch{top.hidden=false;top.replaceChildren(p('本机空间不足，未缓存课表'))}
 }
 function day(date){
  const data=get(space+'day.'+date);
  if(!data||Date.now()-data.at>7*86400000)throw Error('这天没有缓存，请联网获取课表');
  return data;
 }
 function latest(){return keys(space+'day.').map(get).sort((a,b)=>b.at-a.at).find(d=>d.sessions.length)?.sessions[0].date}
 function pending(x,note){
  return jobs().find(j=>isNote(j)===note&&j.date===x.date&&j.student===x.student&&(note||j.course===x.course&&j.time===x.time));
 }
 function add(x,kind,body,client_id=crypto.randomUUID()){
  const {student,date,time,teacher,course,units}=x;
  const old=pending(x,kind==='note');
  if(old&&kind!=='note')throw Error('这节课已经在待核对里');
  if(kind==='note'&&!body.trim())throw Error('请先写上课内容');
  const id=old?.id||space+'job.'+client_id;
  try{put(id,{id,at:Date.now(),student,date,time,course,teacher,units,kind,client_id,body})}
  catch{throw Error('设备存储不足，未保存，请先复制文字')}
  paint();
 }
 function lesson(x){
  const saved=pending(x,true),marked=pending(x,false);
  const n=field('上课内容','textarea',saved?.body||'');
  n.el.rows=4;
  const save=button('保存到本机',()=>{add(x,'note',n.value);sheet.close()});
  const choices=x.tx.length||marked?[p(marked?'待核对 · '+labels[marked.kind]:x.status)]:
   [box('options',...['lesson','leave','noshow'].filter(k=>x.date<=new Date(Date.now()+28800000).toISOString().slice(0,10)||k==='leave')
    .map(k=>button(labels[k],()=>{
     if(!confirm('将'+x.student+'的「'+labels[k]+'」保存到本机？'))return;
     if(n.value.trim())add(x,'note',n.value);
     add(x,k);sheet.close();
    })))];
  modal(x.student,p(x.date+' '+x.time+' · 离线'),...me.role==='view'?[p(x.status||'只能看')]:[...choices,n.wrap,save]);
 }
 function show(){
  const all=jobs();
  if(!all.length){sheet.close();return}
  modal('待核对',box('cgroup',...all.map(j=>row(title(j),()=>review(j),away?'本机':'核对',when(j)))));
 }
 function remove(j){
  if(get(j.id)?.at!==j.at)throw Error('本机记录已变化，请重新核对');
  localStorage.removeItem(j.id);paint();show();
 }
 async function review(j){
  const discard=button('移除本机记录',()=>{if(confirm('只移除本机待核对记录？'))remove(j)},'warn');
  const intro=[p(when(j)),...(isNote(j)?[p(j.body)]:[])];
  if(away)return modal(title(j),...intro,p('已存到本机，连回课达后再核对'),button('返回待核对',show));
  modal(title(j),...intro,p('正在核对…'));
  const {student,date,time,course,units,teacher,kind,client_id}=j;
  const records=()=>api('records?'+new URLSearchParams({student,date}));
  const current=()=>api('today?date='+date);
  const slot=d=>d.sessions.find(x=>x.course===course&&x.student===student&&x.time===time&&x.units===units&&x.teacher===teacher);
  const live=slot(await current());
  if(!sheet.open)return;
  const conflict=msg=>modal(title(j),...intro,p(msg),discard);
  if(!live)return conflict('课表已变，请先核对这节课');
  let submit,details;
  if(isNote(j)){
   const prev=(await records()).at(-1)?.text||'';
   if(prev===j.body||prev.endsWith('\n'+j.body))return conflict('课达已有相同内容');
   const body=prev?prev+'\n'+j.body:j.body;
   details=prev?'已有内容将保留，新内容追加到末尾。原文：'+prev:'课达还没有上课内容';
   submit=async()=>{
    const r=await api('records/set',{student,date,body,expected:prev});
    if(r.text!==body||(await records()).at(-1)?.text!==body)throw Error('未核实上课内容，请稍后再查');
   };
  }else{
   if(live.tx.length)return conflict('当天已有记录，请核对流水，未再次扣课');
   const balance=await api('hours/balance?'+new URLSearchParams({student}));
   details='当前余额 '+(balance.remaining??'未设置')+' · 本节还没记';
   submit=async()=>{
    const fresh=slot(await current());
    if(!fresh||fresh.tx.length)throw Error('课程或流水已变，请重新核对');
    const r=await api('hours/record',{student,date,time,course,teacher,kind,units,client_id});
    const updated=slot(await current());
    if(!updated?.tx.some(t=>t.id===r.id))throw Error('请核对流水，未能确认回执');
   };
  }
  if(sheet.open)modal(title(j),...intro,p(details),button(isNote(j)?'确认上传':'确认记'+labels[kind],async()=>{
   if(get(j.id)?.at!==j.at)throw Error('本机记录已变化，请重新核对');
   await submit();remove(j);ui.invalidate(true);await refresh();
  },'primary'),discard);
 }
 function disconnect(){away=true;paint()}
 async function reconnect(){
  if(!me)return;
  let status;
  try{status=await api('status')}catch{disconnect();return}
  if(status.phone!==me.no||status.instance!==me.instance){location.reload();return}
  away=false;paint();ui.invalidate();if(!sheet.open)await refresh();
 }
 window.addEventListener('online',reconnect);
 window.addEventListener('offline',disconnect);
 window.addEventListener('storage',()=>paint());
 setInterval(()=>{if(away&&!document.hidden&&navigator.onLine)reconnect()},30000);
 paint();
 return {bind,recover,remember,day,latest,lesson,disconnect,reset,add,show,get away(){return away}};
};
if('serviceWorker' in navigator)navigator.serviceWorker.register('/offline-sw.js').catch(()=>{});

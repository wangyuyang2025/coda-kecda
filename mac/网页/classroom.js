(() => {
'use strict';
const app=document.getElementById('workspace');let view=app.dataset.view;
window.CODA_NO_LANG_TOGGLE=true;
const pages=[
 ['today','/','今天','M3 5h18v16H3z M7 3v4m10-4v4M3 10h18M8 14h2m4 0h2m-8 3h2m4 0h2'],
 ['week','/week','课程','M3 4h18v16H3z M3 9h18M8 9v11M3 14h18'],
 ['hours','/hours','课时','M5 3h14M5 21h14M7 3v4l5 5-5 5v4m10 0v-4l-5-5 5-5V3'],
 ['admin','/admin','教务','M10 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M21 8a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M1 20v-1a5.5 5.5 0 0 1 11 0v1zM12 20v-1a5.5 5.5 0 0 1 11 0v1z']
];
const node=(tag,cls='',value='')=>{
 const x=document.createElement(tag); x.className=cls;x.textContent=value;return x;
};
function box(cls,...kids){const x=node('div',cls);x.append(...kids);return x}
const sheet=node('dialog'), nav=app.querySelector('nav'), tools=box('ctools'), list=box('clist');
app.append(nav,tools,list,sheet);
const error=()=>sheet.open?sheet.querySelector('.error'):app.querySelector('.error');
function report(e){const x=error();if(x)x.textContent=e.message;else alert(e.message)}
function button(title,fn,cls=''){
 const x=node('button',cls,title);x.type='button';
 x.onclick=async()=>{if(x.disabled)return;x.disabled=true;try{await fn()}catch(e){report(e)}finally{x.disabled=false}};
 return x;
}
function link(name,url){const a=node('a','',name);a.href=url;return a}
for(const [id,url,title,path] of pages){
 const a=link('',url);
 a.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="'+path+'"/></svg>';
 a.append(title);if(view===id){a.setAttribute('aria-current','page');document.title=title+' · 课达'}
 nav.append(a);
}
function row(title,action,hint='',subtitle='',color=''){
 const x=typeof action==='string'?link('',action):button('',action);
 x.className='crow';
 if(color){const dot=node('span','dot');dot.style.background=color;x.append(dot)}
 const text=node('span','ctext');
 if(subtitle)text.append(node('small','',subtitle));
 text.append(title);x.append(text);
 if(hint)x.append(node('small','',hint));
 return x;
}
function group(title,rows){
 if(!rows.length)return;
 if(title)list.append(node('h2','',title));
 list.append(box('cgroup',...rows));
}
let busy=0, dirty=false;
function leave(){
 if(busy){report(Error('正在保存或上传，请稍候'));return false}
 if(dirty&&!confirm('放弃未保存的上课内容？'))return false;
 dirty=false;sheet.close();return true;
}
sheet.oncancel=e=>{e.preventDefault();leave()};
window.addEventListener('beforeunload',e=>{if(busy||dirty){e.preventDefault();e.returnValue=''}});
function modal(title,...items){
 const minimize=title==='上传队列';
 const close=button(minimize?'收起':'×',leave,minimize?'minimize':'');close.ariaLabel=minimize?'收起上传队列':'关闭';
 const err=box('error');err.setAttribute('role','alert');
 sheet.replaceChildren(box('ctools',node('h1','',title),close),...items,err);
 if(!sheet.open)sheet.showModal();sheet.scrollTop=0;
}
async function api(path,body){
 if(body&&path!=='mobile/upload')invalidate(true);
 const r=await fetch('/api/'+path,body?{method:'POST',headers:{'Content-Type':'application/json','X-Local-Token':window.CODA_KEY},body:JSON.stringify(body)}:{cache:'no-store'});
 const j=await r.json().catch(()=>({error:'连接中断，请检查网络'}));
 if(!r.ok||j.error)throw Error(j.error||'读取失败，请刷新');
 if(body&&path!=='mobile/upload')invalidate(true);
 return j;
}
function field(title,type,value='',options=[]){
 const el=node(type==='select'?'select':type==='textarea'?'textarea':'input');
 if(el.tagName==='INPUT')el.type=type;
 for(const [v,label] of options)el.add(new Option(label,v));
 el.value=value;
 const wrap=node('label','',title);wrap.append(el);
 return {wrap,el,get value(){return el.value}};
}
// 老师在教务里把课达放到桌面。先用浏览器提供的安装入口。已独立运行时不再提示。
let installer;
window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();installer=e});
window.addEventListener('appinstalled',()=>{
 installer=null;
 document.querySelectorAll('[data-install]').forEach(x=>x.remove());
});
function installation(){
 if(navigator.standalone||matchMedia('(display-mode: standalone)').matches)return [];
 const ios=/iPhone|iPad|iPod/.test(navigator.userAgent)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
 const title=ios?'添加到主屏幕':'安装课达';
 const action=row(title,async()=>{
  if(installer){
   const event=installer;installer=null;
   await event.prompt();
   if((await event.userChoice).outcome==='accepted')action.remove();
   return;
  }
  const help=ios?'用 Safari 打开课达，点分享，选择「添加到主屏幕」。':
   /Android/.test(navigator.userAgent)?'打开浏览器菜单，选择「安装应用」或「添加到主屏幕」。':
   '在 Chrome 或 Edge 中打开课达，点地址栏的安装图标。使用 Safari 时，在「文件」里选「添加到程序坞」。';
  modal(title,node('p','',help),node('p','','安装后若提示配对，请在新窗口申请授权。'));
 });
 action.dataset.install='';
 return [action];
}
const search=node('input');search.type='search';search.placeholder='找学生';search.ariaLabel='找学生';
// 四个标签共用一个文档和上传队列。只复用当前窗口内的短期列表，不存储学生数据到磁盘。
const reads=new Map(), ttl=12000, tabState=new Map();
const changes=typeof BroadcastChannel==='function'?new BroadcastChannel('coda-web-changes'):null;
let reloadTab,ledgerAt=0,ledgerLoad,epoch=0;
function invalidate(broadcast=false){
 reads.clear();ledgerAt=0;epoch++;
 if(broadcast)changes?.postMessage('changed');
}
function cached(key,request){
 const current=reads.get(key);
 if(current&&current.until>performance.now())return current.result;
 if(reads.size>=24)reads.delete(reads.keys().next().value);
 const item={until:performance.now()+ttl};
 item.result=request().catch(e=>{if(reads.get(key)===item)reads.delete(key);throw e});
 reads.set(key,item);
 return item.result;
}
function reloadIfReady(){
 if(!document.hidden&&!document.querySelector('dialog[open]')&&!busy&&!dirty)reloadTab?.();
}
if(changes)changes.onmessage=()=>{invalidate();reloadIfReady()};
window.addEventListener('pageshow',e=>{if(e.persisted){invalidate();reloadIfReady()}});
document.addEventListener('visibilitychange',()=>{
 invalidate();
 if(!window.nativeClassroom)reloadIfReady();
});
const pending=box('cgroup');
pending.hidden=true;
list.before(pending);
function onCount(open){
 return n=>{
  pending.replaceChildren(...n?[row('待上传',open,n+' 份')]:[]);
  pending.hidden=!n;
 };
}
function tabs(render){
 reloadTab=()=>render(view,true);
 let turn=0;
 async function visit(page,push){
  const [next,path,title]=page;
  if((busy||dirty||sheet.open)&&!leave()){
   if(!push)history.pushState(null,'',pages.find(p=>p[0]===view)[1]);
   return;
  }
  const same=next===view;
  const id=++turn;
  tabState.set(view,{q:search.value,top:scrollY});
  if(push&&!same)history.pushState(null,'',path);
  const state=tabState.get(next);
  app.dataset.view=view=next;
  document.title=title+' · 课达';
  for(const a of nav.querySelectorAll('a')){
   if(a.pathname===path)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');
  }
  if(same)invalidate();
  search.remove();search.oninput=null;search.value=state?.q||'';
  tools.replaceChildren();list.replaceChildren();
  await render(next,same);
  if(id===turn)window.scrollTo(0,state?.top||0);
 }
 nav.addEventListener('click',e=>{
  const a=e.target.closest('a');
  if(!a||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
  const page=pages.find(p=>p[1]===a.pathname);
  if(page){e.preventDefault();visit(page,true).catch(report)}
 });
 window.addEventListener('popstate',()=>{
  const page=pages.find(p=>p[1]===location.pathname);
  if(page)visit(page,false).catch(report);
 });
}
if(window.nativeClassroom){
 window.nativeClassroom({app,view,tabs,invalidate,cached,onCount,node,box,sheet,nav,tools,list,report,button,link,row,group,modal,installation,field,search,leave,
  dirty:v=>{dirty=v},busy:v=>{busy+=v}}).catch(report);
 return;
}
const uploads=window.uploadQueue({me:{no:'beta'},ui:{node,modal,button,box,report},transport:upload,onCount:onCount(()=>uploads.show())});
async function roster(){
 const admin=view==='admin';
 const add=button('＋ 报名',()=>document.getElementById('enrollbtn').click());
 tools.replaceChildren(node('h1','',admin?'教务':'课时'),box('cluster',admin?add:link('课时管理','/lesson')));
 list.before(search);
 window.paintRoster=(ledger,missing)=>{
  if(view!=='hours'&&view!=='admin')return;
  list.replaceChildren();
  if(!ledger){list.append(row('无法读取账本，点此重试',load));return}
  const q=search.value.trim(), students=ledger.students.filter(s=>s.name.includes(q));
  const active=students.filter(s=>!s.paused),paused=students.filter(s=>s.paused);
  const detail=s=>{
   const n=s.name;
   const act=(label,fn,cls='')=>button(label,()=>{sheet.close();return fn(n)},cls);
   const balance='剩 '+s.balance+' 节 · 待补 '+s.green+' 节 · 合计 '+(s.green+s.balance)+' 节';
   modal(n,node('p','',balance),...admin?[
    act('改名',renameStudent),act(s.paused?'恢复上课':'暂停上课',togglePause),
    act('合并学生',openMerge),act('从名单删除',removeStudent,'warn')
   ]:[
    act('缴费',n=>openForm('payment',n),'primary'),act('课包',openPackage),act('流水与撤销',openHistory),
    act('课时单',openStatement),...s.hasOpening?[]:[act('登记起始余额',n=>openForm('opening',n))]
   ]);
  };
  const line=s=>row(s.name,()=>detail(s),admin?'':'剩 '+s.balance);
  if(!admin&&!q){
   const gaps=Object.keys(missing.students||{});
   if(gaps.length)group('',[row('过去没记的课',()=>openGap(gaps[0]),String(missing.total))]);
   group('要续费',active.filter(s=>s.hasOpening&&s.balance<=2).map(line));
   group('请假待补',active.filter(s=>s.green).map(s=>row(s.name,()=>detail(s),'待补 '+s.green)));
  }
  group(admin?'学生':'余额（'+active.length+' 人）',active.map(line));
  group('暂停上课',paused.map(line));
  if(!students.length)list.append(node('p','emptyday',q?'没有找到学生':'还没有学生'));
  if(admin&&!q)group('更多',[row('上传队列',uploads.show),row('课堂随记','/service'),row('日程与通知','/agenda'),row('签课表与课时管理','/lesson'),row('操作日志','/log'),row('工作室设置','/setup'),...installation()]);
 };
 search.oninput=()=>window.paintRoster(data,gaps);
 if(data&&ledgerAt&&performance.now()-ledgerAt<ttl)return window.paintRoster(data,gaps);
 if(!ledgerLoad){
  const stamp=epoch;
  ledgerLoad=load().then(ok=>{if(ok&&epoch===stamp)ledgerAt=performance.now()}).finally(()=>{ledgerLoad=null});
 }
 await ledgerLoad;
}
window.codaLedgerChanged=()=>invalidate(true);
const days=['周一','周二','周三','周四','周五','周六','周日'];
const colors={blue:'#007aff',red:'#ff453a',orange:'#ff9500',green:'#34c759',purple:'#af52de',cyan:'#32ade6',yellow:'#e4b200'};
const teachers=Object.entries(window.LESSON_TEACHERS).filter(([k,v])=>colors[k]&&v);
if(!teachers.length)teachers.push(['blue','老师']);
const addDays=(day,n)=>new Date(Date.parse(day)+86400000*n).toISOString().slice(0,10);
const index=day=>(new Date(day).getUTCDay()+6)%7;
const label=day=>day.slice(5).replace('-','/')+' '+days[index(day)];
let weekView,step;
let day,booking,week,version=0;
const status={lesson:'上课',leave:'请假',noshow:'旷课'};
async function refresh(date){
 const id=++version;
 list.replaceChildren(node('p','','正在读取课表…'));
 try{
  const b=await cached('trials',()=>api('mobile/trials'));
  if(id!==version)return;
  date=date||b.today;
  const path='adjust?week='+addDays(date,-index(date));
  const w=await cached(path,()=>api(path));
  if(id!==version)return;
  day=date;booking=b;week=w;
  const current=weekView?w.week===addDays(b.today,-index(b.today)):day===b.today;
  const title=weekView?(current?'本周课程':'课程'):(current?'今天':label(day));
  const left=weekView?box('cluster',link('固定课表','/courses'),button('＋',()=>modal('新增课程',button('这周加一节',()=>edit()),button('约试听课',()=>edit(null,true))))):box('cluster',button('约试听课',()=>edit(null,true)));
  const prev=button('〈',()=>refresh(addDays(day,-step))),next=button('〉',()=>refresh(addDays(day,step)));
  prev.ariaLabel=weekView?'上一周':'前一天';next.ariaLabel=weekView?'下一周':'后一天';
  tools.replaceChildren(left,node('h1','',title),box('cluster',prev,button(weekView?'本周':'今天',()=>refresh()),next));
  list.replaceChildren();
  const rows=[...w.effective,...w.cancelled.map(r=>({...r,cancel:true}))];
  for(let i=0;i<step;i++){
   const date=weekView?addDays(w.week,i):day;
   const lessons=rows.filter(r=>r.day===days[index(date)]);
   lessons.push(...b.items.filter(t=>t.date===date).map(t=>({...t,trial:true})));
   group(label(date),lessons.sort((a,b)=>a.start.localeCompare(b.start)).map(r=>{
    const hint=r.trial?'试听':r.cancel?'停课':r.studentNames.map(n=>status[w.booked[r.id]?.[n]]||(w.leave[r.id]?.[n]?'已请假':'')).filter(Boolean).join('、');
    const name=r.name+(r.units===2?'　2 节':'');
    const teacher=window.LESSON_TEACHERS[r.teacher]||'';
    return row(r.cancel?node('s','',name):name,()=>r.trial?edit(r,true):weekView||r.cancel?adjust(r):session(r),hint,r.start+'–'+r.end+(teacher?' · '+teacher:''),colors[r.teacher]);
   }));
  }
  if(!list.childElementCount)list.append(node('p','emptyday',weekView?'这周没有课':'这天没有课'));
  for(const warning of w.warnings)list.append(node('p','warn',String(warning)));
 }catch(e){if(id===version)list.replaceChildren(row('读取失败，点此重试',()=>refresh(date),'',e instanceof TypeError?'请检查网络连接':e.message))}
}
async function commit(path,body,date=day){
 if(busy||dirty)throw Error('请先完成上传或保存上课内容');
 busy++;
 try{await api(path,body);sheet.close();await refresh(date)}finally{busy--}
}
function change(r,op){
 const ops=week.ops.filter(o=>!r||(o.course!==r.id&&o.id!==r.id));
 if(op)ops.push(op);
 return commit('adjust/save',{week:week.week,revision:week.revision,ops});
}
function adjust(r){
 const booked=Object.keys(week.booked[r.id]||{}).length;
 const options=[];
 if(!booked){
  if(!r.cancel)options.push(button('这周调课',()=>edit(r)));
  if(!r.cancel&&r.changed!=='add')options.push(button('这周停课',()=>confirm('这周停掉 '+r.name+' 的课？')&&change(r,{id:crypto.randomUUID(),type:'cancel',course:r.id}),'warn'));
  if(r.changed||r.cancel)options.push(button(r.changed==='add'?'取消加课':'恢复原课表',()=>confirm('撤销这节课的调整？')&&change(r)));
 }
 if(!r.cancel)options.push(button('课堂记录',()=>{const date=addDays(week.week,days.indexOf(r.day));session(r,null,date)}));
 modal(r.name,node('p','',r.day+' '+r.start+'–'+r.end),...options);
}
function edit(r=null,trial=false){
 const add=!r||r.changed==='add';
 const name=trial?field('姓名','text',r?.name):field('学生','select',week.roster[0],week.roster.map(n=>[n,n]));
 const date=trial?field('日期','date',r?.date||day):field('星期','select',r?.day||days[index(day)],days.map(n=>[n,n]));
 const start=field('开始','time',r?.start||'16:00'),end=field('结束','time',r?.end||'16:45');
 const teacher=field('老师','select',r?.teacher||teachers[0][0],teachers);
 const units=field('课时','select',r?.units||1,[[1,'1 节'],[2,'2 节']]);
 const note=field('联系方式或备注','textarea',r?.note||'');
 const save=button('存下',()=>{
  const slot={start:start.value,end:end.value};
  if(trial)return commit('mobile/trial',{...slot,id:r?.id,revision:booking.revision,name:name.value,date:date.value,teacher:teacher.value,note:note.value},date.value);
  const op={...slot,day:date.value,id:crypto.randomUUID(),type:add?'add':'move'};
  if(add)Object.assign(op,{id:r?.id||op.id,studentNames:r?.studentNames||[name.value],teacher:teacher.value,units:+units.value,teachers:r?.teachers,dual:r?.dual});
  else op.course=r.id;
  return change(r,op);
 },'primary');
 modal(trial?'约试听课':r?'这周调课':'这周加一节',...trial||!r?[name.wrap]:[],date.wrap,box('times',start.wrap,end.wrap),
  ...trial?[teacher.wrap,note.wrap]:!r?[teacher.wrap,units.wrap]:[],save);
 if(r&&trial)sheet.append(button('取消预约',()=>confirm('取消这节试听？')&&commit('mobile/trial',{revision:booking.revision,id:r.id,cancel:true}),'warn'));
}

async function session(r,who,date=day){
 if(!who&&r.studentNames.length>1){
  modal('选择学生',...r.studentNames.map(n=>button(n,()=>session(r,n,date))));return;
 }
 const student=who||r.studentNames[0], key=date+'|'+student;
 const token={student,course:r.id,week:week.week,by:'手机'};
 const booked=week.booked[r.id]?.[student], marked=!!week.leave[r.id]?.[student];
 const actions=[],time=r.start+'-'+r.end;
 if(booked){
  actions.push(button('撤销「'+status[booked]+'」',async()=>{
   const ledger=await api('ledger');
   const tx=ledger.transactions.find(t=>t.student===student&&t.kind===booked&&!t.voided&&t.date===date&&t.time===time);
   if(!tx)throw Error('记录已变化，请刷新核对');
   if(confirm('撤销 '+student+' '+date+' '+time+' 的'+status[booked]+'记录？'))await commit('ledger/void',{id:tx.id});
  },'warn'));
 }else if(date<=booking.today){
  for(const [kind,title] of Object.entries(status)){
   const impact=kind==='leave'?'转为待补':'扣除';
   actions.push(button(title,()=>confirm(student+' '+time+' 记'+title+'，'+impact+(r.units||1)+' 课时？')&&commit('attend',{...token,kind}),kind==='lesson'?'primary':''));
  }
 }
 if(!booked&&(date>booking.today||marked))actions.push(button(marked?'取消请假标记':'提前请假',()=>commit('leave/set',{...token,on:!marked})));
 const notes=box('notes',node('p','','正在读取上课内容…'));
 modal(student,node('p','',label(date)+' '+r.start+'–'+r.end+' '+(window.LESSON_TEACHERS[r.teacher]||'')),...actions,notes);
 try{
  const inbox=await api('inbox');
  let previous=inbox.texts[key]||'';
  const note=field('上课内容','textarea',previous), msg=node('p');
  note.el.rows=3;note.el.maxLength=20000;
  note.el.oninput=()=>{dirty=note.el.value!==previous;msg.textContent=dirty?'尚未保存':''};
  const save=button('存下',async()=>{
   const text=note.value;
   busy++;
   try{
    await api('inbox/text',{key,text,previous});
    previous=text.trim()?text:'';
    if(note.value===text)note.el.value=previous;
    note.el.oninput();if(!dirty)msg.textContent='已存下';
   }finally{busy--}
  });
  const files=box('files'),pick=node('input');
  pick.type='file';pick.multiple=true;pick.accept='image/*,video/*,audio/*';pick.hidden=true;
  const choose=button('拍照、录像或选择文件',()=>pick.click());
  pick.onchange=async()=>{
   const selected=[...pick.files];pick.value='';
   try{
    busy++;
    for(const file of selected){
     if(!/\.(mov|mp4|m4v|jpe?g|png|heic|heif|m4a|aac|wav)$/i.test(file.name))throw Error('请选择相机原片、MP4 视频或录音');
     await uploads.add(file,{student,date,time:r.start});
    }
    if(!dirty)await uploads.show();
    else msg.textContent='文件已加入上传队列，文字尚未保存';
   }catch(e){report(e)}finally{busy--}
  };
  const media=node('details');
  media.append(node('summary','','照片、视频与录音'),choose,pick);
  notes.replaceChildren(note.wrap,save,msg,media,files);
  for(const f of inbox.items.filter(f=>f.students.includes(student)&&f.date.startsWith(date)&&f.status!=='已移除')){
   const a=link(({photo:'照片',video:'视频',voice:'录音'})[f.kind]||'课堂资料','/api/inbox/file?id='+encodeURIComponent(f.id));
   a.target='_blank';a.rel='noopener';files.append(a);
  }
 }catch(e){notes.replaceChildren(button('重试读取上课内容',()=>session(r,student,date)))}
}
async function upload({file,student,date,time,id},progress){
 const context={student,date,time};
 id=id.replaceAll('-','');
 const size=file.size,ext=file.name.slice(file.name.lastIndexOf('.')).toLowerCase();
 let offset=0;
   while(offset<size){
    const bytes=new Uint8Array(await file.slice(offset,offset+1048576).arrayBuffer());
    const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),n=>n.toString(16).padStart(2,'0')).join('');
    let raw='';
    for(let i=0;i<bytes.length;i+=16384)raw+=String.fromCharCode(...bytes.subarray(i,i+16384));
    let result;
    for(let attempt=0;;attempt++){
     try{result=await api('mobile/upload',{...context,id,ext,size,offset,hash,chunk:btoa(raw)});break}
     catch(e){if(attempt>=2)throw e;await new Promise(resolve=>setTimeout(resolve,1000*(attempt+1)))}
    }
    if(result.offset>size||result.offset===offset||result.done!==(result.offset===size))throw Error('未收到正确回执');
    offset=result.offset;
    progress(Math.floor(offset*100/size)+'%');
   }
}
const dates=new Map();
let last=view;
function show(next){
 version++;
 if(day&&['week','today'].includes(last))dates.set(last,day);
 last=next;
 day=dates.get(next);
 if(next==='admin'||next==='hours')return roster();
 weekView=next==='week';step=weekView?7:1;
 return refresh(day);
}
tabs(show);
show(view);
})();

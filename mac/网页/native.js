// 老师核对学生的课时和缴费。先看余额，再决定记账或撤销。
// 与 SwiftUI 一样使用原生 /v1 的课程、余额和授权，不在浏览器计算余额。
window.nativeClassroom=async ui=>{
 let view=ui.view;
 const {node,box,sheet,nav,tools,list,button,link,row,group,modal,field,search,busy}=ui;
 const days=['周一','周二','周三','周四','周五','周六','周日'];
 const colors={blue:'#007aff',red:'#ff453a',orange:'#ff9500',green:'#34c759',purple:'#af52de',cyan:'#32ade6',yellow:'#e4b200'};
 const teachers=Object.keys(colors).map((v,i)=>[v,['蓝','红','橙','绿','紫','青','黄'][i]+'色老师']);
 const today=()=>new Date(Date.now()+28800000).toISOString().slice(0,10);
 const shift=(d,n)=>new Date(Date.parse(d)+86400000*n).toISOString().slice(0,10);
 const idx=d=>(new Date(d).getUTCDay()+6)%7;
 const monday=d=>shift(d,-idx(d));
 const label=d=>d.slice(5).replace('-','/')+' '+days[idx(d)];
 const para=t=>node('p','',t), cluster=(...els)=>box('cluster',...els);
 const roleText={admin:'管理',desktop:'桌面',full:'能记账',view:'只能看'};
 const uuid=()=>crypto.randomUUID();
 const cookieMode=!!document.querySelector('[data-device-cookie]');
 const codeKey=cookieMode?'coda.web.authorized':'coda.device';
 const token=localStorage.getItem(codeKey);
 let date=today(),lastDay=date,me,write=false,admin=false,queue,serial=0;
 const auth=()=>({'X-Coda-Web':'1',...(token&&!cookieMode?{Authorization:'Bearer '+token}:{})});
 let offline;
 async function api(path,body,extra={}){
  if(body)ui.invalidate(true);
  const controller=typeof AbortController==='function'?new AbortController():null;
  const timer=!body&&controller?setTimeout(()=>controller.abort(),6500):null;
  let res;
  try{res=await fetch('/v1/'+path,{method:body?'POST':'GET',cache:'no-store',signal:controller?.signal,
   headers:{...auth(),'Content-Type':'application/json',...extra},body:body?JSON.stringify(body):undefined});
   if([502,503,504].includes(res.status))throw Error();
  }catch{
   if(token)offline?.disconnect();
   throw Object.assign(Error('暂时连不上课达'),{network:true});
  }finally{if(timer)clearTimeout(timer)}
  if(body)ui.invalidate(true);
  const j=await res.json();
  if(res.status===401&&token){offline?.reset();localStorage.removeItem(codeKey);location.reload();throw Error('授权已失效')}
  if(!res.ok||j.ok===false)throw Error(j.error||'操作未完成，请刷新核对');
  return j.data!==undefined&&Object.keys(j).length===2?j.data:j;
 }
 const read=path=>ui.cached(path,()=>api(path));
 const query=(path,params)=>api(path+'?'+new URLSearchParams(params));
 function register(r){
  if(cookieMode?!r.paired_web:!r.key)throw Error('未取得设备授权');
  localStorage.setItem(codeKey,cookieMode?'yes':r.key);location.reload();
 }
 async function pair(){
  nav.hidden=true;
  const name=field('设备名称','text',innerWidth<600?'我的手机':innerWidth<1100?'我的平板':'我的电脑'),code=field('配对码','text');
  code.el.inputMode='numeric';code.el.maxLength=6;
  const request=button('申请使用',async()=>{
   const req=await api('pair/request',{name:name.value});
   list.replaceChildren(node('h1','','申请码 '+req.code),para('请在管理设备上核对名称和申请码。'),button('返回',()=>location.reload()));
   for(let i=0;i<200;i++){
    await new Promise(resolve=>setTimeout(resolve,3000));
    const r=await api('pair/request/'+encodeURIComponent(req.rid),null,{'X-Pair-Secret':req.secret});
    if(r.status==='approved')return register(r);
    if(r.status!=='waiting')throw Error(r.status==='denied'?'申请未通过':'申请已过期，请重新申请');
   }
   throw Error('申请超时，请重新申请');
  },'primary');
  list.replaceChildren(node('h1','','连上课达'),name.wrap,request,code.wrap,button('使用配对码',async()=>register(await api('pair',{name:name.value,code:code.value}))));
 }
 if(!token)return pair();
 offline=window.codaOffline?.(ui,api,refresh);
 let status;
 try{status=await api('status')}catch(e){
  const saved=e.network&&offline?.recover();
  if(saved){
   status={instance:saved.instance,phone:saved.no,paired:[saved]};
   try{offline.day(date)}catch{date=offline.latest()||date}
  }else{
  if(localStorage.getItem(codeKey))list.replaceChildren(row('连接失败，点此重试',()=>location.reload(),'',e.message));
  return;
 }
 }
 me=status.paired.find(x=>x.no===status.phone);
 if(!me)throw Error('无法确认设备权限');
 if(offline&&status.instance)offline.bind({instance:status.instance,no:me.no,role:me.role});
 write=me.role!=='view';admin=['admin','desktop'].includes(me.role);
 const optional=(...els)=>write?els:[];
 const save=fn=>button('存下',()=>{sheet.querySelector('.error').textContent='';return fn()},'primary');
 function title(t,left=box('spacer'),right=box('spacer')){
  tools.replaceChildren(left,node('h1','',t),right);
 }
 async function commit(path,body,after=refresh){
  if(sheet.getAttribute('aria-busy')==='true')return;
  busy(1);sheet.setAttribute('aria-busy','true');
  try{await api(path,body);await after();sheet.close()}
  finally{sheet.removeAttribute('aria-busy');busy(-1)}
 }
 function confirmAction(text,fn){return button(text,()=>confirm(text+'？')&&fn(),'warn')}
 async function refresh(){
  const s=++serial;
  try{
   if(offline?.away&&view!=='today'){
    tools.replaceChildren(node('h1','','离线'));
    list.replaceChildren(row('查看已缓存的课',()=>nav.querySelector('a').click()));
    return;
   }
   if(view==='today'||view==='week')await schedule(s);
   else if(view==='hours')await hours(s);
   else await office(s);
  }catch(e){if(s===serial)list.replaceChildren(row('读取失败，点此重试',refresh,'',e.message))}
 }
 function jump(n){date=n?shift(date,n):today();return refresh()}
 async function schedule(s){
  const weekly=view==='week',step=weekly?7:1;
  let d;
  try{
   if(offline?.away)throw Object.assign(Error(),{network:true});
   d=structuredClone(await read(weekly?'schedule?week='+monday(date):'today?date='+date));
   if(!weekly)offline?.remember(d,date);
  }catch(e){
   if(!offline||!e.network||weekly)throw e;
   tools.replaceChildren(node('h1','','今天'),cluster(button('〈',()=>jump(-1)),button('今天',()=>jump(0)),button('〉',()=>jump(1))));
   d=offline.day(date);
  }
  if(s!==serial)return;
  const left=weekly?cluster(button('固定课表',fixed),...optional(button('＋',()=>modal('新增',button('这周加一节',()=>editCourse(d)),button('约试听课',()=>trial()))))):write&&!offline?.away?cluster(button('约试听课',()=>trial())):undefined;
  title(weekly?(monday(date)===monday(today())?'本周课程':'课程'):date===today()?'今天':label(date),left,
   cluster(button('〈',()=>jump(-step)),button(weekly?'本周':'今天',()=>jump(0)),button('〉',()=>jump(step))));
  // today 的 tx 是按学生和日期汇总的。同一天有两节时按课程和时间核对，不能撤错。
  if(!weekly&&!offline?.away){
   const repeated=new Set(d.sessions.filter(x=>x.tx.length&&d.sessions.some(y=>y!==x&&y.student===x.student)).map(x=>x.student));
   for(const student of repeated){
    const history=await query('hours/history',{student});
    for(const x of d.sessions.filter(x=>x.student===student)){
     x.tx=x.tx.filter(t=>history.some(h=>h.id===t.id&&!h.voided&&(h.course?h.course===x.course:h.time===x.time)));
     x.status=x.tx.map(t=>t.status).join('/')||'没记';
    }
   }
   if(s!==serial)return;
  }
  list.replaceChildren();
  if(offline?.away&&!d.sessions.length)list.append(para('这天没有缓存的课程'));
  const marks=[];
  if(!weekly&&d.counts?.gaps>0)group('',[row('过去没记的课',async()=>showGaps(await api('gaps')),String(d.counts.gaps))]);
  const lessons=weekly?[...d.courses,...d.base.filter(x=>d.cancelled.some(c=>c.course===x.course)).map(x=>({...x,cancel:true}))]:d.sessions;
  for(let i=0;i<step;i++){
   const dt=weekly?shift(d.week,i):date;
   const slots=lessons.filter(x=>(x.date||shift(d.week,days.indexOf(x.day)))===dt);
   slots.push(...(d.trials||[]).filter(x=>x.date===dt).map(x=>({...x,trial:true})));
   const span=x=>x.time||x.start+'-'+x.end;
   group(label(dt),slots.sort((a,b)=>span(a).localeCompare(span(b))).map(x=>{
    const name=(x.name||x.student||x.students.join('、'))+(x.units===2?'　2 节':'');
    const hint=x.trial?'试听':x.cancel?'停课':weekly?Object.values(x.booked||{}).map(v=>v.status).join('、'):x.status==='没记'?'':x.status;
    const item=row(x.cancel?node('s','',name):name,()=>x.trial?trial(x):weekly?adjust(d,x):session(x),hint,span(x).replace('-','–'),colors[x.teacher]);
    if(!weekly&&!x.trial&&write&&!offline?.away){
     x.classmates=[...new Set([x.student,...lessons.filter(y=>y.course===x.course&&y.date===x.date&&y.time===x.time).map(y=>y.student)])];
     marks.push({x,item});
    }
    return item;
   }));
  }
  if(marks.length)query('prep',{date}).then(({items})=>{
   if(s!==serial)return;
   for(const {x,item} of marks){
    const mine=forLesson(items,x,[x.student]);
    if(mine.length)item.querySelector('.ctext').append(node('small','',mine.some(p=>p.status==='等你点头')?'备课等你点头':'有备课'));
   }
  }).catch(()=>{}); // 备课服务离线时仍可记课，进课堂后说明原因。
  if(!list.childElementCount)list.append(node('p','emptyday',weekly?'这周没有课':'这天没有课'));
 }
 function trial(t={}){
  if(!write)return modal(t.name,para(t.date+' '+t.start+'–'+t.end));
  const hour=new Date(Date.now()+28800000).getUTCHours();
  const next=date<today()||date===today()&&hour>=22?shift(today(),1):date;
  const hh=String(next===today()?hour+1:16).padStart(2,'0');
  const name=field('姓名','text',t.name),day=field('日期','date',t.date||next);
  const start=field('开始','time',t.start||hh+':00'),end=field('结束','time',t.end||hh+':45');
  const teacher=field('老师','select',t.teacher||'blue',teachers),memo=field('联系方式或备注','textarea',t.memo);
  const id=t.id?{id:t.id,revision:t.revision}:{};
  modal(t.id?'调整试听':'约试听课',name.wrap,day.wrap,box('times',start.wrap,end.wrap),teacher.wrap,memo.wrap,
   save(()=>commit('trial/save',{...id,name:name.value,date:day.value,start:start.value,end:end.value,teacher:teacher.value,memo:memo.value},()=>{date=day.value;return refresh()})),
   ...t.id?[confirmAction('取消预约',()=>commit('trial/cancel',id))]:[]);
 }
 function weekSet(d,remove,add){
  const ops=d.changes.filter(x=>x.id!==remove).map(x=>{
   const keys=['id','type','note',...x.type==='add'?['students','teacher','units','dual']:['course'],...x.type==='cancel'?[]:['day','start','end']];
   return Object.fromEntries(keys.filter(k=>x[k]!=null).map(k=>[k,x[k]]));
  });
  if(add)ops.push(add);
  return commit('schedule/week-set',{week:d.week,revision:d.revision,ops});
 }
 function adjust(d,x){
  const change=d.changes.find(y=>y.course===x.course||y.id===x.course);
  const actions=[];
  if(write&&!Object.keys(x.booked||{}).length){
   if(!x.cancel)actions.push(button('这周调课',()=>editCourse(d,x,change)));
   if(!x.cancel&&change?.type!=='add')actions.push(confirmAction('这周停课',()=>weekSet(d,change?.id,{id:uuid(),course:x.course,type:'cancel'})));
   if(change)actions.push(confirmAction(change.type==='add'?'取消加课':'恢复原课表',()=>weekSet(d,change.id)));
  }
  modal(x.name||x.students.join('、'),para(x.day+' '+x.start+'–'+x.end),...actions);
 }
 async function fixed(){
  const d=await api('schedule/fixed');
  const rows=d.rows.map(x=>row(x.name||x.students.join('、'),()=>editCourse(d,x),x.day,x.start+'–'+x.end,colors[x.teacher]));
  modal('固定课表',...optional(button('每周加一节',()=>editCourse(d))),...rows);
 }
 async function editCourse(d,x={},change){
  const recurring=!!d.rows,isNew=!x.course;
  const day=field('星期','select',x.day||days[idx(date)],days.map(v=>[v,v]));
  const start=field('开始','time',x.start||'16:00'),end=field('结束','time',x.end||'16:45');
  const teacher=field('老师','select',x.teacher||'blue',teachers),units=field('课时','select',x.units||1,[[1,'1 节'],[2,'2 节']]);
  const choose=recurring||isNew||change?.type==='add';
  const selected=new Set(x.students||[]),picker=node('details','student-picker');
  if(choose){
   const roster=(await api('students')).sort((a,b)=>Number(!!a.paused_since)-Number(!!b.paused_since));
   const summary=node('summary'),find=field('找学生','search'),results=box('student-results');
   const paint=()=>{
    summary.textContent=selected.size?'已选 '+selected.size+' 人 · '+[...selected].join('、'):'选择学生';
    const rows=roster.filter(p=>p.name.includes(find.value.trim())).map(p=>{
     const item=row(p.name,()=>{
      if(selected.has(p.name))selected.delete(p.name);else selected.add(p.name);
      paint();
      Array.from(results.children).find(el=>el.dataset.name===p.name)?.focus({preventScroll:true});
     },selected.has(p.name)?'✓':'',p.paused_since?'暂停':'');
     item.dataset.name=p.name;item.setAttribute('aria-pressed',String(selected.has(p.name)));
     item.disabled=!write;
     return item;
    });
    results.replaceChildren(...rows.length?rows:[para('没有找到学生')]);
   };
   find.el.oninput=paint;
   picker.open=!selected.size;
   picker.append(summary,find.wrap,results);
   paint();
  }
  const fixedSave=item=>{
   const rows=d.rows.filter(r=>r.course!==x.course).map(({course,name,students,day,start,end,teacher,units,dual})=>({course,name,students,day,start,end,teacher,units,...dual?{dual}:{}}));
   if(item)rows.push(item);
   return commit('schedule/set',{rows,revision:d.revision},refresh);
  };
  const submit=()=>{
   const time={day:day.value,start:start.value,end:end.value};
   if(!choose)return weekSet(d,change?.id,{...time,type:'move',id:uuid(),course:x.course});
   const names=[...selected];
   if(!names.length)throw Error('请选学生');
   const item={...time,students:names,units:+units.value,teacher:teacher.value,...x.dual?{dual:x.dual}:{}};
   if(recurring)return fixedSave({...item,course:x.course||uuid(),name:x.students?.join('、')===names.join('、')?x.name:names.join('、')});
   return weekSet(d,change?.id,{...item,type:'add',id:change?.id||uuid()});
  };
  modal(recurring?'固定课表':isNew?'这周加一节':'这周调课',...choose?[picker]:[],day.wrap,box('times',start.wrap,end.wrap),
   ...choose?[teacher.wrap,units.wrap]:[],...optional(save(submit)),...recurring&&!isNew&&write?[confirmAction('删除固定课',()=>fixedSave())]:[]);
  if(!write)sheet.querySelectorAll('input,select').forEach(x=>x.disabled=true);
 }

 function filterStudents(items,paint){
  list.before(search);
  search.oninput=()=>paint(items.filter(x=>(x.name||x.student).includes(search.value.trim())));
  search.oninput();
 }
 async function hours(s){
  const [students,renew,due,gaps]=await Promise.all(['hours/balance','hours/renew-soon','hours/makeup-due','gaps'].map(path=>read(path)));
  if(s!==serial)return;
  title('课时');
  const line=x=>row(x.student,()=>account(x.student),'剩 '+x.remaining);
  filterStudents(students,items=>{
   list.replaceChildren();
   if(!search.value){
    if(gaps.total)group('',[row('过去没记的课',()=>showGaps(gaps),String(gaps.total))]);
    group('要续费',renew.items.map(line));
    group('请假待补',due.filter(x=>x.pending>0).map(x=>row(x.student,()=>account(x.student),'待补 '+x.pending)));
   }
   group('余额（'+items.length+' 人）',items.map(line));
   if(!items.length)list.append(para('没有找到学生'));
  });
 }
 function showGaps(gaps){
  modal('补记录',...gaps.items.map(g=>row(g.student,()=>resolve(g),'',g.date+' '+g.time)));
 }
 function resolve(g){
  modal(g.student,para(g.date+' '+g.time),...optional(...['上课','请假','没上'].map(status=>button(status,()=>confirm('补记'+status+'？')&&commit('gaps/resolve',{student:g.student,date:g.date,time:g.time,status})))));
 }
 async function account(student){
  const [balance,history,plans]=await Promise.all(['hours/balance','hours/history','packages'].map(p=>query(p,{student})));
  const b=balance[0]||balance;
  const kinds={opening:'起始余额',payment:'缴费',lesson:'上课',leave:'请假',noshow:'旷课',adjust:'调整',void:'撤销'};
  const tx=history.reverse().map(t=>row((kinds[t.kind]||t.kind)+(t.voided?'（已撤销）':''),()=>{
   const receipt=para('');
   if(t.kind==='payment'){
    const amount=m=>{receipt.textContent=m==null||m===''?'未填金额':'金额 '+Number(m).toFixed(2)+' 元'};
    if('money' in t)amount(t.money);
    else{
     receipt.textContent='正在核对金额…';
     query('hours/receipt',{student,tx:t.id}).then(r=>amount(r.money)).catch(()=>{receipt.textContent='金额暂时无法读取'});
    }
   }
   modal(kinds[t.kind]||t.kind,para(student+' '+t.date+' '+(t.time||'')),...t.kind==='payment'?[receipt]:[],para(t.note||''),...write&&!t.voided&&t.kind!=='void'?[undo(t.id)]:[]);
  },t.kind==='leave'&&t.units?t.units+' 待补':(t.delta>0?'+':'')+t.delta,[t.date,t.time].filter(Boolean).join(' ')));
  const packages=plans.packages.map(p=>row('每周 '+p.perWeek+' 节',()=>modal('课包',para(p.start+' 至 '+p.end),para(p.note||''),...optional(button('删除课包',()=>confirm('删除课包？按周扣过的课时也会一起撤销。')&&commit('packages/delete',{id:p.id,student}),'warn'))),'',p.start+' 至 '+p.end));
  const more=button('全部 '+tx.length+' 条',()=>more.replaceWith(...tx.slice(30)));
  modal(student,para('剩 '+b.remaining+' 节 · 待补 '+b.pending+' 节 · 合计 '+b.total+' 节'),
   ...optional(button('缴费',()=>payment(student),'primary'),button('加课包',()=>pack(student))),...packages,node('h2','','流水'),...tx.slice(0,30),
   ...tx.length>30?[more]:[]);
 }
 const undo=id=>confirmAction('撤销这条记录',()=>commit('hours/void',{tx:id,note:'课达网页撤销'}));
 function billing(initial,max){
  const count=field(initial?'课时':'缴费课时（填 0 只进名单）','number',initial);
  const money=field('金额（元，可不填）','text');
  money.el.inputMode='decimal';
  Object.assign(count.el,{min:initial?1:0,max,step:1});
  function values(){
   if(!count.value||!count.el.validity.valid)throw Error('请填写 '+count.el.min+' 到 '+max+' 的整数课时');
   const amount=money.value.trim();
   if(amount&&(!/^\d+(?:\.\d{1,2})?$/.test(amount)||Number(amount)>1000000))
    throw Error('金额应在 0 到 100 万元之间，最多两位小数');
   if(amount&&!+count.value)throw Error('已填金额，请同时填写缴费课时');
   return {count:+count.value,...amount?{money:Number(amount)}:{}};
  }
  return {count,money,values};
 }
 function payment(student){
  const {count,money,values}=billing(1,200),day=field('日期','date',today()),note=field('备注','text'),client_id=uuid();
  modal('缴费 · '+student,count.wrap,money.wrap,day.wrap,note.wrap,save(()=>{
   if(!day.value)throw Error('请填写缴费日期');
   return commit('hours/record',{student,kind:'payment',...values(),date:day.value,note:note.value,client_id});
  }));
 }
 function pack(student){
  const start=field('开始日期','date',today()),end=field('结束日期','date',shift(today(),27)),per=field('每周课时','number',1),note=field('备注','text');
  modal('加课包 · '+student,para('课包期间每周日自动扣课，不再按节扣。'),start.wrap,end.wrap,per.wrap,note.wrap,save(()=>commit('packages/save',{student,start:start.value,end:end.value,perWeek:+per.value,note:note.value})));
 }
 function enroll(){
  const name=field('姓名','text'),day=field('报名日期','date',today()),{count,money,values}=billing(0,500),client_id=uuid();
  modal('新生报名',name.wrap,day.wrap,count.wrap,money.wrap,save(()=>{
   const data=values(),student=name.value.trim();
   if(!student)throw Error('请填写姓名');
   if(!data.count)return commit('students/add',{names:[student]});
   if(!day.value)throw Error('请填写报名日期');
   return commit('students/enroll',{name:student,date:day.value,...data,client_id});
  }));
 }
 function studentDetail(p){
  const {name,paused_since}=p;
  const rename=field('新姓名','text',name),day=field('从哪天暂停','date',today());
  modal(name,para(paused_since?'暂停于 '+paused_since:'在读'),button('课时与流水',()=>account(name)),
   ...optional(button('改名',()=>modal('改名',rename.wrap,save(()=>commit('students/rename',{from:name,to:rename.value})))),
    paused_since?button('恢复上课',()=>commit('students/resume',{name})):button('暂停上课',()=>modal('暂停 · '+name,day.wrap,save(()=>commit('students/pause',{name,date:day.value})))),
    confirmAction('从名单删除',()=>commit('students/remove',{name}))));
 }
 function requestDetail(r){
  modal(r.name,para('申请码 '+r.code),...['view','full','admin','deny'].filter(role=>role!=='admin'||!r.name.startsWith('AI · ')).map(decision=>button(roleText[decision]||'不让用',()=>confirm('确认授权决定？')&&commit('pair/decide',{rid:r.rid,decision}))));
 }
 async function devices(){
  const all=await api('pair/devices');
  modal('已连的设备',...all.filter(x=>x.active).map(x=>row(x.name,()=>modal(x.name,para(roleText[x.role]),...x.no!==me.no&&x.role!=='desktop'?[confirmAction('撤销授权',()=>commit('pair/revoke',{no:x.no}))]:[]),roleText[x.role])));
 }
 async function localPhone(enabled){
  const data=await api('web/lan',enabled===undefined?{}:{enabled});
  if(!data.url)return modal('手机连接',para('仅在可信的家庭或工作室网络开启。开启后会在局域网广播课达地址。'),
    button('开启局域网',()=>localPhone(true),'primary'));
  const image=node('img');image.src='/lan-qr.png';image.alt='课达局域网地址二维码';image.width=196;
  const cert=link('下载本机公开证书','/Coda-Local.crt');cert.download='Coda-Local.crt';
  const info=node('details');
  info.append(node('summary','','第一次连接'),para('用隔空投送或数据线把证书传给手机，核对指纹后安装并信任。只信任自己的电脑。'),cert,para('SHA-256 '+data.fingerprint));
  modal('手机连接',info,box('local-qr',image),para(data.url),button('关闭局域网',()=>localPhone(false)));
 }
 // 老师要把当前课达连给自己的 AI。先复制不含密钥的说明，再核对六位码。平台专用参数折叠展示。
 function connectAI(){
  const origin=location.origin;
  const local=location.hostname==='127.0.0.1'||location.hostname==='localhost';
  const lan=/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(location.hostname)||location.hostname.endsWith('.local');
  const name='助手-'+crypto.randomUUID().slice(0,6);
  const script='https://raw.githubusercontent.com/wangyuyang2025/coda-kecda/4c954849227e171d447936f264444dba388e9c95/connect.py';
  const args=['run','--script',script,origin,name];
  const config=JSON.stringify({mcpServers:{coda:{type:'stdio',command:'uv',args:[...args,'--mcp']}}});
  const openapi=origin+'/openapi.json';
  const reach=local?'仅限运行课达服务的电脑。':lan?'AI 需在同一局域网，并信任本机证书。':'AI 需要能访问这个网址。';
  const prompt=[
   '请帮我把已有的课达 '+origin+' 保存成长期连接。'+reach+'不要新建账本或重新部署。',
   '先检查是否已有指向这个地址的课达工具。如有，只调用 coda_status 验证。不要覆盖其他连接。',
   '如果支持本地 MCP，请使用下方 stdio 配置（需要 uv）。只调用 coda_status，把返回的设备名和六位申请码告诉我。我在课达教务批准后，再查一次 coda_status。只有返回设备编号和权限才算连好。',
   config,
   '如果只支持 OpenAPI，可在平台的工具设置中导入 '+openapi+'，由我在密钥栏配置 Bearer。不要在聊天中索取密码、密钥、Cookie 或账本。若只支持远程 MCP 或不能调用工具，请说明限制，不要假装已连接。',
   '使用北京时间。首次只验连接，不读学生资料。以后查询只取必要信息，约课、扣课、缴费或修改文字前先让我确认，写后回读，超时先查记录，不重复提交。'
  ].join('\n');
  const hint=node('p','ai-feedback','');hint.setAttribute('role','status');
  const fallback=node('textarea');fallback.rows=5;fallback.readOnly=true;fallback.hidden=true;
  fallback.setAttribute('aria-label','手动复制连接信息');
  function copy(label,content,done,cls=''){
   return button(label,async()=>{
    fallback.hidden=true;
    try{
     await navigator.clipboard.writeText(content);
     hint.textContent=done;
    }catch{
     fallback.value=content;fallback.hidden=false;fallback.focus();fallback.select();
     hint.textContent='浏览器未允许复制，请手动复制选中的文字。';
    }
   },cls);
  }
  const more=node('details','ai-more');
  more.append(node('summary','','MCP 和 API 设置'),
   para('本地 MCP · 需安装 uv。添加后让 AI 调用 coda_status。'),
   copy('复制 MCP 配置',config,'已复制，粘贴到 AI 的本地 MCP 设置。'),
   para('OpenAPI · 仅在平台的密钥栏填写 Bearer 密钥。'),
   copy('复制 OpenAPI 地址',openapi,'已复制，粘贴到平台的 OpenAPI 导入栏。'),
   copy('复制获取密钥的命令',['uv',...args,'--copy'].join(' '),'在可信电脑的终端运行。批准后，密钥将复制到剪贴板，请勿粘贴到聊天。'));
  modal('连接 AI',box('ai-target',node('strong','',origin),para(reach)),
   para('把连接说明发给你的 AI。收到六位申请码后，回到「教务」核对并批准。'),
   copy('复制连接说明',prompt,'已复制，去 AI 对话里粘贴发送。','primary'),
   hint,fallback,more,para('说明不含密钥和学生资料。授权后 AI 可查课务。'));
 }
 async function office(s){
  const [students,pending]=await Promise.all([read('students'),admin?api('pair/requests'):[]]);
  if(s!==serial)return;
  title('教务',undefined,write?cluster(button('＋ 报名',enroll)):undefined);
  filterStudents(students,items=>{
   list.replaceChildren();
   if(!search.value)group('待审批的设备',pending.map(r=>row(r.name,()=>requestDetail(r),r.code)));
   const line=p=>row(p.name,()=>studentDetail(p));
   group('学生',items.filter(p=>!p.paused_since).map(line));
   group('暂停上课',items.filter(p=>p.paused_since).map(line));
   if(!search.value)group('设备',[row('这台设备',()=>modal(me.name,para('编号 '+me.no+' · '+roleText[me.role]),para(location.host),
    button('测试连接',async()=>{const current=await api('status');modal('连接正常',para(current.version))}),
    confirmAction('清除本机授权',async()=>{if(cookieMode)await api('web/logout',{});offline?.reset();localStorage.removeItem(codeKey);location.reload()})),roleText[me.role]),
    ...admin?[row('连接 AI',connectAI)]:[],...admin&&status.localDesktop?[row('手机连接',()=>localPhone())]:[],...ui.installation(),...admin?[row('已连的设备',devices)]:[],...write?[row('上传队列',()=>queue.show())]:[]]);
  });
 }
 function forLesson(items,x,names){
  const minutes=t=>{
   const match=/^(\d{1,2}):(\d{1,2})(?:-|$)/.exec((t||'').trim());
   return match&&+match[1]<=24&&+match[2]<60?+match[1]*60 + +match[2]:NaN;
  };
  return names.flatMap(name=>items.filter(p=>p.student===name&&p.status!=='已解除'&&
   !(p.source_date===x.date&&minutes(p.source_start)>minutes(x.time))));
 }
 const sent=new Map();
 const stamp=p=>JSON.stringify([p.status,p.round,p.eid,p.song]);
 function prepSection(items,x){
  const section=box('prep');section.lesson=x;
  for(const p of items){
   const el=box('prep-item');
   el.prepId=p.id;section.append(el);
   const heading=node('h2','',p.student+' · 备课 · '+p.status);
   const info=para([p.song,p.series,p.level,p.reason,p.stuck].filter(Boolean).join(' · '));
   el.append(heading,info);
   const previous=sent.get(p.id);
   if(previous&&previous.stamp!==stamp(p))sent.delete(p.id);
   if(p.status==='等你点头'&&write){
    const current=sent.get(p.id);
    if(current){el.append(para(current.message));continue}
    const note=field('给备课的留言','text');
    const choices=box('options');
    for(const choice of ['就这首','换一首','不备了']){
     choices.append(button(choice,async()=>{
      if(sent.has(p.id))return;
      const entry={stamp:stamp(p),message:'正在发送…'};
      sent.set(p.id,entry);
      for(const control of choices.children)control.disabled=true;
      busy(1);
      try{
       const ret=await api('prep/decide',{id:p.id,round:p.round,choice,note:note.value.trim()});
       entry.message=ret.msg||'已送到，等收件台处理';
       el.replaceChildren(heading,info,para(entry.message));
       pollPrep(p,x,entry);
      }catch(e){
       sent.delete(p.id);
       for(const control of choices.children)control.disabled=false;
       throw e;
      }finally{busy(-1)}
     }));
    }
    el.append(note.wrap,choices);
   }
   if(p.status==='放着'){
    let url;
    try{url=new URL(p.url)}catch{}
    if(url&&['https:','http:'].includes(url.protocol)&&!url.username&&!url.password){
     const a=link('打开',url.href);a.target='_blank';a.rel='noopener noreferrer';el.append(a);
    }else el.append(para('曲库链接不可用'));
    if(write)el.append(button('解除',()=>confirm('解除这条备课？曲库里的谱会保留。')&&commit('prep/release',{id:p.id}),'warn'));
   }
  }
  return section;
 }
 async function pollPrep(p,x,entry){
  for(const delay of [2,3,5,5,5,10,10,10,15,15,20,20]){
   await new Promise(r=>setTimeout(r,delay*1000));
   if(sent.get(p.id)!==entry)return;
   try{
    const {items}=await query('prep',{date:x.date});
    if(sent.get(p.id)!==entry)return;
    if(items.some(t=>t.id===p.id&&stamp(t)===entry.stamp))continue;
    sent.delete(p.id);
    const active=sheet.querySelector('.prep');
    if(sheet.open&&active?.lesson){
     const lesson=active.lesson;
     // 只替换已提交的一行，保留课堂草稿和其他备课留言。
     const row=Array.from(active.children).find(n=>n.prepId===p.id);
     const next=forLesson(items,lesson,lesson.classmates||[lesson.student]).filter(t=>t.id===p.id);
     if(row)row.replaceWith(...prepSection(next,lesson).children);
    }
    await refresh();
    return;
   }catch{ /* 暂时离线，不重复发送决定。 */ }
  }
  if(sent.get(p.id)===entry){
   sent.delete(p.id);
   const active=sheet.querySelector('.prep');
   const row=Array.from(active?.children||[]).find(n=>n.prepId===p.id);
   if(sheet.open&&row)row.replaceWith(para('收件台还没办完，稍后再看'),...prepSection([p],active.lesson).children);
  }
 }
 async function session(x){
  if(offline?.away)return offline.lesson(x);
  const {student,date,time,course,units,teacher}=x,params={student,date};
  const records=()=>query('records',params);
  let notes,prep;
  try{[notes,prep]=await Promise.all([records(),write?query('prep',{date}).catch(()=>null):{items:[]}])}
  catch(e){if(offline&&e.network)return offline.lesson(x);throw e}
  const prev=notes.at(-1)?.text||'',key=JSON.stringify([me.no,student,date]);
  const note=field('上课内容','textarea',localStorage.getItem(key)??prev);
  note.el.rows=4;note.el.readOnly=!write;
  const message=para(''),client_id=uuid();
  note.el.oninput=()=>{
   const changed=note.value!==prev;
   if(changed)localStorage.setItem(key,note.value);else localStorage.removeItem(key);
   message.textContent=changed?'草稿保存在这台设备上':'';
  };
  if(write)note.el.oninput();
  const store=button('存下',async()=>{
   const text=note.value;
   try{
   if(((await records()).at(-1)?.text||'')!==prev)throw Error('其他设备改过内容，请先复制草稿再核对');
   const reply=await api('records/set',{...params,body:text});
   if(reply.text!==text&&!(reply.text===''&&!text.trim()))throw Error('未收到正确回执，草稿已保留');
   if(text===note.value)localStorage.removeItem(key);
   await session(x);
   }catch(e){
    if(!offline||!e.network)throw e;
    offline.add(x,'note',text);localStorage.removeItem(key);sheet.close();
   }
  });
  async function mark(kind){
   try{await commit('hours/record',{...params,time,course,units,teacher,kind,client_id})}
   catch(e){if(!offline||!e.network)throw e;offline.add(x,kind,undefined,client_id);sheet.close()}
  }
  const actions=x.tx.length?x.tx.map(t=>confirmAction('撤销「'+t.status+'」',()=>commit('hours/void',{tx:t.id,note:'课达网页撤销'}))):
   [['lesson','上课'],['leave','请假'],['noshow','旷课']].filter(([k])=>date<=today()||k==='leave').map(([kind,title])=>
    button(title,()=>confirm(student+' '+date+' '+time+' 记'+title+' '+units+' 节？')&&mark(kind),kind==='lesson'?'primary':''));
  function mediaInput(accept,camera=false){
   const input=node('input');
   input.type='file';input.accept=accept;input.hidden=true;input.multiple=!camera;
   if(camera)input.setAttribute('capture','environment');
   input.onchange=async()=>{
    busy(1);
    try{
     for(const file of input.files)await queue.add(file,params);
     await queue.show();
    }catch(e){ui.report(e)}
    finally{input.value='';busy(-1)}
   };
   return input;
  }
  const files=mediaInput('image/*,video/*'),photo=mediaInput('image/*',true),video=mediaInput('video/*',true);
  const capture=matchMedia('(pointer: coarse)').matches&&navigator.maxTouchPoints>0;
  const count=notes.reduce((n,r)=>n+Number(r.files||0),0);
  const media=node('details');
  media.append(node('summary','','课堂附件 · '+count+' 份'),...optional(files,photo,video,
   box('options',...capture?[button('拍照',()=>photo.click()),button('录像',()=>video.click())]:[],
    button(capture?'相册':'选择照片或视频',()=>files.click())),button('上传队列',()=>queue.show())));
  modal(student,para(label(date)+' '+time),...optional(box('options',...actions)),note.wrap,message,...optional(store),media,prep?prepSection(forLesson(prep.items,x,x.classmates||[student]),x):para('备课暂时无法读取'));
 }
 if(write)queue=window.uploadQueue({api,query,auth,me,ui,onCount:ui.onCount(()=>queue.show())});
 if(offline&&!offline.away){
  const warm=d=>api('today?date='+d).then(data=>offline.remember(data,d)).catch(()=>{});
  if(view!=='today')warm(today());
  warm(shift(today(),1));
 }
 const dates=new Map();
 // 北京跨日时同时更新隐藏页，保留老师主动翻到的历史日期。
 function rollover(){
  const now=today();
  if(now===lastDay)return;
  if(date===lastDay)date=now;
  for(const [key,day] of dates)if(day===lastDay)dates.set(key,now);
  lastDay=now;ui.invalidate();
 }
 ui.tabs((next,force)=>{
  rollover();
  dates.set(view,date);
  view=next;
  date=dates.get(next)||today();
  if(force)ui.invalidate();
  return refresh();
 });
 window.addEventListener('storage',e=>{
  if((e.key===codeKey||e.key===null)&&token!==localStorage.getItem(codeKey))location.reload();
 });
 const check=()=>{
  if(document.hidden||sheet.open)return;
  if(lastDay===today())ui.invalidate();else rollover();
  refresh();
 };
 setInterval(()=>{if(lastDay!==today())check()},30000);
 document.addEventListener('visibilitychange',check);
 window.addEventListener('pageshow',e=>{if(e.persisted)check()});
 if(admin)setInterval(()=>{if(view==='admin'&&!search.value&&!sheet.open&&!document.hidden)refresh()},5000);
 await refresh();
};

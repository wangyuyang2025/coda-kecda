// 按当前已配对设备隔离。切到前台或重新打开后恢复，服务回执通过前不移除文件。
window.uploadQueue=({api,query,auth,me,ui,transport,onCount})=>{
 const {node,modal,button,box}=ui;
 const name='coda-media-'+me.no;
 const ready=new Promise((resolve,reject)=>{
  const req=indexedDB.open(name,1);
  req.onupgradeneeded=()=>req.result.createObjectStore('jobs',{keyPath:'id'});
  req.onsuccess=()=>resolve(req.result);
  req.onerror=()=>reject(req.error);
 });
 async function db(op,arg){
  const tx=(await ready).transaction('jobs',op==='getAll'||op==='count'?'readonly':'readwrite');
  const req=tx.objectStore('jobs')[op](arg);
  return new Promise((resolve,reject)=>{
   tx.oncomplete=()=>resolve(req.result);
   tx.onabort=()=>reject(tx.error||Error('本机存储不足，请保留原件'));
  });
 }
 function notify(){
  if(onCount)db('count').then(onCount).catch(ui.report);
 }
 let running=false,timer,container;
 const status=new Map();
 async function paint(){
  if(!container?.isConnected||!container.closest('dialog[open]'))return;
  const jobs=await db('getAll');
  container.replaceChildren(...jobs.map(j=>box('queued',
   node('p','',j.student+' '+j.date+' · '+j.file.name),
   node('p','',status.get(j.id)||j.error||'等待上传'))));
  if(!jobs.length)container.append(node('p','','全部已上传'));
 }
 async function segments(j,note){
  const {file,id}=j,step=1024*1024;
  const path='/v1/records/'+note.id+'/files';
  async function request(offset){
   const headers={...auth(),'X-Filename':encodeURIComponent(file.name),'X-Upload-Id':id,'X-Upload-Size':String(file.size)};
   let body;
   if(offset!==undefined){
    body=file.slice(offset,offset+step);
    headers['X-Offset']=String(offset);
    const digest=await crypto.subtle.digest('SHA-256',await body.arrayBuffer());
    headers['X-Chunk-Sha256']=Array.from(new Uint8Array(digest),v=>v.toString(16).padStart(2,'0')).join('');
   }
   const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),240000);
   try{
    const res=await fetch(path,{method:body?'POST':'GET',body,headers,signal:controller.signal,cache:'no-store'});
    if(!res.ok)throw Error(res.status===403?'设备无上传权限':'上传中断');
    const json=await res.json();
    return json.data||json;
   }finally{clearTimeout(timer)}
  }
  let receipt=await request();
  while('offset' in receipt){
   const offset=receipt.offset;
   if(!Number.isSafeInteger(offset)||offset<0||offset>file.size||offset!==file.size&&offset%step)throw Error('续传位置错误');
   status.set(id,Math.floor(100*offset/file.size)+'% · '+(offset===file.size?'等待核对':'正在上传'));
   await paint();
   receipt=await request(offset);
   if('offset' in receipt&&receipt.offset!==offset+step)throw Error('分段回执不符');
  }
  return receipt;
 }
 async function send(j){
  if(transport)return transport(j,text=>{status.set(j.id,text);paint()});
  const {student,date,file}=j;
  let note=(await query('records',{student,date})).at(-1);
  if(!note)note=await api('records/set',{student,date,body:'（照片或视频）'});
  if(!note.id)throw Error('没有课堂记录编号');
  const receipt=file.size>1024*1024?await segments(j,note):await new Promise((resolve,reject)=>{
   const xhr=new XMLHttpRequest();
   xhr.open('POST','/v1/records/'+note.id+'/files');
   for(const [k,v] of Object.entries(auth()))xhr.setRequestHeader(k,v);
   xhr.setRequestHeader('X-Filename',encodeURIComponent(file.name));
   xhr.upload.onprogress=e=>{
    status.set(j.id,Math.floor(e.loaded*100/file.size)+'% · 等待核对');paint();
   };
   xhr.onload=()=>{
    let data;
    try{data=JSON.parse(xhr.responseText)}catch{}
    if(xhr.status!==200)return reject(Error(data?.error||'上传失败'));
    resolve(data.data||data);
   };
   xhr.onerror=()=>reject(Error('网络中断'));
   xhr.send(file);
  });
  if(receipt.size!==file.size||receipt.note!==note.id||!/^[a-f0-9]{64}$/.test(receipt.sha256))throw Error('回执不符');
  if(file.size<=32*1024*1024){
   const hash=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
   if(Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,'0')).join('')!==receipt.sha256)throw Error('原件校验失败');
  }
 }
 async function run(force=false){
  if(running||!navigator.onLine)return;
  running=true;clearTimeout(timer);
  try{
   for(const j of await db('getAll')){
    if(!force&&j.next>Date.now())continue;
    try{
     status.set(j.id,'准备上传');await paint();await send(j);await db('delete',j.id);notify();
    }catch(e){
     j.tries++;j.next=Date.now()+Math.min(300000,j.tries*15000);
     j.error=e.message+' · 将自动重试';await db('put',j);
    }finally{status.delete(j.id);await paint()}
   }
   const pending=await db('getAll');
   if(pending.length)timer=setTimeout(()=>schedule(false),Math.max(1000,Math.min(...pending.map(j=>j.next))-Date.now()));
  }finally{running=false;notify()}
 }
 const schedule=force=>navigator.locks?navigator.locks.request(name,()=>run(force)):run(force);
 const resume=()=>{notify();return schedule(true)};
 if(onCount)window.addEventListener('focus',notify);
 window.addEventListener('online',resume);
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)resume()});
 resume().catch(ui.report);
 return {
  async add(file,params){
   if(!file.size||file.size>4*1024**3)throw Error('文件为空或超过 4 GB');
   await db('put',{...params,file,id:crypto.randomUUID(),tries:0,next:0});resume().catch(ui.report);
  },
  async show(){
   container=box('queue');
   modal('上传队列',container,button('重试',resume));
   await paint();
  }
 };
};

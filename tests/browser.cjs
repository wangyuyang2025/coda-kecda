// Only start this test against a fresh, disposable, isolated container.
const {chromium}=require('playwright-core'),cp=require('child_process'),assert=require('node:assert/strict');
const id=process.argv[2];
assert.match(id,/^[a-f0-9]{64}$/);
const inspect=JSON.parse(cp.execFileSync('docker',['inspect',id]))[0];
assert.equal(inspect.Config.Labels['coda.test'],'disposable');
assert(inspect.HostConfig.Tmpfs['/data']);
(async()=>{
let b;
try{
b=await chromium.launch({channel:'chrome',headless:true});
const p=await b.newPage({viewport:{width:390,height:844}});p.setDefaultTimeout(11000);
p.on('pageerror',e=>console.log(e.message));p.on('response',r=>{if(r.status()>399)console.log(r.status(),new URL(r.url()).pathname.slice(0,20))});
const origin=inspect.Config.Env.find(x=>x.startsWith('CODA_ORIGIN=')).slice(12);
assert.match(origin,/^http:\/\/127\.0\.0\.1:28779$/);
assert.equal(inspect.NetworkSettings.Ports['18779/tcp'][0].HostPort,'28779');
await p.goto(origin);
await p.getByText('申请使用',{exact:true}).click();
const code=(await p.locator('h1').filter({hasText:'申请码'}).innerText()).split(' ')[1];
cp.execFileSync('docker',['exec','-i',id,'python','deploy/service.py','approve'],{input:code+'\n'});
await p.getByText('约试听课',{exact:true}).first().waitFor();
const api=async (path,body)=>p.evaluate(async([path,body])=>{
const r=await fetch('/v1/'+path,{headers:{'X-Coda-Web':'1','Content-Type':'application/json'},method:body?'POST':'GET',body:JSON.stringify(body)});
const j=await r.json();if(!r.ok)throw Error(path+' '+r.status+' '+j.error);return j.data??j},[path,body]);
await p.goto(origin+'/admin');await p.getByText('设置',{exact:true}).first().click();
await p.getByText('手机连接',{exact:true}).click();
await p.getByText(/当前地址只能/).waitFor();
await p.keyboard.press('Escape');
await p.getByText('连接 AI',{exact:true}).first().click();await p.getByText('复制连接说明').waitFor();
const req=await api('ai/create',{name:'Demo'});
const cred=await api('ai/claim',{rid:req.rid});assert.equal(cred.role,'view');
const call=async(path,body)=>{const r=await fetch(origin+path,{method:'POST',headers:{Origin:origin,'Content-Type':'application/json','X-Pair-Secret':cred.key},body:JSON.stringify(body)});assert.equal(r.status,200);return r.json()};
assert.equal((await call('/ai/status',{})).role,'view');
assert.equal((await call('/mcp',{jsonrpc:'2.0',method:'tools/list',id:1})).result.tools.length,8);
console.log('AI OK');await p.goto(origin);
const name='示例同学',now=new Date(Date.now()+28800000),date=now.toISOString().slice(0,10),day='周'+'日一二三四五六'[now.getUTCDay()];
await api('students/enroll',{name,date,count:10,client_id:crypto.randomUUID()});
const fixed=await api('schedule/fixed');
await api('schedule/set',{revision:fixed.revision,rows:[{course:crypto.randomUUID(),name,students:[name],day,start:'11:00',end:'11:45',teacher:'blue',units:1}]});
const proposal={student:name,date,time:'11:00-11:45',kind:'lesson',units:1,client_id:crypto.randomUUID()};
const pending=await call('/ai/attendance',proposal);
assert(pending.pending);
assert.equal((await call('/ai/attendance',proposal)).pending,pending.pending);
assert.equal((await call('/ai/balance',{student:name})).remaining,10);
await api('ai/reject',{id:pending.pending});
assert.equal((await api('ai/list',{})).drafts.length,0);
await p.reload();
const visible=t=>p.getByText(t,{exact:t!==name}).first();
await p.waitForTimeout(1000);
await visible(name).waitFor();
await p.evaluate(()=>navigator.serviceWorker.ready.then(()=>true));
await p.context().setOffline(true);
await p.reload({waitUntil:'domcontentloaded'});
await visible(name).click();
p.on('dialog',d=>d.accept());
await p.locator('textarea').fill('离线课堂记录');
await visible('上课').click();
await p.reload({waitUntil:'domcontentloaded'});
await visible('待核对').waitFor();
await visible('待核对').click();await p.locator('dialog button').filter({hasText:'上课内容'}).click();
await p.keyboard.press('Escape');
for(const [width,height] of [[390,844],[1280,800]])for(const colorScheme of ['light','dark']){
 await p.setViewportSize({width,height});await p.emulateMedia({colorScheme});
 assert(await p.evaluate(()=>document.body.scrollWidth<=innerWidth));
}
console.log('offline',await p.locator('body').innerText());
await p.context().setOffline(false);
await p.getByText('离线 · 上次课表').waitFor({state:'hidden'});
await visible('待核对').click();
await p.getByText('示例同学 · 上课内容').first().click();
await visible('确认上传').click();

await p.waitForTimeout(800);
await p.locator('dialog button').filter({hasText:'示例同学 · 上课'}).first().click();
await p.waitForTimeout(600);console.log('after read',await p.locator('dialog').innerText());
await visible('确认记上课').click();
await p.locator('dialog').waitFor({state:'hidden'});
assert.equal((await call('/ai/balance',{student:name})).remaining,9);
assert.equal((await call('/ai/notes',{student:name,date})).at(-1).text,'离线课堂记录');
await assert.rejects(api('records/set',{student:name,date,body:'冲突',expected:''}),/409/);
assert.equal((await call('/ai/notes',{student:name,date})).at(-1).text,'离线课堂记录');
await api('pair/revoke',{no:cred.no});
const check=await fetch(origin+'/ai/status',{method:'POST',headers:{Origin:origin,'Content-Type':'application/json','X-Pair-Secret':cred.key},body:'{}'});
assert.equal(check.status,401);
console.log('PASS');
}finally{if(b)await b.close();}
})().catch(e=>{console.error(e.stack);process.exitCode=1})

// 老师断网后重开课达。优先展示上次可用的界面。只缓存静态界面，账本由各设备单独保存。
const version='coda-shell-v1';
const shell=['/','/week','/hours','/admin','/classroom.js','/native.js','/queue.js','/offline.js','/icon.svg','/icon.png','/app.webmanifest'];
self.addEventListener('install',e=>e.waitUntil((async()=>{
 const c=await caches.open(version);
 await c.addAll(shell.map(url=>new Request(url,{cache:'reload'})));
 await self.skipWaiting();
})()));
self.addEventListener('activate',e=>e.waitUntil((async()=>{
 for(const k of await caches.keys())if(k.startsWith('coda-shell-')&&k!==version)await caches.delete(k);
 await self.clients.claim();
})()));
self.addEventListener('fetch',e=>{
 const u=new URL(e.request.url);
 if(e.request.method!=='GET'||u.origin!==location.origin||!shell.includes(u.pathname))return;
 e.respondWith((async()=>{
  const c=await caches.open(version);
  const ac=new AbortController(),timer=setTimeout(()=>ac.abort(),3500);
  try{
   const r=await fetch(e.request,{signal:ac.signal});
   if(!r.ok||r.redirected)throw Error();
   return r;
  }catch{return await c.match(u.pathname)||Response.error()}
  finally{clearTimeout(timer)}
 })());
});

// TZ=America/Los_Angeles node 测试工作流/beijing.cjs
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=fs.readFileSync(__dirname+'/../mac/网页/native.js','utf8');
async function run(day,next){
 let now=Date.parse(day+'T15:59:59Z'),tab,tick,path;
 const noop=()=>{},sheet={open:false},buttons={};
 const window={addEventListener:noop};
 vm.runInNewContext(source,{window,document:{querySelector:noop,addEventListener:noop},
  localStorage:{getItem:()=>1},Date:class extends Date{static now(){return now}},
  setInterval:fn=>tick=fn,structuredClone,fetch:async()=>({ok:true,json:()=>({phone:1,paired:[{no:1,role:'view'}]})})});
 await window.nativeClassroom({view:'today',node:noop,box:noop,group:noop,sheet,
  row:()=>{throw Error('unexpected error')},list:{replaceChildren:noop,append:noop},tools:{replaceChildren:noop},
  button:(label,fn)=>buttons[label]=fn,tabs:fn=>tab=fn,invalidate:noop,
  cached:async key=>{path=key;return {sessions:[],base:[],courses:[],week:key.split('=')[1]}}});
 assert.equal(path,'today?date='+day);
 await tab('week'); now+=1000; tick(); await tab('today');
 assert.equal(path,'today?date='+next);
 await buttons['〈']();await tab('week');now+=86400000;tick();await tab('today');
 assert.equal(path,'today?date='+day);
}
(async()=>{await run('2026-12-27','2026-12-28');await run('2026-07-01','2026-07-02');console.log('OK',process.env.TZ)})();

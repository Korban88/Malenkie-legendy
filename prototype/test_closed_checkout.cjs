// Run: node test_closed_checkout.cjs. No network, no browser/IdP/provider claim.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const html = fs.readFileSync(require('node:path').join(__dirname,'closed-checkout.html'),'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const key = 'legendkids.closed.checkout.v1';
const storage = new Map(), calls = [], queue = [];
let downloaded = [];
function load(){
  const elements = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(m=>[m[1],{value:'',hidden:false,disabled:false,textContent:'',removeAttribute(k){delete this[k]},addEventListener(k,f){this[k]=f}}]));
  elements.order.hidden=true; elements.pay.hidden=true;
  Object.assign(elements.form,{reset(){for(const id of ['name','age','note'])elements[id].value=''}});
  elements.gender.value='neutral'; elements.purpose.value='bedtime'; elements.genre.value='magic'; elements.art.value='watercolor';
  const document={getElementById:id=>elements[id],querySelectorAll:()=>['prepare','open','confirm','download','logout'].map(id=>elements[id]),body:{append(){}},createElement(){return {click(){downloaded.push({href:this.href,name:this.download})},remove(){}}}};
  const sessionStorage={getItem:k=>storage.get(k)??null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
  const fetch=async (path,options)=>{
    assert(path.startsWith('/api/web/'));assert.equal(options.method,'POST');assert.equal(options.credentials,'same-origin');assert.equal(options.cache,'no-store');assert.equal(options.redirect,'error');
    const body=JSON.parse(options.body);calls.push({path,body});const item=queue.shift();assert(item,'unexpected fetch');assert.equal(path,'/api/web/'+item.path);
    if(item.fail)throw Error('network');return new Response(item.pdf?item.data:JSON.stringify(item.data??{}),{status:item.status??200,headers:{'content-type':item.pdf?'application/pdf':'application/json'}});
  };
  vm.runInNewContext(script,{document,sessionStorage,fetch,crypto:webcrypto,URL,setTimeout:(f)=>f(),Number,JSON,Error});
  return elements;
}
function reply(path,data,status=200){queue.push({path,data,status})}
const tick=()=>new Promise(r=>setImmediate(r));
async function submit(e){e.name.value='Тест';e.age.value='7';e.form.submit({preventDefault(){}});await tick();await tick();}
async function click(e,id){await e[id].onclick();}
(async()=>{
 let e=load();reply('first-profile',{},401);await submit(e);assert.match(e.status.textContent,/Войдите/);assert.equal(calls.length,1);
 reply('first-profile',{child_id:9});queue.push({path:'prepare',fail:true});await submit(e);assert.match(e.status.textContent,/Не удалось/);
 e=load();assert.match(e.status.textContent,/ту же анкету/);reply('first-profile',{child_id:9});reply('prepare',{order_id:31,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(e.order.hidden,false);assert.match(e.quote.textContent,/350/);
 const attempts=calls.filter(c=>c.path.endsWith('/prepare'));assert.equal(attempts.length,2);assert.equal(attempts[0].body.client_request_id,attempts[1].body.client_request_id);assert.equal(attempts[0].body.story_mode,'new');assert.equal(attempts[0].body.questionnaire.purpose,'bedtime');assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);
 reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru.evil.invalid/'});await click(e,'open');assert(e.pay.hidden);assert(!e.pay.href);
 reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});await click(e,'open');assert.equal(e.pay.href,'https://yoomoney.ru/test-only');
 e=load();assert.equal(e.order.hidden,false);assert.match(e.quote.textContent,/350/);assert(e.pay.hidden);
 reply('confirm-test-payment',{},503);await click(e,'confirm');assert.match(e.status.textContent,/Не удалось/);
 reply('download-book',{},404);await click(e,'download');assert.match(e.status.textContent,/пока недоступны/);
 reply('confirm-test-payment',{order_id:31,status:'paid'});await click(e,'confirm');assert.match(e.status.textContent,/Оплата подтверждена/);
 queue.push({path:'download-book',pdf:true,data:'bad'});await click(e,'download');assert.equal(downloaded.length,0);
 for(let i=0;i<2;i++){queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');}assert.equal(downloaded.length,2);assert(downloaded.every(x=>x.name==='legendkids.pdf'));
 reply('logout',{status:'signed-out'});await click(e,'logout');assert.equal(storage.size,0);assert.equal(e.entry.hidden,false);
 assert.equal(queue.length,0);console.log('PASS: 401 stops prepare, lost response/reload same key, quote, hostile URL, safe URL, reload recovery, 503 retry, 404, non-PDF reject, two downloads, logout clears tab state. Node VM, mock DOM/HTTP.');
})().catch(e=>{console.error(e);process.exitCode=1});

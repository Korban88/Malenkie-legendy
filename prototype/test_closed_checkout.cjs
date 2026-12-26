// Run: node test_closed_checkout.cjs. No network, no browser/IdP/provider claim.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto,createHash} = require('node:crypto');
// Compute real SHA-256 synchronously inside the mock for deterministic lifecycle scheduling.
const cryptoMock={randomUUID:()=>webcrypto.randomUUID(),subtle:{digest:async (algorithm,bytes)=>{assert.equal(algorithm,'SHA-256');return Uint8Array.from(createHash('sha256').update(bytes).digest()).buffer;}}};
const html = fs.readFileSync(require('node:path').join(__dirname,'closed-checkout.html'),'utf8');
// Static WCAG 2.2 non-text contrast: the empty field must be recognizable on both backgrounds.
function checkFieldContrast(html){
 const style=html.match(/<style>([\s\S]*?)<\/style>/)?.[1];
 if(!style)throw Error('missing stylesheet');
 const rule=style.match(/(?:^|})\s*input,select,textarea\s*\{([^}]+)\}/)?.[1];
 const border=rule?.match(/(?:^|;)border:1px solid (#[\da-f]{6})(?:;|$)/i)?.[1];
 const bg=rule?.match(/(?:^|;)background:(#[\da-f]{3,6})(?:;|$)/i)?.[1];
 const paper=style.match(/--paper:(#[\da-f]{6})(?:;|})/i)?.[1];
 if(!border||!bg||!paper)throw Error('missing field or surrounding color');
 function luminance(hex){
  let s=hex.slice(1);if(s.length===3)s=s.split('').map(c=>c+c).join('');
  const channels=s.match(/../g).map(c=>parseInt(c,16)/255).map(c=>c<=0.04045?c/12.92:((c+0.055)/1.055)**2.4);
  return channels[0]*0.2126+channels[1]*0.7152+channels[2]*0.0722;
 }
 const ratios=[bg,paper].map(c=>{const x=luminance(border),y=luminance(c);return (Math.max(x,y)+0.05)/(Math.min(x,y)+0.05)});
 if(ratios.some(r=>r<3))throw Error('Field border contrast below 3:1: '+ratios.map(r=>r.toFixed(4)).join(', '));
 return ratios;
}
checkFieldContrast(html);
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const key = 'legendkids.closed.checkout.v1';
const storage = new Map(), calls = [], queue = [];
let downloaded = [], navigated = [];
function load(search=''){
  const elements = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(m=>[m[1],{value:'',hidden:false,disabled:false,textContent:'',children:[],focusCount:0,focus(){this.focusCount++},replaceChildren(){this.children=[]},append(x){this.children.push(x)},removeAttribute(k){delete this[k]},addEventListener(k,f){this[k]=f}}]));
  elements.entry.hidden=true; elements.order.hidden=true; elements.recovery.hidden=true; elements.pay.hidden=true; elements['retry-payment'].hidden=true; elements['return-library'].hidden=true; elements['library-download'].hidden=true;
  Object.assign(elements.form,{reset(){for(const id of ['name','age','note','animal','color','hobby','place'])elements[id].value='';for(const [id,value] of Object.entries({gender:'neutral',purpose:'bedtime',genre:'magic',art:'watercolor'}))elements[id].value=value;}});
  elements.gender.value='neutral'; elements.purpose.value='bedtime'; elements.genre.value='magic'; elements.art.value='watercolor';
  const docEvents={},windowEvents={}, timers=new Map();let nextTimer=0;
  const setTimer=(fn,ms)=>{if(ms!==10000){fn();return 0;}const id=++nextTimer;timers.set(id,fn);return id;};
  const clearTimer=id=>timers.delete(id);
  elements.expireLogout=()=>{assert.equal(timers.size,1);const [id,fn]=timers.entries().next().value;timers.delete(id);fn();};
  elements.pendingTimers=()=>timers.size;
  const document={hidden:false,addEventListener(k,f){docEvents[k]=f},getElementById:id=>elements[id],querySelectorAll:()=>['prepare','accept-recovery','open','pay','confirm','retry-payment','download','logout','profiles-open','profiles-more','profiles-back','books-open','books-more','download-library','return-library'].map(id=>elements[id]),body:{append(){}},createElement(){return {click(){downloaded.push({href:this.href,name:this.download})},remove(){}}}};
  const location={search,pathname:'/',hash:'',assign(url){navigated.push(url)}};
  const history={replaceState(state,title,url){location.search=new URL(url,'https://closed.example.invalid').search;}};
  const window={addEventListener(k,f){windowEvents[k]=f},location,history};
  elements.location=location;
  elements.lifecycle={document,docEvents,windowEvents};
  const sessionStorage={getItem:k=>storage.get(k)??null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
  const fetch=async (path,options)=>{
    assert(path.startsWith('/api/web/'));assert.equal(options.method,'POST');assert.equal(options.credentials,'same-origin');assert.equal(options.cache,'no-store');assert.equal(options.redirect,'error');
    const body=JSON.parse(options.body);calls.push({path,body,headers:options.headers,signal:options.signal});const item=queue.shift();assert(item,'unexpected fetch');assert.equal(path,'/api/web/'+item.path);
    if(item.wait)await item.wait;
    if(item.fail)throw Error('network');if(item.bodyWait)return {ok:true,json:()=>item.bodyWait};return new Response(item.pdf?item.data:JSON.stringify(item.data??{}),{status:item.status??200,headers:{...(item.invites?{'x-legend-invite-enabled':'1'}:{}),'content-type':item.pdf?'application/pdf':'application/json',...(item.path==='session-status'&&item.data?.status==='authenticated'?{'x-legend-session-generation':item.generation??'a'.repeat(64)}:{})}});
  };
  vm.runInNewContext(script,{document,window,sessionStorage,fetch,crypto:cryptoMock,TextEncoder,URL,AbortController,setTimeout:setTimer,clearTimeout:clearTimer,Number,JSON,Error});
  return elements;
}
function reply(path,data,status=200){queue.push({path,data,status})}
const tick=()=>new Promise(r=>setImmediate(r));
async function submit(e){e.name.value='Тест';e.age.value='7';e.form.submit({preventDefault(){}});await tick();await tick();}
async function click(e,id){await e[id].onclick();}
(async()=>{
 reply('session-status',{},401);let e=load();await tick();assert(e.entry.hidden);assert(e.order.hidden);assert.match(e.status.textContent,/Войдите/);await submit(e);assert.equal(calls.length,1);
 // A new family can sign in only when the server offers invitation redemption.
 assert(e.invite.hidden);
 queue.push({path:'session-status',data:{},status:401,invites:true});
 e=load();await tick();assert(!e.invite.hidden);assert(e.entry.hidden);
 assert.equal(e['page-heading'].textContent,'Вход по приглашению');
 const inviteSubmit=()=>e['invite-form'].submit({preventDefault(){}});
 e['invite-code'].value='too-short';
 await inviteSubmit();assert.equal(calls.length,2);assert.equal(e['invite-code'].value,'');
 const code='a'.repeat(43);
 e['invite-code'].value=code;
 reply('parent/redeem-invite',{},401);
 await inviteSubmit();assert(!e.invite.hidden);assert(e.entry.hidden);
 assert.equal(e['invite-code'].value,'');assert.equal(storage.size,0);
 e['invite-code'].value=' '+code+' ';
 reply('parent/redeem-invite',{ok:true});
 reply('session-status',{status:'authenticated'});
 await Promise.all([inviteSubmit(),inviteSubmit()]);
 assert.deepEqual(calls.at(-2).body,{code});assert.equal(calls.length,5);
 assert.equal(storage.size,0);assert(e.invite.hidden);assert(!e.entry.hidden);
 assert.equal(e['page-heading'].textContent,'Первая сказка');
 assert(!e.form.hidden && e['profiles-back'].hidden);
 assert.equal(e['invite-code'].value,'');
 reply('session-status',{status:'authenticated'});e=load();await tick();assert(!e.entry.hidden);
 reply('first-profile',{child_id:9});queue.push({path:'prepare',fail:true});await submit(e);assert.match(e.status.textContent,/Не удалось/);
 reply('session-status',{status:'authenticated'});e=load();await tick();assert.match(e.status.textContent,/ту же анкету/);reply('first-profile',{child_id:9});reply('prepare',{order_id:31,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(e.order.hidden,false);assert.match(e.quote.textContent,/350/);
 assert.equal(e['page-heading'].textContent,'Тестовая оплата');
 assert(e.download.hidden && !e.open.hidden);
 assert.equal(e['order-heading'].focusCount,1);assert.equal(e['recovery-heading'].focusCount,0);
 const attempts=calls.filter(c=>c.path.endsWith('/prepare'));assert.equal(attempts.length,2);assert.equal(attempts[0].body.client_request_id,attempts[1].body.client_request_id);assert.equal(attempts[0].body.story_mode,'new');assert.equal(attempts[0].body.questionnaire.purpose,'bedtime');assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);
 reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru.evil.invalid/'});await click(e,'open');assert(e.pay.hidden);assert(!e.pay.href);
 reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});await click(e,'open');assert(!e.pay.hidden);assert(!e.pay.href);
 // A different family must not see the saved order/quote.
 reply('session-status',{},404);e=load();await tick();assert(e.entry.hidden);assert(e.order.hidden);assert.equal(e.quote.textContent,'');
 // Restore price from the server, not from editable tab storage.
 const cached=JSON.parse(storage.get(key));cached.minor_units=100;storage.set(key,JSON.stringify(cached));
 reply('session-status',{status:'authenticated',order_id:31,money:{version:1,currency:'RUB',minor_units:35000}});e=load();await tick();assert.equal(e.order.hidden,false);assert.match(e.quote.textContent,/350/);assert(e.pay.hidden);
 assert.equal(e['order-heading'].focusCount,0);assert.equal(e['recovery-heading'].focusCount,0);
 reply('confirm-test-payment',{},503);await click(e,'confirm');assert.match(e.status.textContent,/Не удалось/);
 // A 404 on an already-open tab must clear the old payment link and recheck ownership.
 reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});await click(e,'open');assert(!e.pay.hidden);
 const verifiedQuote={status:'authenticated',order_id:31,money:{version:1,currency:'RUB',minor_units:42000}};
 let resumeVerification;const verificationDelay=new Promise(r=>resumeVerification=r);
 reply('download-book',{},404);queue.push({path:'session-status',data:verifiedQuote,wait:verificationDelay});
 const verification=click(e,'download');await tick();await tick();
 assert(e.order.hidden);assert.equal(e.quote.textContent,'');assert(e.pay.hidden);assert(!e.pay.href);assert(e.download.disabled);
 resumeVerification();await verification;assert(!e.order.hidden);assert.match(e.quote.textContent,/420/);assert(e.pay.hidden);assert(!e.pay.href);assert.match(e.status.textContent,/пока недоступны/);
 assert.equal(JSON.parse(storage.get(key)).request_id,attempts[0].body.client_request_id);
 for(const status of [401,404,503]){
   reply('open-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});await click(e,'open');
   reply('download-book',{},404);reply('session-status',{},status);await click(e,'download');
   assert(e.entry.hidden);assert(e.order.hidden);assert.equal(e.quote.textContent,'');assert(e.pay.hidden);assert(!e.pay.href);
   assert.equal(JSON.parse(storage.get(key)).order_id,31);
   reply('session-status',verifiedQuote);e=load();await tick();assert(!e.order.hidden);assert(e.pay.hidden);
 }
 reply('confirm-test-payment',{order_id:31,status:'paid'});await click(e,'confirm');assert.match(e.status.textContent,/Оплата подтверждена/);
 assert.equal(e['page-heading'].textContent,'Получение книги');
 assert(!e.download.hidden && e.open.hidden && e['return-library'].hidden);
 queue.push({path:'download-book',pdf:true,data:'bad'});await click(e,'download');assert.equal(downloaded.length,0);
 for(let i=0;i<2;i++){queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');}assert.equal(downloaded.length,2);assert(downloaded.every(x=>x.name==='legendkids.pdf'));
 // A payment action must query the current server state rather than expose an old URL.
 const goodInvoice={order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'};
 reply('open-test-invoice',goodInvoice);await click(e,'open');assert(!e.pay.hidden);assert(!e.pay.href);
 reply('open-test-invoice',goodInvoice);await click(e,'pay');assert.deepEqual(navigated,['https://yoomoney.ru/test-only']);
 reply('open-test-invoice',goodInvoice);await click(e,'open');
 reply('open-test-invoice',{order_id:31,status:'refunded'});await click(e,'pay');assert.equal(navigated.length,1);assert(e.pay.hidden);assert.match(e.status.textContent,/возвращена/);
 assert(e.download.hidden && e['return-library'].hidden);
 assert.equal(e['page-heading'].textContent,'Возврат оплаты');
 reply('open-test-invoice',goodInvoice);await click(e,'open');
 reply('open-test-invoice',{},404);reply('session-status',{},404);await click(e,'pay');assert.equal(navigated.length,1);assert(e.order.hidden);assert(!e.pay.href);
 reply('session-status',verifiedQuote);e=load();await tick();
 // Hide immediately even during an outstanding request; discard its late response.
 let releaseInvoice;const invoiceDelay=new Promise(r=>releaseInvoice=r);
 queue.push({path:'open-test-invoice',data:goodInvoice,wait:invoiceDelay});
 const outstanding=click(e,'open');await tick();
 e.lifecycle.document.hidden=true;e.lifecycle.docEvents.visibilitychange();assert(e.order.hidden);assert(e.pay.hidden);assert.equal(e.quote.textContent,'');
 e.lifecycle.document.hidden=false;reply('session-status',{},404);e.lifecycle.docEvents.visibilitychange();
 releaseInvoice();await outstanding;await tick();await tick();assert(e.order.hidden);assert(e.pay.hidden);assert.equal(navigated.length,1);
 // Return to the same owner through foreground/BFCache: never restore an old URL.
 reply('session-status',verifiedQuote);await e.lifecycle.windowEvents.focus();assert(!e.order.hidden);assert(e.pay.hidden);
 reply('open-test-invoice',goodInvoice);await click(e,'open');e.lifecycle.windowEvents.pagehide();assert(e.order.hidden);assert(e.pay.hidden);
 reply('session-status',verifiedQuote);e.lifecycle.windowEvents.pageshow({persisted:true});await tick();assert(!e.order.hidden);assert(e.pay.hidden);assert(!e.pay.href);
 // A late download after tab invalidation must not expose the old PDF.
 let releaseDownload;const downloadDelay=new Promise(r=>releaseDownload=r);
 queue.push({path:'download-book',pdf:true,data:'%PDF-test',wait:downloadDelay});
 const oldDownload=click(e,'download');await tick();e.lifecycle.document.hidden=true;e.lifecycle.docEvents.visibilitychange();e.lifecycle.document.hidden=false;reply('session-status',{},404);e.lifecycle.docEvents.visibilitychange();
 releaseDownload();await oldDownload;await tick();await tick();assert.equal(downloaded.length,2);assert(e.order.hidden);
 reply('session-status',verifiedQuote);e=load();await tick();
 reply('logout',{status:'signed-out'});await click(e,'logout');assert.equal(storage.size,0);assert.equal(e.entry.hidden,true);
 const afterLogout=calls.length;e.lifecycle.windowEvents.focus();e.lifecycle.windowEvents.pageshow({persisted:true});await tick();assert.equal(calls.length,afterLogout);assert(e.order.hidden);
 storage.set(key,'invalid JSON');e=load();assert(e.entry.hidden);assert(e.logout.disabled);const corruptCalls=calls.length;await click(e,'logout');assert.equal(calls.length,corruptCalls);assert.equal(storage.get(key),'invalid JSON');storage.clear();
 // A late successful session check must not reopen the form after logout.
 let release;const delay=new Promise(r=>release=r);
 queue.push({path:'session-status',data:{status:'authenticated'},wait:delay});e=load();
 assert(e.logout.disabled);const preAuthCalls=calls.length;await click(e,'logout');assert.equal(calls.length,preAuthCalls);release();await tick();assert(!e.logout.disabled);reply('logout',{status:'signed-out'});await click(e,'logout');
 assert(e.entry.hidden);assert(e.order.hidden);assert.match(e.status.textContent,/Вы вышли/);
 // A committed prepare whose response was lost must be restored by its request ID without replaying the questionnaire.
 storage.set(key,JSON.stringify({request_id:'a'.repeat(32)}));
 const beforeReadback=calls.length;
 reply('session-status',{status:'authenticated',checkout_status:'paid',order_id:91,money:{version:1,currency:'RUB',minor_units:35000}});
 e=load();await tick();await tick();
 assert(!e.order.hidden);assert(e.entry.hidden);assert.match(e.quote.textContent,/91/);
 assert.equal(JSON.parse(storage.get(key)).order_id,91);
 assert.equal(calls.length,beforeReadback+1);
 assert.deepEqual(calls[beforeReadback].body,{client_request_id:'a'.repeat(32)});
 // Missing/foreign request never reveals a quote.
 storage.set(key,JSON.stringify({request_id:'b'.repeat(32)}));
 reply('session-status',{status:'authenticated'});e=load();await tick();
 assert(e.order.hidden);assert(!e.entry.hidden);assert.equal(JSON.parse(storage.get(key)).order_id,undefined);
 // Old form generation must accompany both writes and a mismatch clears the view.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('first-profile',{},401);await submit(e);assert(e.entry.hidden);assert.equal(e.name.value,'');assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('first-profile',{child_id:9});reply('prepare',{},401);await submit(e);assert(e.entry.hidden);assert.equal(e.name.value,'');assert.equal(calls.at(-2).headers['X-Legend-Session-Generation'],'a'.repeat(64));assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
  // Logout stays available during an outstanding request and closes locally before readback.
  storage.set(key,JSON.stringify({request_id:'c'.repeat(32),order_id:31,minor_units:35000}));
  reply('session-status',verifiedQuote);e=load();await tick();
  let resolveConfirm,resolveLogout;
  queue.push({path:'confirm-test-payment',data:{order_id:31,status:'paid'},wait:new Promise(r=>resolveConfirm=r)});
  const pendingConfirm=click(e,'confirm');await tick();assert(!e.logout.disabled);
  queue.push({path:'logout',data:{status:'signed-out'},wait:new Promise(r=>resolveLogout=r)});
  const pendingLogout=click(e,'logout');await tick();
  assert(e.entry.hidden);assert(e.order.hidden);assert.equal(e.quote.textContent,'');assert.equal(JSON.parse(storage.get(key)).logout_pending,true);
  assert.match(e.status.textContent,/Проверяем завершение/);
  const sent=calls.length;await click(e,'logout');assert.equal(calls.length,sent);
  resolveConfirm();await pendingConfirm;assert.match(e.status.textContent,/Проверяем завершение/);assert(e.logout.disabled);
  resolveLogout();await pendingLogout;assert.match(e.status.textContent,/Вы вышли/);
  // A failed server logout must not reopen the form and can be retried while locally closed.
  storage.set(key,JSON.stringify({request_id:'d'.repeat(32),order_id:31,minor_units:35000}));
  reply('session-status',verifiedQuote);e=load();await tick();
  let resolvePdf;const downloadsBefore=downloaded.length;
  queue.push({path:'download-book',pdf:true,data:'%PDF-test',wait:new Promise(r=>resolvePdf=r)});
  const pendingPdf=click(e,'download');await tick();assert(!e.logout.disabled);
  queue.push({path:'logout',fail:true});await click(e,'logout');assert(!e.logout.disabled);assert(e.order.hidden);
  assert.match(e.status.textContent,/не подтверждён/);assert.equal(JSON.parse(storage.get(key)).logout_pending,true);
  resolvePdf();await pendingPdf;assert.equal(downloaded.length,downloadsBefore);assert.match(e.status.textContent,/не подтверждён/);
  reply('logout',{status:'signed-out'});await click(e,'logout');assert.match(e.status.textContent,/Вы вышли/);

  // Deadline includes waiting for headers and reading a stalled JSON body.
  for(const phase of ['headers','body']){
    storage.set(key,JSON.stringify({request_id:'e'.repeat(32),order_id:31,minor_units:35000}));
    reply('session-status',verifiedQuote);e=load();await tick();
    let releaseLate;const late=new Promise(r=>releaseLate=r);
    queue.push(phase==='headers'?{path:'logout',data:{status:'signed-out'},wait:late}:{path:'logout',bodyWait:late});
    const pending=click(e,'logout');await tick();assert(e.logout.disabled);assert(e.order.hidden);
    const signal=calls.at(-1).signal;assert(signal);assert(!signal.aborted);
    e.expireLogout();await pending;assert(signal.aborted);assert(!e.logout.disabled);
    assert.match(e.status.textContent,/не подтверждён/);assert.equal(e.pendingTimers(),0);
    // Late success after timeout is not treated as confirmation; retry uses a distinct signal.
    releaseLate({status:'signed-out'});await tick();await tick();
    assert.match(e.status.textContent,/не подтверждён/);assert(e.order.hidden);
    reply('logout',{status:'signed-out'});await click(e,'logout');
    assert.match(e.status.textContent,/Вы вышли/);assert.notEqual(calls.at(-1).signal,signal);
    assert.equal(e.pendingTimers(),0);
  }
  // A reload cannot restore an order or form under the same unrevoked session.
  storage.set(key,JSON.stringify({request_id:'e'.repeat(32),order_id:31,minor_units:35000}));
  reply('session-status',verifiedQuote);e=load();await tick();
  queue.push({path:'logout',fail:true});await click(e,'logout');
  assert.deepEqual(JSON.parse(storage.get(key)),{logout_pending:true,generation:'a'.repeat(64)});
  reply('session-status',{status:'authenticated'});e=load();await tick();
  assert(e.entry.hidden);assert(e.order.hidden);assert.deepEqual(calls.at(-1).body,{});
  assert.match(e.status.textContent,/не подтверждён/);
  queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});e=load();await tick();
  assert(e.entry.hidden);assert(e.order.hidden);assert(e.logout.disabled);assert.equal(JSON.parse(storage.get(key)).generation,'a'.repeat(64));assert.match(e.status.textContent,/Сессия изменилась/);
  // An absent session clears the marker, but does not open the form until a trusted login.
  storage.set(key,JSON.stringify({logout_pending:true,generation:'a'.repeat(64)}));
  reply('session-status',{},401);e=load();await tick();
  assert(e.entry.hidden);assert(e.order.hidden);assert.equal(storage.size,0);
  reply('session-status',{status:'authenticated'});e=load();await tick();assert(!e.entry.hidden);
 // Optional interests are captured at submit, not after the profile request; private values never enter tab storage.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 e.animal.value='  Лиса  ';e.color.value=' Зелёный ';e.hobby.value='Рисование';e.place.value='Лес';
 let finishProfile;queue.push({path:'first-profile',data:{child_id:9},wait:new Promise(r=>finishProfile=r)});
 reply('prepare',{order_id:61,money:{version:1,currency:'RUB',minor_units:35000}});
 await submit(e);assert.equal(calls.at(-1).path,'/api/web/first-profile');e.animal.value='Другое';e.color.value='';finishProfile();await tick();await tick();
 assert.deepEqual(calls.at(-1).body.questionnaire,{purpose:'bedtime',style:'magic',image_style:'watercolor',parent_note:null,favorite_animal:'Лиса',favorite_color:'Зелёный',hobby:'Рисование',favorite_place:'Лес'});
 assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);
 assert.equal(e.animal.value,'');assert.equal(e.color.value,'');assert.equal(e.hobby.value,'');assert.equal(e.place.value,'');
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();e.animal.value='   ';
 reply('first-profile',{child_id:9});reply('prepare',{order_id:62,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.deepEqual(calls.at(-1).body.questionnaire,{purpose:'bedtime',style:'magic',image_style:'watercolor',parent_note:null});
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();e.animal.value='Лиса';e.color.value='Зелёный';e.hobby.value='Рисование';e.place.value='Лес';
 reply('first-profile',{},401);await submit(e);assert(e.entry.hidden);
 for(const id of ['animal','color','hobby','place'])assert.equal(e[id].value,'');
 // Existing profile: no bootstrap, exact owned ID, cursor and generation bound to the session.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('profiles',{profiles:[{child_id:9,name:'Тест',age:7}],next_after_child_id:9});await click(e,'profiles-open');
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));assert(!e['profile-picker'].hidden);assert(e['first-fields'].disabled);
 reply('profiles',{profiles:[{child_id:12,name:'Тест',age:7}],next_after_child_id:null});await click(e,'profiles-more');
 assert.deepEqual(calls.at(-1).body,{after_child_id:9});assert(e['profiles-more'].hidden);assert.equal(e['profile-choice'].children.length,3);
 const beforeChoice=calls.length;await submit(e);assert.equal(calls.length,beforeChoice);
 e['profile-choice'].value='9';e['profile-choice'].change();await submit(e);assert.equal(calls.length,beforeChoice);assert(!storage.has(key));
 reply('books',{books:[],next_after_story_id:null});await click(e,'books-open');const beforeMode=calls.length;await submit(e);assert.equal(calls.length,beforeMode);assert(!storage.has(key));
 e['book-choice'].value='new';reply('prepare',{order_id:63,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).path,'/api/web/prepare');assert.equal(calls.at(-1).body.child_id,9);assert.equal(calls.at(-1).body.story_mode,'new');assert(!('source_story_id' in calls.at(-1).body));assert.equal(e['profile-choice'].children.length,0);
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 let releaseProfiles;queue.push({path:'profiles',data:{profiles:[{child_id:9,name:'Тест',age:7}],next_after_child_id:null},wait:new Promise(r=>releaseProfiles=r)});
 const oldProfiles=click(e,'profiles-open');await tick();reply('logout',{status:'signed-out'});await click(e,'logout');releaseProfiles();await oldProfiles;
 assert(e['profile-picker'].hidden);assert.equal(e['profile-choice'].children.length,0);assert(e.entry.hidden);
 // Select the earlier of two independent books, including a cursor over filtered candidates.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('profiles',{profiles:[{child_id:9,name:'Тест',age:7},{child_id:12,name:'Тест',age:7}],next_after_child_id:null});await click(e,'profiles-open');
 e['profile-choice'].value='9';e['profile-choice'].change();
 reply('books',{books:[{story_id:11,order_id:21,title:'Первая',episode_number:1,can_continue:true}],next_after_story_id:15});await click(e,'books-open');
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));assert.deepEqual(calls.at(-1).body,{child_id:9});
 reply('books',{books:[{story_id:17,order_id:27,title:'Другая',episode_number:1,can_continue:true},{story_id:18,order_id:28,title:'Без текста',episode_number:1,can_continue:false}],next_after_story_id:null});await click(e,'books-more');
 assert.deepEqual(calls.at(-1).body,{child_id:9,after_story_id:15});assert(e['book-choice'].children.at(-1).disabled);
 e['book-choice'].value='18';const beforeBook=calls.length;await submit(e);assert.equal(calls.length,beforeBook);
 e['book-choice'].value='11';reply('prepare',{order_id:64,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.story_mode,'continue');assert.equal(calls.at(-1).body.source_story_id,11);assert.equal(calls.at(-1).body.child_id,9);assert.equal(e['book-choice'].children.length,0);
 // A late response for the first child must not become selectable under the second child.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('profiles',{profiles:[{child_id:9,name:'Тест',age:7},{child_id:12,name:'Тест',age:7}],next_after_child_id:null});await click(e,'profiles-open');
 e['profile-choice'].value='9';e['profile-choice'].change();
 let releaseBooks;queue.push({path:'books',data:{books:[{story_id:11,order_id:21,title:'Первая',episode_number:1,can_continue:true}],next_after_story_id:null},wait:new Promise(r=>releaseBooks=r)});
 const oldBooks=click(e,'books-open');await tick();e['profile-choice'].value='12';e['profile-choice'].change();releaseBooks();await oldBooks;
 assert(e['book-picker'].hidden);assert.equal(e['book-choice'].children.length,0);
 reply('books',{books:[],next_after_story_id:null});await click(e,'books-open');
 assert.deepEqual(calls.at(-1).body,{child_id:12});e['book-choice'].value='new';reply('prepare',{order_id:65,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.story_mode,'new');assert.equal(calls.at(-1).body.child_id,12);assert(!('source_story_id' in calls.at(-1).body));
 // Completed order can leave the tab only after a valid PDF and fresh owner/session readback.
 storage.set(key,JSON.stringify({request_id:'f'.repeat(32),order_id:31,minor_units:35000}));
 reply('session-status',verifiedQuote);e=load();await tick();
 const beforeReturn=calls.length;await click(e,'return-library');assert.equal(calls.length,beforeReturn);assert(e['return-library'].hidden);
 queue.push({path:'download-book',pdf:true,data:'bad'});await click(e,'download');assert(e['return-library'].hidden);
 queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');assert(!e['return-library'].hidden);
 assert(e.open.hidden);assert.equal(e.download.textContent,'Скачать PDF ещё раз');
 assert.equal(e['page-heading'].textContent,'Ваша книга');
 reply('session-status',verifiedQuote);
 reply('profiles',{profiles:[{child_id:9,name:'Тест',age:7},{child_id:12,name:'Тест',age:7}],next_after_child_id:null});
 await click(e,'return-library');assert(!e.entry.hidden);assert(e.order.hidden);assert.equal(e.quote.textContent,'');assert(!storage.has(key));
 assert.equal(e['page-heading'].textContent,'Семейная библиотека');assert(!e['profile-picker'].hidden);assert(e['first-fields'].hidden&&e['first-fields'].disabled);
 assert(e.form.hidden && e['books-open'].hidden && !e['profiles-back'].hidden);
 assert.equal(e['profile-choice'].value,'');assert.equal(e['profile-choice'].children.length,3);
 assert.equal(calls.at(-1).path,'/api/web/profiles');assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 const beforeChoose=calls.length;await submit(e);assert.equal(calls.length,beforeChoose);assert(!storage.has(key));
 // The library permits redelivery even when continuation is unavailable.
 e['profile-choice'].value='9';e['profile-choice'].change();
 reply('books',{books:[{story_id:18,order_id:28,title:'Без текста',episode_number:1,can_continue:false}],next_after_story_id:null});await click(e,'books-open');
 assert(e['book-choice'].children.at(-1).disabled);assert(!e['library-download'].hidden);assert(!e['download-choice'].children.at(-1).disabled);
 // Browsing a library must not implicitly begin a new order.
 assert(e.form.hidden && !e['books-open'].hidden);
 e['book-choice'].value='new';e['book-choice'].change();
 assert(!e.form.hidden);assert.equal(e['story-heading'].textContent,'Какой будет сказка');
 e['book-choice'].value='';e['book-choice'].change();
 assert(e.form.hidden);
 e['download-choice'].value='18';const beforeLibrary=downloaded.length;queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download-library');
 assert.equal(downloaded.length,beforeLibrary+1);assert.deepEqual(calls.at(-1).body,{order_id:28});assert(!storage.has(key));
 reply('download-book',{},404);await click(e,'download-library');assert.equal(downloaded.length,beforeLibrary+1);assert(e.entry.hidden);assert(!storage.has(key));
 // A changed generation cannot release an old order into the entry screen.
 storage.set(key,JSON.stringify({request_id:'f'.repeat(32),order_id:31,minor_units:35000}));
 reply('session-status',verifiedQuote);e=load();await tick();queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');
 queue.push({path:'session-status',data:verifiedQuote,generation:'b'.repeat(64)});await click(e,'return-library');
 assert(e.entry.hidden);assert(e.order.hidden);assert.equal(JSON.parse(storage.get(key)).order_id,31);
 // If the list is unavailable, no new profile is created implicitly. An empty list requires an explicit new-profile choice.
 storage.set(key,JSON.stringify({request_id:'f'.repeat(32),order_id:31,minor_units:35000}));
 reply('session-status',verifiedQuote);e=load();await tick();
 queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');
 reply('session-status',verifiedQuote);queue.push({path:'profiles',fail:true});await click(e,'return-library');
 assert(!e.entry.hidden);assert(!e['profile-picker'].hidden);assert(e['first-fields'].disabled);assert(!storage.has(key));
 const beforeRetry=calls.length;await submit(e);assert.equal(calls.length,beforeRetry);
 reply('profiles',{profiles:[],next_after_child_id:null});await click(e,'profiles-open');
 assert.match(e.status.textContent,/нет сохранённых героев/);assert(e['first-fields'].disabled);
 await click(e,'profiles-back');assert(!e['first-fields'].disabled);assert.equal(e['page-heading'].textContent,'Первая сказка');

 // A hidden draft is restored only after the same trusted generation is verified.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 e.name.value='Synthetic';e.age.value='7';e.note.value='Test note';e.purpose.value='brave';e.animal.value='Fox';
 e.lifecycle.document.hidden=true;e.lifecycle.docEvents.visibilitychange();assert(e.entry.hidden);assert.equal(e.name.value,'');assert.equal(e.purpose.value,'bedtime');
 let finishRecheck;queue.push({path:'session-status',data:{status:'authenticated'},wait:new Promise(r=>finishRecheck=r)});
 e.lifecycle.document.hidden=false;e.lifecycle.docEvents.visibilitychange();await tick();assert(e.entry.hidden);assert.equal(e.note.value,'');
 finishRecheck();await tick();await tick();assert(!e.entry.hidden);assert.equal(e.name.value,'Synthetic');assert.equal(e.age.value,'7');assert.equal(e.note.value,'Test note');assert.equal(e.purpose.value,'brave');assert.equal(e.animal.value,'Fox');assert(!storage.has(key));
 // A different session, including another family, never restores the old form.
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});await e.lifecycle.windowEvents.focus();
 assert(e.entry.hidden&&e.logout.disabled);assert.equal(e.name.value,'');assert.equal(e.note.value,'');assert.equal(e.purpose.value,'bedtime');
 {const n=calls.length;await click(e,'logout');await e.lifecycle.windowEvents.focus();assert.equal(calls.length,n);}
 // A new document may explicitly establish the new trusted session.
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});e=load();await tick();assert(!e.entry.hidden);
 // Denied revalidation destroys the snapshot, even if the original generation later returns.
 e.note.value='Do not restore';reply('session-status',{},401);await e.lifecycle.windowEvents.focus();assert(e.entry.hidden);
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});await e.lifecycle.windowEvents.focus();assert(!e.entry.hidden);assert.equal(e.note.value,'');
 // Exact earlier story, current pagination, and separate read choice survive same-session focus.
 reply('profiles',{profiles:[{child_id:9,name:'Test',age:7},{child_id:12,name:'Test',age:7}],next_after_child_id:12});await click(e,'profiles-open');
 e['profile-choice'].value='9';e['profile-choice'].change();
 reply('books',{books:[{story_id:11,order_id:21,title:'First',episode_number:1,can_continue:true},{story_id:17,order_id:27,title:'Other',episode_number:1,can_continue:true}],next_after_story_id:17});await click(e,'books-open');
 e['book-choice'].value='11';e['download-choice'].value='17';e.note.value='Continue earlier';
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});await e.lifecycle.windowEvents.focus();
 assert.equal(e['profile-choice'].value,'9');assert.equal(e['book-choice'].value,'11');assert.equal(e['download-choice'].value,'17');assert.equal(e.note.value,'Continue earlier');assert(!e['profiles-more'].hidden);assert(!e['books-more'].hidden);assert(!storage.has(key));
 reply('prepare',{order_id:71,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.source_story_id,11);assert.equal(calls.at(-1).body.child_id,9);
 // A successful delivery remains acknowledged only for the same order and generation.
 const quote71={status:'authenticated',order_id:71,money:{version:1,currency:'RUB',minor_units:35000}};
 queue.push({path:'download-book',pdf:true,data:'%PDF-test'});await click(e,'download');assert(!e['return-library'].hidden);
 queue.push({path:'session-status',data:quote71,generation:'b'.repeat(64)});await e.lifecycle.windowEvents.focus();assert(!e['return-library'].hidden);assert(e.pay.hidden);
 queue.push({path:'session-status',data:quote71,generation:'c'.repeat(64)});await e.lifecycle.windowEvents.focus();assert(e['return-library'].hidden);
 // An older successful readback cannot restore a snapshot after a newer denied readback.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();e.note.value='Old draft';
 let releaseOld;queue.push({path:'session-status',data:{status:'authenticated'},wait:new Promise(r=>releaseOld=r)});
 const oldFocus=e.lifecycle.windowEvents.focus();await tick();reply('session-status',{},401);await e.lifecycle.windowEvents.focus();
 releaseOld();await oldFocus;assert(e.entry.hidden);assert.equal(e.note.value,'');
 reply('session-status',{status:'authenticated'});await e.lifecycle.windowEvents.focus();assert(!e.entry.hidden);assert.equal(e.note.value,'');
 // Explicit logout destroys a suspended draft without waiting for a session readback.
 e.note.value='Discard on logout';e.lifecycle.document.hidden=true;e.lifecycle.docEvents.visibilitychange();reply('logout',{status:'signed-out'});await click(e,'logout');assert(e.entry.hidden);assert.equal(e.note.value,'');


 // Refreshes must never silently turn a selected continuation into a new series.
 async function selectedFamily(){
  storage.clear();reply('session-status',{status:'authenticated'});const x=load();await tick();
  reply('profiles',{profiles:[{child_id:9,name:'Test',age:7}],next_after_child_id:9});await click(x,'profiles-open');
  x['profile-choice'].value='9';x['profile-choice'].change();
  reply('books',{books:[{story_id:11,order_id:21,title:'First',episode_number:1,can_continue:true},{story_id:17,order_id:27,title:'Other',episode_number:1,can_continue:true}],next_after_story_id:null});await click(x,'books-open');
  x['book-choice'].value='11';x['download-choice'].value='17';return x;
 }
 e=await selectedFamily();
 reply('profiles',{profiles:[{child_id:12,name:'Test',age:7}],next_after_child_id:null});await click(e,'profiles-more');
 assert.equal(e['profile-choice'].value,'9');assert.equal(e['book-choice'].value,'11');assert.equal(e['download-choice'].value,'17');assert(!e['book-picker'].hidden);
 reply('books',{books:[{story_id:11,order_id:21,title:'First',episode_number:1,can_continue:true},{story_id:17,order_id:27,title:'Other',episode_number:1,can_continue:true}],next_after_story_id:null});await click(e,'books-open');
 assert.equal(e['book-choice'].value,'11');assert.equal(e['download-choice'].value,'17');
 reply('prepare',{order_id:72,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.story_mode,'continue');assert.equal(calls.at(-1).body.source_story_id,11);
 // A missing choice is held across pagination and foreground session verification.
 e=await selectedFamily();
 reply('books',{books:[],next_after_story_id:10});await click(e,'books-open');
 assert.equal(e['book-choice'].value,'11');assert(e['book-choice'].children.find(o=>o.value==='11').disabled);
 let blocked=calls.length;await submit(e);assert.equal(calls.length,blocked);assert(!storage.has(key));
 reply('session-status',{status:'authenticated'});await e.lifecycle.windowEvents.focus();
 assert.equal(e['book-choice'].value,'11');blocked=calls.length;await submit(e);assert.equal(calls.length,blocked);
 reply('books',{books:[{story_id:11,order_id:21,title:'First',episode_number:1,can_continue:true}],next_after_story_id:null});await click(e,'books-more');
 assert.equal(e['book-choice'].value,'11');assert(!e['book-choice'].children.find(o=>o.value==='11').disabled);
 reply('prepare',{order_id:73,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.source_story_id,11);
 // A now-ineligible source blocks ordering until the parent explicitly chooses another option.
 e=await selectedFamily();
 reply('books',{books:[{story_id:11,order_id:21,title:'First',episode_number:1,can_continue:false}],next_after_story_id:null});await click(e,'books-open');
 assert.equal(e['book-choice'].value,'11');blocked=calls.length;await submit(e);assert.equal(calls.length,blocked);
 e['book-choice'].value='new';reply('prepare',{order_id:74,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.story_mode,'new');assert(!('source_story_id' in calls.at(-1).body));
 // Changing to another profile clears the old intent, including a missing continuation.
 e=await selectedFamily();
 reply('books',{books:[],next_after_story_id:null});await click(e,'books-open');
 reply('profiles',{profiles:[{child_id:12,name:'Test',age:7}],next_after_child_id:null});await click(e,'profiles-more');
 e['profile-choice'].value='12';e['profile-choice'].change();assert.equal(e['book-choice'].value,'');assert(e['book-picker'].hidden);
 blocked=calls.length;await submit(e);assert.equal(calls.length,blocked);reply('books',{books:[],next_after_story_id:null});await click(e,'books-open');e['book-choice'].value='new';
 reply('prepare',{order_id:75,money:{version:1,currency:'RUB',minor_units:35000}});await submit(e);
 assert.equal(calls.at(-1).body.child_id,12);assert.equal(calls.at(-1).body.story_mode,'new');assert(!('source_story_id' in calls.at(-1).body));


 // A selected hero on a later page must not become a new story on refresh.
 async function laterHero(){
  storage.clear();reply('session-status',{status:'authenticated'});const x=load();await tick();
  reply('profiles',{profiles:[{child_id:1,name:'Test',age:7}],next_after_child_id:1});await click(x,'profiles-open');
  reply('profiles',{profiles:[{child_id:21,name:'Test',age:7}],next_after_child_id:null});await click(x,'profiles-more');
  x['profile-choice'].value='21';x['profile-choice'].change();
  reply('books',{books:[{story_id:101,order_id:201,title:'Earlier',episode_number:1,can_continue:true}],next_after_story_id:null});await click(x,'books-open');
  x['book-choice'].value='101';x['download-choice'].value='101';return x;
 }
 // Keep the submitted snapshot visible and immutable until the request finishes.
 for(const fail of [false,true]){
  const frozen=await laterHero();
  const ids=['name','age','gender','purpose','genre','art','animal','color','hobby','place','note','profile-choice','book-choice','download-choice','prepare'];
  frozen.note.disabled=true;
  let release;const delay=new Promise(r=>release=r);
  queue.push({path:'prepare',wait:delay,fail,data:{order_id:79,money:{version:1,currency:'RUB',minor_units:35000}}});
  await submit(frozen);
  assert(ids.every(id=>frozen[id].disabled));assert(!frozen.logout.disabled);
  const count=calls.length;await submit(frozen);assert.equal(calls.length,count);
  assert.equal(calls.at(-1).body.child_id,21);assert.equal(calls.at(-1).body.source_story_id,101);
  release();await tick();await tick();
  assert(ids.every(id=>frozen[id].disabled===(id==='note')));assert(!frozen.logout.disabled);
  assert.equal(frozen.order.hidden,fail);
 }
 const firstPage={profiles:[{child_id:1,name:'Test',age:7}],next_after_child_id:1};
 const laterPage={profiles:[{child_id:21,name:'Test',age:7}],next_after_child_id:null};
 const earlierBook={books:[{story_id:101,order_id:201,title:'Earlier',episode_number:1,can_continue:true}],next_after_story_id:null};
 let x=await laterHero();
 reply('profiles',firstPage);await click(x,'profiles-open');
 assert.equal(x['profile-choice'].value,'21');assert(x['profile-choice'].children.find(o=>o.value==='21').disabled);
 assert(x['book-picker'].hidden);assert.equal(x['book-choice'].value,'101');assert.equal(x['download-choice'].value,'');
 let n=calls.length;await submit(x);await click(x,'books-open');assert.equal(calls.length,n);assert(!storage.has(key));
 // The same authenticated session restores even a temporarily missing selection.
 reply('session-status',{status:'authenticated'});await x.lifecycle.windowEvents.focus();
 assert.equal(x['profile-choice'].value,'21');assert.equal(x['book-choice'].value,'101');assert(x['book-picker'].hidden);
 n=calls.length;await submit(x);assert.equal(calls.length,n);
 // On return to page two the exact book remains selected but must be revalidated.
 reply('profiles',laterPage);await click(x,'profiles-more');
 assert.equal(x['profile-choice'].value,'21');assert.equal(x['book-choice'].value,'101');assert(!x['book-picker'].hidden);
 assert(x['book-choice'].children.find(o=>o.value==='101').disabled);
 n=calls.length;await submit(x);assert.equal(calls.length,n);
 reply('books',earlierBook);await click(x,'books-open');assert.equal(x['book-choice'].value,'101');
 reply('prepare',{order_id:76,money:{version:1,currency:'RUB',minor_units:35000}});await submit(x);
 assert.equal(calls.at(-1).body.child_id,21);assert.equal(calls.at(-1).body.story_mode,'continue');assert.equal(calls.at(-1).body.source_story_id,101);
 // An explicit choice of a new story for the recovered hero is still valid.
 x=await laterHero();reply('profiles',firstPage);await click(x,'profiles-open');reply('profiles',laterPage);await click(x,'profiles-more');
 x['book-choice'].value='new';reply('prepare',{order_id:77,money:{version:1,currency:'RUB',minor_units:35000}});await submit(x);
 assert.equal(calls.at(-1).body.child_id,21);assert.equal(calls.at(-1).body.story_mode,'new');assert(!('source_story_id' in calls.at(-1).body));
 // Explicitly choosing a different hero removes the prior intent.
 x=await laterHero();reply('profiles',firstPage);await click(x,'profiles-open');x['profile-choice'].value='1';x['profile-choice'].change();
 assert.equal(x['book-choice'].value,'');assert(x['book-picker'].hidden);
 n=calls.length;await submit(x);assert.equal(calls.length,n);reply('books',{books:[],next_after_story_id:null});await click(x,'books-open');x['book-choice'].value='new';
 reply('prepare',{order_id:78,money:{version:1,currency:'RUB',minor_units:35000}});await submit(x);
 assert.equal(calls.at(-1).body.child_id,1);assert.equal(calls.at(-1).body.story_mode,'new');assert(!('source_story_id' in calls.at(-1).body));
 // A different session generation must discard the entire suspended intent.
 x=await laterHero();reply('profiles',firstPage);await click(x,'profiles-open');
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});await x.lifecycle.windowEvents.focus();
 assert.equal(x['profile-choice'].value,'');assert.equal(x['book-choice'].value,'');assert(x['book-picker'].hidden);
 assert.equal(queue.length,0);

 // Display the complete identity outside the native select; clear on session or profile changes.
 x=await laterHero();
 x['book-choice'].change();x['download-choice'].change();
 assert.match(x['profile-choice-detail'].textContent,/№ 21/);
 assert.equal(x['book-choice-detail'].textContent,'Продолжить: Earlier — часть 1 (№ 101)');
 assert(!x.form.hidden);assert.equal(x['story-heading'].textContent,'Следующая часть');
 assert.equal(x['download-choice-detail'].textContent,'Earlier — часть 1 (№ 101)');
 const longTitle='Приключение в волшебной стране удивительных фонарей <test>';
 const longBooks={books:[{story_id:101,order_id:201,title:longTitle,episode_number:1,can_continue:true},{story_id:202,order_id:302,title:longTitle,episode_number:2,can_continue:true}],next_after_story_id:null};
 reply('books',longBooks);await click(x,'books-open');
 assert.match(x['book-choice-detail'].textContent,/часть 1 \(№ 101\)$/);
 x['book-choice'].value='202';x['book-choice'].change();
 x['download-choice'].value='202';x['download-choice'].change();
 assert.equal(x['book-choice-detail'].textContent,'Продолжить: '+longTitle+' — часть 2 (№ 202)');
 assert.equal(x['download-choice-detail'].textContent,longTitle+' — часть 2 (№ 202)');
 reply('session-status',{status:'authenticated'});await x.lifecycle.windowEvents.focus();
 assert.match(x['book-choice-detail'].textContent,/часть 2 \(№ 202\)$/);
 assert.match(x['download-choice-detail'].textContent,/часть 2 \(№ 202\)$/);
 reply('books',earlierBook);await click(x,'books-open');
 assert.match(x['book-choice-detail'].textContent,/пока недоступна/);
 assert(x.form.hidden);
 assert(x['download-choice-detail'].hidden);assert.equal(x['download-choice-detail'].textContent,'');
 x['book-choice'].value='';x['book-choice'].change();
 assert(x['book-choice-detail'].hidden);assert.equal(x['book-choice-detail'].textContent,'');
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});await x.lifecycle.windowEvents.focus();
 for(const id of ['profile-choice','book-choice','download-choice']){assert(x[id+'-detail'].hidden);assert.equal(x[id+'-detail'].textContent,'');}


 // A lost prepare BEFORE persistence must not silently change the intended source after reload.
 x=await laterHero();
 x.note.value='Synthetic private note';
 queue.push({path:'prepare',fail:true});await submit(x);
 const pending=JSON.parse(storage.get(key)), firstPrepare=calls.at(-1).body;
 assert.equal(firstPrepare.story_mode,'continue');assert.equal(firstPrepare.source_story_id,101);
 assert.deepEqual(Object.keys(pending).sort(),['pending_child','pending_intent','request_id']);
 assert.match(pending.pending_intent,/^[a-f0-9]{64}$/);assert.match(pending.pending_child,/^[a-f0-9]{64}$/);
 assert(!JSON.stringify(pending).includes('Synthetic private note'));
 reply('session-status',{status:'authenticated'});x=load();await tick();
 reply('profiles',laterPage);await click(x,'profiles-open');x['profile-choice'].value='21';x['profile-choice'].change();
 n=calls.length;await submit(x);assert.equal(calls.length,n);assert.match(x.status.textContent,/выберите: начать новую/);assert.deepEqual(JSON.parse(storage.get(key)),pending);
 reply('books',longBooks);await click(x,'books-open');x['book-choice'].value='new';x['book-choice'].change();
 n=calls.length;await submit(x);assert.equal(calls.length,n);assert.match(x.status.textContent,/исходный выбор/);assert.deepEqual(JSON.parse(storage.get(key)),pending);
 x['book-choice'].value='202';x['book-choice'].change();
 n=calls.length;await submit(x);assert.equal(calls.length,n);
 // Same choice in a different generation must also fail closed.
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});x=load();await tick();
 reply('profiles',laterPage);await click(x,'profiles-open');x['profile-choice'].value='21';x['profile-choice'].change();
 reply('books',longBooks);await click(x,'books-open');x['book-choice'].value='101';x['book-choice'].change();
 n=calls.length;await submit(x);assert.equal(calls.length,n);
 // Recover the exact selected source in the original generation, reusing the request ID.
 reply('session-status',{status:'authenticated'});x=load();await tick();
 reply('profiles',laterPage);await click(x,'profiles-open');x['profile-choice'].value='21';x['profile-choice'].change();
 reply('books',longBooks);await click(x,'books-open');x['book-choice'].value='101';x['book-choice'].change();x.note.value='Synthetic private note';
 reply('prepare',{order_id:79,money:{version:1,currency:'RUB',minor_units:35000}});await submit(x);
 assert.equal(calls.at(-1).body.source_story_id,101);assert.equal(calls.at(-1).body.client_request_id,firstPrepare.client_request_id);
 assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);
 // Legacy uncommitted request IDs have no verified intent; do not allow replay.
 storage.set(key,JSON.stringify({request_id:'b'.repeat(32)}));
 reply('session-status',{status:'authenticated'});x=load();await tick();n=calls.length;await submit(x);assert.equal(calls.length,n);
 // If the server did persist the order, restore it instead of requiring a new prepare.
 x=await laterHero();queue.push({path:'prepare',fail:true});await submit(x);
 const pendingReadback=storage.get(key);
 const recoveryQuestionnaire={child_name:'Synthetic',age:7,gender:'neutral',purpose:'bedtime',style:'magic',image_style:'watercolor',favorite_animal:null,favorite_color:null,hobby:null,favorite_place:null,parent_note:'Synthetic saved answers'};
 const recoveredQuote={status:'authenticated',checkout_status:'created',checkout_digest:'f'.repeat(64),checkout_questionnaire:recoveryQuestionnaire,order_id:80,money:{version:1,currency:'RUB',minor_units:35000}};
 const choice={child_id:21,story_mode:'continue',source_story_id:101};
 // A lost prepare response may recover an invoice bound by another tab.
 // It still checks lineage, but must not ask to review the questionnaire again.
 const boundQuote={status:'authenticated',checkout_status:'created',checkout_invoice_bound:true,order_id:80,money:recoveredQuote.money};
 reply('session-status',{...boundQuote,checkout_choice:{...choice,source_story_id:202}});
 x=load();await tick();await tick();assert(x.order.hidden);assert(x.recovery.hidden);assert.equal(storage.get(key),pendingReadback);
 reply('session-status',{...boundQuote,checkout_choice:choice});
 x=load();await tick();await tick();assert(!x.order.hidden);assert(x.recovery.hidden);assert.equal(x['recovery-summary'].textContent,'');
 assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);
 storage.set(key,pendingReadback);
 for(const wrong of [undefined,{...choice,source_story_id:202},{...choice,child_id:22},{...choice,story_mode:'new',source_story_id:null}]){
  reply('session-status',{...recoveredQuote,checkout_choice:wrong});
  x=load();await tick();await tick();assert(x.order.hidden);assert(x.entry.hidden);
  assert.equal(storage.get(key),pendingReadback);assert.match(x.status.textContent,/не совпадает/);
 }
 queue.push({path:'session-status',data:{...recoveredQuote,checkout_choice:choice},generation:'b'.repeat(64)});
 x=load();await tick();await tick();assert(x.order.hidden);assert.equal(storage.get(key),pendingReadback);
 reply('session-status',{...recoveredQuote,checkout_choice:choice});
 x=load();await tick();await tick();assert(x.order.hidden);assert(!x.recovery.hidden);
 assert.match(x['recovery-hint'].textContent,/сохранённую анкету/);
 assert.match(x['recovery-summary'].textContent,/Synthetic saved answers/);
 assert.equal(storage.get(key),pendingReadback);
 n=calls.length;await click(x,'open');assert.equal(calls.length,n);
 x.lifecycle.document.hidden=true;x.lifecycle.docEvents.visibilitychange();
 assert(x.recovery.hidden);assert.equal(x['recovery-summary'].textContent,'');
 x.lifecycle.document.hidden=false;reply('session-status',{...recoveredQuote,checkout_choice:choice});x.lifecycle.docEvents.visibilitychange();await tick();await tick();
 assert(!x.recovery.hidden);assert(x.order.hidden);assert.equal(storage.get(key),pendingReadback);
 assert.equal(x['recovery-heading'].focusCount,0);assert.equal(x['order-heading'].focusCount,0);
 await click(x,'accept-recovery');assert(!x.order.hidden);assert(x.recovery.hidden);assert.equal(x['recovery-summary'].textContent,'');
 assert.equal(x['order-heading'].focusCount,1);
 assert.deepEqual(Object.keys(JSON.parse(storage.get(key))).sort(),['minor_units','order_id','request_id']);

 // A successful initial prepare must review the persisted snapshot, not bypass it.
 const acceptedKnown=storage.get(key);
 for(const wrong of [undefined,{...choice,source_story_id:202},choice]){
  x=await laterHero();
  const proof=wrong===choice?'invalid':'f'.repeat(64);
  reply('prepare',{...recoveredQuote,status:'created',checkout_choice:wrong,checkout_digest:proof});
  await submit(x);assert(x.order.hidden);assert(x.recovery.hidden);
  assert.equal(x['recovery-heading'].focusCount,0);assert.equal(x['order-heading'].focusCount,0);
 }
 x=await laterHero();
 reply('prepare',{...recoveredQuote,status:'created',checkout_choice:choice,checkout_digest:'f'.repeat(64)});
 await submit(x);assert(x.order.hidden);assert(!x.recovery.hidden);
 assert.equal(x['recovery-heading'].focusCount,1);assert.equal(x['order-heading'].focusCount,0);
 assert.match(x['recovery-hint'].textContent,/Сверьте ответы/);
 assert.match(x['recovery-summary'].textContent,/Synthetic saved answers/);
 assert(!storage.get(key).includes('Synthetic saved answers'));
 assert(!storage.get(key).includes('f'.repeat(64)));
 n=calls.length;await click(x,'open');assert.equal(calls.length,n);
 await click(x,'accept-recovery');assert(!x.order.hidden);assert(x.recovery.hidden);
 assert.equal(x['order-heading'].focusCount,1);
 assert(!storage.get(key).includes('f'.repeat(64)));
 reply('open-test-invoice',{},409);await click(x,'open');
 assert.equal(calls.at(-1).body.checkout_digest,'f'.repeat(64));
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 reply('open-test-invoice',{order_id:80,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});await click(x,'open');
 assert.equal(calls.at(-1).body.checkout_digest,'f'.repeat(64));
 reply('open-test-invoice',{order_id:80,status:'verification_required'});await click(x,'open');
 assert.deepEqual(calls.at(-1).body,{order_id:80});
 storage.set(key,acceptedKnown);

 // Reload with a known order ID before an invoice exists: require the same review.
 const knownReadback=storage.get(key);
 reply('session-status',{...recoveredQuote,checkout_choice:choice});
 x=load();await tick();await tick();assert(x.order.hidden);assert(!x.recovery.hidden);
 assert.match(x['recovery-summary'].textContent,/Synthetic saved answers/);
 assert.equal(storage.get(key),knownReadback);
 n=calls.length;await click(x,'open');assert.equal(calls.length,n);
 await click(x,'accept-recovery');assert(!x.order.hidden);assert(x.recovery.hidden);
 assert.equal(x['recovery-summary'].textContent,'');assert.equal(storage.get(key),knownReadback);
 // The server rejects a corrupted saved snapshot instead of offering payment.
 reply('session-status',{},409);x=load();await tick();assert(x.order.hidden);assert(x.recovery.hidden);
 n=calls.length;await click(x,'open');assert.equal(calls.length,n);
 // Verified cancellation is evidence, not an automatic retry or a persisted payment ID.
 storage.clear();storage.set(key,JSON.stringify({request_id:'a'.repeat(32),order_id:31,minor_units:35000}));
 reply('session-status',verifiedQuote);x=load();await tick();
 const cancellation={order_id:31,status:'canceled',checkout_digest:'f'.repeat(64),canceled_payment_id:'12345678-1234-1234-1234-123456789abc'};
 assert(x['retry-payment'].hidden);
 for(const invalid of [{...cancellation,order_id:32},{...cancellation,checkout_digest:'bad'},{...cancellation,canceled_payment_id:'bad'}]){
  reply('confirm-test-payment',invalid);await click(x,'confirm');assert(x['retry-payment'].hidden);
 }
 n=calls.length;reply('confirm-test-payment',cancellation);await click(x,'confirm');
 assert.equal(calls.length,n+1);assert(!x['retry-payment'].hidden);assert(x.pay.hidden);
 assert(!storage.get(key).includes(cancellation.canceled_payment_id));assert(!storage.get(key).includes(cancellation.checkout_digest));
 reply('retry-test-invoice',{order_id:31,status:'payment_required',payment_url:'https://yoomoney.ru/test-only'});
 await click(x,'retry-payment');assert(x['retry-payment'].hidden);assert(!x.pay.hidden);
 assert.deepEqual(calls.at(-1).body,{order_id:31,checkout_digest:cancellation.checkout_digest,canceled_payment_id:cancellation.canceled_payment_id});
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 n=calls.length;await click(x,'retry-payment');assert.equal(calls.length,n);
 // Loss of the retry response cannot trigger a second rotation. Ordinary open resumes the reservation.
 reply('confirm-test-payment',cancellation);await click(x,'confirm');
 queue.push({path:'retry-test-invoice',fail:true});await click(x,'retry-payment');assert(x['retry-payment'].hidden);
 n=calls.length;await click(x,'retry-payment');assert.equal(calls.length,n);
 reply('open-test-invoice',{order_id:31,status:'verification_required'});await click(x,'open');
 assert.deepEqual(calls.at(-1).body,{order_id:31,checkout_digest:cancellation.checkout_digest});
 reply('confirm-test-payment',cancellation);await click(x,'confirm');
 reply('session-status',verifiedQuote);await x.lifecycle.windowEvents.focus();assert(x['retry-payment'].hidden);
 n=calls.length;await click(x,'retry-payment');assert.equal(calls.length,n);
 reply('confirm-test-payment',cancellation);await click(x,'confirm');
 queue.push({path:'session-status',data:verifiedQuote,generation:'b'.repeat(64)});await x.lifecycle.windowEvents.focus();
 assert(x['retry-payment'].hidden&&x.order.hidden&&x.logout.disabled);n=calls.length;await click(x,'retry-payment');await click(x,'logout');assert.equal(calls.length,n);
 // Explicitly reopen the original authenticated order; its stored ID is not lost.
 reply('session-status',verifiedQuote);x=load();await tick();assert(!x.order.hidden);
 reply('confirm-test-payment',cancellation);await click(x,'confirm');
 reply('confirm-test-payment',{order_id:31,status:'refunded'});await click(x,'confirm');assert(x['retry-payment'].hidden);
 // Empty bound documents also fail closed on focus, visibility and BFCache restoration.
 for(const event of ['focus','visibilitychange','pageshow']){
  storage.clear();reply('session-status',{status:'authenticated'});const oldTab=load();await tick();assert(!oldTab.entry.hidden);
  if(event==='visibilitychange'){oldTab.lifecycle.document.hidden=true;oldTab.lifecycle.docEvents.visibilitychange();oldTab.lifecycle.document.hidden=false;}
  if(event==='pageshow')oldTab.lifecycle.windowEvents.pagehide();
  queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});
  if(event==='focus')await oldTab.lifecycle.windowEvents.focus();else if(event==='pageshow'){oldTab.lifecycle.windowEvents.pageshow({persisted:true});await tick();}else{oldTab.lifecycle.docEvents.visibilitychange();await tick();}
  assert(oldTab.entry.hidden&&oldTab.order.hidden&&oldTab.logout.disabled);assert.match(oldTab.status.textContent,/Сессия изменилась/);
  const n=calls.length;await click(oldTab,'logout');await oldTab.lifecycle.windowEvents.focus();assert.equal(calls.length,n);
 }
 // An already saved order must remain recoverable in the original trusted account.
 storage.set(key,JSON.stringify({request_id:'f'.repeat(32),order_id:31,minor_units:35000}));
 reply('session-status',verifiedQuote);e=load();await tick();assert(!e.order.hidden);const savedBoundOrder=storage.get(key);
 queue.push({path:'session-status',data:verifiedQuote,generation:'b'.repeat(64)});await e.lifecycle.windowEvents.focus();
 assert(e.order.hidden&&e.logout.disabled);assert.equal(storage.get(key),savedBoundOrder);
 {const n=calls.length;await click(e,'confirm');await click(e,'logout');assert.equal(calls.length,n);}
 reply('session-status',verifiedQuote);e=load();await tick();assert(!e.order.hidden);assert.equal(storage.get(key),savedBoundOrder);
 // The integrated logout contract rejects stale generations without changing the new session.
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('logout',{},409);await click(e,'logout');assert(e.logout.disabled);assert(e.entry.hidden);
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 assert.equal(JSON.parse(storage.get(key)).generation,'a'.repeat(64));
 const staleCalls=calls.length;await click(e,'logout');assert.equal(calls.length,staleCalls);
 storage.set(key,JSON.stringify({logout_pending:true,generation:null}));
 queue.push({path:'session-status',data:{status:'authenticated'},generation:'b'.repeat(64)});e=load();await tick();
 assert(e.logout.disabled);assert(e.entry.hidden);assert.equal(JSON.parse(storage.get(key)).generation,null);
 const legacyCalls=calls.length;await click(e,'logout');assert.equal(calls.length,legacyCalls);
 storage.clear();reply('session-status',{status:'authenticated'});e=load();await tick();
 reply('logout',{},503);await click(e,'logout');assert(!e.logout.disabled);
 reply('logout',{status:'signed-out'});await click(e,'logout');assert(e.logout.disabled);
 assert.equal(calls.at(-1).headers['X-Legend-Session-Generation'],'a'.repeat(64));
 // Only the six exact tags may enter preparation. A retry must carry the original
 // code even when a fresh tab navigation supplies a different, valid tag.
 for(const code of ['clip_01a','clip_01b','clip_02a','clip_02b','clip_03a','clip_03b']){
  storage.clear();
  reply('session-status',{status:'authenticated'});
  const tagged=load('?utm_content='+code);await tick();
  reply('first-profile',{child_id:9});queue.push({path:'prepare',fail:true});
  await submit(tagged);
  const attempt=calls.at(-1).body;
  assert.equal(attempt.source_code,code);
  assert.equal(tagged.location.search,'');
  assert.equal(JSON.parse(storage.get(key)).pending_source,code);
  assert(!storage.get(key).includes('Тест'));
  assert(!('source_code' in calls.at(-2).body));
  reply('session-status',{status:'authenticated'});
  const retried=load('?utm_content='+(code==='clip_03b'?'clip_01a':'clip_03b'));await tick();
  assert.deepEqual(calls.at(-1).body,{client_request_id:attempt.client_request_id});
  reply('first-profile',{child_id:9});reply('prepare',verifiedQuote);
  await submit(retried);
  assert.deepEqual(calls.at(-1).body,attempt);
  assert(!storage.get(key).includes('clip_'));
  reply('open-test-invoice',goodInvoice);await click(retried,'open');
  assert.deepEqual(calls.at(-1).body,{order_id:31});
 }
 for(const query of ['', '?utm_content=clip_04a','?utm_content=clip_02a&name=Synthetic',
                     '?utm_content=clip_01a&utm_content=clip_03b','?utm_content=clip_01a%0A',
                     '?utm_content=Synthetic','?source_code=clip_02b']){
  storage.clear();reply('session-status',{status:'authenticated'});
  const regular=load(query);await tick();
  reply('first-profile',{child_id:9});queue.push({path:'prepare',fail:true});
  await submit(regular);
  assert(!('source_code' in calls.at(-1).body));
  assert(!('pending_source' in JSON.parse(storage.get(key))));
  assert(!storage.get(key).includes('Synthetic'));
  reply('session-status',{status:'authenticated'});
  const replay=load('?utm_content=clip_02a');await tick();
  reply('first-profile',{child_id:9});reply('prepare',verifiedQuote);
  await submit(replay);
  assert(!('source_code' in calls.at(-1).body));
 }
 storage.set(key,JSON.stringify({request_id:'a'.repeat(32),pending_source:'unrecognized'}));
 const beforeTampering=calls.length;
 const invalidSource=load();await submit(invalidSource);
 assert.equal(calls.length,beforeTampering);assert(invalidSource.entry.hidden);
 assert.equal(queue.length,0);console.log('PASS: existing checkout contracts plus foreground/BFCache revalidation, current invoice before navigation, refund/foreign payment denied, late invoice/PDF discarded, logout remains closed. Node VM, mock DOM/HTTP.');
})().catch(e=>{console.error(e);process.exitCode=1});

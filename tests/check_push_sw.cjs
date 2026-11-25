// Notification lifecycle regressions. No real push provider or device is contacted.
const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
const {MessageChannel}=require('node:worker_threads');
const origin='https://bannedfromheaven.com';
function environment(options={}){
 const events={},notifications=[],badges=[],navigations=[],opened=[],trace=[],state={pending:null};
 const client={url:origin+'/',focused:false,frameType:'top-level',
  navigate:async url=>{trace.push('navigate');if(options.navigateFails)throw Error('Suspended client');client.url=url;navigations.push(url);return client;},
  focus:async()=>{trace.push('focus');if(options.focusFails)throw Error('No activation');return client;}};
 if(options.pageAccepts)client.postMessage=(message,ports)=>{trace.push('message');navigations.push(message.url);ports[0].postMessage({accepted:true});};
 const self={location:{origin},navigator:{setAppBadge:async n=>badges.push(n),clearAppBadge:async()=>badges.push(0)},addEventListener:(name,fn)=>events[name]=fn,registration:{showNotification:async(title,opts)=>notifications.push({title,options:opts})},clients:{matchAll:async()=>{if(options.matchFails)throw Error('No clients');return options.closed?[]:[client];},openWindow:async url=>{opened.push(url);return null;}}};
 let context;
 const imports=()=>{
  vm.runInContext(fs.readFileSync('app/static/push-navigation.js','utf8'),context);
  // Storage is tested with real IndexedDB in the browser checks; isolate worker wake-up logic here.
  self.BFHPushNavigation.remember=async url=>state.pending={id:'test-click',at:Date.now(),url};
 };
 context=vm.createContext({self,URL,Number,Promise,Date,Math,setTimeout,clearTimeout,MessageChannel,importScripts:imports});
 vm.runInContext(fs.readFileSync('app/static/push-sw.js','utf8'),context);
 async function click(notification){let pending;events.notificationclick({notification:{close:()=>{},...notification},waitUntil:p=>pending=p});await pending;}
 async function push(data){let pending;events.push({data:{json:()=>data},waitUntil:p=>pending=p});await pending;return notifications.at(-1).options;}
 return {events,notifications,badges,navigations,opened,trace,state,self,click,push};
}
(async()=>{
 for(const path of ['/messages/12','/jokes/6537','/user/sinner#account-status']){
  const e=environment();const opts=await e.push({title:'Update',body:'Relevant update',url:path,badge:3,tag:'unique'});
  assert.equal(opts.data.url,origin+path);assert.equal(opts.navigate,origin+path);assert.equal(e.badges.at(-1),3);
  await e.click({data:opts.data});assert.equal(e.navigations.at(-1),origin+path);assert.equal(e.trace[0],'focus');
 }
 {
  const e=environment({navigateFails:true,focusFails:true});await e.click({data:{url:'/jokes/6872'}});
  assert.equal(e.opened.at(-1),origin+'/jokes/6872');assert.equal(e.state.pending.url,origin+'/jokes/6872');
 }
 {
  const e=environment({closed:true});await e.click({data:{url:'/jokes/6872'}});
  assert.equal(e.opened.at(-1),origin+'/jokes/6872');assert.equal(e.state.pending.url,origin+'/jokes/6872','Cold starts retain the destination even if openWindow returns null');
 }
 {
  const e=environment({pageAccepts:true,navigateFails:true});await e.click({data:{url:'/jokes/6872'}});
  assert.equal(e.navigations.at(-1),origin+'/jokes/6872');assert.equal(e.opened.length,0);assert.ok(!e.trace.includes('navigate'));
 }
 {
  const e=environment({matchFails:true});await e.click({tag:'joke-ten:6872'});assert.equal(e.opened.at(-1),origin+'/jokes/6872');
 }
 {
  const e=environment();await e.click({data:{url:'https://evil.test/'}});assert.equal(e.navigations.at(-1),origin+'/notifications');
  const opts=await e.push({web_push:8030,notification:{title:'Native alert',body:'New message',navigate:origin+'/messages/99',app_badge:'2',tag:'message:99'}});
  assert.equal(opts.navigate,origin+'/messages/99');assert.equal(e.badges.at(-1),2);
  await e.push({title:'Update',badge:0});assert.equal(e.badges.at(-1),0);
  const nav=e.self.BFHPushNavigation;
  for(const url of ['https://evil.test/','//evil.test/','/auth/logout','javascript:alert(1)'])assert.equal(nav.normalize(url),null);
  assert.equal(nav.validPending({id:'x',at:Date.now()-301000,url:origin+'/jokes/1'}),false);
  assert.equal(nav.validPending({id:'x',at:Date.now()+10000,url:origin+'/jokes/1'}),false);
  assert.equal(nav.validPending({id:'x',at:Date.now(),url:origin+'/jokes/1'}),true);
  assert.equal(e.events.fetch,undefined,'No page interception or offline caching');
 }
 console.log('Notification links: foreground/resume, failed navigation, closed apps, page acknowledgement, lost data, native Safari URLs, badges and URL safety passed.');
})().catch(e=>{console.error(e);process.exit(1)});

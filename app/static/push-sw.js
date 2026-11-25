/* BFH Web Push only: no page caching or offline interception. */
importScripts('/static/push-navigation.js?v=1');
self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));
async function setBadge(count){
  try{if(count>0&&self.navigator.setAppBadge)await self.navigator.setAppBadge(count);else if(self.navigator.clearAppBadge)await self.navigator.clearAppBadge();}catch(_error){}
}
function targetFor(notification){
  const direct=self.BFHPushNavigation.normalize(notification.data?.url);
  if(direct)return direct;
  const joke=/^joke-ten:(\d+)$/.exec(notification.tag||'');
  const message=/^message:(\d+)(?::|$)/.exec(notification.tag||'');
  return self.BFHPushNavigation.normalize(joke?'/jokes/'+joke[1]:message?'/messages/'+message[1]:'/notifications');
}
self.addEventListener('push',event=>{
  let data={};try{const parsed=event.data?.json();if(parsed&&typeof parsed==='object')data=parsed;}catch(_error){}
  const description=data.notification&&typeof data.notification==='object'?data.notification:data;
  const target=targetFor({data:{url:description.navigate||data.url},tag:description.tag||data.tag});
  // Native navigation on newer Safari complements the click handler on other browsers.
  event.waitUntil(Promise.all([
    self.registration.showNotification(description.title||'BannedFromHeaven',{
      body:description.body||'You have an update on BannedFromHeaven.',
      icon:'/static/apple-touch-icon.png',tag:description.tag||data.tag||'bfh-update',
      navigate:target.href,data:{url:target.href},
    }),setBadge(Math.max(0,Number(description.app_badge??data.badge)||0)),
  ]));
});
function bounded(promise,timeout,fallback=null){
  return new Promise(resolve=>{const timer=setTimeout(()=>resolve(fallback),timeout);Promise.resolve(promise).then(value=>{clearTimeout(timer);resolve(value);},()=>{clearTimeout(timer);resolve(fallback);});});
}
async function askPage(client,message){
  if(typeof MessageChannel==='undefined'||!client.postMessage)return false;
  const channel=new MessageChannel();
  try{
    const reply=new Promise(resolve=>{channel.port1.onmessage=event=>resolve(event.data?.accepted===true);});
    client.postMessage(message,[channel.port2]);
    return await bounded(reply,350,false);
  }catch(_error){return false;}finally{channel.port1.close();channel.port2.close();}
}
self.addEventListener('notificationclick',event=>{
  event.notification.close();
  event.waitUntil((async()=>{
    const target=targetFor(event.notification);
    const saved=await self.BFHPushNavigation.remember(target.href);
    const message={type:'BFH_NOTIFICATION_OPEN',url:target.href,id:saved?.id};
    const windows=await self.clients.matchAll({type:'window',includeUncontrolled:true}).catch(()=>[]);
    const candidates=windows.filter(client=>{try{return new URL(client.url).origin===self.location.origin&&client.frameType!=='nested';}catch(_error){return false;}});
    candidates.sort((a,b)=>Number(b.url===target.href)-Number(a.url===target.href)||Number(b.focused)-Number(a.focused));
    // Keep a suspended tab from consuming the user-activation window before openWindow().
    for(const client of candidates.slice(0,1)){
      // Bring suspended iPhone apps to the foreground before asking them to navigate.
      try{await bounded(client.focus(),300);}catch(_error){}
      if(await askPage(client,message))return;
      try{
        const navigated=await bounded(client.navigate(target.href),1200);
        if(navigated){await askPage(navigated,message);try{await bounded(navigated.focus(),300);}catch(_error){}return;}
      }catch(_error){}
    }
    // If iOS launches the manifest start_url instead, the page recovers `saved` from IndexedDB.
    try{const opened=await self.clients.openWindow(target.href);if(opened){await askPage(opened,message);try{await bounded(opened.focus(),300);}catch(_error){}}}catch(_error){}
  })());
});

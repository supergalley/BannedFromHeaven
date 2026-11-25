/* A short-lived, device-local destination survives installed-app cold starts. No page caching. */
(function(root){
  'use strict';
  const DB='bfh-push-navigation',STORE='navigation',KEY='pending',MAX_AGE=5*60*1000;
  function normalize(value,origin=root.location?.origin){
    if(typeof value!=='string'||!value||!origin)return null;
    try{
      const url=new URL(value,origin);
      if(url.origin!==origin||url.username||url.password)return null;
      if(!/^\/(?:jokes\/\d+|messages(?:\/\d+)?|user\/[^/]+|notifications)\/?$/.test(url.pathname))return null;
      return url;
    }catch(_error){return null;}
  }
  function validPending(record,now=Date.now()){
    return Boolean(record&&typeof record.id==='string'&&Number.isFinite(record.at)&&now>=record.at&&now-record.at<=MAX_AGE&&normalize(record.url));
  }
  function open(){
    return new Promise(resolve=>{
      if(!root.indexedDB){resolve(null);return;}
      let finished=false;
      const finish=db=>{if(finished){db?.close();return;}finished=true;clearTimeout(timer);resolve(db);};
      const timer=setTimeout(()=>finish(null),800);
      try{
        const request=root.indexedDB.open(DB,1);
        request.onupgradeneeded=()=>request.result.createObjectStore(STORE);
        request.onsuccess=()=>finish(request.result);
        request.onerror=()=>finish(null);request.onblocked=()=>finish(null);
      }catch(_error){finish(null);}
    });
  }
  async function transact(mode,operation){
    const db=await open();if(!db)return null;
    return new Promise(resolve=>{
      let result=null,done=false,transaction;
      const finish=value=>{if(done)return;done=true;clearTimeout(timer);db.close();resolve(value);};
      const timer=setTimeout(()=>{try{transaction?.abort();}catch(_error){}finish(null);},800);
      try{
        const tx=db.transaction(STORE,mode);transaction=tx;
        tx.oncomplete=()=>finish(result);tx.onerror=()=>finish(null);tx.onabort=()=>finish(null);
        operation(tx.objectStore(STORE),value=>{result=value;});
      }catch(_error){finish(null);}
    });
  }
  async function remember(value){
    const target=normalize(value);if(!target)return null;
    const record={id:Date.now().toString(36)+'-'+Math.random().toString(36).slice(2),at:Date.now(),url:target.href};
    return transact('readwrite',(store,result)=>{store.put(record,KEY);result(record);});
  }
  async function clear(id){
    return transact('readwrite',(store,result)=>{
      const request=store.get(KEY);request.onsuccess=()=>{if(request.result?.id===id){store.delete(KEY);result(true);}};
    });
  }
  async function pending(){
    const record=await transact('readonly',(store,result)=>{const request=store.get(KEY);request.onsuccess=()=>result(request.result);});
    if(validPending(record))return record;
    if(record?.id)await clear(record.id);
    return null;
  }
  const api={normalize,validPending,remember,clear,pending};root.BFHPushNavigation=api;
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  if(typeof document==='undefined'||!root.navigator?.serviceWorker)return;
  let navigating='';
  function openTarget(value,id){
    const target=normalize(value);if(!target)return false;
    if(target.href===root.location.href){if(id)clear(id);return true;}
    // Keep login forms usable. The saved target will be picked up after sign-in.
    if(root.location.pathname.startsWith('/auth/'))return true;
    if(navigating===target.href)return true;
    navigating=target.href;
    try{root.location.assign(target.href);return true;}catch(_error){navigating='';return false;}
  }
  async function recover(){
    if(document.visibilityState==='hidden')return;
    const record=await pending();if(record)openTarget(record.url,record.id);
  }
  root.navigator.serviceWorker.addEventListener('message',event=>{
    if(event.data?.type!=='BFH_NOTIFICATION_OPEN')return;
    try{const source=new URL(event.source.scriptURL);if(source.origin!==root.location.origin||source.pathname!=='/push-sw.js')return;}catch(_error){return;}
    const accepted=openTarget(event.data.url,event.data.id);
    event.ports?.[0]?.postMessage({accepted});event.ports?.[0]?.close();
  });
  root.addEventListener('pageshow',recover);root.addEventListener('focus',recover);root.addEventListener('hashchange',recover);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)recover();});
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',recover);else recover();
})(typeof self!=='undefined'?self:globalThis);

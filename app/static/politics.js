/* Politics is deliberately independent of normal vote handlers and feed cookies. */
(() => {
  'use strict';
  document.querySelectorAll('[data-politics-vote]').forEach(box => {
    let busy = false;
    box.querySelectorAll('[data-politics-value]').forEach(button => {
      async function castVote(value) {
        if (busy) return;
        busy = true;
        const buttons = box.querySelectorAll('[data-politics-value]');
        buttons.forEach(b => { b.disabled = true; });
        const current = Number(box.querySelector('[data-current-vote]')?.dataset.currentVote || (button.getAttribute('aria-pressed') === 'true' ? button.dataset.politicsValue : 0));
        const desired = current === value ? 0 : value;
        try {
          const response = await fetch(`/politics/post/${box.dataset.politicsVote}/vote`, {
            method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content},
            body:JSON.stringify({value:desired}), credentials:'same-origin'
          });
          if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw new Error('Vote could not be saved. Check your sign-in and try again.');
          const data = await response.json();
          box.querySelector('[data-politics-score]').textContent = data.score;
          buttons.forEach(b => { const up = Number(b.dataset.politicsValue) === 1; const active = up ? data.value > 0 : data.value === -1; if (up) { b.dataset.currentVote = data.value; b.textContent = data.value === 2 ? '💥' : '🔥'; } b.setAttribute('aria-pressed',String(active)); b.classList.toggle('active',active); });
          box.querySelector('[data-politics-error]').textContent = '';
        } catch(error) { box.querySelector('[data-politics-error]').textContent = error.message; }
        finally { busy = false; buttons.forEach(b => { b.disabled = false; }); }
      }
      if (Number(button.dataset.politicsValue) !== 1) {
        button.addEventListener('click', () => castVote(-1));
        return;
      }
      let press=null,readyTimer,expiredTimer,suppressUntil=0;
      function restore() { button.textContent=Number(button.dataset.currentVote)===2?'💥':'🔥'; button.classList.remove('politics-charging'); }
      function cancel() {
        clearTimeout(readyTimer);clearTimeout(expiredTimer);press=null;restore();
        window.removeEventListener('pointerup',release);window.removeEventListener('pointermove',move);window.removeEventListener('pointercancel',cancel);
      }
      function move(event) { if(press && event.pointerId===press.id && Math.hypot(event.clientX-press.x,event.clientY-press.y)>12) cancel(); }
      function release(event) {
        if(!press || event.pointerId!==press.id)return;
        const elapsed=performance.now()-press.start;
        cancel();suppressUntil=performance.now()+800;
        if(elapsed>4000){box.querySelector('[data-politics-error]').textContent='Hold expired. Release between 2 and 4 seconds.';return;}
        castVote(elapsed>=2000?2:1);
      }
      button.addEventListener('pointerdown',event=>{
        if(busy || press || event.isPrimary===false || (event.pointerType==='mouse' && event.button!==0))return;
        suppressUntil=performance.now()+6000;
        press={id:event.pointerId,start:performance.now(),x:event.clientX,y:event.clientY};
        button.classList.add('politics-charging');
        readyTimer=setTimeout(()=>{button.textContent='💥';},2000);
        expiredTimer=setTimeout(()=>{button.textContent='⌛';},4001);
        window.addEventListener('pointerup',release);window.addEventListener('pointermove',move);window.addEventListener('pointercancel',cancel);
      });
      button.addEventListener('contextmenu',event=>event.preventDefault());
      button.addEventListener('click',event=>{event.preventDefault();if(performance.now()<suppressUntil)return;castVote(1);});
      button.addEventListener('keydown',event=>{
        if(event.key!==' ' && event.key!=='Enter')return;
        event.preventDefault();if(busy || press || event.repeat)return;
        press={id:'keyboard',start:performance.now()};
        readyTimer=setTimeout(()=>{button.textContent='💥';},2000);
        expiredTimer=setTimeout(()=>{button.textContent='⌛';},4001);
      });
      button.addEventListener('keyup',event=>{if(event.key===' ' || event.key==='Enter'){event.preventDefault();release({pointerId:'keyboard'});}});
      button.addEventListener('blur',cancel);window.addEventListener('blur',cancel);
    });
  });
  const kind = document.getElementById('politics-kind');
  function updateKind() {
    const media = document.getElementById('politics-media');
    document.getElementById('politics-upload').hidden = kind.value === 'jokes';
    media.required = kind.value !== 'jokes';
    media.accept = kind.value === 'memes' ? 'image/jpeg,image/png,image/gif,image/webp' : 'video/mp4,video/webm,video/quicktime';
    const body = document.getElementById('politics-body');
    body.required = kind.value === 'jokes';
    body.maxLength = kind.value === 'jokes' ? 10000 : 500;
  }
  if (kind) { kind.addEventListener('change',updateKind); updateKind(); }
  document.getElementById('politics-submit')?.addEventListener('submit',() => {
    document.getElementById('politics-save').disabled = true;
    document.getElementById('politics-progress').textContent = 'Saving… please keep this page open.';
  });
})();

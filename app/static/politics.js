/* Politics is deliberately independent of normal vote handlers and feed cookies. */
(() => {
  'use strict';
  document.querySelectorAll('[data-politics-vote]').forEach(box => {
    let busy = false;
    box.querySelectorAll('[data-politics-value]').forEach(button => {
      button.addEventListener('click', async () => {
        if (busy) return;
        busy = true;
        const buttons = box.querySelectorAll('[data-politics-value]');
        buttons.forEach(b => { b.disabled = true; });
        const desired = button.getAttribute('aria-pressed') === 'true' ? 0 : Number(button.dataset.politicsValue);
        try {
          const response = await fetch(`/politics/post/${box.dataset.politicsVote}/vote`, {
            method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':document.querySelector('meta[name="csrf-token"]').content},
            body:JSON.stringify({value:desired}), credentials:'same-origin'
          });
          if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw new Error('Vote could not be saved. Check your sign-in and try again.');
          const data = await response.json();
          box.querySelector('[data-politics-score]').textContent = data.score;
          buttons.forEach(b => { const active = Number(b.dataset.politicsValue) === data.value; b.setAttribute('aria-pressed',String(active)); b.classList.toggle('active',active); });
          box.querySelector('[data-politics-error]').textContent = '';
        } catch(error) { box.querySelector('[data-politics-error]').textContent = error.message; }
        finally { busy = false; buttons.forEach(b => { b.disabled = false; }); }
      });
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

(() => {
  'use strict';
  document.addEventListener('submit',async event => {
    const form=event.target.closest('.politics-move-form');
    if (!form) return;
    event.preventDefault();
    const button=form.querySelector('button');
    if (button.disabled || !confirm('Move this post, its votes, comments and reputation to Politics?')) return;
    button.disabled=true;
    const status=form.querySelector('[role="status"]');status.textContent='Moving…';
    try {
      const response=await fetch(form.action,{method:'POST',body:new FormData(form),credentials:'same-origin',headers:{'X-Requested-With':'XMLHttpRequest'}});
      const type=response.headers.get('content-type') || '';
      const data=type.includes('application/json') ? await response.json() : {};
      if (!response.ok || !data.ok) throw new Error(data.error || 'Move failed. Refresh the card and try again.');
      if (document.querySelector('[data-depoliticise-review]')) {
        const card=form.closest('.joke-card');
        const notice=document.createElement('p');notice.className='small text-success';
        const link=document.createElement('a');link.href=data.url;link.textContent='Moved to Politics';notice.append(link);
        card.replaceWith(notice);
        const count=document.querySelector('[data-depoliticise-count]');
        if (count) count.textContent=Math.max(0,Number(count.textContent)-1);
      } else {window.location.assign(data.url);}
    } catch(error) {status.textContent=error.message;button.disabled=false;}
  });
})();
document.addEventListener('click',event=>{document.querySelectorAll('.mod-actions[open]').forEach(menu=>{if(!menu.contains(event.target))menu.open=false;});});
document.addEventListener('keydown',event=>{if(event.key==='Escape')document.querySelectorAll('.mod-actions[open]').forEach(menu=>{menu.open=false;menu.querySelector('summary').focus();});});

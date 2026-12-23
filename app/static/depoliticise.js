(() => {
  'use strict';
  document.querySelectorAll('.depoliticise-picker').forEach(form => {
    const input=form.querySelector('input[type="search"]');
    const hidden=form.querySelector('[name="user_id"]');
    const options=form.querySelector('datalist');
    const status=form.querySelector('[role="status"]');
    let users=[],timer,requestId=0;
    async function search(query) {
      const id=++requestId;
      const response=await fetch(form.dataset.usersUrl+'?q='+encodeURIComponent(query),{credentials:'same-origin'});
      if (!response.ok) throw new Error('Unable to load users. Try again.');
      const data=await response.json();
      if (id!==requestId) return;
      users=data.users;
      options.replaceChildren(...users.map(user => {const option=document.createElement('option');option.value=user.username;return option;}));
    }
    search('').catch(error => {status.textContent=error.message;});
    input.addEventListener('input',() => {
      hidden.value=''; clearTimeout(timer);
      timer=setTimeout(() => search(input.value.trim()).catch(error => {status.textContent=error.message;}),200);
    });
    form.addEventListener('submit',async event => {
      event.preventDefault(); clearTimeout(timer); status.textContent='';
      try {
        await search(input.value.trim());
        const user=users.find(user => user.username.toLowerCase()===input.value.trim().toLowerCase());
        if (!user) throw new Error('Choose a username from the suggestions.');
        hidden.value=user.id;form.submit();
      } catch(error) {status.textContent=error.message;}
    });
  });
})();

(() => {
 const form=document.getElementById('duplicate-search'),results=document.getElementById('duplicate-results');
 let sequence=0;
 async function load(target,mode,q='',id=0){
  try{const response=await fetch(results.dataset.url+'?mode='+mode+'&q='+encodeURIComponent(q));if(!response.ok)throw Error();const data=await response.json();if(mode==='text'&&id!==sequence)return;target.innerHTML=data.html;if(data.warning){const p=document.createElement('p');p.textContent=data.warning;target.prepend(p);}}
  catch(error){target.textContent='Search unavailable. Please try again.';}
 }
 form.addEventListener('submit',event=>{event.preventDefault();load(results,'text',new FormData(form).get('q'),++sequence);});
 load(results,'text','',sequence);load(document.getElementById('duplicate-semantic'),'semantic');
})();

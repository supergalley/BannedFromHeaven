(() => {
  const form=document.getElementById('submitForm');
  if (!form) return;
  let standard=false, objectURL;
  const dialog=document.createElement('dialog');
  dialog.className='bg-dark text-light border rounded p-3';dialog.style.maxWidth='min(650px,95vw)';
  dialog.innerHTML='<div data-preview></div><h2 class="h5 mt-3">Is this a standard joke or a political joke?</h2><label class="me-3"><input type="radio" name="destination" value="political" checked> Political</label><label><input type="radio" name="destination" value="standard"> Standard</label><p role="status" class="text-warning"></p><button type="button" data-send class="btn btn-primary mt-3">Submit</button> <button type="button" data-cancel class="btn btn-secondary mt-3">Cancel</button>';
  document.body.append(dialog);
  dialog.querySelector('[data-cancel]').onclick=()=>dialog.close();
  form.addEventListener('submit',event=>{
    if (standard || form.querySelector('[name="form_action"]')?.value==='save_draft') return;
    event.preventDefault();event.stopImmediatePropagation();
    const preview=dialog.querySelector('[data-preview]');preview.replaceChildren();
    const text=document.createElement('p');text.style.whiteSpace='pre-wrap';text.textContent=form.querySelector('[name="body"]').value;preview.append(text);
    const file=form.querySelector('[name="image"]')?.files[0] || form.querySelector('[name="clip"]')?.files[0];
    if (objectURL) URL.revokeObjectURL(objectURL);
    if(file){const media=document.createElement(file.type.startsWith('video/')?'video':'img');objectURL=URL.createObjectURL(file);media.src=objectURL;media.controls=true;media.style.maxWidth='100%';media.style.maxHeight='350px';preview.append(media);}
    else if(form.querySelector('#draft-clip-existing[data-has-media="1"]')?.dataset.videoUrl){const video=document.createElement('video');video.src=form.querySelector('#draft-clip-existing').dataset.videoUrl;video.controls=true;video.style.maxWidth='100%';preview.append(video);}
    else {const image=form.querySelector('#draft-meme-existing[data-has-media="1"] img, #draft-clip-existing[data-has-media="1"] img');if(image)preview.append(image.cloneNode(true));}
    dialog.querySelector('[value="political"]').checked=true;dialog.showModal();
  },true);
  dialog.querySelector('[data-send]').onclick=async()=>{
    if(dialog.querySelector('[name="destination"]:checked').value==='standard'){standard=true;dialog.close();form.requestSubmit();standard=false;return;}
    const button=dialog.querySelector('[data-send]'),status=dialog.querySelector('[role="status"]');button.disabled=true;status.textContent='Submitting to Politics…';
    try {
      const data=new FormData(form);
      const image=form.querySelector('[name="image"]')?.files[0],clip=form.querySelector('[name="clip"]')?.files[0];
      const kind=clip?'clips':image?'memes':({meme:'memes',clip:'clips',joke:'jokes'}[data.get('joke_type')] || 'jokes');
      data.set('kind',kind);if(image||clip)data.set('media',clip||image);
      const response=await fetch('/politics/submit',{method:'POST',body:data,credentials:'same-origin'});
      if(response.redirected && response.ok){window.location.assign(response.url);return;}
      if(response.status===409){status.replaceChildren();const link=document.createElement('a');link.href='/politics/party';link.target='_blank';link.rel='noopener';link.textContent='Choose your affiliation in a new tab, then press Submit here again.';status.append(link);return;}
      throw new Error('Submission failed. Your post is still here; check the media size and try again.');
    } catch(error){status.textContent=error.message;}finally{button.disabled=false;}
  };
})();

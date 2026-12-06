/* Local-only rectangular meme cropping; no image leaves the browser until submission. */
(function(root){
  'use strict';
  const FULL={left:0,top:0,right:1,bottom:1};
  function suggest(data,width,height){
    if(width<16||height<16||data.length!==width*height*4)return {...FULL};
    const pixel=(x,y)=>{const i=(y*width+x)*4;return [data[i],data[i+1],data[i+2],data[i+3]];};
    const corners=[pixel(0,0),pixel(width-1,0),pixel(0,height-1),pixel(width-1,height-1)];
    const transparent=corners.every(p=>p[3]<24),background=corners[0];
    if(!transparent){
      if(corners.some(p=>p[3]<240||p.some((v,i)=>i<3&&Math.abs(v-background[i])>12)))return {...FULL};
      if(!(background.slice(0,3).every(v=>v>220)||background.slice(0,3).every(v=>v<35)))return {...FULL};
    }
    let left=width,top=height,right=-1,bottom=-1;
    for(let y=0;y<height;y++)for(let x=0;x<width;x++){
      const i=(y*width+x)*4,alpha=data[i+3];
      const content=transparent?alpha>24:alpha>24&&Math.max(Math.abs(data[i]-background[0]),Math.abs(data[i+1]-background[1]),Math.abs(data[i+2]-background[2]))>12;
      if(content){left=Math.min(left,x);top=Math.min(top,y);right=Math.max(right,x);bottom=Math.max(bottom,y);}
    }
    if(right<left)return {...FULL};
    // A safety margin and conservative limits help keep captions and thin outlines intact.
    const padding=Math.max(2,Math.ceil(Math.max(width,height)*.012));
    const box={left:Math.max(0,left-padding)/width,top:Math.max(0,top-padding)/height,right:Math.min(width,right+padding+1)/width,bottom:Math.min(height,bottom+padding+1)/height};
    if(box.left>.25||box.top>.25||1-box.right>.25||1-box.bottom>.25)return {...FULL};
    if(box.left+box.top+1-box.right+1-box.bottom<.025)return {...FULL};
    return box;
  }
  function moveEdge(box,edge,value,minX=.01,minY=.01){
    const next={...box};
    if(edge==='left')next.left=Math.max(0,Math.min(box.right-minX,value));
    if(edge==='right')next.right=Math.min(1,Math.max(box.left+minX,value));
    if(edge==='top')next.top=Math.max(0,Math.min(box.bottom-minY,value));
    if(edge==='bottom')next.bottom=Math.min(1,Math.max(box.top+minY,value));
    return next;
  }
  const api={suggest,moveEdge};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  if(typeof document==='undefined')return;
  root.BFHMemeCrop=api;
  const dialog=document.getElementById('meme-crop-dialog');if(!dialog||!dialog.showModal){api.choose=async file=>file;api.cancel=()=>{};return;}
  const stage=dialog.querySelector('.meme-crop-stage'),wrap=dialog.querySelector('.meme-crop-image-wrap');
  const preview=dialog.querySelector('img'),selection=dialog.querySelector('.meme-crop-selection');
  const info=dialog.querySelector('[data-crop-info]'),suggestion=dialog.querySelector('[data-crop-suggestion]');
  const use=dialog.querySelector('[data-crop-use]'),error=dialog.querySelector('[data-crop-error]');
  const sources=new WeakMap();let active=null,revision=0,drag=null;
  function finish(file){
    const current=active;if(!current)return;
    active=null;drag=null;if(dialog.open)dialog.close();preview.removeAttribute('src');URL.revokeObjectURL(current.url);current.resolve(file);
  }
  api.cancel=()=>{revision++;if(active)finish(active.original);};
  function render(){
    if(!active)return;
    const b=active.box,w=active.image.naturalWidth,h=active.image.naturalHeight;
    Object.assign(selection.style,{left:b.left*100+'%',top:b.top*100+'%',width:(b.right-b.left)*100+'%',height:(b.bottom-b.top)*100+'%'});
    const masks={top:[0,0,1,b.top],bottom:[0,b.bottom,1,1-b.bottom],left:[0,b.top,b.left,b.bottom-b.top],right:[b.right,b.top,1-b.right,b.bottom-b.top]};
    for(const [name,values] of Object.entries(masks)){const el=dialog.querySelector('[data-crop-mask="'+name+'"]');Object.assign(el.style,{left:values[0]*100+'%',top:values[1]*100+'%',width:values[2]*100+'%',height:values[3]*100+'%'});}
    const sw=Math.ceil(b.right*w)-Math.floor(b.left*w),sh=Math.ceil(b.bottom*h)-Math.floor(b.top*h);
    info.textContent=sw+' × '+sh+' pixels selected';
    selection.querySelectorAll('[data-crop-edge]').forEach(el=>{const edge=el.dataset.cropEdge,value=Math.round(b[edge]*100);el.setAttribute('aria-valuenow',value);el.setAttribute('aria-valuetext',value+'% from '+(['left','right'].includes(edge)?'left':'top'));});
  }
  function layout(){
    if(!active)return;
    const width=Math.max(80,stage.clientWidth-48),height=Math.max(100,Math.min(520,root.innerHeight*.5));
    const scale=Math.min(width/active.image.naturalWidth,height/active.image.naturalHeight);
    wrap.style.width=Math.max(1,Math.floor(active.image.naturalWidth*scale))+'px';wrap.style.height=Math.max(1,Math.floor(active.image.naturalHeight*scale))+'px';render();
  }
  api.choose=async file=>{
    const token=++revision;if(active)finish(active.original);
    const previous=sources.get(file),original=previous?.original||file;
    const url=URL.createObjectURL(original),image=new Image();
    try{await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('Image preview timed out')),10000);image.onload=()=>{clearTimeout(timer);resolve();};image.onerror=()=>{clearTimeout(timer);reject(new Error('Image preview failed'));};image.src=url;});}catch(_error){URL.revokeObjectURL(url);return original;}
    if(token!==revision){URL.revokeObjectURL(url);return original;}
    let box=previous?.box||{...FULL};
    if(!previous){
      try{
        const scale=Math.min(1,384/Math.max(image.naturalWidth,image.naturalHeight)),canvas=document.createElement('canvas');
        canvas.width=Math.max(1,Math.round(image.naturalWidth*scale));canvas.height=Math.max(1,Math.round(image.naturalHeight*scale));
        const context=canvas.getContext('2d',{willReadFrequently:true});context.drawImage(image,0,0,canvas.width,canvas.height);box=suggest(context.getImageData(0,0,canvas.width,canvas.height).data,canvas.width,canvas.height);
      }catch(_error){box={...FULL};}
    }
    return new Promise(resolve=>{
      active={original,image,url,box,resolve};preview.src=url;use.disabled=false;error.textContent='';
      const trimmed=box.left+box.top+1-box.right+1-box.bottom>.001;
      suggestion.textContent=previous?'Your previous crop is selected. Adjust any border.':trimmed?'Suggested border trim. Check that all text is included.':'Full image selected. Drag the borders inward to crop.';
      dialog.querySelector('[data-crop-gif]').hidden=!(original.type==='image/gif'||/\.gif$/i.test(original.name));
      try{dialog.showModal();layout();}catch(_error){finish(original);}
    });
  };
  dialog.addEventListener('pointerdown',event=>{
    const edge=event.target.closest('[data-crop-edge]');if(!edge||!active||use.disabled)return;
    event.preventDefault();edge.focus({preventScroll:true});edge.setPointerCapture(event.pointerId);
    drag={id:event.pointerId,edge:edge.dataset.cropEdge,x:event.clientX,y:event.clientY,box:{...active.box},rect:wrap.getBoundingClientRect()};
  });
  dialog.addEventListener('pointermove',event=>{
    if(!active||!drag||drag.id!==event.pointerId)return;
    event.preventDefault();const horizontal=['left','right'].includes(drag.edge),delta=horizontal?(event.clientX-drag.x)/drag.rect.width:(event.clientY-drag.y)/drag.rect.height;
    active.box=moveEdge(drag.box,drag.edge,drag.box[drag.edge]+delta,Math.min(.1,8/active.image.naturalWidth),Math.min(.1,8/active.image.naturalHeight));render();
  });
  ['pointerup','pointercancel','lostpointercapture'].forEach(name=>dialog.addEventListener(name,event=>{if(drag?.id===event.pointerId)drag=null;}));
  dialog.addEventListener('keydown',event=>{
    const edge=event.target.closest('[data-crop-edge]');if(!edge||!active||!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].includes(event.key))return;
    event.preventDefault();const name=edge.dataset.cropEdge,step=event.shiftKey ? .05 : .005;
    const delta=['ArrowLeft','ArrowUp'].includes(event.key)?-step:step;
    const value=event.key==='Home'?0:event.key==='End'?1:active.box[name]+delta;
    active.box=moveEdge(active.box,name,value,Math.min(.1,8/active.image.naturalWidth),Math.min(.1,8/active.image.naturalHeight));render();
  });
  dialog.querySelectorAll('[data-crop-full]').forEach(button=>button.addEventListener('click',()=>{if(active)finish(active.original);}));
  dialog.addEventListener('cancel',event=>{event.preventDefault();if(active)finish(active.original);});
  use.addEventListener('click',async()=>{
    const current=active;if(!current||use.disabled)return;
    const b=current.box,w=current.image.naturalWidth,h=current.image.naturalHeight;
    const left=Math.floor(b.left*w),top=Math.floor(b.top*h),sw=Math.max(1,Math.ceil(b.right*w)-left),sh=Math.max(1,Math.ceil(b.bottom*h)-top);
    if(left===0&&top===0&&sw===w&&sh===h){finish(current.original);return;}
    use.disabled=true;error.textContent='Preparing crop…';
    try{
      const canvas=document.createElement('canvas'),scale=Math.min(1,4096/Math.max(sw,sh),Math.sqrt(16000000/(sw*sh)));
      canvas.width=Math.max(1,Math.round(sw*scale));canvas.height=Math.max(1,Math.round(sh*scale));
      canvas.getContext('2d').drawImage(current.image,left,top,sw,sh,0,0,canvas.width,canvas.height);
      const type=current.original.type==='image/jpeg'?'image/jpeg':'image/png';
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,type,.94));if(!blob)throw Error('Could not create crop');
      if(active!==current)return;
      const name=(current.original.name||'image').replace(/\.[^/.]+$/,'')+'-cropped.'+(blob.type==='image/jpeg'?'jpg':'png');
      const file=new File([blob],name,{type:blob.type,lastModified:Date.now()});sources.set(file,{original:current.original,box:{...b}});finish(file);
    }catch(_error){if(active===current){use.disabled=false;error.textContent='Could not prepare this crop. Try a larger selection or use Full Image.';}}
  });
  root.addEventListener('resize',layout);if(root.ResizeObserver)new ResizeObserver(layout).observe(stage);
})(typeof window!=='undefined'?window:globalThis);

/* SPDX-License-Identifier: MIT — Hammer-Time renderer. */
(function(root){
  'use strict';
  const atlas=new Image();atlas.src='/static/arcade/hammer-characters.png';
  function sprite(ctx,kind,x,y,frame,facing=1,walking=false){
    ctx.save();ctx.translate(x,y);ctx.scale(kind===0?facing:-facing,1);
    const bounce=walking?Math.sin(frame*.45)*1.5:0;
    if(atlas.complete&&atlas.naturalWidth){
      const cell=atlas.naturalWidth/2,cellH=atlas.naturalHeight/2;
      // Tight source rectangles retain all four characters while removing atlas margins.
      const bounds=[[.19,.01,.49,.96],[.26,.01,.44,.96],[.29,.01,.38,.96],[.25,.01,.45,.96]][kind];
      const [bx,by,bw,bh]=bounds,h=kind===0?96:90,w=h*(bw*cell)/(bh*cellH);
      ctx.drawImage(atlas,(kind%2+bx)*cell,(Math.floor(kind/2)+by)*cellH,bw*cell,bh*cellH,-w/2,-h+bounce,w,h);
    }else{
      ctx.fillStyle=['#d5d0c6','#ea6db5','#ecab60','#e54b52'][kind];ctx.fillRect(-13,-64,26,64);ctx.beginPath();ctx.arc(0,-76,13,0,Math.PI*2);ctx.fill();
    }
    ctx.restore();
  }
  function mallet(ctx,x,y,swing,facing,frame,rapid=false){
    ctx.save();ctx.translate(x+facing*12,y-55);ctx.scale(facing*(rapid?1.18:1),rapid?1.12:1);
    const angle=swing?-.9+(12-swing)/12*2.1:-.65;
    ctx.rotate(angle);ctx.lineCap='round';
    ctx.strokeStyle='#2b160c';ctx.lineWidth=10;ctx.beginPath();ctx.moveTo(0,5);ctx.lineTo(28,-42);ctx.stroke();
    ctx.strokeStyle='#bf8655';ctx.lineWidth=6;ctx.stroke();
    const wood=ctx.createLinearGradient(12,-70,12,-35);wood.addColorStop(0,'#f0bd79');wood.addColorStop(.5,'#b86e36');wood.addColorStop(1,'#724022');ctx.fillStyle=wood;
    ctx.strokeStyle='#382316';ctx.lineWidth=2;ctx.beginPath();ctx.roundRect(6,-65,48,29,5);ctx.fill();ctx.stroke();
    ctx.strokeStyle='#f0cc90';ctx.lineWidth=2;for(const px of [14,45]){ctx.beginPath();ctx.moveTo(px,-62);ctx.lineTo(px,-39);ctx.stroke();}
    ctx.restore();
    if(swing>=3&&swing<=10){ctx.save();ctx.strokeStyle='#ffdf8b99';ctx.lineWidth=3;ctx.beginPath();ctx.ellipse(x+facing*42,y-51,37,27,0,-1.8,1.1);ctx.stroke();ctx.restore();}
  }
  function star(ctx,x,y,size){ctx.beginPath();for(let i=0;i<10;i++){const angle=i*Math.PI/5-Math.PI/2,r=i%2?size*.4:size;const px=x+Math.cos(angle)*r,py=y+Math.sin(angle)*r;if(i)ctx.lineTo(px,py);else ctx.moveTo(px,py);}ctx.closePath();ctx.fill();}
  const hazardIcons=new Map();
  function hazardIcon(kind){
    if(hazardIcons.has(kind))return hazardIcons.get(kind);
    const image=document.createElement('canvas');image.width=48;image.height=48;
    const c=image.getContext('2d');c.translate(24,24);c.font='36px "Apple Color Emoji","Segoe UI Emoji","Noto Color Emoji",sans-serif';c.textAlign='center';c.textBaseline='middle';
    const glyph=kind?'☣️':'🧬',missing=c.measureText('\u{10FFFF}').width;
    if(Math.abs(c.measureText(glyph).width-missing)>.5){c.fillStyle=kind?'#e7ff72':'#ff9ad6';c.fillText(glyph,0,2);}
    else if(kind){
      // Native emoji are absent on some browsers; keep a readable biohazard emblem.
      c.strokeStyle='#e7ff72';c.lineWidth=3.3;
      for(let i=0;i<3;i++){const angle=-Math.PI/2+i*Math.PI*2/3;c.beginPath();c.arc(Math.cos(angle)*8,Math.sin(angle)*8,10,angle+.55,angle+Math.PI*2-.55);c.stroke();}
      c.beginPath();c.arc(0,0,6,0,Math.PI*2);c.stroke();c.fillStyle='#e7ff72';c.beginPath();c.arc(0,0,2.7,0,Math.PI*2);c.fill();
    }else{
      c.lineCap='round';c.lineWidth=2;
      for(let y=-15;y<=15;y+=5){const x=Math.sin(y*.22)*9;c.strokeStyle='#ffe3a1';c.beginPath();c.moveTo(-x,y);c.lineTo(x,y);c.stroke();}
      for(const side of [-1,1]){c.strokeStyle=side<0?'#ff8bd2':'#83e9ff';c.lineWidth=3;c.beginPath();for(let y=-17;y<=17;y++){const x=side*Math.sin(y*.22)*9;if(y===-17)c.moveTo(x,y);else c.lineTo(x,y);}c.stroke();}
    }
    hazardIcons.set(kind,image);return image;
  }
  function draw(ctx,s){
    const cam=s.camera/100;
    const sky=ctx.createLinearGradient(0,0,0,640);sky.addColorStop(0,'#191827');sky.addColorStop(.65,'#71505c');sky.addColorStop(1,'#302431');ctx.fillStyle=sky;ctx.fillRect(0,0,480,640);
    ctx.fillStyle='#ffdeb0';ctx.beginPath();ctx.arc(395-cam*.015%160,92,27,0,Math.PI*2);ctx.fill();
    for(let i=-1;i<9;i++){
      const x=i*92-(cam*.25%92),h=155+((i+20)*37%90);
      ctx.fillStyle=i%2?'#282431':'#342b3a';ctx.fillRect(x,360-h,86,h+190);
      for(let row=0;row<5;row++)for(let col=0;col<3;col++){ctx.fillStyle=(row+col+i)%3?'#d7a36a55':'#171c2b';ctx.fillRect(x+12+col*24,380-h+row*32,11,17);}
    }
    for(let i=-1;i<5;i++){
      const x=i*190-(cam*.6%190);ctx.fillStyle='#111724';ctx.fillRect(x,495,180,55);ctx.fillStyle='#e4b56a';ctx.fillRect(x+8,495,164,5);
      ctx.fillStyle='#172334';ctx.fillRect(x+16,509,148,40);
    }
    ctx.fillStyle='#322c36';ctx.fillRect(0,550,480,90);ctx.fillStyle='#bd9e86';ctx.fillRect(0,550,480,8);
    ctx.strokeStyle='#665160';ctx.lineWidth=1;for(let x=-(cam%48);x<480;x+=48){ctx.beginPath();ctx.moveTo(x,560);ctx.lineTo(x-30,640);ctx.stroke();}for(let y=580;y<640;y+=25){ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(480,y);ctx.stroke();}
    for(const p of s.platforms){const x=p.x/100-cam,y=p.y/100;ctx.fillStyle='#3a303c';ctx.fillRect(x,y,p.w/100,16);ctx.fillStyle='#e3b775';ctx.fillRect(x,y,p.w/100,5);ctx.fillStyle='#6a4c45';ctx.fillRect(x+10,y+16,9,550-y-16);ctx.fillRect(x+p.w/100-19,y+16,9,550-y-16);}
    for(const crate of s.crates){
      const x=crate.x/100-cam,y=crate.y/100;ctx.fillStyle='#9b653c';ctx.fillRect(x-14,y-28,28,28);ctx.strokeStyle='#e4b773';ctx.lineWidth=3;ctx.strokeRect(x-14,y-28,28,28);ctx.beginPath();ctx.moveTo(x-11,y-25);ctx.lineTo(x+11,y-3);ctx.moveTo(x+11,y-25);ctx.lineTo(x-11,y-3);ctx.stroke();
    }
    for(const p of s.pickups){
      const x=p.x/100-cam,y=p.y/100+Math.sin(s.frame*.1+p.x)*3;
      ctx.save();ctx.shadowColor=['#72d9ff','#ffcf59','#ff7290'][p.kind];ctx.shadowBlur=14;ctx.fillStyle='#122432';ctx.beginPath();ctx.arc(x,y,15,0,Math.PI*2);ctx.fill();ctx.strokeStyle=ctx.shadowColor;ctx.lineWidth=2;ctx.stroke();ctx.shadowBlur=0;ctx.fillStyle=ctx.strokeStyle;ctx.textAlign='center';ctx.textBaseline='middle';ctx.font='bold 17px system-ui';
      if(p.kind===0){ctx.beginPath();ctx.moveTo(x-7,y-7);ctx.lineTo(x+7,y-7);ctx.lineTo(x+6,y+3);ctx.lineTo(x,y+9);ctx.lineTo(x-6,y+3);ctx.closePath();ctx.fill();}
      else ctx.fillText(p.kind===1?'⚒':'♥',x,y);ctx.restore();
    }
    for(const e of s.opponents){
      const x=e.x/100-cam,y=e.y/100,direction=s.x>=e.x?1:-1;
      ctx.save();if(s.frame<e.stunned_until)ctx.globalAlpha=.65;sprite(ctx,e.kind+1,x,y,s.frame,direction,!e.windup);ctx.restore();
      if(e.kind===2){ctx.fillStyle='#1a1724';ctx.fillRect(x-12,y-103,24,5);ctx.fillStyle=e.hp>1?'#fc8fc8':'#ffc36c';ctx.fillRect(x-11,y-102,(e.hp/2)*22,3);}
      if(e.windup){
        ctx.save();ctx.strokeStyle='#ff8999';ctx.fillStyle='#ffe7a1';ctx.lineWidth=2;ctx.beginPath();ctx.arc(x+e.aim*10,y-42,7+Math.sin(s.frame*.6)*3,0,Math.PI*2);ctx.stroke();ctx.font='bold 19px system-ui';ctx.textAlign='center';ctx.fillText('!',x,y-112);ctx.restore();
      }
    }
    for(const h of s.hazards){
      const age=s.frame-h.at,x=h.x/100-cam,y=h.y/100;
      ctx.save();ctx.globalAlpha=Math.min(1,(h.ttl-age)/8);ctx.shadowColor=h.friendly?'#81e4ff':h.kind?'#d7ff62':'#ff77cd';ctx.shadowBlur=8;ctx.fillStyle=h.friendly?'#174c60':'#342037';ctx.beginPath();ctx.arc(x,y,10,0,Math.PI*2);ctx.fill();ctx.shadowBlur=0;ctx.fillStyle=h.friendly?'#b9efff':h.kind?'#e7ff72':'#ff9ad6';ctx.drawImage(hazardIcon(h.kind),x-12,y-12,24,24);ctx.restore();
    }
    for(const e of s.effects){
      const age=s.frame-e.at,progress=age/24,x=e.x/100-cam+age*e.direction*3,y=e.y/100-Math.sin(progress*Math.PI)*45;
      ctx.save();ctx.globalAlpha=1-progress;if(e.kind>=0)sprite(ctx,e.kind+1,x,y,s.frame,-e.direction);ctx.fillStyle='#ffe19a';
      for(let j=0;j<3;j++)star(ctx,x+Math.cos(age*.3+j*2.1)*23,y-90+Math.sin(age*.3+j*2.1)*8,5);
      ctx.font='bold 17px system-ui';ctx.textAlign='center';ctx.fillText('+'+e.points,x,y-110);ctx.restore();
    }
    const x=s.x/100-cam,y=s.y/100;
    if(s.frame<s.dash_until){for(let i=3;i>0;i--){ctx.save();ctx.globalAlpha=.09*(4-i);sprite(ctx,0,x-s.facing*i*13,y,s.frame,s.facing,true);ctx.restore();}}
    if(s.frame>=s.invulnerable_until||Math.floor(s.frame/3)%2===0){sprite(ctx,0,x,y,s.frame,s.facing,s.last_input%4!==0);mallet(ctx,x,y,s.swing,s.facing,s.frame,s.frame<s.fury_until);}
    if(s.frame<s.shield_until){ctx.save();ctx.strokeStyle='#7edaff';ctx.fillStyle='#50caff18';ctx.lineWidth=2;ctx.beginPath();ctx.ellipse(x,y-47,32,55,0,0,Math.PI*2);ctx.fill();ctx.stroke();ctx.restore();}
    if(s.frame-s.hurt_at<7){ctx.fillStyle='rgba(255,55,92,'+(.18*(1-(s.frame-s.hurt_at)/7))+')';ctx.fillRect(0,0,480,640);}
    ctx.fillStyle='#151624dd';ctx.beginPath();ctx.roundRect(12,14,456,68,9);ctx.fill();ctx.fillStyle='#ffe2aa';ctx.font='bold 12px system-ui';ctx.fillText('HAMMER-TIME · HAZARD EDITION',24,32);
    ctx.fillStyle='#e7c8b3';ctx.font='11px system-ui';ctx.fillText('DOUBLE-JUMP · DASH · DEFLECT THE SPRAY',24,49);
    const multiplier=Math.min(4,1+Math.floor(Math.max(0,s.combo-1)/3));
    ctx.fillStyle=s.combo?'#ffc86c':'#b9aab9';ctx.fillText('COMBO '+s.combo+' / ×'+multiplier,24,67);
    ctx.fillStyle=s.frame>=s.dash_ready?'#9ee9ff':'#9e8da4';ctx.fillText(s.frame>=s.dash_ready?'DASH READY':'DASH '+((s.dash_ready-s.frame)/30).toFixed(1)+'s',167,67);
    let boost='';if(s.frame<s.shield_until)boost+='SHIELD '+Math.ceil((s.shield_until-s.frame)/30)+'s ';if(s.frame<s.fury_until)boost+='RAPID '+Math.ceil((s.fury_until-s.frame)/30)+'s';ctx.fillStyle='#a5f2bd';ctx.fillText(boost,283,67);
    if(s.combo){ctx.fillStyle='#ffba62';ctx.fillRect(24,74,Math.max(0,(s.combo_until-s.frame)/100)*116,2);}
    if(s.frame<s.notice_until){ctx.save();ctx.textAlign='center';ctx.fillStyle='#ffe5a8';ctx.font='bold 14px system-ui';ctx.shadowColor='#000';ctx.shadowBlur=5;ctx.fillText(s.notice,240,108);ctx.restore();}
  }

  function preview(ctx){ctx.save();ctx.translate(18,19);ctx.scale(.7,.7);sprite(ctx,0,43,77,0,1,false);mallet(ctx,43,77,0,1,0);ctx.restore();}
  root.BFHHammerArt={draw,preview};
})(window);

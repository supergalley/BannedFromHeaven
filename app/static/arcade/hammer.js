/* SPDX-License-Identifier: MIT — mirrored by app/arcade/hammer.py. */
(function(root){
  'use strict';
  const RULES_VERSION=2;
  function create(s){Object.assign(s,{x:10000,y:55000,vy:0,facing:1,grounded:true,lives:3,camera:0,chunk:0,platforms:[],opponents:[],effects:[],hazards:[],crates:[],pickups:[],swing:0,next_swing:0,invulnerable_until:0,last_input:0,hits:0,jumps:0,dash_until:0,dash_ready:0,combo:0,combo_until:0,best_combo:0,deflections:0,shield_until:0,fury_until:0,hurt_at:-100,notice:'',notice_until:0});}
  function notice(s,text){s.notice=text;s.notice_until=s.frame+45;}
  function damage(s){
    const frame=s.frame;if(frame<s.invulnerable_until||frame<s.dash_until)return;
    if(frame<s.shield_until){s.shield_until=0;s.invulnerable_until=frame+24;notice(s,'SHIELD BLOCK');return;}
    s.lives--;s.invulnerable_until=frame+48;s.hurt_at=frame;s.combo=0;notice(s,'OUCH!');
  }
  function defeat(s,e,reflected=false){
    const frame=s.frame;s.combo=frame<=s.combo_until?s.combo+1:1;s.combo_until=frame+100;s.best_combo=Math.max(s.best_combo,s.combo);
    const points=(10+e.kind*5)*Math.min(4,1+Math.floor((s.combo-1)/3))+(reflected?5:0);s.score+=points;s.hits++;
    s.effects.push({x:e.x,y:e.y,kind:e.kind,at:frame,direction:s.facing,points});
  }
  function strikeOpponent(s,e,reflected=false){
    if(s.frame<(e.stunned_until||0))return false;
    e.hp--;e.stunned_until=s.frame+12;
    if(e.hp<=0){defeat(s,e,reflected);return true;}
    notice(s,'ARMOUR CRACKED');return false;
  }
  function spawnChunk(s,random){
    const frame=s.frame,chunk=s.chunk,start=chunk*72000,height=45000-(random(s)%2)*1000;
    const platforms=[{x:start+24000,y:height,w:15000}];if(chunk%2)platforms.push({x:start+44000,y:height-10000,w:15000});s.platforms.push(...platforms);
    const locations=[[31000,height],[62000,55000]];if(chunk%2)locations.push([50000,height-10000]);
    for(const [offset,y] of locations){const kind=random(s)%3;s.opponents.push({x:start+offset,y,kind,left:start+offset-5500,right:start+offset+5500,hp:kind===2?2:1,next_attack:frame+40+random(s)%45,windup:0,aim:1,stunned_until:0,serial:chunk*3+s.opponents.length});}
    s.crates.push({x:start+18000,y:55000});s.pickups.push({x:start+37000,y:height-3600,kind:chunk%3});s.chunk++;
  }
  function spray(s,e){
    const frame=s.frame,kind=e.kind,direction=e.aim,targetDy=Math.max(-500,Math.min(500,Math.floor((s.y-e.y)/12)));
    const spreads=[[-3,-2,-1,0,1,2,3],[-2,-1,0,1,2],[-4,-3,-2,-1,0,1,2,3,4]][kind];
    spreads.forEach((spread,i)=>s.hazards.push({x:e.x+direction*1000,y:e.y-4200,vx:direction*(720+kind*70),vy:targetDy+spread*(kind===1?90:125),at:frame,ttl:23,kind:(i+kind)%2,friendly:false}));
    e.next_attack=frame+Math.max(36,88-kind*8-Math.floor(frame/180));
  }
  function step(s,input,random){
    const frame=s.frame;if(frame>s.combo_until)s.combo=0;
    const move=Number(Boolean(input&2))-Number(Boolean(input&1));if(move)s.facing=move;
    if((input&16)&&!(s.last_input&16)&&frame>=s.dash_ready){s.dash_until=frame+7;s.dash_ready=frame+50;}
    const dx=frame<s.dash_until?s.facing*920:move*340;s.x=Math.max(s.camera+1800,s.x+dx);
    if((input&4)&&!(s.last_input&4)&&(s.grounded||s.jumps<2)){s.vy=s.grounded?-1450:-1250;s.jumps++;s.grounded=false;}
    const previousY=s.y;s.vy+=80;s.y+=s.vy;s.grounded=false;
    const floors=[55000,...s.platforms.filter(p=>p.x-1200<=s.x&&s.x<=p.x+p.w+1200).map(p=>p.y)];
    if(s.vy>=0){const landings=floors.filter(y=>previousY<=y&&y<=s.y);if(landings.length){s.y=Math.min(...landings);s.vy=0;s.grounded=true;s.jumps=0;}}
    s.camera=Math.max(s.camera,s.x-15000);while(s.chunk*72000<s.camera+100000)spawnChunk(s,random);
    s.swing=Math.max(0,s.swing-1);const fury=frame<s.fury_until;
    if((input&8)&&frame>=s.next_swing){s.swing=12;s.next_swing=frame+(fury?12:23);}
    const activeSwing=s.swing>=3&&s.swing<=10,reach=fury?11000:8500;
    for(const e of s.opponents){
      if(e.hp<=0)continue;
      const direction=e.x>s.x?-1:1,speed=[45,100,55][e.kind];
      if(frame>=e.stunned_until&&!e.windup)e.x=Math.max(e.left,Math.min(e.right,e.x+direction*speed));
      const distance=(e.x-s.x)*s.facing;
      if(activeSwing&&distance>=-1200&&distance<=reach&&Math.abs(e.y-s.y)<=6500)strikeOpponent(s,e);
      if(e.hp<=0)continue;
      if(frame<e.stunned_until){e.windup=0;continue;}
      if(Math.abs(e.x-s.x)<2700&&Math.abs(e.y-s.y)<6000)damage(s);
      if(e.windup){e.windup--;if(!e.windup)spray(s,e);}
      else if(frame>=e.next_attack&&Math.abs(e.x-s.x)<26000&&Math.abs(e.y-s.y)<15000){e.windup=[18,12,24][e.kind];e.aim=direction;}
    }
    const hazards=[];
    for(const h of s.hazards){
      if(frame-h.at>=h.ttl)continue;
      h.x+=h.vx;h.y+=h.vy;const distance=(h.x-s.x)*s.facing;
      if(!h.friendly&&activeSwing&&distance>=1200&&distance<=reach&&h.y>=s.y-9500&&h.y<=s.y-600){h.friendly=true;h.vx=s.facing*1050;h.vy=-h.vy;s.deflections++;notice(s,'RETURN TO SENDER');}
      if(h.friendly){let struck=false;for(const e of s.opponents){if(e.hp>0&&Math.abs(e.x-h.x)<2100&&h.y>=e.y-9000&&h.y<=e.y){strikeOpponent(s,e,true);struck=true;break;}}if(struck)continue;}
      else if(Math.abs(h.x-s.x)<2100&&h.y>=s.y-8500&&h.y<=s.y-400){damage(s);continue;}
      hazards.push(h);
    }
    s.hazards=hazards.slice(-160);
    s.crates=s.crates.filter(crate=>{
      const distance=(crate.x-s.x)*s.facing;
      if(activeSwing&&distance>=-1200&&distance<=reach&&Math.abs(crate.y-s.y)<6500){s.score+=5;s.effects.push({x:crate.x,y:crate.y,kind:-1,at:frame,direction:s.facing,points:5});notice(s,'CRATE BONUS +5');return false;}
      return crate.x>s.camera-6000;
    });
    s.pickups=s.pickups.filter(p=>{
      if(Math.abs(p.x-s.x)<2600&&Math.abs(p.y-(s.y-4500))<5000){
        if(p.kind===0){s.shield_until=frame+210;notice(s,'SHIELD: 7 SECONDS');}
        else if(p.kind===1){s.fury_until=frame+210;notice(s,'RAPID MALLET: 7 SECONDS');}
        else{s.lives=Math.min(3,s.lives+1);notice(s,'HEALTH RESTORED');}
        s.score+=5;return false;
      }return p.x>s.camera-6000;
    });
    s.opponents=s.opponents.filter(e=>e.hp>0&&e.x>s.camera-6000);s.platforms=s.platforms.filter(p=>p.x+p.w>s.camera-6000);s.effects=s.effects.filter(e=>frame-e.at<24);s.last_input=input;
    if(s.lives<=0){s.ended=true;s.reason='hammer-hit';}else if(frame+1>=90*30){s.ended=true;s.reason='hammer-time';}
  }
  const api={RULES_VERSION,create,step};if(typeof module!=='undefined'&&module.exports)module.exports=api;root.BFHHammer=api;
})(typeof window!=='undefined'?window:globalThis);

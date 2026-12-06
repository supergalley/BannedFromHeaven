const assert = require('node:assert/strict');
const {suggest, moveEdge} = require('../app/static/meme_crop.js');
const full = {left:0,top:0,right:1,bottom:1};
function fixture(bg, margin=15) {
  const pixels=new Uint8ClampedArray(100*100*4);
  for(let y=0;y<100;y++)for(let x=0;x<100;x++)pixels.set(x>=margin&&x<100-margin&&y>=margin&&y<100-margin?[190,40,80,255]:bg,(y*100+x)*4);
  return pixels;
}
for(const bg of [[255,255,255,255],[0,0,0,255],[0,0,0,0]]) {
  assert.deepEqual(suggest(fixture(bg),100,100),{left:.13,top:.13,right:.87,bottom:.87});
}
assert.deepEqual(suggest(fixture([255,255,255,255],40),100,100),full,'Do not suggest aggressively removing most of the image');
assert.deepEqual(suggest(fixture([100,140,180,255]),100,100),full,'Coloured photographic borders stay intact');
const caption=fixture([255,255,255,255]);caption.set([0,0,0,255],(3*100+50)*4);
assert.equal(suggest(caption,100,100).top,.01,'Preserve thin caption marks near the border');
const photo=fixture([255,255,255,255]);photo.set([100,30,90,255],0);
assert.deepEqual(suggest(photo,100,100),full,'Different corners cannot establish a safe border');
for(const edge of ['left','top'])assert.equal(moveEdge(full,edge,2)[edge],.99);
for(const edge of ['right','bottom'])assert.equal(moveEdge(full,edge,-2)[edge],.01);
assert.deepEqual(full,{left:0,top:0,right:1,bottom:1},'Dragging never mutates the saved original bounds');
console.log('Crop suggestions and edge constraints passed');

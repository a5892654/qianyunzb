// Run with node tools/verify_concert_motion.mjs (Node 22.7+).
import assert from 'node:assert/strict';
import {createSinger, vocalFeatures, vocalPhrases} from '../web/concert/performance.js';

function tone(rate,pitch){
  const pcm=new Float32Array(9*rate);
  for(let i=0;i<pcm.length;i++){
    const t=i/rate;
    if((t>=2 && t<4) || (t>=7 && t<8))pcm[i]=.16*Math.sin(t*pitch*2*Math.PI);
  }
  return {sampleRate:rate,getChannelData:()=>pcm};
}

for(const rate of [16000,44100,48000]){
  const track=tone(rate,440);
  const f=vocalFeatures(track,2.5);
  assert.ok(Math.abs(f.pitch-440)<15 && f.level>.45);
  assert.equal(vocalFeatures(track,8.99).level,0);
  assert.equal(vocalFeatures(track,1.8).level,0);
  assert.ok(vocalFeatures(track,1.8).ahead>.4);
  const parts=vocalPhrases(track);
  assert.equal(parts.length,2);
  assert.ok(parts[0][0]<2 && parts[0][1]>4 && parts[1][0]>5.5);
  assert.equal(vocalPhrases(tone(rate,0)).length,0);
}

function scenario(fps){
  const sing=createSinger();
  const song={id:'test',duration:30,phrases:[[6,24]],lines:[[7,'星河'],[12,'想你'],[18,'回忆'],[24,'']]};
  const samples=[];
  let prev=0;
  for(let i=0;i<fps*30;i++){
    const pos=i/fps, playing=pos<26, lift=+(pos>=6 && pos<24);
    const features={pitch:pos<12?195:480,level:lift*.7,ahead:lift,brightness:.5};
    const p=sing({song,playing},pos,0,features,{
      dt:1/fps,lift,energy:.4,nod:.1,sway:pos*1.35,cheered:i===fps*26
    });
    assert.ok(Object.values(p.face).every(Number.isFinite));
    assert.ok(Math.abs(p.arm-prev)<=1.181/fps);
    assert.ok(p.arm>=0 && p.arm<.88);
    if(!playing)assert.equal(p.mouth,0);
    prev=p.arm;
    samples.push(p);
  }
  const at=t=>samples[Math.round(t*fps)];
  assert.ok(at(1.5).arm>.48 && at(5).arm<.01);
  assert.ok(at(14).arm>.8 && at(14).reach>at(10).reach);
  assert.ok(at(15.1).face.ParamEyeROpen<.05);
  assert.ok(at(20).face.BrowInnerUp>.3);
  assert.ok(at(26.45).face.ParamEyeLOpen<.1 && at(26.45).face.ParamEyeROpen>.6);
  assert.ok(at(26.8).arm>.45 && at(29).arm<.01);
  // A plain mix without timestamps must still have a continuous, finite pose.
  const plain={id:'unmarked',duration:75,lines:[]};
  const frame=sing({song:plain,playing:true},43,.4,undefined,
    {dt:1/fps,lift:1,energy:.6,nod:.1,sway:3,cheered:false});
  assert.ok(frame.mouth>.3 && Object.values(frame.face).every(Number.isFinite));
}
for(const fps of [20,30,60])scenario(fps);
console.log('Vocal timing, expression, hand motion and cheer checks passed.');

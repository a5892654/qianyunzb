import {makeStage} from './stage.js';
import {vocalFeatures,vocalPhrases} from './performance.js';

const $ = id => document.getElementById(id);
const params = new URLSearchParams(location.search);
const program = params.has('program'), obs = params.has('obs');
document.body.classList.toggle('clean',program || obs);
const encoder=program?new Worker('/static/concert/encode.js'):null;
const ctx = new AudioContext(), mix = ctx.createAnalyser(), voice = ctx.createAnalyser(), gain = ctx.createGain();
mix.fftSize = 2048;
mix.smoothingTimeConstant = .72;
voice.fftSize = 1024;
voice.connect(mix);
mix.connect(gain).connect(ctx.destination);
const wave = new Float32Array(1024), spectrum = new Uint8Array(1024);
let state, syncTime=0, buffers=[], sources=[], loaded='', requested='', revision=-1;
let phrases, preload;
let error='', messageTimer, draw, lastTime=0, lastQueue='';

function message(text){
  clearTimeout(messageTimer);
  $('message').hidden=false;
  $('message').textContent=text;
  messageTimer=setTimeout(()=>$('message').hidden=true,4000);
}
function stop(){
  for(const source of sources){source.stop(); source.disconnect()}
  sources=[];
}
function playhead(){
  return Math.min(state.song.duration,state.pos+(state.playing?(performance.now()-syncTime)/1000:0));
}
function sync(){
  if(!state || loaded!==state.song.id || ctx.state!=='running')return;
  const offset=playhead();
  if(revision===state.revision && (!state.playing || Math.abs(ctx.currentTime-lastTime-offset)<.2))return;
  stop();
  revision=state.revision;
  if(!state.playing)return;
  const when=ctx.currentTime+.02;
  lastTime=when-offset;
  buffers.forEach((buffer,i)=>{
    if(offset>=buffer.duration)return;
    const node=ctx.createBufferSource();
    node.buffer=buffer;
    node.connect(i?mix:voice);
    node.start(when,offset);
    sources.push(node);
  });
}
function decode(song){
  return Promise.all([song.vocal,song.backing].filter(Boolean).map(async url=>{
    const r=await fetch(url);
    if(!r.ok)throw Error('无法加载音轨');
    return ctx.decodeAudioData(await r.arrayBuffer());
  }));
}
async function load(song){
  requested=song.id;
  stop();
  loaded='';
  phrases=undefined;
  revision=-1;
  error='';
  try {
    const cached=preload?.id===song.id ? await preload.buffers : null;
    const result=cached || await decode(song);
    if(song.id!==requested)return;
    if(song.backing && !song.phrases && song.id!=='demo')phrases=vocalPhrases(result[0]);
    loaded=song.id;
    buffers=result;
    sync();
  }catch(e){
    if(song.id===requested){error='音频解码失败，请检查文件';message(error)}
  }
}
const time=n=>[Math.floor(n/60),Math.floor(n%60)].map(x=>String(x).padStart(2,'0')).join(':');
function update(s){
  if(state && state.revision>s.revision && performance.now()-syncTime<1500)return;
  state=s;
  syncTime=performance.now();
  const muted=!program && (state.program || (!obs && state.obs));
  gain.gain.setTargetAtTime(muted?0:s.volume,ctx.currentTime,.025);
  if(requested!==s.song.id)load(s.song);
  else sync();
  // Decode without starting playback. A gift can change the next song mid-break.
  const next=s.intermission?.next;
  if(!next || next.id===s.song.id)preload=undefined;
  else if(preload?.id!==next.id)preload={id:next.id,buffers:decode(next).catch(()=>null)};
  $('play').textContent=ctx.state!=='running' && s.playing && !muted?'▶　开启声音':s.requested_playing?'Ⅱ　暂停':'▶　开唱';
  const status=s.intermission
    ? (!s.requested_playing?'互动已暂停':s.intermission.seconds?'自由互动 · '+s.intermission.seconds+' 秒':'说完开唱')
    : s.speech?(s.requested_playing?'互动中 · 说完续唱':'互动中 · 演唱已暂停'):s.queue.length?'待唱 '+s.queue.length+' 首':'';
  $('status').textContent=[status,muted?'已静音':''].filter(Boolean).join(' · ');
  if(document.activeElement!==$('theme'))$('theme').value=s.theme;
  if(!$('volume').matches(':active'))$('volume').value=s.volume;
  $('duration').textContent=time(s.song.duration);
  $('seek').max=s.song.duration;
  if(!$('seek').matches(':active'))$('seek').value=s.pos;
  $('position').textContent=time(s.pos);
  const stamp=JSON.stringify([s.library,s.queue,s.song.id,s.gift_songs]);
  if(lastQueue===stamp)return;
  lastQueue=stamp;
  const gifts=new Map(s.gift_songs.map(([gift,title])=>[title,gift]));
  $('giftRules').textContent=gifts.size
    ? '送歌名旁的礼物即可点歌，每人最多排一首。'
    : '导入对应歌曲后开启礼物点歌。';
  $('queue').replaceChildren(...(s.queue.length?s.queue:['暂时没有点唱，按曲库顺序循环']).map(title=>{
    const li=document.createElement('li');li.textContent=title;return li;
  }));
  $('tracks').replaceChildren(...s.library.map(t=>{
    const row=document.createElement('div');
    row.className='row';
    const b=document.createElement('b');
    b.textContent=(s.song.id===t.id?'♫　':'')+t.title;
    row.append(b);
    if(gifts.has(t.title)){
      const gift=document.createElement('span');
      gift.textContent=gifts.get(t.title);
      row.append(gift);
    }
    for(const [label,action] of [['演唱','select'],['排队','queue']]){
      const button=document.createElement('button');
      button.textContent=label;
      button.onclick=()=>{command(action,{id:t.id});if(action==='select')$('library').close()};
      row.append(button);
    }
    return row;
  }));
}
async function command(action,data={}){
  ctx.resume().then(sync);
  try{
    const response=await fetch('/api/concert/control',{method:'POST',headers:{'X-BVB':'1','Content-Type':'application/json'},body:JSON.stringify({action,...data})});
    const s=await response.json();
    if(!s.ok)throw Error(s.error);
    update(s);
  }catch(e){message(e.message)}
}
async function poll(){
  let delay=15;
  try{
    const r=await fetch('/api/concert/state?since='+(state?.revision??-1)+(obs?'&obs=1':''));
    if(!r.ok)throw Error();
    update(await r.json());
  }catch(e){
    delay=240;
    if(performance.now()-syncTime>2000){stop();revision=-1;state=null;message('与千音断开，正在重连…')}
  }finally{setTimeout(poll,delay)}
}
$('play').onclick=()=>{
  if(state?.playing && ctx.state!=='running' && !state.program && !state.obs){ctx.resume().then(sync);return}
  command(state?.requested_playing?'pause':'play');
};
for(const id of ['next','cheer','clear'])$(id).onclick=()=>command(id);
$('seek').onchange=e=>command('seek',{pos:Number(e.target.value)});
$('volume').onchange=e=>command('volume',{value:Number(e.target.value)});
$('theme').onchange=e=>command('theme',{value:e.target.value});
$('full').onclick=()=>$('screen').requestFullscreen();
$('songs').onclick=()=>$('library').showModal();
$('create').onclick=()=>$('editor').showModal();
for(const btn of document.querySelectorAll('.close'))btn.onclick=()=>btn.closest('dialog').close();
const form=$('upload');
$('kind').onchange=()=>{
  const mode=$('kind').value, score=mode==='singing', local=mode==='local';
  $('lyrics').hidden=!score;
  form.elements.lyrics.required=score;
  form.elements.source.value='';
  form.elements.source.accept=score?'.abc,.mid,.midi':local?'.wav,.flac,.mp3,.ogg':'.wav,.flac';
  $('sourceLabel').textContent=score?'单声部乐谱 · MIDI / ABC':local?'歌曲文件 · WAV / MP3 / FLAC / OGG':'干净人声 · WAV / FLAC';
  $('note').textContent=local?'分轨可单独驱动口型，成品歌曲按混合音频估算。':score?'需要肥鱼声音服务、SoulX-Singer、已对齐参考与 RVC。':'需要肥鱼声音服务及 RVC。请先分离原唱与伴奏。';
  $('result').value='';
};
form.elements.source.onchange=e=>{
  const name=e.target.files[0]?.name;
  if(name && !form.elements.title.value)form.elements.title.value=name.replace(/\.[^.]+$/,'').slice(0,48);
};
form.onsubmit=async e=>{
  e.preventDefault();
  $('submit').disabled=true;
  $('result').value='正在处理，请保持页面打开…';
  try{
    const r=await fetch('/api/concert/import',{method:'POST',headers:{'X-BVB':'1'},body:new FormData(form)});
    const data=await r.json();
    if(!data.ok)throw Error(data.error);
    form.reset();$('kind').onchange();
    $('editor').close();$('library').showModal();
    message('已加入曲库 · '+data.song.title);
  }catch(e){$('result').value=e.message}
  finally{$('submit').disabled=false}
};

function frame(socket){
  if(error)throw Error(error);
  if(program && ctx.state!=="running")throw Error("浏览器未能开启音频");
  if(!state || !draw || (!loaded && !$('load').hidden))return false;
  mix.getByteFrequencyData(spectrum);
  voice.getFloatTimeDomainData(wave);
  let power=0;
  for(const x of wave)power+=x*x;
  const mouth=state.playing?Math.min(1,Math.max(0,Math.sqrt(power/wave.length)-.012)*5.8):0;
  const features=state.playing && loaded===state.song.id && state.song.backing && sources.length
    ? vocalFeatures(buffers[0],ctx.currentTime-lastTime) : undefined;
  const scene=phrases ? {...state,song:{...state.song,phrases}} : state;
  if(state.speech){
    const talk=state.speech;
    const pos=talk.pos<0 ? -1 : talk.pos+(performance.now()-syncTime)/1000;
    scene.speechMouth=talk.env[Math.floor(pos*talk.fps)] || 0;
  }
  const gl=draw(scene,playhead(),spectrum,mouth,performance.now(),false,features);
  if(!gl)return false;
  $('load').hidden=true;
  if(socket){
    // JPEG keeps a full-HD stage below the cost of sending 8 MB of RGBA per frame.
    const image=gl.canvas.transferToImageBitmap();
    encoder.postMessage(image,[image]);
  }
  return true;
}
if(program){
  window.connectLive2DFrameStream=url=>new Promise(resolve=>{
    const socket=new WebSocket(url);
    encoder.onmessage=e=>{if(socket.readyState===1)socket.send(e.data)};
    // Allow rendering, JPEG compression and decoding to overlap. Limit outstanding
    // frames so the mouth never falls seconds behind the singer on a busy GPU.
    let pending=0, due=performance.now();
    const pump=()=>{
      if(socket.readyState!==1)return;
      if(pending<3){
        pending++;
        try{
          if(!frame(socket))socket.send('{}');
        }catch(e){socket.send(JSON.stringify({error:e.message}));return}
      }
      due=Math.max(performance.now(),due+1000/30);
      setTimeout(pump,Math.max(1,due-performance.now()));
    };
    socket.onopen=()=>{resolve(true);pump()};
    socket.onerror=()=>resolve(false);
    socket.onmessage=()=>{pending=Math.max(0,pending-1)};
  });
}else{
  const render=()=>{
    try{frame()}catch(e){$('load').hidden=false;$('load').textContent=e.message}
    requestAnimationFrame(render);
  };
  render();
}
if(program||obs)ctx.resume().then(sync);
poll();
makeStage(program ? $('stage').transferControlToOffscreen() : $('stage'),$('singer')).then(fn=>draw=fn).catch(e=>{error='舞台初始化失败 · '+e.message;console.error(e)});

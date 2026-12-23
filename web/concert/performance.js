const clamp = (x, lo=0, hi=1) => Math.max(lo, Math.min(hi,x));
const smooth = (lo, hi, x) => {
  const f=clamp((x-lo)/(hi-lo));
  return f*f*(3-2*f);
};
const envelope = (t, attack, hold, release) =>
  smooth(0,attack,t) * (1-smooth(attack+hold,attack+hold+release,t));

// Only use this on isolated vocals. Leave supplied phrase timings intact.
// Keep the mic up across short pauses and lift it before the first syllable.
export function vocalPhrases(buffer){
  const pcm=buffer.getChannelData(0), rate=buffer.sampleRate;
  const hop=Math.round(rate*.05), stride=Math.max(1,Math.round(rate/2000));
  const phrases=[];
  for(let i=0;i<pcm.length;i+=hop){
    let sum=0;
    for(let j=i;j<Math.min(pcm.length,i+hop);j+=stride)sum+=pcm[j]*pcm[j];
    if(sum*stride/hop<.018**2)continue;
    const last=phrases.at(-1), t=i/rate;
    if(last && t-last[1]<1.95)last[1]=t+.4;
    else phrases.push([Math.max(0,t-.78),t+.4]);
  }
  return phrases;
}

// Sample the decoded dry track at the audio playhead. A short look-ahead lets
// the shoulders move before a phrase without delaying audio or buffering video.
export function vocalFeatures(buffer, seconds) {
  const pcm=buffer.getChannelData(0), rate=buffer.sampleRate;
  const center=Math.round((seconds+.025)*rate);
  const stride=Math.max(1,Math.round(rate/8000)), hz=rate/stride;
  const block=new Float32Array(320);
  let power=0, edge=0, next=0;
  for(let i=0;i<block.length;i++){
    const j=center+(i-160)*stride;
    let sum=0;
    for(let k=0;k<stride;k++)sum+=pcm[j+k]||0;
    const x=block[i]=sum/stride;
    power+=x*x;
    if(i)edge+=(x-block[i-1])**2;
    next+=(pcm[j+Math.round(.24*rate)]||0)**2;
  }
  const level=clamp((Math.sqrt(power/block.length)-.011)*5.38);
  const ahead=clamp((Math.sqrt(next/block.length)-.012)*6);
  // First strong autocorrelation peak. Ignore unvoiced consonants and rests.
  let pitch=0, best=.58, prev=0;
  if(level>.08){
    for(let lag=Math.max(2,Math.floor(hz/740));lag<=Math.ceil(hz/85);lag++){
      let dot=0, norm=0;
      for(let i=lag;i<block.length;i++){
        const a=block[i], b=block[i-lag];
        dot+=a*b; norm+=a*a+b*b;
      }
      const corr=2*dot/(norm+1e-8);
      if(prev>best && corr<prev){
        pitch=hz/(lag-1);
        best=prev+.09;
        if(prev>.86)break;
      }
      prev=corr;
    }
  }
  // Relative high-frequency energy is a cue for lip width, not a phoneme label.
  const brightness=clamp((Math.sqrt(edge/(power+1e-8))-.29)*1.84);
  return {level,pitch,brightness,ahead};
}

// Plan gestures at lyric boundaries. Unmarked tracks use the same dynamics
// with longer, irregular blocks in place of lyric cues.
function score(song){
  const lines=song.lines.length ? song.lines : [];
  if(!lines.length){
    for(const [start,end] of song.phrases ?? [[0,song.duration]]){
      for(let t=start;t<end;t+=4.5+.95*Math.sin(lines.length*2.37))lines.push([t,' ']);
      lines.push([end,'']);
    }
  }
  let nextHand=8, nextClose=4;
  return lines.map(([start,words],i)=>{
    const length=(lines[i+1]?.[0] ?? song.duration)-start;
    const tender=/伤|难过|失去|沉默|离开|回忆|泪|崩塌|落魄|远去|孤单|寂寞|欠你/.test(words);
    const warm=/笑|喜欢|温柔|浪漫|爱|陪|开心|情有|送给|星河/.test(words);
    const heartfelt=/心|求你|爱|情有|想你|孤单|拥抱/.test(words);
    const long=length>=3.7;
    let arm=0;
    if(words && start>=nextHand && length>2.1 && (heartfelt || long || i%4===2)){
      arm=heartfelt || tender || i%3===0 ? .855 : .465;
      nextHand=start+(heartfelt?11:9.5);
    }
    const close=words && start>=nextClose && length>2.4 && (tender || heartfelt || (long && i%3!==0));
    if(close)nextClose=start+6.4;
    return {start,length,tender,warm,arm,close,active:!!words};
  });
}

export function createSinger(){
  let songId, hasPhrases, cues=[], elapsed=0, blinkAt=2.15, blinkLength=.21, blinkCount=0;
  let gazeAt=.85, gazeCount=0, lookX=0, lookY=0, audience=-10, cheers=0;
  let arm=0, voiceTime=0, quiet=1, breathAt=-10;
  const values=Object.create(null);
  return function perform(s,pos,mouth,features,{dt,energy,lift,nod,sway,cheered}){
    elapsed+=dt;
    const follow=(key,target,rate)=>{
      const old=values[key] ?? 0;
      return values[key]=old+(target-old)*(1-Math.exp(-dt*rate));
    };
    if(songId!==s.song.id || hasPhrases!==!!s.song.phrases){
      songId=s.song.id;
      hasPhrases=!!s.song.phrases;
      cues=score(s.song);
      voiceTime=0; quiet=1; breathAt=-10;
    }
    const line=cues.findLastIndex(c=>c.start<=pos);
    const cue=cues[line], next=cues[line+1];
    const singing=s.playing && lift>.35;
    const age=cue ? pos-cue.start : 0;
    const span=cue?.length || 0;
    const lineWeight=singing && cue?.active ? envelope(age,.38,Math.max(0,span-.73),.35) : 0;
    const onset=singing ? envelope(age,.19,.04,.56) : 0;
    const level=s.playing ? (features?.level ?? mouth) : 0;
    const voiced=level>.11;
    voiceTime=voiced ? voiceTime+dt : Math.max(0,voiceTime-dt*3);
    if(singing && quiet>.16 && features?.ahead>.22 && elapsed-breathAt>1.85)breathAt=elapsed;
    quiet=voiced ? 0 : quiet+dt;
    const inhale=singing ? Math.max(envelope(elapsed-breathAt,.22,.05,.53),
      next?.active && span>2.4 ? smooth(-.39,-.07,pos-next.start)*.65 : 0,
      cue?.active && cues[line-1]?.length>2.4 ? (1-smooth(0,.54,age))*.65 : 0) : 0;
    const breath=follow('breath',inhale,11);
    const volume=follow('volume',level,5);
    const high=follow('high',features?.pitch ? smooth(310,575,features.pitch) : 0,features?.pitch?6:2.6);
    const sustain=follow('sustain',smooth(.3,1.25,voiceTime)*smooth(.32,.86,volume),6);
    const reach=clamp(.62*high+.31*sustain+.19*volume);
    const bright=follow('bright',features?.brightness ?? .45,14);
    const tender=follow('tender',cue?.tender ? lineWeight : 0,4);
    const warmth=follow('warm',cue?.warm ? lineWeight : 0,4);

    // Audience response is on the stage clock so it works while paused.
    if(cheered && elapsed-audience>2.5){audience=elapsed;cheers++}
    const since=elapsed-audience;
    const thanks=envelope(since,.23,.85,.97);
    const bow=envelope(since-.18,.34,.05,.55);
    const wink=cheers%2===1 ? envelope(since-.26,.11,.19,.19) : 0;
    const intro=s.song.phrases?.[0]?.[0] ?? (s.song.id==='demo'?3.65:0);
    const end=s.song.phrases?.at(-1)?.[1] ?? (s.song.id==='demo'?23.94:s.song.duration);
    const greeting=s.playing && intro>2.8 ? envelope(pos-.36,.84,.91,.92) : 0;
    const farewell=s.playing && end<s.song.duration-3 ? envelope(pos-end-.9,.9,1.18,1.2) : 0;
    const wave=Math.max(greeting,farewell,thanks*(1-lift));
    const smile=follow('smile',clamp(.19+.2*(1-lift)+.4*warmth-.27*tender+.72*thanks+.43*wave),6);

    // Eyes find a target first. The neck catches up, the torso trails further.
    if(elapsed>=gazeAt){
      const n=++gazeCount;
      lookX=n%2 ? .46*Math.sin(n*1.73) : 0;
      lookY=n%2 ? .26*Math.cos(n*2.38)-.095 : 0;
      gazeAt=elapsed+(n%2?1.04:2.15)+.63*Math.sin(3.9*n)+.36;
    }
    const contact=clamp(thanks+wave+.58*onset);
    const eyeX=follow('eyeX',lookX*(1-contact),24);
    const eyeY=follow('eyeY',(lookY-.28*tender+.19*reach)*(1-contact),20);
    const turn=follow('turn',eyeX,3.4);
    const drift=Math.sin(sway)*(.23+.62*energy)+.18*Math.sin(elapsed*.87+.8);
    const lean=follow('lean',drift*(1-.62*thanks)+.54*turn,3.3);
    const tilt=follow('tilt',-7.6*lean+4.1*tender-3.4*warmth+6*thanks+3.6*Math.sin(elapsed*.74),4);
    const chin=follow('chin',-2+11*reach+4*eyeY-6*tender+3.4*breath-4.6*onset-13*bow+4*nod+2.5*Math.sin(elapsed*1.22),6);
    if(elapsed>blinkAt+blinkLength){
      const n=++blinkCount;
      blinkAt+=blinkLength+(n%7===3?.135:3.42+1.26*Math.sin(n*2.37));
      blinkLength=.19+.035*Math.cos(n*1.57);
    }
    const blink=envelope(elapsed-blinkAt,blinkLength*.35,.023,blinkLength*.65-.023);
    const hold=cue?.close && singing ? envelope(age-Math.min(span*.43,2.1),.31,Math.min(1.25,span*.19),.48) : 0;
    const feeling=follow('feeling',Math.max(hold,reach*.36+tender*.24)*(1-thanks),10);
    const closed=Math.max(blink,smooth(.45,.9,feeling),farewell*.96,.94*greeting*envelope(pos-1.08,.18,.26,.34));
    const eyes=(1-closed)*(1-.19*feeling-.085*volume+.09*breath+.085*thanks);
    const brow=.32*reach-.24*tender+.13*breath+.22*thanks+.09*onset;
    const browDiff=.12*eyeX+.05*Math.sin(elapsed*1.6)+.09*thanks;
    const round=clamp((.81-bright)*1.88)*volume;
    const face={
      AngleX:lean*8.4+turn*14, AngleY:chin, AngleZ:tilt,
      PositionX:lean*6.4, PositionY:breath*4.7+1.6*reach-3.8*bow-1.8*nod,
      PositionZ:-lean*3.6+tilt*.18, LeanInput:5.4*tender+7.5*bow+2.4*volume,
      ParamBreath:clamp(.39+.24*Math.sin(elapsed*1.74+.55*Math.sin(elapsed*.5))+.55*breath-.13*volume),
      ParamEyeBallX:eyeX-.13*lean+.032*Math.sin(5*elapsed),
      ParamEyeBallY:eyeY-.009*chin+.018*Math.sin(3.6*elapsed),
      ParamEyeLOpen:eyes*(1-wink), ParamEyeROpen:eyes*(1-.09*wink),
      EyeSmile:clamp(smile+.24*wink-.25*feeling,-.32,1),
      LEyeSquint:.25*reach+.22*smile, REyeSquint:.25*reach+.22*smile,
      ParamBrowLY:brow+browDiff, ParamBrowRY:brow-browDiff,
      BrowInnerUp:.48*tender+.27*feeling+.13*reach,
      key7:.13*warmth+.21*reach+.36*thanks+.18*wave,
      ParamMouthForm:clamp(smile-.23*tender-.36*round+.16*bright*volume,-.65,1),
      MouthFunnel:.35*round, Mouthpucker:.22*round, MouthPuckerWiden:.22*(bright-.5)*volume,
      MouthX:.09*turn+.065*smile, MouthSmile_L:.18*smile, MouthSmile_R:.13*smile
    };

    // Follow a continuous arm path even on seek, pause, or a sudden song change.
    const gesture=singing && cue?.arm ? cue.arm*envelope(age,.88,clamp(span-1.91,.04,4.4),1.03) : 0;
    const accent=cue?.arm>.7 ? .974+.019*reach+.009*Math.sin(2.45*elapsed) : 1+.075*Math.sin(2.2*elapsed)+.042*nod;
    const target=Math.max(gesture*accent,wave*(.55+.025*Math.sin(9*elapsed)));
    arm+=clamp((target-arm)*(1-Math.exp(-dt*11)),-dt*1.12,dt*1.18);
    const wrist=arm*(.052*Math.sin(3.2*elapsed)+.22*wave*Math.sin(10*elapsed));
    return {face,arm,wrist,lean,chin,reach,breath,mouth:s.playing?Math.max(level*(.82+.16*bright),.085*breath):0};
  };
}

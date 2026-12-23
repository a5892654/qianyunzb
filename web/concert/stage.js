import * as T from 'three';
import {GLTFLoader} from '/static/vendor/three/examples/jsm/loaders/GLTFLoader.js';
import {createSinger} from './performance.js';

const sea = `
varying vec2 st;
uniform float t, pulse, treble;
uniform vec3 water, glow;
float hash(vec2 p){return fract(sin(dot(p,vec2(41.83,289.1)))*43758.54);}
float noise(vec2 p){
  vec2 i=floor(p),f=fract(p);
  f=f*f*(3.-2.*f);
  return mix(mix(hash(i),hash(i+vec2(1,0)),f.x),mix(hash(i+vec2(0,1)),hash(i+1.),f.x),f.y);
}
void main(){
  vec2 p=(st-.5)*vec2(1.78,1.);
  float d=1.-st.y;
  float x=p.x/(1.+d*.92);
  float rays=noise(vec2(x*32.+t*.22,t*.16));
  rays=pow(rays,3.)+.32*noise(vec2(x*81.,-t*.24))+.1*noise(vec2(x*179.,t*.3));
  float surface=noise(vec2(p.x*9.+t*.34,2./(d+.06)+t*.34));
  float vignette=1.-smoothstep(.36,1.09,length(p));
  float light=exp(-3.6*d)*(.62+surface*.75)+rays*exp(-2.45*d)*(.93+pulse*.4);
  vec3 c=mix(vec3(.016,.027,.115),water,(.12+.81*st.y)*vignette);
  c+=glow*light*.51*vignette;
  float beam=abs(p.x)-.18-.32*st.y-.07*sin(t*.52+sign(p.x));
  c+=(glow*.32+vec3(.12,.16,.2))*exp(-abs(beam)*21.)*st.y*(.45+pulse*.58);
  c+=vec3(1.,.93,.67)*exp(-abs(beam)*123.)*pow(st.y,3.)*.42;
  float ribbon=noise(vec2(x*8.+.52*cos(t*.29),st.y*2.7-t*.46));
  c+=vec3(.16,.25,.37)*pow(max(0.,ribbon),4.)*vignette;
  c*=1.-.3*smoothstep(.28,.59,length(p));
  c+=glow*pow(max(0.,1.-length(p*vec2(1.1,1.61))),3.)*(.76+pulse*.6);
  c+=glow*exp(-abs(length(p+vec2(0,.008))-.332)*51.)*(.11+.15*pulse);
  for(int i=0;i<3;i++){
    float h=float(i);
    float f=p.y+.245+.043*sin(p.x*7.+h+t*.52)+sin(p.x*12.-t*.32+h)*.026;
    c+=glow*exp(-abs(f)*95.)*(.21+treble*.32);
  }
  c+=vec3(.01,.005,.04);
  c+=.012*hash(gl_FragCoord.xy);
  gl_FragColor=vec4(c,1.);
}`;

const palettes={
  blue:[[.04,.21,.55],[.26,.88,1.0],0x69eeff],
  pink:[[.36,.095,.47],[1,.45,.71],0xff97cb],
  green:[[.018,.31,.4],[.27,1,.72],0x6bffcd]
};
const stamp=n=>[Math.floor(n/60),Math.floor(n%60)].map(x=>String(x).padStart(2,'0')).join(':');
function titles(){
  const canvas=document.createElement('canvas');
  canvas.width=1920;canvas.height=1080;
  const g=canvas.getContext('2d');
  const texture=new T.CanvasTexture(canvas);
  texture.colorSpace=T.SRGBColorSpace;
  texture.generateMipmaps=false;
  texture.minFilter=T.LinearFilter;
  const plane=new T.Mesh(new T.PlaneGeometry(16,9),new T.MeshBasicMaterial({map:texture,transparent:true,depthTest:false}));
  plane.position.set(0,4.5,6);
  plane.renderOrder=30;
  function text(str,x,y,size,style='white',weight=500,align='left',max=660,outline=false){
    g.font=weight+' '+size+'px "Microsoft YaHei UI",sans-serif';g.fillStyle=style;g.textAlign=align;
    if(outline){
      g.lineWidth=4;g.strokeStyle='#061430dc';
      g.strokeText(str,x,y,max);
    }
    g.fillText(str,x,y,max);
  }
  function disc(x,y,r,color){
    g.beginPath();g.arc(x,y,r,0,2*Math.PI);g.fillStyle=color;g.fill();
  }
  function giftIcon(gift,x,y){
    g.save();g.translate(x,y);g.shadowBlur=3;g.shadowOffsetY=1;
    const shape=(path,color)=>{g.fillStyle=color;g.fill(new Path2D(path))};
    const star='M0 -18L5 -6L18 -5L8 4L11 17L0 10L-11 17L-8 4L-18 -5L-5 -6Z';
    if(gift==='小花花'){
      for(let i=0;i<5;i++){
        disc(0,-11,8,'#ffaccd');
        disc(-1,-13,4,'#ffe1ea');
        g.rotate(Math.PI*.4);
      }
      disc(0,0,7,'#ffca63');disc(-2,-2,3,'#fff3bf');
    }else if(gift==='牛哇牛哇'){
      g.fillStyle='#ffe1a8';
      g.fill(new Path2D('M-9 -7Q-23 -4 -21 -19Q-16 -12 -8 -14Z M9 -7Q23 -4 21 -19Q16 -12 8 -14Z'));
      disc(-15,-3,6,'#ff955e');disc(15,-3,6,'#ff955e');disc(0,0,15,'#ffbb69');
      for(const x of [-6,6])disc(x,-3,2.5,'#34214a');
      g.fillStyle='#fff1ce';g.beginPath();g.ellipse(0,8,12,8,0,0,Math.PI*2);g.fill();
      for(const x of [-4,4])disc(x,7,2,'#784a55');
    }else if(gift==='人气票'){
      g.rotate(-.33);
      shape('M-20 -13H20V-5A5 5 0 0 0 20 5V13H-20V5A5 5 0 0 0 -20 -5Z','#ffce71');
      g.scale(.57,.57);shape(star,'#f06c48');
    }else if(gift==='棒棒糖'){
      g.rotate(.55);g.fillStyle='#fff1d9';g.fillRect(-2,4,5,19);
      disc(0,-5,15,'#ff8fbc');
      g.lineWidth=3;g.strokeStyle='#fff2dd';g.lineCap='round';
      g.stroke(new Path2D('M0 -5C0 -11 8 -9 7 -3C5 6 -9 4 -10 -5Q-11 -15 -1 -19'));
    }else if(gift==='打call'){
      g.rotate(-.38);
      shape('M-15 -6H-8L13 -16V13L-8 4H-15Z','#80f2ff');
      shape('M-11 4H-4L0 17H-7Z M10 -17H15V14H10Z','#ffaccc');
      disc(-16,-1,5,'#ffe5ad');
    }else if(gift==='比心'){
      shape('M0 17C-39 -9 -9 -24 0 -10C9 -24 39 -9 0 17Z','#ff82af');
      disc(-9,-7,3,'#ffe4eb');
    }else if(gift==='真好听'){
      shape('M-9 11V-13L15 -18V6H11V-7L-5 -4V11Z','#b6a8ff');
      disc(-12,11,7,'#ebceff');disc(8,6,7,'#ebceff');
    }else if(gift==='幸运泡泡'){
      for(const [dx,dy,r,color] of [[10,-10,8,'#dca6ff'],[-6,3,13,'#66e3ff'],[11,12,5,'#94ffcf']]){
        disc(dx,dy,r,color);disc(dx-r*.32,dy-r*.38,r*.26,'#f4ffff');
      }
    }else{
      shape(star,'#ffcd69');disc(-5,-4,3,'#fff3bb');
    }
    g.restore();
  }
  function giftList(s){
    const rows=s.gift_songs || [];
    if(!rows.length)return;
    g.save();g.translate(1420,47);
    // Keep the water visible between rows, even while a request is queued.
    g.lineJoin='round';g.lineCap='round';
    g.shadowColor='#010822';g.shadowBlur=5;g.shadowOffsetY=2;
    text('礼物点歌',0,40,34,'#ffe4ac',700,'left',200,true);
    text('每人可排一首',432,38,23,'#bffaff',600,'right',200,true);
    g.fillStyle='#bfe7ff77';g.fillRect(0,60,432,1);
    rows.forEach(([gift,title],i)=>{
      const y=98+i*56;
      giftIcon(gift,21,y);
      text(gift,57,y+10,27,'white',600,'left',140,true);
      g.strokeStyle='#081431cf';g.lineWidth=6;
      g.beginPath();g.moveTo(216,y);g.lineTo(249,y);g.lineTo(240,y-8);g.stroke();
      g.strokeStyle='#98e7ed';g.lineWidth=2.6;g.stroke();
      text(title,432,y+10,29,'#ffe6b9',700,'right',158,true);
    });
    if(s.notice || (!s.intermission && s.queue.length)){
      text(s.notice || '下一首  ·  '+s.queue[0],216,116+56*rows.length,24,'#a4f8ff',600,'center',432,true);
    }
    g.restore();
  }
  let last='';
  function update(s,pos){
    const pause=s.intermission;
    const mark=[s.playing,s.revision,s.queue.length,s.notice,s.gift_songs,pause?.seconds,pause?.next.id,Math.floor(pos*6)].join('/');
    if(last===mark)return;
    last=mark;
    g.clearRect(0,0,1920,1080);
    const shade=g.createLinearGradient(0,0,0,1080);
    shade.addColorStop(0,'#04092388');shade.addColorStop(.23,'#06092500');
    shade.addColorStop(.71,'#06092500');shade.addColorStop(1,'#020922ee');
    g.fillStyle=shade;g.fillRect(0,0,1920,1080);
    const aqua='#8bf5ff', warm='#ffe1a8';
    const veil=g.createRadialGradient(138,66,0,138,66,295);
    veil.addColorStop(0,'#020e28ef');veil.addColorStop(1,'#020e2800');g.fillStyle=veil;g.fillRect(0,0,460,390);
    g.save();
    g.shadowColor='#001136';g.shadowBlur=12;
    g.translate(68,57);
    g.fillStyle=aqua;
    const whale=new Path2D('M1 40 C4 4 43 5 57 23 Q72 36 81 23 Q65 22 67 8 Q80 6 84 16 Q89 1 104 4 Q103 19 90 24 Q81 64 38 64 Q7 62 1 40 Z');
    g.fill(whale);disc(24,33,4,'#11345e');
    g.fillStyle='white';g.fill(new Path2D('M5 47 Q39 60 73 42 Q51 78 5 47'));
    disc(34,-2,5,'white');disc(22,-11,3,aqua);
    g.restore();
    text('深 海 歌 房',193,87,40,'white',700);
    text('F E I Y U    •    S E S S I O N',194,120,16,aqua,600);
    giftList(s);
    const song=s.song;
    if(pause){
      g.save();
      g.shadowColor='#010b23';g.shadowBlur=10;
      g.lineWidth=6;g.lineCap='round';
      g.strokeStyle='#8bf5ff44';g.beginPath();g.arc(127,966,53,0,2*Math.PI);g.stroke();
      g.strokeStyle=aqua;g.beginPath();g.arc(127,966,53,-Math.PI/2,Math.PI*(2*pause.seconds/pause.duration-.5));g.stroke();
      text(String(pause.seconds),127,982,44,'white',700,'center');
      text(!s.requested_playing?'互动已暂停':pause.seconds?'自由互动':'说完开唱',210,961,38,'white',700);
      text('下一首  ·  '+pause.next.title,211,1004,25,aqua,600,'left',370);
      g.restore();
    }else{
      disc(127,966,64,'#1e3456');disc(127,966,60,'#0b1432');
      for(let r=31;r<59;r+=5){
        g.strokeStyle='#7accff40';g.lineWidth=1.4;g.beginPath();g.arc(127,966,r,0,2*Math.PI);g.stroke();
      }
      disc(127,966,26,aqua);disc(127,966,7,'#152850');
      g.save();g.translate(127,966);g.rotate(pos*1.4);
      g.fillStyle='#ffffff6b';g.fill(new Path2D('M-38 -43L-11 -27L-18 -21L-50 -27Z M38 43L11 27L18 21L50 27Z'));g.restore();
      text(song.title,215,980,40,'#fff',700,'left',365);
    }
    const current=song.lines.findLastIndex(([t])=>pos>=t);
    const line=song.lines[current];
    if(s.speech){
      const lines=Array.from(s.speech.text).slice(0,46).join('').match(/.{1,23}/gu) || [];
      g.save();g.shadowColor='#010b23';g.shadowBlur=12;
      lines.forEach((str,i)=>text(str,960,992-(lines.length-i-1)*51,37,'white',600,'center',880));
      g.restore();
    }else if(pause){
      if(s.requested_playing)text('想聊什么？发弹幕告诉我吧',960,979,36,'white',600,'center',650,true);
    }else if(s.playing && line?.[1]){
      g.save();g.shadowColor='#010b23';g.shadowBlur=14;
      const lyric=line[1].length>8 ? line[1] : line[1].split('').join(' ');
      text(lyric,960,974,48,'#fff',700,'center',670);
      g.restore();
      const end=song.lines[current+1]?.[0] ?? song.duration;
      const w=270*Math.min(1,(pos-line[0])/Math.max(.1,end-line[0]));
      g.fillStyle='#e3fdff55';g.fillRect(825,1000,270,3);g.fillStyle=aqua;g.fillRect(825,1000,w,3);
    }else{
      text('✦    '+stamp(pos)+'    /    '+stamp(song.duration)+'    ✦',960,983,23,aqua,500,'center');
    }
    texture.needsUpdate=true;
  }
  return {plane,update};
}

export async function makeStage(canvas,iframe,random=Math.random){
  const renderer=new T.WebGLRenderer({canvas,antialias:true,alpha:false,powerPreference:'high-performance'});
  renderer.setSize(1920,1080,false);
  const world=new T.Scene(), camera=new T.OrthographicCamera(-8,8,9,0,.1,60);
  camera.position.z=18;
  const uniforms={t:{value:0},pulse:{value:0},treble:{value:0},
    water:{value:new T.Vector3(...palettes.blue[0])},glow:{value:new T.Vector3(...palettes.blue[1])}};
  const bg=new T.Mesh(new T.PlaneGeometry(16,9),new T.ShaderMaterial({
    uniforms,vertexShader:'varying vec2 st; void main(){st=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}',
    fragmentShader:sea
  }));
  bg.position.set(0,4.5,-9);world.add(bg);
  const model=(await new GLTFLoader().loadAsync('/static/concert/tide.glb')).scene;
  const node=id=>model.getObjectByName(id);
  const halo=node('Orrery'),mic=node('VocalMic');
  const bands=Array.from({length:56},(_,i)=>node('Band'+String(i).padStart(2,'0')));
  const jellies=Array.from({length:4},(_,i)=>{
    const obj=node('Medusa'+i);
    return {obj,y:obj.position.y,size:obj.scale.x};
  });
  const materials={};
  model.traverse(o=>{
    if(!o.isMesh)return;
    const m=o.material;
    materials[m.name]=m;
    if(m.name==='Bell'){m.transparent=true;m.opacity=.62;m.depthWrite=false}
  });
  mic.scale.setScalar(1.05);
  const grip=new T.Vector2();
  let fingers,lift=0;
  const pearlLights=[-1,1].map(side=>{
    const light=new T.PointLight(0xffae8a,4,3);
    light.position.set(side*6.19,2.48,3.64);world.add(light);return light;
  });
  const glass=new T.ShaderMaterial({
    transparent:true, depthWrite:false,
    vertexShader:`varying vec3 n;void main(){n=normalMatrix*normal;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader:`varying vec3 n;void main(){
      vec3 N=normalize(n);
      float rim=pow(1.-abs(N.z),2.);
      float spec=pow(max(0.,dot(N,normalize(vec3(-.38,.5,.59)))),26.);
      gl_FragColor=vec4(mix(vec3(.24,.71,1.),vec3(1.,.89,.93),spec+rim*.67),.05+rim*.82+spec);
    }`
  });
  for (const side of ['L','R']){
    node('Bubbles'+side).traverse(o=>{if(o.isMesh)o.material=glass});
  }
  mic.traverse(o=>{o.renderOrder=12;if(o.isMesh){o.material=o.material.clone();o.material.transparent=true}});
  world.add(model,new T.HemisphereLight(0xf4faff,0x8591ef,1.12));
  const key=new T.DirectionalLight(0xffe6cb,2.3);key.position.set(-5,9,6);world.add(key);
  const rim=new T.PointLight(0x72ecff,60,14);rim.position.set(3,4,3);world.add(rim);
  // Local luminous halos and angle-dependent pearl reflections.
  const spot=new T.ShaderMaterial({
    transparent:true,blending:T.AdditiveBlending,depthWrite:false,uniforms,
    vertexShader:`varying vec2 st;void main(){st=uv;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader:`varying vec2 st;uniform float pulse;
    void main(){
      vec2 p=st-.5;
      float r=length(p);
      float glow=pow(max(0.,1.-2.*r),2.8);
      float streak=exp(-abs(p.y)*129.)*max(0.,.42-abs(p.x));
      gl_FragColor=vec4(1.,.59,.28,(glow+streak)*(.43+pulse*.32));
    }`
  });
  for(const side of [-1,1]){
    const flare=new T.Mesh(new T.PlaneGeometry(3.9,3.9),spot);
    flare.position.set(side*6.19,2.36,4.4);
    flare.renderOrder=6;world.add(flare);
  }
  const pearl=new T.ShaderMaterial({
    uniforms,
    vertexShader:`varying vec3 N;void main(){N=normalMatrix*normal;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader:`varying vec3 N;uniform vec3 glow;uniform float pulse;
    void main(){
      vec3 n=normalize(N);
      float rim=pow(1.-abs(n.z),1.65);
      float shine=dot(n,normalize(vec3(-.45,.58,.85)));
      vec3 p=mix(vec3(.44,.31,.63),vec3(1.,.92,.9),.48+.47*n.y);
      p=mix(p,glow,.13+.18*sin(n.y*7.8+n.x*3.));
      p+=rim*vec3(.64,.76,1.)+pow(max(0.,shine),34.)+.12*pulse;
      p+=.46*exp(-abs(n.y+.61+.13*n.x)*11.);
      gl_FragColor=vec4(p,1.);
    }`
  });
  model.traverse(o=>{if(o.isMesh && o.material.name==='Moon')o.material=pearl});
  const dots=new T.BufferGeometry(),xyz=new Float32Array(480*3);
  for(let i=0;i<xyz.length;i+=3){
    xyz[i]=random()*16-8;xyz[i+1]=random()*9;xyz[i+2]=-2+random()*3;
  }
  dots.setAttribute('position',new T.BufferAttribute(xyz,3));
  const dust=new T.Points(dots,new T.ShaderMaterial({
    transparent:true,depthWrite:false,blending:T.AdditiveBlending,uniforms,
    vertexShader:`uniform float t,pulse;varying float a;
    void main(){
      vec3 p=position;
      float f=fract(sin(position.x*74.1)*6178.);
      p.y=mod(p.y+t*(.04+.16*f),9.);
      p.x+=.15*sin(p.y*.9+t*.5+position.z);
      a=(.6+.4*sin(t*1.4+position.x*51.))*(.58+pulse*.6);
      gl_PointSize=3.+f*f*14.;gl_Position=projectionMatrix*modelViewMatrix*vec4(p,1.);
    }`,
    fragmentShader:`varying float a;void main(){
      vec2 p=gl_PointCoord-.5;float d=length(p);
      float v=pow(max(0.,1.-2.*d),3.)+exp(-240.*abs(p.x*p.y))*max(0.,.45-d);
      gl_FragColor=vec4(.82,.94,1.,a*v);
    }`
  }));world.add(dust);

  const stars=new T.BufferGeometry(),starPoints=new Float32Array(96*3);
  for(let i=0;i<96;i++){
    starPoints[3*i]=(i%2?1:-1)*(1.75+random()*5.1);
    starPoints[3*i+1]=random()*4.6;
    starPoints[3*i+2]=random();
  }
  stars.setAttribute('position',new T.BufferAttribute(starPoints,3));
  const burst=new T.Points(stars,new T.ShaderMaterial({
    transparent:true,depthWrite:false,blending:T.AdditiveBlending,uniforms:{age:{value:10}},
    vertexShader:`uniform float age;varying float strength;
    void main(){
      float a=clamp(age-position.z*.58,0.,1.);
      strength=sin(a*3.14159);
      vec3 p=vec3(position.x*(1.+.15*a),position.y+1.+4.*a-1.2*a*a,3.);
      gl_PointSize=1.+strength*(16.+position.z*38.);
      gl_Position=projectionMatrix*modelViewMatrix*vec4(p,1.);
    }`,
    fragmentShader:`varying float strength;void main(){
      vec2 uv=abs(gl_PointCoord-.5);
      float d=pow(uv.x,.6)+pow(uv.y,.6);
      gl_FragColor=vec4(1.,.81,.4,strength*(1.-smoothstep(.38,.68,d)));
    }`
  }));
  burst.renderOrder=18;world.add(burst);
  const hud=titles();world.add(hud.plane);
  let portrait, last, beat=0, energy=0, cheer=0, prev, oldBass=0, hits=0, since=-2, sway=0;
  let accent=0, pulse=0, nod=0, treble=0;
  const target=new T.Vector3(), tint=new T.Color();
  const perform=createSinger();
  return function draw(s,pos,freq,mouth,timeMs=performance.now(),advanceOnly=false,features){
    const win=iframe.contentWindow;
    if(win.live2dOverlayState?.error)throw Error(win.live2dOverlayState.error);
    if(!win.renderLive2DFrame || !win.live2dOverlayState?.ready)return;
    const t=timeMs/1000, dt=last==null?1/30:Math.max(0,Math.min(.08,t-last));
    last=t;
    const range=(a,b)=>{
      let sum=0;for(let i=a;i<b;i++)sum+=freq[i];
      return sum/(b-a)/255;
    };
    const bass=range(1,6), mid=range(8,40), hi=range(80,280);
    if((bass>oldBass+.055 || bass>.36 && t>since+1.15) && bass>.28 && t>since+.36){
      accent=1;hits++;since=t;
    }
    // Give each accent a short attack and a slower release. Only the lights
    // follow the fast envelope. The singer stays grounded throughout the beat.
    const approach=(from,to,rate)=>from+(to-from)*(1-Math.exp(-dt*rate));
    beat=approach(beat,accent,13);
    accent*=Math.exp(-dt*5.5);
    nod=approach(nod,beat-.17*oldBass,8);
    treble=approach(treble,hi,9);
    oldBass+=(bass-oldBass)*(1-Math.exp(-dt*9));
    energy+=(mid-energy)*(1-Math.exp(-dt*6));
    const cheered=prev!==undefined && s.cheer!==prev;
    if(cheered){
      cheer=1;
      burst.material.uniforms.age.value=0;
    }
    burst.material.uniforms.age.value+=dt*.72;
    burst.visible=burst.material.uniforms.age.value<1.6;
    prev=s.cheer;cheer*=Math.exp(-dt*1.45);
    pulse=approach(pulse,beat*.52+oldBass*.40+cheer,12);
    const strength=pulse;
    const phrases=s.song.phrases ?? (s.song.id==='demo'?[[3.65,23.94]]:[[0,s.song.duration]]);
    const singing=s.playing && phrases.some(([a,b])=>pos>=a && pos<b);
    lift+=((singing?1:0)-lift)*(1-Math.exp(-dt*(singing?4:2.5)));
    for(const side of ['L','R']){
      const direction=side==='L'?-1:1;
      node('Bubbles'+side).position.y=Math.sin(t*.78+direction)*.32;
      node('Monitor'+side).scale.setScalar(.97);
      node('Filigree'+side).position.x=direction*.08*Math.sin(t*.72);
      node('Foam'+side).position.x=.12*Math.sin(t*.62);
    }
    for(const light of pearlLights)light.intensity=1.35+strength*1.8;
    const mode=s.theme==='auto'?['blue','pink','green'][Math.floor(hits/12)%3]:s.theme;
    const [water,glow,color]=palettes[mode], ease=1-Math.exp(-dt*1.15);
    uniforms.water.value.lerp(target.set(...water),ease);
    uniforms.glow.value.lerp(target.set(...glow),ease);
    uniforms.t.value=t;
    uniforms.pulse.value=strength;
    uniforms.treble.value=treble*2;
    materials.Aqua.emissive.lerp(tint.set(color),ease);
    materials.Aqua.emissiveIntensity=.64+strength;
    materials.Iris.emissiveIntensity=.65+treble*3;
    materials.Stardust.emissiveIntensity=.83+strength;
    rim.color.lerp(tint,ease);rim.intensity=48+strength*55;
    halo.rotation.z+=dt*(.035+energy*.12);
    jellies.forEach(({obj,y,size},i)=>{
      obj.position.y=y+Math.sin(t*.73+i*2)*.21+beat*.025;
      obj.scale.y=size*(1+Math.cos(t*1.7+i)*.047+treble*.12);
      obj.rotation.y=t*.14;
    });
    for(let i=0;i<2;i++)node('Shoal'+i).position.x=((t*(.45+.09*i)+5+i*7)%22)-11;
    bands.forEach((o,i)=>{
      const bin=Math.round(Math.pow(1.205,Math.abs(i-27.5)));
      const height=.08+.055*(1+Math.sin(i*.75+t*2))+2.15*(freq[bin]/255)**2;
      o.scale.y=approach(o.scale.y,height,10);
    });
    sway+=dt*(1.05+1.35*energy);
    const pose=perform(s,pos,mouth,features,{dt,energy,lift,nod,sway,cheered});
    if(s.speech){
      pose.mouth=.82*(s.speechMouth || 0);
      pose.face.ParamMouthForm=.37;
      pose.face.AngleY+=pose.mouth*2;
    }
    if(advanceOnly)return true;
    win.performancePose={...pose,energy,lift,nod,timeMs};
    const result=win.renderLive2DFrame({zoom:2.25,size:1080,timeMs});
    if(result.error)throw Error(result.error);
    if(!result.ready)return;
    if(!portrait){
      const map=new T.CanvasTexture(win.document.getElementById('c'));
      map.generateMipmaps=false;map.minFilter=T.LinearFilter;map.colorSpace=T.SRGBColorSpace;
      portrait=new T.Mesh(new T.PlaneGeometry(9,9),new T.MeshBasicMaterial({map,transparent:true,depthWrite:false}));
      // Restore the finger outlines in front of the mic handle. The mask samples
      // the already-rendered skin, so it follows the actual wrist every frame.
      fingers=new T.Mesh(new T.PlaneGeometry(1.2,1.2),new T.ShaderMaterial({
        transparent:true,depthTest:false,depthWrite:false,
        uniforms:{portraitTex:{value:map},grip:{value:grip}},
        vertexShader:`varying vec2 xy; void main(){
          vec4 world=modelMatrix*vec4(position,1.);xy=world.xy;
          gl_Position=projectionMatrix*viewMatrix*world;
        }`,
        fragmentShader:`varying vec2 xy;uniform vec2 grip;uniform sampler2D portraitTex;
        void main(){
          vec2 uv=(xy+vec2(4.5,0.))/9.;
          vec4 pixel=texture2D(portraitTex,uv);
          float mask=1.-smoothstep(.91,1.,length((xy-grip)*vec2(3.6,3.05)));
          float skin=smoothstep(.005,.093,pixel.r-pixel.b)+smoothstep(.88,.95,pixel.r);
          gl_FragColor=vec4(pixel.rgb,mask*clamp(skin,0.,1.));
          #include <colorspace_fragment>
        }`
      }));
      fingers.renderOrder=14;world.add(fingers);
      portrait.position.set(0,4.5,2);portrait.renderOrder=10;world.add(portrait);
    }
    portrait.material.map.needsUpdate=true;
    const hand=win.micGrip;
    if(hand){
      grip.set(hand.x,hand.y);
      mic.position.set(hand.x,hand.y,4.8);
      // Pivot at the actual fingers. Leave room for the lips when she turns.
      const clearance=Math.max(-.05,Math.min(.43,hand.x-hand.lipX-.34));
      mic.rotation.z=lift*(clearance-.055*pose.reach)-.12*(1-lift)+.018*Math.sin(sway);
      fingers.position.set(hand.x,hand.y,5.5);
    }
    hud.update(s,pos);
    renderer.render(world,camera);
    return renderer.getContext();
  };
}

/* The living orb, for real: a noise-displaced plasma sphere with a particle nebula, two
   reactor rings and bloom (Three.js + postprocessing, loaded from the CDN import map).

   The shape is displaced in the vertex shader and its normal is recomputed from the displaced
   surface by finite differences — that's what makes the bumps shade like relief instead of a
   faceted crystal. Colour is a deep textured body plus a luminous fresnel rim, so it reads as
   a plasma sphere rather than a white sun.

   Everything animated reads from motion.js and ui.js; nothing here decides state. If the
   import or WebGL fails, orb.js falls back to orb2d.js. */
import { COL, VIS, computeLevel, cursor, moodRGB } from './motion.js';
import { createSatellites } from './satellites.js';
import { ui } from './ui.js';
import { $ } from './util.js';

const PARTICLES = 2000;
const EASE = 0.05;            // how fast the core eases toward a new state's recipe
const BOUNCE_DECAY = 0.90;

/* 3D simplex noise (Ashima/Stefan Gustavson), shared by the displacement passes. */
const NOISE = `
  vec3 mod289(vec3 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 mod289(vec4 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 permute(vec4 x){return mod289(((x*34.0)+1.0)*x);}
  vec4 taylorInvSqrt(vec4 r){return 1.79284291400159-0.85373472095314*r;}
  float snoise(vec3 v){
    const vec2 C=vec2(1.0/6.0,1.0/3.0); const vec4 D=vec4(0.0,0.5,1.0,2.0);
    vec3 i=floor(v+dot(v,C.yyy)); vec3 x0=v-i+dot(i,C.xxx);
    vec3 g=step(x0.yzx,x0.xyz); vec3 l=1.0-g; vec3 i1=min(g.xyz,l.zxy); vec3 i2=max(g.xyz,l.zxy);
    vec3 x1=x0-i1+C.xxx; vec3 x2=x0-i2+C.yyy; vec3 x3=x0-D.yyy;
    i=mod289(i);
    vec4 p=permute(permute(permute(i.z+vec4(0.0,i1.z,i2.z,1.0))+i.y+vec4(0.0,i1.y,i2.y,1.0))+i.x+vec4(0.0,i1.x,i2.x,1.0));
    float n_=0.142857142857; vec3 ns=n_*D.wyz-D.xzx;
    vec4 j=p-49.0*floor(p*ns.z*ns.z); vec4 x_=floor(j*ns.z); vec4 y_=floor(j-7.0*x_);
    vec4 x=x_*ns.x+ns.yyyy; vec4 y=y_*ns.x+ns.yyyy; vec4 h=1.0-abs(x)-abs(y);
    vec4 b0=vec4(x.xy,y.xy); vec4 b1=vec4(x.zw,y.zw);
    vec4 s0=floor(b0)*2.0+1.0; vec4 s1=floor(b1)*2.0+1.0; vec4 sh=-step(h,vec4(0.0));
    vec4 a0=b0.xzyw+s0.xzyw*sh.xxyy; vec4 a1=b1.xzyw+s1.xzyw*sh.zzww;
    vec3 p0=vec3(a0.xy,h.x); vec3 p1=vec3(a0.zw,h.y); vec3 p2=vec3(a1.xy,h.z); vec3 p3=vec3(a1.zw,h.w);
    vec4 norm=taylorInvSqrt(vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3)));
    p0*=norm.x; p1*=norm.y; p2*=norm.z; p3*=norm.w;
    vec4 m=max(0.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.0); m=m*m;
    return 42.0*dot(m*m,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));
  }`;

const CORE_VERT = NOISE + `
  uniform float uTime,uLevel,uAmp,uFreq,uSpeed,uError;
  varying float vDisp; varying vec3 vVN; varying vec3 vVP;
  // radial displacement of a point on the unit sphere
  float disp(vec3 sp){
    float t=uTime*uSpeed;
    float n =snoise(sp*uFreq + vec3(0.0,0.0,t));
    float n2=snoise(sp*uFreq*2.3 + vec3(t*1.3,0.0,0.0))*0.5;
    float d=(n+n2)*uAmp*(0.65 + uLevel*0.7);
    d+=uError*snoise(sp*5.0 + vec3(t*3.0))*0.14;   // gentle concerned shudder, not spikes
    return d;
  }
  void main(){
    vec3 sp=normalize(position);
    float d0=disp(sp);
    vec3 p0=sp*(1.0+d0);
    // recompute the normal from the displaced surface (finite differences)
    // so bumps shade like real 3D relief instead of a faceted crystal
    vec3 ref=abs(sp.y)<0.99?vec3(0.0,1.0,0.0):vec3(1.0,0.0,0.0);
    vec3 t1=normalize(cross(sp,ref)); vec3 t2=cross(sp,t1);
    float e=0.035;
    vec3 sa=normalize(sp+t1*e); vec3 pa=sa*(1.0+disp(sa));
    vec3 sb=normalize(sp+t2*e); vec3 pb=sb*(1.0+disp(sb));
    vec3 nrm=normalize(cross(pa-p0,pb-p0));
    vDisp=d0;
    vVN=normalize(normalMatrix*nrm);
    vec4 mv=modelViewMatrix*vec4(p0,1.0); vVP=mv.xyz;
    gl_Position=projectionMatrix*mv;
  }`;

const CORE_FRAG = `
  uniform vec3 uColorA,uColorB; uniform float uBright,uOpacity,uLevel;
  varying float vDisp; varying vec3 vVN; varying vec3 vVP;
  void main(){
    vec3 N=normalize(vVN); vec3 V=normalize(-vVP);
    float fres=pow(1.0-clamp(dot(N,V),0.0,1.0),3.4);
    float m=clamp(vDisp*2.6+0.5,0.0,1.0);
    vec3 body=mix(uColorA,uColorB,m);
    // deep, textured core + luminous fresnel rim = a plasma sphere, not a white sun
    vec3 col=body*(0.09+0.26*m) + uColorB*fres*(0.95+uLevel*0.4);
    col*=uBright;
    gl_FragColor=vec4(col,uOpacity);
  }`;

const DUST_VERT = `
  attribute float aSeed; uniform float uTime,uLevel,uSwirl,uGather,uSpread,uPulse,uSize;
  varying float vA;
  void main(){
    vec3 p=position; float r=length(p);
    float ang=uTime*uSwirl*(0.5+aSeed); float ca=cos(ang), sa=sin(ang);
    vec3 sp=vec3(p.x*ca-p.z*sa, p.y, p.x*sa+p.z*ca);   // swirl around Y
    float rr=mix(r, mix(1.3,1.6,aSeed), uGather);       // gather into an orbit AROUND the core
    rr*=uSpread;
    rr+=uPulse*sin(uTime*2.2+aSeed*24.0)*0.4;           // breathing pulse (speaking/success)
    rr+=uLevel*0.4*sin(uTime*3.0+aSeed*10.0);           // audio jitter
    vec3 fp=normalize(sp)*rr; fp.y+=sin(uTime*0.3+aSeed*6.28)*0.07;
    vec4 mv=modelViewMatrix*vec4(fp,1.0);
    float tw=0.5+0.5*sin(uTime*1.5+aSeed*40.0);
    vA=(0.10+0.26*tw)*(0.5+uLevel*0.7);                 // dim motes, not a blinding cloud
    gl_PointSize=min(uSize*(0.5+aSeed*1.1)*(34.0/-mv.z), 9.0);  // fine stardust, not big bokeh
    gl_Position=projectionMatrix*mv;
  }`;

const DUST_FRAG = `
  uniform vec3 uColor; varying float vA;
  void main(){ vec2 c=gl_PointCoord-0.5; float d=dot(c,c); if(d>0.25) discard;
    gl_FragColor=vec4(uColor, smoothstep(0.25,0.0,d)*vA); }`;

/** Build the scene and start the render loop. Throws if WebGL or the CDN is unavailable. */
export async function init3D() {
  if (!window.WebGLRenderingContext) throw new Error('no webgl');
  const THREE = await import('three');
  const {EffectComposer}  = await import('three/addons/postprocessing/EffectComposer.js');
  const {RenderPass}      = await import('three/addons/postprocessing/RenderPass.js');
  const {UnrealBloomPass} = await import('three/addons/postprocessing/UnrealBloomPass.js');
  const {OutputPass}      = await import('three/addons/postprocessing/OutputPass.js');

  const canvas = $('scene');
  const renderer = new THREE.WebGLRenderer({canvas, antialias: true, alpha: true,
                                            powerPreference: 'high-performance'});
  renderer.setClearColor(0x000000, 0);
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 100);
  camera.position.z = 4.9;

  const uni = {
    uTime:{value:0}, uLevel:{value:0}, uAmp:{value:.15}, uFreq:{value:1.05}, uSpeed:{value:.2},
    uError:{value:0}, uBright:{value:1.0}, uOpacity:{value:1.0},
    uColorA:{value:new THREE.Color(COL.idle[0])}, uColorB:{value:new THREE.Color(COL.idle[1])},
  };
  const mat = new THREE.ShaderMaterial({uniforms: uni, transparent: true,
                                        vertexShader: CORE_VERT, fragmentShader: CORE_FRAG});
  const orb = new THREE.Mesh(new THREE.IcosahedronGeometry(1.0, 6), mat);

  // ---- particle nebula: an emotional cloud around the core ----
  const pbase = new Float32Array(PARTICLES * 3), pseed = new Float32Array(PARTICLES);
  for (let i = 0; i < PARTICLES; i++) {
    const y = 1 - (i / (PARTICLES - 1)) * 2, rr = Math.sqrt(Math.max(0, 1 - y * y));
    const a = i * 2.399963, rad = 1.85 + (i % 41) / 41 * 1.05;   // golden-angle spiral shell
    pbase[i*3] = Math.cos(a) * rr * rad; pbase[i*3+1] = y * rad; pbase[i*3+2] = Math.sin(a) * rr * rad;
    pseed[i] = (i % 997) / 997;
  }
  const pgeo = new THREE.BufferGeometry();
  pgeo.setAttribute('position', new THREE.BufferAttribute(pbase, 3));
  pgeo.setAttribute('aSeed', new THREE.BufferAttribute(pseed, 1));
  const puni = {uTime:{value:0}, uLevel:{value:0}, uColor:{value:new THREE.Color(COL.idle[1])},
                uSwirl:{value:.08}, uGather:{value:0}, uSpread:{value:1}, uPulse:{value:0}, uSize:{value:1}};
  const dust = new THREE.Points(pgeo, new THREE.ShaderMaterial({
    uniforms: puni, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
    vertexShader: DUST_VERT, fragmentShader: DUST_FRAG}));

  // ---- reactor halo: two rings that spin up with activity ----
  const mkRing = (rad, tube, tilt) => {
    const m = new THREE.Mesh(new THREE.TorusGeometry(rad, tube, 16, 240),
      new THREE.MeshBasicMaterial({color: new THREE.Color(COL.idle[1]), transparent: true,
                                   opacity: 0, blending: THREE.AdditiveBlending}));
    m.rotation.x = tilt;
    return m;
  };
  const ring = mkRing(1.5, 0.006, 1.15), ring2 = mkRing(1.74, 0.004, -0.6);

  // everything lives in one group that leans toward the cursor (feels aware of you)
  const world = new THREE.Group();
  world.add(orb, dust, ring, ring2);
  scene.add(world);

  // ---- tool satellites: one labelled solid per live tool call, outside the nebula ----
  // Needs the camera: each satellite's HTML label is projected to screen space every frame.
  const satellites = createSatellites(THREE, world, camera);

  const composer = new EffectComposer(renderer);
  composer.addPass(new RenderPass(scene, camera));
  const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 0.5, 0.5, 0.72);  // 0.72 → only the rim blooms
  composer.addPass(bloom);
  composer.addPass(new OutputPass());

  function resize3D() {
    const w = innerWidth, h = innerHeight, dpr = Math.min(2, devicePixelRatio || 1);
    renderer.setPixelRatio(dpr); renderer.setSize(w, h);
    composer.setPixelRatio(dpr); composer.setSize(w, h);
    bloom.setSize(w, h);
    camera.aspect = w / h; camera.updateProjectionMatrix();
  }
  resize3D();
  window.addEventListener('resize', resize3D);

  const colA = new THREE.Color(COL.idle[0]), colB = new THREE.Color(COL.idle[1]);
  const tA = new THREE.Color(), tB = new THREE.Color();
  let bounce = 0;                                  // 'happy' impulse (success / new turn)
  window.__orbBounce = () => { bounce = 1; };

  let last = performance.now();

  function loop() {
    requestAnimationFrame(loop);
    const now = performance.now(), t = now / 1000;
    const dt = Math.min(0.1, (now - last) / 1000);   // capped: a backgrounded tab returns
    last = now;                                      // with a huge delta, and would jump
    const lv = computeLevel(now);
    const v = VIS[ui.state] || VIS.idle;

    // core energy
    uni.uTime.value = t; uni.uLevel.value = lv;
    uni.uAmp.value    += (v.amp    - uni.uAmp.value) * EASE;
    uni.uFreq.value   += (v.freq   - uni.uFreq.value) * EASE;
    uni.uSpeed.value  += (v.speed  - uni.uSpeed.value) * EASE;
    uni.uBright.value += (v.bright - uni.uBright.value) * 0.06;
    uni.uError.value  += ((ui.state === 'error' ? 1 : 0) - uni.uError.value) * 0.12;
    uni.uOpacity.value += ((ui.state === 'disconnecting' ? 0.25 : 1) - uni.uOpacity.value) * 0.08;

    // colour: mood override > idle rainbow shimmer > per-emotion palette
    if (moodRGB) {
      tA.setRGB(moodRGB[0]/255, moodRGB[1]/255, moodRGB[2]/255);
      tB.setRGB(Math.min(1, moodRGB[0]/255+.28), Math.min(1, moodRGB[1]/255+.28), Math.min(1, moodRGB[2]/255+.28));
    } else if (ui.state === 'idle') {
      tA.setHSL((t*0.03) % 1, 0.72, 0.6); tB.setHSL((t*0.03+0.1) % 1, 0.85, 0.72);
    } else {
      const c = COL[ui.state] || COL.idle; tA.set(c[0]); tB.set(c[1]);
    }
    colA.lerp(tA, EASE); colB.lerp(tB, EASE);
    uni.uColorA.value.copy(colA); uni.uColorB.value.copy(colB);
    puni.uColor.value.copy(colB);

    // particle nebula: emotional behaviour
    puni.uTime.value = t; puni.uLevel.value = lv;
    puni.uSwirl.value  += (v.pS - puni.uSwirl.value) * 0.04;
    puni.uGather.value += (v.pG - puni.uGather.value) * 0.04;
    puni.uSpread.value += (v.pR - puni.uSpread.value) * 0.04;
    puni.uPulse.value  += (v.pP - puni.uPulse.value) * 0.06;

    // core: self-spin + emotional squash/stretch + happy bounce
    orb.rotation.y += v.rot + lv * 0.02;
    orb.rotation.x += v.rot * 0.4;
    bounce *= BOUNCE_DECAY;
    const pulse = 1 + lv * 0.18, by = bounce * 0.12;   // pump with the beat (shape, not light)
    orb.scale.x += (v.sx * pulse      - orb.scale.x) * 0.12;
    orb.scale.y += (v.sy * pulse + by - orb.scale.y) * 0.12;
    orb.scale.z += (v.sz * pulse      - orb.scale.z) * 0.12;

    // reactor rings: appear with activity, spin faster when thinking / in a call
    const ringOn = ui.inCall ? 0.7 : ui.state === 'thinking' ? 0.55 : ui.state === 'connecting' ? 0.5
                 : ui.state === 'speaking' ? (0.24 + lv * 0.25) : ui.state === 'success' ? 0.4 : 0;
    const rs = ui.state === 'thinking' ? 0.05 : ui.state === 'connecting' ? 0.03 : ui.inCall ? 0.012 : 0.02;
    [ring, ring2].forEach((rg, i) => {
      rg.material.color.copy(colB);
      rg.material.opacity += (ringOn - rg.material.opacity) * 0.08;
      rg.rotation.z += rs * (i ? -0.8 : 1);
      rg.rotation.y += rs * 0.4 * (i ? 1 : -1);
    });

    // tool satellites: they read the live call list themselves (activity.js)
    satellites.update(dt, lv);

    // parallax: the whole being leans toward your cursor
    world.rotation.y += (cursor.x * 0.30 - world.rotation.y) * 0.04;
    world.rotation.x += (cursor.y * 0.20 - world.rotation.x) * 0.04;

    bloom.strength = 0.30 + (v.bloom - 0.5) * 0.4 + lv * 0.28;
    composer.render();
  }
  loop();
}

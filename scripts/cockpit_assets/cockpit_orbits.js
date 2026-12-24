// The desktop exports the same contours, belt parameters and timings when it
// builds the cockpit. Rendering borrows the visible canvas and its frame clock.
window.orbitField = (() => {
  const design = /*__ORB_DESIGN__*/null;
  if (!design) return null;
  const {belts, shapes, hold, gather, glow, release} = design;
  const clamp = n => Math.min(1, Math.max(0, n));
  const seconds = () => performance.now() / 1000;
  const particles = [];
  let seed = 7891;
  const rand = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  const normal = () => Math.sqrt(-2*Math.log(rand())) * Math.cos(rand()*Math.PI*2);
  for (const [count,axis,tilt,inc,width,height,dir,light,strand] of belts) {
    for (let i=0;i<count;i++) {
      const r = Math.max(.32,Math.min(.57,axis+normal()*width));
      const inclination = clamp(.5 + .5*(inc+normal()*height))*2-1;
      particles.push({
        theta: Math.PI*2*(strand ? i/count : rand()), tilt, r, strand, inclination,
        depth: Math.sqrt(1-inclination*inclination), height: normal()*height*.54,
        rate: dir*(.46/(strand ? axis : r))**1.5*.45, phase: rand()*Math.PI*2,
        light: light*(.28+rand()**3*1.65), dx: normal()*.009, dy: normal()*.009,
        slot: (particles.length * 137) % shapes[0].length
      });
    }
  }
  // Keep each surface's input independent, including when the blueprint closes
  // mid-press. A short click, keyboard activation and card navigation stay native.
  function bind(button, signal, paused=()=>false) {
    if (!button?.addEventListener) return null;
    let down=null, suppress=false, form=-1, start=-Infinity, kick=0, landed=0;
    const on = (el,type,handler,capture=false) => el.addEventListener(type,handler,{signal,capture});
    function cancel() { down=null; suppress=false; start=-Infinity; kick=0; }
    function advance(now) {
      if (down && !down.drag && !down.held && now-down.at >= hold) {
        down.held=true;
        form=(form+1)%shapes.length;
        start=down.at+hold;
      }
    }
    on(button,'pointerdown',e=>{
      if (e.button!==0 || e.isPrimary===false || reducedMotion?.matches || paused()) return;
      suppress=false;
      down={id:e.pointerId, at:seconds(), x:e.clientX, y:e.clientY};
      button.setPointerCapture?.(e.pointerId);
    });
    on(button,'pointermove',e=>{
      if (down?.id===e.pointerId && Math.hypot(e.clientX-down.x,e.clientY-down.y)>6) down.drag=true;
    });
    on(button,'pointerup',e=>{
      if (down?.id!==e.pointerId) return;
      const now=seconds();
      advance(now);
      suppress=Boolean(down.held || down.drag);
      if (down.drag) {
        kick=Math.max(-1,Math.min(1,(e.clientX-down.x)/90));
        landed=now;
      }
      down=null;
    });
    on(button,'click',e=>{
      if (suppress && e.detail!==0) {
        e.stopImmediatePropagation();
        e.preventDefault();
      }
      suppress=false;
    },true);
    for(const name of ['lostpointercapture','pointercancel'])on(button,name,e=>{
      if(down?.id===e.pointerId)cancel();
    });
    on(document,'visibilitychange',cancel);
    on(window,'blur',cancel);
    reducedMotion?.addEventListener?.('change',cancel,{signal});
    return () => {
      const now=seconds();
      advance(now);
      const age=now-start;
      const t=clamp(Math.min(age/gather,(gather+glow+release-age)/release));
      const charge=down && !down.drag && !down.held ? clamp((now-down.at)/hold) : clamp(1-age/gather);
      const swing=now-landed<1.4?kick*Math.sin((now-landed)*13)*Math.exp(-(now-landed)*4):0;
      return {form,blend:t*t*(3-2*t),charge,swing};
    };
  }

  // Batch by hue and brightness to avoid thousands of CSS parses per frame.
  const bins=Array.from({length:24},()=>[]);
  function paint(ctx,cx,cy,size,phase,tilt,pitch,cue,colors) {
    if (!ctx.rect) return;
    const blend=cue?.blend||0, charge=cue?.charge||0;
    const contour=blend?shapes[cue.form]:null;
    const turn=tilt+.07*Math.sin(.47*phase)+.32*(cue?.swing||0)+.28*charge;
    const loose=particles.length-belts[belts.length-1][0];
    const flap=cue?.form===2?1-.21*Math.sin(phase*5.5)**2:1;
    for(const b of bins)b.length=0;
    let lastTilt, cs, sn;
    for(let i=0;i<particles.length;i++) {
      const p=particles[i];
      if (p.tilt!==lastTilt) {
        lastTilt=p.tilt;
        cs=Math.cos(turn+p.tilt); sn=Math.sin(turn+p.tilt);
      }
      const a=p.theta+phase*p.rate;
      const r=p.r*(1+.026*Math.sin(3*a-phase))*(1-.23*charge);
      const u=r*Math.cos(a), v=r*Math.sin(a), z=v*p.depth;
      const h=v*p.inclination+p.height+z*pitch;
      let x=u*cs-h*sn, y=u*sn+h*cs;
      const rim=clamp((x*x+y*y-.048)*17);
      const crest=Math.max(0,Math.cos(3*a-phase*1.89+p.tilt))**6;
      let weight=p.light*(z<0?rim:.5+.5*rim)*(.88+.18*Math.cos(p.phase+2.4*phase)+.46*crest)*(1+.8*z);
      if(p.strand)weight*=.16+crest*1.6;
      if(blend && i<loose) {
        const [tx,ty]=contour[p.slot];
        x+=(tx*flap+p.dx-x)*blend;
        y+=(ty+.012*Math.sin(phase*3)+p.dy-y)*blend;
        weight+=((.85+.33*Math.cos(p.phase+phase*3))*p.light-weight)*blend;
      }
      if(weight<.055)continue;
      const tint=clamp(.32+.94*x-.52*y);
      const hue=tint<.35?0:tint>.63?2:1;
      const level=Math.min(7,Math.floor(weight*5.7));
      const d=(p.strand?1.95:.85)+level*.14 + blend*.65;
      bins[hue*8+level].push(cx+x*size-d*.5,cy+y*size-d*.5,d);
    }
    ctx.save();
    ctx.globalCompositeOperation='lighter';
    for(let i=0;i<bins.length;i++){
      const b=bins[i];
      if(!b.length)continue;
      ctx.fillStyle='rgba('+colors[Math.floor(i/8)]+','+(.16+.117*(i%8))+')';
      ctx.beginPath();
      for(let j=0;j<b.length;j+=3)ctx.rect(b[j],b[j+1],b[j+2],b[j+2]);
      ctx.fill();
      if(i%8>=5 || blend>.15) {
        ctx.globalAlpha=.09+.13*blend;
        ctx.beginPath();
        for(let j=0;j<b.length;j+=3)ctx.rect(b[j]-1.1,b[j+1]-1.1,b[j+2]+2.2,b[j+2]+2.2);
        ctx.fill();
        ctx.globalAlpha=1;
      }
    }
    ctx.restore();
  }
  function filaments(ctx,view,scale,phase) {
    if(!ctx.rect)return;
    const out={};
    ctx.save();
    ctx.beginPath();
    for (const lane of [-.9,-.62,.48,.8]){
      for(let j=0;j<128;j++){
        const u=j/63.5-1,theta=u*1.85+lane*1.16+phase*.17;
        const y=lane*.4+(.31+.09*Math.sin(phase*.61))*Math.sin(2.1*theta+phase*.34);
        const rim=Math.sqrt(Math.max(0,.95-y*y));
        proj3D(out,rim*Math.sin(theta),y,rim*Math.cos(theta),view);
        const crest=Math.max(0,Math.cos(u*4-phase*1.45+lane))**10;
        const d=(1-u*u)**.6*(1.4+1.15*crest)*(.86+.48*out.pz);
        ctx.rect(out.px-d/2,out.py-d/2,d,d);
      }
    }
    ctx.fillStyle=particleColor('dot',.55);
    ctx.fill();
    ctx.restore();
  }
  return {bind,paint,filaments};
})();

/* One continuous map, one particle renderer. Only open subtrees take layout space. */
const neuralScene = (() => {
  const root = '@core';
  const narrow = 710;
  const clamp = (value, lo, hi) => Math.max(lo, Math.min(value, hi));
  const mix = (a,b,u) => a+(b-a)*u;
  const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  let scene;

  // Each depth owns a column. Only siblings at that depth need to make room.
  // Cross references are navigable in the inspector, never recursed into.
  function layout(index, open, compact) {
    const points = new Map([[root,{x:0,y:0,side:0,depth:0}]]);
    const heads = [...index.values()].filter(n=>!n.parent && n.id!==root && n.children.length);
    const split = Math.ceil(heads.length/2);
    const sides = [heads.slice(0,split),heads.slice(split)];
    if (open.has(root)) index.get(root).children.forEach((id,i)=>sides[i%2].push(index.get(id)));
    sides.forEach((side,i)=>{
      const dir=i?1:-1;
      const spacing=compact?74:Math.max(94,368/Math.max(2,side.length-1));
      let column=side.map((n,j)=>{
        const y=compact?192+j*spacing:(j-(side.length-1)/2)*spacing;
        const x=dir*(compact?120:338+50*Math.max(0,1-Math.abs(y)/180));
        points.set(n.id,{x,y,side:dir,depth:1,main:!n.parent});
        return n.id;
      });
      // Keep a lone open family near its parent. Pack parallel families only
      // when they meet. A deep branch must not shove the whole tree offscreen.
      for(let depth=2;column.length;depth++){
        const parents=column.filter(id=>open.has(id)&&index.get(id).children.length);
        const x=dir*((compact?383:633)+(depth-2)*256);
        const row=64, gutter=16;
        const heights=parents.map(id=>index.get(id).children.length*row);
        const extent=heights.reduce((sum,n)=>sum+n+gutter,-gutter);
        const top=compact?Math.max(192,192+(side.length-1)*spacing/2):0;
        const half=Math.max(248,extent/2), end=top+half;
        let cursor=top-half, remaining=extent;
        column=[];
        parents.forEach((id,k)=>{
          const height=heights[k];
          const start=clamp(points.get(id).y-height/2,cursor,end-remaining);
          for(const [j,child] of index.get(id).children.entries()){
            points.set(child,{x,y:start+(j+.5)*row,side:dir,depth});
            column.push(child);
          }
          cursor=start+height+gutter;
          remaining-=height+gutter;
        });
      }
    });
    return points;
  }

  function mount(el,index) {
    stop();
    if(!el)return;
    const world=el.querySelector('.dm-world');
    const canvas=world.querySelector('canvas'), ctx=canvas.getContext('2d');
    const items=new Map(),paths=new Map();
    for(const button of world.querySelectorAll('button[data-bp-id]'))items.set(button.dataset.bpId,button);
    for(const path of world.querySelectorAll('path[data-link]'))paths.set(path.dataset.link,path);
    const events=new AbortController();
    const s=scene={el,world,index,items,paths,events,scale:el.querySelector('.dm-scale'),positions:new Map(),camera:{x:0,y:0,z:1},
      paused:false,last:null,raf:0,userZoom:null,pan:null};
    const on=(target,name,fn,opt)=>target?.addEventListener?.(name,fn,{...opt,signal:events.signal});
    const play=window.orbitField?.bind(items.get('@core'),events.signal,()=>s.paused);
    // A fixed high-resolution backing surface keeps the exact overview mesh,
    // star sizes and colour balance. SVG paths and text remain vector sharp.
    const size=900;
    const ratio=Math.min(2,window.devicePixelRatio||1);
    canvas.width=canvas.height=size*ratio;
    ctx?.setTransform(ratio,0,0,ratio,0,0);
    s.paint=(animate=false,dt=0)=>{
      if(ctx)drawParticleField(ctx,size,size,animate,dt,false,play);
    };
    const motion=()=>{
      s.last=null;
      if(document.hidden) {
        if(s.raf)cancelAnimationFrame(s.raf);
        s.raf=0;
        return;
      }
      s.paint();
      refresh();
    };
    on(document,'visibilitychange',motion);
    on(reduce,'change',motion);
    bindCamera(s,on);
    if(typeof ResizeObserver==='function'){
      s.observer=new ResizeObserver(()=>{
        if(s===scene && s.state && (s.w!==el.clientWidth || s.h!==el.clientHeight)) refresh();
      });
      s.observer.observe(el);
    } else on(window,'resize',()=>refresh());
  }

  function frameArea(s) {
    const panel=bpElement('archInspectorBar');
    const side=!panel.hidden && s.w>narrow;
    const right=side ? panel.offsetWidth+28 : 0;
    const top=s.w<=narrow?56:60;
    const bottom=(!panel.hidden && !side?panel.offsetHeight:0)+54;
    const w=Math.max(160,s.w-right-32), h=Math.max(100,s.h-top-bottom);
    return {w,h,cx:(s.w-right)/2,cy:top+h/2};
  }

  function cameraFor(s,points,compact,fit) {
    const {w,h,cx,cy}=frameArea(s);
    const focus=points.get(s.state.selected)||points.get(root);
    let left=compact?-144:-235, right=-left, top=left, bottom=compact?157:248;
    for(const {x,y,depth} of points.values()){
      if(!depth)continue;
      left=Math.min(left,x-111);right=Math.max(right,x+111);
      top=Math.min(top,y-40);bottom=Math.max(bottom,y+40);
    }
    const natural=Math.min(w/(right-left),h/(bottom-top),compact?1.12:1.32);
    const min=compact ? .72 : .87;
    const atHome=!s.state.open.size && !s.state.selected;
    const homeScale=Math.min(w/(right-left),compact?natural:Math.max(natural,Math.min(.88,(s.h-60)/460)));
    const z=fit ? natural : (s.userZoom ?? (atHome ? homeScale : Math.max(min,natural)));
    if(fit)s.userZoom=z;
    // At readable zoom, prefer the chosen branch and its lineage to distant siblings.
    const aim=(lo,hi,available,at)=>{
      const half=available/z/2;
      return hi-lo<=half*2 ? (lo+hi)/2 : clamp(at,lo+half,hi-half);
    };
    const kids=s.index.get(s.state.selected)?.children||[];
    const follow=kids.map(id=>points.get(id)).find(Boolean);
    const fx=follow ? mix(focus.x,follow.x,.56) : focus.x;
    const fy=follow ? (follow.y+points.get(kids.at(-1)).y)/2 :
      compact && !focus.depth ? (top+bottom)/2 : focus.y;
    const mx=aim(left,right,w,fx), my=aim(top,bottom,h,fy);
    return {x:cx-mx*z,y:cy-my*z,z};
  }

  function link(from,to,compact) {
    const dir=to.side, hub=from.depth===0;
    const radius=compact?62:109;
    const ax=hub ? Math.atan2(to.y,to.x) : 0;
    const x=hub ? Math.cos(ax)*radius : from.x+dir*100;
    const y=hub ? Math.sin(ax)*radius : from.y;
    const ex=to.x-dir*(hub&&to.main?83:94),ey=to.y;
    if(hub && compact)return `M${x},${y} C0,${y+45} 0,${ey} ${ex},${ey}`;
    const gap=ex-x;
    return `M${x},${y} C${x+gap*.52},${y} ${ex-gap*.48},${ey} ${ex},${ey}`;
  }

  function moveWorld(s,camera) {
    s.camera=camera;
    s.world.style.transform=`translate(${camera.x}px,${camera.y}px) scale(${camera.z})`;
    const pct=Math.round(camera.z*100)+'%';
    if(s.scale.textContent!==pct)s.scale.textContent=pct;
  }

  function interpolate(s,u) {
    const {tracks,from,goal}=s.tween;
    for(const track of tracks){
      const {a,b,id}=track;
      const item=s.items.get(id), path=s.paths.get(id);
      const pos={...b,x:mix(a.x,b.x,u),y:mix(a.y,b.y,u),alpha:mix(a.alpha,b.alpha,u)};
      const opacity=pos.alpha*pos.alpha*(3-2*pos.alpha);
      item.style.transform=`translate(-50%,-50%) translate(${pos.x}px,${pos.y}px)`;
      item.style.opacity=String(opacity);
      s.positions.set(id,pos);
      if(path){
        path.setAttribute('d',link(s.positions.get(track.parent)||s.positions.get(root),pos,s.compact));
        path.style.opacity=String(pos.alpha);
      }
      if(u===1 && !b.alpha){
        item.hidden=true;
        if(path)path.style.opacity='0';
        s.positions.delete(id);
      }
    }
    if(!s.pan)moveWorld(s,{x:mix(from.x,goal.x,u),y:mix(from.y,goal.y,u),z:mix(from.z,goal.z,u)});
    if(u===1)s.tween=null;
  }
  function run(s) {
    if(s.raf||document.hidden)return;
    const tick=now=>{
      if(scene!==s)return;
      s.raf=0;
      if(document.hidden)return;
      const animate=!s.paused&&!reduce?.matches;
      if(s.tween){
        const t=animate ? clamp((now-s.tween.start)/460,0,1) : 1;
        interpolate(s,t*t*(3-2*t));
      }
      if(animate && (!s.last||now-s.last>=32)){
        s.paint(true,s.last?Math.min(.05,(now-s.last)/1000):1/60);
        s.last=now;
      }
      if(s.tween||animate)s.raf=requestAnimationFrame(tick);
    };
    s.raf=requestAnimationFrame(tick);
  }

  function refresh(state,fit=false) {
    const s=scene;
    if(!s)return;
    if(state){s.state=state;s.index=state.index;}
    if(!s.state)return;
    const {open,selected,paused}=s.state;
    s.w=s.el.clientWidth; s.h=s.el.clientHeight;
    s.compact=s.w<=narrow;
    s.paused=paused;
    if(!s.w||!s.h)return;
    const points=layout(s.index,open,s.compact);
    const chain=new Set();
    for(let n=s.index.get(selected);n;n=s.index.get(n.parent))chain.add(n.id);
    const tracks=[];
    const add=(id,b)=>{
      const parent=s.index.get(id).parent||root;
      const anchor=s.positions.get(parent)||points.get(parent)||b;
      // New children unfold from the parent connector, not from behind its text.
      const port=parent===root?0:b.side*194;
      const a=s.positions.get(id)||{...b,x:anchor.x+port,y:anchor.y,alpha:0};
      const item=s.items.get(id);
      item.hidden=false;
      item.inert=!b.alpha;
      item.dataset.side=b.side;
      item.classList.toggle('dm-active',chain.has(id));
      item.setAttribute('aria-pressed',String(id===selected));
      if(s.index.get(id).children.length)item.setAttribute('aria-expanded',String(open.has(id)));
      s.paths.get(id)?.classList.toggle('dm-route',chain.has(id));
      tracks.push({id,parent,a,b});
    };
    for(const [id,pos] of points)add(id,{...pos,alpha:1});
    for(const [id,a] of s.positions){
      if(points.has(id))continue;
      let parent=s.index.get(id).parent;
      while(parent&&!points.has(parent))parent=s.index.get(parent).parent;
      const target=points.get(parent||root);
      add(id,{...a,x:target.x+(target.depth?a.side*194:0),y:target.y,alpha:0});
    }
    const goal=cameraFor(s,points,s.compact,fit);
    s.tween={tracks,from:s.camera,goal,start:performance.now()};
    if(!s.positions.size || paused || reduce?.matches)interpolate(s,1);
    else interpolate(s,0);
    if(!s.last || paused || reduce?.matches)s.paint();
    run(s);
  }

  function zoom(factor,cx,cy) {
    const s=scene;
    if(!s)return;
    const at=frameArea(s);
    cx??=at.cx; cy??=at.cy;
    const {x,y,z}=s.camera;
    const next=clamp(z*factor,.18,2.8);
    s.userZoom=next;
    const goal={x:cx+(x-cx)*next/z,y:cy+(y-cy)*next/z,z:next};
    if(s.tween)s.tween.from=s.tween.goal=goal;
    moveWorld(s,goal);
  }
  function bindCamera(s,on) {
    const {el}=s;
    const touches=new Map();
    on(el,'wheel',e=>{
      e.preventDefault();
      const rect=el.getBoundingClientRect();
      zoom(Math.exp(clamp(-e.deltaY*(e.deltaMode ? .04 : .0016),-.35,.35)),e.clientX-rect.left,e.clientY-rect.top);
    },{passive:false});
    on(el,'pointerdown',e=>{
      if(e.button!==0||e.target.closest('button,.dm-dock'))return;
      el.setPointerCapture(e.pointerId);
      touches.set(e.pointerId,e);
      s.pan=true;
      el.classList.add('dm-moving');
    });
    on(el,'pointermove',e=>{
      const prev=touches.get(e.pointerId);
      if(!prev)return;
      touches.set(e.pointerId,e);
      const other=[...touches.values()].find(p=>p!==e);
      if(other){
        const r=el.getBoundingClientRect();
        const dist=p=>Math.hypot(other.clientX-p.clientX,other.clientY-p.clientY);
        zoom(dist(e)/Math.max(1,dist(prev)),(e.clientX+other.clientX)/2-r.left,(e.clientY+other.clientY)/2-r.top);
      }else moveWorld(s,{x:s.camera.x+e.clientX-prev.clientX,y:s.camera.y+e.clientY-prev.clientY,z:s.camera.z});
      if(s.tween)s.tween.from=s.tween.goal=s.camera;
    });
    const end=e=>{
      touches.delete(e.pointerId);
      if(touches.size)return;
      s.pan=false;
      el.classList.remove('dm-moving');
    };
    for(const type of ['pointerup','pointercancel','lostpointercapture'])on(el,type,end);
    on(el,'keydown',e=>{
      if(e.ctrlKey||e.metaKey||e.altKey)return;
      if(e.key==='0')refresh(null,true);
      else if(['+','=','-'].includes(e.key))zoom(e.key==='-' ? .82 : 1.22);
      else return;
      e.preventDefault();
    });
    on(el,'focusin',e=>{
      if(!e.target.matches('.dm-world button:focus-visible'))return;
      const pt=s.positions.get(e.target.dataset.bpId);
      if(!pt||s.tween)return;
      const {x,y,z}=s.camera,{w,h,cx,cy}=frameArea(s);
      const dx=pt.x*z+x-cx,dy=pt.y*z+y-cy;
      if(Math.abs(dx)>w/2-100*z || Math.abs(dy)>h/2-36*z)moveWorld(s,{x:x-dx,y:y-dy,z});
    });
  }
  function stop(){
    if(!scene)return;
    scene.observer?.disconnect();
    scene.events.abort();
    if(scene.raf)cancelAnimationFrame(scene.raf);
    scene=null;
  }
  function home(){if(scene)scene.userZoom=null;}
  return {mount,stop,refresh,zoom,home,layout};
})();

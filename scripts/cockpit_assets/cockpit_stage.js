const DATA = /*__COCKPIT_PAYLOAD__*/{};
let activeDrawerKind = null;
let CUR_LANG = (DATA.lang === 'en') ? 'en' : 'zh-CN';

function loadPalette() {
  const css = getComputedStyle(document.documentElement);
  const names = ['g0', 'g1', 'g2', 'ring', 'ring2', 'edge', 'node-hi', 'node-lo', 'dot', 'dust-hi', 'dust-lo', 'prism'];
  return Object.fromEntries(names.map(name => [name, css.getPropertyValue(`--c-${name}`).trim()]));
}

let palette = loadPalette();

// Only the local server's validated color variables are in this stylesheet.
// Missing means an older or partial response. Empty means restore defaults.
function syncOverviewTheme(overview) {
  const theme = document.documentElement.dataset.theme;
  const style = document.getElementById('user-theme');
  const css = overview?.user_theme_css;
  const changed = style && typeof css === 'string' && css !== style.textContent;
  if (changed) style.textContent = css;
  if (changed || (overview?.theme && overview.theme !== theme)) applyTheme(overview.theme || theme);
}

function applyTheme(theme) {
  const root = document.documentElement;
  const previous = root.dataset.theme;
  root.dataset.theme = theme === 'sovereign' ? 'sovereign' : 'standard';
  palette = loadPalette();
  window.syncStageAnimation?.(true);
  if (previous !== root.dataset.theme) {
    if (typeof refreshBlueprintTheme === 'function') refreshBlueprintTheme();
    window.syncRadarTheme?.();
  }
}

function particleColor(name, alpha) {
  return `rgba(${palette[name]}, ${alpha})`;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

function cockpitTextElement(tag, className, text = '') {
  const el = document.createElement(tag);
  el.className = className;
  el.textContent = text;
  return el;
}

function formatCockpitDate(value) {
  const time = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(time)
    ? new Date(time).toLocaleString(CUR_LANG, { dateStyle: 'medium', timeStyle: 'short' })
    : '';
}

const MOTION = {
  "orbitSpeed": 0.5,
  "orbitRadiansPerSecond": 0.39,
  "orbitTiltRadiansPerSecond": 0.882,
  "dustRadiansPerSecond": 0.27,
  "dustSpeedSpread": 0.072,
  "coreSpeed": 0.5,
  "coreRadiansPerSecond": 1.32,
  "coreSpeedSpread": 0.36,
  "linkSpeed": 0.5,
  "linkCyclesPerSecond": {"idle": 0.7056, "hover": 1.386},
  "reducedSpeed": 0.5,
  "reducedAmplitude": 0.5,
  "breathSeconds": 5.75,
  "breathAmplitude": {"glow": 0.15, "edges": 0.08, "ring": 0.035, "dust": 0.10},
  "breathLag": {"glow": 0, "edges": 0.15, "ring": 0.30, "dust": 0.45},
  "mobilityMin": 0.35,
  "haloThreshold": 0.74,
  "tidalPull": 1.35,
  "engageBlend": 0.058,
  "releaseBlend": 0.042,
  "pullFrequency": 9,
  "returnFrequency": 3.25,
  "returnDamping": 0.77,
  "angularSpeedLimit": 2.8,
  "parkingSpeedLimit": 500,
  "haloBreathPx": 2,
  "jitterPx": 1.2
};

const TAU = Math.PI * 2;
const FRAME_SECONDS = 1 / 60;

function breathPhase(time, layer, reduced = false) {
  const speed = reduced ? MOTION.reducedSpeed : 1;
  const amplitude = MOTION.breathAmplitude[layer] * (reduced ? MOTION.reducedAmplitude : 1);
  const phase = time * speed / MOTION.breathSeconds - MOTION.breathLag[layer];
  return 1 + amplitude * Math.sin(TAU * phase);
}

function tidalOffset(slot, mobility, att, direction) {
  return att * mobility * MOTION.tidalPull * Math.sin(direction - slot);
}

function settleFactors(dt, returning) {
  const frequency = returning ? MOTION.returnFrequency : MOTION.pullFrequency;
  const decay = frequency * (returning ? MOTION.returnDamping : 1);
  const oscillation = returning ? Math.sqrt(frequency * frequency - decay * decay) : 0;
  const envelope = Math.exp(-decay * dt);
  return {
    decay, stiffness: frequency * frequency,
    cosine: envelope * (returning ? Math.cos(oscillation * dt) : 1),
    sine: envelope * (returning ? Math.sin(oscillation * dt) / oscillation : dt)
  };
}

// Integrate the damped spring analytically. The renderer supplies a reusable output.
function springStep(state, goal, dt, factors, speedLimit, out = {}) {
  const error = state.value - goal;
  const speed = state.speed;
  const next = goal + factors.cosine * error + factors.sine * (speed + factors.decay * error);
  const velocity = factors.cosine * speed - factors.sine * (factors.decay * speed + factors.stiffness * error);
  const maxStep = speedLimit * dt;
  out.value = state.value + Math.max(-maxStep, Math.min(maxStep, next - state.value));
  out.speed = Math.max(-speedLimit, Math.min(speedLimit, velocity));
  return out;
}

/* === 1. Canvas 3D 星核、神经网、呼吸星尘环及四卡片潮汐 === */
const stageEl = document.getElementById('stage');
const coreCv = document.getElementById('coreCanvas');
const coreCtx = coreCv?.getContext('2d');
const linkCv = document.getElementById('linkCanvas');
const linkCtx = linkCv?.getContext('2d');

const STARDUST = [];
const CORE_DOTS = [];
const NET_NODES = [];
const NET_EDGES = [];
const stageCards = [...document.querySelectorAll('.node-card')];
const ringStream = {
  active: 0, tx: 0, ty: 0, hw: 120, hh: 56,
  angle: 0, still: 0, holding: false
};
const CARD_NEAR_PX = 125;
const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)');
const overviewPlay = window.orbitField?.bind(document.querySelector('.core-hotspot'),undefined,
  ()=>!DATA.overview?.any_provider_connected);
let hoverCardId = null;
let pointer = { x: -9999, y: -9999, nx: 0, ny: 0, active: false };

(function initParticles() {
  let seed = 1337;
  const rnd = () => { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; };

  // 110 颗内核粒子
  for (let i = 0; i < 110; i++) {
    CORE_DOTS.push({
      theta: rnd() * Math.PI * 2,
      r: 0.14 + rnd() * 0.28,
      ix: (rnd() - 0.5) * 2.2,
      iz: (rnd() - 0.5) * 2.0,
      spd: (rnd() > 0.5 ? 1 : -1) * (MOTION.coreRadiansPerSecond + rnd() * MOTION.coreSpeedSpread),
      sz: 0.9 + rnd() * 1.4,
      ox: 0, oy: 0
    });
  }

  // 150 颗中层斐波那契球面网络节点
  const N = 150;
  const phi = Math.PI * (3 - Math.sqrt(5));
  for (let i = 0; i < N; i++) {
    const y = 1 - (i / (N - 1)) * 2;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const th = phi * i;
    NET_NODES.push({ x: Math.cos(th) * r, y, z: Math.sin(th) * r, px: 0, py: 0, pz: 0, ox: 0, oy: 0 });
  }
  for (let i = 0; i < N; i++) {
    const a = NET_NODES[i];
    const near = [];
    for (let j = i + 1; j < N; j++) {
      const b = NET_NODES[j];
      const d = Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
      if (d < 0.44) near.push([d, j]);
    }
    near.sort((u, v) => u[0] - v[0]);
    for (let k = 0; k < Math.min(2, near.length); k++) NET_EDGES.push([i, near[k][1]]);
  }

  // 500 颗外层三倾角星尘环粒子
  const rings = [
    { count: 220, tx: 0.42, tz: -0.26, rMin: 1.15, rMax: 1.56, dir: 1 },
    { count: 165, tx: -0.58, tz: 0.34, rMin: 1.22, rMax: 1.66, dir: -0.82 },
    { count: 115, tx: 1.05, tz: 0.16, rMin: 1.26, rMax: 1.62, dir: 0.64 }
  ];
  for (const rg of rings) {
    for (let i = 0; i < rg.count; i++) {
      const slot = TAU * (i + rnd()) / rg.count;
      const radius = rg.rMin + rnd() * (rg.rMax - rg.rMin);
      const tiltX = rg.tx + (rnd() - 0.5) * 0.14;
      const tiltZ = rg.tz + (rnd() - 0.5) * 0.14;
      const mobility = MOTION.mobilityMin + rnd() * (1 - MOTION.mobilityMin);
      const parks = mobility >= MOTION.haloThreshold;
      STARDUST.push({
        slot, mobility, radius, spin: 0,
        sinX: Math.sin(tiltX), cosX: Math.cos(tiltX),
        sinZ: Math.sin(tiltZ), cosZ: Math.cos(tiltZ),
        spd: rg.dir * (MOTION.dustRadiansPerSecond + rnd() * MOTION.dustSpeedSpread),
        sz: 0.75 + rnd() * 1.45,
        phase: rnd() * TAU,
        offset: {value: 0, speed: 0},
        parking: parks ? {u: 0, x: {value: 0, speed: 0}, y: {value: 0, speed: 0}} : null,
        wx: 0, wy: 0, ox: 0, oy: 0
      });
    }
  }
  const parkers = STARDUST.filter(sd => sd.parking).sort((a, b) => a.slot - b.slot);
  parkers.forEach((sd, i) => { sd.parking.u = (i + 0.5) / parkers.length; });
})();

let sw = 0, sh = 0, dpr = 1;
function resizeStage() {
  if (!stageEl || !coreCtx || !linkCtx) return;
  const rect = stageEl.getBoundingClientRect();
  sw = rect.width; sh = rect.height;
  if (!sw || !sh) return;
  dpr = Math.min(2, window.devicePixelRatio || 1);
  coreCv.width = Math.round(sw * dpr); coreCv.height = Math.round(sh * dpr);
  linkCv.width = Math.round(sw * dpr); linkCv.height = Math.round(sh * dpr);
  coreCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  linkCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  syncStageAnimation(true);
}

stageEl?.addEventListener('mousemove', e => {
  const rect = stageEl.getBoundingClientRect();
  pointer.x = e.clientX - rect.left;
  pointer.y = e.clientY - rect.top;
  pointer.nx = (pointer.x / Math.max(1, sw) - 0.5) * 2;
  pointer.ny = (pointer.y / Math.max(1, sh) - 0.5) * 2;
  pointer.active = true;
});
stageEl?.addEventListener('mouseleave', () => {
  pointer.active = false; pointer.nx = 0; pointer.ny = 0;
});

stageCards.forEach(card => {
  card.addEventListener('mouseenter', () => hoverCardId = card.dataset.node);
  card.addEventListener('mouseleave', () => hoverCardId = null);
  card.addEventListener('focus', () => hoverCardId = card.dataset.node);
  card.addEventListener('blur', () => hoverCardId = null);
});

function setProjection(view, ay, ax, cx, cy, scale) {
  view.cyv = Math.cos(ay); view.syv = Math.sin(ay);
  view.cxv = Math.cos(ax); view.sxv = Math.sin(ax);
  view.cx = cx; view.cy = cy; view.scale = scale;
}

function proj3D(out, x, y, z, view) {
  const {cyv, syv, cxv, sxv, cx, cy, scale} = view;
  const x1 = x * cyv + z * syv;
  const z1 = -x * syv + z * cyv;
  const y2 = y * cxv - z1 * sxv;
  const z2 = y * sxv + z1 * cxv;
  const persp = 2.9 / (2.9 - z2 * 0.62);
  out.px = cx + x1 * scale * persp;
  out.py = cy + y2 * scale * persp;
  out.pz = z2;
}

function cardTargetBox(card, stageRect) {
  const r = card.getBoundingClientRect();
  const left = r.left - stageRect.left, top = r.top - stageRect.top;
  return {
    left, top, right: left + r.width, bottom: top + r.height,
    cx: left + r.width * 0.5, cy: top + r.height * 0.5,
    hw: r.width * 0.5 + 14, hh: r.height * 0.5 + 12
  };
}

function updateRingStream(cx, cy, stageRect, frames) {
  let goalBox = null, goalStrength = 0;
  const hovered = hoverCardId && stageCards.find(el => el.dataset.node === hoverCardId);
  if (hovered) {
    goalBox = cardTargetBox(hovered, stageRect);
    goalStrength = 1;
  } else if (pointer.active) {
    for (let i = 0; i < stageCards.length; i++) {
      const box = cardTargetBox(stageCards[i], stageRect);
      const dx = Math.max(box.left - pointer.x, 0, pointer.x - box.right);
      const dy = Math.max(box.top - pointer.y, 0, pointer.y - box.bottom);
      const dist = Math.hypot(dx, dy);
      if (dist < CARD_NEAR_PX) {
        const u = 1 - dist / CARD_NEAR_PX;
        const s = u * u * (3 - 2 * u) * 0.88;
        if (s > goalStrength) {
          goalStrength = s;
          goalBox = box;
        }
      }
    }
  }

  if (goalBox && goalStrength > 0.01) {
    const follow = ringStream.active < 0.025 ? 1 : 1 - Math.pow(0.91, frames);
    ringStream.tx += (goalBox.cx - ringStream.tx) * follow;
    ringStream.ty += (goalBox.cy - ringStream.ty) * follow;
    ringStream.hw += (goalBox.hw - ringStream.hw) * follow;
    ringStream.hh += (goalBox.hh - ringStream.hh) * follow;
  }

  ringStream.holding = goalStrength > 0.01;
  const rate = goalStrength > ringStream.active ? MOTION.engageBlend : MOTION.releaseBlend;
  ringStream.active += (goalStrength - ringStream.active) * (1 - Math.pow(1 - rate, frames));
  ringStream.still += (Number(ringStream.holding) - ringStream.still) * (1 - Math.pow(0.88, frames));
  ringStream.angle = Math.atan2(ringStream.ty - cy, ringStream.tx - cx);
}

function setHaloShape(halo, hw, hh) {
  halo.radius = Math.min(26, hw, hh);
  halo.flatX = hw - halo.radius;
  halo.flatY = hh - halo.radius;
  halo.corner = halo.radius * Math.PI / 2;
  halo.quadrant = halo.flatX + halo.corner + halo.flatY;
}

function roundedCardHaloPoint(out, u, halo, pad) {
  const quarter = Math.floor(u * 4);
  const progress = u * 4 - quarter;
  const distance = (quarter % 2 === 0 ? progress : 1 - progress) * halo.quadrant;
  let x, y;
  if (distance < halo.flatX) {
    x = distance;
    y = halo.flatY + halo.radius + pad;
  } else if (distance < halo.flatX + halo.corner) {
    const angle = (distance - halo.flatX) / halo.radius;
    x = halo.flatX + Math.sin(angle) * (halo.radius + pad);
    y = halo.flatY + Math.cos(angle) * (halo.radius + pad);
  } else {
    x = halo.flatX + halo.radius + pad;
    y = halo.quadrant - distance;
  }
  out.x = ringStream.tx + (quarter < 2 ? x : -x);
  out.y = ringStream.ty + (quarter === 0 || quarter === 3 ? y : -y);
}

const stageView = {}, projectedDot = {}, haloShape = {}, haloPoint = {};
let angY = 0, orbitTime = 0, ringTime = 0, breathTime = 0, paraX = 0, paraY = 0;
let linkTime = 0, animReq = null, stageFrameDrawn = false;
const stageClock = {last: null};

function drawStage(animate, dt = FRAME_SECONDS) {
  drawParticleField(coreCtx, sw, sh, animate, dt, true, overviewPlay);
}

// The overview sleeps under the architecture overlay. Both surfaces share one
// simulation, palette and clock. Card attraction belongs only to the overview.
function drawParticleField(coreCtx, sw, sh, animate, dt, overview = false, play = null) {
  if (sw > 0 && sh > 0) {
    if (overview) stageFrameDrawn = true;
    const reduced = Boolean(reducedMotion?.matches);
    const cue = !reduced && animate ? play?.() : null;
    const speed = reduced ? MOTION.reducedSpeed : 1;
    const motionDt = animate ? dt * speed : 0;
    const frames = motionDt / FRAME_SECONDS;
    if (animate) {
      const parallax = 1 - Math.pow(0.955, frames);
      paraX += ((overview ? pointer.nx * 0.12 : 0) - paraX) * parallax;
      paraY += ((overview ? pointer.ny * 0.09 : 0) - paraY) * parallax;
      angY += MOTION.orbitRadiansPerSecond * MOTION.orbitSpeed * motionDt;
      orbitTime += MOTION.orbitSpeed * motionDt;
      breathTime += dt;
      linkTime += MOTION.linkSpeed * motionDt;
    }

    const centerX = sw * 0.5, centerY = sh * (overview ? 0.48 : 0.5);
    const cx = centerX + paraX * 22;
    const cy = centerY + paraY * 18;
    const scale = Math.min(sw, sh) * (overview ? 0.215 : 0.25);
    const stageRect = overview ? stageEl.getBoundingClientRect() : null;
    if (animate && overview) updateRingStream(centerX, centerY, stageRect, frames);
    const ringDt = motionDt * (overview ? 1 - ringStream.still : 1) * MOTION.orbitSpeed;
    ringTime += ringDt;
    const ax = 0.34 + Math.sin(orbitTime * MOTION.orbitTiltRadiansPerSecond) * 0.10 + paraY;
    const ay = angY + paraX;
    const glowBreath = breathPhase(breathTime, 'glow', reduced);
    const edgeBreath = breathPhase(breathTime, 'edges', reduced);
    const ringBreath = breathPhase(breathTime, 'ring', reduced);
    const dustBreath = breathPhase(breathTime, 'dust', reduced);

    coreCtx.clearRect(0, 0, sw, sh);
    coreCtx.save();
    if(cue?.blend)coreCtx.globalAlpha=1-.89*cue.blend;

    const rg = coreCtx.createRadialGradient(cx, cy, 2, cx, cy, scale * 1.55);
    rg.addColorStop(0, particleColor('g0', 0.40 * glowBreath));
    rg.addColorStop(0.23, particleColor('g1', 0.23 * glowBreath));
    rg.addColorStop(0.58, particleColor('g2', 0.09 * glowBreath));
    rg.addColorStop(1, particleColor('g2', 0));
    coreCtx.fillStyle = rg;
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.6, 0, TAU); coreCtx.fill();

    coreCtx.strokeStyle = particleColor('ring', 0.20);
    coreCtx.lineWidth = 1.1;
    const ringRadius = scale * ringBreath;
    const ringAngle = ringTime * MOTION.orbitRadiansPerSecond;
    coreCtx.beginPath(); coreCtx.arc(centerX, centerY, ringRadius * 1.18, ringAngle * 0.7, ringAngle * 0.7 + 1.55); coreCtx.stroke();
    coreCtx.beginPath(); coreCtx.arc(centerX, centerY, ringRadius * 1.18, ringAngle * 0.7 + 2.8, ringAngle * 0.7 + 4.2); coreCtx.stroke();
    coreCtx.strokeStyle = particleColor('ring2', 0.22);
    coreCtx.beginPath(); coreCtx.arc(centerX, centerY, ringRadius * 1.06, -ringAngle * 1.1, -ringAngle * 1.1 + 1.9); coreCtx.stroke();

    coreCtx.globalCompositeOperation = 'lighter';

    setProjection(stageView, ay, ax, cx, cy, scale * 0.88);
    for (const nd of NET_NODES) proj3D(nd, nd.x, nd.y, nd.z, stageView);

    coreCtx.lineWidth = 0.75;
    for (let i = 0; i < NET_EDGES.length; i++) {
      const [a, b] = NET_EDGES[i];
      const pa = NET_NODES[a], pb = NET_NODES[b];
      const mz = (pa.pz + pb.pz) * 0.5;
      const alpha = (0.04 + Math.max(0, (mz + 1) * 0.5) * 0.18) * edgeBreath;
      coreCtx.strokeStyle = particleColor('edge', alpha.toFixed(3));
      coreCtx.beginPath(); coreCtx.moveTo(pa.px, pa.py); coreCtx.lineTo(pb.px, pb.py); coreCtx.stroke();
    }

    for (const {px, py, pz} of NET_NODES) {
      const nz = Math.max(0, Math.min(1, (pz + 1) * 0.5));
      const rad = 0.9 + nz * 2.0;
      const alpha = 0.18 + nz * 0.65;
      coreCtx.fillStyle = particleColor(nz > 0.75 ? 'node-hi' : 'node-lo', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(px, py, rad, 0, Math.PI * 2); coreCtx.fill();
    }

    setProjection(stageView, ay * .52, ax-.41, cx, cy, scale*.93);
    window.orbitField?.filaments(coreCtx,stageView,scale,orbitTime*1.6);
    setProjection(stageView, ay * 0.7, ax, cx, cy, scale * 0.92);
    for (let i = 0; i < CORE_DOTS.length; i++) {
      const cp = CORE_DOTS[i];
      cp.theta += cp.spd * MOTION.coreSpeed * motionDt;
      const lx = Math.cos(cp.theta) * cp.r, lz = Math.sin(cp.theta) * cp.r;
      const cix = Math.cos(cp.ix), six = Math.sin(cp.ix);
      const yr = -lz * six, zr = lz * cix;
      const ciz = Math.cos(cp.iz), siz = Math.sin(cp.iz);
      const xr = lx * ciz - yr * siz, yr2 = lx * siz + yr * ciz;
      proj3D(projectedDot, xr, yr2, zr, stageView);
      const {px, py, pz} = projectedDot;
      const alpha = Math.min(0.95, 0.45 + Math.max(0, pz + 0.4) * 0.45);
      coreCtx.fillStyle = particleColor('dot', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(px, py, cp.sz, 0, Math.PI * 2); coreCtx.fill();
    }

    setProjection(stageView, ringAngle * 0.4, (0.34 + Math.sin(ringTime * MOTION.orbitTiltRadiansPerSecond) * 0.10) * 0.7,
      centerX, centerY, scale);
    const att = overview && ringStream.holding ? ringStream.active : 0;
    const spring = settleFactors(motionDt, !overview || !ringStream.holding);
    const amplitude = reduced ? MOTION.reducedAmplitude : 1;
    const jitter = MOTION.jitterPx * amplitude;
    const jitterTime = breathTime * speed * 1.15;
    const haloBreath = MOTION.haloBreathPx * (ringBreath - 1) / MOTION.breathAmplitude.ring;
    const dock = att * att;
    if (dock > 0) setHaloShape(haloShape, ringStream.hw, ringStream.hh);
    for (const sd of STARDUST) {
      sd.spin += sd.spd * ringDt;
      const theta = sd.slot + sd.spin;
      const lx = Math.cos(theta) * sd.radius, lz = Math.sin(theta) * sd.radius;
      const yr = -lz * sd.sinX, zr = lz * sd.cosX;
      proj3D(projectedDot, lx * sd.cosZ - yr * sd.sinZ, lx * sd.sinZ + yr * sd.cosZ, zr, stageView);
      const {px, py, pz} = projectedDot;
      const dx = px - centerX, dy = py - centerY;
      const slot = Math.atan2(dy, dx);
      const goal = att > 0 ? tidalOffset(slot, sd.mobility, att, ringStream.angle) : 0;
      if (animate) springStep(sd.offset, goal, motionDt, spring, MOTION.angularSpeedLimit, sd.offset);

      const angle = slot + sd.offset.value;
      const radius = Math.hypot(dx, dy) * ringBreath;
      const ringX = centerX + Math.cos(angle) * radius;
      const ringY = centerY + Math.sin(angle) * radius;
      let x = ringX, y = ringY;
      if (sd.parking) {
        const parking = sd.parking;
        // At full attraction each selected particle settles at its own perimeter slot.
        if (animate) {
          let goalX = 0, goalY = 0;
          if (dock > 0) {
            roundedCardHaloPoint(haloPoint, parking.u, haloShape, haloBreath + 2.5 * Math.sin(sd.phase));
            goalX = (haloPoint.x - ringX) * dock;
            goalY = (haloPoint.y - ringY) * dock;
          }
          springStep(parking.x, goalX, motionDt, spring, MOTION.parkingSpeedLimit, parking.x);
          springStep(parking.y, goalY, motionDt, spring, MOTION.parkingSpeedLimit, parking.y);
        }
        x += parking.x.value;
        y += parking.y.value;
      }

      sd.ox = x - centerX - dx * ringBreath;
      sd.oy = y - centerY - dy * ringBreath;
      sd.wx = x + jitter * Math.cos(jitterTime + sd.phase);
      sd.wy = y + jitter * Math.sin(jitterTime + sd.phase);
      const nz = Math.max(0, Math.min(1, (pz + 1.6) / 3.2));
      const alpha = (0.14 + nz * 0.68) * dustBreath;
      const rad = (0.5 + nz * 1.03) * sd.sz;
      coreCtx.fillStyle = particleColor(nz > 0.7 ? 'dust-hi' : 'dust-lo', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(sd.wx, sd.wy, rad, 0, TAU); coreCtx.fill();
    }
    coreCtx.restore();

    window.orbitField?.paint(coreCtx,cx,cy,scale*3.48,orbitTime*1.6,paraX,paraY,cue,
      [palette.ring,palette['dust-hi'],palette.prism]);
    if (!overview) return;

    // Connect the overview cards to the star core.
    linkCtx.clearRect(0, 0, sw, sh);
    stageCards.forEach((card, idx) => {
      const r = card.getBoundingClientRect();
      const tx = r.left - stageRect.left + r.width * 0.5;
      const ty = r.top - stageRect.top + r.height * 0.5;
      const ang = Math.atan2(ty - cy, tx - cx);
      const sx = cx + Math.cos(ang) * (scale * 0.98);
      const sy = cy + Math.sin(ang) * (scale * 0.98);
      const ex = tx - Math.cos(ang) * 44;
      const ey = ty - Math.sin(ang) * 26;
      const hi = hoverCardId === card.dataset.node;

      linkCtx.strokeStyle = particleColor('ring', (hi ? 0.35 : 0.08) * edgeBreath);
      linkCtx.lineWidth = hi ? 1.6 : 1.0;
      linkCtx.setLineDash([4, 6]);
      linkCtx.beginPath(); linkCtx.moveTo(sx, sy); linkCtx.lineTo(ex, ey); linkCtx.stroke();
      linkCtx.setLineDash([]);

      const t = (linkTime * (hi ? MOTION.linkCyclesPerSecond.hover : MOTION.linkCyclesPerSecond.idle) + idx * 0.21) % 1;
      const px = sx + (ex - sx) * t, py = sy + (ey - sy) * t;
      linkCtx.fillStyle = particleColor('ring2', (hi ? 0.85 : 0.30) * edgeBreath);
      linkCtx.beginPath(); linkCtx.arc(px, py, hi ? 2.8 : 2.0, 0, Math.PI * 2); linkCtx.fill();
    });
  }
}

// Both visible canvases aim for 60 fps, independent of pointer activity.
// Carry the deadline forward to avoid rounding 144 Hz displays down to 48 fps.
function particleDelta(clock, now) {
  const period = FRAME_SECONDS * 1000;
  if (clock.last !== null && now < clock.next - 1) return 0;
  const dt = clock.last === null ? FRAME_SECONDS : Math.min(.05, (now - clock.last) / 1000);
  const late = clock.last === null || now - clock.next >= period;
  clock.next = (late ? now : clock.next) + period;
  clock.last = now;
  return dt;
}

function renderFrame(timestamp) {
  animReq = null;
  if (document.hidden || !DATA.overview?.any_provider_connected) return;
  // Some webviews update matches without dispatching a change event.
  if (reducedMotion?.matches) {
    syncStageAnimation(true);
    return;
  }
  const dt = particleDelta(stageClock, timestamp);
  if (dt > 0) drawStage(true, dt);
  animReq = requestAnimationFrame(renderFrame);
}

function syncStageAnimation(redraw = false) {
  if (redraw) stageFrameDrawn = false;
  const covered = document.querySelector?.('.cfg-mask.open, .arch-mask.open, dialog[open]');
  if (!document.hidden && !covered && !reducedMotion?.matches &&
      DATA.overview?.any_provider_connected && sw > 0 && sh > 0) {
    if (animReq === null) animReq = requestAnimationFrame(renderFrame);
    return;
  }
  stageClock.last = null;
  if (animReq !== null) {
    cancelAnimationFrame(animReq);
    animReq = null;
    stageFrameDrawn = false;
  }
  if (!document.hidden && !stageFrameDrawn) drawStage(false);
}

window.syncStageAnimation = syncStageAnimation;
// Stop the canvas underneath full-screen overlays. Watch their own toggles only,
// not account form mutations or particle frames, and resume on the last close.
if (typeof MutationObserver === 'function') {
  // Keep keyboard navigation inside the visible panel, including after re-authentication.
  const masks = [...document.querySelectorAll('.cfg-mask')];
  const background = document.querySelectorAll('.topbar, .stage');
  let returnFocus = null;
  function syncPanelFocus() {
    const current = masks.find(mask => mask.classList.contains('open'));
    if (current && !returnFocus) returnFocus = document.activeElement;
    background.forEach(el => { el.inert = Boolean(current); });
    masks.forEach(mask => { mask.inert = Boolean(current && current !== mask); });
    if (current && !current.contains(document.activeElement)) {
      (current.querySelector('.cfg-tab.on, input:not(:disabled)') || current.querySelector('button'))?.focus();
    } else if (!current && returnFocus) {
      const target = returnFocus.isConnected && !returnFocus.closest('[inert]') && returnFocus !== document.body
        ? returnFocus : document.getElementById('cfgLaunchBtn');
      target?.focus({ preventScroll: true });
      returnFocus = null;
    }
  }
  const observer = new MutationObserver(records => {
    syncStageAnimation();
    if (records.some(record => masks.includes(record.target))) syncPanelFocus();
  });
  for (const layer of document.querySelectorAll('.cfg-mask, .arch-mask, dialog')) {
    observer.observe(layer, { attributeFilter: ['class', 'open'] });
  }
}
document.addEventListener('visibilitychange', () => syncStageAnimation());
window.addEventListener('resize', resizeStage);
reducedMotion?.addEventListener?.('change', () => syncStageAnimation(true));
resizeStage();

/* === 2. Overview and details === */
const drawer = document.getElementById('drawer');
const drawerMask = document.getElementById('drawerMask');
const drawerTitle = document.getElementById('drawerTitle');
const drawerSub = document.getElementById('drawerSub');
const drawerBody = document.getElementById('drawerBody');
let capTab = 'tools';
let capFilter = '';

const DRAWER_GROUPS = {
  brain: ['router'],
  agenda: ['memory'],
  links: ['entries', 'cloud', 'worker'],
  kit: ['skills', 'capabilities']
};

function inDrawer(section) {
  return (DRAWER_GROUPS[activeDrawerKind] || [activeDrawerKind]).includes(section);
}

function overviewText(key, values) {
  const label = uiT(`overview.${key}`);
  return values ? fmtX(label, values) : label;
}

function setOverviewText(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value;
}

function renderToolActivity() {
  const entries = DATA.recentToolCalls || [];
  const latest = entries.at(-1);
  const summary = document.getElementById('toolActivitySummary');
  if (summary) {
    summary.hidden = !latest;
    if (latest) {
      const status = overviewText(latest.ok ? 'tool_activity_ok' : 'tool_activity_error');
      summary.textContent = latest.tool + ' · ' + latest.duration_ms + ' ms';
      summary.title = overviewText('tool_activity') + ' · ' + summary.textContent + ' · ' + status;
      summary.setAttribute('aria-label', summary.title);
      summary.classList.toggle('incomplete', !latest.ok);
    }
  }
  const panel = document.getElementById('toolActivityPanel');
  if (!panel) return;
  panel.hidden = !entries.length;
  const list = panel.querySelector('ol');
  if (!list) return;
  list.replaceChildren(...entries.slice().reverse().map(entry => {
    const row = cockpitTextElement('li', 'd-row tool-activity-row');
    const name = cockpitTextElement('span', 'mono tool-activity-name', entry.tool);
    const tier = overviewText('tool_tier_' + entry.tier);
    const status = overviewText(entry.ok ? 'tool_activity_ok' : 'tool_activity_error');
    row.append(name, cockpitTextElement('span', 'tool-activity-meta', tier + ' · ' + entry.duration_ms + ' ms · ' + status));
    return row;
  }));
}

function setToolActivity(entries) {
  if (!Array.isArray(entries) || JSON.stringify(entries) === JSON.stringify(DATA.recentToolCalls)) return;
  DATA.recentToolCalls = entries;
  renderToolActivity();
}

function pendingTaskCount() {
  return (DATA.today?.todos || []).filter(task => !task.done).length;
}

function setAgendaActivity(snapshot) {
  if (snapshot === undefined) return; // Partial configuration and legacy responses.
  if (snapshot?.as_of < DATA.agendaActivity?.as_of) return;
  DATA.agendaActivity = snapshot || { live: null };
  renderAgendaActivity();
}

function renderAgendaActivity() {
  const en = CUR_LANG === 'en';
  const snapshot = DATA.agendaActivity;
  const live = snapshot?.live;
  const state = {
    queued: en ? 'Queued' : '排队中', running: en ? 'In progress' : '处理中',
    waiting: en ? 'Waiting for a reply' : '等待回复', stopping: en ? 'Stopping' : '正在停止'
  };
  const phase = live && Object.hasOwn(state, live.state) ? state[live.state] : '';
  const focus = live?.approvals ? (en ? 'Needs approval' : '等你确认') :
    phase || (snapshot?.review ? (en ? 'Check result' : '待核对') :
      snapshot?.paused ? (en ? 'Paused' : '已中断') : '');
  const pending = overviewText('pending', { count: pendingTaskCount() });
  setOverviewText('nodeAgendaMetric', focus ? focus + ' · ' + pending : pending);

  const panel = document.getElementById('agendaActivity');
  if (!panel || !snapshot) return;
  panel.hidden = false;
  const time = panel.querySelector('time');
  time.textContent = Number.isSafeInteger(snapshot.as_of) ?
    (en ? 'Checked ' : '更新于 ') + new Date(snapshot.as_of).toLocaleTimeString(CUR_LANG) : '';
  const rows = [];
  function row(label, detail, tone = 'blue') {
    rows.push('<li><span class="tag ' + tone + '">' + esc(label) + '</span><span>' + esc(detail) + '</span></li>');
  }
  if (!live) {
    row(en ? 'Desktop' : '桌面对话', en ? 'Live status unavailable.' : '暂时无法读取当前状态。');
  } else {
    if (live.approvals) {
      row(en ? 'Your decision' : '等你确认', en ? 'Review pending requests on the desktop (' + live.approvals + ').' :
        '请回到桌面对话核对 ' + live.approvals + ' 项操作。', 'warn');
    }
    if (phase) {
      const controls = [];
      if (live.can_add) controls.push(en ? 'add details' : '补充要求');
      if (live.can_stop) controls.push(en ? 'stop waiting' : '停止等待');
      const help = controls.length ? (en ? 'In desktop chat you can ' + controls.join(' or ') + '.' :
        '可在桌面对话中' + controls.join('或') + '。') : (en ? 'Desktop chat' : '桌面对话');
      row(phase, help);
    }
  }
  if (snapshot.review) {
    row(en ? 'Check result' : '待核对', en ? 'Check the original chat before resubmitting (' + snapshot.review + ').' :
      snapshot.review + ' 项操作的结果待核对。请查看原对话，先别重复提交。', 'warn');
  }
  if (snapshot.paused) {
    row(en ? 'Paused' : '已中断', en ? 'Reply “resume” in desktop chat to continue (' + snapshot.paused + ').' :
      snapshot.paused + ' 件事可以接着办。在桌面对话中回复「继续」。');
  }
  if (snapshot.unavailable) {
    row(en ? 'Local records' : '本机记录', en ? 'Some records are unavailable.' : '部分记录暂时无法读取。', 'warn');
  }
  if (!rows.length) row(en ? 'Desktop' : '桌面对话', en ? 'No active request.' : '暂无正在处理的请求。');

  const outcomes = [];
  for (const [key, label] of [
    ['unknown', en ? 'Outcome unconfirmed' : '结果待核对'],
    ['blocked', en ? 'Not executed' : '未执行'],
    ['requested', en ? 'Confirmation requested' : '曾请求确认'],
    ['reported', en ? 'Reported successful, unverified' : '工具报告成功，尚未核实'],
    ['verified', en ? 'To-do write verified' : '已核实待办写入']
  ]) {
    const count = snapshot.receipts?.[key];
    if (Number.isSafeInteger(count) && count > 0) outcomes.push(label + ' × ' + count);
  }
  if (outcomes.length) {
    row(en ? 'Latest receipts' : '最近操作回执', outcomes.join(' · ') +
      (en ? '. Enter /receipts in desktop chat.' : '。在桌面对话中输入 /receipts 查看。'),
      snapshot.receipts.unknown ? 'warn' : 'blue');
  }
  const list = panel.querySelector('ul');
  const html = rows.join('');
  if (html !== list.innerHTML) list.innerHTML = html;
}

function refreshStageOverview() {
  const model = DATA.overview?.model_short;
  const label = model || overviewText('no_model');
  const { oaiUsed = 0, oaiCap = 0, oaiTripped } = DATA.apiBudget || {};
  const showBudget = DATA.apiBudget?.hasOaiKey || oaiUsed > 0;
  const pending = pendingTaskCount();
  const worker = DATA.worker || {};
  const workerKey = worker.queued ? 'worker_queue' : worker.online ? 'worker_idle' : 'worker_offline';

  setOverviewText('brainPillVal', label);
  document.getElementById('brainPillVal')?.classList.toggle('warn', Boolean(showBudget && oaiTripped));
  setOverviewText('kpiTodosVal', pending);
  setOverviewText('brandTimeVal', String(DATA.scannedAt || '').slice(11, 16));
  setOverviewText('coreCaption', model ? overviewText('model_online', { model }) : label);
  setOverviewText('nodeBrainMetric', label);
  setOverviewText('nodeBrainSub', !showBudget ? overviewText(model ? 'provider_settings' : 'choose_provider') :
    overviewText('remaining_quota', { amount: `$${Math.max(0, oaiCap - oaiUsed).toFixed(2)}` }));
  renderAgendaActivity();
  setOverviewText('nodeAgendaSub', DATA.nextReminder === null ? overviewText('reminder_unavailable') :
    DATA.nextReminder ? overviewText('next_reminder', { time: DATA.nextReminder }) : overviewText('no_reminder'));
  setOverviewText('nodeLinksMetric', overviewText('online', { on: DATA.onlineChannels, total: DATA.totalChannels }));
  setOverviewText('nodeLinksSub', `${overviewText(DATA.cloud?.online ? 'cloud_on' : 'cloud_off')} · ${overviewText(workerKey, { count: worker.queued })}`);
  setOverviewText('nodeKitSub', overviewText('tool_count', { count: (DATA.tools || []).length }));
  renderToolActivity();
}

function getSlotMap() {
  const map = {};
  ((DATA.overview && DATA.overview.slots) || []).forEach(s => { map[s.slot] = s; });
  return map;
}

function slotLabel(target, key = 'display_label') {
  if (DATA.overview?.any_provider_connected === false || !target) return overviewText('no_model');
  return (target[key] || '') + (target.unconnected ? ` · ${overviewText('state_off')}` : '');
}

function formatFallbackLine(slotItem) {
  if (DATA.overview?.any_provider_connected === false) return '';
  const parts = [];
  if (slotItem.fallback_1?.display_label) parts.push(slotItem.fallback_1.display_label);
  if (slotItem.fallback_2?.display_label) parts.push(slotItem.fallback_2.display_label);
  return parts.length ? `${overviewText('route_fallback')} · ${parts.join(' → ')}` : '';
}

function evalRoute(txt) {
  const s = (txt || '').trim();
  const sm = getSlotMap();
  let hit = 'fast';
  if (/(用|换|切|让)\s*(claude\s*sonnet|sonnet)/i.test(s)) {
    hit = 'sonnet_direct';
  } else if (/(用|换|切|让)\s*(claude|opus|克劳德)|rebuttal|回复审稿人|严苛审稿|终审修改/i.test(s)) {
    hit = 'apex';
  } else if (/(用|换|切)\s*(deepseek|ds)/i.test(s)) {
    hit = 'fallback';
  } else if (/(用|换|切)\s*(gpt|codex)|代码|编码|业务逻辑|脚本|重构|排错|报错|bug|批量|全量|逐条/i.test(s) || s.length >= 600) {
    hit = 'workload';
  } else if (/深度|全面|彻底|精修|论文|综述|开题|答辩|latex/i.test(s)) {
    hit = 'research_deep';
  } else if (/调研|检索|对比|梳理|评估|规划|方案|周报|总结|润色|降重|摘要|看图|截图/i.test(s)) {
    hit = 'research';
  }

  const slots = (DATA.overview && DATA.overview.slots) || [];
  const grid = document.getElementById('simTierGrid');
  const note = document.getElementById('simTierNote');
  if (grid) {
    grid.innerHTML = slots.map(sl => {
      const priLbl = slotLabel(sl.primary);
      const fbLbl = formatFallbackLine(sl);
      return `<div class="tier-box ${sl.slot === hit ? 'on' : ''}">` +
        `<div class="d-row"><span class="d-name">${esc(overviewText('slot_' + sl.slot) || sl.title)}</span>` +
        `<span class="tag ${sl.is_custom ? 'ok' : 'blue'}">${esc(slotLabel(sl.primary, 'short_tag'))}</span></div>` +
        `<div class="d-desc">${esc(overviewText('route_primary'))} · ${esc(priLbl)}</div>` +
        (fbLbl ? `<div class="d-desc">${esc(fbLbl)}</div>` : '') +
        `</div>`;
    }).join('');
  }
  if (note) {
    if (DATA.overview?.any_provider_connected === false) {
      note.textContent = slotLabel(null);
    } else if (hit === 'sonnet_direct' && DATA.overview?.connected_providers?.includes('agy')) {
      note.textContent = 'Claude Sonnet';
    } else {
      const matched = sm[hit] || sm.fast || {};
      note.textContent = overviewText('route_match', {
        slot: overviewText('slot_' + matched.slot) || matched.title || hit,
        model: slotLabel(matched.primary)
      });
    }
  }
}

function renderCapList() {
  const box = document.getElementById('capListBox');
  if (!box) return;
  const kw = capFilter.trim().toLowerCase();
  const src = capTab === 'modules' ? blueprintModuleCatalog() : (DATA[capTab] || []);
  const filtered = kw ? src.filter(it => it.name.toLowerCase().includes(kw) || it.desc.toLowerCase().includes(kw)) : src;
  if (!filtered.length) {
    box.textContent = overviewText('no_matches');
    return;
  }
  box.innerHTML = filtered.map(it =>
    `<div class="item-row"><div class="item-key">${esc(it.name)}</div><div class="item-val">${esc(it.desc)}</div></div>`
  ).join('');
}

function switchCapTab(tab, el) {
  capTab = tab;
  document.getElementById('capDrawerBody')?.querySelectorAll('.sub-tab').forEach(b => b.classList.remove('on'));
  if (el) el.classList.add('on');
  renderCapList();
}

function renderMemoryTreeExtra(mt) {
  const box = document.getElementById('memoryTreeExtraBox');
  if (!box) return;
  const drawers = Array.isArray(mt?.drawers) ? mt.drawers : [];
  const entryCount = drawer => drawer.entry_count ?? drawer.count ?? drawer.entries;
  const records = Number(mt?.total_entries ?? drawers.reduce((sum, drawer) => sum + (Number(entryCount(drawer)) || 0), 0));
  const summary = overviewText(records ? 'vault_records' : 'vault_archived', {
    vault: DATA.vaultCount || 0, records
  });
  const nameMap = { ledger: 'memory_ledger', notes: 'memory_notes', memo: 'memory_notes', ideas: 'memory_ideas' };
  const details = records ? drawers.map(drawer => {
    const key = drawer.drawer || drawer.name || drawer.id;
    const label = drawer.label || (Object.hasOwn(nameMap, key) ? overviewText(nameMap[key]) : key) || overviewText('memory');
    const count = entryCount(drawer);
    const status = count == null ? overviewText('state_on') : overviewText('memory_records', { count });
    return `<div class="d-row" style="padding:4px 0;"><span class="d-name">${esc(label)}</span><span class="tag blue">${esc(status)}</span></div>`;
  }).join('') : '';
  box.innerHTML = `<div class="d-desc" id="memoryTreeSummary">${esc(summary)}</div>${details}
    <button class="chip-btn" type="button" onclick="openConfigCenter('ledger')">${esc(uiT('ledger.open'))} →</button>`;
}

function renderAgyQuota() {
  const quota = DATA.agy_quota;
  const box = document.getElementById('agyQuotaBox');
  if (!box) return;
  box.textContent = '';
  if (!quota?.available) return;
  const card = cockpitTextElement('section', 'd-card');
  const pctFormat = new Intl.NumberFormat(CUR_LANG, { maximumFractionDigits: 1 });
  for (const [key, label] of [['gemini', 'Gemini'], ['claude', 'Claude']]) {
    const group = cockpitTextElement('div', 'agy-quota-heading');
    for (const [window, term] of [['5h', 'five_hour'], ['weekly', 'weekly']]) {
      const pct = quota[`${key}_${window}_pct`];
      if (!Number.isFinite(pct) || pct < 0 || pct > 100) continue;
      const caption = uiT(`quota.${term}`);
      const row = cockpitTextElement('div', 'bar-row agy-quota-row');
      const progress = document.createElement('progress');
      progress.className = pct <= 15 ? 'bar-track low' : 'bar-track';
      progress.max = 100;
      progress.value = pct;
      progress.setAttribute('aria-label', `${label} ${caption}`);
      row.append(cockpitTextElement('span', '', caption), progress, cockpitTextElement('span', 'mono', `${pctFormat.format(pct)}%`));
      group.append(row);
    }
    if (!group.childElementCount) continue;
    group.prepend(cockpitTextElement('h3', 'd-name', label));
    const reset = formatCockpitDate(quota[`${key}_5h_reset`]);
    if (reset) group.append(cockpitTextElement('div', 'd-desc', fmtX(uiT('quota.reset'), { time: reset })));
    card.append(group);
  }
  if (!card.childElementCount) return;
  const heading = cockpitTextElement('h2', 'sec-title', uiT('quota.title'));
  if (quota.stale) card.append(cockpitTextElement('p', 'd-desc', uiT('quota.stale')));
  box.append(heading, card);
}

function drawerStatus(label, active, on = 'state_on', off = 'state_off') {
  return '<div class="d-card d-row"><span class="d-name">' + esc(overviewText(label)) +
    '</span><span class="tag ' + (active ? 'ok' : 'blue') + '">' + esc(overviewText(active ? on : off)) + '</span></div>';
}

function renderRouterDrawerBody(simValue = '') {
  const container = document.getElementById('routerDrawerBody');
  if (!container) return;
  const budget = DATA.apiBudget || {};
  const services = [
    ['OpenAI', budget.oaiUsed, budget.oaiCap, budget.oaiPct, budget.oaiTripped],
    ['Gemini', budget.gemUsed, budget.gemCap, budget.gemPct, budget.gemTripped]
  ].filter(([name, used]) => used > 0 || (name === 'OpenAI' ? budget.hasOaiKey : budget.hasGemKey));
  container.innerHTML = [
    '<div class="d-card d-row"><span class="d-name">' + esc(overviewText('routing')) + '</span>' +
      '<button type="button" class="chip-btn" onclick="openConfigCenter(DATA.overview?.any_provider_connected ? \'routing\' : \'providers\')">' +
      esc(overviewText('settings')) + '</button></div>',
    '<input class="sim-input" id="simBox" value="' + esc(simValue) + '" placeholder="' + esc(overviewText('route_prompt')) +
      '" oninput="evalRoute(this.value)"/>',
    '<div class="tier-mini" id="simTierGrid"></div>',
    '<div class="d-card"><div class="mono" id="simTierNote"></div></div>',
    '<div id="agyQuotaBox"></div>',
    services.length ? '<div class="sec-title">' + esc(overviewText('spend')) + '</div>' : ''
  ].join('') + services.map(([name, spent = 0, limit = 0, pct = 0, capped]) =>
    '<div class="d-card"><div class="d-row"><span class="d-name">' + name +
    '</span><span class="tag ' + (capped ? 'warn' : 'ok') + '">$' + spent.toFixed(2) + '/$' + limit.toFixed(0) +
    '</span></div><progress class="bar-track" max="100" value="' + pct + '" aria-label="' +
    esc(name + ' · ' + overviewText('spend')) + '"></progress></div>'
  ).join('');
  evalRoute(simValue);
  renderAgyQuota();
}

function agendaList(rows, milestone) {
  if (!rows.length) {
    return `<div class="d-card"><p class="d-desc">${esc(overviewText(milestone ? 'no_milestones' : 'no_todos'))}</p></div>`;
  }
  const items = rows.map(row => {
    const label = row.date === '近期' ? overviewText('upcoming') : row.date;
    const date = row.date_iso
      ? `<time class="todo-date" datetime="${esc(row.date_iso)}">${esc(label)}</time>`
      : label ? `<span class="todo-date">${esc(label)}</span>` : '';
    const state = milestone ? ' milestone' : row.done ? ' done' : '';
    return `<li class="todo-row${state}"><span class="todo-title">${esc(row.text)}</span>${date}</li>`;
  });
  return `<ul class="d-card todo-list">${items.join('')}</ul>`;
}

function agendaDrawerContent() {
  return '<section id="agendaActivity" hidden><div class="d-row"><h2 class="sec-title">' +
    (CUR_LANG === 'en' ? 'Desktop activity' : '在办事项') + '</h2><time></time>' +
    '<button class="chip-btn" type="button" onclick="wakeDesktopHud()">' +
    esc(overviewText('open_hud')) + ' →</button></div>' +
    '<ul class="d-card" aria-live="polite"></ul></section>' +
    drawerHeading('milestones') + agendaList(DATA.today?.deadlines || [], true) +
    drawerHeading('tasks') + agendaList(DATA.today?.todos || [], false) +
    drawerHeading('memory') + '<div class="d-card" id="memoryTreeExtraBox"></div>';
}

function workerDrawerContent() {
  const worker = DATA.worker || {};
  const metrics = [['queued', worker.queued], ['running', worker.running],
    ['awaiting', worker.awaitingBoss], ['completed', worker.completed]];
  return drawerHeading('worker') + drawerStatus('worker', worker.online) +
    '<div class="metric-grid">' + metrics.map(([title, count]) =>
      '<div class="metric-cell"><div class="metric-num mono">' + (count ?? 0) + '</div><div class="metric-lbl">' +
      esc(overviewText(title)) + '</div></div>'
    ).join('') + '</div>' +
    '<div class="d-card"><div class="d-name">' + esc(overviewText('billing')) + '</div><div class="d-desc">' +
    esc(overviewText('settled')) + ' ¥' + (worker.settledCny || 0).toFixed(2) + ' · ' +
    esc(overviewText('unsettled')) + ' ¥' + (worker.pendingCny || 0).toFixed(2) + '</div></div>';
}

function drawerHeading(key) {
  return `<h2 class="sec-title" data-ui="overview.${esc(key)}">${esc(overviewText(key))}</h2>`;
}

function buildDrawerSection(section) {
  switch (section) {
    case 'router':
      return '<div id="routerDrawerBody"></div>';
    case 'memory':
      return agendaDrawerContent();
    case 'entries':
      return drawerHeading('links') + (DATA.channels || []).map(channel =>
        drawerStatus('channel_' + channel.key, channel.on)).join('');
    case 'cloud': {
      const cloud = DATA.cloud || {};
      return drawerHeading('cloud') + drawerStatus('cloud', cloud.online, 'state_ready', 'state_unavailable') +
        drawerStatus('mobile', cloud.mobileAlive) + drawerStatus('standby', cloud.hasDeepSeek, 'state_ready', 'state_unavailable');
    }
    case 'worker':
      return workerDrawerContent();
    case 'skills':
      return drawerHeading('skills') + '<div id="skillsDrawerBody"></div>';
    case 'capabilities':
      return '<section id="toolActivityPanel" hidden>' + drawerHeading('tool_activity') +
        '<ol class="d-card tool-activity-list" tabindex="0" aria-label="' + esc(overviewText('tool_activity')) +
        '"></ol></section><section id="capDrawerBody">' +
        '<input class="sim-input" placeholder="' + esc(overviewText('catalog_search')) + '" value="' + esc(capFilter) +
        '" oninput="capFilter=this.value;renderCapList()"/><div class="sub-tabs">' +
        ['tools', 'skills', ...(blueprintModuleCatalog().length ? ['modules'] : [])].map(key =>
          '<button type="button" class="sub-tab ' + (capTab === key ? 'on' : '') + '" onclick="switchCapTab(\'' + key + '\', this)">' +
          esc(overviewText(key)) + ' (' + (key === 'modules' ? blueprintModuleCatalog() : (DATA[key] || [])).length + ')</button>'
        ).join('') + '</div><div id="capListBox"></div></section>';
    default:
      return '';
  }
}

function openDrawer(kind, cardEl) {
  if (!drawer || !drawerMask || !drawerTitle || !drawerSub || !drawerBody) return;
  const group = DRAWER_GROUPS[kind] ? kind : Object.keys(DRAWER_GROUPS).find(key => DRAWER_GROUPS[key].includes(kind));
  if (!group) return;
  activeDrawerKind = group;
  document.querySelectorAll('.node-card').forEach(card => {
    card.classList.toggle('active', cardEl ? card === cardEl : card.dataset.node === group);
  });
  drawerTitle.textContent = overviewText(group === 'kit' ? 'toolkit' : group);
  drawerSub.textContent = group === 'agenda' ? overviewText('agenda_counts', {
    tasks: pendingTaskCount(), milestones: DATA.today?.deadlines?.length || 0
  }) : '';
  drawerBody.innerHTML = DRAWER_GROUPS[group].map(section =>
    '<section class="drawer-section">' + buildDrawerSection(section) + '</section>'
  ).join('');
  drawerMask.classList.add('open');
  drawer.classList.add('open');
  drawer.inert = false;
  drawer.setAttribute('aria-hidden', 'false');

  if (inDrawer('router')) {
    renderRouterDrawerBody();
    if (isLive()) void hydrateLiveOverview(true);
  }
  if (inDrawer('memory')) {
    renderAgendaActivity();
    renderMemoryTreeExtra(DATA.memoryTree);
  }
  if (inDrawer('skills')) {
    renderSkillsDrawer();
    void refreshSkills();
  }
  if (inDrawer('capabilities')) {
    renderToolActivity();
    renderCapList();
  }
}

function closeDrawer() {
  activeDrawerKind = null;
  drawerMask?.classList.remove('open');
  drawer?.classList.remove('open');
  if (drawer) drawer.inert = true;
  drawer?.setAttribute('aria-hidden', 'true');
  document.querySelectorAll('.node-card').forEach(c => c.classList.remove('active'));
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    if (document.querySelector?.('dialog[open]')) return;
    if (document.getElementById('authMask')?.classList.contains('open')) {
      pendingUnlockCallback = null;
      document.getElementById('authMask')?.classList.remove('open');
    } else if (document.getElementById('devVerifyMask')?.classList.contains('open')) {
      closeDevVerifyModal();
    } else if (document.getElementById('cfgMask')?.classList.contains('open')) {
      closeCfgModal();
    } else {
      closeDrawer();
    }
  }
});

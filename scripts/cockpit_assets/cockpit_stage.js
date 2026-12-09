const DATA = /*__COCKPIT_PAYLOAD__*/{};
let activeDrawerKind = null;
let CUR_LANG = (DATA.lang === 'en') ? 'en' : 'zh-CN';

function loadPalette() {
  const css = getComputedStyle(document.documentElement);
  const names = ['g0', 'g1', 'g2', 'ring', 'ring2', 'edge', 'node-hi', 'node-lo', 'dot', 'dust-hi', 'dust-lo'];
  return Object.fromEntries(names.map(name => [name, css.getPropertyValue(`--c-${name}`).trim()]));
}

let palette = loadPalette();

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

/* === 1. 原生 HTML5 Canvas 3D 粒子星核 (~760 粒子 + 斐波那契神经网 + 三倾角星尘环 + 四卡片近距外环粒子流水牵引) === */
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
  angle: 0, ux: 1, uy: 0, dist: 0, holding: false
};
const CARD_NEAR_PX = 125;
let hoverCardId = null;
let pointer = { x: -9999, y: -9999, nx: 0, ny: 0, active: false };

(function initParticles() {
  let seed = 1337;
  const rnd = () => { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; };

  // 110 颗内核高频聚能粒子
  for (let i = 0; i < 110; i++) {
    CORE_DOTS.push({
      theta: rnd() * Math.PI * 2,
      r: 0.14 + rnd() * 0.28,
      ix: (rnd() - 0.5) * 2.2,
      iz: (rnd() - 0.5) * 2.0,
      spd: (rnd() > 0.5 ? 1 : -1) * (0.014 + rnd() * 0.022),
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
    NET_NODES.push({ x: Math.cos(th) * r, y, z: Math.sin(th) * r, ox: 0, oy: 0 });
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
      STARDUST.push({
        theta: rnd() * Math.PI * 2,
        r: rg.rMin + rnd() * (rg.rMax - rg.rMin),
        tx: rg.tx + (rnd() - 0.5) * 0.14,
        tz: rg.tz + (rnd() - 0.5) * 0.14,
        spd: rg.dir * (0.0028 + rnd() * 0.0046),
        sz: 0.75 + rnd() * 1.45,
        phase: rnd() * Math.PI * 2,
        affinity: rnd(),
        flowU: rnd(),
        flowSpd: 0.0068 + rnd() * 0.0068,
        lane: (rnd() - 0.5) * 2,
        orbitDir: rg.dir >= 0 ? 1 : -1,
        wx: 0, wy: 0, hasPos: false, justWrapped: false,
        ox: 0, oy: 0
      });
    }
  }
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

function proj3D(x, y, z, ay, ax, cx, cy, scale) {
  const cyv = Math.cos(ay), syv = Math.sin(ay);
  const cxv = Math.cos(ax), sxv = Math.sin(ax);
  const x1 = x * cyv + z * syv;
  const z1 = -x * syv + z * cyv;
  const y2 = y * cxv - z1 * sxv;
  const z2 = y * sxv + z1 * cxv;
  const persp = 2.9 / (2.9 - z2 * 0.62);
  return [cx + x1 * scale * persp, cy + y2 * scale * persp, z2];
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

function updateRingStream(cx, cy, stageRect) {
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

  const wasDormant = ringStream.active < 0.025 && goalStrength > 0.02;
  if (wasDormant) {
    for (let i = 0; i < STARDUST.length; i++) {
      const sd = STARDUST[i];
      sd.flowU = (sd.phase / (Math.PI * 2)) * 0.28;
      sd.justWrapped = false;
    }
  }

  if (goalBox && goalStrength > 0.01) {
    const follow = ringStream.active < 0.025 ? 1 : 0.09;
    ringStream.tx += (goalBox.cx - ringStream.tx) * follow;
    ringStream.ty += (goalBox.cy - ringStream.ty) * follow;
    ringStream.hw += (goalBox.hw - ringStream.hw) * follow;
    ringStream.hh += (goalBox.hh - ringStream.hh) * follow;
  }

  ringStream.holding = goalStrength > 0.08;
  const rate = goalStrength > ringStream.active ? 0.058 : 0.042;
  ringStream.active += (goalStrength - ringStream.active) * rate;
  const dx = ringStream.tx - cx, dy = ringStream.ty - cy;
  ringStream.dist = Math.hypot(dx, dy);
  ringStream.angle = Math.atan2(dy, dx);
  ringStream.ux = Math.cos(ringStream.angle);
  ringStream.uy = Math.sin(ringStream.angle);
}

function roundedCardHaloPoint(theta, hw, hh, pad) {
  const c = Math.cos(theta), s = Math.sin(theta);
  const rx = hw + pad, ry = hh + pad;
  const norm = Math.pow(Math.pow(Math.abs(c), 2.6) + Math.pow(Math.abs(s), 2.6), 1 / 2.6) || 1;
  return [ringStream.tx + (c / norm) * rx, ringStream.ty + (s / norm) * ry];
}

function applyOuterRingStream(sd, px, py, cx, cy, scale) {
  const att = ringStream.active;
  if (att <= 0.006) {
    sd.ox *= 0.88;
    sd.oy *= 0.88;
    sd.wx = px + sd.ox;
    sd.wy = py + sd.oy;
    return [sd.wx, sd.wy, 0, 1];
  }

  // 1. Gravitational tidal pull & far-side thinning on the star-ring itself
  const vx = px - cx, vy = py - cy;
  const pRad = Math.hypot(vx, vy);
  const pAng = Math.atan2(vy, vx);
  const dAng = Math.atan2(Math.sin(pAng - ringStream.angle), Math.cos(pAng - ringStream.angle));
  const pulledAng = pAng - Math.sin(dAng) * 0.56 * att;
  const align = Math.cos(pulledAng - ringStream.angle);
  const stretch = 1 + (align > 0 ? 0.52 * align * align : 0.16 * align) * att;
  const shift = scale * 0.24 * att * Math.max(0, align);
  const ringX = cx + Math.cos(pulledAng) * pRad * stretch + ringStream.ux * shift;
  const ringY = cy + Math.sin(pulledAng) * pRad * stretch + ringStream.uy * shift;

  // 2. Siphon ~72% of ring particles into a continuous river flowing all the way to & around the card
  const capture = Math.max(0, Math.min(1, (att * 0.94 - sd.affinity * 0.86) / 0.22));
  if (capture <= 0.005) {
    sd.ox += ((ringX - px) - sd.ox) * 0.12;
    sd.oy += ((ringY - py) - sd.oy) * 0.12;
    sd.wx = px + sd.ox;
    sd.wy = py + sd.oy;
    const farDim = align < -0.2 ? 1 - Math.min(0.45, (-align - 0.2) * 0.55 * att) : 1;
    return [sd.wx, sd.wy, Math.max(0, align) * 0.25 * att, farDim];
  }

  sd.flowU += sd.flowSpd * (0.45 + 0.78 * att);
  if (sd.flowU >= 1) {
    if (ringStream.holding) {
      sd.flowU -= 1;
      sd.justWrapped = true;
    } else {
      sd.flowU = 0.999;
    }
  }

  const u = sd.flowU;
  const perpX = -ringStream.uy, perpY = ringStream.ux;
  const peelAng = ringStream.angle + sd.lane * 0.58 + sd.orbitDir * 0.16;
  const p0x = cx + Math.cos(peelAng) * scale * 1.24;
  const p0y = cy + Math.sin(peelAng) * scale * 1.16;
  const entryTheta = ringStream.angle + Math.PI - sd.orbitDir * 0.28 + sd.lane * 0.34;
  const [p3x, p3y] = roundedCardHaloPoint(entryTheta, ringStream.hw, ringStream.hh, sd.lane * 7);

  let streamX, streamY;
  if (u < 0.62) {
    const t = u / 0.62;
    const mt = 1 - t;
    const dist = Math.max(scale * 1.4, ringStream.dist);
    const meander = Math.sin(pulse * 1.3 - t * 5.0 + sd.phase) * 13 * Math.sin(Math.PI * t);
    const p1x = p0x + ringStream.ux * (dist * 0.34) + perpX * (sd.orbitDir * scale * 0.38 + sd.lane * 26);
    const p1y = p0y + ringStream.uy * (dist * 0.34) + perpY * (sd.orbitDir * scale * 0.38 + sd.lane * 26);
    const p2x = p3x - ringStream.ux * (dist * 0.24) + perpX * (sd.lane * 18 + meander);
    const p2y = p3y - ringStream.uy * (dist * 0.24) + perpY * (sd.lane * 18 + meander);
    const spread = (1 - 0.42 * Math.sin(Math.PI * t)) * sd.lane * 9;
    streamX = mt * mt * mt * p0x + 3 * mt * mt * t * p1x + 3 * mt * t * t * p2x + t * t * t * p3x + perpX * spread;
    streamY = mt * mt * mt * p0y + 3 * mt * mt * t * p1y + 3 * mt * t * t * p2y + t * t * t * p3y + perpY * spread;
  } else {
    const s = (u - 0.62) / 0.38;
    const swirlTheta = entryTheta + sd.orbitDir * s * Math.PI * 1.18;
    const wavePad = sd.lane * 7 + Math.sin(pulse * 1.5 + sd.phase + s * 4) * 3.5;
    [streamX, streamY] = roundedCardHaloPoint(swirlTheta, ringStream.hw, ringStream.hh, wavePad);
  }

  if (sd.justWrapped) {
    sd.justWrapped = false;
    sd.ox = (ringX + (p0x - ringX) * capture) - px;
    sd.oy = (ringY + (p0y - ringY) * capture) - py;
  }

  const goalOx = (ringX + (streamX - ringX) * capture) - px;
  const goalOy = (ringY + (streamY - ringY) * capture) - py;
  const follow = ringStream.holding ? 0.16 : 0.085;
  sd.ox += (goalOx - sd.ox) * follow;
  sd.oy += (goalOy - sd.oy) * follow;
  sd.wx = px + sd.ox;
  sd.wy = py + sd.oy;

  let fade = 1;
  if (ringStream.holding && capture > 0.25) {
    const endFade = Math.min(u / 0.065, (1 - u) / 0.11, 1);
    fade = 1 - capture * (1 - Math.max(0, endFade));
  }
  return [sd.wx, sd.wy, capture * (u < 0.62 ? 0.85 : 1), fade];
}

let angY = 0, pulse = 0, paraX = 0, paraY = 0, animReq = null, stageFrameDrawn = false;

function drawStage(animate) {
  if (sw > 0 && sh > 0) {
    stageFrameDrawn = true;
    if (animate) {
      paraX += (pointer.nx * 0.12 - paraX) * 0.045;
      paraY += (pointer.ny * 0.09 - paraY) * 0.045;
      angY += 0.0065;
      pulse += 0.042;
    }

    const cx = sw * 0.5 + (animate ? paraX * 22 : 0);
    const cy = sh * 0.48 + (animate ? paraY * 18 : 0);
    const scale = Math.min(sw, sh) * 0.215;
    const stageRect = stageEl.getBoundingClientRect();
    if (animate) updateRingStream(cx, cy, stageRect);
    const ax = 0.34 + Math.sin(pulse * 0.35) * 0.10 + paraY;
    const ay = angY + paraX;

    coreCtx.clearRect(0, 0, sw, sh);
    coreCtx.save();

    const breath = 1 + Math.sin(pulse * 1.1) * 0.045;
    const rg = coreCtx.createRadialGradient(cx, cy, 2, cx, cy, scale * 1.55 * breath);
    rg.addColorStop(0, particleColor('g0', 0.40));
    rg.addColorStop(0.23, particleColor('g1', 0.23));
    rg.addColorStop(0.58, particleColor('g2', 0.09));
    rg.addColorStop(1, particleColor('g2', 0));
    coreCtx.fillStyle = rg;
    coreCtx.beginPath(); coreCtx.arc(cx, cy, scale * 1.6, 0, Math.PI * 2); coreCtx.fill();

    coreCtx.save();
    coreCtx.translate(cx + ringStream.ux * 18 * ringStream.active, cy + ringStream.uy * 18 * ringStream.active);
    coreCtx.rotate(ringStream.angle);
    coreCtx.scale(1 + 0.24 * ringStream.active, 1 - 0.06 * ringStream.active);
    coreCtx.rotate(-ringStream.angle);
    coreCtx.strokeStyle = particleColor('ring', 0.20 * (1 - 0.35 * ringStream.active));
    coreCtx.lineWidth = 1.1;
    coreCtx.beginPath(); coreCtx.arc(0, 0, scale * 1.18, angY * 0.7, angY * 0.7 + 1.55); coreCtx.stroke();
    coreCtx.beginPath(); coreCtx.arc(0, 0, scale * 1.18, angY * 0.7 + 2.8, angY * 0.7 + 4.2); coreCtx.stroke();
    coreCtx.strokeStyle = particleColor('ring2', 0.22 * (1 - 0.30 * ringStream.active));
    coreCtx.beginPath(); coreCtx.arc(0, 0, scale * 1.06, -angY * 1.1, -angY * 1.1 + 1.9); coreCtx.stroke();
    coreCtx.restore();

    coreCtx.globalCompositeOperation = 'lighter';

    const projectedNet = NET_NODES.map(nd => proj3D(nd.x, nd.y, nd.z, ay, ax, cx, cy, scale * 0.88));

    coreCtx.lineWidth = 0.75;
    for (let i = 0; i < NET_EDGES.length; i++) {
      const [a, b] = NET_EDGES[i];
      const pa = projectedNet[a], pb = projectedNet[b];
      const mz = (pa[2] + pb[2]) * 0.5;
      const alpha = 0.04 + Math.max(0, (mz + 1) * 0.5) * 0.18;
      coreCtx.strokeStyle = particleColor('edge', alpha.toFixed(3));
      coreCtx.beginPath(); coreCtx.moveTo(pa[0], pa[1]); coreCtx.lineTo(pb[0], pb[1]); coreCtx.stroke();
    }

    for (let i = 0; i < projectedNet.length; i++) {
      const [px, py, pz] = projectedNet[i];
      const nz = Math.max(0, Math.min(1, (pz + 1) * 0.5));
      const rad = 0.9 + nz * 2.0;
      const alpha = 0.18 + nz * 0.65;
      coreCtx.fillStyle = particleColor(nz > 0.75 ? 'node-hi' : 'node-lo', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(px, py, rad, 0, Math.PI * 2); coreCtx.fill();
    }

    for (let i = 0; i < CORE_DOTS.length; i++) {
      const cp = CORE_DOTS[i];
      if (animate) cp.theta += cp.spd;
      const lx = Math.cos(cp.theta) * cp.r, lz = Math.sin(cp.theta) * cp.r;
      const cix = Math.cos(cp.ix), six = Math.sin(cp.ix);
      const yr = -lz * six, zr = lz * cix;
      const ciz = Math.cos(cp.iz), siz = Math.sin(cp.iz);
      const xr = lx * ciz - yr * siz, yr2 = lx * siz + yr * ciz;
      const [px, py, pz] = proj3D(xr, yr2, zr, ay * 0.7, ax, cx, cy, scale * 0.92);
      const alpha = Math.min(0.95, 0.45 + Math.max(0, pz + 0.4) * 0.45);
      coreCtx.fillStyle = particleColor('dot', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(px, py, cp.sz, 0, Math.PI * 2); coreCtx.fill();
    }

    for (let i = 0; i < STARDUST.length; i++) {
      const sd = STARDUST[i];
      if (animate) sd.theta += sd.spd;
      const lx = Math.cos(sd.theta) * sd.r, lz = Math.sin(sd.theta) * sd.r;
      const ctxv = Math.cos(sd.tx), stxv = Math.sin(sd.tx);
      const yr = -lz * stxv, zr = lz * ctxv;
      const ctzv = Math.cos(sd.tz), stzv = Math.sin(sd.tz);
      const xr = lx * ctzv - yr * stzv, yr2 = lx * stzv + yr * ctzv;
      const [px, py, pz] = proj3D(xr, yr2, zr, ay * 0.4, ax * 0.7, cx, cy, scale);
      const [rx, ry, flow, fade] = animate ? applyOuterRingStream(sd, px, py, cx, cy, scale) : [px, py, 0, 1];
      const nz = Math.max(0, Math.min(1, (pz + 1.6) / 3.2));
      const tw = 0.78 + 0.22 * Math.sin(pulse * 1.4 + sd.phase);
      const alpha = Math.min(0.98, (0.14 + nz * 0.68) * tw + flow * 0.24) * fade;
      if (alpha < 0.015) continue;
      const rad = (0.7 + nz * 1.25) * sd.sz * (1 + 0.18 * flow);
      coreCtx.fillStyle = particleColor(nz > 0.7 || flow > 0.45 ? 'dust-hi' : 'dust-lo', alpha.toFixed(2));
      coreCtx.beginPath(); coreCtx.arc(rx, ry, rad, 0, Math.PI * 2); coreCtx.fill();
    }
    coreCtx.restore();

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

      linkCtx.strokeStyle = particleColor('ring', hi ? 0.35 : 0.08);
      linkCtx.lineWidth = hi ? 1.6 : 1.0;
      linkCtx.setLineDash([4, 6]);
      linkCtx.beginPath(); linkCtx.moveTo(sx, sy); linkCtx.lineTo(ex, ey); linkCtx.stroke();
      linkCtx.setLineDash([]);

      const t = (pulse * (hi ? 0.55 : 0.28) + idx * 0.21) % 1;
      const px = sx + (ex - sx) * t, py = sy + (ey - sy) * t;
      linkCtx.fillStyle = particleColor('ring2', hi ? 0.85 : 0.30);
      linkCtx.beginPath(); linkCtx.arc(px, py, hi ? 2.8 : 2.0, 0, Math.PI * 2); linkCtx.fill();
    });
  }
}

function renderFrame() {
  animReq = null;
  if (document.hidden || !DATA.overview?.any_provider_connected) return;
  drawStage(true);
  animReq = requestAnimationFrame(renderFrame);
}

function syncStageAnimation(redraw = false) {
  if (redraw) stageFrameDrawn = false;
  if (!document.hidden && DATA.overview?.any_provider_connected && sw > 0 && sh > 0) {
    if (animReq === null) animReq = requestAnimationFrame(renderFrame);
    return;
  }
  if (animReq !== null) {
    cancelAnimationFrame(animReq);
    animReq = null;
    stageFrameDrawn = false;
  }
  if (!document.hidden && !stageFrameDrawn) drawStage(false);
}

window.syncStageAnimation = syncStageAnimation;
document.addEventListener('visibilitychange', () => syncStageAnimation());
window.addEventListener('resize', resizeStage);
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

function refreshStageOverview() {
  const model = DATA.overview?.model_short;
  const label = model || overviewText('no_model');
  const { oaiUsed = 0, oaiCap = 0, oaiTripped } = DATA.apiBudget || {};
  const spent = `$${oaiUsed.toFixed(2)}/$${oaiCap.toFixed(0)}`;
  const pending = pendingTaskCount();
  const worker = DATA.worker || {};
  const workerKey = worker.queued ? 'worker_queue' : worker.online ? 'worker_idle' : 'worker_offline';

  setOverviewText('brainPillVal', `${label} · ${spent}`);
  document.getElementById('brainPillVal')?.classList.toggle('warn', Boolean(oaiTripped));
  setOverviewText('kpiTodosVal', pending);
  setOverviewText('brandTimeVal', String(DATA.scannedAt || '').slice(11, 16));
  setOverviewText('coreCaption', model ? overviewText('model_online', { model }) : label);
  setOverviewText('nodeBrainMetric', label);
  setOverviewText('nodeBrainSub', overviewText('remaining_quota', { amount: `$${Math.max(0, oaiCap - oaiUsed).toFixed(2)}` }));
  setOverviewText('nodeAgendaMetric', overviewText('pending', { count: pending }));
  setOverviewText('nodeAgendaSub', DATA.nextReminder ? overviewText('next_reminder', { time: DATA.nextReminder }) : overviewText('no_reminder'));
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
  box.innerHTML = `<div class="d-desc" id="memoryTreeSummary">${esc(summary)}</div>${details}`;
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
  ];
  container.innerHTML = [
    '<div class="d-card d-row"><span class="d-name">' + esc(overviewText('routing')) + '</span>' +
      '<button type="button" class="chip-btn" onclick="openConfigCenter(DATA.overview?.any_provider_connected ? \'routing\' : \'providers\')">' +
      esc(overviewText('settings')) + '</button></div>',
    '<input class="sim-input" id="simBox" value="' + esc(simValue) + '" placeholder="' + esc(overviewText('route_prompt')) +
      '" oninput="evalRoute(this.value)"/>',
    '<div class="tier-mini" id="simTierGrid"></div>',
    '<div class="d-card"><div class="mono" id="simTierNote"></div></div>',
    '<div id="agyQuotaBox"></div>',
    '<div class="sec-title">' + esc(overviewText('spend')) + '</div>'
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
  return drawerHeading('milestones') + agendaList(DATA.today?.deadlines || [], true) +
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
  drawer.setAttribute('aria-hidden', 'false');

  if (inDrawer('router')) {
    renderRouterDrawerBody();
    if (isLive()) void hydrateLiveOverview(true);
  }
  if (inDrawer('memory')) renderMemoryTreeExtra(DATA.memoryTree);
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
  drawer?.setAttribute('aria-hidden', 'true');
  document.querySelectorAll('.node-card').forEach(c => c.classList.remove('active'));
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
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

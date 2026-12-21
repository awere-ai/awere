// The AWERE mark in motion. Hold to charge the square, let go to shoot it.
// Units are the 72-unit grid of the mark. The shots are solved trajectories
// that end at rest, with the times and places where the square hits a wall.
const left = new Path2D('M0 0H26V8H8V64H26V72H0Z');
const right = new Path2D('M72 0H46V8H64V64H46V72H72Z');
const rest = [41.741, 36, 15, 1];
const full = 450; // Milliseconds to a full charge.
const push = {left: [-1, 0], right: [1, 0], top: [0, -1], bottom: [0, 1]};
const still = matchMedia('(prefers-reduced-motion: reduce)');
let library;

function load() {
  return library ??= fetch(new URL('brand/motion-library.json', import.meta.url))
    .then(response => response.json()).catch(() => []);
}

// `colours` gives the ink, the agent and the glow as CSS colours.
export function mark(canvas, colours, pad = 0) {
  const ctx = canvas.getContext('2d');
  let pressed = null;
  let frame, turn = 0;

  // At rest the drawing in the page shows through, so nothing moves on load.
  function draw(pose, hits = []) {
    canvas.toggleAttribute('data-moving', Boolean(pose));
    const [x, y, angle, scale] = pose ?? rest;
    const unit = canvas.width / (72 + 2 * pad);
    const [ink, agent, glow] = colours();
    ctx.setTransform(unit, 0, 0, unit, pad * unit, pad * unit);
    ctx.clearRect(-pad, -pad, 72 + 2 * pad, 72 + 2 * pad);
    for (const wall of [left, right]) {
      const near = hits.filter(hit => hit.side === wall);
      ctx.save();
      for (const {shift} of near) ctx.translate(...shift);
      ctx.fillStyle = ink;
      ctx.fill(wall);
      for (const {cx, cy, p, light} of near) {
        const shade = ctx.createRadialGradient(cx, cy, 0, cx, cy, 12 + 10 * p);
        shade.addColorStop(0, glow);
        shade.addColorStop(1, 'transparent');
        ctx.globalAlpha = light;
        ctx.fillStyle = shade;
        ctx.fill(wall);
      }
      ctx.restore();
    }
    ctx.translate(x, y);
    ctx.rotate(angle * Math.PI / 180);
    ctx.scale(scale, scale);
    ctx.fillStyle = agent;
    ctx.fillRect(-14.5, -14.5, 29, 29);
  }

  function reset() {
    ++turn;
    pressed = null;
    cancelAnimationFrame(frame);
    draw();
  }

  function charge() {
    if (pressed !== null || still.matches) return;
    reset();
    load();
    const start = pressed = performance.now();
    frame = requestAnimationFrame(function charging(now) {
      const u = Math.max(0, Math.min(1, (now - start) / full));
      draw([rest[0], rest[1], rest[2] + u * Math.sin(now / 24) * 3, 1 - .2 * u]);
      frame = requestAnimationFrame(charging);
    });
  }

  // A short press only lets the square relax.
  function release() {
    if (pressed === null) return;
    const charged = performance.now() - pressed >= full;
    reset();
    if (charged) shoot();
  }

  async function shoot() {
    const current = turn;
    const tracks = await load();
    if (!tracks.length || still.matches || turn !== current) return;
    const {keys, events, T} = tracks[Math.floor(Math.random() * tracks.length)];
    const start = performance.now();
    let key = 0;
    frame = requestAnimationFrame(function play(now) {
      const time = Math.max(0, (now - start) / 1000);
      if (time >= T + .8) { draw(); return; }
      while (key + 1 < keys.length - 1 && keys[key + 1][0] <= time) key++;
      const [a, b] = [keys[key], keys[key + 1]];
      const blend = Math.max(0, Math.min(1, (time - a[0]) / (b[0] - a[0])));
      // A hit moves the wall for a moment and lights it up.
      const hits = events.filter(({t}) => time >= t).map(({t, wall, cx, cy, p}) => {
        const gone = time - t;
        const kick = 1.8 * p * Math.max(0, gone < .05 ? gone / .05 : 1 - (gone - .05) / .17);
        const light = (.4 + .6 * p) * Math.max(0, gone < .07 ? gone / .07 : 1 - (gone - .07) / (.5 + .5 * p));
        return {cx, cy, p, light, shift: push[wall].map(n => n * kick), side: cx < 36 ? left : right};
      });
      draw(a.slice(1).map((value, i) => value + blend * (b[i + 1] - value)), hits);
      frame = requestAnimationFrame(play);
    });
  }

  still.addEventListener('change', reset);
  draw();
  return {charge, release, reset, draw: () => { if (pressed === null) draw(); }};
}

// Pointer and keyboard do the same.
export function hold(button, {charge, release, reset}) {
  const key = event => event.key === ' ' || event.key === 'Enter';
  button.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    button.setPointerCapture(event.pointerId);
    charge();
  });
  button.addEventListener('pointerup', release);
  button.addEventListener('pointercancel', reset);
  button.addEventListener('blur', reset);
  button.addEventListener('contextmenu', event => event.preventDefault());
  button.addEventListener('keydown', event => {
    if (!key(event)) return;
    event.preventDefault();
    if (!event.repeat) charge();
  });
  button.addEventListener('keyup', event => {
    if (!key(event)) return;
    event.preventDefault();
    release();
  });
}

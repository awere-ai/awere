// The DOM always holds the destination frame. Motion is a temporary overlay,
// so another click can finish a step without waiting for any callbacks.
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
const resources = new Map();

function animate(node, frames, duration = 600, delay = 0) {
  const animation = node.animate(frames, {
    duration, delay, easing: 'ease-in-out', fill: 'backwards',
  });
  if (node.hasAttribute('data-ghost')) {
    animation.finished.then(() => node.remove(), () => node.remove());
  }
}

function settle(pictures) {
  pictures.getAnimations({subtree: true}).forEach(animation => animation.cancel());
  pictures.querySelectorAll('[data-ghost]').forEach(node => node.remove());
}

function ghost(node, key) {
  const copy = node.cloneNode(true);
  copy.removeAttribute('data-object');
  copy.dataset.ghost = key;
  copy.setAttribute('aria-hidden', 'true');
  return copy;
}

const translate = (x, y) => `translate(${x}px, ${y}px)`;
const pose = ([, x, y, angle]) => `${translate(x, y)} rotate(${angle}deg)`;
const fadeIn = [{opacity: 0}, {opacity: 1}];
const fadeOut = [{opacity: 1}, {opacity: 0}];

function pop(node, to, delay) {
  animate(node, [
    {transform: pose(to) + ' scale(.35)', opacity: 0},
    {transform: pose(to) + ' scale(1.13)', opacity: 1},
    {transform: pose(to) + ' scale(1)'},
  ], 240, delay);
}

function warehouse(node, key, from, to, before, frame) {
  if (key.startsWith('trail-') && !from) {
    animate(node, [{transform: pose(to) + ' scaleX(0)'}, {transform: pose(to) + ' scaleX(1)'}], 420, 180);
  } else if (key.startsWith('done-') && !from) {
    pop(node, to, 360);
  } else if (key.startsWith('package-') && !from) {
    pop(node, to, 100);
  } else if (key.startsWith('pause-') && !from) {
    pop(node, to, 100);
  } else if (key.startsWith('package-') && before.carried.includes(key) !== frame.carried.includes(key)) {
    const lifting = frame.carried.includes(key);
    const x = (from[1] + to[1]) / 2;
    const y = (from[2] + to[2]) / 2 - 16;
    animate(node, [
      {transform: pose(from) + (lifting ? ' scale(.78)' : ' scale(1.28)')},
      {transform: translate(x, y) + ' scale(1.38)'},
      {transform: pose(to) + ' scale(1)'},
    ], lifting ? 540 : 360);
  } else if (from && (from[1] !== to[1] || from[2] !== to[2])) {
    // The vehicle turns in place. Its badge and load roll with it.
    const delta = (to[3] - from[3] + 540) % 360 - 180;
    const facing = from[3] + delta;
    animate(node, [
      {transform: pose(from)},
      {transform: pose([null, from[1], from[2], facing]), offset: .3},
      {transform: pose([null, to[1], to[2], facing])},
    ]);
  }
}

function chess(node, key, from, to, old) {
  if (key === 'mate') {
    animate(node, [{opacity: 0}, {opacity: 1}, {opacity: .65}, {opacity: 1}], 270, 330);
  } else if (key === 'start' || key === 'end' || key === 'focus') {
    animate(node, fadeIn, 240, key === 'start' ? 0 : 360);
  } else if (from && key.startsWith('at-')) {
    // A promoted pawn travels as a pawn and changes at the destination.
    const promotion = from[0] !== to[0];
    const piece = promotion ? ghost(old, key) : node;
    if (promotion) {
      node.after(piece);
      animate(node, fadeIn, 120, 480);
    }
    animate(piece, [
      {transform: pose(from)},
      {transform: translate(from[1] - 2, from[2] - 8) + ' scale(1.09)', offset: .2},
      {transform: translate(to[1] - 2, to[2] - 8) + ' scale(1.09)', offset: .8, opacity: 1},
      {transform: pose(to), opacity: promotion ? 0 : 1},
    ]);
  }
}

function meeting(node, key, from, to, scrollBy) {
  if (key.startsWith('message-')) {
    const start = from || [null, to[1], to[2] + scrollBy, 0];
    animate(node, [
      {transform: pose(start), opacity: from ? 1 : 0},
      {transform: pose(to), opacity: 1},
    ], 410);
  } else if (to[0] === 'memory' || key === 'proposed' || key === 'focus') {
    pop(node, to, 270);
  }
}

function paint(svg, prefix, frame, before, direction) {
  svg.setAttribute('aria-label', frame.alt);
  const group = svg.querySelector('[data-motion]');
  const chat = svg.querySelector('[data-chat]');
  // Incoming and outgoing bubbles travel one row with the retained messages.
  const scrollBy = direction * 56;
  const old = new Map([...svg.querySelectorAll('[data-object]')].map(node => [node.dataset.object, node]));
  chat?.replaceChildren();
  group.replaceChildren();
  for (const [key, to] of Object.entries(frame.objects)) {
    const [asset, x, y, angle] = to;
    const node = document.createElementNS(svg.namespaceURI, 'use');
    node.dataset.object = key;
    node.setAttribute('href', '#' + prefix + asset);
    node.setAttribute('transform', `translate(${x} ${y}) rotate(${angle})`);
    (key.startsWith('message-') ? chat : group).append(node);
    if (!before) continue;
    const from = before.objects[key];
    if (from && from.every((v, i) => v === to[i])) continue;
    if (prefix === 'warehouse-') warehouse(node, key, from, to, before, frame);
    if (prefix === 'chess-') chess(node, key, from, to, old.get(key));
    if (chat) meeting(node, key, from, to, scrollBy);
  }
  if (!before) return;
  for (const [key, node] of old) {
    if (key in frame.objects && !['start', 'end'].includes(key)) continue;
    const previous = ghost(node, key);
    if (key.startsWith('at-')) {
      // Draw the captured piece below the incoming piece, above the board.
      group.querySelector('[data-object^="at-"]').before(previous);
      animate(previous, fadeOut, 210, 330);
    } else if (key.startsWith('message-')) {
      chat.append(previous);
      const [, x, y] = before.objects[key];
      animate(previous, [{transform: translate(x, y)}, {transform: translate(x, y-scrollBy), opacity: 0}], 410);
    } else if (before.objects[key][0] === 'memory') {
      group.append(previous);
      animate(previous, fadeOut, 500);
    } else if (key === 'start' || key === 'end') {
      group.prepend(previous);
      animate(previous, fadeOut, 200);
    }
  }
}

// Snapshot only the painted view. Both copies reference the original SVG
// definitions by ID, including during a cross-fade.
function fadeView(view, duration) {
  const copy = ghost(view, 'view');
  copy.querySelector('defs')?.remove();
  Object.assign(copy.style, {
    position: 'absolute', top: view.offsetTop + 'px', left: view.offsetLeft + 'px', height: view.offsetHeight + 'px',
    width: view.offsetWidth + 'px', pointerEvents: 'none',
  });
  view.parentElement.append(copy);
  animate(copy, fadeOut, duration);
}

// Draw both runs by completed steps, with equal steps under each other.
// The branch leaves the last step before the checkpoint.
function lines(show, width) {
  const {tracks, cut, difference, checkpoint, edit} = show;
  const ends = tracks.map(rows => rows.length - 1);
  const left = 10;
  const gap = (width - left - 12) / Math.max(...ends);
  const x = i => left + gap * i;
  const y = [27, 80];
  const size = width < 480 ? 12 : 13;
  const fork = x(cut);
  const bend = Math.min(10, gap);
  const parts = [];
  function label(px, py, value, attributes = '') {
    // All copy comes from the build. Keep recorded text out of the SVG markup.
    const safe = String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;');
    parts.push(`<text x="${px}" y="${py}" ${attributes}>${safe}</text>`);
  }
  // Each step brings its own piece of the line.
  function run(r, from, name, at) {
    parts.push(`<g data-line="${r}">`);
    for (let i = from; i <= ends[r]; ++i) {
      const path = r && i === from
        ? `M${fork} ${y[0]+6}V${y[1]-bend}Q${fork} ${y[1]} ${fork+bend} ${y[1]}H${x(i)}`
        : `M${x(i-1)} ${y[r]}H${x(i)}`;
      if (i) parts.push(`<path data-index="${i}" d="${path}" stroke="currentColor" stroke-opacity=".65" stroke-width="2" stroke-linecap="round" stroke-dasharray="1 5" fill="none"/>`);
      const changed = r && i === difference;
      const side = changed || i === ends[r] || i === cut ? 8 : 5;
      parts.push(`<rect data-index="${i}" x="${x(i)-side/2}" y="${y[r]-side/2}" width="${side}" height="${side}"${changed ? ' fill="var(--accent)"' : ''}/>`);
    }
    label(...at, name, 'fill="var(--accent)"');
    label(Math.min(width - 2, x(ends[r]) + 70), r ? y[1] + 20 : y[0] - 16, tracks[r][ends[r]].score, `data-index="${ends[r]}" data-outcome="" text-anchor="end"`);
    if (!r) {
      parts.push(`<g data-index="${cut}"><path d="M${fork-4} ${y[0]-9}h-3v18h3M${fork+4} ${y[0]-9}h3v18h-3" fill="none" stroke="currentColor" stroke-width="2"/>`);
      label(fork + 13, y[0] + 22, 'checkpoint ' + checkpoint);
      parts.push('</g>');
    }
    parts.push('</g>');
  }
  run(0, 0, 'Original', [left - 4, y[0] - 16]);
  run(1, cut + 1, 'Changed: ' + edit, [fork + 13, y[1] - 11]);
  for (const r of [0, 1]) parts.push(`<rect data-marker="${r}" x="-6" y="-6" width="12" height="12"/>`);
  return {
    svg: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} 104" fill="currentColor" font-size="${size}">${parts.join('')}</svg>`,
    spot: (r, i) => [x(i), y[r && i === cut ? 0 : r]],
    turn: [[fork, y[1] - bend], [fork + bend * .3, y[1] - bend * .3], [fork + bend, y[1]]],
    nearest: px => Math.round((px - left) / gap),
    x,
  };
}

async function mount(root) {
  const {example, prefix} = root.dataset;
  if (!resources.has(example)) {
    const url = new URL(`../assets/explorer/${example}.frames.json`, import.meta.url);
    resources.set(example, fetch(url).then(response => response.json()));
  }
  const show = await resources.get(example);
  const {tracks, times, cut, difference, cause, checkpoint, checkpoint_time: checkpointTime, edit, retry, pace} = show;
  const get = selector => root.querySelector(selector);
  const pictures = get('.study-pictures');
  const first = get('.study-view');
  const second = first.cloneNode(true);
  second.querySelector('defs').remove();
  second.hidden = true;
  pictures.append(second);
  const views = [first, second];
  const play = get('[data-play]');
  const step = get('[data-step]');
  const rail = get('.study-rail');
  const drawing = get('.study-lines');
  const sliders = [...root.querySelectorAll('[role=slider]')];
  const status = get('[data-status]');
  const names = ['Original', 'Changed: ' + edit];
  const starts = [0, cut];
  const ends = tracks.map(rows => rows.length - 1);
  const at = [...starts];
  const seen = [...starts];
  let now = 0; // The run touched last.
  let forked = false;
  let playing = false;
  let timer, layout;
  const finished = () => forked && at.every((i, run) => i === ends[run]);
  const score = run => tracks[run][ends[run]].score;

  function describe() {
    const i = at[now];
    const frame = tracks[now][i];
    if (finished()) return `Original: ${score(0)}. Changed: ${score(1)}.`;
    if (i === ends[now]) return `The ${now ? 'changed' : 'original'} run ends: ${score(now)}.`;
    if (now) return i === cut ? `Go back to ${checkpoint} at ${checkpointTime} s and ${retry}.` : i === difference ? cause : frame.status;
    if (i === cut) return `${frame.status} Checkpoint ${checkpoint} is saved at ${checkpointTime} s.`;
    return i || forked ? frame.status : 'Watch the run once. Then go back, change one thing and watch again.';
  }

  // Everything but the pictures and the moving marker.
  function update() {
    const note = describe();
    status.textContent = note;
    get('[data-counter]').textContent = `${times[at[now]]} s · ${at[now]+1}/${ends[now]+1}`;
    step.setAttribute('aria-disabled', String(forked && at[now] === ends[now]));
    for (const run of [0, 1]) {
      const i = at[run];
      const [view, slider] = [views[run], sliders[run]];
      view.querySelector('.study-track').textContent = `${names[run]} · ${times[i]} s`;
      slider.hidden = run && !forked;
      slider.setAttribute('aria-valuenow', i + 1);
      slider.setAttribute('aria-valuetext', `Step ${i+1} of ${ends[run]+1}, ${times[i]} seconds. ${run === now ? note : tracks[run][i].status}`);
      const part = get(`[data-part="${run}"]`);
      part.querySelector('[data-result]').toggleAttribute('data-ahead', seen[run] < ends[run]);
      part.toggleAttribute('data-ahead', run && !forked);
      for (const node of [view, part]) node.toggleAttribute('data-quiet', run !== now);
      if (!layout) continue;
      const line = rail.querySelector(`[data-line="${run}"]`);
      const marker = rail.querySelector(`[data-marker="${run}"]`);
      for (const node of [line, marker]) node.toggleAttribute('data-ahead', run && !forked);
      for (const node of line.querySelectorAll('[data-index]')) node.toggleAttribute('data-ahead', +node.dataset.index > seen[run]);
      marker.toggleAttribute('data-quiet', run !== now);
      // The pointer reaches as far as the run has come.
      slider.style.left = layout.x(starts[run]) - 10 + 'px';
      slider.style.width = layout.x(seen[run]) - layout.x(starts[run]) + 20 + 'px';
      const [x, y] = layout.spot(run, i);
      marker.setAttribute('transform', `translate(${x} ${y}) rotate(15)`);
    }
  }

  // Keep one speed along the path, including round the corner.
  function travel(run, points, duration) {
    if (reduced.matches) return;
    const lengths = points.map(([u, v], i) => i && Math.hypot(u - points[i-1][0], v - points[i-1][1]));
    const total = lengths.reduce((sum, n) => sum + n) || 1;
    let gone = 0;
    animate(rail.querySelector(`[data-marker="${run}"]`), points.map(([u, v], i) => ({
      transform: translate(u, v) + ' rotate(15deg)', offset: Math.min(1, (gone += lengths[i]) / total),
    })), duration);
  }

  function picture(run, from) {
    const view = views[run];
    const frame = tracks[run][at[run]];
    const near = Math.abs(at[run] - from) === 1 && !reduced.matches;
    const duration = reduced.matches ? 150 : 360;
    if (!near && from !== undefined) fadeView(view, duration);
    paint(view.querySelector('svg'), prefix, frame, near ? tracks[run][from] : null, Math.sign(at[run] - from));
    view.querySelector('[data-score]').textContent = frame.score;
    if (!near && from !== undefined) animate(view, fadeIn, duration);
  }

  function move(run, next) {
    const from = at[run];
    now = run;
    at[run] = Math.max(starts[run], Math.min(next, ends[run]));
    const fresh = at[run] > seen[run];
    seen[run] = Math.max(seen[run], at[run]);
    if (at[run] !== from) {
      settle(pictures);
      settle(rail);
      picture(run, from);
    }
    update();
    if (Math.abs(at[run] - from) !== 1) return;
    const path = [layout.spot(run, from), layout.spot(run, at[run])];
    if (run && Math.min(from, at[run]) === cut) path.splice(1, 0, ...(from === cut ? layout.turn : layout.turn.toReversed()));
    travel(run, path, 430);
    if (!fresh || reduced.matches) return;
    // The line grows with the marker. Nodes and names appear when it arrives.
    for (const node of rail.querySelectorAll(`[data-line="${run}"] [data-index="${at[run]}"]`)) {
      const grows = node.matches('path') && path.length === 2;
      if (grows) animate(node, [{transform: 'scaleX(0)'}, {transform: 'scaleX(1)'}], 430);
      else animate(node, fadeIn, 120, 350);
    }
  }

  // Go back to the checkpoint. The original keeps its picture and its marker.
  function fork() {
    settle(pictures);
    settle(rail);
    const still = reduced.matches;
    const scene = first.querySelector('svg');
    const startBox = scene.getBoundingClientRect();
    if (still) fadeView(first, 150);
    forked = true;
    now = 1;
    second.hidden = false;
    picture(1);
    update();
    if (document.activeElement === sliders[0]) sliders[1].focus({preventScroll: true});
    animate(second, fadeIn, still ? 150 : 360, still ? 0 : 500);
    animate(get('[data-part="1"]'), fadeIn, still ? 150 : 360, still ? 0 : 500);
    if (still) {
      animate(first, fadeIn, 150);
      return;
    }
    const endBox = scene.getBoundingClientRect();
    const dx = (startBox.left + startBox.right - endBox.left - endBox.right) / 2;
    const dy = (startBox.top + startBox.bottom - endBox.top - endBox.bottom) / 2;
    const bounds = scene.viewBox.baseVal;
    const fit = box => Math.min(box.width / bounds.width, box.height / bounds.height);
    animate(scene, [
      {transform: `${translate(dx, dy)} scale(${fit(startBox) / fit(endBox)})`},
      {transform: 'translate(0, 0) scale(1)'},
    ]);
    // The captions would cross the moving picture.
    first.querySelectorAll('.study-track, [data-score]').forEach(node => animate(node, fadeIn, 240, 420));
    travel(1, [layout.spot(0, ends[0]), layout.spot(1, cut)], 800);
    animate(rail.querySelector('[data-line="1"]'), fadeIn, 360, 800);
  }

  // Both runs stay on screen when the story starts again.
  function reset() {
    move(1, starts[1]);
    move(0, starts[0]);
  }

  function advance() {
    if (at[now] < ends[now]) move(now, at[now] + 1);
    else if (!forked) fork();
  }

  function schedule() {
    clearTimeout(timer);
    status.setAttribute('aria-live', playing ? 'off' : 'polite');
    play.textContent = playing ? 'Pause' : 'Play';
    if (!playing) return;
    const i = at[now];
    const rest = i === cut || i === ends[now] || (now && i === difference);
    timer = setTimeout(() => {
      if (forked && at[now] === ends[now]) move(1 - now, at[1 - now]);
      else advance();
      playing = !finished();
      schedule();
    }, rest ? 2000 : pace);
  }
  function stop() {
    playing = false;
    schedule();
  }
  play.onclick = () => {
    if (finished()) reset();
    playing = !playing;
    schedule();
  };
  step.onclick = () => { stop(); advance(); };

  for (const [run, slider] of sliders.entries()) {
    slider.setAttribute('aria-label', run ? names[1] : 'Original run');
    slider.setAttribute('aria-valuemin', starts[run] + 1);
    slider.setAttribute('aria-valuemax', ends[run] + 1);
    slider.onkeydown = event => {
      const target = {Home: starts[run], End: ends[run], ArrowLeft: at[run]-1, ArrowDown: at[run]-1,
        ArrowRight: at[run]+1, ArrowUp: at[run]+1}[event.key];
      if (target === undefined) return;
      event.preventDefault();
      stop();
      if (target > ends[run] && !forked) fork();
      else move(run, target);
    };
    const seek = event => move(run, Math.min(seen[run], layout.nearest(event.clientX - rail.getBoundingClientRect().left)));
    slider.onpointerdown = event => {
      if (event.button !== 0 || !event.isPrimary) return;
      stop();
      slider.focus({preventScroll: true});
      slider.setPointerCapture(event.pointerId);
      seek(event);
    };
    slider.onpointermove = event => {
      if (slider.hasPointerCapture(event.pointerId)) seek(event);
    };
  }

  function draw() {
    if (!rail.clientWidth) return;
    layout = lines(show, rail.clientWidth);
    drawing.innerHTML = layout.svg;
    update();
  }
  rail.hidden = false;
  get('.study-controls').hidden = false;
  picture(0);
  update();
  draw();
  new ResizeObserver(draw).observe(rail);
  new IntersectionObserver(([entry]) => { if (!entry.isIntersecting) stop(); }).observe(root);
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
  reduced.addEventListener('change', () => { settle(pictures); settle(rail); });
}

for (const root of document.querySelectorAll('.study-player')) {
  mount(root).catch(error => {
    root.setAttribute('data-still', '');
    console.warn('Showing the recorded still.', error);
  });
}

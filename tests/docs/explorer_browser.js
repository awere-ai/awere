async root => {
  const name = root.dataset.example;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const script = document.querySelector('script[src$="/explorer.js"]');
  const url = new URL('../assets/explorer/' + name + '.frames.json', script.src);
  const {tracks, times, cut, difference} = await fetch(url).then(r => r.json());
  const ends = tracks.map(rows => rows.length - 1);
  const pictures = root.querySelector('.study-pictures');
  const step = root.querySelector('[data-step]');
  const play = root.querySelector('[data-play]');
  const sliders = [...root.querySelectorAll('[role=slider]')];
  const animations = () => pictures.getAnimations({subtree: true});
  function expect(ok, what) {
    if (!ok) throw new Error([name, ...sliders.map(slider => slider.ariaValueNow), what].join(' '));
  }
  const key = (run, value) => sliders[run].dispatchEvent(new KeyboardEvent('keydown', {key: value}));
  function seek(run, index) {
    key(run, 'Home');
    for (let i = run ? cut : 0; i < index; ++i) key(run, 'ArrowRight');
  }
  step.scrollIntoView({block: 'center', behavior: 'instant'});
  await new Promise(requestAnimationFrame);
  const at = () => [play, step].flatMap(el => {
    const {x, y} = el.getBoundingClientRect();
    return [x, y];
  });
  const start = at();
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  if (innerWidth > 1000) expect(root.offsetHeight / rem <= 26, 'player too tall');
  function stable() {
    expect(at().every((n, i) => Math.abs(n-start[i]) < 1), 'controls moved');
    expect(root.scrollWidth <= root.clientWidth + 1, 'overflow');
  }
  function moving(...objects) {
    const current = animations();
    expect(current.length, 'no transition');
    if (reduced) {
      expect(current.every(a => a.effect.getTiming().duration === 150 &&
        a.effect.getKeyframes().every(k => !k.transform)), 'expected only short fades');
    } else {
      for (const key of objects) {
        expect(current.some(a => {
          const el = a.effect.target;
          return (el.dataset.object || el.dataset.ghost) === key;
        }), 'no animation for ' + key);
      }
    }
  }
  const shown = () => [...pictures.querySelectorAll('.study-view:not([hidden])')];
  // The expected step of each run on show, the one touched last marked by `now`.
  async function check(at, now = at.length - 1) {
    await Promise.all(animations().map(a => a.finished));
    expect(!pictures.querySelector('[data-ghost]'), 'stale transition object');
    const views = shown();
    expect(views.length === at.length, 'wrong number of pictures');
    expect(root.querySelector('[data-counter]').textContent === `${times[at[now]]} s · ${at[now]+1}/${ends[now]+1}`, 'wrong counter');
    for (const [i, view] of views.entries()) {
      const row = tracks[i][at[i]];
      expect(+sliders[i].ariaValueNow === at[i] + 1, 'wrong step');
      expect(sliders[i].ariaValueText.includes(`${times[at[i]]} seconds.`), 'wrong spoken value');
      expect(view.hasAttribute('data-quiet') === (i !== now), 'wrong run marked');
      expect(root.querySelector(`[data-part="${i}"]`).hasAttribute('data-quiet') === (i !== now), 'wrong command lit');
      expect(view.querySelector('svg').getAttribute('aria-label') === row.alt, 'wrong description');
      expect(view.querySelector('[data-score]').textContent === row.score, 'wrong score');
      const elements = [...view.querySelectorAll('[data-object]')];
      expect(elements.length === Object.keys(row.objects).length, 'wrong object count');
      for (const [j, [id, [asset, x, y, angle]]] of Object.entries(row.objects).entries()) {
        const node = elements[j];
        expect(node.dataset.object === id &&
          node.getAttribute('href') === '#' + root.dataset.prefix + asset &&
          node.getAttribute('transform') === 'translate(' + x + ' ' + y + ') rotate(' + angle + ')',
          'wrong object or position for ' + id);
      }
    }
  }

  const visible = el => getComputedStyle(el).visibility === 'visible';
  const line = run => root.querySelector(`[data-line="${run}"]`);
  const outcomes = () => [...root.querySelectorAll('[data-outcome]')].map(visible);
  const results = () => [...root.querySelectorAll('[data-result]')].map(visible);
  const same = (found, ...wanted) => found.join() === wanted.join();
  const centre = el => {
    const {left, right, top, bottom} = el.getBoundingClientRect();
    return [(left + right) / 2, (top + bottom) / 2];
  };
  const node = (run, i) => centre(line(run).querySelector(`rect[data-index="${i}"]`));
  const near = (a, b) => Math.abs(a - b) < 1;
  const status = () => root.querySelector('[data-status]').textContent;

  // Nothing is drawn beyond the step reached.
  const drawn = run => [...line(run).querySelectorAll('rect[data-index], path[data-index]')]
    .filter(visible).map(el => +el.dataset.index);
  expect(Math.max(...drawn(0)) === 0, 'the line runs ahead');
  seek(0, cut);
  await check([cut]);
  expect(Math.max(...drawn(0)) === cut, 'the line does not follow the run');
  expect(status().includes('is saved'), 'checkpoint is not announced');
  seek(0, ends[0] - 1);
  expect(!visible(line(1)) && sliders[1].hidden, 'branch before its time');
  expect(same(outcomes(), false, false) && same(results(), false, false), 'the end is given away');
  step.click();
  await check([ends[0]]);
  expect(same(outcomes(), true, false) && same(results(), true, false), 'outcome of the original');
  const changed = root.querySelector('[data-part="1"]');
  expect(!visible(changed), 'the change is shown before its time');
  step.click();
  moving();
  expect(visible(changed), 'the change is missing');
  await check([ends[0], cut]);
  stable();
  expect(visible(line(1)) && same(outcomes(), true, false), 'branch appears without its outcome');
  expect(!drawn(1).length, 'the branch runs ahead');
  await Promise.all(root.querySelector('.study-rail').getAnimations({subtree: true}).map(a => a.finished));
  const marker = centre(root.querySelector('[data-marker="1"]'));
  expect(marker.every((n, i) => near(n, node(0, cut)[i])), 'marker is not on the checkpoint');
  const gap = node(0, 1)[0] - node(0, 0)[0];
  for (let i = 0; i <= ends[0]; ++i) {
    expect(near(node(0, i)[1], node(0, 0)[1]), 'main line is not level');
    expect(near(node(0, i)[0], node(0, 0)[0] + i * gap), 'steps are not even');
    if (i > cut) expect(near(node(0, i)[0], node(1, i)[0]), 'equal steps are not aligned');
  }
  const [a, b] = shown().map(view => view.getBoundingClientRect());
  expect(innerWidth < 500 ? b.top >= a.bottom : b.left >= a.right, 'layout of split');
  const steps = {
    warehouse: [[0, 1, 'robot-a', 'package-b1', 'trail-robot-a-0-2'], [1, difference, 'pause-robot-b'], [0, 8, 'done-package-a1']],
    chess: [[0, difference, 'at-d5'], [0, difference+2, 'mate', 'at-f7'], [1, difference, 'at-a1', 'focus']],
    meeting: [[0, difference-1, 'message-3'], [1, difference-1, 'message-3', 'ben-0'], [1, difference, 'message-4', 'focus']],
  };
  // Each line moves its own picture and leaves the other one alone.
  const both = [ends[0], cut];
  for (const [run, i, ...keys] of steps[name]) {
    seek(run, i - 1);
    step.click();
    moving(...keys);
    both[run] = i;
    await check(both, run);
    stable();
  }
  key(1, 'End');
  key(0, 'End');
  await check(ends, 0);
  expect(same(outcomes(), true, true) && same(results(), true, true), 'both outcomes');
  expect(tracks.every(rows => status().includes(rows.at(-1).score)), 'the end compares both runs');
  // Play starts the story again. What has run once stays on screen.
  play.click();
  play.click();
  await check([0, cut], 0);
  expect(same(outcomes(), true, true) && Math.max(...drawn(0)) === ends[0] && Math.max(...drawn(1)) === ends[1], 'a run seen before is hidden');
  for (let i = 0; i <= ends[0]; ++i) {
    stable();
    expect(+sliders[0].ariaValueNow === i + 1, 'step skipped');
    step.click();
  }
  for (let i = cut; i <= ends[1]; ++i) {
    stable();
    expect(+sliders[1].ariaValueNow === i + 1, 'step skipped');
    key(1, 'ArrowRight');
  }
  await check(ends);
}

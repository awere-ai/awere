import {hold, mark} from './mark.js';

const site = new URL('../', import.meta.url);

for (const [index, tabs] of document.querySelectorAll('[data-awere-tabs]').entries()) {
  const panels = [...tabs.children];
  const list = document.createElement('div');
  list.className = 'awere-tablist';
  list.setAttribute('role', 'tablist');
  list.setAttribute('aria-label', tabs.dataset.awereTabs);

  function select(active, focus = false) {
    for (const [position, button] of [...list.children].entries()) {
      const selected = position === active;
      button.setAttribute('aria-selected', String(selected));
      button.tabIndex = selected ? 0 : -1;
      panels[position].hidden = !selected;
    }
    if (focus) list.children[active].focus();
  }

  for (const [position, panel] of panels.entries()) {
    const button = document.createElement('button');
    button.type = 'button';
    button.id = `awere-tab-${index}-${position}`;
    button.textContent = panel.dataset.tab;
    button.setAttribute('role', 'tab');
    panel.id = `awere-panel-${index}-${position}`;
    panel.setAttribute('role', 'tabpanel');
    panel.setAttribute('aria-labelledby', button.id);
    panel.tabIndex = 0;
    button.setAttribute('aria-controls', panel.id);
    button.addEventListener('click', () => select(position));
    button.addEventListener('keydown', event => {
      const next = {
        ArrowLeft: (position + panels.length - 1) % panels.length,
        ArrowRight: (position + 1) % panels.length,
        Home: 0,
        End: panels.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      select(next, true);
    });
    list.append(button);
  }
  tabs.prepend(list);
  select(0);
}

// The message in the Home figure rests while nobody can see it.
const message = document.querySelector('.awere-message');
if (message) {
  new IntersectionObserver(([entry]) => {
    message.style.animationPlayState = entry.isIntersecting ? '' : 'paused';
  }).observe(message.ownerSVGElement);
}

// Make a clipped drawing or table reachable by keyboard when it can scroll.
const scrollBoxes = new ResizeObserver(entries => {
  for (const {target} of entries) {
    if (getComputedStyle(target).overflowX === 'auto' && target.scrollWidth > target.clientWidth) {
      target.tabIndex = 0;
    } else {
      target.removeAttribute('tabindex');
    }
  }
});
for (const box of document.querySelectorAll('article :is(.awere-figure, .md-typeset__scrollwrap)')) {
  scrollBoxes.observe(box);
}

const sectionNames = {
  home: 'Home', examples: 'Examples', tutorial: 'Tutorial', guide: 'Guide',
  reference: 'Reference', spec: 'Specification',
};

const search = document.querySelector('#awere-search');
if (search?.showModal) {
  const query = search.querySelector('input');
  const status = search.querySelector('[role="status"]');
  const results = search.querySelector('.awere-search-results');
  let pagefind;
  let request = 0;
  let timer;

  async function loadSearch() {
    const index = await import(new URL('pagefind/pagefind.js', site));
    await index.options({ baseUrl: site.pathname });
    await index.init();
    return index;
  }

  function openSearch() {
    if (!search.open) search.showModal();
    query.focus();
  }

  for (const button of document.querySelectorAll('[data-awere-search]')) {
    button.addEventListener('click', openSearch);
  }
  search.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    search.close();
  });
  document.addEventListener('keydown', event => {
    if (!(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k') return;
    event.preventDefault();
    openSearch();
  });

  function renderMatches(matches) {
    const sections = new Map();
    const fragment = document.createDocumentFragment();
    const markup = document.createElement('template');
    for (const page of matches) {
      const section = sectionNames[page.meta.section] ?? 'Documentation';
      if (!sections.has(section)) {
        const heading = document.createElement('h2');
        heading.textContent = section;
        const list = document.createElement('ul');
        sections.set(section, list);
        fragment.append(heading, list);
      }
      const match = page.filters['glossary-term'] ? page : page.sub_results[0] ?? page;
      const url = new URL(match.url, site);
      if (url.origin !== site.origin || !url.pathname.startsWith(site.pathname)) continue;
      const item = document.createElement('li');
      const link = document.createElement('a');
      link.href = url.href;
      link.textContent = match.title === page.meta.title || !match.title
        ? page.meta.title : `${page.meta.title} · ${match.title}`;
      const excerpt = document.createElement('span');
      markup.innerHTML = match.excerpt;
      excerpt.textContent = markup.content.textContent;
      link.append(excerpt);
      item.append(link);
      sections.get(section).append(item);
    }
    results.replaceChildren(fragment);
  }

  query.addEventListener('input', () => {
    const term = query.value.trim();
    const current = ++request;
    clearTimeout(timer);
    results.replaceChildren();
    status.textContent = term ? 'Searching…' : '';
    if (!term) return;
    timer = setTimeout(async () => {
      try {
        pagefind ??= loadSearch().catch(error => { pagefind = undefined; throw error; });
        const index = await pagefind;
        const { results: hits } = await index.search(term);
        const limit = 24;
        const matches = await Promise.all(hits.slice(0, limit).map(hit => hit.data()));
        const title = term.toLowerCase();
        const exact = matches.findIndex(page => page.filters['glossary-term']?.includes(title));
        if (exact >= 0) {
          matches.unshift(...matches.splice(exact, 1));
        } else if (hits.length > limit) {
          const { results: [hit] } = await index.search(term, { filters: { 'glossary-term': title } });
          if (hit) {
            matches.pop();
            matches.unshift(await hit.data());
          }
        }
        if (current !== request) return;
        status.textContent = hits.length ? `${matches.length} of ${hits.length} results` : 'No results';
        renderMatches(matches);
      } catch {
        if (current === request) status.textContent = 'Search could not load. Edit the query to retry.';
      }
    }, 120);
  });
}

const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const logo = document.querySelector('.md-header__inner .md-logo');
if (logo && !reducedMotion.matches) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'awere-mark-motion';
  button.setAttribute('aria-label', 'The AWERE mark. Press and hold, then let go.');
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 144;
  canvas.setAttribute('aria-hidden', 'true');
  const styles = getComputedStyle(document.documentElement);
  const colours = ['--brand-paper', '--brand-blue-dark', '--brand-blue-dark'].map(name => styles.getPropertyValue(name));
  hold(button, mark(canvas, () => colours));
  button.append(canvas);
  logo.before(button);
}

// The large mark on the home page. The drawing in the page stays without motion.
const stage = document.querySelector('.awere-mark');
if (stage && !reducedMotion.matches) {
  const button = document.createElement('button');
  button.type = 'button';
  button.setAttribute('aria-label', 'The AWERE mark. Press and hold, then let go.');
  const canvas = document.createElement('canvas');
  canvas.setAttribute('aria-hidden', 'true');
  button.append(canvas);
  stage.querySelector('svg').after(button);
  const large = mark(canvas, () => {
    const styles = getComputedStyle(stage);
    const agent = styles.getPropertyValue('--awere-agent');
    return [styles.color, agent, agent];
  }, 4);
  hold(button, large);
  new ResizeObserver(() => {
    canvas.width = canvas.height = Math.round(canvas.clientWidth * Math.min(2, devicePixelRatio || 1));
    large.draw();
  }).observe(canvas);
  new MutationObserver(() => large.draw()).observe(document.body, {attributeFilter: ['data-md-color-scheme']});
}

const tutorial = new URL('tutorial/', site);
if (location.pathname.startsWith(tutorial.pathname)) {
  for (const link of document.querySelectorAll('article a[href]')) {
    if (link.matches('.awere-term') || link.href.startsWith(tutorial.href) || !/^https?:/.test(link.protocol)) continue;
    link.target = '_blank';
    link.relList.add('noopener');
    if (link.classList.contains('md-content__button')) {
      link.setAttribute('aria-label', link.title + ' (opens in a new tab)');
      continue;
    }
    link.insertAdjacentHTML('beforeend', '<span class="awere-new-tab" aria-hidden="true">↗</span><span class="awere-visually-hidden"> (opens in a new tab)</span>');
  }
}

const primary = document.querySelector('.md-nav--primary');

// Labels already handle pointer activation. Expose the same control to keyboards.
for (const label of primary?.querySelectorAll('label.md-nav__link[tabindex]') ?? []) {
  const toggle = label.control;
  if (!toggle) continue;
  label.setAttribute('role', 'button');
  const sectionName = label.parentElement.querySelector('a.md-nav__link')?.textContent.trim();
  if (!label.textContent.trim() && sectionName) label.setAttribute('aria-label', sectionName);
  const sync = () => label.setAttribute('aria-expanded', String(toggle.checked));
  sync();
  toggle.addEventListener('change', sync);
  label.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    event.stopPropagation();
    label.click();
  });
}

// Browsers offer `navigator.clipboard` only on HTTPS and localhost. A copy of the site
// served over plain HTTP copies from a selected text field.
async function copyText(text) {
  if (navigator.clipboard) return navigator.clipboard.writeText(text);
  const field = document.createElement('textarea');
  field.value = text;
  field.readOnly = true;
  field.style.cssText = 'position: fixed; top: 0; opacity: 0';
  const focused = document.activeElement;
  document.body.append(field);
  field.select();
  const copied = document.execCommand('copy');
  field.remove();
  focused?.focus({ preventScroll: true });
  if (!copied) throw new Error('the browser refused to copy');
}

// The line numbers are CSS-generated. Copy the text of the retained rows.
for (const box of document.querySelectorAll('.awere-edit')) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = 'Copy';
  button.setAttribute('aria-label', 'Copy edited text');
  button.addEventListener('click', async () => {
    const code = box.querySelector('code').cloneNode(true);
    code.querySelectorAll('.awere-visually-hidden, .edit-removed').forEach(node => node.remove());
    const lines = [...code.children].map(row => row.textContent);
    try {
      await copyText(lines.length ? lines.join('\n') + '\n' : '');
      button.textContent = 'Copied';
    } catch {
      button.textContent = 'Copy failed';
    }
    setTimeout(() => { button.textContent = 'Copy'; }, 1500);
  });
  box.querySelector('.filename').append(button);
}

// Keep the definition in the viewport even in narrow columns and tables.
const definition = document.createElement('div');
definition.className = 'awere-definition';
definition.hidden = true;
definition.setAttribute('aria-hidden', 'true');
document.body.append(definition);
for (const term of document.querySelectorAll('.awere-term')) {
  const meaning = term.getAttribute('aria-description').replace(/ ?Opens in a new tab\.$/, '');
  if (!meaning) continue;
  const show = () => {
    definition.textContent = meaning;
    definition.hidden = false;
    const rect = term.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = definition;
    definition.style.left = Math.max(8, Math.min(rect.left, innerWidth - width - 8)) + 'px';
    definition.style.top = (rect.bottom + height + 12 < innerHeight ? rect.bottom + 5 : rect.top - height - 5) + 'px';
  };
  term.addEventListener('focus', show);
  term.addEventListener('mouseenter', show);
  term.addEventListener('blur', () => { definition.hidden = true; });
  term.addEventListener('mouseleave', () => { definition.hidden = true; });
}
document.addEventListener('keydown', event => { if (event.key === 'Escape') definition.hidden = true; });
document.addEventListener('scroll', () => { definition.hidden = true; }, true);

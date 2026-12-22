({width, location}) => {
  const issues = [];
  const check = (condition, message) => { if (!condition) issues.push(message); };
  const box = element => element.getBoundingClientRect();
  const visible = selector => [...document.querySelectorAll(selector)].filter(el => el.checkVisibility());
  const styles = getComputedStyle;
  const scrolled = element => {
    element.scrollLeft = element.scrollWidth;
    const scrolls = element.scrollLeft > 0;
    element.scrollLeft = 0;
    return scrolls;
  };
  check(document.documentElement.scrollWidth <= width && innerWidth === width, 'page overflows');

  for (const control of visible('.awere-header-search, .awere-tablist button, .awere-actions a, .study-controls button, .study-rail [role=slider], .study-details summary, .awere-output summary, .awere-edit button, .md-code__button, .awere-steps a')) {
    check(box(control).height >= 44, 'small touch target: ' + (control.ariaLabel || control.textContent.trim()));
  }
  for (const figure of visible('.awere-figure')) {
    for (const label of figure.querySelectorAll('svg text')) {
      const pixels = parseFloat(styles(label).fontSize) * label.getScreenCTM().a;
      check(pixels >= 11, 'small drawing label: ' + label.textContent + ' (' + pixels + 'px)');
    }
    if (figure.scrollWidth > figure.clientWidth) {
      check(styles(figure).overflowX === 'auto' && scrolled(figure), 'drawing cannot scroll');
    }
  }
  for (const code of visible(':is(.awere-command, .awere-help) pre > code')) {
    check(styles(code).whiteSpace === 'pre', 'wrapped terminal line');
    if (code.scrollWidth > code.clientWidth) {
      check(styles(code).overflowX === 'auto' && scrolled(code), 'terminal block cannot scroll');
    }
  }
  for (const option of visible('.awere-option')) {
    const range = document.createRange();
    range.selectNodeContents(option);
    check(range.getClientRects().length === 1 && styles(option).whiteSpace === 'nowrap',
      'split inline option: ' + option.textContent);
  }

  if (!location) {
    const install = document.querySelector('.awere-install .awere-command');
    check(box(install).bottom <= innerHeight, 'Install is below the first screen');
    check(visible('.awere-intro .awere-mark').length === 0, 'large mark is visible');
    const drawing = document.querySelector('.awere-works .awere-figure');
    const list = document.querySelector('.awere-works li');
    check(box(list).top - box(drawing).bottom >= 16, 'drawing touches the list');
    const labels = [...drawing.querySelectorAll('text[y="226"]')].map(box);
    check(labels.length === 3 && labels.slice(1).every((label, i) => label.left - labels[i].right >= 8),
      'bottom drawing labels touch');
  }

  if (location === 'tutorial/restore-and-derive/') {
    const options = visible('.awere-option').map(el => el.textContent);
    check(options.includes('--json'), 'inline --json is missing');
    const command = visible('.awere-command').find(el => el.textContent.includes('meeting-setup --digest'));
    check(command, 'recorded command is missing');
    const output = document.querySelector('.awere-output > .awere-output');
    const article = box(document.querySelector('article'));
    const sameWidth = el => Math.abs(box(el).left - article.left) <= 1 && Math.abs(box(el).right - article.right) <= 1;
    check(command && sameWidth(command) && sameWidth(output), 'command and output have different insets');
    check(sameWidth(document.querySelector('.awere-file')), 'file has different insets');
  }

  if (location === 'reference/cli/awere/' && width < 400) {
    check(visible('.awere-help code').some(scrolled), 'no help block scrolls');
  }

  if (location === 'spec/S7-persistence/') {
    const wrappers = visible('.md-typeset__scrollwrap');
    const wide = wrappers.filter(el => el.scrollWidth > el.clientWidth);
    const article = box(document.querySelector('article'));
    check(width >= 400 || wide.length > 0, 'the wide tables fit without scrolling');
    for (const wrap of wide) {
      const first = wrap.querySelector('th:first-child');
      const start = box(first).left;
      check(start >= article.left - 1 && box(wrap).right <= article.right + 1, 'table overflows its article');
      wrap.scrollLeft = wrap.scrollWidth;
      check(wrap.scrollLeft > 0, 'wide table cannot scroll');
      check(box(first).width >= 100 && Math.abs(box(first).left - start) <= 1, 'first column moves out of view');
      wrap.scrollLeft = 0;
    }
  }
  return issues;
}

// Old glossary fragments are IDs on their corresponding index links.
const index = document.querySelector('.awere-glossary');

function followOldLink() {
  let key;
  try {
    key = decodeURIComponent(location.hash.slice(1));
  } catch {
    return;
  }
  const term = document.getElementById(key);
  if (term instanceof HTMLAnchorElement && index.contains(term)) location.replace(term.href);
}

followOldLink();
window.addEventListener('hashchange', followOldLink);

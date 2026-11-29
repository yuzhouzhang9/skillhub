const count = document.querySelector('[data-skill-count]');
const showcase = document.querySelector('[data-skill-showcase]');
const grid = document.querySelector('[data-skill-grid]');
const total = document.querySelector('[data-skill-total]');
const SHOWCASE_LIMIT = 6;

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
};

function skillCard(skill) {
  const tags = Array.isArray(skill.tags) ? skill.tags.filter(tag => typeof tag === 'string' && tag) : [];
  const [group, ...rest] = tags;
  const item = el('li');
  const link = el('a', 'skill-card');
  link.href = '/skills/' + encodeURIComponent(skill.name);

  const top = el('div', 'skill-card-top');
  top.append(el('span', 'skill-card-group', group || 'Skill'));
  if (skill.latest_version) top.append(el('span', 'skill-card-version', 'v' + skill.latest_version));

  const title = el('h3', 'skill-card-title', skill.display_name || skill.name);
  const slug = skill.display_name && skill.display_name !== skill.name ? el('p', 'skill-card-slug', skill.name) : null;
  const description = el('p', 'skill-card-desc', skill.description || '');

  const chips = el('div', 'skill-card-tags');
  rest.slice(0, 3).forEach(tag => chips.append(el('span', '', tag)));

  const arrow = el('span', 'skill-card-arrow', '↗');
  arrow.setAttribute('aria-hidden', 'true');

  link.append(...[top, title, slug, description, chips, arrow].filter(Boolean));
  item.append(link);
  return item;
}

fetch('/api/skills/?size=100')
  .then(response => response.ok ? response.json() : Promise.reject())
  .then(data => {
    if (count) count.textContent = data.total;
    const items = Array.isArray(data.items) ? data.items.filter(skill => skill && skill.name) : [];
    if (!showcase || !grid || !items.length) return;
    grid.replaceChildren(...items.slice(0, SHOWCASE_LIMIT).map(skillCard));
    if (total) total.textContent = data.total;
    showcase.hidden = false;
  })
  .catch(() => {
    if (count) count.textContent = '—';
  });

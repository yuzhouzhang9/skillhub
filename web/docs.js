// /api docs page: copy buttons on code blocks and the table-of-contents highlight.

for (const code of document.querySelectorAll('code')) {
  const parts = document.createTreeWalker(code, NodeFilter.SHOW_TEXT);
  for (let part = parts.nextNode(); part; part = parts.nextNode()) {
    part.nodeValue = part.nodeValue.replaceAll('http://127.0.0.1:18744', location.origin);
  }
}
const COPY_ICON = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="14" height="14" x="8" y="8" rx="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>';

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Fallback for browsers without the async clipboard API.
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.append(area);
    area.select();
    const ok = document.execCommand('copy');
    area.remove();
    return ok;
  }
}

for (const block of document.querySelectorAll('.sh-code')) {
  const bar = block.querySelector('.sh-code-bar');
  const code = block.querySelector('pre code');
  if (!bar || !code) continue;
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'sh-copy';
  button.innerHTML = COPY_ICON + '<span>复制</span>';
  const label = button.lastElementChild;
  let timer;
  button.addEventListener('click', async () => {
    const ok = await copyText(code.textContent.replace(/\n$/, ''));
    label.textContent = ok ? '已复制' : '复制失败';
    button.classList.toggle('is-done', ok);
    clearTimeout(timer);
    timer = setTimeout(() => {
      label.textContent = '复制';
      button.classList.remove('is-done');
    }, 1600);
  });
  bar.append(button);
}

// Highlight the TOC entry of the last heading scrolled past the header.
const links = [...document.querySelectorAll('.sh-toc a[href^="#"]')];
const targets = links.map(link => document.getElementById(link.getAttribute('href').slice(1))).filter(Boolean);
let current;
function updateToc() {
  const line = 120;
  let active = targets[0];
  for (const target of targets) {
    if (target.getBoundingClientRect().top - line <= 0) active = target;
  }
  if (innerHeight + scrollY >= document.documentElement.scrollHeight - 2) active = targets[targets.length - 1];
  if (active === current) return;
  current = active;
  for (const link of links) {
    const on = link.getAttribute('href') === '#' + active.id;
    link.classList.toggle('is-current', on);
    if (on) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
}
if (targets.length) {
  let queued = false;
  addEventListener('scroll', () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => {
      queued = false;
      updateToc();
    });
  }, { passive: true });
  addEventListener('resize', updateToc);
  updateToc();
}

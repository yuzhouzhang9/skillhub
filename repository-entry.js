const root = document.getElementById("root");
let entry;

function updateFileLink() {
  const match = location.pathname.match(/^\/skills?\/([a-z0-9-]+)\/?$/);
  const title = match && root.querySelector("h1");
  if (!title) {
    entry?.remove();
    return;
  }

  const href = "/skills/" + match[1] + "/files";
  for (const link of root.querySelectorAll('a[href^="references/"]')) {
    const path = link.getAttribute("href");
    if (/^references\/[a-z0-9_.-]+\.md(?:#[a-z0-9_-]+)?$/i.test(path)) {
      link.setAttribute("href", href + "/" + path);
    }
  }
  if (entry?.isConnected && entry.previousElementSibling === title && entry.getAttribute("href") === href) {
    return;
  }
  entry?.remove();
  entry = document.createElement("a");
  entry.className = "skill-files-link";
  entry.href = href;
  // Lucide folder icon.
  entry.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9l-.82-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg><span>浏览文件</span>';
  title.after(entry);
}

// The SPA language switch shows the current language on its button.
const english = () => root.querySelector("header div.relative > button")?.textContent.trim() === "English";
function setText(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

// Header nav next to the SkillHub brand: 首页 (static home page), 技能目录 (this SPA), API docs and the upload page.
let nav;
const NAV_ITEMS = [
  ["/", "首页", "Home"],
  ["/catalog", "技能目录", "Catalog", "目录"],
  ["/api", "API", "API"],
  ["/upload", "上传", "Upload"],
];

function updateNav() {
  const brand = root.querySelector('header > div > a[href="/"]');
  if (!brand) {
    nav?.remove();
    return;
  }
  if (!nav) {
    nav = document.createElement("nav");
    nav.className = "sh-spa-nav";
    nav.setAttribute("aria-label", "主导航");
    for (const [href] of NAV_ITEMS) {
      const link = document.createElement("a");
      link.href = href;
      nav.append(link);
    }
  }
  if (nav.previousElementSibling !== brand) brand.after(nav);
  const en = english();
  // Phones get the short Chinese catalog label so the theme and language switches stay on one line.
  const narrow = matchMedia("(max-width: 430px)").matches;
  NAV_ITEMS.forEach(([, zh, label, short], i) => setText(nav.children[i], en ? label : narrow && short ? short : zh));
  const catalog = nav.children[1];
  const onCatalog = location.pathname === "/catalog";
  catalog.classList.toggle("is-current", onCatalog || /^\/skills?\//.test(location.pathname));
  if (onCatalog) {
    if (catalog.getAttribute("aria-current") !== "page") catalog.setAttribute("aria-current", "page");
  } else if (catalog.hasAttribute("aria-current")) {
    catalog.removeAttribute("aria-current");
  }
}

// Catalog tag wall: a roving-tabindex toolbar of toggle chips, clamped to two rows behind an expand toggle.
let toggle;
let tagsExpanded = false;
let lastActiveTags = new Set();
let rovingKey;

function tagWall() {
  if (location.pathname !== "/catalog") return null;
  return root.querySelector("main form + div + div.flex-wrap");
}

const isActive = (chip) => chip.classList.contains("bg-primary");

// Chips laid out below the second row (layout positions ignore the clamp).
function overflowChips(chips) {
  const top = chips[0].offsetTop;
  const rowStep = chips.find((chip) => chip.offsetTop > top)?.offsetTop - top;
  return rowStep ? chips.filter((chip) => chip.offsetTop - top >= rowStep * 2) : [];
}

function setAttr(node, name, value) {
  if (node.getAttribute(name) !== value) node.setAttribute(name, value);
}

function updateTags() {
  const wall = tagWall();
  if (!wall) {
    toggle?.remove();
    return;
  }
  const en = english();
  const chips = [...wall.children];
  setAttr(wall, "role", "toolbar");
  setAttr(wall, "aria-label", en ? "Filter by tag" : "按标签筛选");
  for (const chip of chips) {
    setAttr(chip, "role", "button");
    chip.dataset.shChip = "";
    setAttr(chip, "aria-pressed", String(isActive(chip)));
  }
  if (chips.length === 0) return;

  const hidden = chips.length < 2 ? [] : overflowChips(chips);
  const active = chips.filter(isActive);
  // A newly selected chip that sits in the folded rows (e.g. ?tag= on load) opens the wall.
  const activeKeys = new Set(active.map((chip) => chip.textContent));
  if (active.some((chip) => hidden.includes(chip) && !lastActiveTags.has(chip.textContent))) tagsExpanded = true;
  lastActiveTags = activeKeys;

  const clamp = hidden.length === 0 ? null : tagsExpanded ? "expanded" : "collapsed";
  if (clamp === null) {
    if (wall.hasAttribute("data-sh-clamp")) wall.removeAttribute("data-sh-clamp");
  } else if (wall.dataset.shClamp !== clamp) {
    wall.dataset.shClamp = clamp;
  }
  if (wall.scrollTop) wall.scrollTop = 0;

  // Roving tabindex: one Tab stop for the whole wall; arrow keys move between chips.
  const reachable = (chip) => clamp !== "collapsed" || !hidden.includes(chip);
  const current =
    chips.find((chip) => chip === document.activeElement) ||
    chips.find((chip) => chip.textContent === rovingKey && reachable(chip)) ||
    active.find(reachable) ||
    chips[0];
  for (const chip of chips) setAttr(chip, "tabindex", chip === current ? "0" : "-1");

  if (chips.length < 2) {
    toggle?.remove();
    return;
  }
  if (!toggle) {
    toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "sh-tag-toggle";
    toggle.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg><span></span><span class="sh-tag-toggle-badge"></span>';
    toggle.addEventListener("click", () => {
      tagsExpanded = !tagsExpanded;
      scheduleUpdate();
    });
  }
  if (toggle.previousElementSibling !== wall) wall.after(toggle);
  const wallId = wall.id || (wall.id = "sh-tag-wall");
  setAttr(toggle, "aria-controls", wallId);
  toggle.hidden = clamp === null;
  setAttr(toggle, "aria-expanded", String(clamp === "expanded"));
  const labels = en ? ["Show all tags", "Show less"] : ["展开全部标签", "收起"];
  setText(toggle.firstElementChild.nextElementSibling, labels[clamp === "expanded" ? 1 : 0]);
  // Selected chips folded away by the clamp stay announced on the toggle.
  const folded = clamp === "collapsed" ? active.filter((chip) => hidden.includes(chip)).length : 0;
  const badge = toggle.lastElementChild;
  badge.hidden = folded === 0;
  setText(badge, folded === 0 ? "" : en ? `+${folded} selected` : `另有 ${folded} 个已选`);
}

function updateAll() {
  updateFileLink();
  updateNav();
  updateTags();
}

let pending = false;
function scheduleUpdate() {
  if (pending) return;
  pending = true;
  requestAnimationFrame(() => {
    pending = false;
    updateAll();
  });
}

if (root) {
  new MutationObserver(() => {
    // The files link keeps its synchronous update; layout-dependent work waits for a frame.
    updateFileLink();
    scheduleUpdate();
  }).observe(root, { childList: true, subtree: true });
  addEventListener("resize", scheduleUpdate);
  updateAll();

  root.addEventListener("keydown", (event) => {
    const chip = event.target.closest?.("[data-sh-chip]");
    if (!chip || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      chip.click();
      return;
    }
    const chips = [...chip.parentElement.children];
    const i = chips.indexOf(chip);
    const next = {
      ArrowRight: chips[i + 1],
      ArrowDown: chips[i + 1],
      ArrowLeft: chips[i - 1],
      ArrowUp: chips[i - 1],
      Home: chips[0],
      End: chips[chips.length - 1],
    }[event.key];
    if (!next) return;
    event.preventDefault();
    // Open the wall before focusing a folded chip, so focus() never scrolls the clamped box.
    if (chip.parentElement.dataset.shClamp === "collapsed" && overflowChips(chips).includes(next)) {
      tagsExpanded = true;
      updateTags();
    }
    chip.setAttribute("tabindex", "-1");
    next.setAttribute("tabindex", "0");
    next.focus();
  });
  root.addEventListener("focusin", (event) => {
    const chip = event.target.closest?.("[data-sh-chip]");
    if (!chip) return;
    rovingKey = chip.textContent;
    // Arrowing onto a chip folded away by the two-row clamp opens the wall.
    const wall = chip.parentElement;
    if (wall.dataset.shClamp === "collapsed" && overflowChips([...wall.children]).includes(chip)) {
      tagsExpanded = true;
      updateTags();
    }
  });
}

const references = new Set(document.body.dataset.referenceSkills?.split(',') ?? []);
document.addEventListener('click', (event) => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const anchor = event.target.closest('a');
  if (!anchor || anchor.target || anchor.origin !== location.origin) return;
  const detail = anchor.pathname.match(/^\/skills?\/([a-z0-9-]+)\/?$/);
  // The detail page's "返回" link points at "/", which is the catalog in the upstream SPA:
  // go back to where the user came from, or to the catalog when there is no earlier SPA entry.
  if (root?.contains(anchor) && anchor.matches('main > div > div.mb-4:first-child > a[href="/"]')) {
    event.preventDefault();
    event.stopPropagation();
    if (history.state?.idx > 0) history.back();
    else location.assign('/catalog');
    return;
  }
  // "/" is the static home page, which the SPA router has no route for: load it from the server.
  if ((detail && references.has(detail[1])) || (anchor.pathname === '/' && root?.contains(anchor))) {
    event.preventDefault();
    event.stopPropagation();
    location.assign(anchor.href);
  }
}, { capture: true });

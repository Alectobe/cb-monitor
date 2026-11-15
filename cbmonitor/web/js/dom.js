// Построение DOM без innerHTML: тексты из внешних лент попадают на страницу только текстовыми узлами.

const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = {
  external: 'M14 4h6v6 M20 4l-9 9 M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5',
  search: 'M11 4a7 7 0 1 1 0 14a7 7 0 0 1 0-14z M20 20l-4-4',
  close: 'M6 6l12 12 M18 6L6 18',
  check: 'M5 12.5l4.5 4.5L19 7.5',
  alert: 'M12 4l9 16H3z M12 10v4 M12 17.2v.3',
  info: 'M12 3a9 9 0 1 1 0 18a9 9 0 0 1 0-18z M12 11v6 M12 7.5v.3',
  download: 'M12 4v11 M7.5 11l4.5 4.5 4.5-4.5 M5 20h14',
  copy: 'M9 9h10v11H9z M5 15V4h10',
  layers: 'M12 4l9 5-9 5-9-5z M3 14l9 5 9-5',
  comment: 'M4 5h16v11H9l-5 4z',
  refresh: 'M20 12a8 8 0 1 1-2.5-5.8 M20 4v5h-5',
  filter: 'M4 5h16l-6 8v6l-4-2v-4z',
  shield: 'M12 3l8 3v6c0 4.5-3.2 8-8 9c-4.8-1-8-4.5-8-9V6z',
  flag: 'M5 21V4 M5 5h12l-2.5 4L17 13H5',
  plus: 'M12 5v14 M5 12h14',
  theme: 'M12 3a9 9 0 1 0 9 9a7 7 0 0 1-9-9z',
};

export function icon(name) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', ICONS[name] || '');
  svg.append(path);
  return svg;
}

function appendChildren(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === '') continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

/** h('div', {class: 'x', onclick: fn}, 'текст', узел, [узлы]) */
export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key === 'dataset') Object.assign(el.dataset, value);
      else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
      else if (key === 'value') el.value = value;
      else if (key === 'checked') el.checked = Boolean(value);
      else if (value === true) el.setAttribute(key, '');
      else el.setAttribute(key, String(value));
    }
  }
  appendChildren(el, children);
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function fill(el, ...children) {
  clear(el);
  appendChildren(el, children);
  return el;
}

/** Ссылка на внешний ресурс: только http(s), без передачи реферера и доступа к окну. */
export function extLink(url, text, attrs = {}) {
  if (typeof url === 'string' && /^https?:\/\//i.test(url)) {
    return h('a', {href: url, target: '_blank', rel: 'noopener noreferrer', ...attrs}, text, ' ', icon('external'));
  }
  return h('span', attrs, text);
}

/** Текст с подсветкой диапазонов [[start, end], ...]. */
export function highlight(text, spans) {
  const out = [];
  let pos = 0;
  for (const [start, end] of spans || []) {
    if (start < pos || end > text.length || start >= end) continue;
    if (start > pos) out.push(text.slice(pos, start));
    out.push(h('mark', null, text.slice(start, end)));
    pos = end;
  }
  if (pos < text.length) out.push(text.slice(pos));
  return out;
}

// ------------------------------------------------------------------ форматирование

const pad = n => String(n).padStart(2, '0');
const F_DATETIME = new Intl.DateTimeFormat('ru-RU', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'});
const F_TIME = new Intl.DateTimeFormat('ru-RU', {hour: '2-digit', minute: '2-digit'});
const F_DAY = new Intl.DateTimeFormat('ru-RU', {day: 'numeric', month: 'long', year: 'numeric'});
const F_WEEKDAY = new Intl.DateTimeFormat('ru-RU', {weekday: 'long'});
const F_SECONDS = new Intl.DateTimeFormat('ru-RU', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'});

export const fmtDateTime = iso => (iso ? F_DATETIME.format(new Date(iso)).replace(',', '') : '—');
export const fmtDateTimeSec = iso => (iso ? F_SECONDS.format(new Date(iso)).replace(',', '') : '—');
export const fmtTime = iso => (iso ? F_TIME.format(new Date(iso)) : '');

export function dayKey(iso) {
  const d = new Date(iso);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function dayLabel(iso) {
  const d = new Date(iso);
  return `${F_DAY.format(d).replace(/\s*г\.$/, '')}, ${F_WEEKDAY.format(d)}`;
}

/** «2026-11-11» → «11.11.2026» — дата так, как её заявил источник, без пересчёта поясов. */
export function fmtStatedDate(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(value || '');
  return m ? `${m[3]}.${m[2]}.${m[1]}` : '—';
}

export function tzLabel() {
  const minutes = -new Date().getTimezoneOffset();
  const sign = minutes >= 0 ? '+' : '−';
  const abs = Math.abs(minutes);
  return `UTC${sign}${Math.floor(abs / 60)}${abs % 60 ? ':' + pad(abs % 60) : ''}`;
}

export function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return '';
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return `${s} с`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m} мин`;
  const hrs = Math.floor(m / 60);
  if (hrs < 48) return `${hrs} ч ${m % 60} мин`;
  return `${Math.round(hrs / 24)} дн`;
}

export function relTime(iso) {
  if (!iso) return 'никогда';
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  if (diff < 0) return fmtDateTime(iso);
  if (diff < 60) return 'только что';
  if (diff < 3600) return `${Math.round(diff / 60)} мин назад`;
  if (diff < 86400) return `${Math.round(diff / 3600)} ч назад`;
  if (diff < 86400 * 14) return `${Math.round(diff / 86400)} дн назад`;
  return fmtDateTime(iso);
}

export function fmtBytes(n) {
  if (n === null || n === undefined) return '';
  if (n < 1024) return `${n} Б`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} КБ`;
  return `${(n / 1024 / 1024).toFixed(1)} МБ`;
}

export function plural(n, one, few, many) {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

export const fmtNumber = n => new Intl.NumberFormat('ru-RU').format(n ?? 0);

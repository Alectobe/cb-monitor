// Общее состояние сеанса и маршрутизация по адресной строке (#/раздел?параметры).

export const state = {
  app: null,
  user: null,
  perms: new Set(),
  meta: null,
  demo: false,
  demoUsers: [],
  stats: null,
};

export const can = permission => state.perms.has(permission);

export function metaLabel(list, code) {
  const found = (state.meta?.[list] || []).find(x => x.code === code);
  return found ? found.label : code;
}

export function parseHash() {
  const raw = location.hash.replace(/^#\/?/, '');
  const cut = raw.indexOf('?');
  const path = (cut < 0 ? raw : raw.slice(0, cut)) || 'feed';
  return {path, params: new URLSearchParams(cut < 0 ? '' : raw.slice(cut + 1))};
}

export function buildHash(path, params) {
  const query = params ? params.toString() : '';
  return `#/${path}${query ? `?${query}` : ''}`;
}

export function navigate(path, params) {
  const search = params instanceof URLSearchParams ? params : new URLSearchParams(params || {});
  const target = buildHash(path, search);
  if (location.hash === target) window.dispatchEvent(new Event('hashchange'));
  else location.hash = target;
}

/** Меняет параметры текущего раздела. replace=true не создаёт запись в истории (ввод в поиске). */
export function updateParams(mutate, {replace = false} = {}) {
  const {path, params} = parseHash();
  mutate(params);
  const target = buildHash(path, params);
  if (target === location.hash) return;
  if (replace) {
    history.replaceState(null, '', target);
    window.dispatchEvent(new Event('hashchange'));
  } else {
    location.hash = target;
  }
}

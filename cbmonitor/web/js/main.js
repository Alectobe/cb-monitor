// Запуск приложения: вход, каркас страницы, переключение разделов, фоновая сводка.

import {get, post} from './api.js';
import {fill, fmtTime, h, icon} from './dom.js';
import {can, navigate, parseHash, state} from './state.js';
import {toastError} from './ui.js';
import * as feed from './feed.js';
import * as sources from './sources.js';
import * as collections from './collections.js';
import * as audit from './audit.js';

const VIEWS = {
  feed: {module: feed, title: 'Лента', permission: 'feed:read'},
  sources: {module: sources, title: 'Источники', permission: 'sources:read'},
  collections: {module: collections, title: 'Подборки', permission: 'collections:write'},
  audit: {module: audit, title: 'Журнал', permission: 'audit:read'},
};
const app = document.getElementById('app');
let currentPath = null;
let viewRoot = null;
let navLinks = {};
let pill = null;
let statsTimer = null;

// ------------------------------------------------------------------ тема оформления

function applyTheme(theme) {
  if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
}

function toggleTheme() {
  const dark = document.documentElement.dataset.theme
    ? document.documentElement.dataset.theme === 'dark'
    : window.matchMedia('(prefers-color-scheme: dark)').matches;
  const next = dark ? 'light' : 'dark';
  try {
    localStorage.setItem('cbm-theme', next);
  } catch {
    /* хранилище недоступно — тема действует до перезагрузки */
  }
  applyTheme(next);
}

try {
  applyTheme(localStorage.getItem('cbm-theme'));
} catch {
  /* без сохранённой темы следуем настройке системы */
}

// ------------------------------------------------------------------ вход

function renderLogin(message) {
  clearInterval(statsTimer);
  if (currentPath) VIEWS[currentPath].module.unmount();
  currentPath = null;
  app.className = '';
  const error = h('div', {class: 'error-text', role: 'alert'}, message || '');
  const username = h('input', {class: 'input', autocomplete: 'username', maxlength: 64, required: true});
  const password = h('input', {class: 'input', type: 'password', autocomplete: 'current-password', maxlength: 256, required: true});
  const enter = async request => {
    error.textContent = '';
    try {
      await request();
      await boot();
    } catch (err) {
      error.textContent = err.message;
    }
  };
  const parts = [
    h('h1', null, h('img', {src: '/static/favicon.svg', alt: ''}), state.app?.name || 'ЦБ-Монитор'),
    h('p', null, 'Мониторинг публикаций зарубежных центральных банков и регуляторов'),
  ];
  if (state.demo && state.demoUsers.length) {
    parts.push(h('p', {class: 'muted'}, 'Демо-режим: вход без пароля под одной из ролей.'),
      h('div', {class: 'demo-list'}, state.demoUsers.map(user => h('button', {type: 'button', class: 'btn',
        onclick: () => enter(() => post('/api/auth/demo-login', {username: user.username}))}, user.display_name, h('small', null, user.role_label)))),
      h('div', {class: 'divider'}, 'или по учётной записи'));
  }
  parts.push(h('form', {onsubmit: event => {
    event.preventDefault();
    enter(() => post('/api/auth/login', {username: username.value, password: password.value}));
  }},
  h('label', {class: 'field'}, h('span', null, 'Логин'), username),
  h('label', {class: 'field'}, h('span', null, 'Пароль'), password),
  h('button', {type: 'submit', class: 'btn primary'}, 'Войти'), error));
  fill(app, h('div', {class: 'login-wrap'}, h('div', {class: 'login'}, parts)));
}

// ------------------------------------------------------------------ каркас

function renderShell() {
  app.className = '';
  navLinks = {};
  const nav = Object.entries(VIEWS).filter(([, view]) => can(view.permission)).map(([path, view]) => {
    navLinks[path] = h('a', {href: `#/${path}`}, view.title);
    return navLinks[path];
  });
  pill = h('a', {class: 'pill', href: '#/sources', title: 'Состояние сбора — подробнее в разделе «Источники»'}, h('span', {class: 'dot'}), 'Сбор: …');
  viewRoot = h('main', {id: 'view'});
  fill(app,
    h('header', {class: 'topbar'},
      h('a', {class: 'brand', href: '#/feed'}, h('img', {src: '/static/favicon.svg', alt: ''}), state.app.name),
      h('nav', {class: 'nav', 'aria-label': 'Разделы'}, nav),
      h('span', {class: 'spacer'}),
      pill,
      h('button', {type: 'button', class: 'btn ghost', title: 'Светлая / тёмная тема', 'aria-label': 'Переключить тему', onclick: toggleTheme}, icon('theme')),
      h('div', {class: 'userbox'},
        h('div', {class: 'who'}, state.user.display_name, h('small', null, state.user.role_label)),
        h('button', {type: 'button', class: 'btn', onclick: logout}, 'Выйти'))),
    viewRoot);
}

async function logout() {
  try {
    await post('/api/auth/logout');
  } catch (error) {
    toastError(error);
  }
  state.user = null;
  state.perms = new Set();
  await boot();
}

function updatePill(stats) {
  if (!pill || !stats) return;
  const collector = stats.collector || {};
  const sourcesState = stats.sources || {};
  const bad = (sourcesState.failing || 0) + (sourcesState.blocked || 0) + (sourcesState.unstable || 0);
  const approved = stats.sources_total - (sourcesState.proposed || 0) - (sourcesState.suspended || 0);
  let text;
  let kind = 'ok';
  if (collector.running) {
    kind = 'busy';
    const phases = {pages: 'Сохраняю копии страниц', annotations: 'Готовлю аннотации'};
    text = phases[collector.phase]
      ? `${phases[collector.phase]}: ${collector.done}/${collector.total}`
      : `Идёт сбор: ${collector.done}/${collector.total} лент`;
  } else {
    text = stats.last_fetch_at ? `Сбор: ${fmtTime(stats.last_fetch_at)}` : 'Сбор ещё не выполнялся';
    text += ` · лент в норме ${approved - bad} из ${approved}`;
    if (bad) kind = 'warn';
    if (!stats.scheduler) text += ' · автосбор выключен';
  }
  pill.className = `pill ${kind}`;
  fill(pill, h('span', {class: 'dot'}), text);
}

async function pollStats() {
  if (!state.user) return;
  try {
    const stats = await get('/api/stats');
    updatePill(stats);
    feed.onStats(stats);
  } catch {
    /* сводка необязательна: при сбое просто ждём следующего опроса */
  }
}

// ------------------------------------------------------------------ маршруты

function route() {
  if (!state.user) return;
  const {path, params} = parseHash();
  if (!VIEWS[path] || !can(VIEWS[path].permission)) {
    navigate('feed');
    return;
  }
  for (const [key, link] of Object.entries(navLinks)) link.classList.toggle('current', key === path);
  document.title = `${VIEWS[path].title} — ${state.app.name}`;
  if (path !== currentPath) {
    if (currentPath) VIEWS[currentPath].module.unmount();
    currentPath = path;
    VIEWS[path].module.mount(viewRoot, params);
  } else {
    VIEWS[path].module.update(params);
  }
}

async function boot() {
  let me;
  try {
    me = await get('/api/auth/me');
  } catch (error) {
    fill(app, h('div', {class: 'boot'}, `Сервер недоступен: ${error.message}`));
    return;
  }
  state.app = me.app;
  state.demo = me.demo_mode;
  state.demoUsers = me.demo_users || [];
  if (!me.user) {
    state.user = null;
    renderLogin();
    return;
  }
  state.user = me.user;
  state.perms = new Set(me.permissions);
  state.meta = await get('/api/meta');
  currentPath = null;
  renderShell();
  route();
  clearInterval(statsTimer);
  statsTimer = setInterval(pollStats, 30000);
  pollStats();
}

window.addEventListener('hashchange', route);
window.addEventListener('cbm:stats', event => updatePill(event.detail));
window.addEventListener('cbm:unauthorized', () => {
  if (state.user) {
    state.user = null;
    renderLogin('Сеанс завершён. Войдите снова.');
  }
});

boot();

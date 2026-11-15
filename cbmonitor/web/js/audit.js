// Журнал аудита: кто, что и когда сделал; проверка хеш-цепочки.

import {get} from './api.js';
import {fill, fmtDateTimeSec, fmtNumber, h, icon} from './dom.js';
import {ACTION_LABELS, actionLabel, describeAudit} from './labels.js';
import {navigate, state} from './state.js';
import {toastError} from './ui.js';

const PAGE = 100;
let root = null;
let rows = [];
let total = 0;
let actions = [];
const filter = {action: '', actor: '', entity_id: ''};

export function mount(container, params) {
  root = container;
  filter.action = '';
  filter.actor = '';
  filter.entity_id = params.get('card') || '';
  rows = [];
  load(true);
}

export function update() {}

export function unmount() {
  root = null;
}

function query(offset) {
  const params = {limit: PAGE, offset};
  if (filter.action) params.action = filter.action;
  if (filter.actor) params.actor = filter.actor;
  if (filter.entity_id) {
    params.entity_type = 'event';
    params.entity_id = filter.entity_id;
  }
  return params;
}

async function load(reset) {
  try {
    const [page, chain] = await Promise.all([get('/api/audit', query(reset ? 0 : rows.length)), reset ? get('/api/audit/verify') : null]);
    if (!root) return;
    rows = reset ? page.items : rows.concat(page.items);
    total = page.total;
    actions = page.actions;
    render(chain);
  } catch (error) {
    if (root) fill(root, h('div', {class: 'page'}, h('div', {class: 'banner danger'}, icon('alert'), error.message)));
  }
}

let lastChain = null;

function objectCell(row) {
  if (row.entity_type === 'event' && row.entity_id) {
    return h('a', {href: '#', onclick: event => {
      event.preventDefault();
      navigate('feed', {card: row.entity_id});
    }}, `карточка №${row.entity_id}`);
  }
  const names = {source: 'источник', collection: 'подборка', user: 'пользователь', export: 'экспорт', system: 'система'};
  return `${names[row.entity_type] || row.entity_type}${row.entity_id ? ` №${row.entity_id}` : ''}`;
}

function render(chain) {
  if (chain) lastChain = chain;
  const c = lastChain;
  const banner = !c ? null : c.ok
    ? h('div', {class: 'banner ok'}, icon('shield'), `Цепочка журнала цела: проверено записей — ${fmtNumber(c.count)}. Каждая запись содержит хеш предыдущей, поэтому правка задним числом была бы обнаружена.`)
    : h('div', {class: 'banner danger'}, icon('alert'), `Целостность журнала нарушена на записи №${c.broken_at}: ${c.reason}`);

  const actionSelect = h('select', {class: 'input', 'aria-label': 'Действие', onchange: event => {
    filter.action = event.target.value;
    load(true);
  }}, h('option', {value: ''}, 'Все действия'), actions.map(a => h('option', {value: a}, ACTION_LABELS[a] || a)));
  actionSelect.value = filter.action;
  actionSelect.style.width = '260px';
  const actorInput = h('input', {class: 'input', placeholder: 'Пользователь', value: filter.actor, 'aria-label': 'Пользователь', onchange: event => {
    filter.actor = event.target.value.trim();
    load(true);
  }});
  actorInput.style.width = '200px';
  const cardInput = h('input', {class: 'input', type: 'number', min: 1, placeholder: '№ карточки', value: filter.entity_id, 'aria-label': 'Номер карточки', onchange: event => {
    filter.entity_id = event.target.value.trim();
    load(true);
  }});
  cardInput.style.width = '140px';

  fill(root, h('div', {class: 'page'},
    h('div', {class: 'page-head'}, h('h1', {class: 'grow'}, 'Журнал аудита'),
      h('p', null, 'Все действия пользователей с карточками, источниками, подборками и выгрузками. Записи не редактируются и не удаляются.')),
    banner,
    h('div', {class: 'toolbar'}, actionSelect, actorInput, cardInput, h('span', {class: 'muted'}, `Записей: ${fmtNumber(total)}`)),
    h('div', {class: 'table-wrap'}, h('table', {class: 'grid'},
      h('thead', null, h('tr', null, ['№', 'Время', 'Пользователь', 'Действие', 'Объект', 'Подробности', 'Хеш записи'].map(t => h('th', null, t)))),
      h('tbody', null, rows.length ? rows.map(row => h('tr', null,
        h('td', {class: 'num'}, row.id),
        h('td', {class: 'nowrap'}, fmtDateTimeSec(row.ts)),
        h('td', null, row.actor, row.role ? h('div', {class: 'sub'}, state.meta.roles[row.role] || row.role) : null),
        h('td', null, actionLabel(row.action)),
        h('td', {class: 'nowrap'}, objectCell(row)),
        h('td', null, h('div', {class: 'sub'}, describeAudit(row.action, row.payload))),
        h('td', null, h('span', {class: 'hash', title: row.hash}, `${row.hash.slice(0, 12)}…`))))
        : h('tr', null, h('td', {colspan: '7'}, h('span', {class: 'muted'}, 'Записей нет.')))))),
    rows.length < total ? h('div', {class: 'loadmore'}, h('button', {type: 'button', class: 'btn', onclick: () => load(false).catch(toastError)}, 'Показать ещё')) : null));
}

// Лента карточек: фильтры со счётчиками, хронология по дням, быстрые срезы, экспорт.

import {download, get, post} from './api.js';
import {clear, dayKey, dayLabel, fill, fmtNumber, fmtTime, h, icon, plural, tzLabel} from './dom.js';
import {can, parseHash, state, updateParams} from './state.js';
import {formDialog, menuButton, toast, toastError} from './ui.js';
import {closeCard, openCard} from './card.js';

const PAGE = 50;
const MULTI = ['priority', 'status', 'topic', 'doc_type', 'region', 'country', 'institution', 'reliability', 'language', 'followup'];
const FLAGS = [['dup', 'has_duplicates', 'Несколько источников'], ['changed', 'changed', 'Изменено источником после проверки'],
  ['prov', 'provenance_issues', 'Есть замечания к происхождению']];
const PERIODS = [['', 'Всё время'], ['24h', 'Последние 24 часа'], ['3d', 'Последние 3 дня'], ['7d', 'Последние 7 дней'],
  ['30d', 'Последние 30 дней'], ['custom', 'Свой период']];
const PERIOD_HOURS = {'24h': 24, '3d': 72, '7d': 168, '30d': 720};
const SORTS = [['', 'Сначала новые'], ['time_asc', 'Сначала старые'], ['received_desc', 'По времени получения'], ['priority', 'По приоритету']];

let els = null;
let items = [];
let total = 0;
let loadedKey = null;
let seq = 0;
let searchTimer = null;
let collectionsCache = null;
const expanded = new Set();

const groups = () => {
  const meta = state.meta;
  return [
    {key: 'priority', title: 'Приоритет', fixed: true, options: meta.priorities},
    {key: 'status', title: 'Статус проверки', fixed: true, options: meta.statuses},
    {key: 'topic', title: 'Тема', limit: 8, options: meta.topics},
    {key: 'doc_type', title: 'Тип документа', limit: 6, options: meta.doc_types},
    {key: 'region', title: 'Регион', limit: 8, options: meta.regions.map(r => ({code: r, label: r}))},
    {key: 'country', title: 'Страна', limit: 6, options: meta.countries.map(c => ({code: c.code, label: c.name}))},
    {key: 'institution', title: 'Институт', limit: 6,
      options: meta.institutions.map(i => ({code: String(i.id), label: i.short, title: `${i.name_ru} — ${i.name}`}))},
    {key: 'reliability', title: 'Надёжность источника', fixed: true,
      options: meta.reliability.map(r => ({code: r.code, label: `${r.code} — ${r.label}`}))},
    {key: 'language', title: 'Язык публикации', limit: 5,
      options: Object.entries(meta.languages).map(([code, label]) => ({code, label}))},
  ];
};

// ------------------------------------------------------------------ параметры

function localMidnight(value, addDays = 0) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || '');
  return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + addDays).toISOString() : null;
}

/** Параметры адресной строки → параметры запроса к API. */
export function apiParams(params) {
  const out = new URLSearchParams();
  for (const key of MULTI) for (const value of params.getAll(key)) out.append(key, value);
  if (params.get('q')) out.set('q', params.get('q'));
  const period = params.get('period');
  if (PERIOD_HOURS[period]) {
    out.set('from', new Date(Date.now() - PERIOD_HOURS[period] * 3600e3).toISOString());
  } else if (period === 'custom') {
    const from = localMidnight(params.get('from'));
    const to = localMidnight(params.get('to'), 1);
    if (from) out.set('from', from);
    if (to) out.set('to', to);
  }
  if (params.get('df') === 'received') out.set('date_field', 'received');
  for (const [key, apiKey] of FLAGS) if (params.get(key)) out.set(apiKey, 'true');
  if (params.get('collection')) out.set('collection', params.get('collection'));
  if (params.get('sort')) out.set('sort', params.get('sort'));
  return out;
}

function filterKey(params) {
  const copy = new URLSearchParams(params);
  copy.delete('card');
  copy.sort();
  return copy.toString();
}

function hasFilters(params) {
  const copy = new URLSearchParams(params);
  for (const key of ['card', 'sort']) copy.delete(key);
  return copy.toString() !== '';
}

function toggleValue(key, value, on) {
  updateParams(p => {
    const values = p.getAll(key).filter(v => v !== value);
    if (on) values.push(value);
    p.delete(key);
    values.forEach(v => p.append(key, v));
  });
}

// ------------------------------------------------------------------ монтирование

export function mount(container, params) {
  els = {
    filters: h('aside', {class: 'filters', 'aria-label': 'Фильтры'}),
    search: h('input', {class: 'input', type: 'search', placeholder: 'Поиск по заголовку, тексту и институту', maxlength: 200,
      'aria-label': 'Поиск', oninput: onSearch}),
    sort: h('select', {class: 'input', 'aria-label': 'Сортировка', onchange: event => updateParams(p => {
      if (event.target.value) p.set('sort', event.target.value);
      else p.delete('sort');
    })}, SORTS.map(([value, label]) => h('option', {value}, label))),
    kpis: h('div', {class: 'kpis'}),
    banner: h('div'),
    result: h('div', {class: 'result-line'}),
    list: h('div'),
    more: h('div', {class: 'loadmore'}),
  };
  els.sort.style.width = '210px';
  const tools = [
    h('button', {type: 'button', class: 'btn only-narrow', onclick: () => els.filters.classList.toggle('open')}, icon('filter'), 'Фильтры'),
    h('div', {class: 'search'}, icon('search'), els.search),
    els.sort,
  ];
  if (can('collections:write')) {
    tools.push(h('button', {type: 'button', class: 'btn', title: 'Добавить все найденные карточки в подборку', onclick: addToCollection},
      icon('plus'), 'В подборку'));
  }
  if (can('export')) {
    tools.push(menuButton([icon('download'), 'Экспорт'], [
      {label: 'Таблица CSV', hint: 'Для Excel: все поля карточек', onclick: () => exportAs('csv')},
      {label: 'Справка HTML', hint: 'Для чтения и печати', onclick: () => exportAs('html')},
      {label: 'Пакет доказательств ZIP', hint: 'Справка, таблица, сырые снимки и манифест с sha256', onclick: () => exportAs('zip')},
      {label: 'Данные JSON', hint: 'Полная структура с происхождением', onclick: () => exportAs('json')},
    ]));
  }
  fill(container, h('div', {class: 'feed-layout'}, els.filters,
    h('section', {class: 'feed'}, h('div', {class: 'feed-inner'},
      h('div', {class: 'toolbar'}, tools), els.kpis, els.banner, els.result, els.list, els.more))));
  loadedKey = null;
  update(params);
}

export function unmount() {
  els = null;
  closeCard();
}

export function update(params) {
  if (!els) return;
  const key = filterKey(params);
  if (key !== loadedKey) {
    loadedKey = key;
    if (document.activeElement !== els.search) els.search.value = params.get('q') || '';
    els.sort.value = params.get('sort') || '';
    reload();
  }
  syncCard(params.get('card'));
}

/** Сигнал от фонового опроса сводки: появились новые карточки. */
export function onStats(stats) {
  if (!els || !state.stats) return;
  const added = stats.events_total - state.stats.events_total;
  if (added > 0) {
    fill(els.banner, h('div', {class: 'banner'}, icon('refresh'),
      h('span', {class: 'grow'}, `Появились новые материалы: ${fmtNumber(added)}`),
      h('button', {type: 'button', class: 'btn small', onclick: reload}, 'Обновить ленту')));
  }
}

function onSearch(event) {
  clearTimeout(searchTimer);
  const value = event.target.value.trim();
  searchTimer = setTimeout(() => updateParams(p => {
    if (value) p.set('q', value);
    else p.delete('q');
  }, {replace: true}), 350);
}

// ------------------------------------------------------------------ загрузка

async function reload() {
  if (!els) return;
  const my = ++seq;
  const {params} = parseHash();
  const query = apiParams(params);
  const page = new URLSearchParams(query);
  page.set('limit', PAGE);
  try {
    const [list, facets, stats] = await Promise.all([get('/api/events', page), get('/api/events/facets', query), get('/api/stats')]);
    if (my !== seq || !els) return;  // ответ на устаревший запрос
    items = list.items;
    total = list.total;
    state.stats = stats;
    window.dispatchEvent(new CustomEvent('cbm:stats', {detail: stats}));
    clear(els.banner);
    renderFilters(params, facets);
    renderKpis(params, stats);
    renderList(params);
    els.list.parentElement.parentElement.scrollTop = 0;
  } catch (error) {
    if (my !== seq || !els) return;
    fill(els.list, h('div', {class: 'banner danger'}, icon('alert'), error.message));
  }
}

async function loadMore() {
  const my = seq;
  const {params} = parseHash();
  const page = apiParams(params);
  page.set('limit', PAGE);
  page.set('offset', items.length);
  try {
    const list = await get('/api/events', page);
    if (my !== seq || !els) return;
    const known = new Set(items.map(c => c.id));
    items = items.concat(list.items.filter(c => !known.has(c.id)));
    total = list.total;
    renderList(params);
  } catch (error) {
    toastError(error);
  }
}

// ------------------------------------------------------------------ фильтры

function checkbox(label, checked, onchange, count, title) {
  const input = h('input', {type: 'checkbox', checked, onchange: event => onchange(event.target.checked)});
  return h('label', {class: `check${count === 0 && !checked ? ' zero' : ''}`, title}, input, h('span', {class: 'grow'}, label),
    count === undefined ? null : h('span', {class: 'count'}, fmtNumber(count)));
}

function renderGroup(group, params, facets) {
  const selected = new Set(params.getAll(group.key));
  const counts = facets[group.key] || {};
  let options = group.options.map(o => ({...o, count: counts[o.code] || 0}));
  if (!group.fixed) {
    options = options.filter(o => o.count > 0 || selected.has(o.code));
    options.sort((a, b) => Number(selected.has(b.code)) - Number(selected.has(a.code)) || b.count - a.count || a.label.localeCompare(b.label, 'ru'));
  }
  if (!options.length) return null;
  const limit = group.limit && !expanded.has(group.key) ? Math.max(group.limit, selected.size) : options.length;
  const body = options.slice(0, limit).map(o =>
    checkbox(o.label, selected.has(o.code), on => toggleValue(group.key, o.code, on), o.count, o.title));
  if (group.limit && options.length > group.limit) {
    body.push(h('button', {type: 'button', class: 'link-btn more', onclick: () => {
      if (expanded.has(group.key)) expanded.delete(group.key);
      else expanded.add(group.key);
      renderFilters(parseHash().params, facets);
    }}, expanded.has(group.key) ? 'Свернуть' : `Показать все (${options.length})`));
  }
  return h('div', {class: 'filter-group'}, h('h3', null, group.title), body);
}

function renderPeriod(params) {
  const period = params.get('period') || '';
  const select = h('select', {class: 'input', 'aria-label': 'Период', onchange: event => updateParams(p => {
    p.delete('from');
    p.delete('to');
    if (event.target.value) p.set('period', event.target.value);
    else p.delete('period');
  })}, PERIODS.map(([value, label]) => h('option', {value}, label)));
  select.value = period;
  const body = [select];
  if (period === 'custom') {
    const dateInput = key => h('input', {class: 'input', type: 'date', value: params.get(key) || '', 'aria-label': key === 'from' ? 'С даты' : 'По дату',
      onchange: event => updateParams(p => {
        if (event.target.value) p.set(key, event.target.value);
        else p.delete(key);
      })});
    body.push(h('div', {class: 'period-row'}, dateInput('from'), dateInput('to')));
  }
  const received = params.get('df') === 'received';
  const basis = (label, on, value) => h('button', {type: 'button', class: on ? 'on' : '', onclick: () => updateParams(p => {
    if (value) p.set('df', value);
    else p.delete('df');
  })}, label);
  body.push(h('div', {class: 'seg', role: 'group', 'aria-label': 'Какая дата учитывается'},
    basis('по публикации', !received, ''), basis('по получению', received, 'received')));
  body[body.length - 1].style.marginTop = '8px';
  return h('div', {class: 'filter-group'}, h('h3', null, 'Период'), body);
}

function renderFilters(params, facets) {
  const head = h('div', {class: 'filter-head'}, h('h2', null, 'Фильтры'),
    hasFilters(params) ? h('button', {type: 'button', class: 'link-btn', onclick: () => updateParams(p => {
      for (const key of [...p.keys()]) if (key !== 'sort') p.delete(key);
    })}, 'Сбросить') : null);
  const flagBoxes = FLAGS.map(([key, , label]) => checkbox(label, Boolean(params.get(key)), on => updateParams(p => {
    if (on) p.set(key, '1');
    else p.delete(key);
  })));
  const parts = [head, renderPeriod(params), ...groups().map(g => renderGroup(g, params, facets)),
    h('div', {class: 'filter-group'}, h('h3', null, 'Состояние карточки'), flagBoxes)];
  if (can('followup:read') && state.meta.followup_states) {
    const selected = new Set(params.getAll('followup'));
    parts.push(h('div', {class: 'filter-group'}, h('h3', null, 'Дальнейшее рассмотрение'),
      state.meta.followup_states.filter(s => s.code !== 'none').map(s =>
        checkbox(s.label, selected.has(s.code), on => toggleValue('followup', s.code, on)))));
  }
  fill(els.filters, parts);
}

// ------------------------------------------------------------------ быстрые срезы

function renderKpis(params, stats) {
  const only = (key, values) => {
    const current = params.getAll(key);
    return current.length === values.length && values.every(v => current.includes(v));
  };
  const tile = (value, label, on, apply, alert) => h('button', {type: 'button', class: `kpi${on ? ' on' : ''}${alert && value ? ' alert' : ''}`,
    'aria-pressed': String(on), onclick: () => updateParams(p => apply(p, on))}, h('b', null, fmtNumber(value)), h('span', null, label));
  const unreviewed = only('status', ['new']) && !params.getAll('priority').length;
  const highNew = only('status', ['new']) && only('priority', ['high']);
  fill(els.kpis,
    tile(stats.unreviewed, 'Не проверено', unreviewed, (p, on) => {
      p.delete('status');
      p.delete('priority');
      if (!on) p.append('status', 'new');
    }),
    tile(stats.high_unreviewed, 'Высокий приоритет без проверки', highNew, (p, on) => {
      p.delete('status');
      p.delete('priority');
      if (!on) {
        p.append('status', 'new');
        p.append('priority', 'high');
      }
    }, true),
    tile(stats.last_24h, 'Публикаций за 24 часа', params.get('period') === '24h', (p, on) => {
      p.delete('from');
      p.delete('to');
      if (on) p.delete('period');
      else p.set('period', '24h');
    }),
    tile(stats.changed_after_review, 'Изменено источником после проверки', Boolean(params.get('changed')), (p, on) => {
      if (on) p.delete('changed');
      else p.set('changed', '1');
    }, true));
}

// ------------------------------------------------------------------ список

function whenCell(card) {
  if (card.published_precision === 'datetime') return h('div', {class: 'when'}, fmtTime(card.event_time));
  if (card.published_precision === 'date') {
    const title = card.published_basis === 'inferred_year'
      ? 'Источник указал только день и месяц; год определён по дате получения'
      : 'Источник указал только дату публикации';
    return h('div', {class: 'when', title}, h('span', {class: 'faint'}, '—'), h('small', null, 'только дата'));
  }
  return h('div', {class: 'when', title: 'Источник не указал дату; показано время получения'}, fmtTime(card.first_seen_at), h('small', null, 'получено'));
}

export function cardNode(card, selected) {
  const inst = card.institution;
  const review = card.review;
  const tier = h('span', {class: `tier ${card.reliability.class}${card.reliability.flags ? ' flagged' : ''}`,
    title: `Надёжность: ${card.reliability.label}${card.reliability.flags ? `. Замечаний к происхождению: ${card.reliability.flags}` : ''}`},
    card.reliability.class);
  const metaRight = [tier, h('span', {class: 'lang', title: 'Язык публикации'}, (card.languages || [card.language]).join(' · '))];
  if (card.item_count > 1) {
    metaRight.push(h('span', {class: 'badge outline', title: `Материалов: ${card.item_count}, источников: ${card.source_count}`}, icon('layers'), `×${card.item_count}`));
  }
  const topics = card.topics.slice(0, 3).map(t => h('span', {class: 'badge topic', title: t.label}, t.short));
  if (card.topics.length > 3) topics.push(h('span', {class: 'badge', title: card.topics.slice(3).map(t => t.label).join(', ')}, `+${card.topics.length - 3}`));
  const right = [];
  if (review.changed_after_review) right.push(h('span', {class: 'badge warn', title: 'После проверки источник изменил материал или появился новый источник'}, icon('alert'), 'изменено'));
  if (card.followup && card.followup.state !== 'none') right.push(h('span', {class: 'badge info'}, icon('flag'), card.followup.label));
  right.push(h('span', {class: `badge ${card.priority.level}${card.priority.origin === 'analyst' ? ' manual' : ''}`,
    title: card.priority.origin === 'analyst' ? 'Приоритет установлен аналитиком' : `Автоматическая оценка: ${card.priority.score} баллов`},
  h('span', {class: 'dot'}), card.priority.label));
  right.push(h('span', {class: `badge ${review.status}`}, review.label));

  const open = () => updateParams(p => p.set('card', card.id));
  return h('article', {class: `card p-${card.priority.level} ${review.status}${selected ? ' selected' : ''}`, tabindex: '0', role: 'button',
    dataset: {id: card.id}, 'aria-label': card.title, onclick: open, onkeydown: event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        open();
      }
    }},
  h('div', {class: 'stripe'}), whenCell(card),
  h('div', {class: 'body'},
    h('div', {class: 'meta'}, h('span', {class: 'inst', title: inst.name_ru}, inst.short), h('span', null, inst.country), h('span', null, '·'),
      h('span', null, card.doc_type.short), h('span', {class: 'right'}, metaRight)),
    h('h4', null, card.title),
    card.title_ru ? h('div', {class: 'ru', title: 'Перевод выполнен ИИ и требует проверки'}, card.title_ru) : null,
    card.excerpt ? h('div', {class: 'excerpt'}, card.excerpt) : null,
    h('div', {class: 'tags'}, topics, h('span', {class: 'right'}, right)),
    review.last_comment ? h('div', {class: 'comment'}, h('b', null, `${review.last_comment.by}: `), review.last_comment.body.slice(0, 220)) : null));
}

function renderList(params) {
  if (!els) return;
  const selected = params.get('card');
  const shown = `${fmtNumber(total)} ${plural(total, 'карточка', 'карточки', 'карточек')}`;
  const line = [h('span', null, hasFilters(params) ? `Найдено: ${shown}` : `Всего в ленте: ${shown}`)];
  if (params.get('collection')) line.push(collectionChip(params.get('collection')));
  line.push(h('span', {class: 'grow'}), h('span', {title: 'Время в ленте показано в часовом поясе вашего браузера'}, `время: ${tzLabel()}`));
  fill(els.result, line);

  clear(els.list);
  if (!items.length) {
    els.list.append(h('div', {class: 'empty'}, h('b', null, hasFilters(params) ? 'Под условия фильтра ничего не попало' : 'Лента пока пуста'),
      hasFilters(params) ? 'Ослабьте условия или сбросьте фильтры.' : 'Материалы появятся после первого сбора. Состояние лент — в разделе «Источники».'));
    clear(els.more);
    return;
  }
  let lastDay = null;
  for (const card of items) {
    const key = dayKey(card.event_time);
    if (key !== lastDay) {
      lastDay = key;
      els.list.append(h('div', {class: 'day'}, dayLabel(card.event_time)));
    }
    els.list.append(cardNode(card, String(card.id) === selected));
  }
  fill(els.more, items.length < total
    ? h('button', {type: 'button', class: 'btn', onclick: loadMore}, `Показать ещё (осталось ${fmtNumber(total - items.length)})`)
    : null);
}

function collectionChip(id) {
  const chip = h('span', {class: 'chip'}, `Подборка №${id}`, h('button', {type: 'button', title: 'Снять фильтр по подборке', 'aria-label': 'Снять фильтр по подборке',
    onclick: () => updateParams(p => p.delete('collection'))}, '×'));
  if (can('collections:write')) {
    loadCollections().then(list => {
      const found = list.find(c => String(c.id) === String(id));
      if (found) chip.firstChild.textContent = `Подборка: ${found.name}`;
    }).catch(() => {});
  }
  return chip;
}

async function loadCollections(force = false) {
  if (!collectionsCache || force) collectionsCache = (await get('/api/collections')).items;
  return collectionsCache;
}

// ------------------------------------------------------------------ карточка

function syncCard(id) {
  if (!els) return;
  for (const node of els.list.querySelectorAll('.card.selected')) node.classList.remove('selected');
  if (!id) {
    closeCard();
    return;
  }
  els.list.querySelector(`.card[data-id="${CSS.escape(id)}"]`)?.classList.add('selected');
  openCard(id, {
    onClose: () => updateParams(p => p.delete('card')),
    onChange: (detail, options = {}) => {
      if (options.reload) {
        reload();
        return;
      }
      const index = items.findIndex(c => c.id === detail.id);
      if (index >= 0) {
        items[index] = detail;
        const old = els.list.querySelector(`.card[data-id="${detail.id}"]`);
        if (old) old.replaceWith(cardNode(detail, true));
      }
      get('/api/stats').then(stats => {
        state.stats = stats;
        if (els) renderKpis(parseHash().params, stats);
        window.dispatchEvent(new CustomEvent('cbm:stats', {detail: stats}));
      }).catch(() => {});
    },
  });
}

// ------------------------------------------------------------------ экспорт и подборки

async function exportAs(format) {
  const query = apiParams(parseHash().params);
  query.set('format', format);
  try {
    toast('Готовлю файл…');
    const name = await download('/api/export', query);
    toast(`Файл сохранён: ${name}`, 'ok');
  } catch (error) {
    toastError(error);
  }
}

async function allIds() {
  const ids = [];
  const query = apiParams(parseHash().params);
  query.set('limit', 200);
  while (ids.length < total) {
    query.set('offset', ids.length);
    const page = await get('/api/events', query);
    if (!page.items.length) break;
    ids.push(...page.items.map(c => c.id));
  }
  return ids;
}

async function addToCollection() {
  if (!total) {
    toast('В ленте нет карточек для добавления');
    return;
  }
  if (total > 2000) {
    toast('Найдено больше 2000 карточек — сузьте условия фильтра', 'error');
    return;
  }
  try {
    const collections = await loadCollections(true);
    const values = await formDialog({
      title: 'Добавить найденное в подборку',
      description: `Все карточки, отобранные текущим фильтром (${fmtNumber(total)}), будут добавлены в подборку.`,
      fields: [
        {name: 'target', label: 'Подборка', type: 'select', options: [
          ...collections.map(c => ({value: String(c.id), label: `${c.name} (${c.count})`})), {value: 'new', label: 'Новая подборка…'}]},
        {name: 'name', label: 'Название новой подборки', placeholder: 'Например: Доклад за неделю', maxlength: 200},
      ],
      submitLabel: 'Добавить',
    });
    if (!values) return;
    let id = values.target;
    if (id === 'new') {
      if (!values.name) {
        toast('Укажите название новой подборки', 'error');
        return;
      }
      id = (await post('/api/collections', {name: values.name})).id;
    }
    const result = await post(`/api/collections/${id}/events`, {event_ids: await allIds()});
    collectionsCache = null;
    toast(`Добавлено карточек: ${result.added}`, 'ok');
  } catch (error) {
    toastError(error);
  }
}

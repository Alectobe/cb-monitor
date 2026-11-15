// Реестр источников и мониторинг лент: статус утверждения, состояние опроса, журнал обращений.

import {get, patch, post} from './api.js';
import {extLink, fill, fmtBytes, fmtDateTimeSec, fmtNumber, h, icon, relTime} from './dom.js';
import {can, state} from './state.js';
import {copyButton, formDialog, infoDialog, toast, toastError} from './ui.js';

const HEALTH = {
  ok: ['ok', 'Работает'],
  pending: ['', 'Ждёт первого опроса'],
  unstable: ['warn', 'Последняя попытка неудачна'],
  failing: ['danger', 'Не отвечает'],
  blocked: ['danger', 'Отклоняет запросы'],
  quiet: ['warn', 'Давно нет новых материалов'],
  proposed: ['info', 'Ждёт утверждения'],
  suspended: ['', 'Приостановлен'],
};
const OUTCOMES = {ok: 'получено', not_modified: 'без изменений (304)', unchanged: 'без изменений', blocked: 'отклонено источником', error: 'ошибка'};

let root = null;
let rows = [];
let pollTimer = null;
const openLogs = new Map();

export function mount(container) {
  root = container;
  load();
}

export function update() {}

export function unmount() {
  root = null;
  clearTimeout(pollTimer);
  openLogs.clear();
}

async function load() {
  try {
    rows = (await get('/api/sources')).items;
    if (root) render();
  } catch (error) {
    if (root) fill(root, h('div', {class: 'page'}, h('div', {class: 'banner danger'}, icon('alert'), error.message)));
  }
}

function render() {
  const count = code => rows.filter(r => r.health === code).length;
  const approved = rows.filter(r => r.status === 'approved').length;
  const buttons = [];
  if (can('collect:run')) buttons.push(h('button', {type: 'button', class: 'btn', onclick: () => collect(null)}, icon('refresh'), 'Собрать сейчас'));
  if (can('sources:manage')) buttons.push(h('button', {type: 'button', class: 'btn primary', onclick: () => editSource(null)}, icon('plus'), 'Предложить источник'));

  const body = [];
  let group = null;
  for (const row of rows) {
    const key = `${row.institution.region} · ${row.institution.country}`;
    if (key !== group) {
      group = key;
      body.push(h('tr', {class: 'group'}, h('td', {colspan: '8'}, key)));
    }
    body.push(sourceRow(row));
    if (openLogs.has(row.id)) body.push(logRow(row));
  }

  fill(root, h('div', {class: 'page'},
    h('div', {class: 'page-head'}, h('h1', {class: 'grow'}, 'Реестр источников'), buttons,
      h('p', null, 'Опрашиваются только утверждённые источники. Новый источник предлагает администратор, утверждает руководитель. ',
        'Изменение адреса, класса надёжности или происхождения возвращает источник на утверждение.')),
    h('div', {class: 'tiles'},
      tile(approved, 'утверждено'), tile(count('ok'), 'работают'), tile(count('unstable') + count('failing'), 'со сбоями'),
      tile(count('blocked'), 'отклоняют запросы'), tile(count('quiet'), 'давно без новых'), tile(count('proposed'), 'ждут утверждения')),
    h('div', {class: 'table-wrap'}, h('table', {class: 'grid'},
      h('thead', null, h('tr', null, ['Институт', 'Лента', 'Класс', 'Состояние', 'Последний опрос', 'Новый материал', 'Материалов', ''].map(t => h('th', null, t)))),
      h('tbody', null, body)))));
}

const tile = (value, label) => h('div', {class: 'tile'}, h('b', null, fmtNumber(value)), h('span', null, label));

function sourceRow(row) {
  const [kind, label] = HEALTH[row.health] || ['', row.health];
  const actions = [h('button', {type: 'button', class: 'btn small ghost', onclick: () => toggleLog(row)}, openLogs.has(row.id) ? 'Скрыть журнал' : 'Журнал')];
  if (can('sources:manage') || can('sources:approve')) actions.push(smallAction('Проверить разбор', () => preview(row)));
  if (can('collect:run') && row.status === 'approved') actions.push(smallAction('Опросить', () => collect([row.id])));
  if (can('sources:manage')) actions.push(smallAction('Изменить', () => editSource(row)));
  if (can('sources:approve') && row.status !== 'approved') actions.push(smallAction('Утвердить', () => approve(row), 'primary'));
  if ((can('sources:approve') || can('sources:manage')) && row.status !== 'suspended') actions.push(smallAction('Приостановить', () => suspend(row), 'danger'));

  const stateCell = [h('span', {class: `badge ${kind}`}, label)];
  if (row.health_text && row.health_text !== label) stateCell.push(h('div', {class: 'sub'}, row.health_text));
  if (row.last_error && ['unstable', 'failing', 'blocked'].includes(row.health)) stateCell.push(h('div', {class: 'sub'}, row.last_error));
  if (row.status === 'approved' && row.approved_by) stateCell.push(h('div', {class: 'sub', title: `Утверждён ${fmtDateTimeSec(row.approved_at)}`}, `утвердил: ${row.approved_by}`));
  if (row.status !== 'approved' && row.status_note) stateCell.push(h('div', {class: 'sub'}, row.status_note));

  return h('tr', null,
    h('td', null, h('b', null, row.institution.short), h('div', {class: 'sub'}, row.institution.kind_label)),
    h('td', null, row.name, row.origin === 'aggregator' ? [' ', h('span', {class: 'badge warn'}, 'агрегатор')] : null,
      row.kind === 'html' ? [' ', h('span', {class: 'badge info', title: 'Ленты нет: разбирается страница со списком публикаций'}, 'HTML-страница')] : null,
      h('div', {class: 'sub'}, extLink(row.url, row.url)), row.note ? h('div', {class: 'sub'}, row.note) : null),
    h('td', null, h('span', {class: `tier ${row.tier}`, title: row.tier_label}, row.tier)),
    h('td', null, stateCell),
    h('td', {class: 'nowrap'}, row.last_fetch_at ? relTime(row.last_fetch_at) : '—',
      h('div', {class: 'sub'}, `каждые ${row.poll_minutes} мин${row.last_http_status ? ` · HTTP ${row.last_http_status}` : ''}`)),
    h('td', {class: 'nowrap'}, row.last_new_item_at ? relTime(row.last_new_item_at) : '—'),
    h('td', {class: 'num'}, fmtNumber(row.items_total)),
    h('td', {class: 'actions'}, actions));
}

const smallAction = (label, onclick, extra = '') => h('button', {type: 'button', class: `btn small ${extra}`, onclick}, label);

// ------------------------------------------------------------------ журнал обращений

async function toggleLog(row) {
  if (openLogs.has(row.id)) {
    openLogs.delete(row.id);
    render();
    return;
  }
  try {
    openLogs.set(row.id, (await get(`/api/sources/${row.id}/fetches`, {limit: 30})).items);
    render();
  } catch (error) {
    toastError(error);
  }
}

function logRow(row) {
  const fetches = openLogs.get(row.id) || [];
  if (!fetches.length) return h('tr', {class: 'expand'}, h('td', {colspan: '8'}, h('span', {class: 'muted'}, 'Обращений к источнику ещё не было.')));
  return h('tr', {class: 'expand'}, h('td', {colspan: '8'}, h('table', {class: 'grid'},
    h('thead', null, h('tr', null, ['Время', 'Результат', 'HTTP', 'Длительность', 'Размер', 'Записей', 'Новых', 'Изменено', 'Снимок', 'Замечание'].map(t => h('th', null, t)))),
    h('tbody', null, fetches.map(f => h('tr', null,
      h('td', {class: 'nowrap'}, fmtDateTimeSec(f.started_at)),
      h('td', null, h('span', {class: `badge ${f.outcome === 'ok' ? 'ok' : ['error', 'blocked'].includes(f.outcome) ? 'danger' : ''}`}, OUTCOMES[f.outcome] || f.outcome)),
      h('td', null, f.http_status ?? '—'), h('td', {class: 'num'}, `${f.duration_ms} мс`), h('td', {class: 'num'}, f.bytes ? fmtBytes(f.bytes) : '—'),
      h('td', {class: 'num'}, f.items_seen), h('td', {class: 'num'}, f.items_new), h('td', {class: 'num'}, f.items_updated),
      h('td', null, f.snapshot_id ? h('a', {href: `/api/snapshots/${f.snapshot_id}/raw`, download: '', title: f.sha256}, icon('download'), ' скачать') : h('span', {class: 'faint'}, 'не сохранялся')),
      h('td', {class: 'sub'}, f.error || f.warning || (f.items_skipped_old ? `пропущено старых: ${f.items_skipped_old}` : ''))))))));
}

// ------------------------------------------------------------------ действия

async function collect(sourceIds) {
  try {
    await post('/api/collect', {source_ids: sourceIds});
    toast(sourceIds ? 'Опрос источника запущен' : 'Сбор по всем утверждённым источникам запущен');
    waitCollect();
  } catch (error) {
    toastError(error);
  }
}

function waitCollect() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    if (!root) return;
    try {
      const status = await get('/api/collect/status');
      if (status.running) {
        waitCollect();
        return;
      }
      const last = status.last || {};
      toast(`Сбор завершён: новых материалов ${last.items_new ?? 0}, ошибок ${(last.error ?? 0) + (last.blocked ?? 0)}`, 'ok');
      openLogs.clear();
      load();
    } catch {
      /* статус недоступен — повторим при следующем действии */
    }
  }, 1500);
}

async function approve(row) {
  const values = await formDialog({title: 'Утвердить источник', description: `${row.institution.short} — ${row.name}. После утверждения источник начнёт опрашиваться каждые ${row.poll_minutes} мин.`,
    fields: [{name: 'note', label: 'Примечание (необязательно)', type: 'textarea'}], submitLabel: 'Утвердить'});
  if (!values) return;
  try {
    await post(`/api/sources/${row.id}/approve`, {note: values.note || null});
    toast('Источник утверждён', 'ok');
    load();
  } catch (error) {
    toastError(error);
  }
}

async function suspend(row) {
  const values = await formDialog({title: 'Приостановить источник', description: `${row.institution.short} — ${row.name}. Опрос прекратится, собранные материалы останутся.`,
    fields: [{name: 'note', label: 'Причина', type: 'textarea', required: true}], submitLabel: 'Приостановить', danger: true});
  if (!values) return;
  try {
    await post(`/api/sources/${row.id}/suspend`, {note: values.note});
    toast('Источник приостановлен', 'ok');
    load();
  } catch (error) {
    toastError(error);
  }
}

const RULES_EXAMPLE = '{"item": "div.news-item", "link": "h3 a", "date": "time", "date_attr": "datetime"}';

/** Диалог источника. draft — введённые ранее значения: при ошибке форма открывается заново с ними. */
async function editSource(row, draft = null) {
  const docTypes = [{value: '', label: '— не задан —'}, ...state.meta.doc_types.map(t => ({value: t.code, label: t.label}))];
  const current = draft || {
    ...row, language: row?.language || '', doc_type: row?.doc_type || '', doc_type_default: row?.doc_type_default || '',
    note: row?.note || '', kind: row?.kind || 'rss',
    parser_config: row?.parser_config ? JSON.stringify(row.parser_config, null, 2) : '',
  };
  const fields = [];
  if (!row) {
    fields.push({name: 'institution_id', label: 'Институт', type: 'select', value: current.institution_id,
      options: state.meta.institutions.map(i => ({value: String(i.id), label: `${i.short} — ${i.name_ru}`}))});
    fields.push({name: 'key', label: 'Ключ источника', required: true, value: current.key, placeholder: 'например: jp-boj-speeches', maxlength: 90});
  }
  fields.push(
    {name: 'name', label: 'Название', required: true, value: current.name, maxlength: 200},
    {name: 'kind', label: 'Вид источника', type: 'select', value: current.kind, options: [
      {value: 'rss', label: 'Лента RSS/Atom'}, {value: 'html', label: 'HTML-страница со списком публикаций (ленты нет)'}]},
    {name: 'url', label: 'Адрес ленты или страницы', required: true, value: current.url, placeholder: 'https://…', maxlength: 1000},
    {name: 'parser_config', label: 'Правила разбора страницы (JSON; только для HTML-страницы)', type: 'textarea', mono: true, rows: 5,
      value: current.parser_config, placeholder: RULES_EXAMPLE, maxlength: 4000},
    {name: 'language', label: 'Язык (код)', value: current.language, placeholder: 'en', maxlength: 3},
    {name: 'doc_type', label: 'Все материалы источника — одного типа', type: 'select', options: docTypes, value: current.doc_type},
    {name: 'doc_type_default', label: 'Тип по умолчанию, если правила не сработали', type: 'select', options: docTypes, value: current.doc_type_default},
    {name: 'tier', label: 'Класс надёжности', type: 'select', value: current.tier || 'A', options: state.meta.reliability.map(r => ({value: r.code, label: `${r.code} — ${r.label}`}))},
    {name: 'origin', label: 'Происхождение', type: 'select', value: current.origin || 'primary', options: [{value: 'primary', label: 'Первоисточник'}, {value: 'aggregator', label: 'Агрегатор (перепубликация)'}]},
    {name: 'poll_minutes', label: 'Интервал опроса, минут', type: 'number', value: current.poll_minutes || 30, min: 5, max: 1440, required: true},
    {name: 'note', label: 'Примечание', type: 'textarea', value: current.note});
  const values = await formDialog({title: row ? 'Параметры источника' : 'Предложить источник',
    description: row
      ? 'Смена адреса, класса или происхождения вернёт источник на утверждение. Правила разбора после сохранения проверьте кнопкой «Проверить разбор».'
      : 'Источник получит статус «Предложен» и начнёт опрашиваться после утверждения руководителем. До утверждения его можно проверить кнопкой «Проверить разбор».',
    fields, submitLabel: row ? 'Сохранить' : 'Предложить'});
  if (!values) return;

  const retry = message => {
    toast(message, 'error');
    editSource(row, values);
  };
  let parserConfig = null;
  if (values.kind === 'html') {
    try {
      parserConfig = JSON.parse(values.parser_config || '');
    } catch {
      retry('Правила разбора: это не JSON. Пример: ' + RULES_EXAMPLE);
      return;
    }
  }
  const payload = {
    name: values.name, url: values.url, kind: values.kind, parser_config: parserConfig,
    language: values.language || null, doc_type: values.doc_type || null, doc_type_default: values.doc_type_default || null,
    tier: values.tier, origin: values.origin, poll_minutes: Number(values.poll_minutes), note: values.note || null,
  };
  try {
    if (row) await patch(`/api/sources/${row.id}`, payload);
    else await post('/api/sources', {...payload, key: values.key, institution_id: Number(values.institution_id)});
    toast(row ? 'Параметры сохранены' : 'Источник предложен и ждёт утверждения', 'ok');
    load();
  } catch (error) {
    retry(error.message);
  }
}

// ------------------------------------------------------------------ пробный разбор

async function preview(row) {
  toast('Запрашиваю источник…');
  let result;
  try {
    result = await post(`/api/sources/${row.id}/preview`);
  } catch (error) {
    toastError(error);
    return;
  }
  const parts = [];
  if (result.ok) {
    parts.push(h('div', {class: 'banner ok'}, icon('check'),
      `Разбор выполнен: записей — ${result.count}. Ниже первые ${result.entries.length}; в базу ничего не записано.`));
  } else {
    parts.push(h('div', {class: 'banner danger'}, icon('alert'), result.error || `Источник не ответил${result.http_status ? ` (HTTP ${result.http_status})` : ''}`));
  }
  if (result.warning) parts.push(h('div', {class: 'banner warn'}, icon('info'), result.warning));
  if (result.entries.length) {
    parts.push(h('div', {class: 'table-wrap'}, h('table', {class: 'grid'},
      h('thead', null, h('tr', null, ['Дата', 'Заголовок и ссылка'].map(t => h('th', null, t)))),
      h('tbody', null, result.entries.map(e => h('tr', null,
        h('td', {class: 'nowrap'}, e.published_local ? e.published_local.replace('T', ' ') : h('span', {class: 'badge warn'}, 'не распознана'),
          e.published_raw && e.published_raw !== e.published_local ? h('div', {class: 'sub'}, e.published_raw) : null,
          e.published_basis === 'inferred_year' ? h('div', {class: 'sub'}, 'год — по дате получения') : null),
        h('td', null, e.title, h('div', {class: 'sub'}, e.url ? extLink(e.url, e.url) : 'ссылка не найдена',
          e.url && !e.host_ok ? [' ', h('span', {class: 'badge warn'}, 'вне официального домена')] : null))))))));
  }
  if (result.suggestions.length) {
    parts.push(h('p', {class: 'muted'}, 'Похожие на списки публикаций группы ссылок на странице — подсказка для поля item:'),
      h('div', {class: 'stack'}, result.suggestions.map(s => h('div', {class: 'item-box'},
        h('div', {class: 'row'}, h('code', {class: 'grow'}, `{"item": "${s.item}"}`), copyButton(`{"item": "${s.item}"}`),
          h('span', {class: 'badge'}, `ссылок: ${s.count}`), s.has_dates ? h('span', {class: 'badge ok'}, 'есть даты') : null),
        h('div', {class: 'sub'}, s.samples.join(' · '))))));
  }
  await infoDialog(`Проверка разбора: ${row.institution.short} — ${row.name}`, h('div', {class: 'stack'}, parts), {wide: true});
}

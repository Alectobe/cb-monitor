// Панель карточки: проверка, сохранённый фрагмент, основания классификации, происхождение, история.

import {del, get, post} from './api.js';
import {extLink, fill, fmtBytes, fmtDateTime, fmtDateTimeSec, fmtDuration, fmtStatedDate, h, highlight, icon, tzLabel} from './dom.js';
import {actionLabel, describeAudit} from './labels.js';
import {can, state, updateParams} from './state.js';
import {confirmDialog, copyButton, formDialog, toast, toastError} from './ui.js';

let drawer = null;
let body = null;
let currentId = null;
let callbacks = {};
let seq = 0;

export function openCard(id, cbs) {
  callbacks = cbs || {};
  if (!drawer) {
    body = h('div', {class: 'drawer-body'});
    drawer = h('aside', {class: 'drawer', 'aria-label': 'Карточка материала'},
      h('div', {class: 'drawer-head'}, h('span', {class: 'muted grow', id: 'drawer-title'}, 'Карточка'),
        h('button', {type: 'button', class: 'btn ghost', title: 'Закрыть (Esc)', 'aria-label': 'Закрыть карточку', onclick: requestClose}, icon('close'))),
      body);
    document.body.append(drawer);
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && drawer.classList.contains('open') && !document.querySelector('dialog[open]')) requestClose();
    });
  }
  drawer.classList.add('open');
  document.body.classList.add('drawer-open');
  if (String(id) === String(currentId)) return;
  currentId = id;
  load();
}

export function closeCard() {
  if (drawer) drawer.classList.remove('open');
  document.body.classList.remove('drawer-open');
  currentId = null;
  seq += 1;
}

function requestClose() {
  if (callbacks.onClose) callbacks.onClose();
  else closeCard();
}

async function load() {
  const my = ++seq;
  fill(body, h('p', {class: 'muted'}, 'Загрузка…'));
  try {
    const detail = await get(`/api/events/${currentId}`);
    if (my === seq) render(detail);
  } catch (error) {
    if (my === seq) fill(body, h('div', {class: 'banner danger'}, icon('alert'), error.message));
  }
}

/** Выполняет действие; при успехе перерисовывает карточку и сообщает ленте. */
async function act(request, {reload = false, message} = {}) {
  try {
    const detail = await request();
    if (detail && detail.id !== undefined && detail.items) {
      render(detail);
      callbacks.onChange?.(detail, {reload});
    }
    if (message) toast(message, 'ok');
    return detail;
  } catch (error) {
    toastError(error);
    return null;
  }
}

const url = suffix => `/api/events/${currentId}${suffix}`;
const section = (title, right, ...children) => h('section', {class: 'section'},
  h('h3', null, title, right ? h('span', {class: 'right'}, right) : null), children);
const smallButton = (label, onclick, extra = '') => h('button', {type: 'button', class: `btn small ${extra}`, onclick}, label);

// ------------------------------------------------------------------ отрисовка

function render(d) {
  document.getElementById('drawer-title').textContent = `Карточка №${d.id}`;
  const parts = [head(d), annotationSection(d), reviewSection(d), fragmentSection(d), classificationSection(d), originSection(d)];
  if (d.followup) parts.push(followupSection(d));
  if (can('collections:write')) parts.push(collectionsSection(d));
  if (d.related && d.related.length) parts.push(relatedSection(d));
  if (d.history) parts.push(historySection(d));
  fill(body, parts);
  body.scrollTop = 0;
}

function publishedText(d, primary) {
  if (!d.published_at) return 'Источник не указал дату публикации';
  if (d.published_basis === 'inferred_year' || (primary && primary.published_basis === 'inferred_year')) {
    return `${fmtStatedDate(d.published_local)} — источник указал только день и месяц, год определён по дате получения`;
  }
  if (d.published_precision === 'date') return `${fmtStatedDate(d.published_local)} — источник указал только дату`;
  return `${fmtDateTime(d.published_at)} (${tzLabel()})`;
}

function head(d) {
  const inst = d.institution;
  const primary = d.items.find(i => i.is_primary) || d.items[0];
  let received = fmtDateTimeSec(d.first_seen_at);
  if (d.latency_seconds !== null && d.latency_seconds !== undefined) received += ` — через ${fmtDuration(d.latency_seconds)} после публикации`;
  else if (primary && primary.is_backfill) received += ' — при первичном наполнении ленты';
  const rows = [
    ['Опубликовано', [publishedText(d, primary), d.published_precision === 'datetime' && d.published_local
      ? h('div', {class: 'basis'}, `по часам источника: ${d.published_local.replace('T', ' ')}`) : null]],
    ['Получено системой', received],
    ['Институт', [`${inst.name_ru}`, h('div', {class: 'basis'}, `${inst.name} · ${inst.country} · ${inst.region} · ${inst.kind_label}`)]],
    ['Язык', (d.languages || []).map(code => state.meta.languages[code] || code).join(', ')],
    ['Первоисточник', d.url ? extLink(d.url, d.url) : 'ссылка в ленте отсутствует'],
  ];
  return h('div', null,
    h('div', {class: 'row'},
      h('span', {class: `badge ${d.priority.level}${d.priority.origin === 'analyst' ? ' manual' : ''}`}, h('span', {class: 'dot'}), `Приоритет: ${d.priority.label}`),
      h('span', {class: 'badge outline'}, d.doc_type.label),
      h('span', {class: `tier ${d.reliability.class}${d.reliability.flags ? ' flagged' : ''}`, title: d.reliability.label}, d.reliability.class),
      h('span', {class: 'muted'}, d.reliability.label)),
    h('h2', null, highlight(d.title, d.highlights.title)),
    d.title_ru ? h('p', {class: 'ru-title'}, d.title_ru, ' ', h('span', {class: 'ai-note'}, '— перевод ИИ, требует проверки')) : null,
    h('dl', {class: 'kv'}, rows.map(([k, v]) => [h('dt', null, k), h('dd', null, v)])));
}

// ------------------------------------------------------------------ аннотация ИИ

function annotationSection(d) {
  const a = d.annotation;
  if (!a || a.status !== 'ok' || !a.summary_ru) return null;
  return section('Краткое изложение', 'сгенерировано ИИ', h('div', {class: 'ai-box'},
    h('p', null, a.summary_ru),
    a.quote_verified && a.evidence_quote
      ? h('p', {class: 'basis'}, 'Опорная цитата найдена в сохранённом фрагменте: ', h('q', null, a.evidence_quote))
      : h('p', {class: 'basis'}, icon('alert'), ' Опорная цитата в сохранённом фрагменте не найдена — сверьте изложение с первоисточником особенно внимательно.'),
    h('p', {class: 'basis'}, `Изложение не является выводом аналитика и требует проверки. Модель: ${a.model || '—'}.`)));
}

// ------------------------------------------------------------------ проверка

function reviewSection(d) {
  const review = d.review;
  const children = [];
  if (review.changed_after_review) {
    children.push(h('div', {class: 'banner warn'}, icon('alert'),
      'После проверки источник изменил материал или в карточку добавился новый источник. Подтвердите статус повторно.'));
  }
  const statusLine = h('p', {class: 'muted'}, review.by
    ? `Статус установил: ${review.by}, ${fmtDateTime(review.at)}`
    : 'Карточку ещё никто не проверял. Классификация выполнена автоматически и ждёт подтверждения.');
  if (can('review:write')) {
    const comment = h('textarea', {class: 'input', rows: 2, maxlength: 5000, placeholder: 'Комментарий аналитика (при отклонении обязателен)', 'aria-label': 'Комментарий аналитика'});
    const setStatus = async status => {
      const text = comment.value.trim();
      if (status === 'rejected' && !text) {
        const values = await formDialog({title: 'Отклонить карточку', description: 'Укажите причину: нерелевантно, дубль, ошибка источника и т. п.',
          fields: [{name: 'reason', label: 'Причина', type: 'textarea', required: true}], submitLabel: 'Отклонить', danger: true});
        if (!values) return;
        act(() => post(url('/review'), {status, comment: values.reason}));
        return;
      }
      act(() => post(url('/review'), {status, comment: text || null}));
    };
    children.push(h('div', {class: 'statusbar', role: 'group', 'aria-label': 'Статус проверки'}, state.meta.statuses.map(s =>
      h('button', {type: 'button', class: `btn${s.code === review.status ? ' active' : ''}`, 'aria-pressed': String(s.code === review.status),
        onclick: () => setStatus(s.code)}, s.code === review.status ? icon('check') : null, s.label))));
    children.push(statusLine, comment, h('div', {class: 'row'},
      smallButton('Добавить комментарий', () => {
        if (!comment.value.trim()) {
          toast('Введите текст комментария', 'error');
          return;
        }
        act(() => post(url('/comments'), {body: comment.value.trim()}));
      })));
    children[children.length - 1].style.marginTop = '8px';
  } else {
    children.push(h('div', {class: 'row'}, h('span', {class: `badge ${review.status}`}, review.label)), statusLine);
  }
  if (d.comments.length) {
    children.push(h('div', null, d.comments.map(c => h('div', {class: 'comment-item'},
      h('div', {class: 'who'}, h('b', null, c.author), ` · ${fmtDateTime(c.at)}`), h('p', null, c.body)))));
  }
  return section('Проверка аналитиком', null, h('div', {class: 'stack'}, children));
}

// ------------------------------------------------------------------ фрагмент

function fragmentSection(d) {
  const origin = {feed: 'из ленты источника', page: 'со страницы первоисточника', none: ''}[d.excerpt_origin] || '';
  if (!d.excerpt) {
    return section('Сохранённый фрагмент', null,
      h('p', {class: 'muted'}, 'Лента источника содержит только заголовок. Текст появится, когда будет сохранена копия страницы первоисточника.'));
  }
  return section('Сохранённый фрагмент', origin, h('div', {class: 'fragment'}, highlight(d.excerpt, d.highlights.text)),
    h('p', {class: 'basis'}, 'Подсвечены слова, по которым определены темы и приоритет.'));
}

// ------------------------------------------------------------------ классификация

function matchList(matches) {
  if (!matches || !matches.length) return null;
  const seen = new Set();
  const parts = [];
  for (const m of matches) {
    const key = `${m.field}:${m.fragment.toLowerCase()}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (parts.length) parts.push(', ');
    parts.push(h('q', null, m.fragment), m.field === 'title' ? ' (заголовок)' : '');
  }
  return parts;
}

function classificationSection(d) {
  const cls = d.classification;
  const editable = can('review:write');
  const children = [];

  // тип документа
  children.push(h('div', {class: 'topic-row'},
    h('div', {class: 'row'}, h('b', {class: 'grow'}, `Тип документа: ${d.doc_type.label}`),
      d.doc_type.origin === 'analyst' ? h('span', {class: 'badge info'}, 'вручную') : null,
      editable ? smallButton('Изменить', () => editDocType(d)) : null),
    h('div', {class: 'basis'}, cls.doc_type_basis)));

  // темы
  const topicRows = cls.topics.map(t => {
    let basis;
    if (t.origin === 'analyst') basis = [`Добавлена аналитиком${t.updated_by ? ` (${t.updated_by})` : ''}`, t.reason ? `: ${t.reason}` : ''];
    else {
      const found = matchList(t.matches);
      basis = [];
      if (found) basis.push('Найдено: ', found);
      if (t.hint) basis.push(found ? '; ' : '', 'тематика ленты-источника');
      if (!basis.length) basis.push('Основание относится к прежней версии материала');
      if (t.removed) basis.push(` — снята аналитиком${t.updated_by ? ` (${t.updated_by})` : ''}`);
    }
    return h('div', {class: `topic-row${t.removed ? ' removed' : ''}`},
      h('div', {class: 'row'}, h('span', {class: 'name grow'}, t.label),
        t.origin === 'analyst' ? h('span', {class: 'badge info'}, 'вручную') : null),
      h('div', {class: 'basis'}, basis));
  });
  children.push(h('div', {class: 'row'}, h('b', {class: 'grow'}, 'Темы'), editable ? smallButton('Изменить темы', () => editTopics(d)) : null));
  children[children.length - 1].style.marginTop = '10px';
  children.push(topicRows.length ? h('div', null, topicRows) : h('p', {class: 'muted'}, 'Правила таксономии не нашли тематических терминов в заголовке и фрагменте.'));

  // приоритет
  const auto = cls.auto_priority;
  const reasonRows = cls.priority_reasons.map(r => {
    const points = r.points > 0 ? `+${r.points}` : String(r.points);
    return h('tr', null,
      h('td', null, r.label, r.fragment ? [' — ', h('q', null, r.fragment)] : null),
      h('td', {class: r.points > 0 ? 'plus' : r.points < 0 ? 'minus' : ''}, r.code === 'cap' ? '' : points));
  });
  reasonRows.push(h('tr', {class: 'total'}, h('td', null, `Автоматическая оценка: ${auto.label}`), h('td', null, `${auto.score} из 100`)));
  children.push(h('div', {class: 'row'},
    h('b', {class: 'grow'}, `Приоритет: ${d.priority.label}`),
    d.priority.origin === 'analyst' ? h('span', {class: 'badge info'}, 'вручную') : null,
    editable ? smallButton('Изменить', () => editPriority(d)) : null));
  children[children.length - 1].style.marginTop = '14px';
  children.push(h('table', {class: 'reasons'}, h('tbody', null, reasonRows)),
    h('p', {class: 'basis'}, `Оценка — подсказка для очерёдности просмотра, а не вывод. Версия таксономии: ${cls.taxonomy_version || '—'}.`));
  return section('Классификация и её основания', null, children);
}

async function editPriority(d) {
  const values = await formDialog({
    title: 'Приоритет карточки',
    fields: [
      {name: 'level', label: 'Уровень', type: 'radio', value: d.priority.level, options: [
        ...state.meta.priorities.map(p => ({value: p.code, label: p.label})),
        {value: 'auto', label: `Вернуть автоматическую оценку (${d.classification.auto_priority.label})`}]},
      {name: 'reason', label: 'Основание', type: 'textarea', placeholder: 'Почему уровень изменён'},
    ],
  });
  if (!values) return;
  if (values.level !== 'auto' && !values.reason) {
    toast('Укажите основание изменения приоритета', 'error');
    return;
  }
  act(() => post(url('/priority'), {level: values.level === 'auto' ? null : values.level, reason: values.reason || null}));
}

async function editDocType(d) {
  const values = await formDialog({
    title: 'Тип документа',
    fields: [
      {name: 'code', label: 'Тип', type: 'select', value: d.doc_type.code, options: [
        ...state.meta.doc_types.map(t => ({value: t.code, label: t.label})), {value: 'auto', label: 'Вернуть автоматическое определение'}]},
      {name: 'reason', label: 'Основание', type: 'textarea'},
    ],
  });
  if (!values) return;
  if (values.code !== 'auto' && !values.reason) {
    toast('Укажите основание изменения типа', 'error');
    return;
  }
  act(() => post(url('/doc-type'), {code: values.code === 'auto' ? null : values.code, reason: values.reason || null}));
}

async function editTopics(d) {
  const active = d.topics.map(t => t.code);
  const values = await formDialog({
    title: 'Темы карточки',
    description: 'Отметьте темы, к которым относится материал. Снятые автоматические темы остаются в истории.',
    fields: [
      {name: 'topics', label: 'Темы', type: 'checks', value: active, options: state.meta.topics.map(t => ({value: t.code, label: t.label}))},
      {name: 'reason', label: 'Основание', type: 'textarea', required: true},
    ],
  });
  if (!values) return;
  const add = values.topics.filter(code => !active.includes(code));
  const remove = active.filter(code => !values.topics.includes(code));
  if (!add.length && !remove.length) {
    toast('Набор тем не изменился');
    return;
  }
  act(() => post(url('/topics'), {add, remove, reason: values.reason}));
}

// ------------------------------------------------------------------ происхождение

function snapshotLine(label, snap) {
  if (!snap) return null;
  return h('div', null, h('div', {class: 'row'}, h('span', {class: 'muted'}, label),
    h('a', {href: `/api/snapshots/${snap.id}/raw`, download: ''}, icon('download'), ` скачать (${fmtBytes(snap.bytes)})`),
    copyButton(snap.sha256)),
  h('div', {class: 'hash'}, `sha256 ${snap.sha256}`));
}

function verifyBox(result, fromPage) {
  const lines = [];
  const line = (label, check) => {
    if (!check) return;
    let text = check.ok ? 'совпадает' : check.exists === false ? 'файл отсутствует в хранилище' : 'НЕ совпадает';
    if (check.bytes !== undefined) text = check.ok ? `совпадает со снимком (${check.bytes} байт, смещение ${check.start}–${check.end})` : 'НЕ совпадает со снимком';
    lines.push(h('div', null, `${label}: ${text}`));
  };
  line(fromPage ? 'Хеш снимка страницы со списком' : 'Хеш снимка ленты', result.snapshot);
  line('Хеш первого снимка', result.first_snapshot);
  line('Сохранённая запись', result.fragment);
  line('Хеш копии страницы', result.page);
  if (!lines.length) lines.push(h('div', null, 'Для материала нет сохранённых снимков'));
  return h('div', {class: `verify ${result.ok ? 'ok' : 'bad'}`},
    h('b', null, result.ok ? 'Целостность подтверждена' : 'Обнаружено расхождение'), lines,
    h('div', null, `Проверено ${fmtDateTimeSec(result.checked_at)}`));
}

function itemBox(d, item) {
  const ev = item.evidence;
  const result = h('div');
  // источник без RSS: материал взят со страницы сайта со списком публикаций, а не из ленты
  const fromPage = item.source.kind === 'html';
  const rows = [
    [fromPage ? 'Страница со списком' : 'Лента', [`${item.institution.short} — ${item.source.name}`, h('div', {class: 'basis'}, `класс ${item.source.tier}: ${item.source.tier_label}`)]],
    ['Ссылка', item.url ? extLink(item.url, item.url) : '—'],
    [fromPage ? 'Дата на странице' : 'Дата в ленте', item.published_raw
      ? [h('code', null, item.published_raw), h('div', {class: 'basis'}, dateBasis(item))]
      : 'не указана'],
    ['Впервые получено', fmtDateTimeSec(item.first_seen_at)],
  ];
  if (ev.fetch) {
    rows.push(['Запрос', `HTTP ${ev.fetch.http_status}, ${ev.fetch.duration_ms} мс${ev.fetch.headers.server ? `, сервер ${ev.fetch.headers.server}` : ''}`]);
  }
  rows.push(['Копия страницы', [ev.page.label, ev.page.error ? h('div', {class: 'basis'}, ev.page.error) : null]]);
  const actions = [smallButton([icon('shield'), 'Проверить целостность'], async () => {
    try {
      fill(result, verifyBox(await get(`/api/items/${item.id}/verify`), fromPage));
    } catch (error) {
      toastError(error);
    }
  })];
  if (!item.is_primary && d.items.length > 1 && can('review:write')) {
    actions.push(smallButton('Выделить в отдельную карточку', async () => {
      const ok = await confirmDialog('Выделить материал', 'Материал станет самостоятельной карточкой и больше не будет склеиваться автоматически.', 'Выделить');
      if (ok) act(() => post(url('/split'), {item_id: item.id}).then(r => r.event), {reload: true, message: 'Материал выделен в отдельную карточку'});
    }));
  }
  return h('div', {class: `item-box${item.is_primary ? ' primary' : ''}`},
    h('div', {class: 'row'}, h('h4', {class: 'grow'}, item.title),
      item.is_primary ? h('span', {class: 'badge ok'}, 'основной') : h('span', {class: 'badge', title: item.link.detail || ''}, item.link.label)),
    !item.is_primary && item.link.detail ? h('p', {class: 'basis'}, item.link.detail) : null,
    h('dl', {class: 'kv'}, rows.map(([k, v]) => [h('dt', null, k), h('dd', null, v)])),
    snapshotLine(fromPage ? 'Снимок страницы со списком (первое появление):' : 'Снимок ленты (первое появление):', ev.snapshot),
    snapshotLine('Снимок с текущей версией записи:', ev.version_snapshot),
    snapshotLine('Копия страницы первоисточника:', ev.page.snapshot),
    item.revisions.length ? h('details', {class: 'raw'}, h('summary', null, `Источник менял запись: версий до текущей — ${item.revisions.length}`),
      item.revisions.map(r => h('div', {class: 'comment-item'}, h('div', {class: 'who'}, `Заменена ${fmtDateTime(r.replaced_at)}`),
        h('p', null, h('b', null, r.title)), r.summary ? h('p', null, r.summary) : null))) : null,
    ev.raw_fragment ? h('details', {class: 'raw'}, h('summary', null, fromPage ? 'Дословный элемент списка со страницы (HTML)' : 'Дословная запись из ленты (XML)'), h('pre', null, ev.raw_fragment)) : null,
    h('div', {class: 'row'}, actions), result);
}

function dateBasis(item) {
  const basis = item.published_basis || '';
  if (basis === 'explicit_tz') return 'часовой пояс указан источником';
  if (basis.startsWith('assumed_tz:')) return `пояс не указан — применён пояс института (${basis.slice(11)})`;
  if (basis === 'inferred_from_url') return 'дата в ленте некорректна — использована дата из адреса страницы';
  if (basis === 'inferred_year') return 'источник указал только день и месяц — год определён по дате получения';
  return 'дату разобрать не удалось — используется время получения';
}

function originSection(d) {
  const checks = d.reliability_checks.map(c => h('li', null,
    h('span', {class: c.ok ? 'ok' : c.counts ? 'bad' : 'info'}, icon(c.ok ? 'check' : c.counts ? 'alert' : 'info')), h('span', null, c.text)));
  const children = [h('ul', {class: 'checks'}, checks)];
  const itemsTitle = d.items.length > 1 ? `Материалы карточки: ${d.items.length} из ${d.source_count} источников` : 'Материал и его доказательства';
  children.push(h('p', {class: 'muted'}, itemsTitle));
  children[children.length - 1].style.margin = '12px 0 8px';
  children.push(d.items.map(item => itemBox(d, item)));
  if (can('review:write')) {
    children.push(smallButton('Объединить с другой карточкой…', async () => {
      const values = await formDialog({title: 'Объединить карточки', description: `Материалы карточки №${d.id} перейдут в указанную карточку; эта карточка будет удалена.`,
        fields: [{name: 'target', label: 'Номер карточки, в которую объединить', type: 'number', required: true, min: 1}], submitLabel: 'Объединить'});
      if (!values) return;
      const target = Number(values.target);
      const merged = await act(() => post(url('/merge'), {target_id: target}), {reload: true, message: `Объединено с карточкой №${target}`});
      if (merged) {
        currentId = merged.id;
        updateParams(p => p.set('card', merged.id));
      }
    }));
  }
  return section('Надёжность и происхождение', `класс ${d.reliability.class}`, children);
}

// ------------------------------------------------------------------ дальнейшее рассмотрение

function followupSection(d) {
  const f = d.followup;
  const children = [];
  if (f.state === 'none') children.push(h('p', {class: 'muted'}, 'Отметки нет.'));
  else {
    children.push(h('div', {class: 'row'}, h('span', {class: 'badge info'}, icon('flag'), f.label),
      h('span', {class: 'muted'}, f.by ? `${f.by}, ${fmtDateTime(f.at)}` : '')));
    if (f.note) children.push(h('p', null, f.note));
  }
  if (d.decision && d.decision.text) {
    children.push(h('div', {class: 'item-box primary'}, h('div', {class: 'who muted'}, `Решение: ${d.decision.by || ''}, ${fmtDateTime(d.decision.at)}`), h('p', null, d.decision.text)));
  } else if (f.state === 'considered' && !d.decision) {
    children.push(h('p', {class: 'muted'}, 'Карточка рассмотрена. Текст решения доступен пользователям с соответствующими правами.'));
  }
  const buttons = [];
  if (can('followup:escalate') && f.state !== 'escalated') {
    buttons.push(smallButton([icon('flag'), 'Передать на рассмотрение'], async () => {
      const values = await formDialog({title: 'Передать на рассмотрение', description: 'Карточка будет отмечена для руководителя. Укажите, почему она требует внимания.',
        fields: [{name: 'note', label: 'Обоснование', type: 'textarea', required: true}], submitLabel: 'Передать'});
      if (values) act(() => post(url('/followup/escalate'), {note: values.note}));
    }));
  }
  if (can('decision:write')) {
    buttons.push(smallButton('Зафиксировать решение', async () => {
      const values = await formDialog({title: 'Решение по карточке', description: 'Текст решения видят только пользователи с правом доступа к решениям.',
        fields: [{name: 'text', label: 'Решение', type: 'textarea', required: true, maxlength: 5000, value: d.decision?.text || ''}], submitLabel: 'Зафиксировать'});
      if (values) act(() => post(url('/followup/decision'), {text: values.text}));
    }));
  }
  if (f.state !== 'none' && can('followup:escalate') && (f.state !== 'considered' || can('decision:write'))) {
    buttons.push(smallButton('Снять отметку', async () => {
      if (await confirmDialog('Снять отметку', 'Отметка о рассмотрении и решение будут сняты. Действие останется в журнале.', 'Снять', true)) {
        act(() => post(url('/followup/clear')));
      }
    }));
  }
  if (buttons.length) children.push(h('div', {class: 'row'}, buttons));
  return section('Дальнейшее рассмотрение', 'видно только при наличии прав', h('div', {class: 'stack'}, children));
}

// ------------------------------------------------------------------ подборки, похожие, история

function collectionsSection(d) {
  const chips = d.collections.map(c => h('span', {class: 'chip'}, c.name, h('button', {type: 'button', title: 'Убрать из подборки', 'aria-label': `Убрать из подборки ${c.name}`,
    onclick: async () => {
      try {
        await del(`/api/collections/${c.id}/events/${d.id}`);
        load();
      } catch (error) {
        toastError(error);
      }
    }}, '×')));
  const add = smallButton([icon('plus'), 'Добавить в подборку'], async () => {
    try {
      const all = (await get('/api/collections')).items.filter(c => !d.collections.some(x => x.id === c.id));
      const values = await formDialog({title: 'Добавить в подборку', fields: [
        {name: 'target', label: 'Подборка', type: 'select', options: [...all.map(c => ({value: String(c.id), label: `${c.name} (${c.count})`})), {value: 'new', label: 'Новая подборка…'}]},
        {name: 'name', label: 'Название новой подборки', maxlength: 200}], submitLabel: 'Добавить'});
      if (!values) return;
      let id = values.target;
      if (id === 'new') {
        if (!values.name) {
          toast('Укажите название новой подборки', 'error');
          return;
        }
        id = (await post('/api/collections', {name: values.name})).id;
      }
      await post(`/api/collections/${id}/events`, {event_ids: [d.id]});
      toast('Карточка добавлена в подборку', 'ok');
      load();
    } catch (error) {
      toastError(error);
    }
  });
  return section('Подборки для доклада', null, h('div', {class: 'row'}, chips.length ? chips : h('span', {class: 'muted'}, 'Карточка не входит в подборки.'), add));
}

function relatedSection(d) {
  return section('Похожие материалы за ±3 дня', 'подсказка, не склейка', h('div', {class: 'related'}, d.related.map(r =>
    h('a', {href: '#', onclick: event => {
      event.preventDefault();
      updateParams(p => p.set('card', r.id));
    }}, h('span', {class: 'muted'}, `${r.institution} · ${fmtDateTime(r.event_time)} · сходство ${Math.round(r.similarity * 100)}% — `), r.title))));
}

function historySection(d) {
  if (!d.history.length) return section('История действий', null, h('p', {class: 'muted'}, 'Действий с карточкой ещё не было.'));
  return section('История действий', 'из журнала аудита', h('ul', {class: 'checks history'}, d.history.map(row => h('li', null,
    h('div', null, h('time', null, fmtDateTime(row.ts)), ' · ', h('b', null, row.actor), ' · ', actionLabel(row.action),
      h('div', {class: 'muted'}, describeAudit(row.action, row.payload)))))));
}

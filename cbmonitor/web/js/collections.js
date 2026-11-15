// Подборки — именованные доказательные выборки для доклада.

import {del, download, get, post} from './api.js';
import {fill, fmtDateTime, fmtNumber, h, icon, plural} from './dom.js';
import {navigate} from './state.js';
import {confirmDialog, formDialog, menuButton, toast, toastError} from './ui.js';

let root = null;

export function mount(container) {
  root = container;
  load();
}

export function update() {}

export function unmount() {
  root = null;
}

async function load() {
  try {
    const items = (await get('/api/collections')).items;
    if (root) render(items);
  } catch (error) {
    if (root) fill(root, h('div', {class: 'page'}, h('div', {class: 'banner danger'}, icon('alert'), error.message)));
  }
}

async function exportCollection(collection, format) {
  try {
    toast('Готовлю файл…');
    const name = await download('/api/export', {format, collection: collection.id});
    toast(`Файл сохранён: ${name}`, 'ok');
  } catch (error) {
    toastError(error);
  }
}

function panel(collection) {
  const actions = [h('button', {type: 'button', class: 'btn small', onclick: () => navigate('feed', {collection: collection.id})}, 'Открыть в ленте')];
  if (collection.count) {
    actions.push(menuButton([icon('download'), 'Экспорт'], [
      {label: 'Пакет доказательств ZIP', hint: 'Справка, таблица, снимки, манифест', onclick: () => exportCollection(collection, 'zip')},
      {label: 'Справка HTML', hint: 'Для чтения и печати', onclick: () => exportCollection(collection, 'html')},
      {label: 'Таблица CSV', hint: 'Для Excel', onclick: () => exportCollection(collection, 'csv')},
    ], {class: 'btn small'}));
  }
  actions.push(h('button', {type: 'button', class: 'btn small danger', onclick: async () => {
    const ok = await confirmDialog('Удалить подборку', `«${collection.name}» будет удалена. Сами карточки останутся в ленте.`, 'Удалить', true);
    if (!ok) return;
    try {
      await del(`/api/collections/${collection.id}`);
      load();
    } catch (error) {
      toastError(error);
    }
  }}, 'Удалить'));
  const row = h('div', {class: 'row'}, actions);
  row.style.marginTop = '12px';
  return h('div', {class: 'panel'},
    h('h3', null, collection.name),
    collection.description ? h('p', null, collection.description) : null,
    h('p', {class: 'muted'}, `${fmtNumber(collection.count)} ${plural(collection.count, 'карточка', 'карточки', 'карточек')} · ${collection.owner} · ${fmtDateTime(collection.created_at)}`),
    row);
}

function render(items) {
  const create = h('button', {type: 'button', class: 'btn primary', onclick: async () => {
    const values = await formDialog({title: 'Новая подборка', fields: [
      {name: 'name', label: 'Название', required: true, maxlength: 200, placeholder: 'Например: Решения по ставкам, ноябрь'},
      {name: 'description', label: 'Описание', type: 'textarea'}], submitLabel: 'Создать'});
    if (!values) return;
    try {
      await post('/api/collections', {name: values.name, description: values.description || null});
      load();
    } catch (error) {
      toastError(error);
    }
  }}, icon('plus'), 'Новая подборка');
  fill(root, h('div', {class: 'page'},
    h('div', {class: 'page-head'}, h('h1', {class: 'grow'}, 'Подборки'), create,
      h('p', null, 'Подборка — выборка карточек для доклада. Добавляйте карточки из ленты: по одной из панели карточки или все найденные фильтром. ',
        'Экспорт пакета ZIP включает сырые снимки источников и манифест с контрольными суммами.')),
    items.length
      ? h('div', {class: 'cards-grid'}, items.map(panel))
      : h('div', {class: 'empty'}, h('b', null, 'Подборок пока нет'), 'Создайте подборку и добавьте в неё карточки из ленты.')));
}

// Общие элементы интерфейса: уведомления, диалоги с формой, выпадающее меню.

import {h, icon} from './dom.js';

export function toast(message, kind = '') {
  const box = document.getElementById('toasts');
  const el = h('div', {class: `toast ${kind}`}, message);
  box.append(el);
  setTimeout(() => el.remove(), kind === 'error' ? 7000 : 3500);
}

export const toastError = error => toast(error?.message || 'Не удалось выполнить действие', 'error');

function buildField(field, controls) {
  if (field.type === 'note') return h('p', {class: 'desc'}, field.text);
  let control;
  if (field.type === 'textarea') {
    control = h('textarea', {class: `input${field.mono ? ' mono' : ''}`, rows: field.rows || 3, placeholder: field.placeholder,
      maxlength: field.maxlength || 2000, spellcheck: field.mono ? 'false' : null});
    control.value = field.value || '';
  } else if (field.type === 'select') {
    control = h('select', {class: 'input'}, field.options.map(o => h('option', {value: o.value}, o.label)));
    control.value = field.value ?? field.options[0]?.value ?? '';
  } else if (field.type === 'radio') {
    const name = `f-${field.name}`;
    const inputs = field.options.map(o => h('input', {type: 'radio', name, value: o.value, checked: o.value === field.value}));
    controls[field.name] = {get: () => inputs.find(i => i.checked)?.value ?? null, focus: () => inputs[0]?.focus()};
    return h('div', {class: 'field'}, h('span', {class: 'muted'}, field.label),
      h('div', {class: 'radio-list'}, field.options.map((o, i) => h('label', {class: 'check'}, inputs[i], o.label))));
  } else if (field.type === 'checks') {
    const inputs = field.options.map(o => h('input', {type: 'checkbox', value: o.value, checked: (field.value || []).includes(o.value)}));
    controls[field.name] = {get: () => inputs.filter(i => i.checked).map(i => i.value), focus: () => inputs[0]?.focus()};
    return h('div', {class: 'field'}, h('span', {class: 'muted'}, field.label),
      h('div', {class: 'multi'}, field.options.map((o, i) => h('label', {class: 'check'}, inputs[i], o.label))));
  } else {
    control = h('input', {class: 'input', type: field.type || 'text', placeholder: field.placeholder, maxlength: field.maxlength || 500,
      min: field.min, max: field.max, autocomplete: field.autocomplete || 'off'});
    control.value = field.value ?? '';
  }
  controls[field.name] = {get: () => control.value, focus: () => control.focus()};
  return h('label', {class: 'field'}, h('span', null, field.label + (field.required ? ' *' : '')), control);
}

/**
 * Диалог с формой. Возвращает объект значений либо null, если пользователь отменил.
 * fields: [{name, label, type: text|textarea|select|radio|checks|number|note, options, value, required}]
 */
export function formDialog({title, description, fields = [], submitLabel = 'Сохранить', danger = false}) {
  return new Promise(resolve => {
    const controls = {};
    const error = h('div', {class: 'error-text'});
    const dialog = h('dialog', {class: 'modal'});
    const close = value => {
      dialog.close();
      dialog.remove();
      resolve(value);
    };
    const form = h('form', {
      onsubmit: event => {
        event.preventDefault();
        const values = {};
        for (const field of fields) {
          if (!controls[field.name]) continue;
          const value = controls[field.name].get();
          values[field.name] = typeof value === 'string' ? value.trim() : value;
          if (field.required && (values[field.name] === '' || values[field.name] === null)) {
            error.textContent = `Заполните поле «${field.label}»`;
            controls[field.name].focus();
            return;
          }
        }
        close(values);
      },
    },
    h('h2', null, title),
    description ? h('p', {class: 'desc'}, description) : null,
    fields.map(f => buildField(f, controls)),
    error,
    h('div', {class: 'actions'},
      h('button', {type: 'button', class: 'btn', onclick: () => close(null)}, 'Отмена'),
      h('button', {type: 'submit', class: danger ? 'btn danger' : 'btn primary'}, submitLabel)));
    dialog.append(form);
    dialog.addEventListener('cancel', event => {
      event.preventDefault();
      close(null);
    });
    document.body.append(dialog);
    dialog.showModal();
    const first = fields.find(f => controls[f.name]);
    if (first) controls[first.name].focus();
  });
}

/** Диалог с произвольным содержимым и одной кнопкой «Закрыть». */
export function infoDialog(title, content, {wide = false} = {}) {
  return new Promise(resolve => {
    const dialog = h('dialog', {class: `modal${wide ? ' wide' : ''}`});
    const close = () => {
      dialog.close();
      dialog.remove();
      resolve();
    };
    dialog.append(h('div', {class: 'modal-body'}, h('h2', null, title), content,
      h('div', {class: 'actions'}, h('button', {type: 'button', class: 'btn primary', onclick: close}, 'Закрыть'))));
    dialog.addEventListener('cancel', event => {
      event.preventDefault();
      close();
    });
    document.body.append(dialog);
    dialog.showModal();
  });
}

export const confirmDialog = (title, description, submitLabel = 'Подтвердить', danger = false) =>
  formDialog({title, description, submitLabel, danger}).then(result => result !== null);

/** Кнопка с выпадающим списком действий: items = [{label, hint, onclick}] */
export function menuButton(label, items, attrs = {}) {
  const list = h('div', {class: 'menu-list hidden'}, items.map(item => h('button', {
    type: 'button',
    onclick: () => {
      list.classList.add('hidden');
      item.onclick();
    },
  }, item.label, item.hint ? h('small', null, item.hint) : null)));
  const button = h('button', {type: 'button', class: 'btn', ...attrs, onclick: event => {
    event.stopPropagation();
    list.classList.toggle('hidden');
  }}, label);
  document.addEventListener('click', () => list.classList.add('hidden'));
  return h('div', {class: 'menu'}, button, list);
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Скопировано');
  } catch {
    toast('Не удалось скопировать — выделите текст вручную', 'error');
  }
}

export const copyButton = text => h('button', {type: 'button', class: 'btn ghost small', title: 'Скопировать', onclick: () => copyText(text)}, icon('copy'));

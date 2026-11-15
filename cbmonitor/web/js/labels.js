// Человекочитаемые подписи действий журнала аудита — общие для карточки и раздела «Журнал».

import {metaLabel, state} from './state.js';

export const ACTION_LABELS = {
  'auth.login': 'Вход в систему',
  'auth.login_failed': 'Неудачная попытка входа',
  'review.status': 'Статус проверки',
  'review.comment': 'Комментарий',
  'review.priority': 'Приоритет',
  'review.doc_type': 'Тип документа',
  'review.topics': 'Темы',
  'followup.escalate': 'Передано на рассмотрение',
  'followup.clear': 'Отметка о рассмотрении снята',
  'followup.decision': 'Зафиксировано решение',
  'event.split': 'Материал выделен из карточки',
  'event.merge': 'Карточки объединены',
  'collection.create': 'Создана подборка',
  'collection.add': 'Карточки добавлены в подборку',
  'collection.remove': 'Карточка убрана из подборки',
  'collection.delete': 'Подборка удалена',
  'source.propose': 'Источник предложен',
  'source.update': 'Параметры источника изменены',
  'source.approve': 'Источник утверждён',
  'source.suspend': 'Источник приостановлен',
  'collect.manual': 'Ручной запуск сбора',
  'export.create': 'Экспорт выборки',
  'taxonomy.reclassify': 'Переклассификация по таксономии',
  'user.create': 'Создан пользователь',
};

export const actionLabel = action => ACTION_LABELS[action] || action;

const topicNames = codes => (codes || []).map(c => metaLabel('topics', c)).join(', ');
const docType = code => metaLabel('doc_types', code);
const short = (text, n = 240) => (text && text.length > n ? `${text.slice(0, n)}…` : text || '');

/** Короткое описание записи журнала по её содержимому. */
export function describeAudit(action, payload) {
  const p = payload || {};
  switch (action) {
    case 'review.status':
      return `${metaLabel('statuses', p.from)} → ${metaLabel('statuses', p.to)}` +
        (p.acknowledged_source_changes ? ' (изменения источника учтены)' : '');
    case 'review.comment':
      return short(p.body);
    case 'review.priority': {
      const to = `${metaLabel('priorities', p.to?.level)}${p.to?.origin === 'auto' ? ' (автоматическая оценка)' : ''}`;
      return `${metaLabel('priorities', p.from?.level)} → ${to}${p.reason ? `. Основание: ${short(p.reason)}` : ''}`;
    }
    case 'review.doc_type':
      return `${docType(p.from?.code)} → ${docType(p.to?.code)}${p.reason ? `. Основание: ${short(p.reason)}` : ''}`;
    case 'review.topics': {
      const parts = [];
      if (p.added?.length) parts.push(`добавлены: ${topicNames(p.added)}`);
      if (p.removed?.length) parts.push(`сняты: ${topicNames(p.removed)}`);
      return `${parts.join('; ')}${p.reason ? `. Основание: ${short(p.reason)}` : ''}`;
    }
    case 'followup.escalate':
      return short(p.note);
    case 'followup.decision':
      return 'Текст решения доступен только при наличии прав; в журнале хранится его отпечаток';
    case 'followup.clear':
      return '';
    case 'event.split':
      return `Материал №${p.item_id} выделен в карточку №${p.new_event_id}`;
    case 'event.merge':
      return `Присоединена карточка №${p.merged_event_id}: ${short(p.merged_title, 120)}`;
    case 'collection.create':
    case 'collection.delete':
      return p.name || '';
    case 'collection.add':
      return `${p.name || ''}: карточек ${(p.event_ids || []).length}`;
    case 'collection.remove':
      return `${p.name || ''}: карточка №${p.event_id}`;
    case 'source.propose':
      return `${p.key}: ${p.url}`;
    case 'source.approve':
    case 'source.suspend':
      return `${p.key}${p.note ? ` — ${short(p.note)}` : ''}`;
    case 'source.update':
      return `${p.key}: ${Object.keys(p.changes || {}).join(', ')}`;
    case 'export.create':
      return `${String(p.format || '').toUpperCase()}, карточек: ${p.count}`;
    case 'auth.login_failed':
      return `логин: ${p.username}`;
    case 'auth.login':
      return p.demo ? 'демо-режим' : '';
    case 'taxonomy.reclassify':
      return `версия ${p.taxonomy_version}, материалов: ${p.items}`;
    case 'user.create':
      return `${p.username} (${state.meta?.roles?.[p.role] || p.role})`;
    default: {
      const text = JSON.stringify(p);
      return text === '{}' ? '' : short(text, 200);
    }
  }
}

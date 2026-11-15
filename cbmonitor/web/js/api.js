// Обращения к API. Изменяющие запросы несут служебный заголовок — сервер без него их отклоняет (защита от CSRF).

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function toSearch(params) {
  if (params instanceof URLSearchParams) return params;
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === '') continue;
    if (Array.isArray(value)) value.forEach(v => search.append(key, v));
    else search.append(key, value);
  }
  return search;
}

async function errorFrom(response) {
  let detail = `Ошибка ${response.status}`;
  try {
    const body = await response.json();
    if (typeof body.detail === 'string') detail = body.detail;
    else if (Array.isArray(body.detail)) detail = body.detail.map(d => d.msg).join('; ');
  } catch {
    /* тело не JSON — оставляем код ответа */
  }
  return new ApiError(response.status, detail);
}

async function request(path, {method = 'GET', body, params} = {}) {
  const query = toSearch(params).toString();
  const options = {method, headers: {}, credentials: 'same-origin'};
  if (method !== 'GET') options.headers['X-CBM-Request'] = '1';
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path + (query ? `?${query}` : ''), options);
  } catch {
    throw new ApiError(0, 'Нет связи с сервером');
  }
  if (response.status === 401 && !path.startsWith('/api/auth/')) {
    window.dispatchEvent(new CustomEvent('cbm:unauthorized'));
  }
  if (!response.ok) throw await errorFrom(response);
  return response;
}

export async function api(path, options) {
  const response = await request(path, options);
  return response.status === 204 ? null : response.json();
}

export const get = (path, params) => api(path, {params});
export const post = (path, body = {}) => api(path, {method: 'POST', body});
export const patch = (path, body) => api(path, {method: 'PATCH', body});
export const del = path => api(path, {method: 'DELETE'});

/** Скачивание файла экспорта: ошибки сервера показываются как обычные сообщения, а не страницей JSON. */
export async function download(path, params) {
  const response = await request(path, {params});
  const blob = await response.blob();
  const match = /filename="([^"]+)"/.exec(response.headers.get('Content-Disposition') || '');
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = match ? match[1] : 'export';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  return link.download;
}

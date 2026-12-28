import type {
  AuthStatusResponse,
  BlockMeta,
  BlocksCatalogResponse,
  ConnectionTestResponse,
  CustomFilterMap,
  FacetsResponse,
  FilterMap,
  GroupSettingsResponse,
  ImportXlsxResponse,
  RtuStatusToggleResponse,
  SmgAntifraudArchiveContextResponse,
  SmgAntifraudResponse,
  SmgParkingPacketDetailResponse,
  SmgSyslogArchiveTreeResponse,
  SortSpec,
  TableRowsResponse,
} from './types';

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function notifyUnauthorized(): void {
  unauthorizedHandler?.();
}

function extractErrorDetail(body: unknown, fallback: string): string {
  if (!body || typeof body !== 'object') return fallback;
  const raw = (body as { detail?: unknown }).detail;
  if (typeof raw === 'string' && raw.trim()) {
    return raw;
  }
  if (Array.isArray(raw)) {
    const msgs = raw
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object' && 'msg' in item) {
          const msg = (item as { msg?: unknown }).msg;
          return typeof msg === 'string' ? msg : '';
        }
        return '';
      })
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join('; ');
  }
  return fallback;
}

async function requestJson<T>(
  url: string,
  init?: RequestInit,
  options?: { notifyOnUnauthorized?: boolean },
): Promise<T> {
  const headers: Record<string, string> = {};
  if (init?.body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  if (init?.headers) {
    Object.assign(headers, init.headers);
  }
  const res = await fetch(url, {
    credentials: 'same-origin',
    ...init,
    headers,
  });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const errBody: unknown = await res.json();
      detail = extractErrorDetail(errBody, detail);
    } catch {
      // ignore non-json error body
    }
    if (res.status === 401 && options?.notifyOnUnauthorized !== false) {
      unauthorizedHandler?.();
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

export async function fetchAuthStatus(signal?: AbortSignal): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>(
    '/api/auth/status',
    { signal },
    { notifyOnUnauthorized: false },
  );
}

export async function setupInitialAccount(payload: {
  username: string;
  password: string;
  confirm_password: string;
  setup_token?: string;
}): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>(
    '/api/auth/setup',
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
    { notifyOnUnauthorized: false },
  );
}

export async function loginAccount(payload: {
  username: string;
  password: string;
}): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>(
    '/api/auth/login',
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
    { notifyOnUnauthorized: false },
  );
}

export async function logoutAccount(): Promise<{ authenticated: boolean }> {
  return requestJson<{ authenticated: boolean }>(
    '/api/auth/logout',
    { method: 'POST' },
    { notifyOnUnauthorized: false },
  );
}

export async function changeAccountPassword(payload: {
  current_password: string;
  new_password: string;
  confirm_password: string;
}): Promise<{ status: string; username: string }> {
  return requestJson<{ status: string; username: string }>('/api/auth/change-password', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function fetchHealth(signal?: AbortSignal): Promise<{ status: string }> {
  return requestJson<{ status: string }>('/api/health', { signal });
}

export async function fetchBlocks(signal?: AbortSignal): Promise<BlocksCatalogResponse> {
  const data = await requestJson<Partial<BlocksCatalogResponse>>('/api/blocks', { signal });
  return {
    blocks: data.blocks ?? [],
    groups: data.groups ?? [],
  };
}

export async function fetchBlockMeta(
  blockId: string,
  signal?: AbortSignal,
  view?: string | null,
): Promise<BlockMeta> {
  const qs = view ? `?view=${encodeURIComponent(view)}` : '';
  return requestJson<BlockMeta>(`/api/blocks/${encodeURIComponent(blockId)}/meta${qs}`, { signal });
}

export async function fetchBlockRows(
  blockId: string,
  params: {
    view?: string;
    global_search?: string;
    filters: FilterMap;
    custom_filters?: CustomFilterMap;
    sort: SortSpec | null;
    offset: number;
    limit: number;
    include_totals?: boolean;
  },
  signal?: AbortSignal,
): Promise<TableRowsResponse> {
  return requestJson<TableRowsResponse>(`/api/blocks/${encodeURIComponent(blockId)}/rows`, {
    method: 'POST',
    body: JSON.stringify(params),
    signal,
  });
}

export async function fetchColumnFacets(
  blockId: string,
  columnKey: string,
  params: {
    view?: string;
    global_search?: string;
    filters: FilterMap;
    custom_filters?: CustomFilterMap;
    facet_search?: string;
    offset: number;
    limit: number;
  },
  signal?: AbortSignal,
): Promise<FacetsResponse> {
  return requestJson<FacetsResponse>(
    `/api/blocks/${encodeURIComponent(blockId)}/facets/${encodeURIComponent(columnKey)}`,
    {
      method: 'POST',
      body: JSON.stringify(params),
      signal,
    },
  );
}

export async function executeBlockAction(
  blockId: string,
  actionId: string,
  payload: Record<string, unknown> = {},
): Promise<{ status: string; mode: string; result?: unknown; command_id?: number }> {
  return requestJson(
    `/api/blocks/${encodeURIComponent(blockId)}/actions/${encodeURIComponent(actionId)}`,
    {
      method: 'POST',
      body: JSON.stringify({ payload }),
    },
  );
}

export async function toggleManagementRtuStatus(
  equipmentId: number,
  payload: {
    target_enabled: boolean;
    expected_enabled: boolean;
    confirm_number: string;
  },
): Promise<RtuStatusToggleResponse> {
  return requestJson<RtuStatusToggleResponse>(
    `/api/management/rtu-numbers/${encodeURIComponent(String(equipmentId))}/status`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
}

export async function fetchGroupSettings(
  groupId: string,
  signal?: AbortSignal,
): Promise<GroupSettingsResponse> {
  return requestJson<GroupSettingsResponse>(
    `/api/block-groups/${encodeURIComponent(groupId)}/settings`,
    { signal },
  );
}

export async function saveGroupSettings(
  groupId: string,
  payload: { values: Record<string, unknown>; clear_keys?: string[] },
  signal?: AbortSignal,
): Promise<GroupSettingsResponse> {
  return requestJson<GroupSettingsResponse>(
    `/api/block-groups/${encodeURIComponent(groupId)}/settings`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
      signal,
    },
  );
}

export async function testGroupConnection(
  groupId: string,
  testId: string,
  payload: { values: Record<string, unknown>; clear_keys?: string[] },
  signal?: AbortSignal,
): Promise<ConnectionTestResponse> {
  return requestJson<ConnectionTestResponse>(
    `/api/block-groups/${encodeURIComponent(groupId)}/settings/test-connection/${encodeURIComponent(testId)}`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
      signal,
    },
  );
}

function parseContentDispositionFilename(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const utf8Match = header.match(/filename\*=UTF-8''([^;\s]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1]);
    } catch {
      // fall back to quoted filename
    }
  }
  const plainMatch = header.match(/filename="([^"]+)"/i) ?? header.match(/filename=([^;\s]+)/i);
  return plainMatch?.[1]?.trim() || fallback;
}

export async function exportBlockXlsx(
  blockId: string,
  params: {
    view?: string;
    global_search?: string;
    filters: FilterMap;
    custom_filters?: CustomFilterMap;
    sort: SortSpec | null;
  },
  signal?: AbortSignal,
): Promise<{ filename: string; rowCount: number | null }> {
  const res = await fetch(`/api/blocks/${encodeURIComponent(blockId)}/export/xlsx`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params),
    signal,
  });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const errBody: unknown = await res.json();
      detail = extractErrorDetail(errBody, detail);
    } catch {
      // ignore non-json error body
    }
    if (res.status === 401) {
      unauthorizedHandler?.();
    }
    throw new ApiError(res.status, detail);
  }

  const blob = await res.blob();
  const filename = parseContentDispositionFilename(
    res.headers.get('Content-Disposition'),
    `${blockId}.xlsx`,
  );
  const rowCountHeader = res.headers.get('X-Export-Row-Count');
  const rowCount = rowCountHeader ? Number(rowCountHeader) : null;

  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = blobUrl;
  a.download = filename;
  a.style.display = 'none';
  document.body.appendChild(a);
  try {
    a.click();
  } finally {
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(blobUrl), 10_000);
  }

  return { filename, rowCount: Number.isFinite(rowCount) ? rowCount : null };
}

export async function importBlockXlsx(
  blockId: string,
  file: File,
  mode?: string,
  signal?: AbortSignal,
): Promise<ImportXlsxResponse> {
  const form = new FormData();
  form.append('file', file);
  if (mode) {
    form.append('mode', mode);
  }
  const res = await fetch(`/api/blocks/${encodeURIComponent(blockId)}/import/xlsx`, {
    method: 'POST',
    credentials: 'same-origin',
    body: form,
    signal,
  });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const errBody: unknown = await res.json();
      detail = extractErrorDetail(errBody, detail);
    } catch {
      // ignore non-json error body
    }
    if (res.status === 401) {
      unauthorizedHandler?.();
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as ImportXlsxResponse;
}

async function downloadBinaryFile(url: string, fallbackFilename: string): Promise<string> {
  const res = await fetch(url, {
    method: 'GET',
    credentials: 'same-origin',
  });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const errBody: unknown = await res.json();
      detail = extractErrorDetail(errBody, detail);
    } catch {
      // ignore non-json error body
    }
    if (res.status === 401) {
      unauthorizedHandler?.();
    }
    throw new ApiError(res.status, detail);
  }
  const blob = await res.blob();
  const filename = parseContentDispositionFilename(
    res.headers.get('Content-Disposition'),
    fallbackFilename,
  );
  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = blobUrl;
  a.download = filename;
  a.style.display = 'none';
  document.body.appendChild(a);
  try {
    a.click();
  } finally {
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(blobUrl), 10_000);
  }
  return filename;
}

export async function fetchSmgSyslogArchivesTree(
  params: {
    node_key?: string | null;
    year?: number | null;
    month?: number | null;
    day?: number | null;
    hour?: number | null;
  },
  signal?: AbortSignal,
): Promise<SmgSyslogArchiveTreeResponse> {
  const qs = new URLSearchParams();
  if (params.node_key) qs.set('node_key', params.node_key);
  if (params.year != null) qs.set('year', String(params.year));
  if (params.month != null) qs.set('month', String(params.month));
  if (params.day != null) qs.set('day', String(params.day));
  if (params.hour != null) qs.set('hour', String(params.hour));
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return requestJson<SmgSyslogArchiveTreeResponse>(`/api/smg-syslog/archives/tree${suffix}`, {
    signal,
  });
}

export async function downloadSmgSyslogArchiveBlock(
  blockId: number,
  format: 'auto' | 'gz' | 'log' = 'auto',
): Promise<string> {
  const url = `/api/smg-syslog/archives/blocks/${encodeURIComponent(String(blockId))}/download?format=${encodeURIComponent(format)}`;
  return downloadBinaryFile(url, `smg_syslog_${blockId}.${format === 'log' ? 'log' : 'log.gz'}`);
}

export async function downloadSmgSyslogArchiveRange(params: {
  node_key: string;
  year: number;
  month: number;
  day: number;
  hour?: number | null;
  format?: 'gz' | 'log';
}): Promise<string> {
  const qs = new URLSearchParams({
    node_key: params.node_key,
    year: String(params.year),
    month: String(params.month),
    day: String(params.day),
    format: params.format ?? 'gz',
  });
  if (params.hour != null) {
    qs.set('hour', String(params.hour));
  }
  const url = `/api/smg-syslog/archives/download-range?${qs.toString()}`;
  return downloadBinaryFile(url, `smg_syslog_${params.node_key}.${params.format === 'log' ? 'log' : 'log.gz'}`);
}

export async function fetchSmgCdrAntifraud(
  detailId: number,
  callTime?: string | null,
  signal?: AbortSignal,
): Promise<SmgAntifraudResponse> {
  const qs = callTime ? `?call_time=${encodeURIComponent(callTime)}` : '';
  return requestJson<SmgAntifraudResponse>(
    `/api/smg-syslog/antifraud/by-cdr/${encodeURIComponent(String(detailId))}${qs}`,
    { signal },
  );
}

export async function fetchSmgCdrArchiveContext(
  detailId: number,
  params: { callTime?: string | null; callCtx?: string | null },
  signal?: AbortSignal,
): Promise<SmgAntifraudArchiveContextResponse> {
  const qs = new URLSearchParams();
  if (params.callTime) qs.set('call_time', params.callTime);
  if (params.callCtx) qs.set('call_ctx', params.callCtx);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return requestJson<SmgAntifraudArchiveContextResponse>(
    `/api/smg-syslog/antifraud/by-cdr/${encodeURIComponent(String(detailId))}/archive-context${suffix}`,
    { signal },
  );
}

export async function fetchSmgParkingPacket(
  packetId: number,
  signal?: AbortSignal,
): Promise<SmgParkingPacketDetailResponse> {
  return requestJson<SmgParkingPacketDetailResponse>(
    `/api/smg-parking/packets/${encodeURIComponent(String(packetId))}`,
    { signal },
  );
}

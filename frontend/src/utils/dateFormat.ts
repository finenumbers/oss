const ISO_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})(?:$|[^\d])/;
const ISO_DATETIME_RE = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2}:\d{2})/;

/**
 * Format an ISO date string (`YYYY-MM-DD`) as `DD.MM.YYYY` verbatim (no timezone shift).
 */
export function formatIsoDateToRu(raw: string): string {
  const trimmed = raw.trim();
  const match = ISO_DATE_RE.exec(trimmed);
  if (!match) return raw;
  return `${match[3]}.${match[2]}.${match[1]}`;
}

/**
 * Format an ISO datetime string (`YYYY-MM-DD[T ]HH:MM:SS...`) as `DD.MM.YYYY HH:MM:SS`
 * verbatim without converting timezones (preserves strict UTC values from RTU).
 */
export function formatIsoDateTimeToRu(raw: string): string {
  const trimmed = raw.trim();
  const dtMatch = ISO_DATETIME_RE.exec(trimmed);
  if (dtMatch) {
    return `${dtMatch[3]}.${dtMatch[2]}.${dtMatch[1]} ${dtMatch[4]}`;
  }
  const dMatch = ISO_DATE_RE.exec(trimmed);
  if (dMatch) {
    return `${dMatch[3]}.${dMatch[2]}.${dMatch[1]}`;
  }
  return raw;
}

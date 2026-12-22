export type ParsedHash =
  | { kind: 'empty' }
  | { kind: 'settings'; groupId: string }
  | { kind: 'block'; blockId: string; viewId: string | null };

function safeDecode(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

export function parseLocationHash(rawHash: string): ParsedHash {
  const cleaned = rawHash.replace(/^#\/?/, '').trim();
  if (!cleaned) return { kind: 'empty' };
  if (cleaned.startsWith('settings/')) {
    const groupId = safeDecode(cleaned.slice('settings/'.length)).trim();
    return groupId ? { kind: 'settings', groupId } : { kind: 'empty' };
  }
  const slashIdx = cleaned.indexOf('/');
  if (slashIdx === -1) {
    const blockId = safeDecode(cleaned).trim();
    return blockId ? { kind: 'block', blockId, viewId: null } : { kind: 'empty' };
  }
  const blockId = safeDecode(cleaned.slice(0, slashIdx)).trim();
  const viewId = safeDecode(cleaned.slice(slashIdx + 1)).trim() || null;
  return blockId ? { kind: 'block', blockId, viewId } : { kind: 'empty' };
}

export function formatBlockHash(blockId: string, viewId?: string | null): string {
  return viewId
    ? `#${encodeURIComponent(blockId)}/${encodeURIComponent(viewId)}`
    : `#${encodeURIComponent(blockId)}`;
}

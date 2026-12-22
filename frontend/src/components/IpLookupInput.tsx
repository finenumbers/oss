import React, { useEffect, useState } from 'react';

interface IpLookupInputProps {
  label: string;
  placeholder?: string | null;
  value: string;
  onChange: (value: string) => void;
}

const IPV4_RE = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;
const IPV4_PORT_RE = /^(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}):\d{1,5}$/;
const HEX_GROUP_RE = /^[0-9a-fA-F]{1,4}$/;
const CIDR_PREFIX_RE = /^(0|[1-9]\d{0,2})$/;

export function isValidIpv4(ip: string): boolean {
  const m = IPV4_RE.exec(ip);
  if (!m) return false;
  return [m[1], m[2], m[3], m[4]].every((part) => {
    const n = Number(part);
    return n >= 0 && n <= 255 && String(n) === part;
  });
}

export function isValidIpv6(ip: string): boolean {
  if (!ip || !ip.includes(':') || ip.includes(':::')) return false;
  const parts = ip.split('::');
  if (parts.length > 2) return false;

  const splitSide = (side: string): string[] | null => {
    if (side === '') return [];
    if (side.startsWith(':') || side.endsWith(':')) return null;
    return side.split(':');
  };

  const left = splitSide(parts[0]);
  if (left === null) return false;

  if (parts.length === 1) {
    if (left.length === 8) {
      return left.every((g) => HEX_GROUP_RE.test(g));
    }
    if (left.length === 7 && isValidIpv4(left[6])) {
      return left.slice(0, 6).every((g) => HEX_GROUP_RE.test(g));
    }
    return false;
  }

  const right = splitSide(parts[1]);
  if (right === null) return false;

  let rightHex = right;
  let ipv4Groups = 0;
  if (right.length > 0 && right[right.length - 1].includes('.')) {
    if (!isValidIpv4(right[right.length - 1])) return false;
    rightHex = right.slice(0, -1);
    ipv4Groups = 2;
  }

  if (!left.every((g) => HEX_GROUP_RE.test(g)) || !rightHex.every((g) => HEX_GROUP_RE.test(g))) {
    return false;
  }
  return left.length + rightHex.length + ipv4Groups <= 7;
}

export function normalizeIpOrCidr(raw: string): string | null {
  let text = raw.trim();
  if (!text) return '';

  const portMatch = IPV4_PORT_RE.exec(text);
  if (portMatch) {
    text = portMatch[1];
  }

  const slashIdx = text.indexOf('/');
  if (slashIdx !== -1) {
    const addr = text.slice(0, slashIdx);
    const prefixStr = text.slice(slashIdx + 1);
    if (!CIDR_PREFIX_RE.test(prefixStr)) return null;
    const prefix = Number(prefixStr);
    if (isValidIpv4(addr) && prefix >= 0 && prefix <= 32) {
      return `${addr}/${prefix}`;
    }
    if (isValidIpv6(addr) && prefix >= 0 && prefix <= 128) {
      return `${addr}/${prefix}`;
    }
    return null;
  }

  if (isValidIpv4(text) || isValidIpv6(text)) {
    return text;
  }
  return null;
}

export const IpLookupInput: React.FC<IpLookupInputProps> = ({
  label,
  placeholder,
  value,
  onChange,
}) => {
  const [draft, setDraft] = useState(value);

  useEffect(() => {
    setDraft(value);
  }, [value]);

  const normalized = normalizeIpOrCidr(draft);
  const isIncomplete = draft.trim().length > 0 && normalized === null;
  const isActive = Boolean(value.trim());

  const handleInputChange = (nextRaw: string) => {
    setDraft(nextRaw);
    const parsed = normalizeIpOrCidr(nextRaw);
    if (parsed !== null) {
      onChange(parsed);
    } else if (!nextRaw.trim()) {
      onChange('');
    }
  };

  const handleClear = () => {
    setDraft('');
    onChange('');
  };

  return (
    <div
      className={`oss-ip-lookup ${isActive ? 'is-active' : ''} ${isIncomplete ? 'is-incomplete' : ''}`}
      title={
        isIncomplete
          ? 'Введите полный IPv4/IPv6 адрес или подсеть CIDR (например, 77.88.8.8 или 77.88.8.0/22)'
          : 'Поиск подсети по точному вхождению IPv4/IPv6 или пересечению с CIDR'
      }
    >
      <span className="oss-phone-label">{label}</span>
      <input
        type="text"
        className="oss-ip-lookup-input"
        value={draft}
        onChange={(e) => handleInputChange(e.target.value)}
        placeholder={placeholder ?? '77.88.8.8 или 77.88.8.0/22'}
        aria-label={label}
        spellCheck={false}
      />
      {draft && (
        <button
          type="button"
          className="oss-phone-clear"
          onClick={handleClear}
          title="Очистить IP / CIDR"
          aria-label="Очистить IP / CIDR"
        >
          ×
        </button>
      )}
    </div>
  );
};

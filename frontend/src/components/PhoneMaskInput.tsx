import React, { useRef } from 'react';

interface PhoneMaskInputProps {
  value: string; // 10-char string of '0'-'9' and '_' (or empty string)
  onChange: (nextMask: string) => void;
  label?: string;
}

const EMPTY_MASK = '__________';
const WILD_CHAR_RE = /[\s_*xXхХ]/;

export function normalizePhoneMask(raw: string): string[] {
  const padded = (raw || '').padEnd(10, '_').slice(0, 10);
  return padded.split('').map((ch) => (ch >= '0' && ch <= '9' ? ch : '_'));
}

export function applyPhoneMaskPaste(
  currentDigits: readonly string[],
  index: number,
  rawText: string,
): { digits: string[]; nextFocusIndex: number } | null {
  const raw = rawText.trim();
  if (!raw) return null;

  // Support pasting full phones (+7/8 916 123-45-67) or partial masks with '_', '*', 'X', 'Х'
  const normalizedWilds = raw.replace(/[*xXхХ]/g, '_');
  const onlyDigitsAndWild = normalizedWilds.replace(/[^0-9_]/g, '');
  if (!onlyDigitsAndWild) return null;

  let chars = onlyDigitsAndWild.split('');
  let startPos = Math.max(0, Math.min(9, index));

  if (chars.length === 11 && (chars[0] === '7' || chars[0] === '8')) {
    chars = chars.slice(1);
    startPos = 0;
  } else if (chars.length >= 10) {
    startPos = 0;
  }

  const next = [...currentDigits];
  let pos = startPos;
  for (const ch of chars) {
    if (pos > 9) break;
    next[pos] = ch;
    pos += 1;
  }
  return { digits: next, nextFocusIndex: Math.min(pos, 9) };
}

export function formatPhoneMaskChip(mask: string): string {
  const d = normalizePhoneMask(mask);
  return `(${d[0]}${d[1]}${d[2]}) ${d[3]}${d[4]}${d[5]}-${d[6]}${d[7]}-${d[8]}${d[9]}`;
}

export function hasActivePhoneMask(mask: string | undefined): boolean {
  return Boolean(mask && /[0-9]/.test(mask));
}

export const PhoneMaskInput: React.FC<PhoneMaskInputProps> = ({ value, onChange, label }) => {
  const inputsRef = useRef<Array<HTMLInputElement | null>>([]);
  const digits = normalizePhoneMask(value);
  // Keep synchronous ref so rapid sequential input/fill events before React re-renders never lose digits
  const digitsRef = useRef<string[]>(digits);
  const lastPropRef = useRef<string>(value);
  if (lastPropRef.current !== value) {
    lastPropRef.current = value;
    digitsRef.current = digits;
  }

  const hasAnyDigit = digits.some((d) => d !== '_');

  const emit = (nextDigits: string[]) => {
    digitsRef.current = nextDigits;
    const joined = nextDigits.join('');
    onChange(joined === EMPTY_MASK ? '' : joined);
  };

  const focusBox = (index: number) => {
    const clamped = Math.max(0, Math.min(9, index));
    const el = inputsRef.current[clamped];
    if (el) {
      el.focus();
      el.select();
    }
  };

  const handleDigitInput = (index: number, raw: string) => {
    if (!raw) {
      const next = [...digitsRef.current];
      next[index] = '_';
      emit(next);
      return;
    }

    // Handle typing or filling a wildcard character ('_', ' ', '*', 'x', 'X', 'х', 'Х')
    const lastChar = raw[raw.length - 1];
    if (WILD_CHAR_RE.test(lastChar)) {
      const next = [...digitsRef.current];
      next[index] = '_';
      emit(next);
      if (index < 9) {
        focusBox(index + 1);
      }
      return;
    }

    const cleaned = raw.replace(/[^0-9]/g, '');
    if (!cleaned) {
      // Ignore stray non-digit characters without wiping an already-filled box.
      return;
    }

    const next = [...digitsRef.current];
    // Take last typed digit if browser appended into an already-filled box
    next[index] = cleaned[cleaned.length - 1];
    emit(next);
    if (index < 9) {
      focusBox(index + 1);
    }
  };

  const handleKeyDown = (index: number, e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.ctrlKey || e.metaKey || e.altKey) {
      return;
    }

    // Allow overwriting an already-filled selected box with the exact same digit:
    // collapse selection to the end so the browser appends -> triggers onChange cleanly once.
    if (e.key >= '0' && e.key <= '9') {
      const el = e.currentTarget;
      if (digitsRef.current[index] === e.key && el.selectionStart === 0 && el.selectionEnd === el.value.length) {
        el.setSelectionRange(el.value.length, el.value.length);
      }
      return;
    }

    // For empty box, typing space/wildcard doesn't change value if browser ignores or matches;
    // handle wildcard keydown only when box is already empty so cursor still advances cleanly.
    if (WILD_CHAR_RE.test(e.key) && e.key.length === 1) {
      e.preventDefault();
      const next = [...digitsRef.current];
      next[index] = '_';
      emit(next);
      if (index < 9) {
        focusBox(index + 1);
      }
      return;
    }

    if (e.key === 'Backspace') {
      e.preventDefault();
      const next = [...digitsRef.current];
      if (next[index] !== '_') {
        next[index] = '_';
        emit(next);
      } else if (index > 0) {
        next[index - 1] = '_';
        emit(next);
        focusBox(index - 1);
      }
      return;
    }

    if (e.key === 'Delete') {
      e.preventDefault();
      const next = [...digitsRef.current];
      next[index] = '_';
      emit(next);
      return;
    }

    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      if (index > 0) focusBox(index - 1);
      return;
    }

    if (e.key === 'ArrowRight') {
      e.preventDefault();
      if (index < 9) focusBox(index + 1);
      return;
    }

    if (e.key === 'Home') {
      e.preventDefault();
      focusBox(0);
      return;
    }

    if (e.key === 'End') {
      e.preventDefault();
      focusBox(9);
      return;
    }

    if (e.key.length === 1) {
      e.preventDefault();
    }
  };

  const handlePaste = (index: number, e: React.ClipboardEvent<HTMLInputElement>) => {
    e.preventDefault();
    const applied = applyPhoneMaskPaste(digitsRef.current, index, e.clipboardData.getData('text'));
    if (!applied) return;
    emit(applied.digits);
    focusBox(applied.nextFocusIndex);
  };

  const renderBox = (idx: number) => {
    const ch = digits[idx] === '_' ? '' : digits[idx];
    return (
      <input
        key={idx}
        ref={(el) => {
          inputsRef.current[idx] = el;
        }}
        type="text"
        inputMode="numeric"
        autoComplete="off"
        maxLength={2}
        className={`oss-phone-cell ${ch ? 'is-filled' : ''}`}
        value={ch}
        placeholder="·"
        aria-label={`Цифра ${idx + 1} номера`}
        onChange={(e) => handleDigitInput(idx, e.target.value)}
        onKeyDown={(e) => handleKeyDown(idx, e)}
        onPaste={(e) => handlePaste(idx, e)}
        onFocus={(e) => e.currentTarget.select()}
      />
    );
  };

  return (
    <div
      className={`oss-phone-mask ${hasAnyDigit ? 'is-active' : ''}`}
      role="group"
      aria-label={label ? `${label}: (XXX) XXX-XX-XX` : 'Поиск по номеру (XXX) XXX-XX-XX'}
      title="Поиск диапазона по номеру: заполните любые из 10 цифр (можно вставить номер или маску вроде (XXX) 777-77-XX)"
    >
      {label && <span className="oss-phone-label">{label}</span>}
      <span className="oss-phone-sep">(</span>
      {renderBox(0)}
      {renderBox(1)}
      {renderBox(2)}
      <span className="oss-phone-sep">)</span>
      {renderBox(3)}
      {renderBox(4)}
      {renderBox(5)}
      <span className="oss-phone-sep">-</span>
      {renderBox(6)}
      {renderBox(7)}
      <span className="oss-phone-sep">-</span>
      {renderBox(8)}
      {renderBox(9)}
      {hasAnyDigit && (
        <button
          type="button"
          className="oss-phone-clear"
          onClick={() => {
            emit(normalizePhoneMask(''));
            focusBox(0);
          }}
          title="Очистить номер"
          aria-label="Очистить маску номера"
        >
          ×
        </button>
      )}
    </div>
  );
};

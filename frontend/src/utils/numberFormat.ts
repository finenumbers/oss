/**
 * Format numeric amounts strictly with 2 decimal places, dot decimal separator,
 * and space thousands grouping (e.g. `0.00`, `20.00`, `1 200.00`).
 */
export function formatDecimal2(value: unknown): string {
  if (value === null || value === undefined) return '';
  const num =
    typeof value === 'number'
      ? value
      : Number(String(value).trim().replace(/\s+/g, '').replace(',', '.'));
  if (!Number.isFinite(num)) return String(value);

  const absFixed = Math.abs(num).toFixed(2);
  const sign = num < 0 && absFixed !== '0.00' ? '-' : '';
  const [intPart, fracPart] = absFixed.split('.');
  const groupedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
  return `${sign}${groupedInt}.${fracPart}`;
}

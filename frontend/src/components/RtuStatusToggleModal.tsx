import React, { useEffect, useId, useRef, useState } from 'react';
import { toggleManagementRtuStatus } from '../api/client';
import type { RtuStatusToggleResponse } from '../api/types';
import { PowerIcon } from './Icons';

export interface RtuStatusToggleTarget {
  equipmentId: number;
  fullNumber: string;
  displayNumber: string;
  equipmentName: string;
  client: string | null;
  currentEnabled: boolean;
}

/**
 * Strict Variant B phone confirmation check:
 * requires exact character-for-character match with the 11-digit RTU endpoint_number.
 */
export function isExactPhoneConfirmation(
  input: string,
  expectedFullNumber: string,
): boolean {
  return expectedFullNumber.length > 0 && input === expectedFullNumber;
}

export function formatRtuDisplayNumber(
  abc: unknown,
  localNumber: unknown,
  fullNumber: string,
): string {
  const abcStr = typeof abc === 'string' ? abc.trim() : '';
  const localStr = typeof localNumber === 'string' ? localNumber.trim() : '';
  if (abcStr && localStr) {
    return `${abcStr} ${localStr}`;
  }
  return fullNumber;
}

interface RtuStatusToggleModalProps {
  target: RtuStatusToggleTarget | null;
  onClose: () => void;
  onToggled: (response: RtuStatusToggleResponse) => void;
}

export const RtuStatusToggleModal: React.FC<RtuStatusToggleModalProps> = ({
  target,
  onClose,
  onToggled,
}) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const focusTimerRef = useRef<number | null>(null);
  const autoCloseTimerRef = useRef<number | null>(null);
  const savingRef = useRef(false);
  const titleId = useId();
  const inputId = useId();
  const hintId = useId();
  const formId = useId();

  const [confirmInput, setConfirmInput] = useState('');
  const [pasteBlockedHint, setPasteBlockedHint] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  savingRef.current = saving;

  const clearTimers = () => {
    if (focusTimerRef.current !== null) {
      window.clearTimeout(focusTimerRef.current);
      focusTimerRef.current = null;
    }
    if (autoCloseTimerRef.current !== null) {
      window.clearTimeout(autoCloseTimerRef.current);
      autoCloseTimerRef.current = null;
    }
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    clearTimers();
    if (!dialog) return;

    if (target) {
      setConfirmInput('');
      setPasteBlockedHint(false);
      setSaving(false);
      setError(null);
      setSuccessMessage(null);
      if (!dialog.open) {
        dialog.showModal();
      }
      focusTimerRef.current = window.setTimeout(() => {
        focusTimerRef.current = null;
        inputRef.current?.focus();
      }, 0);
    } else if (dialog.open) {
      dialog.close();
    }

    return () => {
      clearTimers();
    };
  }, [target]);

  // Prevent closing via Escape while RTU update & control read are in flight
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const onCancel = (e: Event) => {
      if (savingRef.current) {
        e.preventDefault();
      }
    };
    dialog.addEventListener('cancel', onCancel);
    return () => dialog.removeEventListener('cancel', onCancel);
  }, []);

  // Light-dismiss fallback for browsers without native <dialog closedby="any">
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || 'closedBy' in HTMLDialogElement.prototype) return;

    const isOutside = (e: PointerEvent): boolean => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };

    let pressedOutside = false;
    const onPointerDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onPointerUp = (e: PointerEvent) => {
      if (!savingRef.current && pressedOutside && isOutside(e) && dialog.open) {
        dialog.close();
      }
      pressedOutside = false;
    };

    dialog.addEventListener('pointerdown', onPointerDown);
    dialog.addEventListener('pointerup', onPointerUp);
    return () => {
      dialog.removeEventListener('pointerdown', onPointerDown);
      dialog.removeEventListener('pointerup', onPointerUp);
    };
  }, []);

  const handleClose = () => {
    if (savingRef.current) return;
    clearTimers();
    const dialog = dialogRef.current;
    if (dialog?.open) {
      dialog.close();
    } else {
      onClose();
    }
  };

  const targetEnabled = target ? !target.currentEnabled : false;
  const isDisabling = target ? target.currentEnabled : false;
  const isConfirmed = target ? isExactPhoneConfirmation(confirmInput, target.fullNumber) : false;

  const handleSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (!target || savingRef.current) return;

    if (!isExactPhoneConfirmation(confirmInput, target.fullNumber)) {
      setError(`Введите номер телефона точно в формате ${target.fullNumber}.`);
      inputRef.current?.focus();
      return;
    }

    setError(null);
    setSuccessMessage(null);
    setSaving(true);
    try {
      const res = await toggleManagementRtuStatus(target.equipmentId, {
        target_enabled: targetEnabled,
        expected_enabled: target.currentEnabled,
        confirm_number: confirmInput,
      });
      onToggled(res);
      setSuccessMessage(
        res.enabled
          ? 'Оборудование включено в РТУ и подтверждено контрольным запросом.'
          : 'Оборудование выключено в РТУ и подтверждено контрольным запросом.',
      );
      clearTimers();
      autoCloseTimerRef.current = window.setTimeout(() => {
        autoCloseTimerRef.current = null;
        if (dialogRef.current?.open) {
          dialogRef.current.close();
        }
      }, 750);
    } catch (err: unknown) {
      setError(
        err instanceof Error ? err.message : 'Не удалось изменить статус оборудования в РТУ',
      );
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="oss-settings-dialog oss-toggle-dialog"
      aria-labelledby={titleId}
      onClose={() => {
        clearTimers();
        onClose();
      }}
      {...({ closedby: saving ? 'none' : 'any' } as Record<string, string>)}
    >
      <div className="oss-dialog-header">
        <div className="oss-dialog-title-wrap">
          <span
            className={`oss-toggle-title-icon ${isDisabling ? 'is-disable' : 'is-enable'}`}
          >
            <PowerIcon size={14} />
          </span>
          <h2 id={titleId} className="oss-dialog-title">
            {isDisabling ? 'Выключение оборудования в РТУ' : 'Включение оборудования в РТУ'}
          </h2>
        </div>
        <button
          type="button"
          className="oss-icon-btn oss-dialog-close-btn"
          onClick={handleClose}
          disabled={saving}
          title="Закрыть (Esc)"
          aria-label="Закрыть окно подтверждения"
        >
          ×
        </button>
      </div>

      {target && (
        <div className="oss-dialog-body">
          {error && (
            <div className="oss-banner-error oss-auth-error" role="alert">
              {error}
            </div>
          )}
          {successMessage && (
            <div className="oss-auth-success" role="status" aria-live="polite">
              {successMessage}
            </div>
          )}

          <div className="oss-toggle-summary">
            <div className="oss-toggle-summary-row">
              <span className="oss-toggle-summary-label">Номер телефона</span>
              <span className="oss-toggle-summary-value is-number">
                <span>{target.displayNumber}</span>
                {target.displayNumber !== target.fullNumber && (
                  <code className="oss-toggle-code">{target.fullNumber}</code>
                )}
              </span>
            </div>
            <div className="oss-toggle-summary-row">
              <span className="oss-toggle-summary-label">Оборудование</span>
              <span className="oss-toggle-summary-value">
                {target.equipmentName}{' '}
                <span className="oss-toggle-id-muted">(ID {target.equipmentId})</span>
              </span>
            </div>
            {target.client && (
              <div className="oss-toggle-summary-row">
                <span className="oss-toggle-summary-label">Клиент</span>
                <span className="oss-toggle-summary-value">{target.client}</span>
              </div>
            )}
            <div className="oss-toggle-summary-row">
              <span className="oss-toggle-summary-label">Изменение статуса</span>
              <span className="oss-toggle-summary-value oss-toggle-transition">
                <span
                  className={`oss-toggle-pill ${target.currentEnabled ? 'is-active' : 'is-inactive'}`}
                >
                  {target.currentEnabled ? 'Активно' : 'Неактивно'}
                </span>
                <span className="oss-toggle-arrow" aria-hidden="true">
                  →
                </span>
                <span
                  className={`oss-toggle-pill ${targetEnabled ? 'is-active' : 'is-inactive'}`}
                >
                  {targetEnabled ? 'Активно' : 'Неактивно'}
                </span>
              </span>
            </div>
          </div>

          <p className={`oss-toggle-notice ${isDisabling ? 'is-warning' : ''}`}>
            В РТУ будет изменена <strong>только</strong> галочка активности этого оконечного
            оборудования (удаление или изменение других параметров исключено). После переключения
            выполнится контрольный запрос в РТУ и немедленное обновление таблицы.
          </p>

          <form
            id={formId}
            method="post"
            className="oss-settings-form"
            onSubmit={(e) => void handleSubmit(e)}
          >
            <div className="oss-settings-field">
              <label htmlFor={inputId} className="oss-settings-label">
                Для подтверждения введите номер телефона вручную:{' '}
                <code className="oss-toggle-code">{target.fullNumber}</code>
              </label>
              <input
                ref={inputRef}
                id={inputId}
                name="confirm-phone-number"
                type="text"
                inputMode="numeric"
                className="oss-settings-input oss-toggle-confirm-input"
                value={confirmInput}
                onChange={(e) => {
                  setConfirmInput(e.target.value);
                  if (pasteBlockedHint) setPasteBlockedHint(false);
                  if (error) setError(null);
                }}
                onPaste={(e) => {
                  e.preventDefault();
                  setPasteBlockedHint(true);
                }}
                onDrop={(e) => {
                  e.preventDefault();
                  setPasteBlockedHint(true);
                }}
                placeholder={target.fullNumber}
                maxLength={Math.max(target.fullNumber.length, 15)}
                autoComplete="off"
                spellCheck={false}
                disabled={saving || Boolean(successMessage)}
                aria-describedby={hintId}
                required
              />
              <span id={hintId} className="oss-settings-hint">
                {pasteBlockedHint
                  ? `Вставка из буфера отключена в целях безопасности — введите ${target.fullNumber} вручную.`
                  : `Введите строго ${target.fullNumber.length} символов без пробелов и знаков форматирования.`}
              </span>
            </div>
          </form>
        </div>
      )}

      <div className="oss-dialog-footer">
        <button type="button" className="oss-btn" onClick={handleClose} disabled={saving}>
          Отмена
        </button>
        <button
          type="submit"
          form={formId}
          className={`oss-btn ${isDisabling ? 'oss-btn-danger' : 'oss-btn-primary'}`}
          disabled={!isConfirmed || saving || Boolean(successMessage)}
        >
          {saving
            ? isDisabling
              ? 'Выключение и проверка в РТУ...'
              : 'Включение и проверка в РТУ...'
            : isDisabling
              ? 'Выключить оборудование'
              : 'Включить оборудование'}
        </button>
      </div>
    </dialog>
  );
};

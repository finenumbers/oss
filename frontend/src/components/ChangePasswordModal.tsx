import React, { useEffect, useId, useRef, useState } from 'react';
import { changeAccountPassword } from '../api/client';
import { EyeIcon, KeyIcon } from './Icons';

interface ChangePasswordModalProps {
  open: boolean;
  username: string;
  onClose: () => void;
}

const MIN_PASSWORD_LENGTH = 8;

export const ChangePasswordModal: React.FC<ChangePasswordModalProps> = ({
  open,
  username,
  onClose,
}) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const currentRef = useRef<HTMLInputElement | null>(null);
  const focusTimerRef = useRef<number | null>(null);
  const autoCloseTimerRef = useRef<number | null>(null);
  const titleId = useId();
  const formId = useId();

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

  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    clearTimers();
    if (!dialog) return;

    if (open) {
      setCurrentPassword('');
      setNewPassword('');
      setConfirmPassword('');
      setShowCurrent(false);
      setShowNew(false);
      setShowConfirm(false);
      setError(null);
      setSavedMessage(null);
      if (!dialog.open) {
        dialog.showModal();
      }
      focusTimerRef.current = window.setTimeout(() => {
        focusTimerRef.current = null;
        currentRef.current?.focus();
      }, 0);
    } else if (dialog.open) {
      dialog.close();
    }

    return () => {
      clearTimers();
    };
  }, [open]);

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
      if (pressedOutside && isOutside(e) && dialog.open) {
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
    clearTimers();
    const dialog = dialogRef.current;
    if (dialog?.open) {
      dialog.close();
    } else {
      onClose();
    }
  };

  const handleSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError(null);
    setSavedMessage(null);

    if (!currentPassword) {
      setError('Введите текущий пароль.');
      currentRef.current?.focus();
      return;
    }
    if (newPassword.length < MIN_PASSWORD_LENGTH) {
      setError(`Новый пароль должен содержать не менее ${MIN_PASSWORD_LENGTH} символов.`);
      return;
    }
    if (newPassword !== confirmPassword) {
      setError('Новый пароль и подтверждение не совпадают.');
      return;
    }

    setSaving(true);
    try {
      await changeAccountPassword({
        current_password: currentPassword,
        new_password: newPassword,
        confirm_password: confirmPassword,
      });
      setCurrentPassword('');
      setNewPassword('');
      setConfirmPassword('');
      setSavedMessage('Пароль обновлён. Остальные сессии завершены.');
      clearTimers();
      autoCloseTimerRef.current = window.setTimeout(() => {
        autoCloseTimerRef.current = null;
        if (dialogRef.current?.open) {
          dialogRef.current.close();
        }
      }, 900);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Не удалось изменить пароль');
    } finally {
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="oss-settings-dialog oss-auth-dialog"
      aria-labelledby={titleId}
      onClose={() => {
        clearTimers();
        onClose();
      }}
      {...({ closedby: 'any' } as Record<string, string>)}
    >
      <div className="oss-dialog-header">
        <div className="oss-dialog-title-wrap">
          <span className="oss-settings-title-icon">
            <KeyIcon size={14} />
          </span>
          <h2 id={titleId} className="oss-dialog-title">
            Смена пароля ({username})
          </h2>
        </div>
        <button
          type="button"
          className="oss-icon-btn oss-dialog-close-btn"
          onClick={handleClose}
          title="Закрыть (Esc)"
          aria-label="Закрыть окно смены пароля"
        >
          ×
        </button>
      </div>

      <div className="oss-dialog-body">
        {error && (
          <div className="oss-banner-error oss-auth-error" role="alert">
            {error}
          </div>
        )}
        {savedMessage && (
          <div className="oss-auth-success" role="status" aria-live="polite">
            {savedMessage}
          </div>
        )}

        <form id={formId} method="post" className="oss-settings-form" onSubmit={(e) => void handleSubmit(e)}>
          <input type="hidden" name="username" value={username} autoComplete="username" readOnly />

          <div className="oss-settings-field">
            <label htmlFor="oss-pw-current" className="oss-settings-label">
              Текущий пароль
            </label>
            <div className="oss-settings-input-wrap">
              <input
                ref={currentRef}
                id="oss-pw-current"
                name="current-password"
                type={showCurrent ? 'text' : 'password'}
                className="oss-settings-input has-trailing-btn"
                value={currentPassword}
                onChange={(e) => {
                  setCurrentPassword(e.target.value);
                  if (error) setError(null);
                }}
                autoComplete="current-password"
                enterKeyHint="next"
                required
              />
              <button
                type="button"
                className="oss-settings-eye-btn"
                onClick={() => setShowCurrent((prev) => !prev)}
                aria-pressed={showCurrent}
                aria-label={showCurrent ? 'Скрыть текущий пароль' : 'Показать текущий пароль'}
                title={showCurrent ? 'Скрыть пароль' : 'Показать пароль'}
              >
                <EyeIcon off={showCurrent} />
              </button>
            </div>
          </div>

          <div className="oss-settings-field">
            <label htmlFor="oss-pw-new" className="oss-settings-label">
              Новый пароль
            </label>
            <div className="oss-settings-input-wrap">
              <input
                id="oss-pw-new"
                name="new-password"
                type={showNew ? 'text' : 'password'}
                className="oss-settings-input has-trailing-btn"
                value={newPassword}
                onChange={(e) => {
                  setNewPassword(e.target.value);
                  if (error) setError(null);
                }}
                autoComplete="new-password"
                enterKeyHint="next"
                minLength={MIN_PASSWORD_LENGTH}
                maxLength={256}
                aria-describedby="oss-pw-new-hint"
                required
              />
              <button
                type="button"
                className="oss-settings-eye-btn"
                onClick={() => setShowNew((prev) => !prev)}
                aria-pressed={showNew}
                aria-label={showNew ? 'Скрыть новый пароль' : 'Показать новый пароль'}
                title={showNew ? 'Скрыть пароль' : 'Показать пароль'}
              >
                <EyeIcon off={showNew} />
              </button>
            </div>
            <span id="oss-pw-new-hint" className="oss-settings-hint">
              Минимум {MIN_PASSWORD_LENGTH} символов. После смены все другие сессии будут завершены.
            </span>
          </div>

          <div className="oss-settings-field">
            <label htmlFor="oss-pw-confirm" className="oss-settings-label">
              Подтверждение нового пароля
            </label>
            <div className="oss-settings-input-wrap">
              <input
                id="oss-pw-confirm"
                name="confirm-password"
                type={showConfirm ? 'text' : 'password'}
                className="oss-settings-input has-trailing-btn"
                value={confirmPassword}
                onChange={(e) => {
                  setConfirmPassword(e.target.value);
                  if (error) setError(null);
                }}
                autoComplete="new-password"
                enterKeyHint="done"
                minLength={MIN_PASSWORD_LENGTH}
                maxLength={256}
                required
              />
              <button
                type="button"
                className="oss-settings-eye-btn"
                onClick={() => setShowConfirm((prev) => !prev)}
                aria-pressed={showConfirm}
                aria-label={showConfirm ? 'Скрыть подтверждение пароля' : 'Показать подтверждение пароля'}
                title={showConfirm ? 'Скрыть пароль' : 'Показать пароль'}
              >
                <EyeIcon off={showConfirm} />
              </button>
            </div>
          </div>
        </form>
      </div>

      <div className="oss-dialog-footer">
        <button type="button" className="oss-btn" onClick={handleClose} disabled={saving}>
          Отмена
        </button>
        <button type="submit" form={formId} className="oss-btn oss-btn-primary" disabled={saving}>
          {saving ? 'Сохранение...' : 'Сменить пароль'}
        </button>
      </div>
    </dialog>
  );
};

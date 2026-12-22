import React, { useEffect, useId, useRef, useState } from 'react';
import { importBlockXlsx } from '../api/client';
import type { BlockMeta } from '../api/types';
import { UploadIcon } from './Icons';

interface ImportXlsxModalProps {
  open: boolean;
  meta: BlockMeta | null;
  onClose: () => void;
  onImported: () => void;
}

export const ImportXlsxModal: React.FC<ImportXlsxModalProps> = ({
  open,
  meta,
  onClose,
  onImported,
}) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const titleId = useId();
  const formId = useId();

  const modes = meta?.import_xlsx_modes ?? [];
  const defaultMode = modes[0]?.id ?? 'replace';

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [selectedMode, setSelectedMode] = useState<string>(defaultMode);
  const [dragActive, setDragActive] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [resultMessage, setResultMessage] = useState<string | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open && meta) {
      setSelectedFile(null);
      setSelectedMode(meta.import_xlsx_modes?.[0]?.id ?? 'replace');
      setDragActive(false);
      setError(null);
      setResultMessage(null);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open, meta]);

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
    const dialog = dialogRef.current;
    if (dialog?.open) {
      dialog.close();
    } else {
      onClose();
    }
  };

  const acceptFile = (file: File | null) => {
    setError(null);
    setResultMessage(null);
    if (!file) {
      setSelectedFile(null);
      return;
    }
    if (!file.name.toLowerCase().endsWith('.xlsx')) {
      setSelectedFile(null);
      setError('Поддерживаются только файлы Excel в формате .xlsx.');
      return;
    }
    setSelectedFile(file);
  };

  const handleSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (!meta) return;
    if (!selectedFile) {
      setError('Выберите файл .xlsx для загрузки.');
      return;
    }

    setUploading(true);
    setError(null);
    setResultMessage(null);
    try {
      const res = await importBlockXlsx(meta.id, selectedFile, selectedMode);
      setResultMessage(
        res.summary || `Файл загружен. Всего строк в таблице: ${res.row_count ?? '—'}.`,
      );
      setSelectedFile(null);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
      onImported();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Не удалось импортировать файл XLSX');
    } finally {
      setUploading(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="oss-settings-dialog oss-import-dialog"
      aria-labelledby={titleId}
      onClose={onClose}
      {...({ closedby: 'any' } as Record<string, string>)}
    >
      <div className="oss-dialog-header">
        <div className="oss-dialog-title-wrap">
          <span className="oss-settings-title-icon">
            <UploadIcon size={13} />
          </span>
          <h2 id={titleId} className="oss-dialog-title">
            Импорт XLSX — {meta?.title ?? ''}
          </h2>
        </div>
        <button
          type="button"
          className="oss-icon-btn oss-dialog-close-btn"
          onClick={handleClose}
          title="Закрыть (Esc)"
          aria-label="Закрыть окно импорта XLSX"
        >
          ×
        </button>
      </div>

      <div className="oss-dialog-body">
        {meta?.import_xlsx_hint && (
          <p className="oss-import-hint">{meta.import_xlsx_hint}</p>
        )}

        {error && (
          <div className="oss-banner-error oss-auth-error" role="alert">
            {error}
          </div>
        )}
        {resultMessage && (
          <div className="oss-auth-success" role="status" aria-live="polite">
            {resultMessage}
          </div>
        )}

        <form id={formId} className="oss-settings-form" onSubmit={(e) => void handleSubmit(e)}>
          <label
            className={`oss-import-dropzone${dragActive ? ' is-drag-active' : ''}${selectedFile ? ' has-file' : ''}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDragActive(true);
            }}
            onDragLeave={() => setDragActive(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragActive(false);
              const file = e.dataTransfer.files?.[0] ?? null;
              acceptFile(file);
            }}
          >
            <input
              ref={fileInputRef}
              type="file"
              accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
              className="oss-import-file-input"
              disabled={uploading}
              onChange={(e) => acceptFile(e.target.files?.[0] ?? null)}
            />
            <span className="oss-import-dropzone-title">
              {selectedFile ? selectedFile.name : 'Нажмите для выбора файла .xlsx или перетащите сюда'}
            </span>
            <span className="oss-import-dropzone-sub">
              {selectedFile
                ? `${Math.max(1, Math.round(selectedFile.size / 1024))} КБ — готов к загрузке`
                : 'Рекомендуется сначала выгрузить актуальный шаблон через «Экспорт XLSX»'}
            </span>
          </label>

          {modes.length > 1 && (
            <fieldset className="oss-import-modes" disabled={uploading}>
              <legend className="oss-settings-label">Режим загрузки</legend>
              {modes.map((m) => (
                <label key={m.id} className="oss-import-mode-option">
                  <input
                    type="radio"
                    name="import_mode"
                    value={m.id}
                    checked={selectedMode === m.id}
                    onChange={() => setSelectedMode(m.id)}
                  />
                  <span>{m.label}</span>
                </label>
              ))}
            </fieldset>
          )}
        </form>
      </div>

      <div className="oss-dialog-footer">
        <button type="button" className="oss-btn" onClick={handleClose} disabled={uploading}>
          Закрыть
        </button>
        <button
          type="submit"
          form={formId}
          className="oss-btn oss-btn-primary"
          disabled={uploading || !selectedFile}
        >
          {uploading ? 'Загрузка...' : 'Загрузить XLSX'}
        </button>
      </div>
    </dialog>
  );
};

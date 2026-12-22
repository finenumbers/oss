import React from 'react';

interface EmptyWorkspaceProps {
  apiHealthy: boolean | null;
  error: string | null;
}

export const EmptyWorkspace: React.FC<EmptyWorkspaceProps> = ({ apiHealthy, error }) => (
  <main className="oss-empty-workspace">
    <div className="oss-empty-card">
      <div className="oss-empty-header">
        <h1>Finenumbers OSS Platform</h1>
        <span
          className={`oss-health-pill ${
            apiHealthy === true ? 'is-ok' : apiHealthy === false ? 'is-error' : ''
          }`}
        >
          {apiHealthy === true
            ? 'API и PostgreSQL подключены'
            : apiHealthy === false
              ? 'Нет связи с API'
              : 'Проверка подключения...'}
        </span>
      </div>

      {error && <div className="oss-banner-error">{error}</div>}

      <p className="oss-empty-text">
        Основа платформы готова к работе. Сейчас в реестре нет подключенных блоков данных.
      </p>

      <div className="oss-empty-hint">
        <div className="oss-empty-hint-title">Подключение изолированного блока данных</div>
        <ol>
          <li>
            Создайте модуль <code>backend/blocks/&lt;block_id&gt;/</code> с файлом{' '}
            <code>block.py</code> (контракт <code>BlockDefinition</code>).
          </li>
          <li>
            Добавьте SQL-миграции изолированной схемы <code>block_&lt;block_id&gt;</code> и при
            необходимости свой <code>collector.py</code> для сервиса <code>worker</code>.
          </li>
          <li>
            После перезапуска контейнеров блок автоматически появится в левой панели навигации со
            всеми серверными фильтрами, инфинити-скроллом по 100 строк и SSE-автообновлением.
          </li>
        </ol>
      </div>
    </div>
  </main>
);

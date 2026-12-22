import React, { useEffect, useRef, useState } from 'react';
import { ApiError, loginAccount, setupInitialAccount } from '../api/client';
import finenumbersLogo from '../assets/finenumbers-logo.png';
import { EyeIcon } from './Icons';

interface AuthScreenProps {
  mode: 'setup' | 'login';
  setupTokenRequired?: boolean;
  onAuthenticated: (username: string) => void;
  onModeChange?: (mode: 'setup' | 'login') => void;
}

const MIN_PASSWORD_LENGTH = 8;

export const AuthScreen: React.FC<AuthScreenProps> = ({
  mode,
  setupTokenRequired = false,
  onAuthenticated,
  onModeChange,
}) => {
  const isSetup = mode === 'setup';
  const [username, setUsername] = useState(isSetup ? 'admin' : '');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [setupToken, setSetupToken] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [showSetupToken, setShowSetupToken] = useState(false);
  const [forceShowSetupToken, setForceShowSetupToken] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const showSetupTokenField = isSetup && (setupTokenRequired || forceShowSetupToken);

  const usernameRef = useRef<HTMLInputElement | null>(null);
  const setupTokenRef = useRef<HTMLInputElement | null>(null);
  const preserveErrorOnModeSwitchRef = useRef(false);

  useEffect(() => {
    if (preserveErrorOnModeSwitchRef.current) {
      preserveErrorOnModeSwitchRef.current = false;
    } else {
      setError(null);
    }
    setPassword('');
    setConfirmPassword('');
    setSetupToken('');
    setShowPassword(false);
    setShowConfirm(false);
    setShowSetupToken(false);
    setForceShowSetupToken(false);
    if (isSetup) {
      setUsername((prev) => prev || 'admin');
    }
    usernameRef.current?.focus();
  }, [isSetup]);

  const handleSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    setError(null);

    const trimmedUser = username.trim();
    if (!trimmedUser) {
      setError('Введите логин.');
      usernameRef.current?.focus();
      return;
    }
    if (!password) {
      setError('Введите пароль.');
      return;
    }
    if (isSetup) {
      if (password.length < MIN_PASSWORD_LENGTH) {
        setError(`Пароль должен содержать не менее ${MIN_PASSWORD_LENGTH} символов.`);
        return;
      }
      if (password !== confirmPassword) {
        setError('Пароль и подтверждение пароля не совпадают.');
        return;
      }
      if (showSetupTokenField && !setupToken.trim()) {
        setError('Введите bootstrap-токен первичной настройки.');
        setupTokenRef.current?.focus();
        return;
      }
    }

    setSubmitting(true);
    try {
      const res = isSetup
        ? await setupInitialAccount({
            username: trimmedUser,
            password,
            confirm_password: confirmPassword,
            ...(showSetupTokenField ? { setup_token: setupToken.trim() } : {}),
          })
        : await loginAccount({
            username: trimmedUser,
            password,
          });
      if (res.authenticated && res.username) {
        onAuthenticated(res.username);
      }
    } catch (err: unknown) {
      if (err instanceof ApiError && err.status === 409) {
        preserveErrorOnModeSwitchRef.current = true;
        if (isSetup) {
          onModeChange?.('login');
        } else {
          onModeChange?.('setup');
        }
      } else if (
        isSetup &&
        err instanceof ApiError &&
        err.status === 403 &&
        err.message.toLowerCase().includes('bootstrap-токен')
      ) {
        setForceShowSetupToken(true);
      }
      setError(err instanceof Error ? err.message : 'Не удалось выполнить авторизацию');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="oss-auth-page">
      <section className="oss-auth-card" aria-labelledby="oss-auth-heading">
        <div className="oss-auth-brand">
          <img
            src={finenumbersLogo}
            alt="Finenumbers"
            width={1914}
            height={512}
            className="oss-auth-logo"
            draggable={false}
          />
        </div>

        <h1 id="oss-auth-heading" className="oss-auth-title">
          {isSetup ? 'Первичная настройка' : 'Вход в систему'}
        </h1>

        {isSetup && (
          <p className="oss-auth-lead">
            Создайте единую учётную запись после первого развёртывания. После сохранения форма
            создания пользователя будет отключена.
          </p>
        )}

        {error && (
          <div className="oss-banner-error oss-auth-error" role="alert">
            {error}
          </div>
        )}

        <form method="post" className="oss-auth-form" onSubmit={(e) => void handleSubmit(e)}>
          <div className="oss-settings-field">
            <label htmlFor="oss-auth-username" className="oss-settings-label">
              Логин
            </label>
            <input
              ref={usernameRef}
              id="oss-auth-username"
              name="username"
              type="text"
              className="oss-settings-input"
              value={username}
              onChange={(e) => {
                setUsername(e.target.value);
                if (error) setError(null);
              }}
              autoComplete="username"
              spellCheck={false}
              autoCapitalize="none"
              autoCorrect="off"
              enterKeyHint="next"
              minLength={2}
              maxLength={64}
              required
            />
          </div>

          <div className="oss-settings-field">
            <label htmlFor="oss-auth-password" className="oss-settings-label">
              Пароль
            </label>
            <div className="oss-settings-input-wrap">
              <input
                id="oss-auth-password"
                name={isSetup ? 'new-password' : 'password'}
                type={showPassword ? 'text' : 'password'}
                className="oss-settings-input has-trailing-btn"
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  if (error) setError(null);
                }}
                autoComplete={isSetup ? 'new-password' : 'current-password'}
                enterKeyHint={isSetup ? 'next' : 'done'}
                minLength={isSetup ? MIN_PASSWORD_LENGTH : 1}
                maxLength={256}
                aria-describedby={isSetup ? 'oss-auth-password-hint' : undefined}
                required
              />
              <button
                type="button"
                className="oss-settings-eye-btn"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-pressed={showPassword}
                aria-label={showPassword ? 'Скрыть пароль' : 'Показать пароль'}
                title={showPassword ? 'Скрыть пароль' : 'Показать пароль'}
              >
                <EyeIcon off={showPassword} />
              </button>
            </div>
            {isSetup && (
              <span id="oss-auth-password-hint" className="oss-settings-hint">
                Минимум {MIN_PASSWORD_LENGTH} символов.
              </span>
            )}
          </div>

          {isSetup && (
            <div className="oss-settings-field">
              <label htmlFor="oss-auth-confirm" className="oss-settings-label">
                Подтверждение пароля
              </label>
              <div className="oss-settings-input-wrap">
                <input
                  id="oss-auth-confirm"
                  name="confirm-password"
                  type={showConfirm ? 'text' : 'password'}
                  className="oss-settings-input has-trailing-btn"
                  value={confirmPassword}
                  onChange={(e) => {
                    setConfirmPassword(e.target.value);
                    if (error) setError(null);
                  }}
                  autoComplete="new-password"
                  enterKeyHint={showSetupTokenField ? 'next' : 'done'}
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
          )}

          {showSetupTokenField && (
            <div className="oss-settings-field">
              <label htmlFor="oss-auth-setup-token" className="oss-settings-label">
                Bootstrap-токен
              </label>
              <div className="oss-settings-input-wrap">
                <input
                  ref={setupTokenRef}
                  id="oss-auth-setup-token"
                  name="setup-token"
                  type={showSetupToken ? 'text' : 'password'}
                  className="oss-settings-input has-trailing-btn"
                  value={setupToken}
                  onChange={(e) => {
                    setSetupToken(e.target.value);
                    if (error) setError(null);
                  }}
                  autoComplete="off"
                  spellCheck={false}
                  autoCapitalize="none"
                  autoCorrect="off"
                  enterKeyHint="done"
                  aria-describedby="oss-auth-setup-token-hint"
                  required
                />
                <button
                  type="button"
                  className="oss-settings-eye-btn"
                  onClick={() => setShowSetupToken((prev) => !prev)}
                  aria-pressed={showSetupToken}
                  aria-label={showSetupToken ? 'Скрыть bootstrap-токен' : 'Показать bootstrap-токен'}
                  title={showSetupToken ? 'Скрыть токен' : 'Показать токен'}
                >
                  <EyeIcon off={showSetupToken} />
                </button>
              </div>
              <span id="oss-auth-setup-token-hint" className="oss-settings-hint">
                Значение переменной окружения OSS_SETUP_TOKEN.
              </span>
            </div>
          )}

          <button type="submit" className="oss-btn oss-btn-primary oss-auth-submit" disabled={submitting}>
            {submitting
              ? isSetup
                ? 'Создание...'
                : 'Вход...'
              : isSetup
                ? 'Создать и войти'
                : 'Войти'}
          </button>
        </form>
      </section>
    </main>
  );
};

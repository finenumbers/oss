import { fetchAuthStatus, notifyUnauthorized } from './client';
import type { BlockUpdateEvent } from './types';

export type SseConnectionState = 'connecting' | 'live' | 'reconnecting';

export interface SseHandlers {
  onEvent: (event: BlockUpdateEvent) => void;
  onStateChange?: (state: SseConnectionState) => void;
}

export interface SseOptions {
  connectTimeoutMs?: number;
}

const DEFAULT_CONNECT_TIMEOUT_MS = 15_000;

function subscribeEventStream(
  url: string,
  handlers: SseHandlers,
  options?: SseOptions,
): () => void {
  if (typeof EventSource === 'undefined') {
    handlers.onStateChange?.('reconnecting');
    return () => {};
  }

  let closed = false;
  let source: EventSource | null = null;
  let retryTimer: number | null = null;
  let connectTimer: number | null = null;
  let authCheckController: AbortController | null = null;
  let backoffMs = 1000;
  let consecutiveErrors = 0;
  let hasErrored = false;
  let lastState: SseConnectionState | null = null;
  const connectTimeoutMs = options?.connectTimeoutMs ?? DEFAULT_CONNECT_TIMEOUT_MS;

  const emitState = (next: SseConnectionState) => {
    if (lastState === next) return;
    lastState = next;
    handlers.onStateChange?.(next);
  };

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
  };

  const clearConnectTimer = () => {
    if (connectTimer !== null) {
      window.clearTimeout(connectTimer);
      connectTimer = null;
    }
  };

  const closeActiveSource = () => {
    clearConnectTimer();
    if (source) {
      source.close();
      source = null;
    }
  };

  const scheduleReconnect = () => {
    if (closed) return;
    clearRetryTimer();
    const jittered = Math.round(backoffMs * (0.85 + Math.random() * 0.3));
    backoffMs = Math.min(backoffMs * 2, 15000);
    retryTimer = window.setTimeout(connect, jittered);
  };

  const handleDisconnect = () => {
    if (closed) return;
    closeActiveSource();
    hasErrored = true;
    consecutiveErrors += 1;
    emitState('reconnecting');

    // EventSource does not expose HTTP status codes; probe auth status so an expired session (401)
    // transitions cleanly back to the login screen instead of reconnecting forever.
    if (consecutiveErrors === 1 || consecutiveErrors % 3 === 0) {
      authCheckController?.abort();
      const probe = new AbortController();
      authCheckController = probe;
      fetchAuthStatus(probe.signal)
        .then((status) => {
          if (closed || probe.signal.aborted) return;
          if (!status.authenticated) {
            closed = true;
            clearRetryTimer();
            notifyUnauthorized();
            return;
          }
          scheduleReconnect();
        })
        .catch(() => {
          if (closed || probe.signal.aborted) return;
          scheduleReconnect();
        });
      return;
    }

    scheduleReconnect();
  };

  const connect = () => {
    if (closed) return;
    clearRetryTimer();
    closeActiveSource();
    // Stay in 'reconnecting' during retries so fallback polling intervals are not churned.
    emitState(hasErrored ? 'reconnecting' : 'connecting');

    let es: EventSource;
    try {
      es = new EventSource(url);
    } catch {
      handleDisconnect();
      return;
    }
    source = es;

    if (connectTimeoutMs > 0) {
      connectTimer = window.setTimeout(() => {
        connectTimer = null;
        if (closed || source !== es) return;
        handleDisconnect();
      }, connectTimeoutMs);
    }

    es.addEventListener('connected', () => {
      if (closed || source !== es) return;
      clearConnectTimer();
      backoffMs = 1000;
      consecutiveErrors = 0;
      hasErrored = false;
      emitState('live');
    });

    es.addEventListener('session_expired', () => {
      if (closed || source !== es) return;
      closed = true;
      clearRetryTimer();
      authCheckController?.abort();
      authCheckController = null;
      closeActiveSource();
      notifyUnauthorized();
    });

    es.addEventListener('block_updated', (ev) => {
      if (closed || source !== es) return;
      clearConnectTimer();
      try {
        const parsed = JSON.parse((ev as MessageEvent).data) as BlockUpdateEvent;
        handlers.onEvent(parsed);
      } catch {
        // ignore malformed event payload
      }
    });

    es.onerror = () => {
      if (closed || source !== es) return;
      handleDisconnect();
    };
  };

  connect();

  return () => {
    closed = true;
    clearRetryTimer();
    authCheckController?.abort();
    authCheckController = null;
    closeActiveSource();
  };
}

export function subscribeBlockEvents(
  blockId: string,
  handlers: SseHandlers,
  options?: SseOptions,
): () => void {
  return subscribeEventStream(`/api/blocks/${encodeURIComponent(blockId)}/events`, handlers, options);
}

export function subscribeAllBlockEvents(
  handlers: SseHandlers,
  options?: SseOptions,
): () => void {
  return subscribeEventStream('/api/blocks/events', handlers, options);
}

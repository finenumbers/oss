import { fetchAuthStatus, notifyUnauthorized } from './client';
import type { BlockUpdateEvent } from './types';

export type SseConnectionState = 'connecting' | 'live' | 'reconnecting';

export interface SseHandlers {
  onEvent: (event: BlockUpdateEvent) => void;
  onStateChange?: (state: SseConnectionState) => void;
}

function subscribeEventStream(url: string, handlers: SseHandlers): () => void {
  let closed = false;
  let source: EventSource | null = null;
  let retryTimer: number | null = null;
  let authCheckController: AbortController | null = null;
  let backoffMs = 1000;
  let consecutiveErrors = 0;

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
  };

  const scheduleReconnect = () => {
    if (closed) return;
    clearRetryTimer();
    const jittered = Math.round(backoffMs * (0.85 + Math.random() * 0.3));
    backoffMs = Math.min(backoffMs * 2, 15000);
    retryTimer = window.setTimeout(connect, jittered);
  };

  const connect = () => {
    if (closed) return;
    clearRetryTimer();
    if (source) {
      source.close();
      source = null;
    }
    handlers.onStateChange?.('connecting');
    const es = new EventSource(url);
    source = es;

    es.addEventListener('connected', () => {
      if (closed || source !== es) return;
      backoffMs = 1000;
      consecutiveErrors = 0;
      handlers.onStateChange?.('live');
    });

    es.addEventListener('block_updated', (ev) => {
      if (closed || source !== es) return;
      try {
        const parsed = JSON.parse((ev as MessageEvent).data) as BlockUpdateEvent;
        handlers.onEvent(parsed);
      } catch {
        // ignore malformed event payload
      }
    });

    es.onerror = () => {
      if (closed || source !== es) return;
      es.close();
      source = null;
      consecutiveErrors += 1;
      handlers.onStateChange?.('reconnecting');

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
  };

  connect();

  return () => {
    closed = true;
    clearRetryTimer();
    authCheckController?.abort();
    authCheckController = null;
    if (source) {
      source.close();
      source = null;
    }
  };
}

export function subscribeBlockEvents(blockId: string, handlers: SseHandlers): () => void {
  return subscribeEventStream(`/api/blocks/${encodeURIComponent(blockId)}/events`, handlers);
}

export function subscribeAllBlockEvents(handlers: SseHandlers): () => void {
  return subscribeEventStream('/api/blocks/events', handlers);
}

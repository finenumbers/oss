import { describe, expect, it } from 'vitest';
import {
  MAX_SILENT_REFRESH_ROWS,
  shouldDeferAutoRefresh,
  shouldHoldRunningAction,
} from '../state/useBlockTable';

describe('Stage 7 production load hardening (worker action mode & scroll protection)', () => {
  it('treats worker-queued action responses as asynchronous running actions', () => {
    expect(shouldHoldRunningAction('worker', 'recalculate')).toBe(true);
    expect(shouldHoldRunningAction('worker', 'custom_job')).toBe(true);
    expect(shouldHoldRunningAction('async', 'recalculate')).toBe(true);
    expect(shouldHoldRunningAction('direct', 'sync_now')).toBe(true);
    expect(shouldHoldRunningAction('direct', 'recalculate')).toBe(false);
    expect(shouldHoldRunningAction(undefined, 'recalculate')).toBe(false);
  });

  it('defers SSE auto-refresh into pendingUpdate when loaded rows exceed MAX_SILENT_REFRESH_ROWS', () => {
    expect(MAX_SILENT_REFRESH_ROWS).toBe(1000);

    const base = {
      autoUpdateEnabled: true,
      interactionLocked: false,
      documentHidden: false,
      hasTableSelection: false,
      loadedRowCount: MAX_SILENT_REFRESH_ROWS,
    };
    expect(shouldDeferAutoRefresh(base)).toBe(false);

    // Operator scrolled past 1,000 rows -> must defer instead of truncating and resetting scrollTop
    expect(shouldDeferAutoRefresh({ ...base, loadedRowCount: MAX_SILENT_REFRESH_ROWS + 1 })).toBe(
      true,
    );

    // Existing defer conditions remain intact
    expect(shouldDeferAutoRefresh({ ...base, autoUpdateEnabled: false })).toBe(true);
    expect(shouldDeferAutoRefresh({ ...base, interactionLocked: true })).toBe(true);
    expect(shouldDeferAutoRefresh({ ...base, documentHidden: true })).toBe(true);
    expect(shouldDeferAutoRefresh({ ...base, hasTableSelection: true })).toBe(true);
  });
});

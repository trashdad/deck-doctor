import type { Page } from "@playwright/test";
import { TIMING } from "../../frontend/src/ui/tokens";

/**
 * "Undo" is offered for four seconds of real time. On a machine at load 40 the steps before
 * the click took longer, and three tests with the real back end failed on that: for them the
 * offer stays ten times as long. Call before page.goto.
 */
export const keepToasts = (page: Page) =>
  page.addInitScript((ms) => {
    const real = window.setTimeout.bind(window);
    window.setTimeout = ((f: TimerHandler, t?: number, ...rest: unknown[]) => real(f, t === ms ? 10 * ms : t, ...rest)) as typeof window.setTimeout;
  }, TIMING.toast);

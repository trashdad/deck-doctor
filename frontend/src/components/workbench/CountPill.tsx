"use client";

export interface CountPillProps {
  count: number;
  target?: number;
  onOpenCuts: (n: number) => void;
  onOpenComplete: () => void;
}

/**
 * The single most prominent element on the board (§4.2):
 *   87 / 100 · 13 to add → Complete   (gold)
 *   100 / 100 ✓                        (cyan)
 *   103 / 100 · 3 over → Cut to 100    (gold)
 */
export function CountPill({ count, target = 100, onOpenCuts, onOpenComplete }: CountPillProps) {
  const diff = count - target;
  const state = diff === 0 ? "at" : diff > 0 ? "over" : "under";
  const tone =
    state === "at"
      ? "border-cyan/60 bg-cyan/10 text-cyan"
      : "border-accent/60 bg-accent/10 text-accent hover:bg-accent/20";
  // "→ Cut to 100" goes where the header is too narrow for it and the commander's name (a
  // 304 px board column at 1024 px, a small phone): the pill still opens the same tab.
  const action = "max-[379px]:hidden lg:max-xl:hidden";
  const onClick = state === "over" ? () => onOpenCuts(diff) : state === "under" ? onOpenComplete : undefined;
  return (
    <button
      type="button"
      data-testid="count-pill"
      data-state={state}
      onClick={onClick}
      disabled={!onClick}
      title={state === "over" ? `Cut to ${target}` : state === "under" ? "Complete the deck" : undefined}
      className={`inline-flex h-10 shrink-0 items-center gap-2 rounded-md border px-3 text-[13px] font-semibold tabular-nums ${tone} disabled:cursor-default`}
    >
      <span className="text-[20px] leading-[22px]">{count}</span>
      <span className="text-[13px] opacity-80">/ {target}</span>
      {state === "at" && <span aria-label="complete">✓</span>}
      {state === "under" && (
        <>
          <span className="opacity-60">·</span>
          <span>{-diff} to add</span>
          <span className={`opacity-60 ${action}`}>→</span>
          <span className={`underline decoration-accent/50 underline-offset-2 ${action}`}>Complete</span>
        </>
      )}
      {state === "over" && (
        <>
          <span className="opacity-60">·</span>
          <span>{diff} over</span>
          <span className={`opacity-60 ${action}`}>→</span>
          <span className={`underline decoration-accent/50 underline-offset-2 ${action}`}>Cut to {target}</span>
        </>
      )}
    </button>
  );
}

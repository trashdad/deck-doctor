"use client";

import { FLOOR_COPY, handCheckLines, type BracketView } from "@/lib/bracket";

/** The header needs only `floor` and `flags`; the rest comes from `bracketView` (lib/bracket.ts). */
export type BracketVitalData = Pick<BracketView, "floor" | "flags"> & Partial<BracketView>;

export interface BracketVitalProps {
  /** null until an analysis has run. */
  bracket: BracketVitalData | null;
  /** The analysis request failed (review F-09): say so instead of "run an analysis". */
  error?: boolean;
  onFlagClick?: (flag: string) => void;
  /** Deck header row 1: one line; flags beyond the second collapse into "+N" (the title lists them). */
  compact?: boolean;
  className?: string;
}

/**
 * "≥ Bracket N · 2 Game Changers, 1 two-card combo · 4 not checked" — always "at
 * least", never a bare number, never a percentage (§5.3). It means the deck fits the
 * card limits of Bracket N or higher; the title says so and lists what was not checked
 * and the cards to check by hand. Flags are chips; clicking one calls `onFlagClick`.
 */
export function BracketVital({ bracket, error, onFlagClick, compact, className }: BracketVitalProps) {
  const flags = bracket?.flags ?? [];
  const shown = compact ? flags.slice(0, 2) : flags;
  const hidden = flags.length - shown.length;
  const notChecked = bracket?.notChecked ?? [];
  const handChecks = handCheckLines(bracket?.handChecks ?? []);
  const label = bracket ? bracket.label ?? `Fits the card limits of Bracket ${bracket.floor} or higher` : null;
  const title = [
    label ? `${label}.` : null,
    FLOOR_COPY,
    flags.length ? `Flags: ${flags.join(", ")}.` : null,
    notChecked.length ? `Not checked: ${notChecked.join("; ")}.` : null,
    handChecks.length ? `Check by hand: ${handChecks.join("; ")}.` : null,
  ]
    .filter(Boolean)
    .join(" ");
  return (
    <div
      data-testid="bracket-vital"
      className={[
        "flex min-w-0 items-center gap-x-2 gap-y-1",
        compact ? "flex-nowrap overflow-hidden" : "flex-wrap",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      title={title}
    >
      <span className="shrink-0 whitespace-nowrap text-[13px] font-semibold text-zinc-100">
        {bracket ? `≥ Bracket ${bracket.floor}` : "≥ Bracket —"}
      </span>
      <span className="sr-only">{label ? `${label}. ` : "at least. "}{FLOOR_COPY}</span>
      <span className="text-zinc-500">·</span>
      {!bracket && error ? (
        <span className="truncate text-[11px] text-amber-200">analysis failed</span>
      ) : !bracket ? (
        <span className="truncate text-[11px] text-zinc-400">run an analysis to see flags</span>
      ) : flags.length === 0 ? (
        <span className="truncate text-[11px] text-zinc-400">no Game Changers, fast mana or two-card combos</span>
      ) : (
        <>
          {shown.map((f) => (
            <button
              key={f}
              type="button"
              onClick={onFlagClick ? () => onFlagClick(f) : undefined}
              title={f}
              className={[
                "inline-flex h-[18px] items-center rounded border border-magenta/60 bg-magenta/10 px-1.5 text-[11px] font-semibold text-[#ff9de9] hover:bg-magenta/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-cyan",
                compact ? "min-w-[48px] max-w-[180px] shrink" : "shrink-0",
              ].join(" ")}
            >
              <span className="truncate">{f}</span>
            </button>
          ))}
          {hidden > 0 && (
            <span className="shrink-0 text-[11px] text-zinc-400" aria-label={`${hidden} more flags: ${flags.slice(2).join(", ")}`}>
              +{hidden}
            </span>
          )}
        </>
      )}
      {bracket && notChecked.length > 0 && (
        <span
          data-testid="bracket-not-checked"
          className="shrink-0 whitespace-nowrap text-[11px] text-zinc-500"
          title={`Not checked: ${notChecked.join("; ")}`}
        >
          · {notChecked.length} not checked
          <span className="sr-only">: {notChecked.join("; ")}</span>
        </span>
      )}
      {bracket && handChecks.length > 0 && (
        <span
          data-testid="bracket-hand-check"
          className="shrink-0 whitespace-nowrap text-[11px] text-amber-200"
          title={`Check by hand (not counted in the floor): ${handChecks.join("; ")}`}
        >
          · check by hand
          <span className="sr-only">: {handChecks.join("; ")}</span>
        </span>
      )}
    </div>
  );
}

"use client";

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { BracketFloorDetails } from "@/components/BracketFloorDetails";
import { Popover } from "@/components/popover/Popover";
import { fullBracketView, handCheckLines, type BracketView } from "@/lib/bracket";
import { failedLine } from "@/lib/requestError";
import { Z } from "@/ui/tokens";

/** The header needs only `floor` and `flags`; the rest comes from `bracketView` (lib/bracket.ts). */
export type BracketVitalData = Pick<BracketView, "floor" | "flags"> & Partial<BracketView>;

export interface BracketVitalProps {
  /** null until an analysis has run. */
  bracket: BracketVitalData | null;
  /** The analysis request failed (review F-09): say so instead of "run an analysis". */
  error?: Error | null;
  onFlagClick?: (flag: string) => void;
  /** Deck header row 1: flags beyond the second collapse into "+N". The floor and its marks
   * stay whole on one line; the flags follow on it, or on a second line when they would
   * get less than 200 px. */
  compact?: boolean;
  className?: string;
}

const PANEL_WIDTH = 352;
const MARGIN = 8;

/**
 * "≥ Bracket N · 4 not checked · check by hand [2 Game Changers] [1 two-card combo]" — always "at
 * least", never a bare number, never a percentage (§5.3). It means the deck fits the
 * card limits of Bracket N or higher. The floor, the not-checked count and the
 * hand-check mark are buttons: a click or tap opens every detail (the cards behind the
 * floor, what was not checked, what to check by hand, the Game Changers source) in a
 * popover, as the stats sidebar shows them. Flags are chips; clicking one calls `onFlagClick`.
 */
export function BracketVital({ bracket, error, onFlagClick, compact, className }: BracketVitalProps) {
  const view = bracket ? fullBracketView(bracket) : null;
  const flags = view?.flags ?? [];
  const shown = compact ? flags.slice(0, 2) : flags;
  const hidden = flags.length - shown.length;
  const notChecked = view?.notChecked ?? [];
  const handChecks = handCheckLines(view?.handChecks ?? []);
  const title = view
    ? [
        `${view.label}.`,
        view.note,
        flags.length ? `Flags: ${flags.join(", ")}.` : null,
        notChecked.length ? `Not checked: ${notChecked.join("; ")}.` : null,
        handChecks.length ? `Check by hand: ${handChecks.join("; ")}.` : null,
      ]
        .filter(Boolean)
        .join(" ")
    : undefined;

  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ x: number; y: number; width: number; maxHeight: number } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const hasView = view != null;
  const isOpen = open && hasView;
  // An emptied deck has no analysis: forget the open panel, or it would pop back up by
  // itself when the next card is added.
  useEffect(() => {
    if (!hasView) setOpen(false);
  }, [hasView]);

  const place = useCallback(() => {
    const root = rootRef.current;
    if (!root) return;
    const r = root.getBoundingClientRect();
    const width = Math.min(PANEL_WIDTH, window.innerWidth - 2 * MARGIN);
    const x = Math.max(MARGIN, Math.min(r.left, window.innerWidth - width - MARGIN));
    const y = r.bottom + 4;
    setPos({ x, y, width, maxHeight: Math.max(120, window.innerHeight - y - MARGIN) });
  }, []);

  useLayoutEffect(() => {
    if (isOpen) place();
  }, [isOpen, place]);

  // Outside click or tap, Escape (focus back on the floor), resize and scroll re-place.
  useEffect(() => {
    if (!isOpen) return;
    const inside = (t: EventTarget | null) =>
      t instanceof Node && Boolean(rootRef.current?.contains(t) || panelRef.current?.contains(t));
    const onDown = (e: PointerEvent) => {
      if (!inside(e.target)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      setOpen(false);
      toggleRef.current?.focus({ preventScroll: true });
    };
    document.addEventListener("pointerdown", onDown, true);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", place);
    document.addEventListener("scroll", place, { capture: true, passive: true });
    return () => {
      document.removeEventListener("pointerdown", onDown, true);
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", place, { capture: true });
    };
  }, [isOpen, place]);

  const toggle = () => setOpen((o) => !o);
  const opener = {
    type: "button" as const,
    onClick: toggle,
    "aria-expanded": isOpen,
    "aria-controls": isOpen ? panelId : undefined,
    "aria-haspopup": "dialog" as const,
  };
  const mark =
    "shrink-0 whitespace-nowrap rounded text-[11px] hover:underline focus-visible:outline focus-visible:outline-1 focus-visible:outline-cyan";

  return (
    <div
      ref={rootRef}
      data-testid="bracket-vital"
      className={["flex flex-wrap items-center gap-x-2 gap-y-1", className].filter(Boolean).join(" ")}
      title={title}
    >
      {/* Never shrinks: with the flags' minimum below it is the vital's minimum width. */}
      <div className="flex shrink-0 items-center gap-x-2">
        {view ? (
          <button
            ref={toggleRef}
            {...opener}
            data-testid="bracket-details-toggle"
            aria-label={`≥ Bracket ${view.floor}: show the bracket details`}
            className="shrink-0 whitespace-nowrap rounded text-[13px] font-semibold text-zinc-100 hover:text-accent focus-visible:outline focus-visible:outline-1 focus-visible:outline-cyan"
          >
            ≥ Bracket {view.floor}
          </button>
        ) : (
          <span className="shrink-0 whitespace-nowrap text-[13px] font-semibold text-zinc-100">≥ Bracket —</span>
        )}
        <span className="sr-only">{view ? `${view.label}. ` : "at least. "}{view?.note}</span>
        {view?.estimate && (
          <button {...opener} data-testid="bracket-estimate" className={`${mark} text-amber-200`}>
            · estimate
          </button>
        )}
        {view && notChecked.length > 0 && (
          <button {...opener} data-testid="bracket-not-checked" className={`${mark} text-zinc-500`}>
            · {notChecked.length} not checked
            <span className="sr-only">: {notChecked.join("; ")}</span>
          </button>
        )}
        {view && handChecks.length > 0 && (
          <button {...opener} data-testid="bracket-hand-check" className={`${mark} text-amber-200`}>
            · check by hand
            <span className="sr-only">: {handChecks.join("; ")}</span>
          </button>
        )}
      </div>
      <div
        className={[
          "flex items-center gap-x-2 gap-y-1",
          // Compact: a fixed minimum instead of the text's own width (contain: inline-size),
          // so long flags are cut with an ellipsis and never push the row wider.
          compact ? "min-w-[200px] flex-1 flex-nowrap overflow-hidden [contain:inline-size]" : "min-w-0 flex-wrap",
        ].join(" ")}
      >
        {!view && error ? (
          <span title={failedLine("The bracket analysis", error)} className="truncate text-[11px] text-amber-200">
            analysis failed
          </span>
        ) : !view ? (
          <span className="truncate text-[11px] text-zinc-400">run an analysis to see flags</span>
        ) : flags.length === 0 ? (
          <span data-testid="bracket-no-flags" className="truncate text-[11px] text-zinc-400">
            {view.estimate ? "card limits not checked" : "no Game Changers, fast mana or two-card combos"}
          </span>
        ) : (
          shown.map((f) => (
            <button
              key={f}
              type="button"
              data-testid="bracket-flag"
              onClick={
                onFlagClick
                  ? () => {
                      setOpen(false); // the click goes to another panel; don't leave this one over it
                      onFlagClick(f);
                    }
                  : undefined
              }
              title={f}
              className={[
                "inline-flex h-[18px] items-center rounded border border-magenta/60 bg-magenta/10 px-1.5 text-[11px] font-semibold text-[#ff9de9] hover:bg-magenta/20 focus-visible:outline focus-visible:outline-1 focus-visible:outline-cyan",
                compact ? "min-w-[56px] max-w-[180px] shrink" : "shrink-0",
              ].join(" ")}
            >
              <span className="truncate">{f}</span>
            </button>
          ))
        )}
        {hidden > 0 && (
          <span data-testid="bracket-more-flags" className="shrink-0 text-[11px] text-zinc-400" aria-label={`${hidden} more flags: ${flags.slice(2).join(", ")}`}>
            +{hidden}
          </span>
        )}
      </div>
      {isOpen && view && (
        <Popover
          open
          x={pos?.x ?? -9999}
          y={pos?.y ?? -9999}
          width={pos?.width}
          zIndex={Z.menu}
          style={pos ? { maxHeight: pos.maxHeight } : { visibility: "hidden" }}
          id={panelId}
          role="dialog"
          aria-label="Bracket details"
          data-testid="bracket-details"
          className="overflow-y-auto rounded border border-edge bg-[#150d33] text-left text-xs shadow-xl scrollbar-thin" // panel-solid without its 8% of see-through: this lies over text
        >
          <div ref={panelRef} className="space-y-2 p-3">
            <BracketFloorDetails view={view} />
          </div>
        </Popover>
      )}
    </div>
  );
}

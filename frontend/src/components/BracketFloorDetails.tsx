"use client";

import type { BracketView } from "@/lib/bracket";

/**
 * The bracket floor in full: what it fits, why, the cards behind it, what was not
 * checked, what to check by hand, and where the Game Changers came from. The stats
 * sidebar shows it as a section; the workbench header opens it in a popover.
 * An estimate (an API older than the floor) says that card limits were not checked.
 */
export function BracketFloorDetails({ view }: { view: BracketView }) {
  const details: [string, string][] = [
    ["Game Changers", view.gameChangers.join(", ")],
    ["Fast mana", view.fastMana.join(", ")],
    ["Two-card combos", view.twoCardCombos.map((c) => c.join(" + ")).join("; ")],
  ];
  return (
    <>
      <h3 className="font-display text-[9px] uppercase tracking-wider text-accent">
        {view.estimate ? "Bracket estimate" : "Bracket floor"}
      </h3>
      <p className="text-zinc-200" title={view.note}>
        {view.label}.
      </p>
      {view.estimate && (
        <p data-testid="bracket-estimate-note" className="text-amber-200">
          {view.note}
        </p>
      )}
      {view.flags.length > 0 ? (
        <div className="flex flex-wrap gap-1">
          {view.flags.map((r) => (
            <span key={r} className="rounded bg-red-500/15 px-2 py-0.5 text-[11px] text-red-300">
              {r}
            </span>
          ))}
        </div>
      ) : (
        <p className="text-zinc-400">{view.noFlags}</p>
      )}
      {details
        .filter(([, v]) => v)
        .map(([k, v]) => (
          <p key={k} className="text-zinc-400">
            <span className="text-zinc-500">{k}:</span> {v}
          </p>
        ))}
      {view.notChecked.length > 0 && (
        <div data-testid="bracket-not-checked">
          <p className="text-zinc-500">Not checked:</p>
          <ul className="list-disc pl-4 text-zinc-500">
            {view.notChecked.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </div>
      )}
      {view.handChecks.length > 0 && (
        <div data-testid="bracket-hand-check">
          <p className="text-amber-200">Check by hand (not counted in the floor):</p>
          <ul className="list-disc pl-4 text-amber-100/80">
            {view.handChecks.map((h) => (
              <li key={h.topic} title={h.note}>
                {h.topic}: {h.cards.join(", ")}
              </li>
            ))}
          </ul>
        </div>
      )}
      {view.source && <p className="text-[10px] text-zinc-600">{view.source}</p>}
    </>
  );
}

"use client";

import type { DeckAnalysis, DeckDiagnosis } from "@/lib/types";
import { FLOOR_COPY, bracketView, type BracketView } from "@/lib/bracket";
import { MANA_COLORS } from "@/lib/zones";
import { Gauge } from "./Gauge";
import DiagnosisGauge from "./DiagnosisGauge";

/** The bracket floor: what it fits, why, what was not checked, what to check by hand. */
function BracketFloorSection({ view }: { view: BracketView }) {
  const details: [string, string][] = [
    ["Game Changers", view.gameChangers.join(", ")],
    ["Fast mana", view.fastMana.join(", ")],
    ["Two-card combos", view.twoCardCombos.map((c) => c.join(" + ")).join("; ")],
  ];
  return (
    <section data-testid="bracket-floor" className="space-y-2 text-xs">
      <h3 className="font-display text-[9px] uppercase tracking-wider text-accent">Bracket floor</h3>
      <p className="text-zinc-200" title={FLOOR_COPY}>
        {view.label}.
      </p>
      {view.flags.length > 0 ? (
        <div className="flex flex-wrap gap-1">
          {view.flags.map((r) => (
            <span key={r} className="rounded bg-red-500/15 px-2 py-0.5 text-[11px] text-red-300">
              {r}
            </span>
          ))}
        </div>
      ) : (
        <p className="text-zinc-400">No Game Changers, fast mana or two-card combos found.</p>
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
    </section>
  );
}

function ManaCurve({ curve }: { curve: { cmc: number; count: number }[] }) {
  const max = Math.max(1, ...curve.map((b) => b.count));
  return (
    <div className="flex h-24 items-end gap-1">
      {curve.map((b) => (
        <div key={b.cmc} className="flex flex-1 flex-col items-center">
          <div
            className="w-full rounded-t bg-accent2"
            style={{ height: `${(b.count / max) * 100}%` }}
            title={`CMC ${b.cmc}: ${b.count}`}
          />
          <span className="mt-1 text-[10px] text-zinc-500">{b.cmc}</span>
        </div>
      ))}
      {curve.length === 0 && (
        <p className="w-full text-center text-xs text-zinc-600">no spells yet</p>
      )}
    </div>
  );
}

function ColorPips({ pips }: { pips: Record<string, number> }) {
  const total = Object.values(pips).reduce((a, b) => a + b, 0) || 1;
  return (
    <div className="space-y-1">
      {Object.entries(pips).map(([sym, n]) => (
        <div key={sym} className="flex items-center gap-2 text-xs">
          <span
            className="inline-block h-3 w-3 rounded-full border border-black/30"
            style={{ background: MANA_COLORS[sym] ?? "#888" }}
          />
          <div className="h-2 flex-1 overflow-hidden rounded bg-edge">
            <div
              className="h-full"
              style={{ width: `${(n / total) * 100}%`, background: MANA_COLORS[sym] ?? "#888" }}
            />
          </div>
          <span className="w-6 text-right text-zinc-400">{n}</span>
        </div>
      ))}
    </div>
  );
}

export function StatsSidebar({
  analysis,
  diagnosis,
  diagnosisLoading,
  variant = "sidebar",
}: {
  analysis: DeckAnalysis | null;
  diagnosis?: DeckDiagnosis | null;
  diagnosisLoading?: boolean;
  /** "sidebar" = 320 px right column (desktop); "sheet" = full-width body of a mobile bottom sheet. */
  variant?: "sidebar" | "sheet";
}) {
  const shell =
    variant === "sheet"
      ? "min-h-0 w-full flex-1 overflow-y-auto bg-panel-solid p-4 scrollbar-thin"
      : "w-80 shrink-0 border-l border-accent/30 bg-panel/80 p-4 backdrop-blur-sm";
  if (!analysis) {
    return (
      <aside data-testid="stats-sidebar" className={`${shell} space-y-4`}>
        <DiagnosisGauge diagnosis={diagnosis ?? null} loading={diagnosisLoading} />
        <p className="text-sm text-zinc-500">Add cards to see the deck engine.</p>
      </aside>
    );
  }
  const bracket = bracketView(analysis);
  return (
    <aside data-testid="stats-sidebar" className={`${shell} space-y-5 overflow-y-auto scrollbar-thin`}>
      {/* The headline Deck Doctor Diagnosis (0–100) sits above the engine stats. */}
      <DiagnosisGauge diagnosis={diagnosis ?? null} loading={diagnosisLoading} />
      <div className="h-px bg-accent/20" />
      <div className="flex items-center justify-between">
        <h2 className="arcade-bevel text-sm">Deck Engine</h2>
        <span
          className="rounded-full border border-cyan/50 bg-cyan/10 px-3 py-1 text-xs text-cyan"
          title={`${bracket.label}. ${FLOOR_COPY}`}
        >
          ≥ Bracket {bracket.floor}
        </span>
      </div>

      <div className="grid grid-cols-2 gap-2">
        <Gauge label="Efficiency" value={analysis.efficiency} max={10} />
        <Gauge label="Impact" value={analysis.impact} max={10} />
      </div>
      <div className="flex items-center justify-between rounded-lg border border-accent/30 bg-panel2/70 px-3 py-2">
        <span className="font-display text-[9px] uppercase tracking-wider text-accent">Score</span>
        <span className="text-2xl font-bold text-accent">{analysis.score}</span>
        <span className="text-xs text-zinc-500">/ 1000</span>
      </div>

      <section>
        <h3 className="mb-2 font-display text-[9px] uppercase tracking-wider text-accent">Mana Curve</h3>
        <ManaCurve curve={analysis.mana_curve} />
      </section>

      <section>
        <h3 className="mb-2 font-display text-[9px] uppercase tracking-wider text-accent">Color Identity</h3>
        <ColorPips pips={analysis.color_pips} />
      </section>

      <section className="space-y-1 text-xs text-zinc-400">
        <div className="flex justify-between">
          <span>Playability (ramp/draw by T1)</span>
          <span className="text-zinc-200">{analysis.average_playability}%</span>
        </div>
        <div className="flex justify-between">
          <span>Keepable hand (≥3 lands)</span>
          <span className="text-zinc-200">{analysis.keepable_hand_pct}%</span>
        </div>
      </section>

      {analysis.top_synergies.length > 0 && (
        <section>
          <h3 className="mb-2 font-display text-[9px] uppercase tracking-wider text-accent">
            Top Synergies (DER)
          </h3>
          <ul className="space-y-1 text-xs">
            {analysis.top_synergies.slice(0, 6).map((e) => (
              <li
                key={`${e.card_a}-${e.card_b}`}
                className="flex items-center justify-between rounded border border-edge bg-panel2/70 px-2 py-1"
              >
                <span className="truncate text-zinc-300">
                  {e.card_a} + {e.card_b}
                </span>
                <span className="ml-2 shrink-0 text-accent">
                  {e.der.toFixed(1)}
                  {e.lift && <span className="ml-1 text-red-400">⚡</span>}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <BracketFloorSection view={bracket} />
    </aside>
  );
}

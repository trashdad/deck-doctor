"use client";

import { Fragment, type ReactNode } from "react";
import type { Card, DeckCombos, SpellbookCombo } from "@/lib/types";

/*
 * How a `/deck/combos` response reads, in one place for every surface that shows it
 * (the default Combos panel, the workbench Combos tab, the card explorer): complete,
 * one card away (with what else the combo needs), all named cards in but another card
 * still needed, the Bracket 4 label on two-card combos, and the note when the combo
 * data predates template slots. Each surface chooses only how a card looks.
 */

/** What a combo needs besides its named cards: open template slots, further copies. */
export function alsoNeeds(combo: SpellbookCombo): string[] {
  const out = [...(combo.templates ?? [])];
  const extra = combo.extra_copies ?? 0;
  if (extra > 0) out.push(`${extra} more ${extra === 1 ? "copy" : "copies"} of a card`);
  return out;
}

/** "→ what it makes", and on a two-card combo the Bracket 4 label. */
export function ProducesLine({ combo, className }: { combo: SpellbookCombo; className?: string }) {
  if (combo.produces.length === 0 && !combo.two_card) return null;
  return (
    <p className={className ?? "text-[10px] text-fuchsia-200/90"}>
      {combo.produces.length > 0 && <>→ {combo.produces.join(", ")}</>}
      {combo.two_card && (
        <span
          title="Two cards and nothing else: the bracket rules allow this only in Bracket 4 and above."
          className="ml-1 whitespace-nowrap rounded border border-amber-300/50 px-1 text-[9px] text-amber-200"
        >
          Bracket 4 and above
        </span>
      )}
    </p>
  );
}

const TEMPLATES_UNKNOWN =
  "Template slots unknown: this combo data is older than them, so a combo here may still need another card.";

/** Counts line, plus the note when the combo data cannot say what else a combo needs. */
export function CombosFooter({ data, className }: { data: DeckCombos; className?: string }) {
  const complete = data.complete?.length ?? 0;
  const near = data.near?.length ?? 0;
  const needs = data.needs_template?.length ?? 0;
  return (
    <div className={className}>
      <p className="text-[10px] text-zinc-500">
        {complete} complete · {near} one-away
        {needs > 0 && <> · {needs} {needs === 1 ? "needs" : "need"} another card</>} · Commander Spellbook
      </p>
      {data.templates_known === false && (
        <p data-testid="combos-templates-unknown" className="mt-1 text-[10px] text-amber-200">
          {TEMPLATES_UNKNOWN}
        </p>
      )}
    </div>
  );
}

export interface CombosListsProps {
  data: DeckCombos;
  /** While the first response loads, the "none yet" lines stay hidden. */
  loading?: boolean;
  /** One named card of a combo: a name chip in the rail, an art thumbnail in the panel. */
  renderMember: (card: Card) => ReactNode;
  /** Left of a one-card-away row: the missing card itself (panel). Omitted: nothing. */
  renderMissing?: (card: Card) => ReactNode;
  /** Right of the "add …" line: an add button (rail). Omitted: nothing. */
  renderAction?: (card: Card) => ReactNode;
}

function Heading({ children, first }: { children: ReactNode; first?: boolean }) {
  return (
    <p className={`mb-2 ${first ? "" : "mt-4 "}font-display text-[9px] uppercase tracking-wider text-accent`}>
      {children}
    </p>
  );
}

function Members({ cards, render }: { cards: Card[]; render: (card: Card) => ReactNode }) {
  return (
    <div className="mt-1 flex flex-wrap gap-1">
      {cards.map((m) => (
        <Fragment key={m.id}>{render(m)}</Fragment>
      ))}
    </div>
  );
}

/** The three groups of a `/deck/combos` response. */
export function CombosLists({ data, loading, renderMember, renderMissing, renderAction }: CombosListsProps) {
  const complete = data.complete ?? [];
  const near = data.near ?? [];
  const needs = data.needs_template ?? [];
  return (
    <>
      <Heading first>In your deck ({complete.length})</Heading>
      <div data-testid="combos-complete" className="space-y-2">
        {complete.length === 0 && !loading && (
          <p className="py-3 text-center text-[11px] text-zinc-600">No complete combos yet.</p>
        )}
        {complete.map((c) => (
          <div key={c.combo_id} className="rounded-lg border border-magenta/40 bg-magenta/[0.06] p-2">
            <ProducesLine combo={c} />
            <Members cards={c.members} render={renderMember} />
          </div>
        ))}
      </div>

      <Heading>One card away ({near.length})</Heading>
      <div data-testid="combos-near" className="space-y-2">
        {near.length === 0 && !loading && (
          <p className="py-3 text-center text-[11px] text-zinc-600">No one-card-away combos.</p>
        )}
        {near.map((n) => (
          <div key={n.combo.combo_id} className="rounded-lg border border-accent/50 bg-accent/[0.06] p-2">
            <ProducesLine combo={n.combo} />
            <div className="mt-1 flex items-start gap-2">
              {renderMissing && <div className="w-16 shrink-0">{renderMissing(n.missing)}</div>}
              <div className="min-w-0 flex-1">
                <div className="flex items-start justify-between gap-2">
                  {/* Wraps: a template slot can be long, and nothing else shows it. */}
                  <p className="min-w-0 break-words text-xs font-semibold text-accent">
                    add {[n.missing.name, ...alsoNeeds(n.combo)].join(" + ")}
                  </p>
                  {renderAction?.(n.missing)}
                </div>
                <Members cards={n.combo.members.filter((m) => m.id !== n.missing.id)} render={renderMember} />
              </div>
            </div>
          </div>
        ))}
      </div>

      {needs.length > 0 && (
        <>
          <Heading>Still needs another card ({needs.length})</Heading>
          <div data-testid="combos-needs" className="space-y-2">
            {needs.map((c) => (
              <div key={c.combo_id} className="rounded-lg border border-edge bg-panel2/40 p-2">
                <ProducesLine combo={c} />
                <p className="mt-1 break-words text-xs text-zinc-300">needs {alsoNeeds(c).join(" + ")}</p>
                <Members cards={c.members} render={renderMember} />
              </div>
            ))}
          </div>
        </>
      )}
    </>
  );
}

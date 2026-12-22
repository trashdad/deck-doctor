"use client";

import type { Card, DeckCombos } from "@/lib/types";
import { failedLine } from "@/lib/requestError";
import { CombosFooter, CombosLists } from "@/components/combos/CombosLists";
import { EmptyState } from "./SuggestTab";

export interface CombosTabProps {
  hasCommander: boolean;
  /** `/deck/combos` response (same endpoint DeckCombosPanel uses); undefined = not fetched. */
  data?: DeckCombos;
  loading?: boolean;
  /** Set when the /deck/combos request failed (review F-09); the tab says why. */
  error?: Error | null;
  onAdd?: (card: Card) => void;
  onOpenCard?: (card: Card) => void;
}

function MemberChip({ card, onClick }: { card: Card; onClick?: () => void }) {
  return (
    <button
      type="button"
      title={card.name}
      onClick={onClick}
      className="rounded border border-edge bg-panel2/60 px-1 py-0.5 text-[10px] text-zinc-300 hover:border-accent/60"
    >
      {card.name}
    </button>
  );
}

/** Combos tab — the same lists as DeckCombosPanel (components/combos/CombosLists), fed by the caller's query (§4.6). */
export function CombosTab({ hasCommander, data, loading, error, onAdd, onOpenCard }: CombosTabProps) {
  if (!data) {
    return (
      <EmptyState testid="combos-panel">
        {hasCommander ? (
          error ? (
            <>{failedLine("The combos request", error)}</>
          ) : loading ? (
            <>Checking Commander Spellbook…</>
          ) : (
            <>Combos you have and combos you are one card from, with what each needs.</>
          )
        ) : (
          <>
            No commander → <strong>Pick one</strong> (left) or <strong>paste a list</strong> (Import).
          </>
        )}
      </EmptyState>
    );
  }
  const open = onOpenCard;
  return (
    <div data-testid="combos-panel" className="flex min-h-0 flex-1 flex-col overflow-y-auto p-3 scrollbar-thin">
      <CombosLists
        data={data}
        renderMember={(m) => <MemberChip card={m} onClick={open ? () => open(m) : undefined} />}
        renderAction={
          onAdd
            ? (missing) => (
                <button
                  type="button"
                  onClick={() => onAdd(missing)}
                  className="shrink-0 rounded border border-accent/60 px-2 py-0.5 text-[11px] text-accent hover:bg-accent/10"
                >
                  + Add
                </button>
              )
            : undefined
        }
      />
      <CombosFooter data={data} className="mt-3" />
    </div>
  );
}

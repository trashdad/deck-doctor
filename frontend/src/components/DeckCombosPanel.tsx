"use client";

import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { commandZoneKey, postDeckCombos } from "@/lib/api";
import { useDeck } from "@/store/deck";
import { useRelationshipStore } from "@/store/relationship";
import { CardTile } from "./CardTile";
import { CombosFooter, CombosLists } from "./combos/CombosLists";
import type { Card, DeckCombos, DeckEntry } from "@/lib/types";
import { failedLine } from "@/lib/requestError";

const NO_COMBOS: DeckCombos = { complete: [], near: [] };

function ArtThumb({ card, onClick }: { card: Card; onClick: () => void }) {
  const art = card.image_uris?.normal;
  return (
    <button
      title={card.name}
      onClick={onClick}
      className="h-14 w-10 shrink-0 overflow-hidden rounded border border-edge bg-zinc-900"
    >
      {art ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={art} alt={card.name} loading="lazy" className="h-full w-full object-cover" />
      ) : (
        <span className="block px-0.5 pt-1 text-[7px] leading-tight text-zinc-400">
          {card.name}
        </span>
      )}
    </button>
  );
}

export function DeckCombosPanel({
  isOpen,
  onClose,
  commander,
  entries,
}: {
  isOpen: boolean;
  onClose: () => void;
  commander: Card | null;
  entries: DeckEntry[];
}) {
  const { add } = useDeck();
  const openExplorer = useRelationshipStore((s) => s.open);

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [onClose]);

  const deckSig = entries.map((e) => e.id).sort().join(",");
  const { data, isFetching, isError, error } = useQuery({
    queryKey: ["deck-combos", commander?.id ?? null, commandZoneKey(entries), deckSig],
    queryFn: () => postDeckCombos(entries, commander?.id ?? null),
    enabled: isOpen && entries.length > 0,
    staleTime: 30_000,
  });

  if (!isOpen) return null;

  return (
    <>
      <div className="fixed inset-0 z-[120] bg-black/40" onClick={onClose} />
      <div
        className="fixed right-0 top-0 z-[125] flex h-screen w-[460px] max-w-full flex-col
                   border-l border-accent/30 bg-ink/90 shadow-neon backdrop-blur-md"
        data-testid="deck-combos-panel"
      >
        <div className="flex items-start justify-between border-b border-accent/30 px-4 py-3">
          <div>
            <p className="font-display text-[9px] uppercase tracking-wider text-accent">Combos</p>
            <p className="text-sm font-semibold text-zinc-100">In &amp; near your deck</p>
          </div>
          <button
            onClick={onClose}
            className="rounded p-1 text-zinc-500 transition hover:bg-accent/10 hover:text-accent"
          >
            ✕
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-3 scrollbar-thin">
          {isFetching && !data && (
            <div className="flex items-center justify-center py-12">
              <div className="h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent" />
            </div>
          )}

          {isError && !data && (
            <p className="py-3 text-center text-[11px] text-zinc-500">{failedLine("The combos request", error)}</p>
          )}
          {/* Shared with the workbench Combos tab: complete, one card away (with what else
              it needs), still needs another card, the Bracket 4 label. */}
          {!(isFetching && !data) && !(isError && !data) && (
            <CombosLists
              data={data ?? NO_COMBOS}
              loading={isFetching}
              renderMember={(m) => <ArtThumb card={m} onClick={() => openExplorer(m, "synergy")} />}
              renderMissing={(missing) => (
                <CardTile
                  card={missing}
                  compact
                  badge="missing"
                  onAdd={() => add(missing)}
                  onClick={() => openExplorer(missing, "synergy")}
                />
              )}
            />
          )}
        </div>

        {/* Counts only from a real answer: none while loading or after an error. */}
        {data && <CombosFooter data={data} className="border-t border-accent/30 px-4 py-2" />}
      </div>
    </>
  );
}

"use client";

import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { searchCards, getCommanders } from "@/lib/api";
import type { Card, CommanderSort } from "@/lib/types";
import { useDeck, commanderIdentity, withinIdentity } from "@/store/deck";
import { failedLine } from "@/lib/requestError";
import { canHavePartner } from "@/lib/partners";
import { useUI } from "@/store/ui";
import { CardTile } from "./CardTile";
import { CardInteractive } from "./card/CardInteractive";
import { CardSurface } from "./card/CardSurface";

const COLORS = ["W", "U", "B", "R", "G"] as const;
const COLOR_BG: Record<string, string> = {
  W: "#f8f5e3",
  U: "#3b82f6",
  B: "#5b4a63",
  R: "#ef4444",
  G: "#22c55e",
};
const SORT_LABELS: Record<CommanderSort, string> = {
  popularity: "Most played",
  name: "Name (A–Z)",
  ier: "Efficiency (IER)",
};
type Tab = "search" | "commanders";

/** Compact deck-count label: 1240 → "1.2k". */
function fmtCount(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

/**
 * A Find-grid card (ui/MIGRATION.md step 2): CardInteractive drives the
 * singleton preview / context menu / sheet; the `.dd-actions` child is the
 * hover action bar. Off-color cards (illegal once a commander is set) get no
 * Add action and render in the `offColor` state.
 */
function CardWithMenu({
  card,
  onAdd,
}: {
  card: Card;
  onAdd: (card: Card) => void;
}) {
  const deckCards = useDeck((s) => s.cards);
  const ci = commanderIdentity(deckCards);
  const offColor = ci.size > 0 && !withinIdentity(ci, card);

  return (
    <CardInteractive
      card={card}
      size="tile"
      context="find"
      surfaceId="find"
      primary={offColor ? undefined : () => onAdd(card)}
      state={{ offColor }}
      // Grid cell sizes the tile: width = column, height from the 63:88 aspect
      // ratio (not CardFrame's fixed 160 px, which overflowed the ~144 px columns).
      className="!w-full"
    >
      {!offColor && (
        <div className="dd-actions">
          <button
            type="button"
            title="Add to deck"
            className="text-accent hover:bg-accent/20"
            onClick={(e) => {
              e.stopPropagation();
              onAdd(card);
            }}
          >
            ＋
          </button>
        </div>
      )}
    </CardInteractive>
  );
}

export function SearchPanel({ onAdd }: { onAdd: (card: Card) => void }) {
  const tab = useUI((s) => s.searchTab);
  const setTab = useUI((s) => s.setSearchTab);
  const partnerAskedFor = useUI((s) => s.partnerPick);
  const setPartnerPick = useUI((s) => s.setPartnerPick);
  const setCommander = useDeck((s) => s.setCommander);
  const deckCards = useDeck((s) => s.cards);
  const commanders = useMemo(
    () => Object.values(deckCards).filter((dc) => dc.zone === "Commanders").map((dc) => dc.card),
    [deckCards],
  );
  const existingCommander = commanders[0] ?? null;
  // The commander asked for must still lead alone: the deck may have got its second, or
  // another first, elsewhere (card menu, pivot, undo) since the ask.
  const partnerPick =
    commanders.length === 1 && commanders[0].id === partnerAskedFor && canHavePartner(commanders[0]);
  useEffect(() => {
    if (partnerAskedFor && !partnerPick) setPartnerPick(null);
  }, [partnerAskedFor, partnerPick, setPartnerPick]);
  // Picking from the commander list: in partner-pick mode add a (validated)
  // second commander; otherwise set/replace the primary commander.
  const pickCommander = (card: Card) => {
    if (partnerPick) {
      setCommander(card, true);
      setPartnerPick(null);
    } else {
      setCommander(card, false);
    }
    // Jump to the card search (now ranked for this commander) to build the 99.
    setTab("search");
  };
  const [q, setQ] = useState("");
  // Scryfall-style: search the card NAME or its ORACLE TEXT.
  const [searchField, setSearchField] = useState<"name" | "oracle">("name");
  const [colors, setColors] = useState<string[]>([]);
  const [type, setType] = useState("");
  const [cmdQ, setCmdQ] = useState("");
  const [cmdColors, setCmdColors] = useState<string[]>([]);
  // The search that found the commander would hide its partners, and the other way round.
  // Cleared while rendering, not in an effect: no request goes out with the old colors.
  const [searchedAsPartner, setSearchedAsPartner] = useState(partnerPick);
  if (searchedAsPartner !== partnerPick) {
    setSearchedAsPartner(partnerPick);
    setCmdQ("");
    setCmdColors([]);
  }
  // Default the commander list to the most-popular commanders, highest first.
  const [cmdSort, setCmdSort] = useState<CommanderSort>("popularity");

  const searchQuery = useQuery({
    queryKey: ["cards", q, searchField, colors, type, existingCommander?.id ?? ""],
    queryFn: () =>
      searchCards({
        q: searchField === "name" ? q : "",
        oracle: searchField === "oracle" ? q : "",
        colors: colors.join(""),
        type,
        commander_id: existingCommander?.id,
      }),
    enabled: tab === "search",
  });

  // Server sorts (popularity/name/ier) + filters by color identity; the free-text
  // box filters the returned list instantly client-side (no refetch per keystroke).
  // While choosing a partner it lists the cards the API pairs with the commander, among
  // them Backgrounds, which can never lead a deck alone.
  const partnerFor = partnerPick ? existingCommander?.id : undefined;
  const commandersQuery = useQuery({
    queryKey: ["commanders", cmdColors, cmdSort, partnerFor ?? ""],
    queryFn: () => getCommanders({ colors: cmdColors.join(""), sort: cmdSort, partner_for: partnerFor }),
    staleTime: 60_000,
    enabled: tab === "commanders",
  });

  const commandersList = commandersQuery.data ?? [];
  const filteredCommanders = cmdQ.trim()
    ? commandersList.filter((c) =>
        c.name.toLowerCase().includes(cmdQ.toLowerCase()),
      )
    : commandersList;

  return (
    <section className="flex w-80 shrink-0 flex-col border-r border-accent/30 bg-panel/80 backdrop-blur-sm">
      {/* Tabs */}
      <div className="flex border-b border-accent/30">
        {(["search", "commanders"] as Tab[]).map((t) => (
          <button
            key={t}
            onClick={() => setTab(t)}
            className={[
              "flex-1 py-2 font-display text-[9px] uppercase tracking-wider transition",
              tab === t
                ? "border-b-2 border-accent text-accent"
                : "text-[#9fd0ff] hover:text-cyan",
            ].join(" ")}
          >
            {t === "search" ? "Search" : "Commanders"}
          </button>
        ))}
      </div>

      {tab === "search" ? (
        <>
          <div className="space-y-2 border-b border-accent/30 p-3">
            {/* Scryfall-style field toggle: search by card name or by oracle text. */}
            <div className="flex overflow-hidden rounded-md border border-accent/40 text-[10px] font-bold uppercase tracking-wider">
              {(["name", "oracle"] as const).map((f) => (
                <button
                  key={f}
                  onClick={() => setSearchField(f)}
                  data-testid={`search-field-${f}`}
                  className={`flex-1 py-1.5 transition ${
                    searchField === f
                      ? "bg-gradient-to-r from-magenta to-accent text-[#1a0033]"
                      : "text-[#9fd0ff] hover:text-cyan"
                  }`}
                >
                  {f === "name" ? "Card name" : "Oracle text"}
                </button>
              ))}
            </div>
            <input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              onKeyDown={(e) => {
                // Enter adds the FIRST search result to the deck (Moxfield-style
                // quick-add), then clears the box for the next search. Guarded
                // against an empty result set.
                if (e.key !== "Enter") return;
                const first = searchQuery.data?.[0];
                if (!first) return;
                e.preventDefault();
                onAdd(first);
                setQ("");
              }}
              placeholder={
                searchField === "name" ? "Search by card name…" : "Search oracle text… (e.g. \"draw a card\")"
              }
              className="w-full rounded-md border border-accent/40 bg-ink/70 px-3 py-2 text-sm
                         outline-none focus:border-accent focus:shadow-neon"
            />
            <div className="flex items-center gap-1">
              {COLORS.map((c) => (
                <button
                  key={c}
                  onClick={() =>
                    setColors((cur) =>
                      cur.includes(c) ? cur.filter((x) => x !== c) : [...cur, c],
                    )
                  }
                  className={`h-7 w-7 rounded-full border text-xs font-bold transition ${
                    colors.includes(c)
                      ? "border-accent text-ink"
                      : "border-accent/40 text-[#c8b6ff] hover:border-accent/70"
                  }`}
                  style={{
                    background: colors.includes(c)
                      ? (
                          {
                            W: "#f8f5e3",
                            U: "#3b82f6",
                            B: "#5b4a63",
                            R: "#ef4444",
                            G: "#22c55e",
                          } as Record<string, string>
                        )[c]
                      : "transparent",
                  }}
                >
                  {c}
                </button>
              ))}
              <input
                value={type}
                onChange={(e) => setType(e.target.value)}
                placeholder="type…"
                className="ml-1 w-20 flex-1 rounded-md border border-accent/40 bg-ink/70 px-2 py-1
                           text-xs outline-none focus:border-accent focus:shadow-neon"
              />
            </div>
          </div>

          <CardSurface
            id="find"
            orientation="grid"
            label="Find results"
            // auto-rows-max: `.dd-card` is overflow:hidden, so its automatic minimum
            // height is 0 and plain `auto` rows get squeezed (86 px rows under 223 px
            // cards → tiles overlapped and a neighbour's action bar ate clicks).
            className="grid grid-cols-2 auto-rows-max content-start gap-2 overflow-y-auto p-3 scrollbar-thin"
          >
            {searchQuery.isLoading && (
              <p className="col-span-2 text-xs text-zinc-500">Searching…</p>
            )}
            {searchQuery.error && (
              <p className="col-span-2 text-xs text-red-400">
                API unreachable — start the backend on :8001.
              </p>
            )}
            {searchQuery.data?.map((card) => (
              <CardWithMenu key={card.id} card={card} onAdd={onAdd} />
            ))}
            {searchQuery.data?.length === 0 && (
              <p className="col-span-2 text-xs text-zinc-600">No matches.</p>
            )}
          </CardSurface>
        </>
      ) : (
        <>
          <div className="space-y-2 border-b border-accent/30 p-3">
            <input
              value={cmdQ}
              onChange={(e) => setCmdQ(e.target.value)}
              placeholder="Search commanders…"
              className="w-full rounded-md border border-accent/40 bg-ink/70 px-3 py-2 text-sm
                         outline-none focus:border-accent focus:shadow-neon"
            />
            <div className="flex items-center gap-1">
              {COLORS.map((c) => (
                <button
                  key={c}
                  onClick={() =>
                    setCmdColors((cur) =>
                      cur.includes(c) ? cur.filter((x) => x !== c) : [...cur, c],
                    )
                  }
                  className={`h-7 w-7 rounded-full border text-xs font-bold transition ${
                    cmdColors.includes(c)
                      ? "border-accent text-ink"
                      : "border-accent/40 text-[#c8b6ff] hover:border-accent/70"
                  }`}
                  style={{
                    background: cmdColors.includes(c) ? COLOR_BG[c] : "transparent",
                  }}
                >
                  {c}
                </button>
              ))}
              <select
                value={cmdSort}
                onChange={(e) => setCmdSort(e.target.value as CommanderSort)}
                className="ml-auto rounded-md border border-accent/40 bg-ink/70 px-2 py-1.5 text-[11px]
                           text-zinc-300 outline-none focus:border-accent focus:shadow-neon"
                title="Sort commanders"
              >
                {(Object.keys(SORT_LABELS) as CommanderSort[]).map((s) => (
                  <option key={s} value={s}>
                    {SORT_LABELS[s]}
                  </option>
                ))}
              </select>
            </div>
            {commandersList.length > 0 && (
              <p className="text-[10px] text-zinc-600">
                {filteredCommanders.length} of {commandersList.length} commanders
                {cmdSort === "popularity" && " · by deck count"}
              </p>
            )}
          </div>

          {partnerPick && existingCommander && (
            <div className="flex items-center justify-between gap-2 border-b border-accent/30 bg-accent/10 px-3 py-2">
              <span className="text-[11px] text-accent">
                Pick a valid partner for{" "}
                <span className="font-semibold">{existingCommander.name}</span>
              </span>
              <button
                onClick={() => setPartnerPick(null)}
                className="shrink-0 rounded border border-accent/50 px-1.5 py-0.5 text-[10px] text-accent
                           transition hover:bg-accent/10"
              >
                Cancel
              </button>
            </div>
          )}

          <div className="grid grid-cols-2 auto-rows-max content-start gap-2 overflow-y-auto p-3 scrollbar-thin">
            {commandersQuery.isLoading && (
              <p className="col-span-2 text-xs text-zinc-500">Loading commanders…</p>
            )}
            {commandersQuery.error && !commandersQuery.data && (
              <p className="col-span-2 text-xs text-red-400">{failedLine("The commander list", commandersQuery.error)}</p>
            )}
            {filteredCommanders.map((card) => {
              const decks = card.deck_count ?? 0;
              return (
                <div
                  key={card.id}
                  onClick={() => pickCommander(card)}
                  className="cursor-pointer"
                  data-testid="commander-tile"
                >
                  <CardTile
                    card={card}
                    compact
                    badge={decks > 0 ? `▲ ${fmtCount(decks)}` : undefined}
                  />
                  <p className="mt-0.5 flex items-baseline justify-between px-0.5 text-[9px] leading-tight">
                    <span className="truncate text-zinc-500" title={card.name}>
                      {decks > 0 ? `${decks.toLocaleString()} decks` : "—"}
                    </span>
                    {card.ier != null && (
                      <span className="shrink-0 font-semibold text-accent/70">
                        {card.ier}
                      </span>
                    )}
                  </p>
                </div>
              );
            })}
            {commandersQuery.data && filteredCommanders.length === 0 && (
              <p className="col-span-2 text-xs text-zinc-600">
                {partnerFor ? `No legal partners for ${existingCommander?.name} in the list.` : "No commanders found."}
              </p>
            )}
          </div>
        </>
      )}
    </section>
  );
}

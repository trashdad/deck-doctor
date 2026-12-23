import type { Suggestion, SuggestionResponse } from "./types";

export interface SuggestionSection {
  key: "core" | "fits" | "lands";
  title: string;
  note?: string;
  rows: Suggestion[];
}

/** What the lists on the page are made from, for the "Source:" line and the badge. */
export type SuggestionSource = SuggestionResponse["tier"] | "real_decks";

/**
 * `tier` speaks of `suggestions`, the old single list. That one can be nothing but staples
 * while Core and Fits come from real decks (a deck just begun, no EDHREC page).
 */
export function suggestionSource(data: SuggestionResponse | undefined): SuggestionSource | null {
  if (!data) return null;
  const decks = data.core_source === "commander_decks" || data.core_source === "similar_decks";
  return decks && data.tier === "color_staple" ? "real_decks" : data.tier;
}

/**
 * The /deck/recommend sections with plain headings (plan F7), or null when the response
 * has none (an older back end: show `suggestions` as one list). `skip` drops a card,
 * e.g. one added to the deck since the fetch.
 */
export function suggestionSections(
  data: SuggestionResponse | undefined,
  skip: (id: string) => boolean = () => false,
): SuggestionSection[] | null {
  if (!data || data.core === undefined) return null;
  const keep = (rows?: Suggestion[]) => (rows ?? []).filter((s) => !skip(s.card.id));
  return [
    {
      key: "core",
      title: "Core for this commander",
      note:
        data.core_source === "color_staple"
          ? "No EDHREC page for this commander — generic staples in your colors."
          : data.core_source === "similar_decks"
            ? "No EDHREC page for this commander — what the real decks most like yours play."
            : data.core_source === "commander_decks"
              ? "No EDHREC page for this commander — what its own public decks play."
              : undefined,
      rows: keep(data.core),
    },
    { key: "fits", title: "Fits your deck", rows: keep(data.fits) },
    { key: "lands", title: "Lands", rows: keep(data.lands) },
  ];
}

import type { BracketHandCheck, DeckAnalysis } from "./types";

/** What every surface that prints the bracket shows (StatsSidebar, the workbench header). */
export interface BracketView {
  floor: number;
  /** "Fits the card limits of Bracket N or higher" */
  label: string;
  /** Why the floor is what it is; empty when no card limit was triggered. */
  flags: string[];
  /** What the floor did not test. */
  notChecked: string[];
  /** Cards to look at by hand for what the floor does not count; never part of the floor. */
  handChecks: BracketHandCheck[];
  /** Card names behind the flags, for a details list. */
  gameChangers: string[];
  fastMana: string[];
  twoCardCombos: string[][];
  /** "Game Changers from the card file; rules of 2026-12-14", or "" when unknown. */
  source: string;
  /** True for an API older than the floor: `floor` is its keyword estimate, and card
   * limits were not checked. */
  estimate: boolean;
  /** What the number means: FLOOR_COPY, or ESTIMATE_COPY for an estimate. */
  note: string;
  /** The sentence shown when `flags` is empty. */
  noFlags: string;
}

export const FLOOR_COPY =
  "A floor from card limits (Game Changers, fast mana, two-card combos), not a verdict. Your pod decides the bracket.";

export const ESTIMATE_COPY =
  "An estimate from card text by an older version of the server: card limits (Game Changers, fast mana, two-card combos) were not checked. Your pod decides the bracket.";

/**
 * /deck/analyze → BracketView. An API older than the bracket floor sends only `bracket`
 * and `bracket_reasons` (a keyword estimate): that is shown as an estimate, never as a
 * card-limit floor.
 */
export function bracketView(a: DeckAnalysis): BracketView {
  const f = a.bracket_floor;
  if (!f) {
    return {
      floor: a.bracket,
      label: `Bracket ${a.bracket} or higher (estimate)`,
      flags: a.bracket_reasons ?? [],
      notChecked: [],
      handChecks: [],
      gameChangers: [],
      fastMana: [],
      twoCardCombos: [],
      source: "",
      estimate: true,
      note: ESTIMATE_COPY,
      noFlags: "The older server sent no keyword flags.",
    };
  }
  const triggered = f.game_changers.length + f.fast_mana.length + f.two_card_combos.length > 0;
  const from = f.game_changers_source === "card file" ? "the card file" : `the ${f.game_changers_source}`;
  return {
    floor: f.floor,
    label: f.label.charAt(0).toUpperCase() + f.label.slice(1),
    flags: triggered ? f.reasons : [],
    notChecked: f.not_checked,
    handChecks: a.bracket_check_by_hand ?? [],
    gameChangers: f.game_changers,
    fastMana: f.fast_mana,
    twoCardCombos: f.two_card_combos.map((c) => c.cards),
    source: `Game Changers from ${from}; rules of ${f.rules.effective}`,
    estimate: false,
    note: FLOOR_COPY,
    noFlags: "No Game Changers, fast mana or two-card combos found.",
  };
}

/** A whole BracketView from the header's partial data (the UI-kit gallery sends only
 * `floor` and `flags`): missing lists are empty, and it is read as a floor. */
export function fullBracketView(b: Pick<BracketView, "floor" | "flags"> & Partial<BracketView>): BracketView {
  return {
    label: `Fits the card limits of Bracket ${b.floor} or higher`,
    notChecked: [],
    handChecks: [],
    gameChangers: [],
    fastMana: [],
    twoCardCombos: [],
    source: "",
    estimate: false,
    note: FLOOR_COPY,
    noFlags: "No Game Changers, fast mana or two-card combos found.",
    ...b,
  };
}

/** One line per hand check: "extra turns: Time Warp, Nexus of Fate". */
export function handCheckLines(checks: BracketHandCheck[]): string[] {
  return checks.map((h) => `${h.topic}: ${h.cards.join(", ")}`);
}

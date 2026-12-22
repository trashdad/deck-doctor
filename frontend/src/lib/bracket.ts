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
}

export const FLOOR_COPY =
  "A floor from card limits (Game Changers, fast mana, two-card combos), not a verdict. Your pod decides the bracket.";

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
  };
}

/** One line per hand check: "extra turns: Time Warp, Nexus of Fate". */
export function handCheckLines(checks: BracketHandCheck[]): string[] {
  return checks.map((h) => `${h.topic}: ${h.cards.join(", ")}`);
}

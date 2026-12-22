import type { Card } from "./types";

/**
 * May this card lead a deck on its own? The API decides: every card it sends carries
 * `is_commander` from the back end's one rule (backend/app/commanders.py: front face
 * only; legendary creature, Vehicle, or Spacecraft with power and toughness; or text that
 * says it can be your commander; never a Background alone or a meld result).
 *
 * Card objects saved in the browser before the API sent the flag (the persisted working
 * deck) lack it. For those only, the test the front end used before stands.
 */
export function canLead(card: Card): boolean {
  if (typeof card.is_commander === "boolean") return card.is_commander;
  return (card.type_line ?? "").includes("Legendary Creature");
}

/**
 * The colors this card gives a command zone it stands in. The API decides
 * (`commander_identity`, backend app/commanders.commander_identity): all five for a card
 * that chooses its color, such as Faceless One (owner ruling of 2026-12-22). Card objects
 * saved before the API sent it fall back to their color identity, as before.
 */
export function zoneColors(card: Card): string[] {
  return card.commander_identity ?? card.color_identity ?? [];
}

/** The colors of a whole command zone, in WUBRG order: what each commander gives, together. */
export function zoneIdentity(commanders: Card[]): string[] {
  const gives = new Set(commanders.flatMap(zoneColors));
  return ["W", "U", "B", "R", "G"].filter((c) => gives.has(c));
}

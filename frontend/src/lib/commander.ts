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

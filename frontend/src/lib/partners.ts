import type { Card } from "./types";

/**
 * May these two cards lead a deck together? The API decides: every card it sends carries
 * `partner_seeks` and `partner_fills`, from the back end's one rule
 * (backend/app/commanders.partner_tokens, CR 702.124), and two cards pair when one's
 * `partner_seeks` shares a word with the other's `partner_fills`. The front end only
 * compares the two lists.
 *
 * Card objects saved in the browser before the API sent the fields (the persisted working
 * deck) lack them. For a pair with such a card, and only then, the text test the front end
 * used before stands (`savedKind`).
 */
type Stated = Card & { partner_seeks: string[]; partner_fills: string[] };
const stated = (card: Card): card is Stated => Array.isArray(card.partner_seeks) && Array.isArray(card.partner_fills);
const meets = (a: Stated, b: Stated) => a.partner_seeks.some((t) => b.partner_fills.includes(t));

/** Can this card legally take a second (partner) commander at all? */
export function canHavePartner(card: Card): boolean {
  if (stated(card)) return card.partner_seeks.length > 0 || card.partner_fills.length > 0;
  return savedKind(card) !== null;
}

/** Is `candidate` a legal partner for `commander`? */
export function isValidPartner(candidate: Card, commander: Card): boolean {
  if (candidate.id === commander.id) return false;
  if (stated(candidate) && stated(commander)) return meets(candidate, commander) || meets(commander, candidate);
  return savedPair(candidate, commander);
}

// ---- cards saved before the API sent the fields ----------------------------------

type SavedKind =
  | { kind: "with"; name: string }
  | { kind: "partner" | "chooseBg" | "background" | "friends" | "doctor" | "companion" };

function savedKind(card: Card): SavedKind | null {
  const text = (card.oracle_text ?? "").toLowerCase();
  const type = (card.type_line ?? "").toLowerCase();

  const withMatch = text.match(/partner with ([^\n.,(]+)/);
  if (withMatch) return { kind: "with", name: withMatch[1].trim() };
  if (text.includes("choose a background")) return { kind: "chooseBg" };
  if (type.includes("background")) return { kind: "background" };
  if (text.includes("friends forever")) return { kind: "friends" };
  if (text.includes("doctor's companion")) return { kind: "companion" };
  if (type.includes("time lord doctor")) return { kind: "doctor" };
  // Plain Partner is a line of its own. "Partner—Survivors" and its kind are other
  // abilities: not offered here (adding the card again brings the API's fields).
  if (/^partner(?=\s*(\(|$))/m.test(text)) return { kind: "partner" };
  return null;
}

const SAVED_MATCH: Record<Exclude<SavedKind["kind"], "with">, SavedKind["kind"]> = {
  partner: "partner",
  chooseBg: "background",
  background: "chooseBg",
  friends: "friends",
  doctor: "companion",
  companion: "doctor",
};

function savedPair(candidate: Card, commander: Card): boolean {
  const a = savedKind(commander);
  const b = savedKind(candidate);
  if (!a || !b) return false;
  if (a.kind !== "with") return SAVED_MATCH[a.kind] === b.kind;
  // The named partner pairs back; match by name in either direction.
  return candidate.name.toLowerCase() === a.name || (b.kind === "with" && commander.name.toLowerCase() === b.name);
}

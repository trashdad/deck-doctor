import type { Card } from "./types";

/**
 * May these two cards lead a deck together? The API decides: every card it sends carries
 * `partner_seeks` and `partner_fills`, from the back end's one rule
 * (backend/app/commanders.partner_tokens, CR 702.124), and two cards pair when one's
 * `partner_seeks` shares a word with the other's `partner_fills`. The front end only
 * compares the two lists.
 *
 * Card objects saved in the browser before the API sent the fields (the persisted working
 * deck) lack them. For those, and only those, `savedTokens` reads the same two lists off
 * the card's text.
 */
type Tokens = { seeks: string[]; fills: string[] };

const tokens = (card: Card): Tokens =>
  Array.isArray(card.partner_seeks) && Array.isArray(card.partner_fills)
    ? { seeks: card.partner_seeks, fills: card.partner_fills }
    : savedTokens(card);

/** Can this card legally take a second (partner) commander at all? */
export function canHavePartner(card: Card): boolean {
  const { seeks, fills } = tokens(card);
  return seeks.length > 0 || fills.length > 0;
}

/** Is `candidate` a legal partner for `commander`? */
export function isValidPartner(candidate: Card, commander: Card): boolean {
  if (candidate.id === commander.id) return false;
  const [a, b] = [tokens(candidate), tokens(commander)];
  return a.seeks.some((t) => b.fills.includes(t)) || b.seeks.some((t) => a.fills.includes(t));
}

/** The two lists for a card saved before the API sent them, in the API's own words. */
function savedTokens(card: Card): Tokens {
  const seeks: string[] = [];
  const fills: string[] = [];
  const both = (token: string) => void (seeks.push(token), fills.push(token));
  const type = (card.type_line ?? "").split(" // ")[0];
  const lines = (card.oracle_text ?? "").split("\n").map((l) => l.replace(/\s*\([^)]*\)\s*$/, "").trim());
  // Only a card that can lead a deck brings its partner ability to the command zone.
  const leads = /Legendary/.test(type) || lines.some((l) => l.endsWith("can be your commander."));

  for (const line of leads ? lines : []) {
    if (line === "Partner") both("partner");
    else if (line.startsWith("Partner with "))
      both(`partner with: ${[card.name.split(" // ")[0], line.slice("Partner with ".length)].map((n) => n.toLowerCase()).sort().join(" + ")}`);
    else if (line.startsWith("Partner—")) both(line.toLowerCase());
    else if (line === "Friends forever") both("partner—friends forever");
    else if (line === "Choose a Background") seeks.push("background");
    else if (line === "Doctor's companion") seeks.push("time lord doctor");
  }
  if (/Legendary .*Enchantment.*— .*Background/.test(type)) fills.push("background");
  if (/Legendary .*Creature — Time Lord Doctor$/.test(type)) fills.push("time lord doctor");
  return { seeks, fills };
}

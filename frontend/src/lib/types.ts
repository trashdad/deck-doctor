// Shared data contract — keep in lockstep with backend/app/models.py.

export interface User {
  id: number;
  username: string;
  is_admin?: boolean;
  /** Subscription tier. "mythic" unlocks the IER algorithm reveal. Placeholder
   * until a real tier/Patreon system exists — admins are treated as mythic. */
  tier?: "free" | "mythic";
}

export interface Card {
  id: string;
  name: string;
  cmc: number;
  type_line: string;
  oracle_text: string;
  colors: string[];
  color_identity: string[];
  power: string | null;
  toughness: string | null;
  keywords: string[];
  image_uris: { normal?: string } | null;
  ier: number | null;
  mechanic_tags: string[];
  /** Fine-grained semantic tags (e:gain_life, k:lifelink, …) — the same vocabulary
   * template themes use, so the Engine Board can match a card to an engine. */
  semantic_tags?: string[];
  /** True if this card can reasonably end the game on its own (a win condition). */
  wincon?: boolean;
  /** Commander popularity = corpus decks led by this card (commanders only). */
  deck_count?: number | null;
  /** A Game Changer under the bracket rules: the card file's flag, else the dated list. */
  game_changer?: boolean;
  /** May lead a deck on its own (backend app/commanders.is_commander). Absent on card
   * objects saved before the API sent it: see lib/commander.ts. */
  is_commander?: boolean;
  /** The colors this card gives a command zone it stands in (backend
   * app/commanders.commander_identity): all five for a card that chooses its color, such
   * as Faceless One (owner ruling of 2026-12-22); else its color identity. Absent on card
   * objects saved before the API sent it: see lib/commander.ts. */
  commander_identity?: string[] | null;
  /** What this card pairs by as one of two commanders (backend
   * app/commanders.partner_tokens): two cards pair when one's `partner_seeks` shares a
   * word with the other's `partner_fills`. Absent on card objects saved before the API
   * sent them: see lib/partners.ts. */
  partner_seeks?: string[] | null;
  partner_fills?: string[] | null;
}

export type CommanderSort = "popularity" | "name" | "ier";

export interface SynergyEdge {
  card_a: string;
  card_b: string;
  css: number;
  der: number;
  lift: boolean;
}

// ---- SP5 suggestions ----
export interface Reason {
  signal: string; // "edhrec" | "edhrec_inclusion" | "cooccurrence" | "similar_decks" | "commander_decks" | "synergy" | "engine" | "staple"
  detail: string;
  value: number;
}

export interface Suggestion {
  card: Card;
  score: number;
  reasons: Reason[];
  /** Adding the card would raise the deck's bracket floor to this (absent: older back end). */
  raises_floor_to?: number | null;
  floor_reason?: string | null;
}

export interface SuggestionResponse {
  tier: "edhrec" | "cooccurrence" | "color_staple";
  suggestions: Suggestion[];
  /** Two lists and lands apart (plan F7); absent from an older back end. */
  core?: Suggestion[];
  core_source?: "edhrec" | "similar_decks" | "commander_decks" | "color_staple" | null;
  fits?: Suggestion[];
  lands?: Suggestion[];
}

// ---- Card Upgrade Finder ----
export interface UpgradeOption {
  card: Card;
  score: number;
  efficiency_gain: number | null; // candidate IER - target IER; null if either is unknown
  similarity: number; // 0..1 functional similarity to the target
  reasons: Reason[];
}

export interface UpgradeResponse {
  target: Card | null;
  options: UpgradeOption[];
}

export interface SweepSwap {
  target: Card;
  weakness: number; // cut contribution (lower = weaker)
  weakness_reasons: Reason[];
  options: UpgradeOption[];
}

export interface UpgradeSweepResponse {
  swaps: SweepSwap[];
}

// ---- SP4 relationship explorer ----
export type RelationshipAxis = "similar" | "synergy" | "cooccurrence";

export interface RelationshipNeighbor {
  card: Card;
  metric: number;
}

export interface EngineGroup {
  engine_id: string;
  kind: string;
  asserted: boolean;
  candidate: boolean;
  members: Card[];
}

export interface PairScoreFull {
  a: string;
  b: string;
  ier_a: number;
  ier_b: number;
  css: number;
  der: number;
  lift: boolean;
  relationship: {
    similarity: number;
    synergy_ab: number;
    synergy_ba: number;
    anti_synergy: number;
    combo: boolean;
    combo_id: string | null;
  } | null;
  cooccurrence: {
    co_count: number;
    lift: number;
    jaccard: number;
    support: number;
  } | null;
}

// ---- SP6: deck persistence ----
export interface DeckSummary {
  id: string;
  name: string;
  commander_id: string | null;
  card_count: number;
  updated_at: string;
}

export interface DeckCardOut {
  card: Card;
  zone: string;
  quantity: number;
}

export interface DeckDetail {
  id: string;
  name: string;
  commander_id: string | null;
  created_at: string;
  updated_at: string;
  cards: DeckCardOut[];
}

export interface ImportResult {
  deck: DeckDetail;
  unresolved: string[];
}

// ---- SP7: Commander Spellbook ----
export interface SpellbookCombo {
  combo_id: string;
  identity: string;
  popularity: number | null;
  description: string;
  produces: string[];
  mana_needed: string;
  members: Card[];
  /** Template slots still to fill besides the named cards ("Creature with haste"). */
  templates?: string[];
  /** Named copies needed beyond one of each card. */
  extra_copies?: number;
  /** Two named cards and nothing else: the brackets allow it only from Bracket 4. */
  two_card?: boolean;
}

export interface NearCombo {
  /** `combo.templates` says what it needs besides `missing`. */
  combo: SpellbookCombo;
  missing: Card;
}

export interface DeckCombos {
  complete: SpellbookCombo[];
  near: NearCombo[];
  /** Every named card is in the deck, but a template slot or a further copy is not. */
  needs_template?: SpellbookCombo[];
  /** false: the combo data predates template slots, so none are listed. */
  templates_known?: boolean;
}

// ---- SP8: deck doctor ----
export interface CompletionAdd {
  card: Card;
  zone: string;
  quantity: number;
  reason: string;
}

export interface CompleteResponse {
  added: CompletionAdd[];
  final_size: number;
  /** Lands beyond the template's (/deck/complete only), and other cards beyond those that fit
   * beside them, that the deck already had. Absent from an older back end. */
  lands_over?: number | null;
  nonlands_over?: number | null;
}

export interface Cut {
  card: Card;
  contribution: number;
  reasons: Reason[];
  /** Why the card is weak in this deck, as a sentence. Null from an older back end. */
  reason?: string | null;
}

export interface CutsResponse {
  cuts: Cut[];
}

// ---- SP9: synergy graph ----
export interface GraphNode {
  id: string;
  name: string;
  ier: number | null;
  category: string;
  image: string | null;
}

export interface GraphEdge {
  a: string;
  b: string;
  kind: "combo" | "synergy" | "cooccurrence";
  weight: number;
}

export interface GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface DeckEntry {
  id: string;
  zone: string;
  quantity: number;
}

// ---- Template system + dual-theme composite ----
export interface TemplateInfo {
  id: string;
  name: string;
  source: string;
  counts: Record<string, number>; // doctor keys: land/ramp/card_draw/removal/board_wipe
  notes: string;
}

export interface ThemeInfo {
  id: string;
  label: string;
  tags: string[];
}

export interface TemplatesResponse {
  templates: TemplateInfo[];
  themes: ThemeInfo[];
}

export interface ThemeSuggestion {
  card: Card;
  score: number;
  themes_matched: number;
}

export interface ThemeSuggestResponse {
  cards: ThemeSuggestion[];
  total: number;
  has_more: boolean;
}

/** The 5 Deck-Doctor composition categories, in display order. */
export const TEMPLATE_CATEGORIES = [
  "land",
  "ramp",
  "card_draw",
  "removal",
  "board_wipe",
] as const;
export type TemplateCategory = (typeof TEMPLATE_CATEGORIES)[number];

export interface Vital {
  label: string;
  score: number; // 0–100
}

export interface DeckDiagnosis {
  score: number; // 0–100 overall
  verdict: string; // CRITICAL | UNSTABLE | FAIR | STABLE | OPTIMAL | "—"
  vitals: Vital[];
}

/** /deck/analyze `bracket_floor` (backend brackets.DeckFacts.as_dict): the lowest
 * bracket whose card limits the deck fits. A floor, never a verdict. */
export interface BracketFloor {
  floor: number;
  floor_name: string;
  /** "fits the card limits of Bracket N or higher" */
  label: string;
  reasons: string[];
  game_changers: string[];
  fast_mana: string[];
  two_card_combos: { combo_id: string; cards: string[]; produces: string[] }[];
  /** What the floor did not test (extra turns, mass land denial, …). */
  not_checked: string[];
  /** "card file" | "list saved <date>" */
  game_changers_source: string;
  rules: { effective: string; source: string; source_url: string };
}

/** Cards whose wording matches something the floor does not count. Not part of the floor. */
export interface BracketHandCheck {
  topic: string;
  cards: string[];
  note: string;
}

export interface DeckAnalysis {
  card_count: number;
  mana_curve: { cmc: number; count: number }[];
  color_pips: Record<string, number>;
  type_counts: Record<string, number>;
  efficiency: number;
  impact: number;
  average_playability: number;
  score: number;
  /** The floor (= bracket_floor.floor); kept for old clients. */
  bracket: number;
  bracket_reasons: string[];
  /** Absent from an API older than the bracket floor. */
  bracket_floor?: BracketFloor | null;
  bracket_check_by_hand?: BracketHandCheck[];
  top_synergies: SynergyEdge[];
  keepable_hand_pct: number;
}

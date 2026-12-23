import type { Reason } from "@/lib/types";
import type { CardContext } from "@/store/ui";
import { formatSignal } from "@/lib/formatSignal";

/*
 * Sentence templates for plan §5.1. Pure. Templates only re-phrase what the
 * backend's `detail` string already says; any number is parsed from `detail`
 * or taken from `value` at the precision the backend returned. Unknown
 * signals fall back to `detail` verbatim — never hidden, never invented.
 */

export interface SourceInfo {
  label: string;
  /** false → the backend sent a signal this UI has no product name for. */
  known: boolean;
}

/**
 * Product names for the backend's signal ids. Unknown ids are labelled OTHER in
 * the row (raw ids never show in product copy); the evidence list names them.
 * The "engine" signal carries both known combos ("completes combo…") and cards
 * mined from card text that feed each other ("completes cycle engine…"): only the
 * first is a COMBO, so `detail` decides; without it the chip says ENGINE.
 */
export function sourceInfo(signal: string, detail?: string): SourceInfo {
  switch (signal) {
    case "edhrec":
    case "edhrec_inclusion":
      return { label: "EDHREC", known: true };
    case "cooccurrence":
      return { label: "REAL DECKS", known: true };
    case "similar_decks":
      return { label: "SIMILAR DECKS", known: true };
    case "commander_decks":
      return { label: "COMMANDER DECKS", known: true };
    case "synergy":
      return { label: "MECHANICS", known: true };
    case "engine":
      return { label: /^\s*completes\s+combo\b/i.test(detail ?? "") ? "COMBO" : "ENGINE", known: true };
    case "staple":
      return { label: "STAPLE", known: true };
    default:
      return { label: "OTHER", known: false };
  }
}

/** Signals that name EDHREC in product copy. */
const EDHREC_SIGNALS = new Set(["edhrec", "edhrec_inclusion"]);

/**
 * Honesty guard (docs/plans/2026-11-24-edhrec-compliance.md): an EDHREC-labelled
 * reason only counts as evidence when it carries a positive number. The backend
 * never emits one when the DECKDOCTOR_EDHREC_SIGNAL switch is off or the
 * commander has no EDHREC rows; a zero/missing value means "no EDHREC data", so
 * the UI must not show an "EDHREC" chip or sentence for it. Other signals pass.
 */
export function hasSignalEvidence(r: Reason): boolean {
  if (!EDHREC_SIGNALS.has(r.signal)) return true;
  return typeof r.value === "number" && Number.isFinite(r.value) && r.value > 0;
}

/* Numbers live in chips, not in sentence copy (§3.5): a trailing "(… -0.15)" style
   parenthetical from the backend is dropped from the sentence — the evidence list
   still shows the raw detail. */
const stripParenNumbers = (s: string) => s.replace(/\s*\([^()]*-?\d[^()]*\)\s*$/, "").trim();

const pctIn = (detail: string): string | null => {
  const m = detail.match(/(\d+(?:\.\d+)?)\s?%/);
  return m ? `${m[1]} %` : null;
};
const countOfYours = (detail: string): string | null => {
  const m = detail.match(/(\d+)\s+of your/);
  return m ? m[1] : null;
};

export function reasonSentence(r: Reason, commanderName: string | null, context: CardContext = "suggest"): string {
  const detail = (r.detail ?? "").trim();
  // The back end names whose page the number is from; with two commanders that is both.
  const cmd = detail.match(/^(?:in \S+% of (.+) decks on EDHREC|EDHREC synergy with (.+))$/)?.slice(1).find(Boolean)
    ?? commanderName ?? "this commander";
  // No positive EDHREC number → say so plainly; never imply EDHREC backs the card.
  if (!hasSignalEvidence(r)) return `No inclusion data for ${cmd}.`;
  // Cuts: "EDHREC: in 50% of this commander's decks (synergy -0.15)" → the inclusion
  // sentence; the synergy number stays in the chip / evidence list.
  if (context === "cut" && r.signal === "edhrec") {
    const pct = pctIn(detail);
    const several = detail.match(/((?:one of )?your (?:two )?commanders') decks/)?.[1];
    if (pct) return several ? `In ${pct} of ${several} decks on EDHREC.` : `In ${pct} of ${cmd}'s EDHREC decks.`;
    return stripParenNumbers(detail) || `EDHREC signal for ${cmd}.`;
  }

  switch (r.signal) {
    case "edhrec":
      return `Signature card for ${cmd} on EDHREC.`;
    case "edhrec_inclusion": {
      const pct = pctIn(detail);
      return pct ? `In ${pct} of ${cmd}'s EDHREC decks.` : detail;
    }
    case "cooccurrence": {
      const n = countOfYours(detail);
      return n ? `Real decks run it with ${n} of your cards.` : "Real decks run it with your cards.";
    }
    case "similar_decks":
      // "7 of the 10 decks most like yours play it", said as the back end counts it.
      return detail ? `${detail[0].toUpperCase()}${detail.slice(1)}.` : "Decks most like yours play it.";
    case "commander_decks":
      // "3 of the 4 public decks we have for this commander play it", likewise.
      return detail ? `${detail[0].toUpperCase()}${detail.slice(1)}.` : `Public decks of ${cmd} play it.`;
    case "synergy": {
      const n = countOfYours(detail);
      return n ? `Its mechanics fit ${n} of your cards.` : "Its mechanics fit cards you already run.";
    }
    case "engine": {
      // "completes combo → Infinite mana: A + B" | "completes combo: A + B" (known combos)
      // | "completes cycle engine: A + B" | "completes chain engine: A + B" (mined from
      // card text: cards that feed each other, never a proven combo).
      const m = detail.match(/^completes\s+([^:]*?)(?:\s*→\s*([^:]+))?:\s*(.+)$/i);
      if (m) {
        const members = m[3].trim();
        const produces = m[2]?.trim();
        const kind = m[1].trim().toLowerCase();
        if (kind.endsWith("engine")) {
          const shape = kind.startsWith("cycle") ? "a loop" : "a chain";
          return `Completes ${shape} of cards that feed each other (read from card text, not a known combo): ${members}.`;
        }
        return `Completes a combo you are one card from: ${members}${produces ? ` → ${produces}` : ""}.`;
      }
      return detail;
    }
    case "staple":
      return "Format staple in your colors — not deck-specific.";
    default:
      return stripParenNumbers(detail);
  }
}

/** Value for chips / evidence rows: ≤2 decimals, float noise removed (lib/formatSignal). */
export function reasonValue(r: Reason): string {
  return formatSignal(r.value);
}

/**
 * The reasons to show, in the back end's order: it puts the one that added most to the
 * card's place first, and that one makes the sentence. Values of different signals are not
 * comparable, so the page never sorts by them. EDHREC reasons without evidence
 * (`hasSignalEvidence`) are dropped, so no "EDHREC" chip shows for a signal that is off or
 * absent.
 */
export function shownReasons(reasons: Reason[]): Reason[] {
  return reasons.filter(hasSignalEvidence);
}

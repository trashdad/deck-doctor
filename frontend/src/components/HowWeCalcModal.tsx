"use client";

import { useEffect, type ReactNode } from "react";

function Part({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section>
      <h3 className="mb-1.5 font-display text-base font-semibold text-accent">{title}</h3>
      <div className="space-y-2">{children}</div>
    </section>
  );
}

function Points({ items }: { items: { name?: string; text: ReactNode }[] }) {
  return (
    <ul className="space-y-1.5 pl-1">
      {items.map((it, i) => (
        <li key={i} className="flex gap-2">
          <span className="text-accent" aria-hidden="true">
            •
          </span>
          <span>
            {it.name && <strong className="font-semibold text-zinc-100">{it.name}. </strong>}
            {it.text}
          </span>
        </li>
      ))}
    </ul>
  );
}

/**
 * "HOW WE CALC": what the code does, in plain words. Every sentence here is checked
 * against the back end: suggest.py (the lists, the weights, the combo rules), brackets.py
 * (the floor), doctor.py, cut_to_100.py and manabase.py (complete, cuts, lands), upgrade.py
 * (Tune-up). Change those and this text goes with them; the weights are pinned by
 * backend/tests/test_suggest_two_lists.py.
 */
export function HowWeCalcModal({
  isOpen,
  onClose,
}: {
  isOpen: boolean;
  onClose: () => void;
}) {
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [onClose]);

  if (!isOpen) return null;

  return (
    <div
      className="fixed inset-0 z-[170] flex items-center justify-center bg-black/70 p-4"
      onClick={onClose}
      data-testid="how-we-calc"
    >
      <div
        className="flex max-h-[88vh] w-full max-w-3xl flex-col rounded-2xl border border-accent/50 bg-ink/90 shadow-neon backdrop-blur-md"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-accent/30 px-6 py-4">
          <div>
            <p className="arcade-bevel text-sm">How We Calc</p>
            <p className="text-[11px] uppercase tracking-widest text-zinc-500">
              What&apos;s actually behind the numbers
            </p>
          </div>
          <button
            onClick={onClose}
            className="rounded-lg p-1.5 text-zinc-500 transition hover:bg-accent/10 hover:text-accent"
            aria-label="Close"
          >
            ✕
          </button>
        </div>

        {/* Body */}
        <div className="space-y-5 overflow-y-auto px-6 py-5 text-[13px] leading-relaxed text-zinc-300 scrollbar-thin">
          <section className="rounded-lg border border-accent/30 bg-accent/5 p-4">
            <p>
              <span className="font-semibold text-accent">Short version:</span> suggestions are read from
              four places: what decks of your commander play on EDHREC, real decklists (which cards they
              play together, and what the ones most like yours play), what the card texts do for each
              other, and known combos. EDHREC counts for the most: it alone decides Core when it has a
              page for your commander, and it weighs the most in Lands, so expect popular cards there.
              Fits your deck goes by your own cards first, and so does Core when EDHREC has no page.
              Nothing here plays your deck or knows your table.
            </p>
          </section>

          <Part title="The three lists of suggestions">
            <Points
              items={[
                {
                  name: "Core for this commander",
                  text: "Cards other than lands that decks of this commander play and yours does not, in the order of how many of those decks on EDHREC play them. Nothing else counts here. If EDHREC has no page for your commander, this list shows what the 20 real decks most like yours play instead, and says so: decks of your commander, which count double, and of other commanders in the same colors. Before you choose a card other than a land there is nothing to compare: until then the list goes by all public decks we have for your commander (of two commanders: decks that play both, else decks that play one of them as a card). If we have no such deck, it shows generic staples in your colors, only half as many.",
                },
                {
                  name: "Fits your deck",
                  text: "Cards ranked against the ones you already have. What counts for the most is what the 10 real decks most like yours play and yours does not. Decks are alike when they share cards other than lands, and rare cards count more than ones everybody plays. We look among decks of your commander and, when there are fewer than 100 decks of it to compare, also among other commanders' decks in the same colors. That is a small popularity count with your commander; how many of all its decks on EDHREC play the card is left to Core and Lands. Next come how often real decks play the card together with yours, beyond what chance would give, how much more this commander's decks play it than other decks do, whether the card texts work together (one makes what the other uses), and combos. If we have no deck like yours, only these count. For a commander without an EDHREC page, the decks we have for it stand in for the 10 until you choose a card other than a land. A card shown in Core is not repeated.",
                },
                {
                  name: "Lands",
                  text: "Non-basic lands, ranked on all four places at once, EDHREC the largest. If there are too few, the most-played lands in your colors fill the list.",
                },
              ]}
            />
            <p>The first line under a card names what added the most to its place in that list.</p>
            <p>
              Suggestions do not use the efficiency score. They do not check whether you have enough ramp,
              card draw or removal, and they can offer you several cards that do the same job. For a deck
              with two commanders, a card gets the better of its two EDHREC numbers, unless EDHREC has a page
              for the pair.
            </p>
          </Part>

          <Part title="When a combo moves a card up">
            <p>
              A card gets a bonus when it is the one card you are missing for a known combo, and the combo
              names every card it needs. A card that would complete any combo of only two cards gets the bonus only
              when your deck already fits Bracket 4 or higher. At most three cards per list hold their place
              through the bonus alone.
            </p>
            <p>
              A smaller bonus goes to a card that closes a loop or chain we read from card texts. Those are
              not known combos, and the line under the card says so.
            </p>
          </Part>

          <Part title="The bracket number">
            <p>
              &ldquo;≥ Bracket 3&rdquo; means your deck breaks no card limit of Bracket 3 but breaks one of
              every bracket below it. It is a floor: the deck may belong higher. We count Game Changers,
              permanent fast mana and two-card combos. We do not count extra turns or mass land denial, a
              third combo piece that is easy to find, or how fast the deck wins.
            </p>
            <p>
              A label like &ldquo;Bracket 4+&rdquo; on a suggestion means that adding the card would raise that
              floor. Point at the label to see why. It does not move the card up or down.
            </p>
          </Part>

          <Part title="The efficiency score">
            <p>
              Efficiency rates a card by itself: what it gives you for what it costs, from its mana cost, the
              cards it gets you and its stats. It knows nothing about your deck, so a high score can still be
              the wrong card for you. Tune-up and &ldquo;Swap for a better card&rdquo; use it. Suggestions and
              cuts do not.
            </p>
          </Part>

          <Part title="Completing a deck, cutting, and lands">
            <Points
              items={[
                {
                  name: "Complete my deck",
                  text: "Fills toward a number of lands, ramp, card draw, removal and board wipes (your template, if you picked one). It takes the best card from one ranked list in which EDHREC counts for the most, scores a card half as much again while its role is short, and stops adding to a role that is full. Then it adds up to 12 of the most-played non-basic lands in your colors, and basics split by the mana symbols in your cards.",
                },
                {
                  name: "Cuts",
                  text: "Rates each card on three things: popularity, being played with your other cards, and texts that work together. The lowest come first, and the first line says where the card falls furthest below your deck's average. Your commander and the cards of a complete combo are never listed. The Cuts tab also looks at roles you have too much of and at crowded mana costs, and it can cut lands: a non-basic land is rated only on how popular it is overall, and basics are all rated the same.",
                },
                {
                  name: "Fill in my lands",
                  text: "Adds the most-played lands that suit your colors, skips those priced above your cap, leaves room for basics, and splits the basics the same way. Neither this nor Complete my deck adds cards past 100.",
                },
              ]}
            />
          </Part>

          <Part title="Where the data comes from">
            <Points
              items={[
                { text: "Card texts, colors and what is legal in Commander: Scryfall." },
                { text: "Which cards are played together, and what decks like yours play: decklists real people built." },
                { text: "How often a commander's decks play a card: EDHREC." },
                { text: "Combos: Commander Spellbook, and a short list of our own." },
              ]}
            />
            <p>
              The links between cards are worked out ahead of time. The lists are put together again each time
              your deck changes.
            </p>
          </Part>

          <section className="rounded-lg border border-cyan/30 bg-cyan/5 p-4">
            <h3 className="mb-1.5 font-display text-base font-semibold text-accent">What to keep in mind</h3>
            <p>
              Most of this measures what other people play. A new card, a rare one or an odd idea scores low
              because few decks have it, not because it is bad.
            </p>
          </section>
        </div>

        {/* Footer */}
        <div className="flex justify-end border-t border-accent/30 px-6 py-3">
          <button
            onClick={onClose}
            className="rounded-lg border border-accent/50 bg-accent/10 px-4 py-1.5 text-xs font-semibold
                       text-accent transition hover:bg-accent/25"
          >
            Got it
          </button>
        </div>
      </div>
    </div>
  );
}

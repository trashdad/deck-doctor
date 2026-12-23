import { test, expect, type Locator, type Page } from "@playwright/test";
import path from "node:path";
import { API_PREFIX, FX, SEEDED_COUNT, analyzeFloorResponse, analyzeNoFlagsResponse, analyzeResponse, analyzeThreeFlagsResponse, deckLedBy, mockBackend, partnerDeckState, pivotEmptyResponse, seedDeckStorage, sectionsRecommendResponse, seededDeckState, withGameChanger, zoneFor, type Card, type MockCalls } from "./fixtures/live";

/*
 * LIVE app (/deck-doctor) with every backend call mocked via page.route — no :8001.
 * Projects: live-mock-desktop (1440×900), live-mock-mobile (390×844, touch).
 * Fixtures: tests/fixtures/live (real cards copied from data/cards.json).
 * Screenshots: docs/plans/screens/live-*.png
 */

const SCREENS = path.resolve(__dirname, "..", "docs", "plans", "screens");
const shot = (name: string) => path.join(SCREENS, `live-${name}.png`);

const PREVIEW = '[data-testid="card-preview"]';
const MENU = '[data-testid="card-menu"] [role="menu"]';
const FIND = '[data-surface="find"]';
const FIND_CARD = `${FIND} [data-card-id]`;
const BOARD_CARD = '[data-testid="engine-col-neutral"] [data-card-id][data-context="deck"]';

type Box = { x: number; y: number; width: number; height: number };
const intersects = (a: Box, b: Box) =>
  a.x < b.x + b.width && a.x + a.width > b.x && a.y < b.y + b.height && a.y + a.height > b.y;

/** The desktop widths the workbench header must hold at (its column is the viewport
 * minus the 320 px Find panel and the 400 px rail: 304, 560, 720 and 880 px). */
const HEADER_SIZES = [
  { width: 1024, height: 768 },
  { width: 1280, height: 800 },
  { width: 1440, height: 900 },
  { width: 1600, height: 900 },
];

/** The part of `el` a reader can see: its box cut by every ancestor that clips. Text in a
 * zero-width clipped box still passes toContainText, so header tests measure this. */
const seen = (el: Locator) =>
  el.evaluate((node) => {
    let { left, right, top, bottom } = node.getBoundingClientRect();
    for (let p: Element | null = node; p; p = p.parentElement) {
      if (getComputedStyle(p).overflowX === "visible") continue;
      const c = p.getBoundingClientRect();
      [left, right, top, bottom] = [Math.max(left, c.left), Math.min(right, c.right), Math.max(top, c.top), Math.min(bottom, c.bottom)];
    }
    return { x: left, y: top, width: Math.max(0, right - left), height: Math.max(0, bottom - top) };
  });

/** Each named part of the workbench header is at least `min` px wide where it shows, and
 * lies inside the header itself (not merely inside the viewport). */
async function expectInHeader(page: Page, at: string, parts: [name: string, el: Locator, min: number][]) {
  const h = (await page.locator('[data-testid="deck-header"]').boundingBox())!;
  for (const [name, el, min] of parts) {
    await expect(el, `${name} at ${at}`).toHaveCount(1);
    const full = (await el.boundingBox())!;
    const b = await seen(el);
    expect(b.width, `${name}: visible width at ${at}`).toBeGreaterThanOrEqual(min);
    expect(b.height, `${name}: visible height at ${at}`).toBeGreaterThan(8);
    for (const [edge, ok] of [
      ["left", full.x >= h.x - 0.5],
      ["right", full.x + full.width <= h.x + h.width + 0.5],
      ["bottom", full.y + full.height <= h.y + h.height + 0.5],
    ] as const) expect(ok, `${name}: inside the header's ${edge} edge at ${at}`).toBe(true);
  }
}

/** The parts every bracket answer shows: the commander's name and "≥ Bracket N". */
const headerCore = (page: Page): [string, Locator, number][] => [
  ["commander name", page.locator('[data-testid="deck-header-commander"]'), 60],
  ["bracket label", page.locator('[data-testid="bracket-details-toggle"]'), 55],
];
const headerFlag = (page: Page, text: string): [string, Locator, number] => [
  `flag "${text}"`,
  page.locator('[data-testid="bracket-flag"]', { hasText: text }).locator("span"),
  40,
];
/** Run `check` at each header size (the phone project keeps its own viewport). */
async function atHeaderSizes(page: Page, isMobile: boolean | undefined, check: (at: string) => Promise<void>) {
  if (isMobile) return check("the phone viewport");
  for (const size of HEADER_SIZES) {
    await page.setViewportSize(size);
    await check(`${size.width}x${size.height}`);
  }
}

async function gotoDeck(
  page: Page,
  opts: { workbench?: boolean; before?: (page: Page) => Promise<void>; state?: unknown } = {},
): Promise<MockCalls> {
  const calls = await mockBackend(page);
  // Routes registered later win in Playwright, so per-test overrides go here.
  if (opts.before) await opts.before(page);
  await seedDeckStorage(page, opts);
  // Deterministic screenshots: the gallery's ?motion=0 only exists on /dev/ui-kit.
  await page.addInitScript(() => {
    document.addEventListener("DOMContentLoaded", () => {
      document.documentElement.dataset.motion = "0";
    });
  });
  await page.goto(`/deck-doctor${opts.workbench ? "?workbench=1" : ""}`);
  await page.waitForSelector('[data-testid="commander-strip"] [data-card-id]');
  await page.mouse.move(2, 2);
  return calls;
}

/** Switch the left panel to the Search tab and wait for the mocked Find grid. */
async function openFind(page: Page) {
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await page.waitForSelector(FIND_CARD);
}

const findCard = (page: Page, n: number) => page.locator(FIND_CARD).nth(n);

async function hoverCenter(page: Page, n: number) {
  const card = findCard(page, n);
  await card.scrollIntoViewIfNeeded();
  const b = (await card.boundingBox())!;
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
  return b;
}

/** Pick `label` from the context menu of a card in the deck, by keyboard. */
async function menuPick(page: Page, cardId: string, label: string) {
  const card = page.locator(`[data-card-id="${cardId}"][data-context="deck"]`).first();
  await card.scrollIntoViewIfNeeded();
  await card.focus();
  await page.keyboard.press("Shift+F10");
  await page.locator(`${MENU} [role^="menuitem"]`, { hasText: label }).click();
}

/** The board column (EngineBoard root): everything between the search panel and the rail. */
const boardBox = async (page: Page) =>
  (await page.locator('[data-testid="commander-strip"]').locator("..").boundingBox())!;

// ---------------------------------------------------------------- Load
test.describe("Live deck page (mocked backend)", () => {
  test("L1 seeded deck renders: commander, 103 cards, board piles, no unexpected API calls", async ({ page }) => {
    const calls = await gotoDeck(page);
    await expect(page.locator('[data-testid="commander-strip"]')).toContainText(FX.commander.name);
    await expect(page.locator("header").first()).toContainText(`${SEEDED_COUNT} cards`);
    // Every seeded non-basic card is on the board as a solid pile card.
    for (const c of FX.deck.slice(0, 5)) {
      await expect(page.locator(`[data-card-id="${c.id}"][data-context="deck"]`).first()).toBeVisible();
    }
    expect(await page.locator(BOARD_CARD).count()).toBeGreaterThanOrEqual(FX.deck.length);
    await page.waitForTimeout(400);
    expect(calls.paths()).toEqual(expect.arrayContaining(["/auth/me", "/templates", "/deck/analyze", "/deck/diagnose"]));
    expect(calls.unexpected).toEqual([]);
    await page.screenshot({ path: shot(page.viewportSize()!.width < 500 ? "mobile-board" : "desktop-board"), fullPage: false });
  });

  test("L2 no horizontal page scroll", async ({ page, viewport }) => {
    await gotoDeck(page);
    const sw = await page.evaluate(() => document.documentElement.scrollWidth);
    test.info().annotations.push({ type: "scrollWidth", description: `${sw} @ viewport ${viewport!.width}` });
    expect(sw).toBeLessThanOrEqual(viewport!.width);
  });
});

// ---------------------------------------------------------------- Preview
test.describe("Preview on the live Find grid", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "pointer-only");

  test("P1 hover → preview beside the Find grid, not over it; records board overlap", async ({ page }) => {
    await gotoDeck(page);
    await openFind(page);
    expect(await page.locator(FIND_CARD).count()).toBe(FX.find.length);
    // Tiles must not overlap each other (soft: evidence for the layout finding, see report).
    const tiles = await page.locator(FIND_CARD).evaluateAll((els) =>
      els.slice(0, 4).map((e) => {
        const r = e.getBoundingClientRect();
        return { x: r.x, y: r.y, width: r.width, height: r.height };
      }),
    );
    const grid = await page.locator(FIND).evaluate((e) => getComputedStyle(e).gridTemplateColumns + " | rows " + getComputedStyle(e).gridTemplateRows.slice(0, 40));
    test.info().annotations.push({ type: "find-grid", description: `${grid} tiles=${JSON.stringify(tiles)}` });
    expect.soft(intersects(tiles[0], tiles[1]), "tile 0/1 overlap").toBe(false);
    expect.soft(intersects(tiles[0], tiles[2]), "tile 0/2 overlap").toBe(false);
    // Hover the top-left corner region: the only part of tile 0 no neighbour covers today.
    const b0 = (await findCard(page, 0).boundingBox())!;
    // Timed inside the page: a check from out here at 100 ms can itself arrive after 120 ms.
    await page.evaluate(([card, shown]) => {
      const seen = { over: 0, shown: 0 };
      (window as unknown as { __ddHover: typeof seen }).__ddHover = seen;
      window.addEventListener("pointerover", (e) => {
        if (!seen.over && (e.target as Element).closest(card)) seen.over = performance.now();
      }, { capture: true });
      new MutationObserver(() => {
        if (!seen.shown && document.querySelector(shown)) seen.shown = performance.now();
      }).observe(document.body, { childList: true, subtree: true });
    }, [FIND_CARD, PREVIEW]);
    await page.mouse.move(b0.x + 20, b0.y + 20);
    const preview = page.locator(PREVIEW);
    await expect(preview).toHaveCount(1);
    const hover = await page.evaluate(() => (window as unknown as { __ddHover: { over: number; shown: number } }).__ddHover);
    expect(hover.over).toBeGreaterThan(0);
    expect(hover.shown - hover.over).toBeGreaterThanOrEqual(119); // 120 ms, less the clock's rounding
    expect(await preview.getAttribute("data-anchor-id")).toBe(FX.find[0].id);
    expect(await preview.evaluate((el) => getComputedStyle(el).pointerEvents)).toBe("none");
    const pb = (await preview.boundingBox())!;
    const fb = (await page.locator(FIND).boundingBox())!;
    const bb = await boardBox(page);
    const fits = await preview.getAttribute("data-fits");
    test.info().annotations.push({
      type: "preview-placement",
      description: `fits=${fits} preview=${JSON.stringify(pb)} find=${JSON.stringify(fb)} overlapsBoard=${intersects(pb, bb)}`,
    });
    expect(pb.width).toBeGreaterThanOrEqual(240);
    expect(pb.width).toBeLessThanOrEqual(336);
    expect(fits).toBe("true");
    expect(intersects(pb, fb)).toBe(false); // beside the grid, never over it
    expect(pb.x).toBeGreaterThanOrEqual(fb.x + fb.width); // to the right of the search panel
    await page.screenshot({ path: shot("desktop-preview") });
  });

  test("P2 slipping ≤ 6 px off the card keeps the preview; leaving for 200 ms hides it", async ({ page }) => {
    await gotoDeck(page);
    await openFind(page);
    const b = (await findCard(page, 1).boundingBox())!;
    await page.mouse.move(b.x + b.width - 20, b.y + 20); // top-right region of tile 1 (uncovered)
    await page.waitForTimeout(170);
    await expect(page.locator(PREVIEW)).toHaveCount(1);
    expect(await page.locator(PREVIEW).getAttribute("data-anchor-id")).toBe(FX.find[1].id);
    // 3 px past the right edge: inside the tolerance box.
    await page.mouse.move(b.x + b.width + 3, b.y + 20);
    await page.waitForTimeout(220);
    await expect(page.locator(PREVIEW)).toHaveCount(1);
    // Far away: the 150 ms close timer runs out.
    await page.mouse.move(b.x - 60, b.y - 60);
    await page.waitForTimeout(220);
    await expect(page.locator(PREVIEW)).toHaveCount(0);
  });

  test("P3 hovering a board pile card previews it beside the pile", async ({ page }) => {
    await gotoDeck(page);
    const card = page.locator(BOARD_CARD).first();
    await card.scrollIntoViewIfNeeded();
    const b = (await card.boundingBox())!;
    await page.mouse.move(b.x + 10, b.y + b.height / 2);
    await page.waitForTimeout(200);
    const preview = page.locator(PREVIEW);
    await expect(preview).toHaveCount(1);
    const pb = (await preview.boundingBox())!;
    const sb = (await card.locator("xpath=ancestor::*[@data-surface][1]").boundingBox())!;
    test.info().annotations.push({ type: "pile-preview", description: `fits=${await preview.getAttribute("data-fits")} preview=${JSON.stringify(pb)} pile=${JSON.stringify(sb)}` });
    if ((await preview.getAttribute("data-fits")) === "true") expect(intersects(pb, sb)).toBe(false);
  });
});

// ---------------------------------------------------------------- Context menu
test.describe("Context menu on the live board", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "pointer/keyboard only");

  const labels = (page: Page) =>
    page.locator(`${MENU} [role^="menuitem"]`).evaluateAll((els) =>
      els.map((e) => (e.querySelector(".dd-menu-label")?.textContent ?? e.textContent ?? "").replace("↗", "").trim()),
    );

  test("M1 right-click a board card → deck actions in plan order; Find card → Add to deck first", async ({ page }) => {
    await gotoDeck(page);
    const card = page.locator(BOARD_CARD).first();
    await card.scrollIntoViewIfNeeded();
    // Tucked piles overlap by 44 px; the first card's left strip is the visible part.
    await card.click({ button: "right", position: { x: 10, y: 30 } });
    await expect(page.locator(MENU)).toBeVisible({ timeout: 500 });
    expect(await page.locator(PREVIEW).count()).toBe(0);
    expect(await labels(page)).toEqual([
      "Remove from deck",
      "Move to …",
      "Mark as cut candidate",
      "Swap for a better card",
      "Similar cards",
      "Synergizes with",
      "Played with",
      "Combos & engines",
      "Find cards that do this…",
      "View on Scryfall",
      "ManaPool",
      "TCGplayer",
      "Amazon",
    ]);
    const mb = (await page.locator(MENU).boundingBox())!;
    const vp = page.viewportSize()!;
    expect(mb.x + mb.width).toBeLessThanOrEqual(vp.width - 8);
    expect(mb.y + mb.height).toBeLessThanOrEqual(vp.height - 8);
    await page.screenshot({ path: shot("desktop-menu") });
    await page.keyboard.press("Escape");
    await expect(page.locator(MENU)).toHaveCount(0);

    // Commander: Krenko IS the commander → no "Set as commander".
    await page.locator('[data-testid="commander-strip"] [data-card-id]').first().click({ button: "right", position: { x: 10, y: 40 } });
    await expect(page.locator(MENU)).toBeVisible();
    const cl = await labels(page);
    expect(cl[0]).toBe("Remove from deck");
    expect(cl).not.toContain("Set as commander");
    expect(cl).not.toContain("Move to …");
    await page.keyboard.press("Escape");

    await openFind(page);
    // position: the tiles overlap today (see P1), so hit the uncovered top-left corner.
    await findCard(page, 0).click({ button: "right", position: { x: 20, y: 20 } });
    await expect(page.locator(MENU)).toBeVisible();
    const fl = await labels(page);
    expect(fl[0]).toBe("Add to deck");
    // Krenko, Tin Street Kingpin is a legendary creature in the Find grid → offered as commander.
    await page.keyboard.press("Escape");
    const kingpin = FX.find.find((c) => c.name === "Krenko, Tin Street Kingpin")!;
    // Its neighbour's hover action bar covers it (overlap finding) → open via keyboard instead.
    const kc = page.locator(`${FIND} [data-card-id="${kingpin.id}"]`);
    await kc.scrollIntoViewIfNeeded();
    await kc.focus();
    await page.keyboard.press("Shift+F10");
    await expect(page.locator(MENU)).toBeVisible();
    expect(await labels(page)).toContain("Set as commander");
    await page.keyboard.press("Escape");
  });

  test("M2 Move to … submenu lists every zone with the current lane checked, and moves the card", async ({ page }) => {
    await gotoDeck(page);
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    const card = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${solRing.id}"][data-context="deck"]`).first();
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    await page.keyboard.press("Shift+F10");
    const items = page.locator(`${MENU} [role^="menuitem"]`);
    await expect(items.first()).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowRight");
    const sub = page.locator('.dd-submenu [role="menu"]');
    await expect(sub).toBeVisible();
    const zones = await sub.locator('[role="menuitemradio"]').evaluateAll((els) => els.map((e) => e.textContent?.replace("✓", "").trim()));
    // F-03: Commanders is only reachable through "Set as commander" (validated), never Move.
    expect(zones).toEqual(["Win Conditions", "Lands", "Ramp", "Card Draw", "Removal", "Board Wipes", "Counters", "Tokens", "Utility"]);
    // FieldSection → CardPile → BoardCard forward `zone`, so the current lane is checked.
    const checked = await sub.locator('[role="menuitemradio"][aria-checked="true"]').allTextContents();
    test.info().annotations.push({ type: "move-to-checked", description: JSON.stringify(checked) });
    expect(checked.map((t) => t.replace("✓", "").trim()), "current lane checked").toEqual(["Ramp"]);
    await page.screenshot({ path: shot("desktop-submenu") });
    // Keyboard all the way: Utility is the last radio.
    await page.keyboard.press("End");
    const last = sub.locator('[role="menuitemradio"]').last();
    if (!(await last.evaluate((el) => el === document.activeElement))) {
      for (let i = 0; i < 8; i++) await page.keyboard.press("ArrowDown");
    }
    await expect(last).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.locator(MENU)).toHaveCount(0);
    const zone = await page.evaluate(
      (id) => JSON.parse(localStorage.getItem("simmander.deck")!).state.cards[id].zone,
      solRing.id,
    );
    expect(zone).toBe("Utility");
  });
});

// ---------------------------------------------------------------- Keyboard
test.describe("Keyboard path on the live page", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "keyboard only");

  test("K1 Tab reaches the Find grid (one stop) → preview after 250 ms → Esc hides → Shift+F10 menu → Enter adds", async ({ page }) => {
    await gotoDeck(page);
    await openFind(page);
    const card = findCard(page, 0);
    await page.locator("h1").first().evaluate((el) => {
      (el as HTMLElement).tabIndex = -1;
      (el as HTMLElement).focus();
    });
    let tabs = 0;
    while (tabs++ < 60 && !(await card.evaluate((el) => el === document.activeElement))) {
      await page.keyboard.press("Tab");
    }
    test.info().annotations.push({ type: "tabs-to-find", description: String(tabs) });
    await expect(card).toBeFocused();
    await page.waitForTimeout(320);
    await expect(page.locator(PREVIEW)).toHaveCount(1);
    await page.keyboard.press("Escape");
    await expect(page.locator(PREVIEW)).toHaveCount(0);
    await expect(card).toBeFocused();
    // Arrow keys rove inside the surface.
    await page.keyboard.press("ArrowRight");
    await expect(findCard(page, 1)).toBeFocused();
    await page.keyboard.press("ArrowLeft");
    await expect(card).toBeFocused();

    await page.keyboard.press("Shift+F10");
    const items = page.locator(`${MENU} [role^="menuitem"]`);
    await expect(items.first()).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await expect(items.nth(1)).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(page.locator(MENU)).toHaveCount(0);
    await expect(card).toBeFocused();

    // Enter = primary (Add to deck) on a Find card → the header count goes up by one.
    await page.keyboard.press("Enter");
    await expect(page.locator("header").first()).toContainText(`${SEEDED_COUNT + 1} cards`);
    await expect(page.locator(`[data-card-id="${FX.find[0].id}"][data-context="deck"]`).first()).toBeVisible();
    // Ctrl+Z undoes it (useUndoHotkeys).
    await page.keyboard.press("Control+z");
    await expect(page.locator("header").first()).toContainText(`${SEEDED_COUNT} cards`);
  });
});

// ---------------------------------------------------------------- Drag and drop
test.describe("Drag and drop on the live board", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "pointer only");

  test("D1 dragging Lightning Bolt from Removal to Utility re-homes it (dnd-kit, 6 px activation)", async ({ page }) => {
    await gotoDeck(page);
    const bolt = FX.deck.find((c) => c.name === "Lightning Bolt")!;
    const col = page.locator('[data-testid="engine-col-neutral"]');
    const section = (zone: string) => col.locator("div.rounded-lg").filter({ has: page.locator("span.font-display", { hasText: new RegExp(`^${zone}$`) }) });
    const card = section("Removal").locator(`[data-card-id="${bolt.id}"][data-context="deck"]`);
    await expect(card).toHaveCount(1);
    // The neutral column is taller than the viewport: scroll Removal to the top so Utility
    // (four sections below) is on screen too — dnd-kit needs both under the pointer path.
    await section("Removal").evaluate((el) => el.scrollIntoView({ block: "start" }));
    const target = section("Utility");
    const cb = (await card.boundingBox())!;
    const tb = (await target.boundingBox())!;
    const vp = page.viewportSize()!;
    test.info().annotations.push({ type: "drag-geometry", description: `card=${JSON.stringify(cb)} target=${JSON.stringify(tb)}` });
    expect(tb.y + tb.height / 2).toBeLessThan(vp.height);
    // Grab the visible left strip of the tucked card.
    const sx = cb.x + 12;
    const sy = cb.y + cb.height / 2;
    await page.mouse.move(sx, sy);
    await page.mouse.down();
    await page.mouse.move(sx + 4, sy + 4); // below the 6 px activation distance
    await page.mouse.move(sx + 12, sy + 12, { steps: 3 }); // activates
    await page.mouse.move(tb.x + tb.width / 2, tb.y + tb.height / 2, { steps: 15 });
    await page.waitForTimeout(80);
    await page.mouse.up();
    // Solid in Utility; the old home (Removal, from its mechanic tag) keeps an "additional" ghost.
    await expect(section("Utility").locator(`[data-card-id="${bolt.id}"]:not([data-ghost])`)).toHaveCount(1);
    await expect(section("Removal").locator(`[data-card-id="${bolt.id}"]:not([data-ghost])`)).toHaveCount(0);
    await expect(section("Removal").locator(`[data-card-id="${bolt.id}"][data-ghost="additional"]`)).toHaveCount(1);
    const zone = await page.evaluate(
      (id) => JSON.parse(localStorage.getItem("simmander.deck")!).state.cards[id].zone,
      bolt.id,
    );
    expect(zone).toBe("Utility");
    // A completed drag must not open the context menu.
    await page.waitForTimeout(150);
    expect(await page.locator(MENU).count()).toBe(0);
    await page.screenshot({ path: shot("desktop-after-drag") });
  });
});

// ---------------------------------------------------------------- Workbench
test.describe("?workbench=1 (DeckHeader + DoctorRail, mocked endpoints)", () => {
  test("W1 header + rail render; all five tabs are fed by the mocks", async ({ page, isMobile }) => {
    const calls = await gotoDeck(page, { workbench: true });
    const header = page.locator('[data-testid="deck-header"]');
    const rail = page.locator('[data-testid="doctor-rail"]');
    await expect(header).toBeVisible();
    await expect(header).toContainText(FX.commander.name);
    const pill = page.locator('[data-testid="count-pill"]');
    await expect(pill).toHaveText(/103\s*\/\s*100\s*·\s*3 over/);
    await expect(page.locator('[data-testid="bracket-vital"]')).toContainText("Bracket");
    const viewport = page.viewportSize()!;
    await atHeaderSizes(page, isMobile, (at) => expectInHeader(page, at, [...headerCore(page), ["count pill", pill, 100]]));
    await page.setViewportSize(viewport);
    const mobile = Boolean(isMobile);
    const name = (t: string) => shot(`${mobile ? "mobile" : "desktop"}-workbench-${t}`);

    // Desktop: tabs sit on top of the right rail. Mobile (§4.9): a 56 px bottom tab bar
    // whose tap opens the rail as a bottom sheet above the bar.
    const TABS = mobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    const tabs = page.locator(`${TABS} [role="tab"]`);
    await expect(tabs).toHaveCount(5);
    expect(await tabs.evaluateAll((els) => els.map((e) => e.getAttribute("data-tab")))).toEqual(["suggest", "cuts", "tuneup", "combos", "pivot"]);
    if (mobile) {
      await expect(rail).toHaveCount(0);
      await page.locator(`${TABS} [data-tab="suggest"]`).click();
      await expect(page.locator('[data-testid="rail-sheet"]')).toBeVisible();
    }
    await expect(rail).toBeVisible();

    // Suggest (default tab) ← /deck/recommend
    const rows = page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"]');
    await expect(rows).toHaveCount(FX.find.length);
    await expect(page.locator('[data-testid="suggest-panel"]')).toContainText("EDHREC");
    for (let i = 0; i < 3; i++) await expect(rows.nth(i).locator("[data-reason-sentence]")).toHaveCount(1);
    await page.screenshot({ path: name("suggest") });

    // Cuts ← /deck/cuts?to_100=true&target=3 (103 cards → 3 over)
    await page.locator(`${TABS} [data-tab="cuts"]`).click();
    await expect(page.locator('[data-testid="cuts-target"]')).toHaveValue("3");
    await expect(page.locator('[data-testid="cuts-over-by"]')).toHaveText("3 over");
    await expect(page.locator('[data-testid="cuts-panel"] [data-testid="rail-row"]')).toHaveCount(3);
    await expect(page.locator('[data-testid="cuts-panel"]')).toContainText("Wild Guess");
    await page.screenshot({ path: name("cuts") });

    // Tune-up ← /deck/upgrade-sweep
    await page.locator('[data-tab="tuneup"]').click();
    await expect(page.locator('[data-testid="sweep-swap"]')).toHaveCount(3);
    await expect(page.locator('[data-testid="tuneup-panel"]')).toContainText("Light Up the Stage");
    await page.screenshot({ path: name("tuneup") });

    // Combos ← /deck/combos
    await page.locator('[data-tab="combos"]').click();
    await expect(page.locator('[data-testid="combos-complete"]')).toContainText("Thornbite Staff");
    await expect(page.locator('[data-testid="combos-near"]')).toContainText("add Conspicuous Snoop");
    await page.screenshot({ path: name("combos") });

    // Pivot ← /deck/pivot
    await page.locator('[data-tab="pivot"]').click();
    await expect(page.locator('[data-testid="pivot-baseline"]')).toContainText(FX.commander.name);
    await expect(page.locator('[data-testid="pivot-panel"] [data-testid="pivot-row"]')).toHaveCount(2);
    await page.screenshot({ path: name("pivot") });

    expect(calls.paths()).toEqual(
      expect.arrayContaining(["/deck/analyze", "/deck/recommend", "/deck/cuts", "/deck/upgrade-sweep", "/deck/combos", "/deck/pivot"]),
    );
    expect(calls.all.some((c) => c.path === "/deck/cuts" && c.search.includes("to_100=true") && c.search.includes("target=3"))).toBe(true);
    expect(calls.unexpected).toEqual([]);

    // Layout (§4.1): header ≤ 96 px spanning the board column, rail beside the board,
    // the board's Neutral column fully inside the board (never clipped).
    if (!mobile) {
      const hb = (await header.boundingBox())!;
      const rb = (await rail.boundingBox())!;
      const bb = await boardBox(page);
      const nb = (await page.locator('[data-testid="engine-col-neutral"]').boundingBox())!;
      test.info().annotations.push({ type: "workbench-layout", description: `header=${JSON.stringify(hb)} rail=${JSON.stringify(rb)} board=${JSON.stringify(bb)} neutral=${JSON.stringify(nb)}` });
      expect(hb.height, "deck header height").toBeLessThanOrEqual(96);
      expect(hb.width, "deck header spans the board").toBeGreaterThanOrEqual(bb.width);
      expect(hb.y + hb.height).toBeLessThanOrEqual(bb.y + 1);
      expect(intersects(rb, bb)).toBe(false);
      expect(nb.x + nb.width).toBeLessThanOrEqual(bb.x + bb.width + 1);
    } else {
      // §4.9: the bar is the bottom 56 px, the sheet sits above it, and Find is reachable from the header.
      const vp = page.viewportSize()!;
      const barBox = (await page.locator('[data-testid="rail-tabbar"]').boundingBox())!;
      expect(barBox.y + barBox.height).toBeGreaterThanOrEqual(vp.height - 1);
      const sheetBox = (await page.locator('[data-testid="rail-sheet"]').boundingBox())!;
      expect(sheetBox.y + sheetBox.height).toBeLessThanOrEqual(barBox.y + 1);
      await page.locator(`${TABS} [data-tab="pivot"]`).click(); // same tab again → closes
      await expect(page.locator('[data-testid="rail-sheet"]')).toHaveCount(0);
      await page.locator('[data-testid="open-find"]').click();
      const findPanel = page.locator('[data-testid="find-panel"]');
      await expect(findPanel).toBeVisible();
      await expect(findPanel.getByRole("button", { name: "Search", exact: true })).toBeVisible();
      const findBox = (await findPanel.boundingBox())!;
      expect(findBox.width).toBeLessThanOrEqual(vp.width);
      await page.screenshot({ path: name("find") });
      await page.locator('[data-testid="close-find"]').click();
      await expect(page.locator('[data-testid="commander-strip"]')).toBeVisible();
    }
  });

  test("W2 adding from Suggest shows an Undo toast and bumps the count pill", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true });
    const rows = page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"]');
    await expect(rows).toHaveCount(FX.find.length);
    await rows.first().locator('button[title="Add to deck"]').click();
    await expect(page.locator('[data-testid="count-pill"]')).toHaveText(/104\s*\/\s*100/);
    await expect(rows).toHaveCount(FX.find.length - 1);
    // F-06: the rail's + goes through useUndoableDeck, so it always gets an Undo toast.
    const toast = page.locator('[data-testid="toast"]').last();
    await expect(toast).toContainText("Undo");
    await toast.locator('[data-testid="toast-action"]').click();
    await expect(page.locator('[data-testid="count-pill"]')).toHaveText(/103\s*\/\s*100/);
  });

  test("W3 cuts: reason rows, quota warning, cut all, undo restores the count", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true });
    const mobile = Boolean(isMobile);
    const tabs = mobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="cuts"]`).click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    const rows = panel.locator('[data-testid="rail-row"]');
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(0).locator("[data-reason-sentence]")).toContainText("fixture:");
    await expect(rows.nth(0)).toContainText("Card Draw");
    const warn = panel.locator('[data-breaks-quota="true"]');
    await expect(warn).toHaveCount(1);
    await expect(warn).toContainText("Sol Ring");
    await expect(warn).toContainText("Below quota");
    await expect(warn.locator('button[title^="Cut anyway"]')).toHaveText("Cut anyway");
    await warn.scrollIntoViewIfNeeded();
    await page.screenshot({ path: shot(mobile ? "mobile-workbench-cuts-warn" : "desktop-workbench-cuts-warn") });

    const pill = page.locator('[data-testid="count-pill"]');
    await expect(pill).toHaveText(/103\s*\/\s*100/);
    await panel.locator('[data-testid="cuts-all"]').click();
    await expect(pill).toHaveText(/101\s*\/\s*100/);
    const toast = page.locator('[data-testid="toast"]').last();
    await expect(toast).toContainText("Undo");
    await toast.locator('[data-testid="toast-action"]').click();
    await expect(pill).toHaveText(/103\s*\/\s*100/);

    await rows.first().locator('button[title="Cut from deck"]').click();
    await expect(pill).toHaveText(/102\s*\/\s*100/);
    await page.locator('[data-testid="toast"]').last().locator('[data-testid="toast-action"]').click();
    await expect(pill).toHaveText(/103\s*\/\s*100/);
  });

  test("W4 pivot: reason, evidence chips, off-colour list, include all", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true });
    const mobile = Boolean(isMobile);
    const tabs = mobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="pivot"]`).click();
    const panel = page.locator('[data-testid="pivot-panel"]');
    await expect(panel.locator('[data-testid="pivot-baseline"]')).toContainText(FX.commander.name);
    await expect(panel.locator('[data-testid="pivot-baseline"]')).toContainText("score");
    const rows = panel.locator('[data-testid="pivot-row"]');
    await expect(rows).toHaveCount(2);
    const muxus = rows.filter({ hasText: "Muxus, Goblin Grandee" });
    await expect(muxus.locator("[data-reason-sentence]")).toContainText("fixture:");
    await expect(muxus).toContainText("coverage");
    await expect(muxus).toContainText("inclusion");
    await expect(muxus).toContainText("synergy");
    const meren = rows.filter({ hasText: "Meren of Clan Nel Toth" });
    await expect(meren).toContainText("off-colour");
    await meren.locator('[data-testid="pivot-list"]').click();
    const off = panel.locator('[data-testid="pivot-off-color"]');
    await expect(off).toContainText("Lightning Bolt");
    await off.scrollIntoViewIfNeeded();
    await expect(page.locator('[data-testid="commander-strip"]')).toContainText(FX.commander.name);
    await expect(page.locator('[data-testid="commander-strip"]')).not.toContainText("Meren");
    await page.screenshot({ path: shot(mobile ? "mobile-workbench-pivot" : "desktop-workbench-pivot") });

    const req = page.waitForRequest((r) => r.url().includes("/deck/pivot") && r.url().includes("include_all=true"));
    await panel.locator('[data-testid="pivot-include-all"]').check();
    await req;
    await expect(rows).toHaveCount(3);
    await expect(rows.filter({ hasText: "Karador, Ghost Chieftain" })).toContainText("Does not beat the baseline");
  });

  test("W5 pivot empty state when no candidate beats the commander", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true });
    await page.route(`**${API_PREFIX}/deck/pivot**`, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(pivotEmptyResponse()),
      }),
    );
    const mobile = Boolean(isMobile);
    const tabs = mobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="pivot"]`).click();
    const panel = page.locator('[data-testid="pivot-panel"]');
    await expect(panel).toContainText(`No candidate beats ${FX.commander.name}`);
    await expect(panel.locator('[data-testid="pivot-include-all"]')).toBeVisible();
    await expect(panel.locator('[data-testid="pivot-row"]')).toHaveCount(0);
    await page.screenshot({ path: shot(mobile ? "mobile-workbench-pivot-empty" : "desktop-workbench-pivot-empty") });
  });

  test("W6 cuts: repeated basics get unique rows (no duplicate React keys) and Cut all removes every copy; target field can be cleared", async ({ page, isMobile }) => {
    const errors: string[] = [];
    page.on("console", (m) => {
      if (m.type() === "error" || m.type() === "warning") errors.push(m.text());
    });
    await gotoDeck(page, { workbench: true });
    // The backend emits one row per card copy: three Forests share one card id.
    const forestRow = (i: number) => ({
      card: FX.basic,
      contribution: 0.01 + i / 100,
      reasons: [],
      role: "land",
      role_before: 40,
      role_after: 39 - i,
      quota: 37,
      quota_after: 39 - i,
      curve_bin: null,
      curve_before: null,
      curve_after: null,
      curve_ideal: null,
      breaks_quota: false,
      reason: `fixture: surplus basic land (copy ${i + 1})`,
    });
    await page.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ cuts: [forestRow(0), forestRow(1), forestRow(2)], over_by: 3, target: 3, shortfall: 0 }),
      }),
    );
    // The cuts query already ran against the default mock (it is not gated on the visible tab),
    // so reload to make the page fetch through the override above.
    await page.reload();
    await page.waitForSelector('[data-testid="commander-strip"] [data-card-id]');
    const mobile = Boolean(isMobile);
    const tabs = mobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="cuts"]`).click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    await expect(panel.locator('[data-testid="rail-row"]')).toHaveCount(3);
    await expect(panel.locator('[data-testid="rail-row"]').first()).toContainText("copy 1");

    // Typing: the field may be emptied (no snap back to 1 mid-edit) and restores on blur.
    const target = panel.locator('[data-testid="cuts-target"]');
    await target.fill("");
    await expect(target).toHaveValue("");
    await target.blur();
    await expect(target).not.toHaveValue("");

    const pill = page.locator('[data-testid="count-pill"]');
    await expect(pill).toHaveText(/103\s*\/\s*100/);
    await panel.locator('[data-testid="cuts-all"]').click();
    await expect(pill).toHaveText(/100\s*\/\s*100/);
    await page.locator('[data-testid="toast"]').last().locator('[data-testid="toast-action"]').click();
    await expect(pill).toHaveText(/103\s*\/\s*100/);
    expect(errors.filter((e) => /same key|unique "key"/i.test(e))).toEqual([]);
  });

  test("W8 cuts: Cut all stops at the overage when the target field asks for more", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true });
    const row = (i: number) => ({
      card: FX.basic, contribution: 0.01 + i / 100, reasons: [], role: "land", role_before: 40, role_after: 39 - i,
      quota: 37, quota_after: 39 - i, curve_bin: null, curve_before: null, curve_after: null, curve_ideal: null,
      breaks_quota: false, reason: `fixture: surplus basic land (copy ${i + 1})`,
    });
    // Deck is 103; the user asked for 5 cuts. The backend returns 5 rows but only 3 are needed to reach 100.
    await page.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
      route.fulfill({ status: 200, contentType: "application/json",
        body: JSON.stringify({ cuts: [0, 1, 2, 3, 4].map(row), over_by: 3, target: 5, shortfall: 0 }) }),
    );
    await page.reload();
    await page.waitForSelector('[data-testid="commander-strip"] [data-card-id]');
    const tabs = isMobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="cuts"]`).click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    await expect(panel.locator('[data-testid="rail-row"]')).toHaveCount(5);
    await expect(panel.locator('[data-testid="cuts-all"]')).toHaveText("Cut all 3");
    await panel.locator('[data-testid="cuts-all"]').click();
    await expect(page.locator('[data-testid="count-pill"]')).toHaveText(/100\s*\/\s*100/);
  });

  test("W7 pivot candidates get a commander-appropriate menu: no 'Add to deck' / 'Remove', but 'Set as commander'", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "right-click menu is a pointer path; touch uses the sheet");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="rail-tabs"] [data-tab="pivot"]').click();
    const panel = page.locator('[data-testid="pivot-panel"]');
    const row = panel.locator('[data-testid="pivot-row"]').filter({ hasText: "Muxus, Goblin Grandee" });
    await row.locator("[data-card-id]").first().click({ button: "right" });
    const menu = page.locator(MENU);
    await expect(menu).toBeVisible();
    await expect(menu).toContainText("Set as commander");
    await expect(menu).not.toContainText("Add to deck");
    await expect(menu).not.toContainText("Remove from deck");
    await page.keyboard.press("Escape");
  });
});

// ---------------------------------------------------------------- Review triage 2026-11-24
// One test per confirmed finding of the cross-family review (docs/plans/2026-11-24-frontend-review-triage.md).
const HEADER = (page: Page) => page.locator("header").first();
const PILL = '[data-testid="count-pill"]';
const neutralLane = (page: Page, zone: string) =>
  page.locator(`[data-testid="engine-col-neutral"] [data-zone-lane="${zone}"]`);
const laneCount = (page: Page, zone: string) => neutralLane(page, zone).locator(":scope > div").first().locator("span").last();

/** A cut_to_100 row for `card` (fixture numbers, labelled). */
const cutRow = (card: (typeof FX)["basic"], i: number) => ({
  card, contribution: 0.01 + i / 100, reasons: [], role: "land", role_before: 40, role_after: 39 - i,
  quota: 37, quota_after: 39 - i, curve_bin: null, curve_before: null, curve_after: null, curve_ideal: null,
  breaks_quota: false, reason: `fixture: cut row ${i + 1}`,
});

/** Logged-in user + one saved deck (Krenko, the 35 fixture cards, 20 Mountains). Records every PUT body. */
async function mockSavedDeck(page: Page) {
  const id = "fx-saved-deck";
  const basicQty = 20;
  const cards = [
    { card: FX.commander, zone: "Commanders", quantity: 1 },
    ...FX.deck.map((c) => ({ card: c, zone: zoneFor(c), quantity: 1 })),
    { card: FX.basic, zone: "Lands", quantity: basicQty },
  ];
  const count = 1 + FX.deck.length + basicQty;
  const stamp = "2026-11-01T00:00:00Z";
  const detail = { id, name: "Fixture saved deck", commander_id: FX.commander.id, created_at: stamp, updated_at: stamp, cards };
  const puts: { cards: { id: string; zone: string; quantity: number }[] }[] = [];
  const json = (body: unknown) => ({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  await page.route(`**${API_PREFIX}/auth/me`, (r) => r.fulfill(json({ user: { id: 1 } })));
  await page.route(`**${API_PREFIX}/decks**`, async (route) => {
    const req = route.request();
    const p = new URL(req.url()).pathname;
    if (req.method() === "GET" && p.endsWith("/decks"))
      return route.fulfill(json([{ id, name: detail.name, commander_id: FX.commander.id, card_count: count, updated_at: stamp }]));
    if (req.method() === "GET" && p.endsWith(`/decks/${id}`)) return route.fulfill(json(detail));
    if (req.method() === "PUT" && p.endsWith(`/decks/${id}`)) {
      puts.push(req.postDataJSON());
      return route.fulfill(json(detail));
    }
    return route.fallback();
  });
  return { count, puts };
}

async function loadSavedDeck(page: Page, count: number) {
  await page.locator('[data-testid="open-decks"]').click();
  await page.locator('[data-testid="deck-row"] button').first().click();
  await expect(HEADER(page)).toContainText(`${count} cards`);
}

test.describe("Review triage 2026-11-24 (mocked backend)", () => {
  test("F-01 loading a saved deck is ONE undo step: Ctrl+Z restores the pre-load deck", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "header Decks button is desktop composition");
    let saved!: Awaited<ReturnType<typeof mockSavedDeck>>;
    await gotoDeck(page, { before: async (p) => void (saved = await mockSavedDeck(p)) });
    await loadSavedDeck(page, saved.count);
    await page.keyboard.press("Control+z");
    await expect(HEADER(page)).toContainText(`${SEEDED_COUNT} cards`);
  });

  test("F-05 a zone-only move on an open saved deck is autosaved to the server", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    let saved!: Awaited<ReturnType<typeof mockSavedDeck>>;
    await gotoDeck(page, { before: async (p) => void (saved = await mockSavedDeck(p)) });
    await loadSavedDeck(page, saved.count);
    // Let the post-load autosave (2 s debounce) land first, so only the move can explain a later PUT.
    await expect.poll(() => saved.puts.length, { timeout: 6000 }).toBeGreaterThan(0);
    await page.waitForTimeout(2500);
    const putsBefore = saved.puts.length;
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    const card = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${solRing.id}"][data-context="deck"]`).first();
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    await page.keyboard.press("Shift+F10");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowRight");
    await page.locator('.dd-submenu [role="menuitemradio"]', { hasText: "Utility" }).click();
    await expect
      .poll(() => saved.puts.slice(putsBefore).some((b) => b.cards.find((e) => e.id === solRing.id)?.zone === "Utility"), { timeout: 6000 })
      .toBe(true);
  });

  test("F-02a the board's Lands lane counts basic copies (67 Mountains → 67, not 1)", async ({ page }) => {
    await gotoDeck(page);
    const nonbasicLands = FX.deck.filter((c) => zoneFor(c) === "Lands").length;
    await expect(laneCount(page, "Lands")).toHaveText(String(FX.basicQuantity + nonbasicLands));
  });

  test("F-02b Remove from deck on a basic removes one copy", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    await gotoDeck(page);
    const mtn = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${FX.basic.id}"][data-context="deck"]`).first();
    await mtn.scrollIntoViewIfNeeded();
    await mtn.focus();
    await page.keyboard.press("Shift+F10");
    await expect(page.locator(`${MENU} [role^="menuitem"]`).first()).toHaveText(/Remove from deck/);
    await page.keyboard.press("Enter");
    await expect(HEADER(page)).toContainText(`${SEEDED_COUNT - 1} cards`);
  });

  test("F-02c adding a basic from Find bumps its quantity (no second singleton pile)", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    await gotoDeck(page, {
      before: (p) =>
        p.route(`**${API_PREFIX}/cards?**`, (route) =>
          route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([FX.basic, ...FX.find]) }),
        ),
    });
    await openFind(page);
    const mtnFind = page.locator(`${FIND} [data-card-id="${FX.basic.id}"]`);
    await mtnFind.focus();
    await page.keyboard.press("Enter");
    await expect(HEADER(page)).toContainText(`${SEEDED_COUNT + 1} cards`);
    await expect(page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${FX.basic.id}"][data-context="deck"]`)).toHaveCount(1);
    const stored = await page.evaluate(() => JSON.parse(localStorage.getItem("simmander.deck")!).state);
    expect(stored.cards[FX.basic.id]).toBeUndefined();
    expect(stored.basics[FX.basic.id].quantity).toBe(FX.basicQuantity + 1);
  });

  test("F-04 a Commanders-zone card returned by /deck/cuts is never offered as a cut", async ({ page, isMobile }) => {
    const wild = FX.deck.find((c) => c.name === "Wild Guess")!;
    await gotoDeck(page, {
      workbench: true,
      before: (p) =>
        p.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
          route.fulfill({ status: 200, contentType: "application/json",
            body: JSON.stringify({ cuts: [cutRow(FX.commander, 0), cutRow(wild, 1)], over_by: 3, target: 3, shortfall: 0 }) }),
        ),
    });
    const tabs = isMobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="cuts"]`).click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    await expect(panel.locator(`[data-testid="rail-row"][data-card-id="${wild.id}"]`)).toHaveCount(1);
    await expect(panel.locator(`[data-testid="rail-row"][data-card-id="${FX.commander.id}"]`)).toHaveCount(0);
  });

  test("F-08a Cut all never cuts below 100 when the response has no over_by", async ({ page, isMobile }) => {
    await gotoDeck(page, {
      workbench: true,
      before: (p) =>
        p.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
          route.fulfill({ status: 200, contentType: "application/json",
            body: JSON.stringify({ cuts: [0, 1, 2, 3, 4].map((i) => cutRow(FX.basic, i)), target: 5, shortfall: 0 }) }),
        ),
    });
    const tabs = isMobile ? '[data-testid="rail-tabbar"]' : '[data-testid="rail-tabs"]';
    await page.locator(`${tabs} [data-tab="cuts"]`).click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    await panel.locator('[data-testid="cuts-target"]').fill("5");
    await expect(panel.locator('[data-testid="rail-row"]')).toHaveCount(5);
    await expect(panel.locator('[data-testid="cuts-all"]')).toHaveText("Cut all 3");
    await panel.locator('[data-testid="cuts-all"]').click();
    await expect(page.locator(PILL)).toHaveText(/100\s*\/\s*100/);
  });

  test("F-08b the pill's cut target follows the deck when it grows", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true });
    await page.locator(PILL).click();
    await expect(page.locator('[data-testid="cuts-target"]')).toHaveValue("3");
    await page.locator('[data-testid="rail-tabs"] [data-tab="suggest"]').click();
    const add = page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"] button[title="Add to deck"]');
    await add.first().click();
    await expect(page.locator(PILL)).toHaveText(/104\s*\/\s*100/);
    await add.first().click();
    await expect(page.locator(PILL)).toHaveText(/105\s*\/\s*100/);
    await page.locator('[data-testid="rail-tabs"] [data-tab="cuts"]').click();
    await expect(page.locator('[data-testid="cuts-target"]')).toHaveValue("5");
  });

  test("F-06 board Delete and Suggest + both get an Undo toast", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"] button[title="Add to deck"]').first().click();
    await expect(page.locator('[data-testid="toast"]').last()).toContainText(`Added ${FX.find[0].name}`);
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    const card = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${solRing.id}"][data-context="deck"]`).first();
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    await page.keyboard.press("Delete");
    await expect(page.locator('[data-testid="toast"]').last()).toContainText("Removed Sol Ring");
  });

  test("F-07 a stale toast Undo does not undo a different action", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true });
    const pill = page.locator(PILL);
    await page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"] button[title="Add to deck"]').first().click();
    await expect(pill).toHaveText(/104\s*\/\s*100/);
    await page.locator('[data-testid="rail-tabs"] [data-tab="cuts"]').click();
    const wild = page.locator('[data-testid="cuts-panel"] [data-testid="rail-row"]').filter({ hasText: "Wild Guess" });
    await wild.locator('button[title="Cut from deck"]').click();
    await expect(pill).toHaveText(/103\s*\/\s*100/);
    const cutToast = page.locator('[data-testid="toast"]').filter({ hasText: "Removed Wild Guess" });
    await expect(cutToast).toHaveCount(1);
    await page.keyboard.press("Control+z"); // undoes the cut
    await expect(pill).toHaveText(/104\s*\/\s*100/);
    await cutToast.locator('[data-testid="toast-action"]').click(); // stale: must not remove the added card
    await expect(pill).toHaveText(/104\s*\/\s*100/);
  });

  test("F-10 a pending hover-open does not preview a row that unmounted", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "pointer only");
    await gotoDeck(page, { workbench: true });
    const rows = page.locator('[data-testid="suggest-panel"] [data-testid="rail-row"]');
    await expect(rows).toHaveCount(FX.find.length);
    const last = rows.last();
    const id = (await last.getAttribute("data-card-id"))!;
    const thumb = last.locator(`[data-card-id="${id}"]`).first();
    await thumb.scrollIntoViewIfNeeded();
    await thumb.focus();
    const b = (await thumb.boundingBox())!;
    await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
    await page.keyboard.press("Enter"); // primary = add → the row is filtered out (< 120 ms)
    await expect(rows).toHaveCount(FX.find.length - 1);
    await page.waitForTimeout(400);
    await expect(page.locator(`${PREVIEW}[data-anchor-id="${id}"]`)).toHaveCount(0);
  });

  test("F-11 keyboard Cut keeps focus inside the Cuts list", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="rail-tabs"] [data-tab="cuts"]').click();
    const panel = page.locator('[data-testid="cuts-panel"]');
    await expect(panel.locator('[data-testid="rail-row"]')).toHaveCount(3);
    await panel.locator('button[title="Cut from deck"]').first().focus();
    await page.keyboard.press("Enter");
    await expect(page.locator(PILL)).toHaveText(/102\s*\/\s*100/);
    await page.waitForTimeout(300);
    expect(await page.evaluate(() => !!document.activeElement?.closest('[data-testid="cuts-panel"]'))).toBe(true);
  });

  test("F-12 the rail sheet takes focus, returns it on close, and fits a short viewport", async ({ page, isMobile }) => {
    test.skip(!isMobile, "mobile sheet only");
    await gotoDeck(page, { workbench: true });
    const tab = page.locator('[data-testid="rail-tabbar"] [data-tab="cuts"]');
    await tab.click();
    const sheet = page.locator('[data-testid="rail-sheet"]');
    await expect(sheet).toBeVisible();
    await expect.poll(() => page.evaluate(() => !!document.activeElement?.closest('[data-testid="rail-sheet"]'))).toBe(true);
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
    await expect(tab).toBeFocused();
    await page.setViewportSize({ width: 390, height: 360 });
    await tab.click();
    await sheet.locator('button[aria-label="Expand sheet"]').click();
    const sb = (await sheet.boundingBox())!;
    expect(sb.y).toBeGreaterThanOrEqual(0);
  });

  test("F-13 the rail sheet does not survive a trip through the desktop breakpoint", async ({ page, isMobile }) => {
    test.skip(!isMobile, "mobile sheet only");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="rail-tabbar"] [data-tab="suggest"]').click();
    await expect(page.locator('[data-testid="rail-sheet"]')).toBeVisible();
    await page.setViewportSize({ width: 1200, height: 900 });
    await expect(page.locator('[data-testid="rail-tabs"]')).toBeVisible();
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(page.locator('[data-testid="rail-tabbar"]')).toBeVisible();
    await expect(page.locator('[data-testid="rail-sheet"]')).toHaveCount(0);
  });

  test("F-14 rail tabs: one tab stop, arrow keys move + select, tabpanel is labelled", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    await gotoDeck(page, { workbench: true });
    const tabs = page.locator('[data-testid="rail-tabs"] [role="tab"]');
    expect(await tabs.evaluateAll((els) => els.map((e) => (e as HTMLElement).tabIndex))).toEqual([0, -1, -1, -1, -1]);
    await tabs.first().focus();
    await page.keyboard.press("ArrowRight");
    await expect(tabs.nth(1)).toBeFocused();
    await expect(tabs.nth(1)).toHaveAttribute("aria-selected", "true");
    await page.keyboard.press("End");
    await expect(tabs.nth(4)).toBeFocused();
    await page.keyboard.press("Home");
    await expect(tabs.nth(0)).toBeFocused();
    const panelId = await tabs.nth(0).getAttribute("aria-controls");
    expect(panelId).toBeTruthy();
    const panel = page.locator(`[id="${panelId}"]`);
    await expect(panel).toHaveAttribute("role", "tabpanel");
    await expect(panel).toHaveAttribute("aria-labelledby", (await tabs.nth(0).getAttribute("id"))!);
  });

  test("F-17 a persisted deck hydrates without a server/client mismatch", async ({ page }) => {
    const errors: string[] = [];
    page.on("console", (m) => {
      if (m.type() === "error") errors.push(m.text());
    });
    await gotoDeck(page);
    await page.waitForTimeout(500);
    // Evidence for the triage doc: what the server HTML says before the client store loads.
    const html = (await (await page.request.get("/deck-doctor")).text()).replace(/<!-- -->/g, "");
    test.info().annotations.push({ type: "ssr-card-count", description: (html.match(/\d+ cards/g) ?? []).join(" | ") || "none" });
    expect(errors.filter((e) => /hydrat|did not match|does not match/i.test(e))).toEqual([]);
  });

  test("F-09 failed Suggest / Combos / analyze requests show an error, not an empty state", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const fail = (route: import("@playwright/test").Route) =>
      route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "fixture: 500" }) });
    await gotoDeck(page, {
      workbench: true,
      before: async (p) => {
        await p.route(`**${API_PREFIX}/deck/recommend**`, fail);
        await p.route(`**${API_PREFIX}/deck/combos**`, fail);
        await p.route(`**${API_PREFIX}/deck/analyze**`, fail);
      },
    });
    const suggest = page.locator('[data-testid="suggest-panel"]');
    await expect(suggest).toContainText(/failed/i);
    await expect(suggest).not.toContainText("Nothing left to suggest");
    await expect(page.locator('[data-testid="bracket-vital"]')).toContainText(/failed/i);
    await page.locator('[data-testid="rail-tabs"] [data-tab="combos"]').click();
    await expect(page.locator('[data-testid="combos-panel"]')).toContainText(/failed/i);
  });

  test("RE1 a refused request shows the server's sentence, in every tab and panel that sends the deck", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const sentence = "deck has 301 cards; at most 300 allowed";
    const refuse = (route: import("@playwright/test").Route) =>
      route.fulfill({ status: 400, contentType: "application/json", body: JSON.stringify({ detail: sentence }) });
    const before = (p: Page) => p.route(new RegExp(`${API_PREFIX}/deck/[a-z-]+(\\?.*)?$`), refuse);
    const over100 = seededDeckState();
    over100.state.basics[FX.basic.id].quantity = 99;
    await gotoDeck(page, { workbench: true, state: over100, before });
    await expect(page.locator('[data-testid="suggest-panel"]')).toContainText(`The suggestions request failed: ${sentence}.`);
    await expect(page.locator('[data-testid="bracket-vital"] [title]', { hasText: "analysis failed" })).toHaveAttribute("title", new RegExp(sentence));
    for (const [tab, panel] of [["cuts", "cuts-panel"], ["tuneup", "tuneup-panel"], ["combos", "combos-panel"]]) {
      await page.locator(`[data-testid="rail-tabs"] [data-tab="${tab}"]`).click();
      await expect(page.locator(`[data-testid="${panel}"]`)).toContainText(`failed: ${sentence}.`);
    }
    await page.locator('[data-testid="rail-tabs"] [data-tab="pivot"]').click();
    await expect(page.locator('[data-testid="doctor-rail"]')).toContainText(`The pivot request failed: ${sentence}.`);

    await gotoDeck(page, { before });
    for (const open of ["open-suggestions", "open-combos", "open-sweep"]) {
      await page.locator(`[data-testid="${open}"]`).click();
      await expect(page.getByText(`failed: ${sentence}.`)).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(page.getByText(`failed: ${sentence}.`)).toHaveCount(0);
    }
  });

  test("RE2 Deck Doctor's buttons say why nothing happened, and a later success clears it", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const sentence = "Raised by Giants cannot be your commander";
    let refuse = true;
    await gotoDeck(page, {
      before: async (p) => {
        for (const path of ["/deck/complete", "/deck/lands", "/deck/cuts"]) {
          await p.route(`**${API_PREFIX}${path}**`, (route) =>
            refuse
              ? route.fulfill({ status: 400, contentType: "application/json", body: JSON.stringify({ detail: sentence }) })
              : route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ added: [], final_size: 100, cuts: [] }) }));
        }
      },
    });
    await page.locator('[data-testid="open-doctor"]').click();
    const panel = page.locator('[data-testid="doctor-panel"]');
    await panel.locator('[data-testid="doctor-complete"]').click();
    await expect(panel.locator('[role="alert"]')).toHaveText(`Completing the deck failed: ${sentence}.`);
    await panel.getByRole("button", { name: "Lands", exact: true }).click();
    await expect(panel.locator('[role="alert"]')).toHaveCount(0);
    await panel.locator('[data-testid="doctor-fill-lands"]').click();
    await expect(panel.locator('[role="alert"]')).toHaveText(`Filling the lands failed: ${sentence}.`);
    await panel.getByRole("button", { name: "Cuts", exact: true }).click();
    await panel.locator('[data-testid="doctor-cuts"]').click();
    await expect(panel.locator('[role="alert"]')).toHaveText(`The cuts request failed: ${sentence}.`);
    refuse = false;
    await panel.locator('[data-testid="doctor-cuts"]').click();
    await expect(panel).toContainText("Nothing obvious to cut.");
    await expect(panel.locator('[role="alert"]')).toHaveCount(0);
  });

  test("RE3 no sentence from the server (a proxy's page, a list of field errors): the plain line", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, {
      workbench: true,
      before: async (p) => {
        await p.route(`**${API_PREFIX}/deck/recommend**`, (route) =>
          route.fulfill({ status: 502, contentType: "text/html", body: "<html><h1>502 Bad Gateway</h1></html>" }));
        await p.route(`**${API_PREFIX}/deck/combos**`, (route) =>
          route.fulfill({ status: 422, contentType: "application/json", body: JSON.stringify({ detail: [{ loc: ["body", "cards"], msg: "Field required" }] }) }));
      },
    });
    await expect(page.locator('[data-testid="suggest-panel"]')).toContainText("The suggestions request failed.");
    await expect(page.locator('[data-testid="suggest-panel"]')).not.toContainText("502");
    await page.locator('[data-testid="rail-tabs"] [data-tab="combos"]').click();
    await expect(page.locator('[data-testid="combos-panel"]')).toHaveText("The combos request failed.");
  });

  test("F-15 Delete on a focused board card moves focus to a neighbour, not <body>", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    await gotoDeck(page);
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    const card = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${solRing.id}"][data-context="deck"]`).first();
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    await page.keyboard.press("Delete");
    await expect(HEADER(page)).toContainText(`${SEEDED_COUNT - 1} cards`);
    await expect.poll(() => page.evaluate(() => document.activeElement?.getAttribute("data-context") ?? document.activeElement?.tagName)).toBe("deck");
  });

  test("F-16 Mark as cut candidate shows on the board card", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    await gotoDeck(page);
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    const card = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${solRing.id}"][data-context="deck"]`).first();
    await card.scrollIntoViewIfNeeded();
    await card.focus();
    await page.keyboard.press("Shift+F10");
    await page.locator(`${MENU} [role^="menuitem"]`, { hasText: "Mark as cut candidate" }).click();
    await expect(card).toHaveAttribute("data-cut", "true");
  });

  test("F-19 Combos member chips open the card in the explorer", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="rail-tabs"] [data-tab="combos"]').click();
    const chip = page.locator('[data-testid="combos-complete"] button', { hasText: "Thornbite Staff" }).first();
    await chip.click();
    await expect(page.locator('[data-testid="relationship-explorer"]')).toBeVisible();
  });

  test("F-20 Set as commander on an in-deck, in-colour legend reports no phantom pruned cards", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    await gotoDeck(page);
    await openFind(page);
    const kingpin = FX.find.find((c) => c.name === "Krenko, Tin Street Kingpin")!;
    const kc = page.locator(`${FIND} [data-card-id="${kingpin.id}"]`);
    await kc.scrollIntoViewIfNeeded();
    await kc.focus();
    await page.keyboard.press("Enter"); // add it to the deck first
    await expect(HEADER(page)).toContainText(`${SEEDED_COUNT + 1} cards`);
    const board = page.locator(`[data-testid="engine-col-neutral"] [data-card-id="${kingpin.id}"][data-context="deck"]`).first();
    await board.scrollIntoViewIfNeeded();
    await board.focus();
    await page.keyboard.press("Shift+F10");
    await page.locator(`${MENU} [role^="menuitem"]`, { hasText: "Set as commander" }).click();
    const t = page.locator('[data-testid="toast"]').filter({ hasText: "is now the commander" });
    await expect(t).toHaveCount(1);
    await expect(t).not.toContainText("off-color");
  });

  test("F-22 on mobile, key 2 opens the rail sheet on Cuts", async ({ page, isMobile }) => {
    test.skip(!isMobile, "mobile only");
    await gotoDeck(page, { workbench: true });
    await page.locator("h1").first().click();
    await page.keyboard.press("2");
    await expect(page.locator('[data-testid="rail-sheet"]')).toBeVisible();
    await expect(page.locator('[data-testid="rail-tabbar"] [data-tab="cuts"]')).toHaveAttribute("aria-selected", "true");
  });

  test("B touch targets in the mobile Cuts sheet and the toast are ≥ 44 px", async ({ page, isMobile }) => {
    test.skip(!isMobile, "coarse pointer only");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="rail-tabbar"] [data-tab="cuts"]').click();
    const sheet = page.locator('[data-testid="rail-sheet"]');
    const all = sheet.locator('[data-testid="cuts-all"]');
    await expect(all).toBeEnabled();
    expect((await all.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    expect((await sheet.locator('[data-testid="cuts-target"]').boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await all.click();
    const undo = page.locator('[data-testid="toast"]').last().locator('[data-testid="toast-action"]');
    await expect(undo).toBeVisible();
    expect((await undo.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  });
});

// ---------------------------------------------------------------- Bracket floor (plan F5)
test.describe("Bracket floor (mocked /deck/analyze)", () => {
  const analyzeWith = (body: (n: number) => unknown) => async (p: Page) => {
    await p.route(`**${API_PREFIX}/deck/analyze**`, (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body(SEEDED_COUNT)) }));
  };

  test("BF1 the stats panel says what the floor fits, why, what was not checked, what to check by hand", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop sidebar");
    await gotoDeck(page, { before: analyzeWith(analyzeFloorResponse) });
    const sidebar = page.locator('[data-testid="stats-sidebar"]');
    await expect(sidebar).toContainText("≥ Bracket 4");
    const floor = sidebar.locator('[data-testid="bracket-floor"]');
    await expect(floor).toContainText("Fits the card limits of Bracket 4 or higher.");
    await expect(floor).toContainText("2 Game Changers");
    await expect(floor).toContainText("1 two-card combo");
    await expect(floor).toContainText("Demonic Consultation + Thassa's Oracle");
    await expect(floor.locator('[data-testid="bracket-not-checked"] li')).toHaveCount(5);
    await expect(floor.locator('[data-testid="bracket-not-checked"]')).toContainText("mass land denial (barred below Bracket 5)");
    const hand = floor.locator('[data-testid="bracket-hand-check"]');
    await expect(hand).toContainText("not counted in the floor");
    await expect(hand).toContainText("extra turns: Time Warp");
    await expect(hand).toContainText("mass land denial: Armageddon");
    await expect(floor).toContainText("Game Changers from the list saved 2026-12-21; rules of 2026-12-14");
  });

  test("BF2 the workbench header shows the same floor, flags, not-checked count and hand checks", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true, before: analyzeWith(analyzeFloorResponse) });
    const vital = page.locator('[data-testid="bracket-vital"]');
    await expect(vital).toContainText("≥ Bracket 4");
    await expect(vital).toContainText("2 Game Changers");
    await expect(vital.locator('[data-testid="bracket-not-checked"]')).toContainText("5 not checked");
    await expect(vital.locator('[data-testid="bracket-hand-check"]')).toContainText("check by hand");
    const title = (await vital.getAttribute("title")) ?? "";
    expect(title).toContain("Fits the card limits of Bracket 4 or higher.");
    expect(title).toContain("Not checked: extra turns");
    expect(title).toContain("Check by hand: extra turns: Time Warp; mass land denial: Armageddon.");
    await atHeaderSizes(page, isMobile, (at) =>
      expectInHeader(page, at, [
        ...headerCore(page),
        headerFlag(page, "2 Game Changers"),
        headerFlag(page, "1 two-card combo"),
        ["not checked", vital.locator('[data-testid="bracket-not-checked"]'), 55],
        ["check by hand", vital.locator('[data-testid="bracket-hand-check"]'), 60],
      ]));
  });

  test("BF6 the workbench header opens every floor detail on click or tap", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true, before: analyzeWith(analyzeFloorResponse) });
    const vital = page.locator('[data-testid="bracket-vital"]');
    const toggle = vital.locator('[data-testid="bracket-details-toggle"]');
    const details = page.locator('[data-testid="bracket-details"]');
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(details).toHaveCount(0);
    if (isMobile) await toggle.tap();
    else await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(details).toBeVisible();
    await expect(details).toContainText("Fits the card limits of Bracket 4 or higher.");
    await expect(details).toContainText("Game Changers: Demonic Consultation, Thassa's Oracle");
    await expect(details).toContainText("Two-card combos: Demonic Consultation + Thassa's Oracle");
    await expect(details.locator('[data-testid="bracket-not-checked"] li')).toHaveCount(5);
    const hand = details.locator('[data-testid="bracket-hand-check"]');
    await expect(hand).toContainText("not counted in the floor");
    await expect(hand).toContainText("extra turns: Time Warp");
    await expect(hand).toContainText("mass land denial: Armageddon");
    await expect(details).toContainText("Game Changers from the list saved 2026-12-21; rules of 2026-12-14");
    // The panel fits the screen and scrolls inside it rather than running off.
    const vp = page.viewportSize()!;
    const box = (await details.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(vp.width);
    expect(box.y + box.height).toBeLessThanOrEqual(vp.height);
    await page.keyboard.press("Escape");
    await expect(details).toHaveCount(0);
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    // The not-checked count and the hand-check mark open the same panel.
    for (const id of ["bracket-not-checked", "bracket-hand-check"]) {
      const el = vital.locator(`[data-testid="${id}"]`);
      if (isMobile) await el.tap();
      else await el.click();
      await expect(details).toBeVisible();
      // A tap or click outside it (the header's corner) closes it.
      const corner = { position: { x: 4, y: 4 } };
      if (isMobile) await page.locator('[data-testid="deck-header"]').tap(corner);
      else await page.locator('[data-testid="deck-header"]').click(corner);
      await expect(details).toHaveCount(0);
    }
  });

  test("BF10 a click on a flag opens Cuts and closes the details", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true, before: analyzeWith(analyzeFloorResponse) });
    const toggle = page.locator('[data-testid="bracket-details-toggle"]');
    const details = page.locator('[data-testid="bracket-details"]');
    await toggle.click();
    await expect(details).toBeVisible();
    await page.locator('[data-testid="bracket-vital"] button', { hasText: "2 Game Changers" }).click();
    await expect(page.locator('[data-testid="rail-tabs"] [data-tab="cuts"]')).toHaveAttribute("aria-selected", "true");
    await expect(details).toHaveCount(0);

  });

  test("BF11 the details do not reopen by themselves when an emptied deck refills", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard path");
    const { cards } = seededDeckState().state;
    const alone = { state: { cards: { [FX.commander.id]: cards[FX.commander.id] }, basics: {} }, version: 0 };
    await gotoDeck(page, { workbench: true, state: alone, before: analyzeWith(analyzeFloorResponse) });
    const toggle = page.locator('[data-testid="bracket-details-toggle"]');
    const details = page.locator('[data-testid="bracket-details"]');
    await toggle.click();
    await expect(details).toBeVisible();
    // The keyboard removes the last card with the details open (a click would close them).
    await page.locator('[data-testid="remove-commander"]').focus();
    await page.keyboard.press("Enter");
    await expect(toggle).toHaveCount(0);
    await page.keyboard.press("Control+z");
    await expect(toggle).toBeVisible();
    await expect(details).toHaveCount(0);
  });

  test("BF7 with three flags the header clips nothing: name, floor, two flags, +1, both marks", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true, before: analyzeWith(analyzeThreeFlagsResponse) });
    const vital = page.locator('[data-testid="bracket-vital"]');
    await expect(vital).toContainText("≥ Bracket 4");
    const marks = ["bracket-details-toggle", "bracket-not-checked", "bracket-hand-check"].map((id) => vital.locator(`[data-testid="${id}"]`));
    await atHeaderSizes(page, isMobile, async (at) => {
      await expectInHeader(page, at, [
        ...headerCore(page),
        headerFlag(page, "1 Permanent Fast Mana card"),
        headerFlag(page, "2 Game Changers"),
        ["+1", vital.locator('[data-testid="bracket-more-flags"]'), 8],
        ["not checked", marks[1], 55],
        ["check by hand", marks[2], 60],
      ]);
      // The floor and the marks are whole: nothing of their text is cut.
      for (const el of marks) expect(await el.evaluate((n) => n.scrollWidth <= n.clientWidth + 1), at).toBe(true);
    });
  });

  test("BF3 no card limit triggered: the reason line is not shown as a flag", async ({ page, isMobile }) => {
    await gotoDeck(page, { workbench: true, before: analyzeWith(analyzeNoFlagsResponse) });
    const vital = page.locator('[data-testid="bracket-vital"]');
    await expect(vital).toContainText("≥ Bracket 1");
    await expect(vital).toContainText("no Game Changers, fast mana or two-card combos");
    // No flag chips; the only buttons open the details.
    await expect(vital.locator("button:not([aria-haspopup])")).toHaveCount(0);
    const viewport = page.viewportSize()!;
    await atHeaderSizes(page, isMobile, (at) =>
      expectInHeader(page, at, [
        ...headerCore(page),
        ["no-flags text", vital.locator('[data-testid="bracket-no-flags"]'), 150],
        ["not checked", vital.locator('[data-testid="bracket-not-checked"]'), 55],
      ]));
    await page.setViewportSize(viewport);
    if (!isMobile) {
      await gotoDeck(page, { before: analyzeWith(analyzeNoFlagsResponse) });
      await expect(page.locator('[data-testid="bracket-floor"]')).toContainText("No Game Changers, fast mana or two-card combos found.");
    }
  });

  test("BF4 an API older than the floor: its keyword number is shown as an estimate", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop sidebar");
    await gotoDeck(page);
    const floor = page.locator('[data-testid="bracket-floor"]');
    await expect(floor).toContainText("Bracket 3 or higher (estimate).");
    await expect(floor).toContainText("fixture: 1 two-card infinite combo");
    await expect(floor).toContainText("card limits (Game Changers, fast mana, two-card combos) were not checked");
    await expect(floor).not.toContainText("Fits the card limits");
    await expect(floor.locator('[data-testid="bracket-not-checked"]')).toHaveCount(0);
    const sidebar = page.locator('[data-testid="stats-sidebar"]');
    for (const el of [sidebar.getByText("≥ Bracket 3", { exact: true }), floor.getByText("Bracket 3 or higher (estimate).")]) {
      expect((await el.getAttribute("title")) ?? "").not.toContain("A floor from card limits");
    }
  });

  test("BF8 an older API with no keyword flags never says card limits were checked", async ({ page, isMobile }) => {
    const old = (n: number) => ({ ...analyzeResponse(n), bracket: 2, bracket_reasons: [] });
    await gotoDeck(page, { workbench: true, before: analyzeWith(old) });
    const vital = page.locator('[data-testid="bracket-vital"]');
    await expect(vital).toContainText("≥ Bracket 2");
    await expect(vital.locator('[data-testid="bracket-estimate"]')).toContainText("estimate");
    for (const text of [await vital.textContent(), await vital.getAttribute("title")]) {
      expect(text ?? "").not.toContain("no Game Changers");
      expect(text ?? "").not.toContain("A floor from card limits");
      expect(text ?? "").toContain("were not checked");
    }
    await vital.locator('[data-testid="bracket-details-toggle"]').click();
    const details = page.locator('[data-testid="bracket-details"]');
    await expect(details).toContainText("Bracket 2 or higher (estimate).");
    await expect(details).toContainText("were not checked");
    await expect(details).not.toContainText("found");
    if (!isMobile) {
      await gotoDeck(page, { before: analyzeWith(old) });
      const floor = page.locator('[data-testid="bracket-floor"]');
      await expect(floor).toContainText("Bracket 2 or higher (estimate).");
      await expect(floor).toContainText("were not checked");
      await expect(floor).not.toContainText("found");
    }
  });

  test("BF5 a Game Changer in the Find grid carries the GC badge", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop Find grid");
    await gotoDeck(page);
    await openFind(page);
    // The mock flags cards from the rules file's dated list, as the API does today.
    const flagged = FX.find.map(withGameChanger).filter((c) => c.game_changer);
    const plain = FX.find.map(withGameChanger).find((c) => !c.game_changer)!;
    expect(flagged.length).toBeGreaterThan(0);
    await expect(page.locator(`${FIND} .dd-badge-gc`)).toHaveCount(flagged.length);
    await expect(page.locator(`${FIND} [data-card-id="${flagged[0].id}"] .dd-badge-gc`)).toHaveText("GC");
    await expect(page.locator(`${FIND} [data-card-id="${plain.id}"] .dd-badge-gc`)).toHaveCount(0);
  });
});

// ---------------------------------------------------------------- The command zone in query keys
// Promoting a partner already in the 99 changes only its zone: the deck's ids and quantities
// stay the same. Every answer that depends on the command zone must be asked for again.
test.describe("Promoting a partner from the 99 asks the back end again", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "keyboard/menu path");
  const [thrasios, dargo] = FX.partnerPair;
  const rail = (tab: string) => (page: Page) => page.locator(`[data-testid="rail-tabs"] [data-tab="${tab}"]`).click();
  const panel = (testid: string) => (page: Page) => page.locator(`[data-testid="${testid}"]`).click();
  const upgradeSolRing = async (page: Page) => {
    const solRing = FX.deck.find((c) => c.name === "Sol Ring")!;
    await menuPick(page, solRing.id, "Swap for a better card");
  };
  const cases: { what: string; path: string; workbench?: boolean; open?: (page: Page) => Promise<unknown> }[] = [
    { what: "bracket floor (classic)", path: "/deck/analyze" },
    { what: "bracket floor (workbench)", path: "/deck/analyze", workbench: true },
    { what: "diagnosis", path: "/deck/diagnose" },
    { what: "Suggest tab", path: "/deck/recommend", workbench: true },
    { what: "Cuts tab", path: "/deck/cuts", workbench: true, open: rail("cuts") },
    { what: "Tune-up tab", path: "/deck/upgrade-sweep", workbench: true, open: rail("tuneup") },
    { what: "Combos tab", path: "/deck/combos", workbench: true, open: rail("combos") },
    { what: "Pivot tab", path: "/deck/pivot", workbench: true, open: rail("pivot") },
    { what: "Suggestions panel", path: "/deck/recommend", open: panel("open-suggestions") },
    { what: "Combos panel", path: "/deck/combos", open: panel("open-combos") },
    { what: "Tune-up panel", path: "/deck/upgrade-sweep", open: panel("open-sweep") },
    { what: "synergy graph", path: "/deck/graph", open: panel("open-graph") },
    { what: "card upgrade panel", path: "/deck/card-upgrade", open: upgradeSolRing },
  ];
  for (const c of cases) {
    test(`QK ${c.what}: ${c.path}`, async ({ page }) => {
      const zones: string[][] = [];
      page.on("request", (r) => {
        if (new URL(r.url()).pathname !== `${API_PREFIX}${c.path}` || r.method() !== "POST") return;
        const body = r.postDataJSON() as { cards: { id: string; zone: string }[] };
        zones.push(body.cards.filter((e) => e.zone === "Commanders").map((e) => e.id).sort());
      });
      const answer = (path: string, body: unknown) => (p: Page) =>
        p.route(`**${API_PREFIX}${path}**`, (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) }));
      await gotoDeck(page, {
        workbench: c.workbench,
        state: partnerDeckState(),
        before: async (p) => {
          await answer("/deck/graph", { nodes: [], edges: [] })(p);
          await answer("/deck/card-upgrade", { target: null, options: [] })(p);
        },
      });
      await c.open?.(page);
      await expect.poll(() => zones.at(-1)).toEqual([thrasios.id]);
      if (c.open && !c.workbench) await page.keyboard.press("Escape");
      await menuPick(page, dargo.id, "Add as partner");
      if (c.open && !c.workbench) await c.open(page);
      await expect.poll(() => zones.at(-1), { timeout: 5000 }).toEqual([thrasios.id, dargo.id].sort());
    });
  }

  test("QK card upgrade panel: a changed 99", async ({ page }) => {
    // The back end leaves out what the deck holds and rates against the rest of it.
    const sent: number[] = [];
    await gotoDeck(page, {
      state: partnerDeckState(),
      before: (p) =>
        p.route(`**${API_PREFIX}/deck/card-upgrade**`, (route) => {
          sent.push((route.request().postDataJSON() as { cards: unknown[] }).cards.length);
          return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ target: null, options: [] }) });
        }),
    });
    await upgradeSolRing(page);
    await expect.poll(() => sent.length).toBe(1);
    await page.keyboard.press("Escape");
    await menuPick(page, dargo.id, "Remove from deck");
    await upgradeSolRing(page);
    await expect.poll(() => sent.at(-1), { timeout: 5000 }).toBe(sent[0] - 1);
  });

  for (const workbench of [false, true]) {
    test(`BF9 the new floor is shown (${workbench ? "workbench" : "classic"})`, async ({ page }) => {
      const before = async (p: Page) => {
        await p.route(`**${API_PREFIX}/deck/analyze**`, (route) => {
          const body = route.request().postDataJSON() as { cards: { id: string; zone: string }[] };
          const led = body.cards.some((e) => e.zone === "Commanders" && e.id === dargo.id);
          const r = (led ? analyzeFloorResponse : analyzeNoFlagsResponse)(SEEDED_COUNT);
          return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(r) });
        });
      };
      await gotoDeck(page, { workbench, state: partnerDeckState(), before });
      const shown = page.locator(workbench ? '[data-testid="bracket-vital"]' : '[data-testid="stats-sidebar"]');
      await expect(shown).toContainText("≥ Bracket 1");
      await menuPick(page, dargo.id, "Add as partner");
      await expect(shown).toContainText("≥ Bracket 4");
    });
  }
});

// ---------------------------------------------------------------- Who may lead (one rule)
test.describe("Set as commander follows the API's is_commander (backend app/commanders.py)", () => {
  const menuLabels = (page: Page) =>
    page.locator(`${MENU} [role^="menuitem"]`).evaluateAll((els) =>
      els.map((e) => (e.querySelector(".dd-menu-label")?.textContent ?? e.textContent ?? "").replace("↗", "").trim()),
    );
  /** The Find grid answers with `cards`, whatever the query. */
  const findServes = (cards: unknown[]) => async (p: Page) => {
    await p.route(new RegExp(`${API_PREFIX}/cards(\\?.*)?$`), (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(cards) }));
  };
  const menuOf = async (page: Page, selector: string) => {
    const el = page.locator(selector).first();
    await el.scrollIntoViewIfNeeded();
    await el.focus();
    await page.keyboard.press("Shift+F10");
    await expect(page.locator(MENU)).toBeVisible();
    const got = await menuLabels(page);
    await page.keyboard.press("Escape");
    return got;
  };
  const [shorikai, westvale] = FX.commanderRule;

  test("CR1 the flag decides, not the words 'Legendary Creature'", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    expect([shorikai.is_commander, westvale.is_commander]).toEqual([true, false]);
    await gotoDeck(page, { before: findServes(FX.commanderRule) });
    await openFind(page);
    // A legendary Vehicle may lead; its type line has no "Legendary Creature".
    expect(await menuOf(page, `${FIND} [data-card-id="${shorikai.id}"]`)).toContain("Set as commander");
    // "Land // Legendary Creature — Demon": only the front face counts.
    expect(await menuOf(page, `${FIND} [data-card-id="${westvale.id}"]`)).not.toContain("Set as commander");
  });

  test("CR2 an in-deck legendary enchantment creature is offered as commander", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    const purphoros = FX.deck.find((c) => c.name === "Purphoros, God of the Forge")!;
    expect(purphoros.is_commander).toBe(true);
    await gotoDeck(page);
    expect(await menuOf(page, `[data-card-id="${purphoros.id}"][data-context="deck"]`)).toContain("Set as commander");
  });

  test("CR3 a card object without the flag (saved before the API sent it) keeps the old test", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "keyboard/menu path");
    const kingpin = FX.find.find((c) => c.name === "Krenko, Tin Street Kingpin")!;
    const bare = [kingpin, shorikai].map(({ is_commander: _drop, ...c }) => c);
    await gotoDeck(page, { before: findServes(bare) });
    await openFind(page);
    expect(await menuOf(page, `${FIND} [data-card-id="${kingpin.id}"]`)).toContain("Set as commander");
    expect(await menuOf(page, `${FIND} [data-card-id="${shorikai.id}"]`)).not.toContain("Set as commander");
  });
});

// ---------------------------------------------------------------- Who may pair, and the zone's colors
test.describe("Partners and colors follow the API (backend app/commanders.py)", () => {
  test.skip(({ isMobile }) => Boolean(isMobile), "keyboard/menu path");
  const [faceless, wyll, giants, atreus, kratos, ellie] = FX.partnerRule;
  const [thrasios, dargo] = FX.partnerPair;
  const ADD = "Add as partner";

  /** The names, among `candidates` in the 99, whose menu offers "Add as partner". */
  const offered = async (page: Page, commander: Card, candidates: Card[]) => {
    await gotoDeck(page, { state: deckLedBy([commander], candidates) });
    const out: string[] = [];
    for (const c of candidates) {
      const el = page.locator(`[data-card-id="${c.id}"][data-context="deck"]`).first();
      await el.scrollIntoViewIfNeeded();
      await el.focus();
      await page.keyboard.press("Shift+F10");
      await expect(page.locator(MENU)).toBeVisible();
      if (await page.locator(`${MENU} [role^="menuitem"]`, { hasText: ADD }).count()) out.push(c.name);
      await page.keyboard.press("Escape");
      await expect(page.locator(MENU)).toHaveCount(0);
    }
    return out;
  };
  const names = (...cards: Card[]) => cards.map((c) => c.name);

  test("PR1 \"Partner—[text]\" pairs only with the same text, never with plain Partner", async ({ page }) => {
    expect(await offered(page, atreus, [kratos, ellie, thrasios])).toEqual(names(kratos));
    expect(await offered(page, thrasios, [dargo, atreus, ellie])).toEqual(names(dargo));
  });

  test("PR2 Faceless One is a Background beside a chooser, and a chooser beside a Background", async ({ page }) => {
    expect(await offered(page, wyll, [faceless, giants, thrasios])).toEqual(names(faceless, giants));
    expect(await offered(page, faceless, [giants, wyll, dargo])).toEqual(names(giants, wyll));
  });

  test("PR3 the partner picker asks the API who can partner this commander", async ({ page }) => {
    // Raised by Giants cannot lead a deck alone, so the plain commander list never has it.
    await gotoDeck(page, {
      state: deckLedBy([faceless]),
      before: (p) =>
        p.route(`**${API_PREFIX}/cards/commanders**`, (route) => {
          const lead = new URL(route.request().url()).searchParams.get("partner_for");
          const list = lead === faceless.id ? [giants, wyll] : [thrasios, dargo, faceless, atreus];
          return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(list) });
        }),
    });
    await page.locator('[data-testid="add-partner"]').click();
    const find = page.locator('[data-testid="find-panel"]');
    await expect(find).toContainText("2 of 2 commanders");
    await find.locator('[data-testid="commander-tile"]').first().click();
    await expect(page.locator(`[data-card-id="${giants.id}"][data-context="commander"]`).first()).toBeVisible();
    await expect(page.locator(`[data-card-id="${faceless.id}"][data-context="commander"]`).first()).toBeVisible();
  });

  /** The plain commander list, and the legal partners of `thrasios`. */
  const lists = (p: Page) =>
    p.route(`**${API_PREFIX}/cards/commanders**`, (route) => {
      const lead = new URL(route.request().url()).searchParams.get("partner_for");
      const list = lead ? [dargo, FX.partnerNamed[2]] : [thrasios, atreus, faceless];
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(list) });
    });

  test("PR8 the search that found the commander does not hide its partners", async ({ page }) => {
    await gotoDeck(page, { state: deckLedBy([atreus]), before: lists });
    const find = page.locator('[data-testid="find-panel"]');
    await find.getByRole("button", { name: "Commanders" }).click();
    await find.getByPlaceholder("Search commanders").fill("thras");
    await find.getByRole("button", { name: "U", exact: true }).click();
    await find.locator('[data-testid="commander-tile"]').first().click();
    await page.locator('[data-testid="add-partner"]').click();
    await expect(find).toContainText("2 of 2 commanders");
    await expect(find.getByPlaceholder("Search commanders")).toHaveValue("");
    // Nor does the search for the partner stay behind for the next commander.
    await find.getByPlaceholder("Search commanders").fill("dargo");
    await find.getByRole("button", { name: "Cancel" }).click();
    await expect(find).toContainText("3 of 3 commanders");
  });

  test("PR9 a deck that gets its partner elsewhere leaves the picker: never a third commander", async ({ page }) => {
    await gotoDeck(page, { state: deckLedBy([thrasios], [dargo]), before: lists });
    const find = page.locator('[data-testid="find-panel"]');
    const leaders = page.locator('[data-testid="commander-strip"] [data-card-id][data-context="commander"]');
    await page.locator('[data-testid="add-partner"]').click();
    await expect(find).toContainText("Pick a valid partner for");
    await menuPick(page, dargo.id, ADD);
    await expect(leaders).toHaveCount(2);
    await expect(find).not.toContainText("Pick a valid partner for");
    // The list is the plain one again: a pick there replaces the commanders.
    await expect(find).toContainText("3 of 3 commanders");
    await find.locator('[data-testid="commander-tile"]').nth(1).click();
    await expect(leaders).toHaveCount(1);
  });

  test("PR10 another commander while picking a partner ends the pick, and its search with it", async ({ page }) => {
    await gotoDeck(page, { state: deckLedBy([thrasios], [atreus]), before: lists });
    const find = page.locator('[data-testid="find-panel"]');
    await page.locator('[data-testid="add-partner"]').click();
    await expect(find).toContainText("Pick a valid partner for");
    await find.getByPlaceholder("Search commanders").fill("dargo");
    await menuPick(page, atreus.id, "Set as commander");
    await expect(find).not.toContainText("Pick a valid partner for");
    await expect(find.getByPlaceholder("Search commanders")).toHaveValue("");
    await expect(find).toContainText("3 of 3 commanders");
  });

  test("PR11 the partner list is never asked for with the colors of the last search", async ({ page }) => {
    const asked: string[] = [];
    page.on("request", (r) => r.url().includes("partner_for=") && asked.push(new URL(r.url()).search));
    await gotoDeck(page, { state: deckLedBy([thrasios]), before: lists });
    const find = page.locator('[data-testid="find-panel"]');
    await find.getByRole("button", { name: "Commanders" }).click();
    await find.getByRole("button", { name: "U", exact: true }).click();
    await page.locator('[data-testid="add-partner"]').click();
    await expect(find).toContainText("Pick a valid partner for");
    await expect.poll(() => asked.length).toBeGreaterThan(0);
    expect(asked.filter((q) => /colors=U/.test(q))).toEqual([]);
  });

  test("PR4 card objects saved before the API sent the fields still pair, and never wrongly", async ({ page }) => {
    const old = ({ partner_seeks: _s, partner_fills: _f, ...c }: Card): Card => c;
    expect(await offered(page, old(thrasios), [dargo, atreus].map(old))).toEqual(names(dargo));
    // A saved commander beside cards the API just sent. Faceless One is a Background too.
    expect(await offered(page, old(wyll), [giants, faceless, thrasios])).toEqual(names(giants, faceless));
  });

  test("PR6 saved cards: a comma in a \"Partner with\" name, two abilities, \"Partner—[text]\"", async ({ page }) => {
    const old = ({ partner_seeks: _s, partner_fills: _f, ...c }: Card): Card => c;
    const [frodo, sam, amy, doctor] = FX.partnerNamed;
    expect(await offered(page, old(frodo), [sam, doctor])).toEqual(names(sam));
    expect(await offered(page, old(amy), [doctor, sam])).toEqual(names(doctor));
    expect(await offered(page, old(atreus), [kratos, ellie])).toEqual(names(kratos));
  });

  test("PR7 five pips stay round in the workbench header", async ({ page }) => {
    for (const width of [1024, 1280, 1440, 1536, 1600]) {
      await page.setViewportSize({ width, height: 900 });
      await gotoDeck(page, { workbench: true, state: deckLedBy([faceless]) });
      const pips = page.locator('[data-testid="deck-header-pips"] > span');
      await expect(pips).toHaveCount(5);
      const widths = await pips.evaluateAll((els) => els.map((e) => Math.round(e.getBoundingClientRect().width)));
      expect(widths, `at ${width}`).toEqual([16, 16, 16, 16, 16]);
    }
  });

  test("PR5 the pips show the colors the API gives the command zone", async ({ page }) => {
    const headerPips = page.locator('[data-testid="deck-header-pips"] > span');
    const stripPips = page.locator('[data-testid="commander-pips"] > span');
    // Faceless One chooses its color: all five (owner ruling), though its printed identity is none.
    await gotoDeck(page, { workbench: true, state: deckLedBy([faceless]) });
    await expect(headerPips).toHaveText(["W", "U", "B", "R", "G"]);
    await expect(stripPips).toHaveText(["W", "U", "B", "R", "G"]);
    // Two commanders: the header shows the zone's colors, the strip each card's own.
    await gotoDeck(page, { workbench: true, state: deckLedBy([thrasios, dargo]) });
    await expect(headerPips).toHaveText(["U", "R", "G"]);
    await expect(stripPips).toHaveText(["U", "G", "R"]);
    // Saved before the API sent commander_identity: the printed identity, as before.
    const { commander_identity: _i, ...old } = thrasios;
    await gotoDeck(page, { workbench: true, state: deckLedBy([old]) });
    await expect(headerPips).toHaveText(["U", "G"]);
  });
});

// ---------------------------------------------------------------- The three suggestion lists
test.describe("Suggestions: Core, Fits your deck, Lands", () => {
  const cmd = FX.commander.name;
  const answer = (body: unknown) => (p: Page) =>
    p.route(`**${API_PREFIX}/deck/recommend**`, (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) }));
  /** Both homes of the lists: the workbench rail tab and the classic panel. */
  const homes = [
    { home: "Suggest tab", workbench: true, section: "suggest-section", row: '[data-testid="rail-row"]' },
    { home: "Suggestions panel", workbench: false, section: "suggestion-section", row: "li:has([data-testid='suggestion-add'])" },
  ];
  const openLists = async (page: Page, workbench: boolean, body: unknown) => {
    await gotoDeck(page, { workbench, before: answer(body) });
    if (!workbench) await page.locator('[data-testid="open-suggestions"]').click();
  };
  const leads = (root: import("@playwright/test").Locator) => root.locator("[data-reason-sentence]").allTextContents();

  test.describe("desktop", () => {
    test.skip(({ isMobile }) => Boolean(isMobile), "desktop composition");
    for (const h of homes) {
      test(`SG1 ${h.home}: three headed lists, each row led by the back end's first reason`, async ({ page }) => {
        const body = sectionsRecommendResponse();
        await openLists(page, h.workbench, body);
        const section = (key: string) => page.locator(`[data-testid="${h.section}-${key}"]`);
        for (const [key, title, rows] of [["core", "Core for this commander", body.core], ["fits", "Fits your deck", body.fits], ["lands", "Lands", body.lands]] as const) {
          await expect(section(key)).toContainText(title);
          await expect(section(key).locator(h.row)).toHaveCount(rows.length);
          for (const [i, r] of rows.entries()) await expect(section(key).locator(h.row).nth(i)).toContainText(r.card.name);
        }
        expect(await leads(section("core"))).toEqual([61, 44, 30].map((n) => `In ${n} % of ${cmd}'s EDHREC decks.`));
        expect(await leads(section("fits"))).toEqual([21, 9].map((n) => `Real decks run it with ${n} of your cards.`));
        expect(await leads(section("lands"))).toEqual([`In 20 % of ${cmd}'s EDHREC decks.`, "Format staple in your colors — not deck-specific."]);
        // The chips and the "why" list keep the same order.
        const first = section("fits").locator(h.row).first();
        await expect(first.locator("[data-reason-chip]")).toHaveText([/REAL DECKS/, /EDHREC/]);
        await first.getByRole("button", { name: /why/i }).click();
        await expect(first.locator("[data-reason-evidence] li")).toHaveText([/played alongside 21/, /EDHREC synergy/, /in 35%/]);
      });

      test(`SG2 ${h.home}: an older back end without the three lists: one list, its order kept`, async ({ page }) => {
        const { suggestions, tier } = sectionsRecommendResponse();
        await openLists(page, h.workbench, { tier, suggestions });
        const root = page.locator(`[data-testid="${h.workbench ? "suggest-panel" : "suggestions-panel"}"]`);
        await expect(root.locator(h.row)).toHaveCount(suggestions.length);
        await expect(page.locator(`[data-testid^="${h.section}-"]`)).toHaveCount(0);
        expect(await leads(root)).toEqual([
          ...[21, 9].map((n) => `Real decks run it with ${n} of your cards.`),
          ...[61, 44, 30].map((n) => `In ${n} % of ${cmd}'s EDHREC decks.`),
        ]);
      });

      test(`SG3 ${h.home}: a card that would raise the bracket floor says to what, and why`, async ({ page }) => {
        const body = sectionsRecommendResponse();
        await openLists(page, h.workbench, body);
        const chip = page.locator('[data-testid="floor-chip"]');
        await expect(chip).toHaveCount(1);
        await expect(chip).toHaveText("Bracket 3+");
        await expect(chip).toHaveAttribute("title", "Game Changer: the deck would then fit Bracket 3 or higher");
        await expect(page.locator(h.row).filter({ has: chip })).toContainText(body.core[1].card.name);
      });

      test(`SG4 ${h.home}: no EDHREC page: Core says it is generic staples`, async ({ page }) => {
        await openLists(page, h.workbench, sectionsRecommendResponse({ noPage: true }));
        await expect(page.locator(`[data-testid="${h.section}-core"]`)).toContainText("No EDHREC page for this commander — generic staples in your colors.");
        await openLists(page, h.workbench, { ...sectionsRecommendResponse({ noPage: true }), core_source: "similar_decks" });
        await expect(page.locator(`[data-testid="${h.section}-core"]`)).toContainText("No EDHREC page for this commander — what the real decks most like yours play.");
      });
    }

    test("SG5 Hide staples hides Core and the generic picks, and the empty list says what it hid", async ({ page }) => {
      const body = sectionsRecommendResponse();
      await openLists(page, true, body);
      const panel = page.locator('[data-testid="suggest-panel"]');
      const hide = panel.getByRole("checkbox", { name: "Hide staples" });
      await expect(hide).not.toBeChecked();
      await hide.check();
      await expect(panel.locator('[data-testid="suggest-section-core"]')).toHaveCount(0);
      await expect(panel.locator('[data-testid="suggest-section-fits"] [data-testid="rail-row"]')).toHaveCount(2);
      await expect(panel.locator('[data-testid="suggest-section-lands"] [data-testid="rail-row"]')).toHaveCount(1);
      await hide.uncheck();
      await expect(panel.locator('[data-testid="suggest-section-core"] [data-testid="rail-row"]')).toHaveCount(3);

      await openLists(page, true, { ...body, fits: [], lands: [] });
      await panel.getByRole("checkbox", { name: "Hide staples" }).check();
      await expect(panel).toContainText("Nothing left to suggest — untick Hide staples to see the Core list.");
    });
  });

  test("SG7 Deck Doctor's cut list opens with why the card is weak, not with why to keep it", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const why = "Below your deck's average on being played with your cards (real decks run it with 0 of your other cards; 60 of your 61 other nonland cards rate higher).";
    const reasons = [
      { signal: "cooccurrence", detail: "played with 0 of your other cards", value: 0 },
      { signal: "edhrec", detail: "EDHREC: in 80% of this commander's decks (synergy +0.10)", value: 0.8 },
    ];
    const [told, old] = FX.deck;
    await gotoDeck(page, {
      before: (p) =>
        p.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
          route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ cuts: [
            { card: told, contribution: 0.05, reasons, reason: why },
            { card: old, contribution: 0.06, reasons, reason: null }, // an older back end: no sentence
          ] }) })),
    });
    await page.locator('[data-testid="open-doctor"]').click();
    const panel = page.locator('[data-testid="doctor-panel"]');
    await panel.getByRole("button", { name: "Cuts", exact: true }).click();
    await panel.locator('[data-testid="doctor-cuts"]').click();
    await expect(panel.locator("[data-reason-sentence]")).toHaveText([why, "Real decks run it with 0 of your cards."]);
  });

  test("SG9 a row whose only reasons are empty EDHREC numbers offers no empty \"why\" list", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const row = (card: Card, value: number) => ({
      card, contribution: 0.05, reasons: [{ signal: "edhrec", detail: "EDHREC: in 0% of this commander's decks (synergy +0.00)", value }],
      reason: "Fixture sentence.", role: "ramp", role_before: 10, quota: 10, quota_after: 9, breaks_quota: false,
      curve_bin: 2, curve_before: 8, curve_after: 7, curve_ideal: 6.5,
    });
    await gotoDeck(page, {
      workbench: true,
      before: (p) =>
        p.route(`**${API_PREFIX}/deck/cuts**`, (route) =>
          route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
            cuts: [row(FX.deck[0], 0), row(FX.deck[1], 0.4)], over_by: 2, target: 2, shortfall: 0, unknown_ids: [] }) })),
    });
    await page.locator('[data-testid="rail-tabs"] [data-tab="cuts"]').click();
    const rows = page.locator('[data-testid="rail-row"]');
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(1).getByRole("button", { name: /why/ })).toHaveCount(1);
    await expect(rows.nth(0).getByRole("button", { name: /why/ })).toHaveCount(0);
  });

  test("SG10 with two commanders no number is said to be the first one's", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    const two = FX.partnerPair.map((c) => c.name).join(" or ");
    const suggestion = (card: Card, signal: string, detail: string) => ({ card, score: 0.5, role: "ramp", reasons: [{ signal, detail, value: 0.25 }] });
    const core = [suggestion(FX.find[0], "edhrec_inclusion", `in 25% of ${two} decks on EDHREC`), suggestion(FX.find[1], "edhrec", `EDHREC synergy with ${two}`)];
    const cut = { card: FX.deck[0], contribution: 0.05, reason: null, role: "ramp", role_before: 10, quota: 10, quota_after: 9, breaks_quota: false,
      curve_bin: 2, curve_before: 8, curve_after: 7, curve_ideal: 6.5,
      reasons: [{ signal: "edhrec", detail: "EDHREC: in 25% of one of your commanders' decks (synergy +0.03)", value: 0.25 }] };
    await gotoDeck(page, {
      state: deckLedBy([...FX.partnerPair]),
      before: async (p) => {
        await answer({ ...sectionsRecommendResponse(), core, fits: [], lands: [] })(p);
        await p.route(`**${API_PREFIX}/deck/cuts**`, (route) => route.fulfill({ status: 200, contentType: "application/json",
          body: JSON.stringify({ cuts: [cut], over_by: 1, target: 1, shortfall: 0, unknown_ids: [] }) }));
      },
    });
    await page.locator('[data-testid="open-suggestions"]').click();
    await expect(page.locator('[data-testid="suggestion-section-core"] [data-reason-sentence]')).toHaveText([
      `In 25 % of ${two}'s EDHREC decks.`, `Signature card for ${two} on EDHREC.`]);
    await page.keyboard.press("Escape");
    await page.locator('[data-testid="open-doctor"]').click();
    const panel = page.locator('[data-testid="doctor-panel"]');
    await panel.getByRole("button", { name: "Cuts", exact: true }).click();
    await panel.locator('[data-testid="doctor-cuts"]').click();
    await expect(panel.locator("[data-reason-sentence]")).toHaveText(["In 25 % of one of your commanders' decks on EDHREC."]);
  });

  test("SG11 a card similar decks play says how many of them, on both homes and on a phone", async ({ page, isMobile }) => {
    const body = sectionsRecommendResponse();
    const similar = (n: number, detail: string) => ({ signal: "similar_decks", value: n / 10, detail });
    const [a, b] = body.fits;
    const fits = [
      { ...a, reasons: [similar(7, "7 of the 10 decks most like yours play it"), ...a.reasons] },
      { ...b, reasons: [...b.reasons.slice(0, 1), similar(1, "1 of the 10 decks most like yours plays it")] },
    ];
    for (const h of isMobile ? homes.slice(0, 1) : homes) {
      await openLists(page, h.workbench, { ...body, fits });
      if (isMobile) await page.locator('[data-testid="rail-tabbar"] [data-tab="suggest"]').tap();
      const rows = page.locator(`[data-testid="${h.section}-fits"]`).locator(h.row);
      await expect(rows.nth(0).locator("[data-reason-sentence]")).toHaveText("7 of the 10 decks most like yours play it.");
      await expect(rows.nth(0).locator("[data-reason-chip]").first()).toHaveText(/^SIMILAR DECKS\s*0\.7$/);
      // Second place: the back end's order leads with another reason, and this one is in the list.
      await expect(rows.nth(1).locator("[data-reason-sentence]")).toHaveText("Real decks run it with 9 of your cards.");
      await rows.nth(1).getByRole("button", { name: /why/i }).click();
      await expect(rows.nth(1).locator("[data-reason-evidence] li").nth(1)).toHaveText(/SIMILAR DECKS.*1 of the 10 decks most like yours plays it/);
      const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(wide).toBeLessThanOrEqual(0);
    }
  });

  test("SG12 an empty deck without an EDHREC page: the commander's own decks, not called generic staples", async ({ page, isMobile }) => {
    const none = sectionsRecommendResponse({ noPage: true });
    const own = (detail: string, value: number) => ({ signal: "commander_decks", value, detail });
    const body = {
      ...none,
      tier: "color_staple",                                            // of the old single list
      core_source: "commander_decks",
      core: none.core.map((r, i) => ({ ...r, reasons: [i ? own("1 of the 4 public decks we have for this commander plays it", 0.25) : own("3 of the 4 public decks we have for this commander play it", 0.75)] })),
      fits: none.fits.map((r) => ({ ...r, reasons: [own("both public decks we have for this commander play it", 1)] })),
    };
    for (const h of isMobile ? homes.slice(0, 1) : homes) {
      await openLists(page, h.workbench, body);
      if (isMobile) await page.locator('[data-testid="rail-tabbar"] [data-tab="suggest"]').tap();
      const core = page.locator(`[data-testid="${h.section}-core"]`);
      await expect(core).toContainText("No EDHREC page for this commander — what its own public decks play.");
      await expect(core.locator("[data-reason-sentence]").first()).toHaveText("3 of the 4 public decks we have for this commander play it.");
      await expect(core.locator("[data-reason-chip]").first()).toHaveText(/^COMMANDER DECKS\s*0\.75$/);
      await expect(page.locator(`[data-testid="${h.section}-fits"] [data-reason-sentence]`).first()).toHaveText("Both public decks we have for this commander play it.");
      if (h.workbench) {
        const panel = page.locator('[data-testid="suggest-panel"]');
        await expect(panel).toContainText("Source: real decks");
        await expect(panel).not.toContainText("these are generic staples");
      } else {
        await expect(page.locator('[data-testid="suggestion-tier"]')).toHaveText("REAL DECKS");
      }
      const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(wide).toBeLessThanOrEqual(0);
    }
    if (isMobile) return;
    // The other ways the two fields can meet: similar decks beside an old list of staples,
    // own decks beside an old list with signals, and a back end from before the three lists.
    const panel = page.locator('[data-testid="suggest-panel"]');
    await openLists(page, true, { ...body, core_source: "similar_decks" });
    await expect(panel).toContainText("Source: real decks (no EDHREC page");
    await openLists(page, true, { ...body, tier: "cooccurrence" });
    await expect(panel).toContainText("Source: real decks · mechanics · combos");
    await expect(panel).toContainText("what its own public decks play");
    await openLists(page, true, { tier: "color_staple", suggestions: none.suggestions });
    await expect(panel).toContainText("these are generic staples");
    // Really nothing but staples: that is still said.
    await openLists(page, true, { ...none, tier: "color_staple" });
    await expect(page.locator('[data-testid="suggest-panel"]')).toContainText("these are generic staples");
  });

  test("SG8 How We Calc describes the lists on screen and claims nothing the code does not do", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page);
    await page.locator('[data-testid="open-how-we-calc"]').click();
    const how = page.locator('[data-testid="how-we-calc"]');
    for (const said of [
      "EDHREC counts for the most",
      "Core for this commander", "Fits your deck", "Lands",            // the headings of the lists
      "generic staples in your colors",                                 // a commander without a page
      "fits Bracket 4 or higher", "At most three cards per list",       // the combo rules
      "It is a floor", "extra turns", "mass land denial",               // the bracket floor
      "do not use the efficiency score", "do not check whether you have enough ramp",
      "several cards that do the same job",
      "Cards other than lands", "would complete any combo of only two cards", "it can cut lands",
      "the 10 real decks most like yours", "rare cards count more",      // similar decks (F8)
      "fewer than 100 decks", "is a small popularity count",
      "the 20 real decks most like yours", "which count double",         // Core without a page
      "Before you choose a card", "all public decks we have for your commander",      // an empty deck
    ]) await expect(how, said).toContainText(said);
    for (const gone of [/sanity check/i, /eight versions/i, /covers a job/i, /four-way/i, /break ties/i, /isn.t calculating/i, /does not count here/i])
      await expect(how).not.toContainText(gone);
  });

  test("SG6 phone: the Suggest sheet shows the three lists", async ({ page, isMobile }) => {
    test.skip(!isMobile, "phone composition");
    await gotoDeck(page, { workbench: true, before: answer(sectionsRecommendResponse()) });
    await page.locator('[data-testid="rail-tabbar"] [data-tab="suggest"]').tap();
    for (const [key, n] of [["core", 3], ["fits", 2], ["lands", 2]] as const) {
      await expect(page.locator(`[data-testid="suggest-section-${key}"] [data-testid="rail-row"]`)).toHaveCount(n);
    }
  });
});

// ---------------------------------------------------------------- Land tools (review Q10, 2026-12-22)
// The API returns basics as copies to ADD ("Mountain ×3"); the Doctor panel used to set the
// deck's count to that number, so 67 Mountains became 3, and Undo deleted them all.
test.describe("Land tools add to the deck's basics (review Q10, mocked backend)", () => {
  const threeMountains = () => ({
    added: [{ card: FX.basic, zone: "Lands", quantity: 3, reason: "basic land (pip ratio)" }],
    final_size: SEEDED_COUNT + 3,
  });
  const cases = [
    { tab: "Lands", path: "/deck/lands", run: "doctor-fill-lands", undo: "doctor-undo-lands" },
    { tab: "Complete", path: "/deck/complete", run: "doctor-complete", undo: "doctor-undo" },
  ];
  for (const c of cases) {
    test(`Q10 ${c.tab}: three Mountains returned join the deck's Mountains; Undo takes back three`, async ({ page, isMobile }) => {
      test.skip(Boolean(isMobile), "the classic Doctor panel");
      await gotoDeck(page, {
        before: (p) =>
          p.route(`**${API_PREFIX}${c.path}**`, (route) =>
            route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(threeMountains()) })),
      });
      await page.getByTitle("Deck Doctor").click();
      await page.getByRole("button", { name: c.tab, exact: true }).click();
      await page.getByTestId(c.run).click();
      await expect(HEADER(page)).toContainText(`${SEEDED_COUNT + 3} cards`);
      const stored = await page.evaluate(() => JSON.parse(localStorage.getItem("simmander.deck")!).state);
      expect(stored.basics[FX.basic.id].quantity).toBe(FX.basicQuantity + 3);
      await page.getByTestId(c.undo).click();
      await expect(HEADER(page)).toContainText(`${SEEDED_COUNT} cards`);
    });
  }

  for (const c of [
    { added: 29, over: { nonlands_over: 8, final_size: 100 }, line: "Your deck already had 8 more other cards than fit beside its lands. So 8 fewer lands were added." },
    { added: 0, over: { nonlands_over: 8, final_size: 106 }, line: "Your deck already had 8 more other cards than fit beside its lands. It has 106 cards: cut 6." },
    { added: 0, over: { nonlands_over: 0, final_size: 100 }, line: null },
  ])
    test(`Fill in my lands says why it adds ${c.added} and stops at ${c.over.final_size}: ${c.line ? "too many other cards" : "at target"}`, async ({ page, isMobile }) => {
      test.skip(Boolean(isMobile), "the classic Doctor panel");
      const added = c.added ? [{ card: FX.basic, zone: "Lands", quantity: c.added, reason: "basic land (pip ratio)" }] : [];
      await gotoDeck(page, {
        before: (p) =>
          p.route(`**${API_PREFIX}/deck/lands**`, (route) =>
            route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ added, ...c.over }) })),
      });
      await page.getByTitle("Deck Doctor").click();
      await page.getByRole("button", { name: "Lands", exact: true }).click();
      await page.getByTestId("doctor-fill-lands").click();
      const panel = page.getByTestId("doctor-panel");
      await expect(panel).toContainText(`Added ${c.added} lands`);
      if (c.line) await expect(panel.getByTestId("doctor-over")).toHaveText(c.line);
      else await expect(panel.getByTestId("doctor-over")).toHaveCount(0);
      // "Already at target" is only true when it is.
      await expect(panel.getByText("Lands already at target")).toHaveCount(c.line ? 0 : 1);
    });

  for (const c of [
    { over: { lands_over: 3, nonlands_over: 0, final_size: 100 }, line: "Your deck already had 3 more lands than the template's. So 3 fewer other cards were added." },
    { over: { lands_over: 0, nonlands_over: 1, final_size: 100 }, line: "Your deck already had 1 more other card than fit beside its lands. So 1 fewer land was added." },
    { over: { lands_over: 8, nonlands_over: 8, final_size: 116 }, line: "Your deck already had 8 more lands than the template's and 8 more other cards than fit beside its lands. It has 116 cards: cut 16." },
    { over: { final_size: 100 }, line: null }, // an older back end says nothing about it
  ])
    test(`Complete says what the deck already had too many of: ${c.line ?? "nothing to say"}`, async ({ page, isMobile }) => {
      test.skip(Boolean(isMobile), "the classic Doctor panel");
      await gotoDeck(page, {
        before: (p) =>
          p.route(`**${API_PREFIX}/deck/complete**`, (route) =>
            route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ added: [], ...c.over }) })),
      });
      await page.getByTitle("Deck Doctor").click();
      await page.getByTestId("doctor-complete").click();
      await expect(page.getByTestId("doctor-panel")).toContainText("Added 0 cards");
      if (c.line) await expect(page.getByTestId("doctor-over")).toHaveText(c.line);
      else await expect(page.getByTestId("doctor-over")).toHaveCount(0);
    });
});

// ---------------------------------------------------------------- Seen in a real browser, 2026-12-22
test.describe("The default view fits its window", () => {
  test("VW1 phone: every side panel starts inside the screen", async ({ page, isMobile }) => {
    test.skip(!isMobile, "phone composition");
    const width = page.viewportSize()!.width;
    await gotoDeck(page);
    // The panels cover the buttons that open them, so each opens on a fresh page state.
    for (const [open, panel] of [
      ["open-suggestions", "suggestions-panel"], ["open-combos", "deck-combos-panel"],
      ["open-doctor", "doctor-panel"], ["open-sweep", "sweep-panel"],
    ]) {
      await page.locator(`[data-testid="${open}"]`).click();
      const box = (await page.locator(`[data-testid="${panel}"]`).boundingBox())!;
      expect(box.x, `${panel} left edge`).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width, `${panel} right edge`).toBeLessThanOrEqual(width);
      await page.locator(`[data-testid="${panel}"]`).getByRole("button", { name: "✕" }).first().click();
      await expect(page.locator(`[data-testid="${panel}"]`)).toHaveCount(0);
    }
  });

  test("VW2 phone: \"Add partner\" opens the list it asks you to pick from", async ({ page, isMobile }) => {
    test.skip(!isMobile, "phone composition");
    await gotoDeck(page, { state: deckLedBy([FX.partnerPair[0]]) });
    await expect(page.locator('[data-testid="find-panel"]')).toBeHidden();
    await page.locator('[data-testid="add-partner"]').click();
    await expect(page.locator('[data-testid="find-panel"]')).toBeVisible();
    await expect(page.locator('[data-testid="find-panel"]')).toContainText("Pick a valid partner for");
  });

  test("VW3 the partner list says nothing is legal only once it knows", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    let answer: () => void = () => {};
    const held = new Promise<void>((r) => (answer = r));
    await gotoDeck(page, {
      state: deckLedBy([FX.partnerPair[0]]),
      before: (p) =>
        p.route(`**${API_PREFIX}/cards/commanders?*partner_for=**`, async (route) => {
          await held;
          await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Fixture: the list could not be read." }) });
        }),
    });
    await page.locator('[data-testid="add-partner"]').click();
    const find = page.locator('[data-testid="find-panel"]');
    await expect(find).toContainText("Loading commanders");
    await expect(find).not.toContainText("No legal partners");
    answer();
    await expect(find).toContainText("The commander list failed: Fixture: the list could not be read.", { timeout: 15000 });
    await expect(find).not.toContainText(/No legal partners|No commanders found/);
  });

  test("VW4 sidebar: the diagnosis stays on its card and the mana curve has bars", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    for (const width of [1024, 1280, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await gotoDeck(page);
      const card = page.locator('[data-testid="diagnosis"]');
      const edge = await card.evaluate((el) => {
        const right = el.getBoundingClientRect().right;
        return Math.max(...[...el.querySelectorAll("*")].map((e) => e.getBoundingClientRect().right)) - right;
      });
      expect(edge, `past the card's edge at ${width}`).toBeLessThanOrEqual(0);
      const bars = await page.locator('[data-testid="mana-curve"] [title^="CMC"]').evaluateAll((els) =>
        els.map((e) => ({ n: Number(e.getAttribute("title")!.split(": ")[1]), h: e.getBoundingClientRect().height })));
      const top = Math.max(...bars.map((b) => b.n));
      expect(top).toBeGreaterThan(0);
      const tallest = Math.max(...bars.map((b) => b.h));
      expect(tallest, `tallest bar at ${width}`).toBeGreaterThan(50);
      for (const b of bars) expect(Math.abs(b.h - (b.n / top) * tallest)).toBeLessThan(1.5);
    }
  });

  test("VW5 workbench: nothing shows through the bracket details", async ({ page, isMobile }) => {
    test.skip(Boolean(isMobile), "desktop composition");
    await gotoDeck(page, { workbench: true });
    await page.locator('[data-testid="bracket-details-toggle"]').click();
    const color = await page.locator('[data-testid="bracket-details"]').evaluate((el) => getComputedStyle(el).backgroundColor);
    expect(color).toMatch(/^rgb\(/); // rgba( would be see-through
  });
});

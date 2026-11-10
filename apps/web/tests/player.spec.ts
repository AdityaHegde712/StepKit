import { expect, test, type Page } from "@playwright/test";

import { API_ORIGIN, TEST_SLUG } from "../playwright.config";

/**
 * Every test here is written against the question "what fails if the mechanism is
 * reverted?" -- this project's one recurring defect is a suite that asserts the right
 * thing happened rather than that the thing we built made it happen. The reverts each
 * test is meant to catch are named in its docstring, and each was planted and watched go
 * red before it was called done.
 */

const PATH = `/g/${TEST_SLUG}`;

/** CDP touch, because Playwright's own touchscreen can only put down one finger. */
async function touchSession(page: Page) {
  const cdp = await page.context().newCDPSession(page);
  const send = (type: string, points: { x: number; y: number; id?: number }[]) =>
    cdp.send("Input.dispatchTouchEvent", {
      type,
      touchPoints: points.map((point, index) => ({ x: point.x, y: point.y, id: point.id ?? index })),
    } as never);
  return {
    start: (points: { x: number; y: number; id?: number }[]) => send("touchStart", points),
    move: (points: { x: number; y: number; id?: number }[]) => send("touchMove", points),
    end: () => send("touchEnd", []),
  };
}

async function stageBox(page: Page) {
  const box = await page.getByTestId("stage").boundingBox();
  if (box === null) {
    throw new Error("the stage has no box");
  }
  return box;
}

const activePanel = (page: Page) => page.locator('[data-testid="panel"][data-active="true"]');

test.describe("the mobile player at 390x844", () => {
  test("serves step 1 and its image in the FIRST response, with no client fetch", async ({
    request,
  }) => {
    // Reverts this catches: making `app/g/[slug]/page.tsx` a client component that
    // fetches in `useEffect`; rendering only a placeholder until hydration; dropping the
    // `absoluteImageUrl` rewrite so the src stays `/blobs/...`.
    // The assertion is on raw HTML from the server, so no JavaScript has run at all.
    const response = await request.get(PATH);
    expect(response.status()).toBe(200);
    const html = await response.text();

    expect(html).toContain('data-ordinal="1"');
    const activeOrdinals = [...html.matchAll(/data-ordinal="(\d+)" data-active="true"/g)].map(
      (match) => match[1],
    );
    expect(activeOrdinals).toEqual(["1"]);

    // The src must be absolute, on the API origin. A root-relative `/blobs/...` would
    // resolve against this app's own origin, where nothing serves it.
    expect(html).toContain(`src="${API_ORIGIN}/blobs/`);
    expect(html).not.toContain('src="/blobs/');

    // Progress is in the server HTML too, not computed after hydration.
    expect(html).toMatch(/data-testid="progress"[^>]*>1 \/ \d+</);
  });

  test("the step image really loads: naturalWidth is not zero", async ({ page }) => {
    // Reverts this catches: pointing images at this app's origin, breaking `/blobs/`,
    // or serving a key the blob store does not hold. A test that only asserted an <img>
    // tag exists stays green through every one of those.
    await page.goto(PATH);
    const image = activePanel(page).locator("img").first();
    await expect(image).toBeVisible();
    await expect
      .poll(async () => image.evaluate((node: HTMLImageElement) => node.naturalWidth), {
        timeout: 10_000,
      })
      .toBeGreaterThan(0);
    expect(
      await image.evaluate(
        (node: HTMLImageElement, origin: string) => node.currentSrc.startsWith(origin),
        API_ORIGIN,
      ),
    ).toBe(true);
  });

  test("there is no horizontal scroll, and nothing is hiding it", async ({ page }) => {
    await page.goto(PATH);
    const measured = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
      bodyOverflowX: getComputedStyle(document.body).overflowX,
      htmlOverflowX: getComputedStyle(document.documentElement).overflowX,
    }));
    // The guard on the guard: `overflow-x: hidden` would make the width comparison green
    // for any layout, including a broken one.
    expect(measured.bodyOverflowX).not.toBe("hidden");
    expect(measured.htmlOverflowX).not.toBe("hidden");
    expect(measured.scrollWidth).toBeLessThanOrEqual(measured.clientWidth);
    expect(measured.clientWidth).toBe(390);
  });

  test("arrow keys move between steps and the progress counter follows", async ({ page }) => {
    // Reverts this catches: removing the keydown listener, or listening but not calling
    // `goTo`. Asserting the handler ran would stay green for the second; asserting the
    // RENDERED step changed does not.
    await page.goto(PATH);
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "1");
    const total = Number(await page.getByTestId("player").getAttribute("data-total"));
    expect(total).toBeGreaterThan(2);

    await page.keyboard.press("ArrowRight");
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "2");
    await expect(page.getByTestId("progress")).toHaveText(`2 / ${total}`);

    await page.keyboard.press("ArrowRight");
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "3");

    await page.keyboard.press("ArrowLeft");
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "2");
    await expect(page.getByTestId("progress")).toHaveText(`2 / ${total}`);
  });

  test("a real touch swipe advances the step, and the rendered step changes", async ({ page }) => {
    // Reverts this catches: removing the touch listeners; registering them on the wrong
    // element; dropping `touch-action: none` so the browser eats the gesture; or
    // handling the swipe without moving the step. The assertion is on which panel is
    // ACTIVE, not on whether a handler fired.
    await page.goto(PATH);
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "1");
    const box = await stageBox(page);
    const y = box.y + box.height / 2;
    const touch = await touchSession(page);

    await touch.start([{ x: box.x + box.width - 40, y }]);
    await touch.move([{ x: box.x + box.width - 110, y }]);
    await touch.move([{ x: box.x + 60, y }]);
    await touch.end();

    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "2");
    await expect(page).toHaveURL(new RegExp(`\\?step=2$`));

    // And back the other way, so the test cannot pass by advancing on any touch at all.
    await touch.start([{ x: box.x + 60, y }]);
    await touch.move([{ x: box.x + 150, y }]);
    await touch.move([{ x: box.x + box.width - 40, y }]);
    await touch.end();
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "1");
  });

  test("a pinch zooms the image, measured on the image's own box", async ({ page }) => {
    // AC3, first half. Reverts this catches: removing the pinch branch, removing the
    // transform, or clamping the scale to 1. `data-scale` alone could be set by an
    // attribute write that paints nothing, so the IMAGE's rendered width is checked too.
    await page.goto(PATH);
    const stage = page.getByTestId("stage");
    const image = activePanel(page).locator("img").first();
    await expect(image).toBeVisible();
    await expect(stage).toHaveAttribute("data-scale", "1.00");
    const before = await image.boundingBox();
    expect(before).not.toBeNull();

    const box = await stageBox(page);
    const centreY = box.y + box.height / 2;
    const centreX = box.x + box.width / 2;
    const touch = await touchSession(page);
    await touch.start([
      { x: centreX - 40, y: centreY, id: 1 },
      { x: centreX + 40, y: centreY, id: 2 },
    ]);
    await touch.move([
      { x: centreX - 90, y: centreY, id: 1 },
      { x: centreX + 90, y: centreY, id: 2 },
    ]);
    await touch.move([
      { x: centreX - 160, y: centreY, id: 1 },
      { x: centreX + 160, y: centreY, id: 2 },
    ]);
    await touch.end();

    const scale = Number(await stage.getAttribute("data-scale"));
    expect(scale).toBeGreaterThan(1.5);
    const after = await image.boundingBox();
    expect(after!.width).toBeGreaterThan(before!.width * 1.4);
  });

  test("a double tap zooms in, and a second double tap zooms back out", async ({ page }) => {
    // AC3, second half. Reverts this catches: removing the double-tap branch, widening
    // the tap window so two taps read as one, or making the toggle one-way.
    await page.goto(PATH);
    const stage = page.getByTestId("stage");
    const image = activePanel(page).locator("img").first();
    await expect(image).toBeVisible();
    const before = await image.boundingBox();
    const box = await stageBox(page);
    const point = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    const touch = await touchSession(page);

    const doubleTap = async () => {
      await touch.start([point]);
      await touch.end();
      await touch.start([point]);
      await touch.end();
    };

    await doubleTap();
    await expect(stage).toHaveAttribute("data-scale", "2.50");
    const zoomed = await image.boundingBox();
    expect(zoomed!.width).toBeGreaterThan(before!.width * 2);

    await doubleTap();
    await expect(stage).toHaveAttribute("data-scale", "1.00");
    // The zoom-out is a 140ms transition, so the box is read after it settles.
    await expect
      .poll(async () => (await image.boundingBox())!.width, { timeout: 3_000 })
      .toBeLessThan(before!.width * 1.05);
  });

  test("?step=5 is rendered BY THE SERVER as step 5, not step 1", async ({ request, page }) => {
    // AC6, first half. Reverts this catches: ignoring `searchParams`; reading it only in
    // a client effect (the first paint would then be step 1); or clamping it to 1.
    // Asserting "the deep link renders" would be green for any step, so the assertion
    // names 5 and denies 1.
    const html = await (await request.get(`${PATH}?step=5`)).text();
    const activeOrdinals = [...html.matchAll(/data-ordinal="(\d+)" data-active="true"/g)].map(
      (match) => match[1],
    );
    expect(activeOrdinals).toEqual(["5"]);
    expect(html).toMatch(/data-testid="progress"[^>]*>5 \/ \d+</);

    await page.goto(`${PATH}?step=5`);
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "5");
  });

  test("browser back returns to the previous step, not to the previous page", async ({ page }) => {
    // AC6, second half. Reverts this catches: replacing `pushState` with
    // `replaceState` (back would leave the page), or removing the `popstate` listener
    // (the URL would go back to ?step=4 while the screen stayed on 5).
    await page.goto(`${PATH}?step=4`);
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "4");

    await page.keyboard.press("ArrowRight");
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "5");
    await expect(page).toHaveURL(new RegExp("\\?step=5$"));

    await page.goBack();
    await expect(page).toHaveURL(new RegExp("\\?step=4$"));
    await expect(activePanel(page)).toHaveAttribute("data-ordinal", "4");
    await expect(page.getByTestId("progress")).toHaveText(/^4 \/ \d+$/);
  });

  test("dark mode paints an explicit background, and light mode a different one", async ({
    page,
  }) => {
    // AC5. Reverts this catches: deleting the `prefers-color-scheme` block, or dropping
    // `body { background: ... }` so the page falls back to the UA default. Asserting
    // "a background exists" would be green for `rgba(0, 0, 0, 0)`, so exact values are
    // asserted and the two modes are required to differ.
    const background = () =>
      page.evaluate(() => getComputedStyle(document.body).backgroundColor);

    await page.emulateMedia({ colorScheme: "dark" });
    await page.goto(PATH);
    const dark = await background();
    expect(dark).toBe("rgb(18, 18, 18)");

    await page.emulateMedia({ colorScheme: "light" });
    const light = await background();
    expect(light).toBe("rgb(246, 246, 247)");
    expect(light).not.toBe(dark);
  });

  test("an unknown slug is the same refusal the API publishes", async ({ request }) => {
    const response = await request.get("/g/zzzzzzzzzzzzzzzz");
    expect(response.status()).toBe(404);
    expect(await response.text()).toContain("No guide is published at this address.");
  });
});

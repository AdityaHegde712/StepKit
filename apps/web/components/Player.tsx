"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { NO_INSTRUCTION_PLACEHOLDER, type GuideStep } from "@/lib/guide";

/** Horizontal travel, in CSS pixels, that separates a swipe from a tap or a scroll. */
const SWIPE_THRESHOLD_PX = 48;
/** A swipe is horizontal only if it beats its own vertical travel by this much. */
const SWIPE_AXIS_RATIO = 1.3;
/** Two taps closer together than this, and nearer than `TAP_SLOP_PX`, are a double tap. */
const DOUBLE_TAP_WINDOW_MS = 320;
const TAP_SLOP_PX = 24;
const TAP_MAX_DURATION_MS = 260;
/** What a double tap zooms to, and the ceiling a pinch may reach. */
const DOUBLE_TAP_SCALE = 2.5;
const MAX_SCALE = 4;
const MIN_SCALE = 1;

const clamp = (value: number, low: number, high: number): number =>
  Math.min(Math.max(value, low), high);

const touchDistance = (touches: TouchList): number => {
  const [a, b] = [touches[0], touches[1]];
  return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
};

interface PlayerProps {
  readonly slug: string;
  readonly sourceFilename: string;
  readonly steps: readonly GuideStep[];
  readonly initialStep: number;
}

/**
 * One step per screen: swipe or arrow keys to move, pinch or double-tap to zoom.
 *
 * This is a client component, but it is rendered on the server too -- that is what makes
 * AC1 true. The HTML that reaches the phone already contains the active step's markup
 * and its `<img src>`, so there is no spinner, no effect-driven fetch and no second
 * round trip before the first useful paint. Hydration only attaches the handlers.
 *
 * **Zoom is implemented here rather than left to the browser.** The viewport is pinned
 * at `user-scalable=no` (see `app/layout.tsx`) because a page that zooms produces
 * horizontal scroll at 390px, which AC4 forbids. Implementing it also makes it
 * observable: `data-scale` on the stage, and a real change in the image's bounding box,
 * are things a test can fail on. "The browser does it" is not.
 */
export default function Player({ slug, sourceFilename, steps, initialStep }: PlayerProps) {
  const total = steps.length;
  const [step, setStep] = useState(initialStep);
  const [scale, setScale] = useState(MIN_SCALE);
  const [offset, setOffset] = useState({ x: 0, y: 0 });

  const stageRef = useRef<HTMLDivElement | null>(null);
  const pinch = useRef<{ distance: number; scale: number } | null>(null);
  const drag = useRef<{
    x: number;
    y: number;
    lastX: number;
    lastY: number;
    at: number;
    offset: { x: number; y: number };
  } | null>(null);
  const lastTap = useRef<{ x: number; y: number; at: number } | null>(null);
  /**
   * When a touch was last handled here.
   *
   * A browser replays a tap as a compatibility mouse sequence, so a double TAP also
   * arrives as a double CLICK a moment later. Without this the two handlers each toggled
   * the zoom and the net effect was none -- the feature looked broken and the probe
   * caught it, which is the whole argument for implementing zoom rather than delegating
   * it (D-034.2).
   */
  const lastTouchAt = useRef(0);

  const resetZoom = useCallback(() => {
    setScale(MIN_SCALE);
    setOffset({ x: 0, y: 0 });
  }, []);

  /**
   * Move to `next` and write it into the address bar with `pushState`.
   *
   * `pushState` rather than a router navigation: the step is client state, the server
   * already sent every step's markup, and a route push would fetch the page again to
   * show markup the browser is holding. The history entry is what AC6's back button
   * walks, and the URL it writes is the same `?step=N` a deep link arrives on, so the
   * address stays copyable at every step and not only the one you landed on.
   */
  const goTo = useCallback(
    (next: number, { push = true }: { push?: boolean } = {}) => {
      const target = clamp(next, 1, Math.max(total, 1));
      if (target === step) {
        return;
      }
      if (push && typeof window !== "undefined") {
        const url =
          target === 1 ? window.location.pathname : `${window.location.pathname}?step=${target}`;
        window.history.pushState({ step: target }, "", url);
      }
      setStep(target);
      resetZoom();
    },
    [resetZoom, step, total],
  );

  // AC6's other half. The browser's back button restores a URL, not component state, so
  // the step has to be read back out of that URL. Without this listener `?step=4` would
  // reappear in the address bar while the screen stayed on step 5.
  useEffect(() => {
    const onPopState = () => {
      const raw = new URLSearchParams(window.location.search).get("step");
      const parsed = raw === null ? 1 : Number.parseInt(raw, 10);
      const target = Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
      setStep(clamp(target, 1, Math.max(total, 1)));
      resetZoom();
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [resetZoom, total]);

  // AC2, desktop half.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      if (event.key === "ArrowRight" || event.key === "ArrowDown" || event.key === "PageDown") {
        event.preventDefault();
        goTo(step + 1);
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp" || event.key === "PageUp") {
        event.preventDefault();
        goTo(step - 1);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [goTo, step]);

  /**
   * Touch, on native listeners rather than React's synthetic ones.
   *
   * React registers `touchmove` at the root as a PASSIVE listener, so a handler that
   * needs to claim the gesture cannot. `touch-action: none` on the stage does the
   * claiming here, and these listeners are registered non-passive so the behaviour does
   * not depend on which of the two wins.
   */
  useEffect(() => {
    const stage = stageRef.current;
    if (stage === null) {
      return;
    }

    const onTouchStart = (event: TouchEvent) => {
      if (event.touches.length === 2) {
        pinch.current = { distance: touchDistance(event.touches), scale };
        drag.current = null;
        return;
      }
      if (event.touches.length === 1) {
        const touch = event.touches[0];
        drag.current = {
          x: touch.clientX,
          y: touch.clientY,
          lastX: touch.clientX,
          lastY: touch.clientY,
          at: Date.now(),
          offset,
        };
      }
    };

    const onTouchMove = (event: TouchEvent) => {
      if (event.touches.length === 2 && pinch.current !== null) {
        const ratio = touchDistance(event.touches) / pinch.current.distance;
        setScale(clamp(pinch.current.scale * ratio, MIN_SCALE, MAX_SCALE));
        return;
      }
      if (event.touches.length === 1 && drag.current !== null) {
        drag.current.lastX = event.touches[0].clientX;
        drag.current.lastY = event.touches[0].clientY;
      }
      if (event.touches.length === 1 && drag.current !== null && scale > MIN_SCALE) {
        // Zoomed in, so a one-finger drag pans rather than navigates. Panning while
        // zoomed and swiping while not are the same gesture; the scale decides which.
        const touch = event.touches[0];
        const rect = stage.getBoundingClientRect();
        const limitX = (rect.width * (scale - 1)) / (2 * scale);
        const limitY = (rect.height * (scale - 1)) / (2 * scale);
        setOffset({
          x: clamp(drag.current.offset.x + (touch.clientX - drag.current.x) / scale, -limitX, limitX),
          y: clamp(drag.current.offset.y + (touch.clientY - drag.current.y) / scale, -limitY, limitY),
        });
      }
    };

    const onTouchEnd = (event: TouchEvent) => {
      if (event.touches.length >= 1) {
        // A finger lifted off a pinch. Do not read the remainder as a swipe.
        pinch.current = null;
        drag.current = null;
        return;
      }
      lastTouchAt.current = Date.now();
      const started = drag.current;
      const wasPinching = pinch.current !== null;
      pinch.current = null;
      drag.current = null;
      if (started === null || wasPinching) {
        return;
      }
      // `changedTouches` is the released finger -- but a synthesised release can arrive
      // with an empty list, so the last position seen during the move is the fallback.
      // Without it the gesture would silently do nothing on exactly the dispatch path
      // the tests use, and the test would be measuring the dispatcher, not the player.
      const released = event.changedTouches[0];
      const endX = released?.clientX ?? started.lastX;
      const endY = released?.clientY ?? started.lastY;
      const dx = endX - started.x;
      const dy = endY - started.y;
      const elapsed = Date.now() - started.at;

      const isTap =
        elapsed < TAP_MAX_DURATION_MS && Math.abs(dx) < TAP_SLOP_PX && Math.abs(dy) < TAP_SLOP_PX;
      if (isTap) {
        const previous = lastTap.current;
        const isDoubleTap =
          previous !== null &&
          Date.now() - previous.at < DOUBLE_TAP_WINDOW_MS &&
          Math.abs(endX - previous.x) < TAP_SLOP_PX * 2 &&
          Math.abs(endY - previous.y) < TAP_SLOP_PX * 2;
        if (isDoubleTap) {
          lastTap.current = null;
          setOffset({ x: 0, y: 0 });
          setScale((current) => (current > MIN_SCALE ? MIN_SCALE : DOUBLE_TAP_SCALE));
        } else {
          lastTap.current = { x: endX, y: endY, at: Date.now() };
        }
        return;
      }

      if (scale > MIN_SCALE) {
        return;
      }
      if (Math.abs(dx) >= SWIPE_THRESHOLD_PX && Math.abs(dx) > Math.abs(dy) * SWIPE_AXIS_RATIO) {
        goTo(dx < 0 ? step + 1 : step - 1);
      }
    };

    stage.addEventListener("touchstart", onTouchStart, { passive: false });
    stage.addEventListener("touchmove", onTouchMove, { passive: false });
    stage.addEventListener("touchend", onTouchEnd, { passive: false });
    stage.addEventListener("touchcancel", onTouchEnd, { passive: false });
    return () => {
      stage.removeEventListener("touchstart", onTouchStart);
      stage.removeEventListener("touchmove", onTouchMove);
      stage.removeEventListener("touchend", onTouchEnd);
      stage.removeEventListener("touchcancel", onTouchEnd);
    };
  }, [goTo, offset, scale, step]);

  const active = steps.find((candidate) => candidate.ordinal === step) ?? steps[0];

  return (
    <main className="flex h-[100dvh] w-full flex-col" data-testid="player" data-step={step} data-total={total}>
      <header className="flex items-baseline justify-between gap-3 border-b px-4 py-3" style={{ borderColor: "var(--line)" }}>
        <h1 className="min-w-0 truncate text-sm font-medium" title={sourceFilename}>
          {sourceFilename}
        </h1>
        <p className="shrink-0 text-sm tabular-nums" style={{ color: "var(--muted)" }} data-testid="progress">
          {/* One interpolation, not three: React splits adjacent expressions with
              `<!-- -->` comment nodes in the server HTML, and the counter has to be
              greppable in that HTML to prove the server -- not hydration -- produced it. */}
          {`${Math.min(step, Math.max(total, 1))} / ${total}`}
        </p>
      </header>

      <div
        ref={stageRef}
        className="stage relative flex flex-1 items-center justify-center"
        data-testid="stage"
        data-scale={scale.toFixed(2)}
        onDoubleClick={() => {
          // Mouse only. A tap's synthesised double-click must not undo what the touch
          // handler just did.
          if (Date.now() - lastTouchAt.current < 700) {
            return;
          }
          setOffset({ x: 0, y: 0 });
          setScale((current) => (current > MIN_SCALE ? MIN_SCALE : DOUBLE_TAP_SCALE));
        }}
      >
        {steps.map((candidate) => {
          const isActive = candidate.ordinal === step;
          return (
            <div
              key={candidate.ordinal}
              data-testid="panel"
              data-ordinal={candidate.ordinal}
              data-active={isActive ? "true" : "false"}
              className="absolute inset-0 flex items-center justify-center"
              style={{
                display: isActive ? "flex" : "none",
                transform: `translate3d(${offset.x}px, ${offset.y}px, 0) scale(${scale})`,
                transformOrigin: "center center",
                transition: scale === MIN_SCALE ? "transform 140ms ease-out" : "none",
              }}
            >
              {candidate.image_urls.length === 0 ? (
                <p className="px-6 text-center text-sm" style={{ color: "var(--muted)" }}>
                  No diagram for this step.
                </p>
              ) : (
                <div className="flex h-full w-full flex-col items-center justify-center gap-2 p-2">
                  {candidate.image_urls.map((url) => (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      key={url}
                      src={url}
                      alt={`Step ${candidate.ordinal}`}
                      className="max-h-full max-w-full object-contain"
                      draggable={false}
                      loading={isActive ? "eager" : "lazy"}
                      // The scan's hero image. `high` on the one the server already
                      // decided to show; the rest are not worth the bandwidth yet.
                      fetchPriority={isActive ? "high" : "low"}
                      decoding="async"
                    />
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>

      <footer className="border-t px-4 py-3" style={{ borderColor: "var(--line)" }}>
        <p
          className="mb-3 text-[15px] leading-snug"
          data-testid="instruction"
          style={active?.instruction ? undefined : { color: "var(--muted)", fontStyle: "italic" }}
        >
          {active?.instruction ?? NO_INSTRUCTION_PLACEHOLDER}
        </p>
        <div className="flex items-center gap-3">
          <button
            type="button"
            data-testid="previous"
            className="flex-1 rounded-lg border px-4 py-3 text-sm font-medium disabled:opacity-40"
            style={{ borderColor: "var(--line)", background: "var(--surface)" }}
            disabled={step <= 1}
            onClick={() => goTo(step - 1)}
          >
            Back
          </button>
          <button
            type="button"
            data-testid="next"
            className="flex-1 rounded-lg px-4 py-3 text-sm font-semibold text-white disabled:opacity-40"
            style={{ background: "var(--accent)" }}
            disabled={step >= total}
            onClick={() => goTo(step + 1)}
          >
            Next
          </button>
        </div>
        <p className="mt-2 text-center text-xs" style={{ color: "var(--muted)" }}>
          Swipe to move · pinch or double-tap to zoom · <span className="font-mono">{slug}</span>
        </p>
      </footer>
    </main>
  );
}

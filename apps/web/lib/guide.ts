/**
 * The one place this app talks to the API, and the one place a `/blobs/<key>` URL
 * becomes an address a phone's browser can resolve.
 *
 * **Two base URLs, and they are not interchangeable.** The server component fetches the
 * document from inside the `web` container, where the API answers on its compose service
 * name (`http://api:8000`) and `localhost` is this container. The `<img>` tags in the
 * HTML it returns are fetched by a BROWSER on a phone, which can resolve neither -- it
 * needs the LAN origin the QR code already encodes. Collapsing the two into one variable
 * is the failure that looks fine on a laptop and shows eight broken images on glass.
 *
 * Both are read per call rather than at module scope: Next inlines some module-level
 * `process.env` reads at build time, and these are container-start values.
 */

export interface GuideStep {
  readonly ordinal: number;
  readonly instruction: string | null;
  readonly image_urls: readonly string[];
}

export interface GuideDocument {
  readonly guide_id: string;
  readonly public_slug: string;
  readonly source_filename: string;
  readonly created_at: string;
  readonly steps: readonly GuideStep[];
  readonly parts: readonly unknown[];
}

/** What a step with no instruction text renders as. Phase 0 enriches nothing. */
export const NO_INSTRUCTION_PLACEHOLDER = "No instruction text yet.";

const trimSlashes = (value: string): string => value.replace(/\/+$/, "");

/** Where this process fetches the document from. Service name inside compose. */
export function internalApiBase(): string {
  return trimSlashes(process.env.API_BASE_URL || "http://localhost:8000");
}

/** The API origin a BROWSER loads images from. Falls back to the internal base. */
export function publicApiBase(): string {
  return trimSlashes(process.env.API_PUBLIC_BASE_URL || internalApiBase());
}

/**
 * `/blobs/<key>` -> `http://10.0.0.109:8000/blobs/<key>`.
 *
 * A root-relative URL left alone resolves against the PLAYER's origin (port 3000), where
 * nothing serves `/blobs/`, so every image 404s. An already-absolute URL is passed
 * through untouched so a future R2 presigned URL (D-011) needs no change here.
 */
export function absoluteImageUrl(url: string, base: string): string {
  if (/^https?:\/\//i.test(url)) {
    return url;
  }
  return `${base}/${url.replace(/^\/+/, "")}`;
}

/**
 * `?step=` as an integer, forgivingly (D-032.3).
 *
 * The address is printed on furniture and typed by hand, so an unreadable value renders
 * step one rather than an error page. Clamping happens separately, against the real step
 * count, so leniency stays a presentation choice and never a bounds question.
 */
export function parseStep(raw: string | string[] | undefined): number {
  const first = Array.isArray(raw) ? raw[0] : raw;
  if (first === undefined) {
    return 1;
  }
  const match = /^\s*(\d+)\s*$/.exec(first);
  if (match === null) {
    return 1;
  }
  const parsed = Number.parseInt(match[1], 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 1;
}

/** Hold a step number inside `[1, total]`. A guide with no steps still has a step 1. */
export function clampStep(step: number, total: number): number {
  if (total < 1) {
    return 1;
  }
  return Math.min(Math.max(step, 1), total);
}

/**
 * The document behind a slug, with every image URL already absolute, or `null`.
 *
 * `null` for every refusal, exactly as the API answers it: the API publishes one 404 for
 * a missing slug, a guide mid-pipeline and a draft that no longer assembles, because a
 * distinct answer is an existence oracle on an 82.7-bit slug with no authentication
 * behind it (D-001, D-025.5). This app must not reintroduce the distinction it protects.
 */
export async function fetchGuide(slug: string): Promise<GuideDocument | null> {
  const response = await fetch(`${internalApiBase()}/player/${encodeURIComponent(slug)}`, {
    // A reviewer edits a draft and re-reads it; a cached document would show them the
    // guide they already fixed. The API's own ETag is what keeps the repeat cheap.
    cache: "no-store",
    headers: { accept: "application/json" },
  });
  if (!response.ok) {
    return null;
  }
  const raw = (await response.json()) as GuideDocument;
  const base = publicApiBase();
  return {
    ...raw,
    steps: raw.steps.map((step) => ({
      ...step,
      image_urls: step.image_urls.map((url) => absoluteImageUrl(url, base)),
    })),
  };
}

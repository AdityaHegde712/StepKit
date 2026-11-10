import { notFound } from "next/navigation";

import Player from "@/components/Player";
import { clampStep, fetchGuide, parseStep } from "@/lib/guide";

/**
 * `/g/{slug}` -- what a scanned QR code opens.
 *
 * A server component, per D-009: the document is fetched here, on the server, and the
 * HTML that reaches the phone already contains step 1 and its image URL. No client-side
 * fetch, no spinner, no second round trip on mobile data -- the QR-scan moment is the
 * hero of the demo and it gets one paint, not three.
 */

// The guide behind a slug changes whenever a reviewer re-runs a stage, and the address
// is printed on furniture. Rendering it per request keeps a scan current; the API's own
// ETag is what keeps the repeat cheap.
export const dynamic = "force-dynamic";

interface PageProps {
  // Next 15: both are promises. Awaiting them is not optional.
  readonly params: Promise<{ slug: string }>;
  readonly searchParams: Promise<Record<string, string | string[] | undefined>>;
}

export default async function GuidePage({ params, searchParams }: PageProps) {
  const { slug } = await params;
  const query = await searchParams;
  const document = await fetchGuide(slug);
  if (document === null) {
    notFound();
  }
  // Clamped against the real step count on the SERVER, so a deep link to step 900 paints
  // the last step rather than an empty screen that a hydration pass later fills in.
  const initialStep = clampStep(parseStep(query.step), document.steps.length);
  return (
    <Player
      slug={document.public_slug}
      sourceFilename={document.source_filename}
      steps={document.steps}
      initialStep={initialStep}
    />
  );
}

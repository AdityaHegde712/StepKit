/**
 * One refusal, for every reason.
 *
 * The API publishes a single 404 for a missing slug, a guide still in the pipeline and a
 * draft whose rows no longer assemble, because a distinct answer is an existence oracle
 * on a slug that is the only thing between a stranger and a guide (D-001, D-025.5). This
 * page must not reintroduce the distinction: it says nothing the API did not say.
 */
export default function NotFound() {
  return (
    <main className="flex h-[100dvh] flex-col items-center justify-center gap-2 px-8 text-center">
      <h1 className="text-lg font-semibold">Nothing here</h1>
      <p className="text-sm" style={{ color: "var(--muted)" }}>
        No guide is published at this address.
      </p>
    </main>
  );
}

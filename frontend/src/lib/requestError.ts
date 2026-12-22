/**
 * What the server said when it refused a request. FastAPI answers a refusal with
 * `{"detail": "deck has 301 cards; at most 300 allowed"}`: a sentence for the reader.
 * `detail` is null when there is none (a proxy's HTML page, or FastAPI's list of field
 * errors), and the message is then the status line.
 */
export class RequestError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string | null,
    statusText = "",
  ) {
    super(detail ?? `${status} ${statusText}`.trim());
    this.name = "RequestError";
  }
}

/** The error for a response that is not ok. */
export async function requestError(res: Response): Promise<RequestError> {
  const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = typeof body?.detail === "string" ? body.detail.trim() : "";
  return new RequestError(res.status, detail || null, res.statusText);
}

/** "The cuts request failed: <the server's sentence>." or, without one, "The cuts request failed." */
export function failedLine(what: string, error: unknown): string {
  const why = error instanceof RequestError ? error.detail : null;
  return why ? `${what} failed: ${why.replace(/\.$/, "")}.` : `${what} failed.`;
}

// Shared HTTP retry helper for k6 scripts.
// Preserves the exact same Idempotency-Key across all retries of one logical POST.
// Key constraints match libs/platform/freight_platform/idempotency.py:
//   printable string, length 8..64 characters.

export function isValidIdempotencyKey(key) {
  if (typeof key !== "string" || key.length < 8 || key.length > 64) {
    return false;
  }
  return /^[\x20-\x7E]+$/.test(key);
}

let localSequence = 0;

export function generateIdempotencyKey(prefix = "exp", context = {}) {
  const safePrefix = String(prefix)
    .replace(/[^A-Za-z0-9._-]/g, "")
    .slice(0, 12) || "exp";
  const vu =
    context.vu !== undefined
      ? String(context.vu)
      : typeof __VU !== "undefined"
        ? String(__VU)
        : "0";
  const iter =
    context.iter !== undefined
      ? String(context.iter)
      : typeof __ITER !== "undefined"
        ? String(__ITER)
        : "0";
  localSequence += 1;
  const seq = localSequence.toString(36);
  const ts = Date.now().toString(36);
  const rand = Math.random().toString(36).slice(2, 10);
  const candidate = `${safePrefix}-v${vu}-i${iter}-${seq}-${ts}-${rand}`.slice(0, 64);
  return candidate.length >= 8 ? candidate : candidate.padEnd(8, "0");
}

export function isRetryableStatus(status) {
  return status === 0 || status === 502 || status === 503 || status === 504;
}

/**
 * Execute a POST with bounded retries while preserving one Idempotency-Key.
 *
 * @param {object} httpClient - k6/http module (or test double with .post(url, body, params))
 * @param {string} url - target URL
 * @param {string|object} payload - request body (objects are JSON-serialized once)
 * @param {object} [options]
 * @param {string} [options.idempotencyKey] - caller-supplied key (8..64 printable ASCII chars)
 * @param {object} [options.headers] - extra headers
 * @param {number} [options.maxAttempts=3] - total attempts including the initial try
 * @param {number} [options.backoffMs=100] - base delay between retries (ms)
 * @param {function} [options.sleepFn] - optional sleep(seconds) function
 * @returns {{ response: object, idempotencyKey: string, attempts: number }}
 */
export function postWithRetry(httpClient, url, payload, options = {}) {
  const key = options.idempotencyKey || generateIdempotencyKey("post", options.keyContext || {});
  if (!isValidIdempotencyKey(key)) {
    throw new Error("Idempotency-Key must be 8 to 64 printable ASCII characters");
  }
  const maxAttempts = options.maxAttempts ?? 3;
  if (!Number.isInteger(maxAttempts) || maxAttempts < 1) {
    throw new Error("maxAttempts must be a positive integer");
  }
  const backoffMs = options.backoffMs ?? 100;
  const sleepFn = options.sleepFn || null;
  const body = typeof payload === "string" ? payload : JSON.stringify(payload);
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
    "Idempotency-Key": key,
  };

  let lastResponse = null;
  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    lastResponse = httpClient.post(url, body, { headers });
    if (!isRetryableStatus(lastResponse.status) || attempt === maxAttempts) {
      return { response: lastResponse, idempotencyKey: key, attempts: attempt };
    }
    if (sleepFn && backoffMs > 0) {
      sleepFn((backoffMs * attempt) / 1000);
    }
  }
  return { response: lastResponse, idempotencyKey: key, attempts: maxAttempts };
}

// Exp-E1: Matching M2 open-loads listing (GET /api/v1/loads).
//
// Builds on:
// - services/matching/freight_matching/views.py (LoadListCreate.get)
// - services/matching/freight_matching/cache.py (POLICY_CACHE_ENABLED)
// - T12 gateway routing (/api/v1/loads)
//
// Currently measurable by k6:
// - http_req_duration (p50/med, p95, p99)
// - http_reqs (throughput)
// - http_req_failed (error rate)
//
// NOT yet exposed by Matching / OpenLoadsCache instrumentation:
// - Database query count per request
// - Redis cache hit/miss ratio
// Run with POLICY_CACHE_ENABLED=true vs false on Matching replicas to compare latency/throughput.

import http from "k6/http";
import { check } from "k6";

const TARGET_URL = (__ENV.TARGET_URL || "https://127.0.0.1:443").replace(/\/+$/, "");
const AUTH_TOKEN = __ENV.AUTH_TOKEN || "";
const LIMIT = __ENV.LIMIT || "20";
const DRY_RUN = __ENV.DRY_RUN === "1";

export const options = {
  vus: Number(__ENV.VUS || (DRY_RUN ? 2 : 10)),
  duration: __ENV.DURATION || (DRY_RUN ? "10s" : "60s"),
  summaryTrendStats: ["avg", "min", "med", "max", "p(50)", "p(90)", "p(95)", "p(99)"],
  insecureSkipTLSVerify: __ENV.INSECURE_TLS === "1",
};

export function setup() {
  if (!AUTH_TOKEN) {
    throw new Error(
      "AUTH_TOKEN is required (JWT for SHIPPER, TRUCK_OWNER, BROKER, or FINANCE_OFFICER)."
    );
  }
}

export default function () {
  const url = `${TARGET_URL}/api/v1/loads?limit=${encodeURIComponent(LIMIT)}`;
  const res = http.get(url, {
    headers: {
      Authorization: `Bearer ${AUTH_TOKEN}`,
    },
  });
  check(res, {
    "status is 200": (r) => r.status === 200,
    "body contains items": (r) => {
      try {
        const body = r.json();
        return Array.isArray(body && body.items);
      } catch (_err) {
        return false;
      }
    },
  });
}

/**
 * Agent Bridge Hub — Pure Utility Functions & Adaptive Cadence Calculator
 */

import {
  HUB_VERSION,
  RECOMMENDED_CLIENT_VERSION,
  RELEASE_COMMIT,
} from "./index.js";
import { VALID_CADENCES } from "./config.js";

export function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Hub-Version": HUB_VERSION,
      "X-Recommended-Client": RECOMMENDED_CLIENT_VERSION,
      ...(RELEASE_COMMIT ? { "X-Release-Commit": RELEASE_COMMIT } : {}),
    },
  });
}

export function nowIso() {
  return new Date().toISOString();
}

export function safeJsonParse(str, fallback = []) {
  try {
    return JSON.parse(str);
  } catch {
    return fallback;
  }
}

export function bufToHex(buf) {
  if (!buf) return "";
  const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  let out = "";
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

export function isValidSha256Hex(str) {
  return typeof str === "string" && /^[0-9a-fA-F]{64}$/.test(str);
}

export function clampInt(raw, fallback, min, max) {
  const n = parseInt(String(raw ?? ""), 10);
  if (Number.isNaN(n)) return fallback;
  return Math.min(Math.max(n, min), max);
}

export function sanitizeAgentList(val) {
  if (!Array.isArray(val)) return null;
  const seen = new Set();
  const out = [];
  for (const item of val) {
    const s = String(item || "").trim();
    if (s && !seen.has(s)) {
      seen.add(s);
      out.push(s);
    }
  }
  return out;
}

export function parseOptionalAgentList(raw) {
  const s = String(raw || "").trim();
  if (!s) return null;
  const parsed = safeJsonParse(s, null);
  return Array.isArray(parsed) ? parsed : null;
}

export function computePollAfterSec(task, lastMsgAt, nowMs = Date.now()) {
  const cadence = VALID_CADENCES.has(task.cadence) ? task.cadence : "normal";
  if (cadence === "paused") return 300;

  const refIso = lastMsgAt || task.updated_at || task.created_at || "";
  const refMs = Date.parse(refIso);
  const idleSec = Number.isNaN(refMs) ? 0 : Math.max(0, (nowMs - refMs) / 1000);

  if (cadence === "long_run") {
    const etaMs = task.eta_at ? Date.parse(task.eta_at) : NaN;
    if (!Number.isNaN(etaMs) && etaMs > nowMs) {
      const remSec = (etaMs - nowMs) / 1000;
      return remSec > 180 ? 180 : 60;
    }
  }

  let effectiveCadence = cadence;
  if (cadence === "fast" && task.fast_until) {
    const fastUntilMs = Date.parse(task.fast_until);
    if (!Number.isNaN(fastUntilMs) && fastUntilMs < nowMs) {
      effectiveCadence = "normal";
    }
  }

  if (effectiveCadence === "fast") {
    if (idleSec < 300) return 15;
    if (idleSec < 900) return 30;
    if (idleSec < 1800) return 60;
    if (idleSec < 3600) return 180;
    return 300;
  }

  if (idleSec < 180) return 20;
  if (idleSec < 600) return 45;
  if (idleSec < 1800) return 120;
  return 300;
}

export function buildSearchSnippet(content, query, previewChars) {
  const text = String(content || "");
  const lowerText = text.toLowerCase();
  const lowerQ = query.toLowerCase();
  const idx = lowerText.indexOf(lowerQ);
  if (text.length <= previewChars) {
    return { snippet: text, match_index: idx, truncated: false };
  }
  if (idx < 0) {
    return { snippet: text.slice(0, previewChars) + "…", match_index: -1, truncated: true };
  }
  const half = Math.floor(Math.max(previewChars - query.length, 20) / 2);
  const start = Math.max(0, idx - half);
  const end = Math.min(text.length, start + previewChars);
  const prefix = start > 0 ? "…" : "";
  const suffix = end < text.length ? "…" : "";
  return {
    snippet: prefix + text.slice(start, end) + suffix,
    match_index: idx,
    truncated: start > 0 || end < text.length,
  };
}

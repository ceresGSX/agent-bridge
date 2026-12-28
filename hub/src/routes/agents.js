/**
 * Agent Bridge Hub — Agent Registration & Heartbeat Routes
 */

import { lastSeenTouchCache } from "../config.js";
import { jsonResponse, nowIso } from "../utils.js";

export async function handleAgentRoutes(request, env, pathname, method, boundAgentId) {
  if (pathname === "/api/agents/heartbeat" && method === "POST") {
    const body = await request.json();
    const id = boundAgentId || (body.id || "").trim();
    if (!id) return jsonResponse({ error: "Missing agent id" }, 400);

    const now = nowIso();
    lastSeenTouchCache.set(id, Date.now());
    await env.DB.prepare(
      "INSERT INTO agents (id, name, role, capabilities, status, last_seen) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name, role = excluded.role, capabilities = excluded.capabilities, status = excluded.status, last_seen = excluded.last_seen"
    )
      .bind(id, body.name || id, body.role || "", body.capabilities || "", body.status || "idle", now)
      .run();

    return jsonResponse({ ok: true, id, last_seen: now });
  }

  if (pathname === "/api/agents" && method === "GET") {
    const { results } = await env.DB.prepare(
      "SELECT id, name, role, status, last_seen FROM agents ORDER BY last_seen DESC"
    ).all();
    return jsonResponse({ agents: results });
  }

  return null;
}

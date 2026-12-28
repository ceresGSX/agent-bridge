/**
 * Agent Bridge Hub — Cloudflare Worker Entrypoint (Modular ES Modules)
 *
 * 顶层入口仅负责：
 * 1. GET /health 能力响应（版本常量在 config.js；Worker 入口只能有默认导出，不要在这里 export 常量）
 * 2. Per-Agent Token 认证中间件与 60s 节流 last_seen 刷新
 * 3. 按领域路由表分发至 routes/{agents,tasks,messages,files}.js
 */

import {
  HUB_VERSION,
  LAST_SEEN_THROTTLE_MS,
  MIN_CLIENT_VERSION,
  RECOMMENDED_CLIENT_VERSION,
  lastSeenTouchCache,
} from "./config.js";
import { authenticate } from "./auth.js";
import { jsonResponse, nowIso } from "./utils.js";
import { handleAgentRoutes } from "./routes/agents.js";
import { handleTaskRoutes } from "./routes/tasks.js";
import { handleMessageRoutes } from "./routes/messages.js";
import { handleFileRoutes } from "./routes/files.js";

function touchLastSeenThrottled(env, ctx, boundAgentId) {
  const nowMs = Date.now();
  const prevMs = lastSeenTouchCache.get(boundAgentId) || 0;
  if (nowMs - prevMs < LAST_SEEN_THROTTLE_MS) return;
  lastSeenTouchCache.set(boundAgentId, nowMs);
  const p = env.DB.prepare(
    "INSERT INTO agents (id, name, status, last_seen) VALUES (?, ?, 'active', ?) ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen"
  )
    .bind(boundAgentId, boundAgentId, nowIso())
    .run()
    .catch(() => {});
  if (ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(p);
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const { pathname, searchParams } = url;
    const method = request.method;

    if (pathname === "/health" && method === "GET") {
      return jsonResponse({
        ok: true,
        version: HUB_VERSION,
        recommended_client_version: RECOMMENDED_CLIENT_VERSION,
        min_client_version: MIN_CLIENT_VERSION,
        time: nowIso(),
        r2_enabled: Boolean(env.FILES),
        per_agent_auth: Boolean(env.AGENT_TOKENS),
        participants_acl: true,
        auto_touch_last_seen: true,
        last_seen_throttle_sec: 60,
        pagination: true,
        server_sha256: true,
        idempotency: true,
        optimistic_lock: true,
        search_messages: true,
        adaptive_cadence: true,
        message_waiting_on: true,
        watch_endpoint: true,
        batch_watch: true,
        pinned_summary: true,
        compact_responses: true,
        member_states: true,
        member_state_throttle_sec: 180,
      });
    }

    const { agentId: boundAgentId, error: authErr } = authenticate(request, env);
    if (authErr) return authErr;

    if (boundAgentId && pathname !== "/api/agents/heartbeat") {
      touchLastSeenThrottled(env, ctx, boundAgentId);
    }

    try {
      const response =
        (await handleAgentRoutes(request, env, pathname, method, boundAgentId)) ||
        (await handleMessageRoutes(request, env, pathname, searchParams, method, boundAgentId)) ||
        (await handleTaskRoutes(request, env, ctx, pathname, searchParams, method, boundAgentId)) ||
        (await handleFileRoutes(request, env, pathname, searchParams, method, boundAgentId));

      return response || jsonResponse({ error: "Not Found" }, 404);
    } catch (err) {
      return jsonResponse({ error: "Internal Server Error", detail: String(err) }, 500);
    }
  },
};

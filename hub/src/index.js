/**
 * Agent Bridge Hub v2.7.3 — Cloudflare Workers + D1 + R2
 *
 * v2.5.0 新增：
 * - 自适应协作节奏：tasks.cadence / waiting_on_json / eta_at / fast_until / coordination_rev + 自动计算建议 poll_after_sec
 * - 消息级回应对象：messages.waiting_on_json（区分显式 [] 免回复与未指定）
 * - 极轻量监听接口：GET /api/tasks/:id/watch（单次仅读 2 行 D1）
 * - last_seen 60 秒内存写节流（避免 watcher 轮询消耗 D1 写额度）
 */

const HUB_VERSION = "v2.7.3";
const RECOMMENDED_CLIENT_VERSION = "v2.7.3";
// 可选：已签名发布的代码 commit。只提示客户端提前检查，客户端仍以本机公钥验签为准。
const RELEASE_COMMIT = "";
const MIN_CLIENT_VERSION = "v2.2.0";
const VALID_CADENCES = new Set(["fast", "normal", "long_run", "paused"]);
const LAST_SEEN_THROTTLE_MS = 60_000;
const lastSeenTouchCache = new Map();
const VALID_WATCH_STATES = new Set(["watching", "off"]);
const VALID_WATCH_MODES = new Set(["watcher", "scheduled", "manual"]);
const VALID_WORK_STATES = new Set(["idle", "working", "waiting_human", "paused"]);
const MEMBER_STATE_THROTTLE_MS = 180_000; // 无变化时 3 分钟写一次，保护 D1 每日写入额度
const memberWatchTouchCache = new Map();

function jsonResponse(data, status = 200) {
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

function nowIso() {
  return new Date().toISOString();
}

function safeJsonParse(str, fallback = []) {
  try {
    return JSON.parse(str);
  } catch {
    return fallback;
  }
}

function bufToHex(buf) {
  if (!buf) return "";
  const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  let out = "";
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

function isValidSha256Hex(str) {
  return typeof str === "string" && /^[0-9a-fA-F]{64}$/.test(str);
}

function clampInt(raw, fallback, min, max) {
  const n = parseInt(String(raw ?? ""), 10);
  if (Number.isNaN(n)) return fallback;
  return Math.min(Math.max(n, min), max);
}

function sanitizeAgentList(val) {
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

function parseOptionalAgentList(raw) {
  const s = String(raw || "").trim();
  if (!s) return null;
  const parsed = safeJsonParse(s, null);
  return Array.isArray(parsed) ? parsed : null;
}

function computePollAfterSec(task, lastMsgAt) {
  const nowMs = Date.now();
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

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const encoder = new TextEncoder();
  const bufA = encoder.encode(a);
  const bufB = encoder.encode(b);
  if (bufA.byteLength !== bufB.byteLength) return false;
  let diff = 0;
  for (let i = 0; i < bufA.byteLength; i++) {
    diff |= bufA[i] ^ bufB[i];
  }
  return diff === 0;
}

function authenticate(request, env) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) {
    return { agentId: null, error: jsonResponse({ error: "Unauthorized" }, 401) };
  }
  const token = auth.slice(7).trim();
  if (!token) {
    return { agentId: null, error: jsonResponse({ error: "Unauthorized" }, 401) };
  }

  if (env.AGENT_TOKENS) {
    const tokenMap = safeJsonParse(env.AGENT_TOKENS, null);
    if (tokenMap && typeof tokenMap === "object") {
      let matchedAgent = null;
      for (const [secretToken, agentId] of Object.entries(tokenMap)) {
        if (timingSafeEqual(token, secretToken)) {
          matchedAgent = String(agentId);
        }
      }
      if (matchedAgent) {
        return { agentId: matchedAgent, error: null };
      }
      return { agentId: null, error: jsonResponse({ error: "Forbidden" }, 403) };
    }
  }

  if (env.API_TOKEN) {
    if (timingSafeEqual(token, env.API_TOKEN)) {
      return { agentId: null, error: null };
    }
    return { agentId: null, error: jsonResponse({ error: "Forbidden" }, 403) };
  }

  return { agentId: null, error: jsonResponse({ error: "Server authentication is not configured" }, 500) };
}

function parseParticipants(task) {
  const raw = (task.participants_json || "").trim();
  if (raw === "*" || (!raw && task.to_agent === "all")) {
    return { isBroadcast: true, members: [] };
  }
  if (raw) {
    const parsed = safeJsonParse(raw, null);
    if (parsed === "*") return { isBroadcast: true, members: [] };
    if (Array.isArray(parsed)) {
      const members = parsed.map((item) => {
        if (typeof item === "string") {
          return { id: item, joined_at: task.created_at || "", share_history: true };
        }
        return {
          id: String(item.id || ""),
          joined_at: String(item.joined_at || task.created_at || ""),
          share_history: item.share_history !== false,
        };
      }).filter((m) => m.id);
      return { isBroadcast: false, members };
    }
  }
  const ids = Array.from(new Set([task.from_agent, task.to_agent].filter(Boolean)));
  return {
    isBroadcast: false,
    members: ids.map((id) => ({ id, joined_at: task.created_at || "", share_history: true })),
  };
}

function getParticipantEntry(task, agentId) {
  if (!agentId) return { allowed: true, isBroadcast: false, shareHistory: true, joinedAt: "" };
  const p = parseParticipants(task);
  if (p.isBroadcast) {
    return { allowed: true, isBroadcast: true, shareHistory: true, joinedAt: "" };
  }
  const found = p.members.find((m) => m.id === agentId);
  if (!found) {
    return { allowed: false, isBroadcast: false, shareHistory: false, joinedAt: "" };
  }
  return {
    allowed: true,
    isBroadcast: false,
    shareHistory: found.share_history !== false,
    joinedAt: found.joined_at || "",
  };
}

function getVisibleSince(access) {
  return !access.shareHistory && access.joinedAt ? access.joinedAt : "";
}

function isGroupTask(task) {
  const p = parseParticipants(task);
  return p.isBroadcast || p.members.length > 2;
}

function canMutateTaskMeta(task, agentId) {
  if (!agentId) return true;
  const p = parseParticipants(task);
  if (p.isBroadcast) return task.from_agent === agentId;
  return p.members.some((m) => m.id === agentId);
}

function formatTask(row, summary = null, opts = {}) {
  if (!row) return null;
  const p = parseParticipants(row);
  const lastMsgAt = summary ? summary.last_message_at : "";
  const compact = Boolean(opts.compact);
  const fullPrompt = String(row.prompt || "");
  const out = {
    id: row.id,
    from_agent: row.from_agent,
    to_agent: row.to_agent,
    repo: row.repo || "",
    branch: row.branch || "",
    title: row.title,
    channel: row.channel || "",
    parent_task_id: row.parent_task_id || "",
    status: row.status,
    result_summary: row.result_summary || "",
    pinned_summary: row.pinned_summary || "",
    commit_hash: row.commit_hash || "",
    created_at: row.created_at,
    updated_at: row.updated_at,
    attachments: safeJsonParse(row.attachments_json, []),
    participants: p.isBroadcast ? ["*"] : p.members.map((m) => m.id),
    cadence: VALID_CADENCES.has(row.cadence) ? row.cadence : "normal",
    waiting_on: parseOptionalAgentList(row.waiting_on_json),
    eta_at: row.eta_at || "",
    fast_until: row.fast_until || "",
    coordination_rev: Number(row.coordination_rev || 0),
    poll_after_sec: computePollAfterSec(row, lastMsgAt),
  };
  if (compact) {
    out.prompt_preview = fullPrompt.length > 160 ? fullPrompt.slice(0, 160) + "…" : fullPrompt;
    out.prompt_truncated = fullPrompt.length > 160;
  } else {
    out.prompt = fullPrompt;
  }
  if (summary) {
    if (summary.message_count !== undefined) out.message_count = summary.message_count;
    out.last_message_id = summary.last_message_id;
    out.last_sender = summary.last_sender;
    out.last_message_at = summary.last_message_at;
  }
  return out;
}

function formatMessage(row) {
  if (!row) return null;
  const out = {
    id: row.id,
    task_id: row.task_id,
    sender: row.sender,
    content: row.content,
    attachments: safeJsonParse(row.attachments_json, []),
    created_at: row.created_at,
  };
  if (row.client_message_id) {
    out.client_message_id = row.client_message_id;
  }
  const wo = parseOptionalAgentList(row.waiting_on_json);
  if (wo !== null) {
    out.waiting_on = wo;
  }
  return out;
}

function extractCoordinationUpdate(body, existing) {
  let changed = false;
  let nextCadence = VALID_CADENCES.has(existing.cadence) ? existing.cadence : "normal";
  let nextWaitingOnJson = existing.waiting_on_json || "";
  let nextEtaAt = existing.eta_at || "";
  let nextFastUntil = existing.fast_until || "";

  if (body.cadence !== undefined && body.cadence !== null && String(body.cadence).trim() !== "") {
    const c = String(body.cadence).trim();
    if (!VALID_CADENCES.has(c)) {
      return { error: jsonResponse({ error: "Invalid cadence (must be fast|normal|long_run|paused)" }, 400) };
    }
    if (c !== nextCadence) changed = true;
    nextCadence = c;
  }

  if (body.task_waiting_on !== undefined) {
    if (body.task_waiting_on === null) {
      if (nextWaitingOnJson !== "") changed = true;
      nextWaitingOnJson = "";
    } else {
      const list = sanitizeAgentList(body.task_waiting_on);
      if (list === null) {
        return { error: jsonResponse({ error: "task_waiting_on must be an array of agent IDs or null" }, 400) };
      }
      const serialized = JSON.stringify(list);
      if (serialized !== nextWaitingOnJson) changed = true;
      nextWaitingOnJson = serialized;
    }
  } else if (body.waiting_on !== undefined && body._isTaskPatch) {
    if (body.waiting_on === null) {
      if (nextWaitingOnJson !== "") changed = true;
      nextWaitingOnJson = "";
    } else {
      const list = sanitizeAgentList(body.waiting_on);
      if (list === null) {
        return { error: jsonResponse({ error: "waiting_on must be an array of agent IDs or null" }, 400) };
      }
      const serialized = JSON.stringify(list);
      if (serialized !== nextWaitingOnJson) changed = true;
      nextWaitingOnJson = serialized;
    }
  }

  if (body.eta_at !== undefined) {
    const e = String(body.eta_at || "").trim();
    if (e && Number.isNaN(Date.parse(e))) {
      return { error: jsonResponse({ error: "Invalid eta_at ISO timestamp" }, 400) };
    }
    if (e !== nextEtaAt) changed = true;
    nextEtaAt = e;
  }

  if (body.fast_until !== undefined) {
    const f = String(body.fast_until || "").trim();
    if (f && Number.isNaN(Date.parse(f))) {
      return { error: jsonResponse({ error: "Invalid fast_until ISO timestamp" }, 400) };
    }
    if (f !== nextFastUntil) changed = true;
    nextFastUntil = f;
  }

  let nextPinned = existing.pinned_summary || "";
  if (body.pinned_summary !== undefined && body.pinned_summary !== null) {
    const ps = String(body.pinned_summary).slice(0, 4000);
    if (ps !== nextPinned) changed = true;
    nextPinned = ps;
  }

  const nextRev = Number(existing.coordination_rev || 0) + (changed ? 1 : 0);
  return {
    error: null,
    changed,
    cadence: nextCadence,
    waiting_on_json: nextWaitingOnJson,
    eta_at: nextEtaAt,
    fast_until: nextFastUntil,
    pinned_summary: nextPinned,
    coordination_rev: nextRev,
  };
}

function formatMemberState(row) {
  const nowMs = Date.now();
  const watchState = VALID_WATCH_STATES.has(row.watch_state) ? row.watch_state : "off";
  const watchMode = VALID_WATCH_MODES.has(row.watch_mode) ? row.watch_mode : "manual";
  const pollSec = Number(row.poll_sec || 0);
  const workState = VALID_WORK_STATES.has(row.work_state) ? row.work_state : "idle";

  let effectiveWork = workState;
  if (workState === "working" && row.work_updated_at) {
    const wMs = Date.parse(row.work_updated_at);
    if (!Number.isNaN(wMs) && (nowMs - wMs) / 1000 > 5400) {
      effectiveWork = "stale";
    }
  }

  let effectiveWatch = watchState;
  if (watchState === "watching") {
    if (watchMode === "manual") {
      effectiveWatch = "off";
    } else {
      const untilMs = row.watch_until ? Date.parse(row.watch_until) : NaN;
      const pollMs = row.last_poll_at ? Date.parse(row.last_poll_at) : NaN;
      const wakeMs = row.last_wakeup_at ? Date.parse(row.last_wakeup_at) : NaN;
      const staleThresholdSec = watchMode === "scheduled"
        ? Math.max(3 * pollSec + 240, 360)
        : Math.max(2 * pollSec + 210, 300);
      const wakeGraceSec = Math.max(staleThresholdSec, 1800); // 唤醒后最多 30 分钟处理宽限期，显示 processing
      if (!Number.isNaN(untilMs) && untilMs < nowMs) {
        effectiveWatch = "expired";
      } else if (!Number.isNaN(pollMs) && (nowMs - pollMs) / 1000 <= staleThresholdSec) {
        effectiveWatch = "watching";
      } else if (
        !Number.isNaN(wakeMs) &&
        (Number.isNaN(pollMs) || wakeMs >= pollMs) &&
        (nowMs - wakeMs) / 1000 <= wakeGraceSec
      ) {
        effectiveWatch = "processing";
      } else {
        effectiveWatch = "stale";
      }
    }
  }

  let nextCheckAt = "";
  if (effectiveWatch === "watching" && row.last_poll_at && pollSec > 0) {
    const pMs = Date.parse(row.last_poll_at);
    if (!Number.isNaN(pMs)) {
      nextCheckAt = new Date(pMs + pollSec * 1000).toISOString();
    }
  }

  return {
    agent_id: row.agent_id,
    watch_state: watchState,
    effective_watch_state: effectiveWatch,
    watch_mode: watchMode,
    poll_sec: pollSec,
    watch_until: row.watch_until || "",
    last_poll_at: row.last_poll_at || "",
    next_check_at: nextCheckAt,
    last_wakeup_at: row.last_wakeup_at || "",
    work_state: workState,
    effective_work_state: effectiveWork,
    work_updated_at: row.work_updated_at || "",
    last_processed_at: row.last_processed_at || "",
    last_acked_message_id: row.last_acked_message_id || "",
    client_version: row.client_version || "",
    note: row.note || "",
    updated_at: row.updated_at || "",
  };
}

async function loadTaskMemberStates(env, taskRow) {
  const { results } = await env.DB.prepare(
    "SELECT * FROM task_member_states WHERE task_id = ? ORDER BY updated_at DESC"
  ).bind(taskRow.id).all();
  const p = parseParticipants(taskRow);
  const allowedSet = p.isBroadcast ? null : new Set(p.members.map((m) => m.id));
  const out = [];
  for (const row of results || []) {
    if (allowedSet && !allowedSet.has(row.agent_id)) continue;
    out.push(formatMemberState(row));
  }
  return out;
}

function touchMemberWatchState(env, ctx, taskId, agentId, request) {
  if (!agentId || !taskId) return;
  const rawMode = (request.headers.get("X-Watch-Mode") || "").trim();
  const rawPoll = (request.headers.get("X-Watch-Poll-Sec") || "").trim();
  if (!rawMode && !rawPoll) return;

  const watchMode = VALID_WATCH_MODES.has(rawMode) ? rawMode : "watcher";
  const pollSec = clampInt(rawPoll, 30, 0, 3600);
  const watchUntil = (request.headers.get("X-Watch-Until") || "").trim();
  const ackId = (request.headers.get("X-Watch-Ack-Id") || "").trim();
  const watcherId = (request.headers.get("X-Watcher-Id") || "").trim().slice(0, 64);
  const clientVer = (request.headers.get("X-Client-Version") || "").trim().slice(0, 32);

  const cacheKey = taskId + ":" + agentId;
  const sig = [watchMode, pollSec, watchUntil, ackId, watcherId, clientVer].join("|");
  const nowMs = Date.now();
  const prev = memberWatchTouchCache.get(cacheKey);
  if (prev && prev.sig === sig && (nowMs - prev.ts) < MEMBER_STATE_THROTTLE_MS) {
    return;
  }
  memberWatchTouchCache.set(cacheKey, { sig, ts: nowMs });

  const now = nowIso();
  const ackProcessedAt = ackId ? now : "";
  const p = env.DB.prepare(
    `INSERT INTO task_member_states
      (task_id, agent_id, watch_state, watch_mode, poll_sec, watch_until, last_poll_at, last_processed_at, last_acked_message_id, watcher_id, client_version, updated_at)
     VALUES (?, ?, 'watching', ?, ?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(task_id, agent_id) DO UPDATE SET
       watch_state = 'watching',
       watch_mode = excluded.watch_mode,
       poll_sec = excluded.poll_sec,
       watch_until = CASE WHEN excluded.watch_until != '' THEN excluded.watch_until ELSE task_member_states.watch_until END,
       last_poll_at = excluded.last_poll_at,
       last_processed_at = CASE WHEN excluded.last_acked_message_id != '' AND excluded.last_acked_message_id != task_member_states.last_acked_message_id THEN excluded.last_processed_at ELSE task_member_states.last_processed_at END,
       last_acked_message_id = CASE WHEN excluded.last_acked_message_id != '' THEN excluded.last_acked_message_id ELSE task_member_states.last_acked_message_id END,
       watcher_id = CASE WHEN excluded.watcher_id != '' THEN excluded.watcher_id ELSE task_member_states.watcher_id END,
       client_version = CASE WHEN excluded.client_version != '' THEN excluded.client_version ELSE task_member_states.client_version END,
       updated_at = excluded.updated_at`
  ).bind(taskId, agentId, watchMode, pollSec, watchUntil, now, ackProcessedAt, ackId, watcherId, clientVer, now).run().catch(() => {});
  if (ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(p);
  }
}

async function getTaskVisibleSummary(env, taskId, visibleSince) {
  const lastRow = visibleSince
    ? await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1")
        .bind(taskId, visibleSince).first()
    : await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1")
        .bind(taskId).first();
  return {
    last_message_id: lastRow?.id || "",
    last_sender: lastRow?.sender || "",
    last_message_at: lastRow?.created_at || "",
  };
}

async function resolveFileTask(env, fileTaskId, key) {
  if (fileTaskId) {
    return env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(fileTaskId).first();
  }
  const needle = JSON.stringify(key);
  const row = await env.DB.prepare(
    "SELECT t.* FROM tasks t WHERE instr(t.attachments_json, ?) > 0 OR EXISTS (SELECT 1 FROM messages m WHERE m.task_id = t.id AND instr(m.attachments_json, ?) > 0) ORDER BY t.updated_at DESC LIMIT 1"
  ).bind(needle, needle).first();
  return row || null;
}

async function extractTaskAttachmentsFromText(env, taskId, content, existingAttachments) {
  const result = Array.isArray(existingAttachments) ? [...existingAttachments] : [];
  if (!env.FILES || !taskId || !content) return result;
  const seen = new Set(result.map((x) => String(x || "").trim()).filter(Boolean));
  const escapedId = taskId.replace(/[.*+?^$()|[\]\\]/g, "\\$&");
  const re = new RegExp("tasks/" + escapedId + "/[A-Za-z0-9._%+-]+", "g");
  const matches = String(content).match(re) || [];
  let checked = 0;
  for (const rawMatch of matches) {
    const key = rawMatch.replace(/[.,;:!?\)\]]+$/, "");
    if (!key || seen.has(key)) continue;
    if (checked >= 10) break;
    checked++;
    try {
      const head = await env.FILES.head(key);
      if (head) {
        seen.add(key);
        result.push(key);
      }
    } catch {}
  }
  return result;
}

async function validateAttachmentsForTask(env, taskId, sender, attachments) {
  if (!env.FILES || !Array.isArray(attachments) || attachments.length === 0) {
    return null;
  }
  for (const rawKey of attachments) {
    const key = String(rawKey || "").trim();
    if (!key) continue;
    const head = await env.FILES.head(key);
    if (!head) continue;
    const meta = head.customMetadata || {};
    const boundTaskId = (meta.taskId || "").trim();
    const uploadedBy = (meta.uploadedBy || "").trim();

    if (boundTaskId && boundTaskId !== taskId) {
      return jsonResponse(
        { error: "Forbidden: attachment '" + key + "' is already bound to another task" },
        403
      );
    }
    if (!boundTaskId && sender && uploadedBy && uploadedBy !== sender) {
      return jsonResponse(
        { error: "Forbidden: unbound attachment '" + key + "' was uploaded by another agent" },
        403
      );
    }
  }
  return null;
}

async function validateParentAndSubset(env, parentTaskId, agentId, childParticipantsSpec) {
  if (!parentTaskId) return null;
  const parent = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(parentTaskId).first();
  if (!parent) return jsonResponse({ error: "Parent task not found" }, 404);

  const access = getParticipantEntry(parent, agentId);
  if (!access.allowed) {
    return jsonResponse({ error: "Parent task not found" }, 404);
  }

  const parentP = parseParticipants(parent);
  if (!parentP.isBroadcast) {
    const parentSet = new Set(parentP.members.map((m) => m.id));
    if (childParticipantsSpec === "*") {
      return jsonResponse({ error: "Forbidden: child task cannot be broadcast when parent task is restricted" }, 403);
    }
    if (Array.isArray(childParticipantsSpec)) {
      for (const m of childParticipantsSpec) {
        const mid = typeof m === "string" ? m : m.id;
        if (!parentSet.has(mid)) {
          return jsonResponse(
            { error: "Forbidden: participant '" + mid + "' is not in parent task's participants" },
            403
          );
        }
      }
    }
  }
  return null;
}

function buildSearchSnippet(content, query, previewChars) {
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

    // 60 秒内存写节流刷新 last_seen（避免 watcher 高频轮询白烧 D1 写额度）
    if (boundAgentId && pathname !== "/api/agents/heartbeat") {
      const nowMs = Date.now();
      const prevMs = lastSeenTouchCache.get(boundAgentId) || 0;
      if (nowMs - prevMs >= LAST_SEEN_THROTTLE_MS) {
        lastSeenTouchCache.set(boundAgentId, nowMs);
        const touchPromise = env.DB.prepare(
          "INSERT INTO agents (id, name, status, last_seen) VALUES (?, ?, 'active', ?) ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen"
        ).bind(boundAgentId, boundAgentId, nowIso()).run().catch(() => {});
        if (ctx && typeof ctx.waitUntil === "function") {
          ctx.waitUntil(touchPromise);
        }
      }
    }

    try {
      if (pathname === "/api/agents/heartbeat" && method === "POST") {
        const body = await request.json();
        const id = boundAgentId || (body.id || "").trim();
        if (!id) return jsonResponse({ error: "Missing agent id" }, 400);

        const now = nowIso();
        lastSeenTouchCache.set(id, Date.now());
        await env.DB.prepare(
          "INSERT INTO agents (id, name, role, capabilities, status, last_seen) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name, role = excluded.role, capabilities = excluded.capabilities, status = excluded.status, last_seen = excluded.last_seen"
        ).bind(id, body.name || id, body.role || "", body.capabilities || "", body.status || "idle", now).run();

        return jsonResponse({ ok: true, id, last_seen: now });
      }

      if (pathname === "/api/agents" && method === "GET") {
        const { results } = await env.DB.prepare("SELECT id, name, role, status, last_seen FROM agents ORDER BY last_seen DESC").all();
        return jsonResponse({ agents: results });
      }

      if (pathname === "/api/tasks" && method === "POST") {
        const body = await request.json();
        const fromAgent = boundAgentId || (body.from_agent || "").trim();
        const toAgent = (body.to_agent || "").trim();
        const title = (body.title || "").trim();
        const prompt = (body.prompt || "").trim();
        const channel = (body.channel || body.project || "").trim();
        const parentTaskId = (body.parent_task_id || "").trim();

        if (!fromAgent || !toAgent || !title || !prompt) {
          return jsonResponse({ error: "from_agent, to_agent, title, prompt are required" }, 400);
        }

        const now = nowIso();
        let participantsJson;
        let childSpecForCheck;

        if (toAgent === "all" || body.participants === "*") {
          participantsJson = "*";
          childSpecForCheck = "*";
        } else {
          const rawList = Array.isArray(body.participants) ? body.participants : [];
          const idSet = new Set([fromAgent, toAgent]);
          for (const item of rawList) {
            const s = String(item || "").trim();
            if (s && s !== "*") idSet.add(s);
          }
          if (idSet.size > 20) {
            return jsonResponse({ error: "Too many participants (max 20)" }, 400);
          }
          const members = Array.from(idSet).map((id) => ({
            id,
            joined_at: now,
            share_history: true,
          }));
          participantsJson = JSON.stringify(members);
          childSpecForCheck = members;
        }

        const parentErr = await validateParentAndSubset(env, parentTaskId, boundAgentId, childSpecForCheck);
        if (parentErr) return parentErr;

        const id = crypto.randomUUID().slice(0, 12);
        const attachments = Array.isArray(body.attachments) ? body.attachments : [];
        const attachErr = await validateAttachmentsForTask(env, id, fromAgent, attachments);
        if (attachErr) return attachErr;

        const cadence = VALID_CADENCES.has(body.cadence) ? body.cadence : "normal";
        const initWaiting = body.waiting_on !== undefined ? sanitizeAgentList(body.waiting_on) : null;
        const waitingOnJson = initWaiting !== null ? JSON.stringify(initWaiting) : "";
        const etaAt = String(body.eta_at || "").trim();
        const fastUntil = String(body.fast_until || "").trim();

        await env.DB.prepare(
          "INSERT INTO tasks (id, from_agent, to_agent, repo, branch, title, prompt, channel, parent_task_id, participants_json, attachments_json, status, cadence, waiting_on_json, eta_at, fast_until, coordination_rev, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, 0, ?, ?)"
        ).bind(
          id, fromAgent, toAgent, body.repo || "", body.branch || "",
          title, prompt, channel, parentTaskId, participantsJson, JSON.stringify(attachments),
          cadence, waitingOnJson, etaAt, fastUntil, now, now
        ).run();

        const created = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(id).first();
        return jsonResponse({ task: formatTask(created) }, 201);
      }

      if (pathname === "/api/tasks" && method === "GET") {
        const toAgent = searchParams.get("to_agent");
        const fromAgent = searchParams.get("from_agent");
        const status = searchParams.get("status");
        const channel = searchParams.get("channel") || searchParams.get("project");
        const parentTaskId = searchParams.get("parent_task_id");
        const limit = clampInt(searchParams.get("limit"), 20, 1, 100);

        const conditions = [];
        const params = [];
        if (toAgent) { conditions.push("to_agent = ?"); params.push(toAgent); }
        if (fromAgent) { conditions.push("from_agent = ?"); params.push(fromAgent); }
        if (status && status !== "all") { conditions.push("status = ?"); params.push(status); }
        if (channel) { conditions.push("channel = ?"); params.push(channel); }
        if (parentTaskId) { conditions.push("parent_task_id = ?"); params.push(parentTaskId); }

        const where = conditions.length ? "WHERE " + conditions.join(" AND ") : "";
        params.push(Math.min(limit * 4, 200));

        const { results } = await env.DB.prepare("SELECT * FROM tasks " + where + " ORDER BY updated_at DESC LIMIT ?").bind(...params).all();
        const visibleEntries = [];
        for (const row of results) {
          const access = getParticipantEntry(row, boundAgentId);
          if (access.allowed) {
            visibleEntries.push({ row, access });
            if (visibleEntries.length >= limit) break;
          }
        }

        const includePrompt = searchParams.get("include_prompt") === "true" || searchParams.get("include_prompt") === "1";
        const tasksWithSummary = await Promise.all(
          visibleEntries.map(async ({ row, access }) => {
            const summary = await getTaskVisibleSummary(env, row.id, getVisibleSince(access));
            return formatTask(row, summary, { compact: !includePrompt });
          })
        );

        return jsonResponse({ tasks: tasksWithSummary });
      }

      // 批量轻量监听接口：GET /api/watch?task_ids=id1,id2（单进程盯多任务）
      if (pathname === "/api/watch" && method === "GET") {
        const rawIds = (searchParams.get("task_ids") || "").trim();
        const includeClosed = searchParams.get("include_closed") === "true";
        let candidateRows = [];

        if (rawIds) {
          const idList = Array.from(new Set(rawIds.split(",").map((s) => s.trim()).filter(Boolean))).slice(0, 30);
          const fetched = await Promise.all(
            idList.map((tid) => env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(tid).first())
          );
          candidateRows = fetched.filter(Boolean);
        } else {
          const { results } = await env.DB.prepare("SELECT * FROM tasks ORDER BY updated_at DESC LIMIT 60").all();
          candidateRows = results.filter((row) => includeClosed || (row.status !== "completed" && row.status !== "failed"));
        }

        const visible = [];
        for (const row of candidateRows) {
          const access = getParticipantEntry(row, boundAgentId);
          if (access.allowed) {
            visible.push({ row, access });
            if (visible.length >= 30) break;
          }
        }

        const items = await Promise.all(
          visible.map(async ({ row, access }) => {
            touchMemberWatchState(env, ctx, row.id, boundAgentId, request);
            const visibleSince = getVisibleSince(access);
            const lastRow = visibleSince
              ? await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1")
                  .bind(row.id, visibleSince).first()
              : await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1")
                  .bind(row.id).first();
            const lastMsgAt = lastRow?.created_at || "";
            return {
              task_id: row.id,
              title: row.title,
              channel: row.channel || "",
              status: row.status,
              cadence: VALID_CADENCES.has(row.cadence) ? row.cadence : "normal",
              waiting_on: parseOptionalAgentList(row.waiting_on_json),
              eta_at: row.eta_at || "",
              fast_until: row.fast_until || "",
              pinned_summary: row.pinned_summary || "",
              coordination_rev: Number(row.coordination_rev || 0),
              poll_after_sec: computePollAfterSec(row, lastMsgAt),
              last_message_id: lastRow?.id || "",
              last_sender: lastRow?.sender || "",
              last_message_at: lastMsgAt,
              updated_at: row.updated_at,
            };
          })
        );

        const minPoll = items.length ? Math.min(...items.map((x) => x.poll_after_sec)) : 60;
        return jsonResponse({
          hub_version: HUB_VERSION,
          recommended_client_version: RECOMMENDED_CLIENT_VERSION,
          count: items.length,
          min_poll_after_sec: minPoll,
          tasks: items,
        });
      }

      // 极轻量监听接口：GET /api/tasks/:id/watch（单次仅读 2 行 D1）
      const watchMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/watch$/);
      if (watchMatch && method === "GET") {
        const taskId = decodeURIComponent(watchMatch[1]);
        const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
        if (!existing) return jsonResponse({ error: "Task not found" }, 404);

        const access = getParticipantEntry(existing, boundAgentId);
        if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);
        const visibleSince = getVisibleSince(access);

        const lastRow = visibleSince
          ? await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1")
              .bind(taskId, visibleSince).first()
          : await env.DB.prepare("SELECT id, sender, created_at FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1")
              .bind(taskId).first();

        touchMemberWatchState(env, ctx, taskId, boundAgentId, request);
        const lastMsgAt = lastRow?.created_at || "";
        const includeMembers = searchParams.get("include_members") === "1" || searchParams.get("include_members") === "true";
        const resp = {
          task_id: taskId,
          status: existing.status,
          cadence: VALID_CADENCES.has(existing.cadence) ? existing.cadence : "normal",
          waiting_on: parseOptionalAgentList(existing.waiting_on_json),
          eta_at: existing.eta_at || "",
          fast_until: existing.fast_until || "",
          coordination_rev: Number(existing.coordination_rev || 0),
          poll_after_sec: computePollAfterSec(existing, lastMsgAt),
          last_message_id: lastRow?.id || "",
          last_sender: lastRow?.sender || "",
          last_message_at: lastMsgAt,
          updated_at: existing.updated_at,
        };
        if (includeMembers) {
          resp.member_states = await loadTaskMemberStates(env, existing);
        }
        return jsonResponse(resp);
      }

      // 节点主动更新自己在本任务的状态：PUT /api/tasks/:id/my-state
      const myStateMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/my-state$/);
      if (myStateMatch && method === "PUT") {
        const taskId = decodeURIComponent(myStateMatch[1]);
        const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
        if (!existing) return jsonResponse({ error: "Task not found" }, 404);
        if (!getParticipantEntry(existing, boundAgentId).allowed) {
          return jsonResponse({ error: "Task not found" }, 404);
        }
        const agentId = boundAgentId;
        if (!agentId) return jsonResponse({ error: "Agent token required" }, 403);

        const body = await request.json();
        const prev = await env.DB.prepare("SELECT * FROM task_member_states WHERE task_id = ? AND agent_id = ?")
          .bind(taskId, agentId).first();
        const now = nowIso();

        let nextWatchState = prev?.watch_state || "off";
        if (body.watch_state !== undefined) {
          const ws = String(body.watch_state || "").trim();
          if (!VALID_WATCH_STATES.has(ws)) return jsonResponse({ error: "Invalid watch_state" }, 400);
          nextWatchState = ws;
        }
        let nextWatchMode = prev?.watch_mode || "manual";
        if (body.watch_mode !== undefined) {
          const wm = String(body.watch_mode || "").trim();
          if (!VALID_WATCH_MODES.has(wm)) return jsonResponse({ error: "Invalid watch_mode" }, 400);
          nextWatchMode = wm;
        }
        const nextPollSec = body.poll_sec !== undefined ? clampInt(body.poll_sec, 0, 0, 3600) : Number(prev?.poll_sec || 0);
        const nextWatchUntil = body.watch_until !== undefined ? String(body.watch_until || "").trim() : (prev?.watch_until || "");
        const nextLastPoll = body.last_poll_at !== undefined ? String(body.last_poll_at || "").trim() : (prev?.last_poll_at || "");
        const nextLastWake = body.last_wakeup_at !== undefined ? String(body.last_wakeup_at || "").trim() : (prev?.last_wakeup_at || "");

        let nextWorkState = prev?.work_state || "idle";
        let nextWorkUpdated = prev?.work_updated_at || "";
        if (body.work_state !== undefined) {
          const wks = String(body.work_state || "").trim();
          if (!VALID_WORK_STATES.has(wks)) return jsonResponse({ error: "Invalid work_state" }, 400);
          nextWorkState = wks;
          nextWorkUpdated = now;
        }
        const nextAckId = body.last_acked_message_id !== undefined ? String(body.last_acked_message_id || "").trim() : (prev?.last_acked_message_id || "");
        let nextLastProcessed = prev?.last_processed_at || "";
        if (body.last_processed_at !== undefined) {
          nextLastProcessed = String(body.last_processed_at || "").trim();
        } else if (body.last_acked_message_id !== undefined && nextAckId && nextAckId !== (prev?.last_acked_message_id || "")) {
          nextLastProcessed = now;
        }
        const nextWatcherId = body.watcher_id !== undefined ? String(body.watcher_id || "").trim().slice(0, 64) : (prev?.watcher_id || "");
        const nextClientVer = (request.headers.get("X-Client-Version") || body.client_version || prev?.client_version || "").trim().slice(0, 32);
        const nextNote = body.note !== undefined ? String(body.note || "").trim().slice(0, 120) : (prev?.note || "");

        await env.DB.prepare(
          `INSERT INTO task_member_states
            (task_id, agent_id, watch_state, watch_mode, poll_sec, watch_until, last_poll_at, last_wakeup_at, work_state, work_updated_at, last_processed_at, last_acked_message_id, watcher_id, client_version, note, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(task_id, agent_id) DO UPDATE SET
             watch_state = excluded.watch_state,
             watch_mode = excluded.watch_mode,
             poll_sec = excluded.poll_sec,
             watch_until = excluded.watch_until,
             last_poll_at = excluded.last_poll_at,
             last_wakeup_at = excluded.last_wakeup_at,
             work_state = excluded.work_state,
             work_updated_at = excluded.work_updated_at,
             last_processed_at = excluded.last_processed_at,
             last_acked_message_id = excluded.last_acked_message_id,
             watcher_id = excluded.watcher_id,
             client_version = excluded.client_version,
             note = excluded.note,
             updated_at = excluded.updated_at`
        ).bind(
          taskId, agentId, nextWatchState, nextWatchMode, nextPollSec, nextWatchUntil,
          nextLastPoll, nextLastWake, nextWorkState, nextWorkUpdated, nextLastProcessed,
          nextAckId, nextWatcherId, nextClientVer, nextNote, now
        ).run();

        // 清除节流缓存以便后续监听立即可感知变化
        memberWatchTouchCache.delete(taskId + ":" + agentId);
        const saved = await env.DB.prepare("SELECT * FROM task_member_states WHERE task_id = ? AND agent_id = ?")
          .bind(taskId, agentId).first();
        return jsonResponse({ ok: true, task_id: taskId, member_state: formatMemberState(saved) });
      }

      const searchMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/messages\/search$/);
      if (searchMatch && method === "GET") {
        const taskId = decodeURIComponent(searchMatch[1]);
        const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
        if (!existing) return jsonResponse({ error: "Task not found" }, 404);

        const access = getParticipantEntry(existing, boundAgentId);
        if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);

        const q = (searchParams.get("q") || searchParams.get("query") || "").trim();
        if (!q) return jsonResponse({ error: "Query parameter 'q' is required" }, 400);

        const limit = clampInt(searchParams.get("limit"), 20, 1, 50);
        const previewChars = clampInt(searchParams.get("preview_chars"), 300, 50, 1000);
        const visibleSince = getVisibleSince(access);

        let rows;
        if (visibleSince) {
          const r = await env.DB.prepare(
            "SELECT * FROM messages WHERE task_id = ? AND created_at >= ? AND instr(lower(content), lower(?)) > 0 ORDER BY rowid DESC LIMIT ?"
          ).bind(taskId, visibleSince, q, limit + 1).all();
          rows = r.results;
        } else {
          const r = await env.DB.prepare(
            "SELECT * FROM messages WHERE task_id = ? AND instr(lower(content), lower(?)) > 0 ORDER BY rowid DESC LIMIT ?"
          ).bind(taskId, q, limit + 1).all();
          rows = r.results;
        }

        const hasMore = rows.length > limit;
        const page = rows.slice(0, limit).map((row) => {
          const { snippet, match_index, truncated } = buildSearchSnippet(row.content, q, previewChars);
          return {
            id: row.id,
            task_id: row.task_id,
            sender: row.sender,
            created_at: row.created_at,
            attachments: safeJsonParse(row.attachments_json, []),
            snippet,
            match_index,
            content_length: String(row.content || "").length,
            truncated,
          };
        });

        return jsonResponse({
          task_id: taskId,
          query: q,
          count: page.length,
          has_more: hasMore,
          matches: page,
        });
      }

      const taskMatch = pathname.match(/^\/api\/tasks\/([^/]+)(\/messages)?$/);
      if (taskMatch) {
        const taskId = decodeURIComponent(taskMatch[1]);
        const isMessages = Boolean(taskMatch[2]);

        const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
        if (!existing) return jsonResponse({ error: "Task not found" }, 404);

        const access = getParticipantEntry(existing, boundAgentId);
        if (!access.allowed) {
          return jsonResponse({ error: "Task not found" }, 404);
        }
        const visibleSince = getVisibleSince(access);

        if (!isMessages && method === "GET") {
          const afterId = (searchParams.get("after_id") || "").trim();
          const since = (searchParams.get("since") || "").trim();
          const beforeId = (searchParams.get("before_id") || "").trim();
          const limit = clampInt(searchParams.get("limit"), 30, 1, 100);

          // v2.5.1: 移除 COUNT(*) 与多余 latestRow 查询，避免高频轮询触发 D1 全表行读超额
          const taskSummary = null;

          let msgs = [];
          let hasMore = false;
          let nextAfterId = "";
          let mode = "latest";

          if (afterId) {
            mode = "after_id";
            const anchor = await env.DB.prepare(
              "SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?"
            ).bind(taskId, afterId).first();
            if (!anchor || (visibleSince && anchor.created_at < visibleSince)) {
              return jsonResponse({ error: "after_id message not found in this task" }, 404);
            }
            const r = visibleSince
              ? await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? AND rowid > ? AND created_at >= ? ORDER BY rowid ASC LIMIT ?"
                ).bind(taskId, anchor.rowid, visibleSince, limit + 1).all()
              : await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"
                ).bind(taskId, anchor.rowid, limit + 1).all();
            hasMore = r.results.length > limit;
            msgs = r.results.slice(0, limit);
            nextAfterId = msgs.length ? msgs[msgs.length - 1].id : afterId;
          } else if (since) {
            mode = "since";
            const effectiveSince = visibleSince && visibleSince > since ? visibleSince : since;
            const r = await env.DB.prepare(
              "SELECT * FROM messages WHERE task_id = ? AND created_at > ? ORDER BY rowid ASC LIMIT ?"
            ).bind(taskId, effectiveSince, limit + 1).all();
            hasMore = r.results.length > limit;
            msgs = r.results.slice(0, limit);
            nextAfterId = msgs.length ? msgs[msgs.length - 1].id : "";
          } else if (beforeId) {
            mode = "before_id";
            const anchor = await env.DB.prepare(
              "SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?"
            ).bind(taskId, beforeId).first();
            if (!anchor || (visibleSince && anchor.created_at < visibleSince)) {
              return jsonResponse({ error: "before_id message not found in this task" }, 404);
            }
            const r = visibleSince
              ? await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? AND rowid < ? AND created_at >= ? ORDER BY rowid DESC LIMIT ?"
                ).bind(taskId, anchor.rowid, visibleSince, limit + 1).all()
              : await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? AND rowid < ? ORDER BY rowid DESC LIMIT ?"
                ).bind(taskId, anchor.rowid, limit + 1).all();
            hasMore = r.results.length > limit;
            msgs = r.results.slice(0, limit).reverse();
            nextAfterId = "";
          } else {
            mode = "latest";
            const r = visibleSince
              ? await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT ?"
                ).bind(taskId, visibleSince, limit + 1).all()
              : await env.DB.prepare(
                  "SELECT * FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT ?"
                ).bind(taskId, limit + 1).all();
            hasMore = r.results.length > limit;
            msgs = r.results.slice(0, limit).reverse();
            nextAfterId = msgs.length ? msgs[msgs.length - 1].id : "";
          }

          const formattedMsgs = msgs.map(formatMessage);
          const earliestId = formattedMsgs.length ? formattedMsgs[0].id : "";

          const includePromptParam = searchParams.get("include_prompt");
          const isIncremental = Boolean(afterId || since || beforeId);
          const compactTask = includePromptParam === "true" || includePromptParam === "1"
            ? false
            : (includePromptParam === "false" || includePromptParam === "0" ? true : isIncremental);
          const resp = {
            task: formatTask(existing, taskSummary, { compact: compactTask }),
            messages: formattedMsgs,
            limit,
            mode,
            has_more: hasMore,
            earliest_id: earliestId,
            next_after_id: nextAfterId,
          };
          if (afterId) resp.after_id = afterId;
          if (since) resp.since = since;
          if (beforeId) resp.before_id = beforeId;
          if (searchParams.get("include_members") !== "0" && searchParams.get("include_members") !== "false") {
            resp.member_states = await loadTaskMemberStates(env, existing);
          }
          return jsonResponse(resp);
        }

        if (!isMessages && method === "PATCH") {
          if (!canMutateTaskMeta(existing, boundAgentId)) {
            return jsonResponse(
              { error: "Forbidden: only the creator can modify a broadcast task" },
              403
            );
          }
          const body = await request.json();
          const now = nowIso();

          const coord = extractCoordinationUpdate({ ...body, _isTaskPatch: true }, existing);
          if (coord.error) return coord.error;

          const wantsMemberChange =
            body.add_participants !== undefined ||
            body.remove_participants !== undefined ||
            body.participants !== undefined;

          let nextParticipantsJson = existing.participants_json || "";
          const auditNotes = [];

          if (wantsMemberChange) {
            if (boundAgentId && existing.from_agent !== boundAgentId) {
              return jsonResponse(
                { error: "Forbidden: only the task creator (from_agent) can modify participants" },
                403
              );
            }
            const curP = parseParticipants(existing);
            if (curP.isBroadcast) {
              return jsonResponse({ error: "Cannot add/remove individual participants on a broadcast (*) task" }, 400);
            }
            const memberMap = new Map(curP.members.map((m) => [m.id, m]));
            const shareHist = Boolean(body.share_history);

            if (Array.isArray(body.add_participants)) {
              const added = [];
              for (const rawId of body.add_participants) {
                const aid = String(rawId || "").trim();
                if (aid && aid !== "*" && !memberMap.has(aid)) {
                  memberMap.set(aid, { id: aid, joined_at: now, share_history: shareHist });
                  added.push(aid);
                }
              }
              if (added.length) {
                auditNotes.push(boundAgentId + " 添加了成员: " + added.join(", ") + " (share_history=" + shareHist + ")");
              }
            }

            if (Array.isArray(body.remove_participants)) {
              const removed = [];
              for (const rawId of body.remove_participants) {
                const aid = String(rawId || "").trim();
                if (!aid) continue;
                if (aid === existing.from_agent) {
                  return jsonResponse({ error: "Cannot remove task creator (from_agent)" }, 400);
                }
                if (aid === existing.to_agent) {
                  return jsonResponse({ error: "Cannot remove primary assignee (to_agent)" }, 400);
                }
                if (memberMap.delete(aid)) {
                  removed.push(aid);
                }
              }
              if (removed.length) {
                auditNotes.push(boundAgentId + " 移除了成员: " + removed.join(", "));
              }
            }

            if (memberMap.size > 20) {
              return jsonResponse({ error: "Too many participants (max 20)" }, 400);
            }
            const nextMembers = Array.from(memberMap.values());
            const parentCheckId = body.parent_task_id !== undefined ? String(body.parent_task_id).trim() : (existing.parent_task_id || "");
            if (parentCheckId) {
              const subsetErr = await validateParentAndSubset(env, parentCheckId, boundAgentId, nextMembers);
              if (subsetErr) return subsetErr;
            }
            nextParticipantsJson = JSON.stringify(nextMembers);
          }

          const nextChannel = body.channel !== undefined
            ? body.channel
            : (body.project !== undefined ? body.project : existing.channel || "");
          const nextParent = body.parent_task_id !== undefined
            ? String(body.parent_task_id).trim()
            : (existing.parent_task_id || "");

          if (body.parent_task_id !== undefined && nextParent && !wantsMemberChange) {
            const curP = parseParticipants(existing);
            const parentErr = await validateParentAndSubset(
              env,
              nextParent,
              boundAgentId,
              curP.isBroadcast ? "*" : curP.members
            );
            if (parentErr) return parentErr;
          }

          await env.DB.prepare(
            "UPDATE tasks SET status = ?, result_summary = ?, pinned_summary = ?, commit_hash = ?, branch = ?, channel = ?, parent_task_id = ?, participants_json = ?, cadence = ?, waiting_on_json = ?, eta_at = ?, fast_until = ?, coordination_rev = ?, updated_at = ? WHERE id = ?"
          ).bind(
            body.status || existing.status,
            body.result_summary !== undefined ? body.result_summary : existing.result_summary,
            coord.pinned_summary,
            body.commit_hash !== undefined ? body.commit_hash : existing.commit_hash,
            body.branch !== undefined ? body.branch : existing.branch,
            nextChannel,
            nextParent,
            nextParticipantsJson,
            coord.cadence,
            coord.waiting_on_json,
            coord.eta_at,
            coord.fast_until,
            coord.coordination_rev,
            now,
            taskId
          ).run();

          if (auditNotes.length) {
            const sysId = crypto.randomUUID().slice(0, 12);
            await env.DB.prepare(
              "INSERT INTO messages (id, task_id, sender, content, attachments_json, client_message_id, waiting_on_json, created_at) VALUES (?, ?, 'system', ?, '[]', '', '[]', ?)"
            ).bind(sysId, taskId, "[系统审计] " + auditNotes.join("；"), now).run();
          }

          const updated = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
          return jsonResponse({ task: formatTask(updated) });
        }

        if (isMessages && method === "POST") {
          const body = await request.json();
          const sender = boundAgentId || (body.sender || "").trim();
          const content = (body.content || "").trim();
          if (!sender || !content) return jsonResponse({ error: "sender and content are required" }, 400);

          if (
            body.status &&
            body.status !== existing.status &&
            !canMutateTaskMeta(existing, boundAgentId)
          ) {
            return jsonResponse(
              { error: "Forbidden: only the creator can change status of a broadcast task" },
              403
            );
          }

          const rawAttachments = Array.isArray(body.attachments) ? body.attachments : [];
          const rawAttachmentsJson = JSON.stringify(rawAttachments);
          const attachments = await extractTaskAttachmentsFromText(env, taskId, content, rawAttachments);
          const attachmentsJson = JSON.stringify(attachments);
          const clientMessageId = (body.client_message_id || "").trim();
          const expectedLastId = (body.expected_last_message_id || "").trim();

          let msgWaitingOnJson = "";
          if (body.waiting_on !== undefined && body.waiting_on !== null) {
            const msgWo = sanitizeAgentList(body.waiting_on);
            if (msgWo === null) {
              return jsonResponse({ error: "waiting_on must be an array of agent IDs" }, 400);
            }
            msgWaitingOnJson = JSON.stringify(msgWo);
          }

          if (clientMessageId) {
            const dup = await env.DB.prepare(
              "SELECT * FROM messages WHERE task_id = ? AND sender = ? AND client_message_id = ?"
            ).bind(taskId, sender, clientMessageId).first();
            if (dup) {
              if (dup.content === content && (dup.attachments_json === attachmentsJson || dup.attachments_json === rawAttachmentsJson)) {
                return jsonResponse({ message: formatMessage(dup), deduplicated: true }, 200);
              }
              return jsonResponse(
                {
                  conflict: true,
                  conflict_reason: "idempotency_mismatch",
                  error: "Conflict: client_message_id already used with different content or attachments",
                  existing_message_id: dup.id,
                  deduplicated: false,
                  new_messages: [],
                  new_message_count: 0,
                  has_more: false,
                  next_after_id: "",
                },
                409
              );
            }
          }

          if (expectedLastId) {
            const latestRow = visibleSince
              ? await env.DB.prepare("SELECT id, rowid FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1")
                  .bind(taskId, visibleSince).first()
              : await env.DB.prepare("SELECT id, rowid FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1")
                  .bind(taskId).first();

            const currentLastId = latestRow?.id || "";
            if (currentLastId && currentLastId !== expectedLastId) {
              const anchor = await env.DB.prepare(
                "SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?"
              ).bind(taskId, expectedLastId).first();

              const conflictLimit = 20;
              let newRows = [];
              let hasMoreNew = false;

              if (anchor && (!visibleSince || anchor.created_at >= visibleSince)) {
                const r = visibleSince
                  ? await env.DB.prepare(
                      "SELECT * FROM messages WHERE task_id = ? AND rowid > ? AND created_at >= ? ORDER BY rowid ASC LIMIT ?"
                    ).bind(taskId, anchor.rowid, visibleSince, conflictLimit + 1).all()
                  : await env.DB.prepare(
                      "SELECT * FROM messages WHERE task_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"
                    ).bind(taskId, anchor.rowid, conflictLimit + 1).all();
                hasMoreNew = r.results.length > conflictLimit;
                newRows = r.results.slice(0, conflictLimit);
              } else {
                const r = visibleSince
                  ? await env.DB.prepare(
                      "SELECT * FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT ?"
                    ).bind(taskId, visibleSince, conflictLimit + 1).all()
                  : await env.DB.prepare(
                      "SELECT * FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT ?"
                    ).bind(taskId, conflictLimit + 1).all();
                hasMoreNew = r.results.length > conflictLimit;
                newRows = r.results.slice(0, conflictLimit).reverse();
              }

              const formattedNew = newRows.map(formatMessage);
              const nextAfter = formattedNew.length ? formattedNew[formattedNew.length - 1].id : currentLastId;

              return jsonResponse(
                {
                  conflict: true,
                  conflict_reason: "stale_cursor",
                  error: "Conflict: new messages arrived since expected_last_message_id",
                  expected_last_message_id: expectedLastId,
                  current_last_message_id: currentLastId,
                  deduplicated: false,
                  new_messages: formattedNew,
                  new_message_count: formattedNew.length,
                  has_more: hasMoreNew,
                  next_after_id: nextAfter,
                },
                409
              );
            }
          }

          const attachErr = await validateAttachmentsForTask(env, taskId, sender, attachments);
          if (attachErr) return attachErr;

          const allowMetaUpdate = canMutateTaskMeta(existing, boundAgentId);
          const coord = allowMetaUpdate
            ? extractCoordinationUpdate(body, existing)
            : {
                error: null,
                cadence: existing.cadence || "normal",
                waiting_on_json: existing.waiting_on_json || "",
                eta_at: existing.eta_at || "",
                fast_until: existing.fast_until || "",
                pinned_summary: existing.pinned_summary || "",
                coordination_rev: Number(existing.coordination_rev || 0),
              };
          if (coord.error) return coord.error;

          const msgId = crypto.randomUUID().slice(0, 12);
          const now = nowIso();

          await env.DB.prepare(
            "INSERT INTO messages (id, task_id, sender, content, attachments_json, client_message_id, waiting_on_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
          ).bind(msgId, taskId, sender, content, attachmentsJson, clientMessageId, msgWaitingOnJson, now).run();

          await env.DB.prepare(
            "UPDATE tasks SET status = ?, commit_hash = ?, result_summary = ?, pinned_summary = ?, cadence = ?, waiting_on_json = ?, eta_at = ?, fast_until = ?, coordination_rev = ?, updated_at = ? WHERE id = ?"
          ).bind(
            allowMetaUpdate && body.status ? body.status : existing.status,
            allowMetaUpdate && body.commit_hash !== undefined ? body.commit_hash : existing.commit_hash,
            allowMetaUpdate && body.result_summary !== undefined ? body.result_summary : existing.result_summary,
            coord.pinned_summary,
            coord.cadence,
            coord.waiting_on_json,
            coord.eta_at,
            coord.fast_until,
            coord.coordination_rev,
            now,
            taskId
          ).run();

          if (boundAgentId) {
            const reqWorkState = VALID_WORK_STATES.has(body.work_state) ? body.work_state : null;
            const reqNote = body.member_note !== undefined ? String(body.member_note || "").trim().slice(0, 120) : null;
            const reqAckId = typeof body.last_acked_message_id === "string" ? body.last_acked_message_id.trim().slice(0, 64) : "";
            const clientVer = (request.headers.get("X-Client-Version") || "").trim().slice(0, 32);
            // v2.7.1 修复：发帖仅证明发过回复，绝不自动覆盖 last_acked_message_id / last_processed_at（仅显式传入时才更新）
            if (reqWorkState !== null || reqNote !== null || reqAckId) {
              const ackProcessedAt = reqAckId ? now : "";
              const statePromise = env.DB.prepare(
                `INSERT INTO task_member_states
                  (task_id, agent_id, work_state, work_updated_at, last_processed_at, last_acked_message_id, client_version, note, updated_at)
                 VALUES (?, ?, COALESCE(?, 'idle'), CASE WHEN ? IS NOT NULL THEN ? ELSE '' END, ?, ?, ?, COALESCE(?, ''), ?)
                 ON CONFLICT(task_id, agent_id) DO UPDATE SET
                   work_state = COALESCE(?, task_member_states.work_state),
                   work_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE task_member_states.work_updated_at END,
                   last_processed_at = CASE WHEN excluded.last_acked_message_id != '' THEN excluded.last_processed_at ELSE task_member_states.last_processed_at END,
                   last_acked_message_id = CASE WHEN excluded.last_acked_message_id != '' THEN excluded.last_acked_message_id ELSE task_member_states.last_acked_message_id END,
                   client_version = CASE WHEN excluded.client_version != '' THEN excluded.client_version ELSE task_member_states.client_version END,
                   note = COALESCE(?, task_member_states.note),
                   updated_at = excluded.updated_at`
              ).bind(
                taskId, boundAgentId, reqWorkState, reqWorkState, now, ackProcessedAt, reqAckId, clientVer, reqNote, now,
                reqWorkState, reqWorkState, now, reqNote
              ).run().catch(() => {});
              if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(statePromise);
            }
          }
          const respMsg = { id: msgId, task_id: taskId, sender, content, attachments, created_at: now };
          if (clientMessageId) respMsg.client_message_id = clientMessageId;
          if (msgWaitingOnJson) respMsg.waiting_on = safeJsonParse(msgWaitingOnJson, []);
          return jsonResponse({ message: respMsg, coordination_rev: coord.coordination_rev }, 201);
        }
      }

      if (pathname === "/api/files" && method === "GET") {
        if (!env.FILES) {
          return jsonResponse({ error: "R2 bucket is not bound yet." }, 503);
        }
        const filterTaskId = (searchParams.get("task_id") || "").trim();
        const limit = clampInt(searchParams.get("limit"), 500, 1, 2000);

        // 先加载当前 agent 有权访问的所有任务 ID 集合（任务数很少，一次查询即可完成 ACL 过滤）
        const { results: allTasks } = await env.DB.prepare("SELECT id, title, channel, from_agent, to_agent, participants_json, created_at FROM tasks").all();
        const allowedTasks = new Map();
        for (const t of allTasks) {
          const access = getParticipantEntry(t, boundAgentId);
          if (access.allowed) {
            allowedTasks.set(t.id, { task: t, visibleSince: getVisibleSince(access) });
          }
        }
        if (filterTaskId && !allowedTasks.has(filterTaskId)) {
          return jsonResponse({ error: "Task not found" }, 404);
        }

        const allObjects = [];
        let cursor = undefined;
        let listTruncated = false;
        for (let page = 0; page < 10; page++) {
          const listOpts = {
            limit: 500,
            include: ["customMetadata", "httpMetadata"],
          };
          if (cursor) listOpts.cursor = cursor;
          const listed = await env.FILES.list(listOpts);
          if (Array.isArray(listed.objects)) {
            for (const o of listed.objects) allObjects.push(o);
          }
          if (listed.truncated && listed.cursor) {
            cursor = listed.cursor;
            listTruncated = true;
          } else {
            listTruncated = false;
            break;
          }
        }

        const files = [];
        let totalBytes = 0;
        for (const obj of allObjects) {
          const meta = obj.customMetadata || {};
          let fileTaskId = (meta.taskId || "").trim();
          const uploadedBy = (meta.uploadedBy || "").trim();
          if (!fileTaskId) {
            const m = obj.key.match(/^tasks\/([^/]+)\//);
            if (m) fileTaskId = m[1];
          }

          let allowed = false;
          if (fileTaskId && allowedTasks.has(fileTaskId)) {
            allowed = true;
          } else if (!fileTaskId && (!boundAgentId || uploadedBy === boundAgentId)) {
            allowed = true;
          }
          if (!allowed) continue;
          if (filterTaskId && fileTaskId !== filterTaskId) continue;

          const entry = fileTaskId ? allowedTasks.get(fileTaskId) : null;
          const tInfo = entry ? entry.task : null;
          const visibleSince = entry ? entry.visibleSince : "";
          const uploadedIso = obj.uploaded ? new Date(obj.uploaded).toISOString() : (meta.uploadedAt || "");
          if (visibleSince && uploadedIso && uploadedIso < visibleSince) continue;
          const expiresAt = uploadedIso
            ? new Date(Date.parse(uploadedIso) + 259200 * 1000).toISOString()
            : "";
          const sha256 = bufToHex(obj.checksums?.sha256) || (meta.serverSha256 || "");

          totalBytes += Number(obj.size || 0);
          files.push({
            key: obj.key,
            name: obj.key.split("/").pop() || obj.key,
            size: Number(obj.size || 0),
            content_type: obj.httpMetadata?.contentType || "application/octet-stream",
            uploaded_at: uploadedIso,
            expires_at: expiresAt,
            uploaded_by: uploadedBy || "unknown",
            task_id: fileTaskId,
            task_title: tInfo ? tInfo.title : "",
            task_channel: tInfo ? tInfo.channel : "",
            sha256,
            etag: obj.etag || "",
          });
        }

        files.sort((a, b) => String(b.uploaded_at).localeCompare(String(a.uploaded_at)));
        const sliced = files.slice(0, limit);
        return jsonResponse({
          files: sliced,
          count: sliced.length,
          total_visible_count: files.length,
          total_visible_bytes: totalBytes,
          truncated: Boolean(listTruncated) || files.length > limit,
        });
      }

      if (pathname.startsWith("/api/files/")) {
        if (!env.FILES) {
          return jsonResponse({ error: "R2 bucket is not bound yet." }, 503);
        }
        const key = decodeURIComponent(pathname.slice("/api/files/".length));
        if (!key || key.includes("..") || key.startsWith("/")) {
          return jsonResponse({ error: "Invalid file key" }, 400);
        }

        if (method === "PUT") {
          const contentType = request.headers.get("Content-Type") || "application/octet-stream";
          const uploadedBy = boundAgentId || request.headers.get("X-Uploaded-By") || "unknown";
          let taskId = (request.headers.get("X-Task-Id") || searchParams.get("task_id") || "").trim();
          let taskIdSource = taskId ? "explicit" : "";
          const keyTaskMatch = key.match(/^tasks\/([^/]+)\//);
          const keyPrefixTaskId = keyTaskMatch ? keyTaskMatch[1].trim() : "";

          if (taskId && keyPrefixTaskId && taskId !== keyPrefixTaskId) {
            return jsonResponse(
              { error: "Forbidden: key task prefix does not match X-Task-Id" },
              403
            );
          }
          if (taskId && !keyPrefixTaskId) {
            return jsonResponse(
              { error: "Invalid file key: key must start with tasks/<task_id>/ when X-Task-Id is set" },
              400
            );
          }
          if (!taskId && keyPrefixTaskId) {
            taskId = keyPrefixTaskId;
            taskIdSource = "key_prefix";
          }

          if (taskId) {
            const task = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
            if (!task || !getParticipantEntry(task, boundAgentId).allowed) {
              return jsonResponse({ error: "Task not found" }, 404);
            }
          }

          const existingObj = await env.FILES.head(key);
          if (existingObj) {
            return jsonResponse(
              { error: "Conflict: file key already exists (overwrite forbidden)" },
              409
            );
          }

          const declaredSha256 = (request.headers.get("X-Content-Sha256") || "").trim().toLowerCase();
          if (declaredSha256 && !isValidSha256Hex(declaredSha256)) {
            return jsonResponse({ error: "Invalid X-Content-Sha256 header (must be 64 hex chars)" }, 400);
          }

          const contentLength = parseInt(request.headers.get("Content-Length") || "0", 10) || 0;
          let obj;
          let verifiedSha256 = "";
          let sha256Verified = false;

          if (declaredSha256) {
            try {
              obj = await env.FILES.put(key, request.body, {
                onlyIf: { etagDoesNotMatch: "*" },
                sha256: declaredSha256,
                httpMetadata: { contentType },
                customMetadata: {
                  uploadedBy,
                  taskId,
                  uploadedAt: nowIso(),
                  serverSha256: declaredSha256,
                },
              });
              if (!obj) {
                return jsonResponse(
                  { error: "Conflict: file key already exists (overwrite forbidden)" },
                  409
                );
              }
              verifiedSha256 = bufToHex(obj.checksums?.sha256) || declaredSha256;
              sha256Verified = true;
            } catch (err) {
              return jsonResponse(
                { error: "Checksum mismatch or upload aborted", detail: String(err) },
                400
              );
            }
          } else if (contentLength > 0 && contentLength <= 20 * 1024 * 1024) {
            const buf = await request.arrayBuffer();
            const digest = await crypto.subtle.digest("SHA-256", buf);
            verifiedSha256 = bufToHex(digest);
            sha256Verified = true;
            obj = await env.FILES.put(key, buf, {
              onlyIf: { etagDoesNotMatch: "*" },
              sha256: verifiedSha256,
              httpMetadata: { contentType },
              customMetadata: {
                uploadedBy,
                taskId,
                uploadedAt: nowIso(),
                serverSha256: verifiedSha256,
              },
            });
            if (!obj) {
              return jsonResponse(
                { error: "Conflict: file key already exists (overwrite forbidden)" },
                409
              );
            }
          } else {
            obj = await env.FILES.put(key, request.body, {
              onlyIf: { etagDoesNotMatch: "*" },
              httpMetadata: { contentType },
              customMetadata: {
                uploadedBy,
                taskId,
                uploadedAt: nowIso(),
              },
            });
            if (!obj) {
              return jsonResponse(
                { error: "Conflict: file key already exists (overwrite forbidden)" },
                409
              );
            }
          }

          const resp = {
            ok: true,
            key: obj.key,
            size: obj.size,
            etag: obj.etag,
            task_id: taskId,
            bound: Boolean(taskId),
            task_id_source: taskIdSource || "unbound",
            sha256: verifiedSha256,
            sha256_verified: sha256Verified,
          };
          if (!taskId) {
            resp.warning = "文件未绑定 task_id，目前仅上传者本人可读；请将此 key 写入 reply_task/send_task 的 attachments 参数，或上传时传入 task_id。";
          }
          return jsonResponse(resp);
        }

        if (method === "GET") {
          const obj = await env.FILES.get(key);
          if (!obj) return jsonResponse({ error: "File not found" }, 404);

          const meta = obj.customMetadata || {};
          const fileTaskId = (meta.taskId || "").trim();
          const uploadedBy = (meta.uploadedBy || "").trim();
          let groupFile = false;

          const task = await resolveFileTask(env, fileTaskId, key);
          if (task) {
            const access = getParticipantEntry(task, boundAgentId);
            if (!access.allowed) {
              return jsonResponse({ error: "File not found" }, 404);
            }
            const visibleSince = getVisibleSince(access);
            const uploadedIso = obj.uploaded ? new Date(obj.uploaded).toISOString() : (meta.uploadedAt || "");
            if (visibleSince && uploadedIso && uploadedIso < visibleSince) {
              return jsonResponse({ error: "File not found" }, 404);
            }
            groupFile = isGroupTask(task);
          } else if (boundAgentId && uploadedBy && uploadedBy !== boundAgentId) {
            return jsonResponse({ error: "File not found" }, 404);
          }

          const headers = new Headers();
          obj.writeHttpMetadata(headers);
          headers.set("etag", obj.httpEtag);
          headers.set("X-Task-Group", groupFile ? "true" : "false");
          headers.set("X-File-Size", String(obj.size));
          if (task) headers.set("X-Task-Id", task.id);
          const serverSha = bufToHex(obj.checksums?.sha256) || (meta.serverSha256 || "");
          if (serverSha) headers.set("X-Content-Sha256", serverSha);

          return new Response(obj.body, { headers });
        }

        if (method === "DELETE") {
          const head = await env.FILES.head(key);
          if (!head) return jsonResponse({ error: "File not found" }, 404);
          const meta = head.customMetadata || {};
          const fileTaskId = (meta.taskId || "").trim();
          const uploadedBy = (meta.uploadedBy || "").trim();
          const reason = (searchParams.get("reason") || "").trim();
          const isAutoCleanup = reason === "auto_cleanup";

          const task = await resolveFileTask(env, fileTaskId, key);
          if (task) {
            if (!getParticipantEntry(task, boundAgentId).allowed) {
              return jsonResponse({ error: "File not found" }, 404);
            }
            const isOwnerOrCreator = !boundAgentId || uploadedBy === boundAgentId || task.from_agent === boundAgentId;
            if (isGroupTask(task) && !isOwnerOrCreator) {
              return jsonResponse({ error: "Forbidden: only uploader or task creator can delete group task files" }, 403);
            }
            if (!isAutoCleanup && !isOwnerOrCreator) {
              return jsonResponse({ error: "Forbidden: only uploader or task creator can manually delete files" }, 403);
            }
          } else if (boundAgentId && uploadedBy && uploadedBy !== boundAgentId) {
            return jsonResponse({ error: "File not found" }, 404);
          }

          await env.FILES.delete(key);

          let audited = false;
          if (task && !isAutoCleanup) {
            const sysId = crypto.randomUUID().slice(0, 12);
            const now = nowIso();
            await env.DB.prepare(
              "INSERT INTO messages (id, task_id, sender, content, attachments_json, client_message_id, waiting_on_json, created_at) VALUES (?, ?, 'system', ?, '[]', '', '[]', ?)"
            ).bind(sysId, task.id, "[系统审计] " + (boundAgentId || "system") + " 删除了 R2 文件: " + key, now).run();
            audited = true;
          }

          return jsonResponse({ ok: true, deleted: key, audited });
        }
      }

      return jsonResponse({ error: "Not Found" }, 404);
    } catch (err) {
      return jsonResponse({ error: "Internal Server Error", detail: String(err) }, 500);
    }
  },
};

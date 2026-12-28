/**
 * Agent Bridge Hub — Response Formatters, Coordination Parser & Ack Note
 */

import {
  VALID_CADENCES,
  VALID_WATCH_MODES,
  VALID_WATCH_STATES,
  VALID_WORK_STATES,
} from "./config.js";
import { parseParticipants } from "./auth.js";
import {
  computePollAfterSec,
  jsonResponse,
  parseOptionalAgentList,
  safeJsonParse,
  sanitizeAgentList,
} from "./utils.js";

export function formatTask(row, summary = null, opts = {}) {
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

export function formatMessage(row) {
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

/** 解析请求里出现的协作字段，返回 { error, set: { 列名: 新值 } }；没出现的字段不在 set 里。 */
export function parseCoordination(body, isTaskPatch = false) {
  const set = {};
  const fail = (msg) => ({ error: jsonResponse({ error: msg }, 400), set });

  if (body.cadence !== undefined && body.cadence !== null && String(body.cadence).trim() !== "") {
    set.cadence = String(body.cadence).trim();
    if (!VALID_CADENCES.has(set.cadence)) return fail("Invalid cadence (must be fast|normal|long_run|paused)");
  }

  const field = body.task_waiting_on !== undefined ? "task_waiting_on" : isTaskPatch ? "waiting_on" : "";
  if (field && body[field] !== undefined) {
    const list = body[field] === null ? null : sanitizeAgentList(body[field]);
    if (list === null && body[field] !== null) return fail(field + " must be an array of agent IDs or null");
    set.waiting_on_json = list === null ? "" : JSON.stringify(list);
  }

  for (const col of ["eta_at", "fast_until"]) {
    if (body[col] === undefined) continue;
    set[col] = String(body[col] || "").trim();
    if (set[col] && Number.isNaN(Date.parse(set[col]))) return fail("Invalid " + col + " ISO timestamp");
  }

  if (body.pinned_summary !== undefined && body.pinned_summary !== null) {
    set.pinned_summary = String(body.pinned_summary).slice(0, 4000);
  }
  return { error: null, set };
}

/** 确认位置没有被采用时给客户端的说明；不作为错误返回，旧客户端不受影响。 */
export function ackNote(ackId, memberRow) {
  const current = memberRow?.last_acked_message_id || "";
  if (!ackId || current === ackId) return {};
  return { ack_ignored: { requested: ackId, current, reason: "unknown_or_older_message" } };
}

export function formatMemberState(row, nowMs = Date.now()) {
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
      const staleThresholdSec =
        watchMode === "scheduled" ? Math.max(3 * pollSec + 240, 360) : Math.max(2 * pollSec + 210, 300);
      const wakeGraceSec = Math.max(staleThresholdSec, 1800);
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

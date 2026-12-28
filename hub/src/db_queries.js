/**
 * Agent Bridge Hub — Atomic D1 Statement Builders & Shared Query Helpers
 *
 * 100% 保留原子写与并发防覆盖语义：
 * - taskUpdateStatement: 仅改指定列 + coordination_rev 条件自增 + 可选 SQL guard
 * - memberStateStatement: 仅改指定列 + ackId 严格按 rowid 只进不退 + 可选 SQL guard
 * - auditStatement: 条件写入系统审计消息（与 CAS 事务绑定）
 */

import {
  MEMBER_STATE_THROTTLE_MS,
  VALID_WATCH_MODES,
  memberWatchTouchCache,
} from "./config.js";
import { parseParticipants } from "./auth.js";
import { formatMemberState } from "./formatters.js";
import { clampInt, nowIso } from "./utils.js";

/**
 * 更新任务的指定列。coord 里的列与当时的值不同才让 coordination_rev 加一。
 * guard 是附加的 SQL 条件 { sql, args }，不成立就什么都不改。
 */
export function taskUpdateStatement(env, taskId, now, fields, coord, guard = null) {
  const cols = { ...fields, ...coord };
  const assigns = Object.keys(cols).map((c) => c + " = ?");
  const args = Object.values(cols);
  if (Object.keys(coord).length) {
    const differs = Object.keys(coord)
      .map((c) => "COALESCE(" + c + ", '') != ?")
      .join(" OR ");
    assigns.push("coordination_rev = COALESCE(coordination_rev, 0) + (CASE WHEN " + differs + " THEN 1 ELSE 0 END)");
    args.push(...Object.values(coord));
  }
  return env.DB.prepare(
    "UPDATE tasks SET " + [...assigns, "updated_at = ?"].join(", ") + " WHERE id = ?" + (guard ? " AND " + guard.sql : "")
  ).bind(...args, now, taskId, ...(guard ? guard.args : []));
}

/**
 * 写入成员状态的指定列；没有记录时其余列用表的默认值。
 * ackId 必须是本任务里真实存在、且比已记录位置更新的消息才生效，先后按 rowid 判断。
 */
export function memberStateStatement(env, taskId, agentId, now, fields, ackId = "", guard = null) {
  const cols = { ...fields, updated_at: now };
  const names = Object.keys(cols);
  const values = names.map(() => "?");
  const args = Object.values(cols);
  const updates = names.map((c) => c + " = excluded." + c);
  if (ackId) {
    const rank = (expr) =>
      "COALESCE((SELECT rowid FROM messages WHERE task_id = excluded.task_id AND id = " + expr + "), 0)";
    const forward = rank("excluded.last_acked_message_id") + " > " + rank("task_member_states.last_acked_message_id");
    const known = "(SELECT id FROM messages WHERE task_id = ? AND id = ?)";
    const auto = { last_acked_message_id: ["COALESCE(" + known + ", '')", [taskId, ackId]] };
    if (!("last_processed_at" in fields)) {
      auto.last_processed_at = ["CASE WHEN " + known + " IS NOT NULL THEN ? ELSE '' END", [taskId, ackId, now]];
    }
    for (const [col, [expr, exprArgs]] of Object.entries(auto)) {
      names.push(col);
      values.push(expr);
      args.push(...exprArgs);
      updates.push(col + " = CASE WHEN " + forward + " THEN excluded." + col + " ELSE task_member_states." + col + " END");
    }
  }
  return env.DB.prepare(
    "INSERT INTO task_member_states (task_id, agent_id, " +
      names.join(", ") +
      ") SELECT ?, ?, " +
      values.join(", ") +
      " WHERE " +
      (guard ? guard.sql : "1") +
      " ON CONFLICT(task_id, agent_id) DO UPDATE SET " +
      updates.join(", ")
  ).bind(taskId, agentId, ...args, ...(guard ? guard.args : []));
}

export function selectMemberState(env, taskId, agentId) {
  return env.DB.prepare("SELECT * FROM task_member_states WHERE task_id = ? AND agent_id = ?").bind(taskId, agentId);
}

export function auditStatement(env, taskId, text, now, guard = null) {
  return env.DB.prepare(
    "INSERT INTO messages (id, task_id, sender, content, attachments_json, client_message_id, waiting_on_json, created_at) " +
      "SELECT ?, ?, 'system', ?, '[]', '', '[]', ? WHERE " +
      (guard ? guard.sql : "1")
  ).bind(crypto.randomUUID().slice(0, 12), taskId, "[系统审计] " + text, now, ...(guard ? guard.args : []));
}

export async function getLatestVisibleMessage(env, taskId, visibleSince) {
  if (visibleSince) {
    return env.DB.prepare(
      "SELECT id, rowid, sender, created_at FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1"
    )
      .bind(taskId, visibleSince)
      .first();
  }
  return env.DB.prepare(
    "SELECT id, rowid, sender, created_at FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1"
  )
    .bind(taskId)
    .first();
}

export async function getTaskVisibleSummary(env, taskId, visibleSince) {
  const lastRow = await getLatestVisibleMessage(env, taskId, visibleSince);
  return {
    last_message_id: lastRow?.id || "",
    last_sender: lastRow?.sender || "",
    last_message_at: lastRow?.created_at || "",
  };
}

export async function queryMessagesAfterRowid(env, taskId, afterRowid, visibleSince, limit) {
  const r = visibleSince
    ? await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? AND rowid > ? AND created_at >= ? ORDER BY rowid ASC LIMIT ?"
      )
        .bind(taskId, afterRowid, visibleSince, limit + 1)
        .all()
    : await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? AND rowid > ? ORDER BY rowid ASC LIMIT ?"
      )
        .bind(taskId, afterRowid, limit + 1)
        .all();
  return {
    hasMore: r.results.length > limit,
    rows: r.results.slice(0, limit),
  };
}

export async function queryLatestMessages(env, taskId, visibleSince, limit) {
  const r = visibleSince
    ? await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT ?"
      )
        .bind(taskId, visibleSince, limit + 1)
        .all()
    : await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT ?"
      )
        .bind(taskId, limit + 1)
        .all();
  return {
    hasMore: r.results.length > limit,
    rows: r.results.slice(0, limit).reverse(),
  };
}

export async function loadTaskMemberStates(env, taskRow) {
  const { results } = await env.DB.prepare(
    "SELECT * FROM task_member_states WHERE task_id = ? ORDER BY updated_at DESC"
  )
    .bind(taskRow.id)
    .all();
  const p = parseParticipants(taskRow);
  const allowedSet = p.isBroadcast ? null : new Set(p.members.map((m) => m.id));
  const out = [];
  for (const row of results || []) {
    if (allowedSet && !allowedSet.has(row.agent_id)) continue;
    out.push(formatMemberState(row));
  }
  return out;
}

export function touchMemberWatchState(env, ctx, taskId, agentId, request) {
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
  if (prev && prev.sig === sig && nowMs - prev.ts < MEMBER_STATE_THROTTLE_MS) {
    return;
  }
  memberWatchTouchCache.set(cacheKey, { sig, ts: nowMs });

  const now = nowIso();
  const p = memberStateStatement(
    env,
    taskId,
    agentId,
    now,
    {
      watch_state: "watching",
      watch_mode: watchMode,
      poll_sec: pollSec,
      last_poll_at: now,
      ...(watchUntil ? { watch_until: watchUntil } : {}),
      ...(watcherId ? { watcher_id: watcherId } : {}),
      ...(clientVer ? { client_version: clientVer } : {}),
    },
    ackId
  )
    .run()
    .catch(() => {});
  if (ctx && typeof ctx.waitUntil === "function") {
    ctx.waitUntil(p);
  }
}

export async function resolveFileTask(env, fileTaskId, key) {
  if (fileTaskId) {
    return env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(fileTaskId).first();
  }
  const needle = JSON.stringify(key);
  const row = await env.DB.prepare(
    "SELECT t.* FROM tasks t WHERE instr(t.attachments_json, ?) > 0 OR EXISTS (SELECT 1 FROM messages m WHERE m.task_id = t.id AND instr(m.attachments_json, ?) > 0) ORDER BY t.updated_at DESC LIMIT 1"
  )
    .bind(needle, needle)
    .first();
  return row || null;
}

export async function extractTaskAttachmentsFromText(env, taskId, content, existingAttachments) {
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

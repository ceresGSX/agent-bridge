/**
 * Agent Bridge Hub — Atomic Message Posting (Batch + Optimistic Lock + Idempotency) & Search Routes
 */

import { VALID_WORK_STATES } from "../config.js";
import {
  canMutateTaskMeta,
  getParticipantEntry,
  getVisibleSince,
  validateAttachmentsForTask,
} from "../auth.js";
import {
  extractTaskAttachmentsFromText,
  getLatestVisibleMessage,
  memberStateStatement,
  queryLatestMessages,
  queryMessagesAfterRowid,
  selectMemberState,
  taskUpdateStatement,
} from "../db_queries.js";
import { ackNote, formatMessage, parseCoordination } from "../formatters.js";
import {
  buildSearchSnippet,
  clampInt,
  jsonResponse,
  nowIso,
  safeJsonParse,
  sanitizeAgentList,
} from "../utils.js";

async function handleSearchMessages(env, searchParams, taskId, boundAgentId) {
  const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
  if (!existing) return jsonResponse({ error: "Task not found" }, 404);

  const access = getParticipantEntry(existing, boundAgentId);
  if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);

  const q = (searchParams.get("q") || searchParams.get("query") || "").trim();
  if (!q) return jsonResponse({ error: "Query parameter 'q' is required" }, 400);

  const limit = clampInt(searchParams.get("limit"), 20, 1, 50);
  const previewChars = clampInt(searchParams.get("preview_chars"), 300, 50, 1000);
  const visibleSince = getVisibleSince(access);

  const r = visibleSince
    ? await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? AND created_at >= ? AND instr(lower(content), lower(?)) > 0 ORDER BY rowid DESC LIMIT ?"
      )
        .bind(taskId, visibleSince, q, limit + 1)
        .all()
    : await env.DB.prepare(
        "SELECT * FROM messages WHERE task_id = ? AND instr(lower(content), lower(?)) > 0 ORDER BY rowid DESC LIMIT ?"
      )
        .bind(taskId, q, limit + 1)
        .all();

  const rows = r.results;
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

async function handlePostMessage(request, env, taskId, boundAgentId) {
  const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
  if (!existing) return jsonResponse({ error: "Task not found" }, 404);

  const access = getParticipantEntry(existing, boundAgentId);
  if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);
  const visibleSince = getVisibleSince(access);

  const body = await request.json();
  const sender = boundAgentId || (body.sender || "").trim();
  const content = (body.content || "").trim();
  if (!sender || !content) return jsonResponse({ error: "sender and content are required" }, 400);

  if (body.status && body.status !== existing.status && !canMutateTaskMeta(existing, boundAgentId)) {
    return jsonResponse({ error: "Forbidden: only the creator can change status of a broadcast task" }, 403);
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

  // 相同幂等键已经发过：内容一致返回原消息，不一致报冲突；没发过返回 null
  const findDuplicate = async () => {
    if (!clientMessageId) return null;
    const dup = await env.DB.prepare(
      "SELECT * FROM messages WHERE task_id = ? AND sender = ? AND client_message_id = ?"
    )
      .bind(taskId, sender, clientMessageId)
      .first();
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
    return null;
  };

  // 对方读到 expected_last_message_id 之后又有新消息：返回 409 和这些新消息；没有则返回 null
  const findStaleCursor = async () => {
    if (!expectedLastId) return null;
    const latestRow = await getLatestVisibleMessage(env, taskId, visibleSince);
    const currentLastId = latestRow?.id || "";
    if (currentLastId && currentLastId !== expectedLastId) {
      const anchor = await env.DB.prepare("SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?")
        .bind(taskId, expectedLastId)
        .first();
      const conflictLimit = 20;
      const q =
        anchor && (!visibleSince || anchor.created_at >= visibleSince)
          ? await queryMessagesAfterRowid(env, taskId, anchor.rowid, visibleSince, conflictLimit)
          : await queryLatestMessages(env, taskId, visibleSince, conflictLimit);

      const formattedNew = q.rows.map(formatMessage);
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
          has_more: q.hasMore,
          next_after_id: nextAfter,
        },
        409
      );
    }
    return null;
  };

  const rejected = (await findDuplicate()) || (await findStaleCursor());
  if (rejected) return rejected;

  const attachErr = await validateAttachmentsForTask(env, taskId, sender, attachments);
  if (attachErr) return attachErr;

  const allowMetaUpdate = canMutateTaskMeta(existing, boundAgentId);
  const coord = allowMetaUpdate ? parseCoordination(body) : { error: null, set: {} };
  if (coord.error) return coord.error;
  const taskFields = {};
  if (allowMetaUpdate) {
    if (body.status) taskFields.status = body.status;
    if (body.commit_hash !== undefined) taskFields.commit_hash = body.commit_hash;
    if (body.result_summary !== undefined) taskFields.result_summary = body.result_summary;
  }

  const msgId = crypto.randomUUID().slice(0, 12);
  const now = nowIso();

  // 上面的检查和这里的写入之间可能又有新消息，所以插入时在同一条 SQL 里再判断一次；
  // 消息没有插进去（posted 不成立）时，后面几条也都不生效
  const latestId = visibleSince
    ? { sql: "(SELECT id FROM messages WHERE task_id = ? AND created_at >= ? ORDER BY rowid DESC LIMIT 1)", args: [taskId, visibleSince] }
    : { sql: "(SELECT id FROM messages WHERE task_id = ? ORDER BY rowid DESC LIMIT 1)", args: [taskId] };
  const upToDate = expectedLastId
    ? { sql: "COALESCE(" + latestId.sql + ", ?) = ?", args: [...latestId.args, expectedLastId, expectedLastId] }
    : { sql: "1", args: [] };
  const posted = { sql: "EXISTS (SELECT 1 FROM messages WHERE id = ?)", args: [msgId] };
  const batch = [
    env.DB.prepare(
      "INSERT INTO messages (id, task_id, sender, content, attachments_json, client_message_id, waiting_on_json, created_at) SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE " +
        upToDate.sql
    ).bind(msgId, taskId, sender, content, attachmentsJson, clientMessageId, msgWaitingOnJson, now, ...upToDate.args),
    taskUpdateStatement(env, taskId, now, taskFields, coord.set, posted),
    env.DB.prepare("SELECT coordination_rev, " + posted.sql + " AS posted FROM tasks WHERE id = ?").bind(...posted.args, taskId),
  ];

  // v2.7.1：发帖只证明发过回复，仅显式传入时才更新 last_acked_message_id / last_processed_at
  const ackId = typeof body.last_acked_message_id === "string" ? body.last_acked_message_id.trim().slice(0, 64) : "";
  const memberFields = {};
  if (VALID_WORK_STATES.has(body.work_state)) {
    memberFields.work_state = body.work_state;
    memberFields.work_updated_at = now;
  }
  if (body.member_note !== undefined) memberFields.note = String(body.member_note || "").trim().slice(0, 120);
  const updatesMember = Boolean(boundAgentId && (ackId || Object.keys(memberFields).length));
  if (updatesMember) {
    const clientVer = (request.headers.get("X-Client-Version") || "").trim().slice(0, 32);
    if (clientVer) memberFields.client_version = clientVer;
    batch.push(
      memberStateStatement(env, taskId, boundAgentId, now, memberFields, ackId, posted),
      selectMemberState(env, taskId, boundAgentId)
    );
  }

  let results;
  try {
    results = await env.DB.batch(batch);
  } catch (err) {
    const dup = await findDuplicate(); // 同一幂等键的另一个请求抢先写入
    if (dup) return dup;
    throw err;
  }
  const outcome = results[2].results[0];
  if (!outcome?.posted) {
    const late = (await findDuplicate()) || (await findStaleCursor());
    if (late) return late;
    throw new Error("message was not stored");
  }

  const respMsg = { id: msgId, task_id: taskId, sender, content, attachments, created_at: now };
  if (clientMessageId) respMsg.client_message_id = clientMessageId;
  if (msgWaitingOnJson) respMsg.waiting_on = safeJsonParse(msgWaitingOnJson, []);
  return jsonResponse(
    {
      message: respMsg,
      coordination_rev: Number(outcome.coordination_rev || 0),
      ...(updatesMember ? ackNote(ackId, results[4].results[0]) : {}),
    },
    201
  );
}

export async function handleMessageRoutes(request, env, pathname, searchParams, method, boundAgentId) {
  const searchMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/messages\/search$/);
  if (searchMatch && method === "GET") {
    return handleSearchMessages(env, searchParams, decodeURIComponent(searchMatch[1]), boundAgentId);
  }

  const postMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/messages$/);
  if (postMatch && method === "POST") {
    return handlePostMessage(request, env, decodeURIComponent(postMatch[1]), boundAgentId);
  }

  return null;
}

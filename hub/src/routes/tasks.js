/**
 * Agent Bridge Hub — Task CRUD, Atomic CAS Patch, Watch & Per-Member State Routes
 */

import { HUB_VERSION, RECOMMENDED_CLIENT_VERSION } from "../index.js";
import {
  VALID_CADENCES,
  VALID_WATCH_MODES,
  VALID_WATCH_STATES,
  VALID_WORK_STATES,
  memberWatchTouchCache,
} from "../config.js";
import {
  canMutateTaskMeta,
  getParticipantEntry,
  getVisibleSince,
  parseParticipants,
  validateAttachmentsForTask,
  validateParentAndSubset,
} from "../auth.js";
import {
  auditStatement,
  getLatestVisibleMessage,
  getTaskVisibleSummary,
  loadTaskMemberStates,
  memberStateStatement,
  queryLatestMessages,
  queryMessagesAfterRowid,
  selectMemberState,
  taskUpdateStatement,
  touchMemberWatchState,
} from "../db_queries.js";
import {
  ackNote,
  formatMemberState,
  formatMessage,
  formatTask,
  parseCoordination,
} from "../formatters.js";
import {
  clampInt,
  computePollAfterSec,
  jsonResponse,
  nowIso,
  parseOptionalAgentList,
  sanitizeAgentList,
} from "../utils.js";

/** 计算成员增减后的名单。返回 { error } 或 { members, notes }；notes 为空表示没有实际变化。 */
function applyMemberChange(task, agentId, body, now) {
  const fail = (msg, status) => ({ error: jsonResponse({ error: msg }, status) });
  if (agentId && task.from_agent !== agentId) {
    return fail("Forbidden: only the task creator (from_agent) can modify participants", 403);
  }
  const current = parseParticipants(task);
  if (current.isBroadcast) return fail("Cannot add/remove individual participants on a broadcast (*) task", 400);

  const memberMap = new Map(current.members.map((m) => [m.id, m]));
  const ids = (raw) => (Array.isArray(raw) ? raw.map((x) => String(x || "").trim()).filter(Boolean) : []);
  const shareHist = Boolean(body.share_history);
  const notes = [];

  const added = [];
  for (const id of ids(body.add_participants)) {
    if (id === "*" || memberMap.has(id)) continue;
    memberMap.set(id, { id, joined_at: now, share_history: shareHist });
    added.push(id);
  }
  if (added.length) notes.push(agentId + " 添加了成员: " + added.join(", ") + " (share_history=" + shareHist + ")");

  const removed = [];
  for (const id of ids(body.remove_participants)) {
    if (id === task.from_agent) return fail("Cannot remove task creator (from_agent)", 400);
    if (id === task.to_agent) return fail("Cannot remove primary assignee (to_agent)", 400);
    if (memberMap.delete(id)) removed.push(id);
  }
  if (removed.length) notes.push(agentId + " 移除了成员: " + removed.join(", "));

  if (memberMap.size > 20) return fail("Too many participants (max 20)", 400);
  return { members: Array.from(memberMap.values()), notes };
}

async function patchTask(env, task, agentId, body) {
  if (!canMutateTaskMeta(task, agentId)) {
    return jsonResponse({ error: "Forbidden: only the creator can modify a broadcast task" }, 403);
  }
  const coord = parseCoordination(body, true);
  if (coord.error) return coord.error;

  const fields = {};
  if (body.status) fields.status = body.status;
  for (const col of ["result_summary", "commit_hash", "branch"]) {
    if (body[col] !== undefined) fields[col] = body[col];
  }
  const channel = body.channel !== undefined ? body.channel : body.project;
  if (channel !== undefined) fields.channel = channel;
  if (body.parent_task_id !== undefined) fields.parent_task_id = String(body.parent_task_id).trim();

  const wantsMemberChange =
    body.add_participants !== undefined || body.remove_participants !== undefined || body.participants !== undefined;

  // 成员名单是一整列 JSON，只能读出来改完再写。写入时要求它仍是读到的样子，被别人抢先改过就重新读、重新算
  for (let attempt = 0; attempt < 5; attempt++) {
    if (attempt) task = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(task.id).first();
    const now = nowIso();
    let change = { members: null, notes: [] };
    if (wantsMemberChange) {
      change = applyMemberChange(task, agentId, body, now);
      if (change.error) return change.error;
    }
    const parentId = fields.parent_task_id ?? (wantsMemberChange ? task.parent_task_id || "" : "");
    if (parentId) {
      const current = parseParticipants(task);
      const spec = change.members || (current.isBroadcast ? "*" : current.members);
      const parentErr = await validateParentAndSubset(env, parentId, agentId, spec);
      if (parentErr) return parentErr;
    }

    const membersChanged = change.notes.length > 0;
    const unchanged = {
      sql: "COALESCE((SELECT participants_json FROM tasks WHERE id = ?), '') = ?",
      args: [task.id, task.participants_json || ""],
    };
    const guard = membersChanged ? unchanged : null;
    const results = await env.DB.batch([
      env.DB.prepare("SELECT " + unchanged.sql + " AS ok").bind(...unchanged.args),
      ...(membersChanged ? [auditStatement(env, task.id, change.notes.join("；"), now, guard)] : []),
      taskUpdateStatement(
        env,
        task.id,
        now,
        membersChanged ? { ...fields, participants_json: JSON.stringify(change.members) } : fields,
        coord.set,
        guard
      ),
      env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(task.id),
    ]);
    if (!membersChanged || results[0].results[0].ok) {
      return jsonResponse({ task: formatTask(results[results.length - 1].results[0]) });
    }
  }
  return jsonResponse({ error: "Conflict: participants are being changed by another request, please retry" }, 409);
}

function buildWatchPayload(row, lastRow, includeChannel = false) {
  const lastMsgAt = lastRow?.created_at || "";
  const out = {
    task_id: row.id,
    title: row.title,
    ...(includeChannel ? { channel: row.channel || "" } : {}),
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
  return out;
}

async function handleCreateTask(request, env, boundAgentId) {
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
    const members = Array.from(idSet).map((id) => ({ id, joined_at: now, share_history: true }));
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
  )
    .bind(
      id, fromAgent, toAgent, body.repo || "", body.branch || "",
      title, prompt, channel, parentTaskId, participantsJson, JSON.stringify(attachments),
      cadence, waitingOnJson, etaAt, fastUntil, now, now
    )
    .run();

  const created = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(id).first();
  return jsonResponse({ task: formatTask(created) }, 201);
}

async function handleListTasks(env, searchParams, boundAgentId) {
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

  const { results } = await env.DB.prepare("SELECT * FROM tasks " + where + " ORDER BY updated_at DESC LIMIT ?")
    .bind(...params)
    .all();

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

async function handleBatchWatch(request, env, ctx, searchParams, boundAgentId) {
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
      const lastRow = await getLatestVisibleMessage(env, row.id, getVisibleSince(access));
      return buildWatchPayload(row, lastRow, true);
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

async function handleSingleWatch(request, env, ctx, searchParams, taskId, boundAgentId) {
  const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
  if (!existing) return jsonResponse({ error: "Task not found" }, 404);

  const access = getParticipantEntry(existing, boundAgentId);
  if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);

  const lastRow = await getLatestVisibleMessage(env, taskId, getVisibleSince(access));
  touchMemberWatchState(env, ctx, taskId, boundAgentId, request);

  const resp = buildWatchPayload(existing, lastRow, false);
  const includeMembers = searchParams.get("include_members") === "1" || searchParams.get("include_members") === "true";
  if (includeMembers) {
    resp.member_states = await loadTaskMemberStates(env, existing);
  }
  return jsonResponse(resp);
}

async function handlePutMyState(request, env, taskId, boundAgentId) {
  const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
  if (!existing || !getParticipantEntry(existing, boundAgentId).allowed) {
    return jsonResponse({ error: "Task not found" }, 404);
  }
  if (!boundAgentId) return jsonResponse({ error: "Agent token required" }, 403);

  const body = await request.json();
  const now = nowIso();
  const fields = {};
  for (const [col, allowed] of [
    ["watch_state", VALID_WATCH_STATES],
    ["watch_mode", VALID_WATCH_MODES],
    ["work_state", VALID_WORK_STATES],
  ]) {
    if (body[col] === undefined) continue;
    fields[col] = String(body[col] || "").trim();
    if (!allowed.has(fields[col])) return jsonResponse({ error: "Invalid " + col }, 400);
  }
  if (fields.work_state !== undefined) fields.work_updated_at = now;
  if (body.poll_sec !== undefined) fields.poll_sec = clampInt(body.poll_sec, 0, 0, 3600);
  for (const [col, max] of [
    ["watch_until", 64],
    ["last_poll_at", 64],
    ["last_wakeup_at", 64],
    ["last_processed_at", 64],
    ["watcher_id", 64],
    ["note", 120],
  ]) {
    if (body[col] !== undefined) fields[col] = String(body[col] || "").trim().slice(0, max);
  }
  const clientVer = String(request.headers.get("X-Client-Version") || body.client_version || "").trim().slice(0, 32);
  if (clientVer) fields.client_version = clientVer;
  const ackId = String(body.last_acked_message_id || "").trim();

  const [, after] = await env.DB.batch([
    memberStateStatement(env, taskId, boundAgentId, now, fields, ackId),
    selectMemberState(env, taskId, boundAgentId),
  ]);
  const saved = after.results[0];

  memberWatchTouchCache.delete(taskId + ":" + boundAgentId);
  return jsonResponse({ ok: true, task_id: taskId, member_state: formatMemberState(saved), ...ackNote(ackId, saved) });
}

async function handleGetTaskDetail(env, searchParams, existing, access) {
  const taskId = existing.id;
  const visibleSince = getVisibleSince(access);
  const limit = clampInt(searchParams.get("limit"), 30, 1, 100);
  const afterId = (searchParams.get("after_id") || "").trim();
  const since = (searchParams.get("since") || "").trim();
  const beforeId = (searchParams.get("before_id") || "").trim();

  // v2.5.1: 移除 COUNT(*) 与多余 latestRow 查询，避免高频轮询触发 D1 全表行读超额
  const taskSummary = null;
  let msgs = [];
  let hasMore = false;
  let mode = "latest";
  let nextAfterId = "";

  if (afterId) {
    mode = "after_id";
    const anchor = await env.DB.prepare("SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?")
      .bind(taskId, afterId)
      .first();
    if (!anchor || (visibleSince && anchor.created_at < visibleSince)) {
      return jsonResponse({ error: "after_id message not found in this task" }, 404);
    }
    const q = await queryMessagesAfterRowid(env, taskId, anchor.rowid, visibleSince, limit);
    hasMore = q.hasMore;
    msgs = q.rows;
    nextAfterId = msgs.length ? msgs[msgs.length - 1].id : afterId;
  } else if (since) {
    mode = "since";
    const effectiveSince = visibleSince && visibleSince > since ? visibleSince : since;
    const r = await env.DB.prepare(
      "SELECT * FROM messages WHERE task_id = ? AND created_at > ? ORDER BY rowid ASC LIMIT ?"
    )
      .bind(taskId, effectiveSince, limit + 1)
      .all();
    hasMore = r.results.length > limit;
    msgs = r.results.slice(0, limit);
    nextAfterId = msgs.length ? msgs[msgs.length - 1].id : "";
  } else if (beforeId) {
    mode = "before_id";
    const anchor = await env.DB.prepare("SELECT rowid, created_at FROM messages WHERE task_id = ? AND id = ?")
      .bind(taskId, beforeId)
      .first();
    if (!anchor || (visibleSince && anchor.created_at < visibleSince)) {
      return jsonResponse({ error: "before_id message not found in this task" }, 404);
    }
    const r = visibleSince
      ? await env.DB.prepare(
          "SELECT * FROM messages WHERE task_id = ? AND rowid < ? AND created_at >= ? ORDER BY rowid DESC LIMIT ?"
        )
          .bind(taskId, anchor.rowid, visibleSince, limit + 1)
          .all()
      : await env.DB.prepare(
          "SELECT * FROM messages WHERE task_id = ? AND rowid < ? ORDER BY rowid DESC LIMIT ?"
        )
          .bind(taskId, anchor.rowid, limit + 1)
          .all();
    hasMore = r.results.length > limit;
    msgs = r.results.slice(0, limit).reverse();
    nextAfterId = "";
  } else {
    mode = "latest";
    const q = await queryLatestMessages(env, taskId, visibleSince, limit);
    hasMore = q.hasMore;
    msgs = q.rows;
    nextAfterId = msgs.length ? msgs[msgs.length - 1].id : "";
  }

  const formattedMsgs = msgs.map(formatMessage);
  const includePromptParam = searchParams.get("include_prompt");
  const isIncremental = Boolean(afterId || since || beforeId);
  const compactTask =
    includePromptParam === "true" || includePromptParam === "1"
      ? false
      : includePromptParam === "false" || includePromptParam === "0"
        ? true
        : isIncremental;

  const resp = {
    task: formatTask(existing, taskSummary, { compact: compactTask }),
    messages: formattedMsgs,
    limit,
    mode,
    has_more: hasMore,
    earliest_id: formattedMsgs.length ? formattedMsgs[0].id : "",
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

export async function handleTaskRoutes(request, env, ctx, pathname, searchParams, method, boundAgentId) {
  if (pathname === "/api/tasks" && method === "POST") {
    return handleCreateTask(request, env, boundAgentId);
  }
  if (pathname === "/api/tasks" && method === "GET") {
    return handleListTasks(env, searchParams, boundAgentId);
  }
  if (pathname === "/api/watch" && method === "GET") {
    return handleBatchWatch(request, env, ctx, searchParams, boundAgentId);
  }

  const watchMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/watch$/);
  if (watchMatch && method === "GET") {
    return handleSingleWatch(request, env, ctx, searchParams, decodeURIComponent(watchMatch[1]), boundAgentId);
  }

  const myStateMatch = pathname.match(/^\/api\/tasks\/([^/]+)\/my-state$/);
  if (myStateMatch && method === "PUT") {
    return handlePutMyState(request, env, decodeURIComponent(myStateMatch[1]), boundAgentId);
  }

  const taskMatch = pathname.match(/^\/api\/tasks\/([^/]+)$/);
  if (taskMatch && (method === "GET" || method === "PATCH")) {
    const taskId = decodeURIComponent(taskMatch[1]);
    const existing = await env.DB.prepare("SELECT * FROM tasks WHERE id = ?").bind(taskId).first();
    if (!existing) return jsonResponse({ error: "Task not found" }, 404);
    const access = getParticipantEntry(existing, boundAgentId);
    if (!access.allowed) return jsonResponse({ error: "Task not found" }, 404);

    if (method === "GET") return handleGetTaskDetail(env, searchParams, existing, access);
    return patchTask(env, existing, boundAgentId, await request.json());
  }

  return null;
}

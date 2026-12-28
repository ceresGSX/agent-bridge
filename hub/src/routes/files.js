/**
 * Agent Bridge Hub — R2 File Listing, Upload (SHA-256 + No-Overwrite), Download & Audited Delete
 */

import { getParticipantEntry, getVisibleSince, isGroupTask } from "../auth.js";
import { auditStatement, resolveFileTask } from "../db_queries.js";
import { bufToHex, clampInt, isValidSha256Hex, jsonResponse, nowIso } from "../utils.js";

async function handleListFiles(env, searchParams, boundAgentId) {
  const filterTaskId = (searchParams.get("task_id") || "").trim();
  const limit = clampInt(searchParams.get("limit"), 500, 1, 2000);

  const { results: allTasks } = await env.DB.prepare(
    "SELECT id, title, channel, from_agent, to_agent, participants_json, created_at FROM tasks"
  ).all();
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
    const listOpts = { limit: 500, include: ["customMetadata", "httpMetadata"] };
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

    const allowed = fileTaskId
      ? allowedTasks.has(fileTaskId)
      : !boundAgentId || uploadedBy === boundAgentId;
    if (!allowed) continue;
    if (filterTaskId && fileTaskId !== filterTaskId) continue;

    const entry = fileTaskId ? allowedTasks.get(fileTaskId) : null;
    const tInfo = entry ? entry.task : null;
    const visibleSince = entry ? entry.visibleSince : "";
    const uploadedIso = obj.uploaded ? new Date(obj.uploaded).toISOString() : meta.uploadedAt || "";
    if (visibleSince && uploadedIso && uploadedIso < visibleSince) continue;

    const expiresAt = uploadedIso ? new Date(Date.parse(uploadedIso) + 259200 * 1000).toISOString() : "";
    const sha256 = bufToHex(obj.checksums?.sha256) || meta.serverSha256 || "";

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

async function putObjectNoOverwrite(env, key, body, opts) {
  const obj = await env.FILES.put(key, body, {
    onlyIf: { etagDoesNotMatch: "*" },
    ...opts,
  });
  if (!obj) {
    return { obj: null, conflict: jsonResponse({ error: "Conflict: file key already exists (overwrite forbidden)" }, 409) };
  }
  return { obj, conflict: null };
}

async function handlePutFile(request, env, searchParams, key, boundAgentId) {
  const contentType = request.headers.get("Content-Type") || "application/octet-stream";
  const uploadedBy = boundAgentId || request.headers.get("X-Uploaded-By") || "unknown";
  let taskId = (request.headers.get("X-Task-Id") || searchParams.get("task_id") || "").trim();
  let taskIdSource = taskId ? "explicit" : "";
  const keyTaskMatch = key.match(/^tasks\/([^/]+)\//);
  const keyPrefixTaskId = keyTaskMatch ? keyTaskMatch[1].trim() : "";

  if (taskId && keyPrefixTaskId && taskId !== keyPrefixTaskId) {
    return jsonResponse({ error: "Forbidden: key task prefix does not match X-Task-Id" }, 403);
  }
  if (taskId && !keyPrefixTaskId) {
    return jsonResponse({ error: "Invalid file key: key must start with tasks/<task_id>/ when X-Task-Id is set" }, 400);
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

  if (await env.FILES.head(key)) {
    return jsonResponse({ error: "Conflict: file key already exists (overwrite forbidden)" }, 409);
  }

  const declaredSha256 = (request.headers.get("X-Content-Sha256") || "").trim().toLowerCase();
  if (declaredSha256 && !isValidSha256Hex(declaredSha256)) {
    return jsonResponse({ error: "Invalid X-Content-Sha256 header (must be 64 hex chars)" }, 400);
  }

  const contentLength = parseInt(request.headers.get("Content-Length") || "0", 10) || 0;
  const baseMeta = { uploadedBy, taskId, uploadedAt: nowIso() };
  let obj;
  let verifiedSha256 = "";
  let sha256Verified = false;

  if (declaredSha256) {
    try {
      const res = await putObjectNoOverwrite(env, key, request.body, {
        sha256: declaredSha256,
        httpMetadata: { contentType },
        customMetadata: { ...baseMeta, serverSha256: declaredSha256 },
      });
      if (res.conflict) return res.conflict;
      obj = res.obj;
      verifiedSha256 = bufToHex(obj.checksums?.sha256) || declaredSha256;
      sha256Verified = true;
    } catch (err) {
      return jsonResponse({ error: "Checksum mismatch or upload aborted", detail: String(err) }, 400);
    }
  } else if (contentLength > 0 && contentLength <= 20 * 1024 * 1024) {
    const buf = await request.arrayBuffer();
    const digest = await crypto.subtle.digest("SHA-256", buf);
    verifiedSha256 = bufToHex(digest);
    sha256Verified = true;
    const res = await putObjectNoOverwrite(env, key, buf, {
      sha256: verifiedSha256,
      httpMetadata: { contentType },
      customMetadata: { ...baseMeta, serverSha256: verifiedSha256 },
    });
    if (res.conflict) return res.conflict;
    obj = res.obj;
  } else {
    const res = await putObjectNoOverwrite(env, key, request.body, {
      httpMetadata: { contentType },
      customMetadata: baseMeta,
    });
    if (res.conflict) return res.conflict;
    obj = res.obj;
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
    resp.warning =
      "文件未绑定 task_id，目前仅上传者本人可读；请将此 key 写入 reply_task/send_task 的 attachments 参数，或上传时传入 task_id。";
  }
  return jsonResponse(resp);
}

async function handleGetFile(env, key, boundAgentId) {
  const obj = await env.FILES.get(key);
  if (!obj) return jsonResponse({ error: "File not found" }, 404);

  const meta = obj.customMetadata || {};
  const fileTaskId = (meta.taskId || "").trim();
  const uploadedBy = (meta.uploadedBy || "").trim();
  let groupFile = false;

  const task = await resolveFileTask(env, fileTaskId, key);
  if (task) {
    const access = getParticipantEntry(task, boundAgentId);
    if (!access.allowed) return jsonResponse({ error: "File not found" }, 404);
    const visibleSince = getVisibleSince(access);
    const uploadedIso = obj.uploaded ? new Date(obj.uploaded).toISOString() : meta.uploadedAt || "";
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
  const serverSha = bufToHex(obj.checksums?.sha256) || meta.serverSha256 || "";
  if (serverSha) headers.set("X-Content-Sha256", serverSha);

  return new Response(obj.body, { headers });
}

async function handleDeleteFile(env, searchParams, key, boundAgentId) {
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
    await auditStatement(env, task.id, (boundAgentId || "system") + " 删除了 R2 文件: " + key, nowIso()).run();
    audited = true;
  }

  return jsonResponse({ ok: true, deleted: key, audited });
}

export async function handleFileRoutes(request, env, pathname, searchParams, method, boundAgentId) {
  if (pathname === "/api/files" && method === "GET") {
    if (!env.FILES) return jsonResponse({ error: "R2 bucket is not bound yet." }, 503);
    return handleListFiles(env, searchParams, boundAgentId);
  }

  if (pathname.startsWith("/api/files/")) {
    if (!env.FILES) return jsonResponse({ error: "R2 bucket is not bound yet." }, 503);
    const key = decodeURIComponent(pathname.slice("/api/files/".length));
    if (!key || key.includes("..") || key.startsWith("/")) {
      return jsonResponse({ error: "Invalid file key" }, 400);
    }
    if (method === "PUT") return handlePutFile(request, env, searchParams, key, boundAgentId);
    if (method === "GET") return handleGetFile(env, key, boundAgentId);
    if (method === "DELETE") return handleDeleteFile(env, searchParams, key, boundAgentId);
  }

  return null;
}

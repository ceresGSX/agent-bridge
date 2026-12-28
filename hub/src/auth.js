/**
 * Agent Bridge Hub — Authentication, Participant ACL & Attachment Security
 */

import { jsonResponse, safeJsonParse } from "./utils.js";

export function timingSafeEqual(a, b) {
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

export function authenticate(request, env) {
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

export function parseParticipants(task) {
  const raw = (task.participants_json || "").trim();
  if (raw === "*" || (!raw && task.to_agent === "all")) {
    return { isBroadcast: true, members: [] };
  }
  if (raw) {
    const parsed = safeJsonParse(raw, null);
    if (parsed === "*") return { isBroadcast: true, members: [] };
    if (Array.isArray(parsed)) {
      const members = parsed
        .map((item) => {
          if (typeof item === "string") {
            return { id: item, joined_at: task.created_at || "", share_history: true };
          }
          return {
            id: String(item.id || ""),
            joined_at: String(item.joined_at || task.created_at || ""),
            share_history: item.share_history !== false,
          };
        })
        .filter((m) => m.id);
      return { isBroadcast: false, members };
    }
  }
  const ids = Array.from(new Set([task.from_agent, task.to_agent].filter(Boolean)));
  return {
    isBroadcast: false,
    members: ids.map((id) => ({ id, joined_at: task.created_at || "", share_history: true })),
  };
}

export function getParticipantEntry(task, agentId) {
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

export function getVisibleSince(access) {
  return !access.shareHistory && access.joinedAt ? access.joinedAt : "";
}

export function isGroupTask(task) {
  const p = parseParticipants(task);
  return p.isBroadcast || p.members.length > 2;
}

export function canMutateTaskMeta(task, agentId) {
  if (!agentId) return true;
  const p = parseParticipants(task);
  if (p.isBroadcast) return task.from_agent === agentId;
  return p.members.some((m) => m.id === agentId);
}

export async function validateParentAndSubset(env, parentTaskId, agentId, childParticipantsSpec) {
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

export async function validateAttachmentsForTask(env, taskId, sender, attachments) {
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

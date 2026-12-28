/**
 * Agent Bridge Hub — Protocol Enum Sets & In-Memory Throttle Caches
 */

export const VALID_CADENCES = new Set(["fast", "normal", "long_run", "paused"]);
export const VALID_WATCH_STATES = new Set(["watching", "off"]);
export const VALID_WATCH_MODES = new Set(["watcher", "scheduled", "manual"]);
export const VALID_WORK_STATES = new Set(["idle", "working", "waiting_human", "paused"]);

export const LAST_SEEN_THROTTLE_MS = 60_000;
export const MEMBER_STATE_THROTTLE_MS = 180_000; // 无变化时 3 分钟写一次，保护 D1 每日写入额度

export const lastSeenTouchCache = new Map();
export const memberWatchTouchCache = new Map();

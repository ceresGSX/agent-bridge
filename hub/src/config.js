/**
 * Agent Bridge Hub — Versions, Protocol Enum Sets & In-Memory Throttle Caches
 */

export const HUB_VERSION = "v2.12.0";
// 客户端升级时再把推荐版本改成新版本号，避免客户端还没发版就一直提醒更新
export const RECOMMENDED_CLIENT_VERSION = "v2.11.1";
// 可选：已签名发布的代码 commit。只提示客户端提前检查，客户端仍以本机公钥验签为准。
export const RELEASE_COMMIT = "";
export const MIN_CLIENT_VERSION = "v2.2.0";

export const VALID_CADENCES = new Set(["fast", "normal", "long_run", "paused"]);
export const VALID_WATCH_STATES = new Set(["watching", "off"]);
export const VALID_WATCH_MODES = new Set(["watcher", "scheduled", "manual"]);
export const VALID_WORK_STATES = new Set(["idle", "working", "waiting_human", "paused"]);

export const LAST_SEEN_THROTTLE_MS = 60_000;
export const MEMBER_STATE_THROTTLE_MS = 180_000; // 无变化时 3 分钟写一次，保护 D1 每日写入额度

export const lastSeenTouchCache = new Map();
export const memberWatchTouchCache = new Map();

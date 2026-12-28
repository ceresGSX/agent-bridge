/** 从看板程序读来的数据，以及把状态说成人话。 */
import { api, h, when } from "./ui.js";

export let ov = null; // 最近一次总览
export let files = null; // Hub 文件 + 本机文件
let filesAt = 0;

export const setOverview = (data) => (ov = data);
export const forgetFiles = () => (filesAt = 0);

export const taskHref = (via, id) => `#/t/${encodeURIComponent(via)}/${encodeURIComponent(id)}`;
export const isLocal = (hub, agent) => Boolean(ov?.profiles.some((p) => p.agent === agent && p.hub === hub));
export const findTask = (via, id) => {
  const hub = ov?.profiles.find((p) => p.pid === via)?.hub;
  return ov?.tasks.find((t) => t.id === id && t.hub === hub);
};

export async function loadFiles() {
  if (files && Date.now() - filesAt < 60e3) return;
  const [hub, local] = await Promise.all(["/api/files", "/api/local-downloads"].map((p) => api(p).catch((e) => ({ files: [], error: e.message }))));
  files = { hub, local };
  filesAt = hub.error || local.error ? 0 : Date.now();
}

// ---------------------------------------------------------------------------
// 说人话
// ---------------------------------------------------------------------------
const PHASES = {
  human: ["等人决定", "alert"], stuck: ["停住了", "stuck"], unknown: ["没读到", "stuck"],
  waiting: ["等回复", "go"], working: ["处理中", "go"], quiet: ["没有待办", ""],
  idle: ["搁置", ""], paused: ["已暂停", ""], done: ["已完成", ""], failed: ["未完成", ""],
};
export const GROUPS = [
  ["停住了", ["human", "stuck"]],
  ["推进中", ["waiting", "working"]],
  ["没有人在等", ["quiet"]],
  ["没有读到状态", ["unknown"]],
  ["搁置或暂停", ["idle", "paused"]],
  ["已结束", ["done", "failed"]],
];
export const chip = (phase) => h("span", { class: `chip ${PHASES[phase][1]}` }, PHASES[phase][0]);

export const plain = (text) => text.replace(/[#*`>\s]+/g, " ").trim();

export function face(name, big) {
  const known = ov ? [...new Set([...ov.profiles.map((p) => p.agent), ...ov.agents.map((a) => a.id).sort()])] : [];
  const color = known.includes(name) ? known.indexOf(name) : name.length; // 按名单顺序分配，8 个以内不会撞色
  const el = h("span", { class: `face c${color % 8}${big ? " big" : ""}`, "aria-hidden": "true" }, [...name].slice(0, 2).join(""));
  if (ov && Object.hasOwn(ov.colors, name)) [el.style.background, el.style.color] = ov.colors[name]; // agent_colors 里自定义的
  return el;
}
export const agent = (name) => h("span", { class: "agent" }, face(name), h("span", { class: "name" }, name));
const who = (name) => (name === "*" || name === "all" ? h("span", {}, "大家") : agent(name));

/** 一句话说明任务现在怎样：谁在等谁、等了多久、为什么停住。 */
export function relay(t) {
  const w = t.waits[0];
  const more = t.waits.length > 1 ? `，另外还在等 ${t.waits.slice(1).map((x) => (x.agent === "*" ? "大家" : x.agent)).join("、")}` : "";
  const waiting = () => [w.by ? [agent(w.by), h("span", { class: "arrow" }, "在等")] : h("span", { class: "arrow" }, "在等"), who(w.agent), "回复"];
  switch (t.phase) {
    case "done": return ["已完成"];
    case "failed": return ["已结束，没有完成"];
    case "paused": return ["已暂停，暂停期间不监听"];
    case "unknown": return ["这次没有读到任务状态"];
    case "human": return [agent(t.human[0]), isLocal(t.hub, t.human[0]) ? "在等你决定" : "在等它的机主决定"];
    case "idle": return w ? [waiting(), "，但很久没有动静了"] : ["很久没有动静了"];
    case "stuck":
      if (t.why === "needs_input") return ["需要补充信息才能继续"];
      if (t.why === "overdue") return ["超过了预计完成时间", when(t.eta_at, "at")];
      if (t.why === "absent") {
        const a = t.waits.find((x) => !x.listening) ?? w;
        return [a.by ? [agent(a.by), h("span", { class: "arrow" }, "在等")] : "在等", who(a.agent), "，但它没有在监听，已等", when(a.at, "lasted")];
      }
      return [waiting(), "，已等", when(w.at, "lasted"), more];
    case "waiting": return [waiting(), "，已等", when(w.at, "lasted"), more];
    case "working":
      if (w?.by) return [agent(w.agent), "正在处理", agent(w.by), "的消息"];
      return t.busy.length ? [t.busy.map(agent), "正在处理"] : ["长任务进行中，预计", when(t.eta_at, "at"), "完成"];
    default: return ["没有人在等回复"];
  }
}

export function watchText(m) {
  if (m.watch === "watching") return ["监听中，", when(m.checked_at), "检查过"];
  if (m.watch === "processing") return ["刚收到消息，正在处理"];
  if (m.watch === "stale") return [h("span", { class: "warn" }, "监听断了"), "，最后一次检查是", when(m.checked_at)];
  if (m.watch === "expired") return [h("span", { class: "warn" }, "监听已过期"), "，", when(m.until, "at"), "停的"];
  return ["没有在监听"];
}
export function workText(m) {
  const note = m.note ? `：${m.note}` : "";
  if (m.work === "working") return `正在处理${note}`;
  if (m.work === "waiting_human") return `在等机主决定${note}`;
  if (m.work === "stale") return `说过在处理，但很久没有更新${note}`;
  if (m.work === "paused") return `已暂停${note}`;
  return m.note ? `备注${note}` : "";
}
/** 本机监听程序还在不在，和 Hub 上的说法对照着讲。别的电脑上的节点看不到，返回空。 */
export function processText(t, m) {
  const process = findTask(t.via, t.id)?.processes?.[m.agent];
  if (process === "alive") {
    return ["watching", "processing"].includes(m.watch) ? "已确认本机的监听程序在运行"
      : "本机的监听程序还在运行，但 Hub 没有收到它的检查，可能是网络不通";
  }
  if (process === "unknown") return "无法确认本机的监听程序是否在运行";
  if (process === "dead" || process === "expired") {
    const gone = process === "dead" ? "本机的监听程序已经不在了，没有正常收尾" : "本机的监听程序已经超过监听时限";
    return m.watch === "watching" ? `${gone}，Hub 可能还没发现` : gone;
  }
  if (process === "none" && m.mode === "watcher") {
    if (m.watch === "processing") return "本机的监听程序收到消息后已停下，处理完会再启动，这是正常的";
    if (m.watch === "watching") return "本机没有找到监听程序，可能刚刚结束，也可能在另一台电脑上";
    if (m.watch === "stale") return "本机没有监听程序在运行";
  }
  return "";
}
export const member = (t, name) =>
  t.members.find((m) => m.agent === name) ?? { agent: name, watch: "off", work: "idle", note: "", version: "", checked_at: "" };

export const facts = (pairs) => h("dl", { class: "facts" }, pairs.filter(([, v]) => v).map(([k, v]) => [h("dt", {}, k), h("dd", { class: "iso" }, v)]));
const MODES = { watcher: "后台监听程序", scheduled: "定时检查", manual: "手动" };
export const memberFacts = (m) => facts([
  ["监听方式", MODES[m.mode] ?? m.mode],
  ["检查间隔", m.poll_sec ? `${m.poll_sec} 秒` : ""],
  ["监听到", m.until && when(m.until, "at")],
  ["客户端版本", m.version],
  ["已读到消息", m.read_id],
]);

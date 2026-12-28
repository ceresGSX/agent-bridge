/** 各页共用的小工具。所有内容都用 h() 生成节点，不拼 HTML 字符串。 */
import { renderMarkdown } from "./markdown.js";

export const $ = (id) => document.getElementById(id);

const opened = new Set(); // 展开着的 <details>，重画后保持展开

export function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === false || v === null) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(9).filter((x) => x !== null && x !== undefined && x !== false && x !== ""));
  if (tag === "details" && props["data-k"]) {
    el.open = opened.has(props["data-k"]);
    el.addEventListener("toggle", () => opened[el.open ? "add" : "delete"](props["data-k"]));
  }
  return el;
}

/** 换掉容器内容，尽量保住键盘焦点。 */
export function paint(box, ...kids) {
  const focused = box.contains(document.activeElement) ? document.activeElement.dataset.k : "";
  box.replaceChildren(...kids);
  if (focused) box.querySelector(`[data-k="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
}

const pad = (n) => String(n).padStart(2, "0");
export const clock = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const dayStart = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

export function dayName(d) {
  const days = Math.round((dayStart(new Date()) - dayStart(d)) / 86400e3);
  if (days === 0) return "今天";
  if (days === 1) return "昨天";
  return `${d.getFullYear() === new Date().getFullYear() ? "" : `${d.getFullYear()}年`}${d.getMonth() + 1}月${d.getDate()}日`;
}

function span(ms) {
  const min = Math.max(0, ms) / 60e3;
  if (min < 60) return `${Math.max(1, Math.floor(min))} 分钟`;
  if (min < 60 * 48) return `${Math.floor(min / 60)} 小时`;
  return `${Math.floor(min / 1440)} 天`;
}

const FORMATS = {
  ago: (d) => (Date.now() - d < 60e3 ? "刚刚" : Date.now() - d < 86400e3 ? `${span(Date.now() - d)}前` : `${dayName(d)} ${clock(d)}`),
  lasted: (d) => span(Date.now() - d),
  left: (d) => (d > Date.now() ? `${span(d - Date.now())}后过期` : "已过期，随时会删除"),
  at: (d) => `${dayName(d)} ${clock(d)}`,
  clock,
};

/** 相对时间会自己更新，不用整页重画。 */
export function when(iso, format = "ago") {
  const d = new Date(iso || NaN);
  if (Number.isNaN(d.getTime())) return h("span", {}, "时间不明");
  return h("time", { datetime: d.toISOString(), "data-f": format, title: d.toLocaleString("zh-CN") }, FORMATS[format](d));
}
export function refreshTimes() {
  for (const el of document.querySelectorAll("time[data-f]")) el.textContent = FORMATS[el.dataset.f](new Date(el.dateTime));
}

export function size(n) {
  for (const unit of ["B", "KB", "MB"]) {
    if (n < 1024) return `${n < 10 && unit !== "B" ? n.toFixed(1) : Math.round(n)} ${unit}`;
    n /= 1024;
  }
  return `${n.toFixed(1)} GB`;
}

let toastTimer;
export function toast(text) {
  $("toast").textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").textContent = ""), 2600);
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text); // 有的环境里没有 navigator.clipboard，也算复制不了
    toast("已复制");
  } catch {
    toast(text.length > 200 ? "复制不了，请手动选取" : `复制不了，请手动选取：${text}`);
  }
}
export const copyButton = (label, text) => h("button", { type: "button", onclick: () => copy(text) }, label);

export async function api(path) {
  let r;
  try {
    r = await fetch(path, { cache: "no-store" });
  } catch {
    throw Object.assign(new Error("看板程序没有回应，请看看它是不是已经关掉了"), { kind: "server" });
  }
  const data = await r.json().catch(() => ({ error: "看板返回的内容看不懂" }));
  if (!r.ok) throw Object.assign(new Error(data.error || `出错了（${r.status}）`), { kind: data.kind });
  return data;
}

/** Markdown 正文，代码块旁边带复制按钮。 */
export function markdown(text) {
  const root = renderMarkdown(text);
  for (const pre of root.querySelectorAll("pre")) {
    const box = h("div", { class: "code" });
    pre.replaceWith(box);
    box.append(pre, copyButton("复制", pre.textContent));
  }
  return root;
}

/** 弹出一层窗口；Esc、点外面或“关闭”都能收起。 */
export function openDialog(title, ...body) {
  const box = $("dialog");
  box.replaceChildren(h("header", {}, h("h2", { class: "iso", id: "dialog-title" }, title), h("button", { type: "button", onclick: () => box.close() }, "关闭")), ...body);
  if (!box.open) box.showModal();
}

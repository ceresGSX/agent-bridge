/** 任务列表和对话。 */
import { fileActions, findFiles } from "./preview.js";
import { GROUPS, agent, chip, face, facts, findTask, files, isLocal, loadFiles, member, memberFacts, ov, plain, processText, relay, taskHref, watchText, workText } from "./state.js";
import { api, copyButton, dayName, h, markdown, paint, size, toast, when } from "./ui.js";

const lastTime = (t) => t.last?.at || t.last_message_at || t.updated_at;

export function taskRow(t, brief) {
  const on = chat && chat.id === t.id && chat.hub === t.hub;
  return h("li", { class: `row${brief && on ? " on" : ""}` },
    h("div", { class: "line" },
      h("a", { class: "title", href: taskHref(t.via, t.id), "data-k": `task-${t.hub}-${t.id}`, "aria-current": brief && on ? "true" : null, title: brief ? t.title : null }, t.title || t.id),
      h("span", { class: "soft small" }, when(lastTime(t)))),
    t.phase !== "quiet" && h("div", { class: "relay" }, !brief && ["stuck", "human", "unknown"].includes(t.phase) && chip(t.phase), relay(t)),
    !brief && t.last && h("p", { class: "last" }, `${t.last.sender}：${plain(t.last.text)}`),
    t.old_since && h("p", { class: "warn small" }, "旧数据，读于", when(t.old_since, "at")));
}

let find = ""; // 左边列表的查找词
export let chat = null; // {via, hub, id, msgs, hasMore, task, prompt, error, query, only, target, el}
export const closeChat = () => (chat = null);

export function taskList() {
  const box = h("div", { class: "scroll" });
  const draw = () => {
    const words = find.toLowerCase();
    const hit = ov.tasks.filter((t) => !words || `${t.title} ${t.id} ${t.channel} ${t.participants.join(" ")}`.toLowerCase().includes(words));
    paint(box,
      ...GROUPS.flatMap(([title, phases]) => {
        const list = hit.filter((t) => phases.includes(t.phase));
        return list.length ? [h("h2", {}, `${title} ${list.length}`), h("ul", { class: "plain" }, list.map((t) => taskRow(t, true)))] : [];
      }),
      hit.length ? "" : h("p", { class: "note soft" }, words ? "没有符合的任务。" : ov.ok ? "还没有任务。" : "没有连上 Hub，看不到任务。"),
      ov.truncated ? h("p", { class: "note soft small" }, "每个节点只显示最近的 50 个任务。") : "");
  };
  draw();
  return h("aside", { class: "tasklist", "aria-label": "任务列表" },
    h("div", { class: "find" }, h("input", { type: "search", placeholder: "按标题或节点查找任务", "aria-label": "查找任务", value: find, "data-k": "task-find", oninput: (e) => { find = e.target.value.trim(); draw(); } })), box);
}

export function tasksPage(r) {
  if (!r.id) chat = null;
  else if (!chat || chat.id !== r.id || chat.via !== r.via) openChat(r.via, r.id, r.msg);
  else if (r.msg && r.msg !== chat.target) goTo(chat, (chat.target = r.msg));
  return h("div", { class: `tasks${chat ? " reading" : ""}` }, taskList(), chat ? chat.el : h("section", { class: "chat" }, h("p", { class: "empty" }, "从左边选一个任务，看它的对话。")));
}

function openChat(via, id, target) {
  const c = {
    via, id, hub: ov.profiles.find((p) => p.pid === via)?.hub, msgs: [], hasMore: false, task: findTask(via, id) ?? null, error: "", query: "", only: "", target, unread: 0,
    head: h("header", { class: "chat-head" }),
    bar: h("div", { class: "only-bar small", role: "status" }), // 筛选时说明筛了多少
    list: h("ol", { class: "plain" }),
    jump: h("button", { type: "button", class: "jump", hidden: true, onclick: () => toBottom(c) }),
  };
  c.log = h("div", { class: "log", tabindex: "0", role: "region", "aria-label": "对话内容", onscroll: () => atBottom(c) && clearUnread(c) }, c.list);
  c.el = h("section", { class: "chat" }, c.head, c.bar, c.log, h("div", { role: "status" }, c.jump));
  chat = c;
  paint(c.list, h("li", { class: "loading" }, "正在读取对话…"));
  drawHead(c);
  loadLatest(c);
}

const detail = (c, params) => api(`/api/tasks/${encodeURIComponent(c.id)}?${new URLSearchParams({ via: c.via, ...params })}`);

async function loadLatest(c) {
  if (c.loading) return;
  c.loading = true;
  try {
    const d = await detail(c, {});
    if (chat !== c) return;
    Object.assign(c, { msgs: d.messages, hasMore: d.has_more, task: d.task, prompt: d.task.prompt, error: "" });
    drawHead(c);
    if (!c.query) drawAll(c);
    if (c.target) goTo(c, c.target);
    loadAttachments(c);
  } catch (e) {
    if (chat !== c) return;
    c.error = e.message;
    paint(c.list, h("li", { class: "empty" }, h("p", {}, `对话没有读到：${e.message}。`), h("button", { type: "button", onclick: () => loadLatest(c) }, "再试一次")));
  } finally {
    c.loading = false;
  }
}

/** 取新消息。正在往上翻时不动阅读位置，只在底部提示。 */
export async function poll(c) {
  if (c.polling) return;
  if (!c.msgs.length) return loadLatest(c);
  c.polling = true;
  try {
    let d;
    let added = 0;
    do {
      d = await detail(c, { after_id: c.msgs.at(-1).id, limit: 100 });
      if (chat !== c) return;
      const known = new Set(c.msgs.map((m) => m.id));
      const fresh = d.messages.filter((m) => !known.has(m.id));
      const stick = atBottom(c);
      c.msgs.push(...fresh);
      c.task = d.task;
      added += fresh.length;
      if (!c.query && fresh.length) {
        if (c.only) drawAll(c, true);
        else append(c, fresh);
        if (stick) toBottom(c);
        else {
          c.unread += fresh.length;
          c.jump.textContent = `${c.unread} 条新消息 ↓`;
          c.jump.hidden = false;
        }
      }
      if (!fresh.length) break;
    } while (d.has_more);
    const failed = c.error;
    c.error = "";
    if (added || failed || JSON.stringify(c.task) !== c.drawn) drawHead(c);
    if (added) {
      loadAttachments(c);
      const listed = findTask(c.via, c.id);
      if (listed) { // 左边列表跟着变，不等下一次总览
        Object.assign(listed, { phase: d.task.phase, why: d.task.why, waits: d.task.waits, busy: d.task.busy, human: d.task.human, last: d.task.last });
        document.dispatchEvent(new Event("tasks-changed"));
      }
    }
  } catch (e) {
    if (chat !== c) return;
    if (e.kind === "missing") return void loadLatest(c);
    c.error = e.message;
    drawHead(c);
  } finally {
    c.polling = false;
  }
}

async function loadOlder(c, limit = 30) {
  const button = c.el.querySelector(".older");
  if (button) button.disabled = true;
  try {
    const d = await detail(c, { before_id: c.msgs[0].id, limit });
    if (chat !== c) return false;
    const known = new Set(c.msgs.map((m) => m.id));
    c.msgs.unshift(...d.messages.filter((m) => !known.has(m.id)));
    c.hasMore = d.has_more && d.messages.length > 0;
    const fromBottom = c.log.scrollHeight - c.log.scrollTop;
    drawAll(c, true);
    c.log.scrollTop = c.log.scrollHeight - fromBottom; // 停在原来读到的那条
    c.log.focus({ preventScroll: true });
    return true;
  } catch (e) {
    toast(`更早的消息没有读到：${e.message}`);
    if (button) button.disabled = false;
    return false;
  }
}

const atBottom = (c) => c.log.scrollHeight - c.log.scrollTop - c.log.clientHeight < 80;
function clearUnread(c) {
  c.unread = 0;
  c.jump.hidden = true;
}
function toBottom(c) {
  c.log.scrollTop = c.log.scrollHeight;
  clearUnread(c);
}

function drawHead(c) {
  c.drawn = JSON.stringify(c.task);
  const t = c.task;
  if (!t) return paint(c.head, h("a", { class: "back small", href: "#/tasks" }, "← 任务列表"), h("h1", {}, `任务 ${c.id}`));
  const phase = t.phase ?? "quiet";
  const names = t.participants.includes("*") ? [...new Set(t.members.map((m) => m.agent))] : t.participants;
  const broken = t.members.filter((m) => ["stale", "expired"].includes(m.watch)).length;
  const info = (k, title, ...body) => h("details", { "data-k": `chat-${k}` }, h("summary", { class: "small", "data-k": `chat-s-${k}` }, title), body);
  paint(c.head,
    h("a", { class: "back small", href: "#/tasks", "data-k": "back" }, "← 任务列表"),
    h("h1", { title: t.title }, t.title),
    h("div", { class: "state relay" }, chip(phase), relay(t)),
    c.error && h("p", { class: "warn small" }, `新消息没有读到：${c.error}。会自动重试。`),
    h("div", { class: "chat-tools" },
      info("members", `成员 ${names.length}${broken && !["done", "failed", "idle", "paused"].includes(phase) ? `，${broken} 个监听断了或已过期` : ""}`,
        names.map((n) => {
          const m = member(t, n);
          return h("div", { class: "node" }, agent(n), isLocal(t.hub, n) ? " （本机）" : "", h("p", { class: "small soft" }, watchText(m), workText(m) && `；${workText(m)}`, processText(t, m) && `。${processText(t, m)}`),
            m.mode && h("details", { "data-k": `chat-m-${n}` }, h("summary", { class: "small", "data-k": `chat-ms-${n}` }, "技术细节"), memberFacts(m)));
        }),
        t.participants.includes("*") && h("p", { class: "small soft" }, "这是广播任务，所有节点都能看到。"),
        t.former.length > 0 && h("p", { class: "small soft" }, `已离开：${t.former.join("、")}`)),
      t.pinned_summary && info("pinned", "小结", markdown(t.pinned_summary)),
      t.result_summary && info("result", "结果", markdown(t.result_summary)),
      info("more", "任务信息", facts([["任务 ID", t.id], ["频道", t.channel], ["发起", t.from_agent], ["承接", t.to_agent], ["创建", when(t.created_at, "at")],
        ["预计完成", t.eta_at && when(t.eta_at, "at")], ["仓库", t.repo], ["分支", t.branch], ["上级任务", t.parent_task_id]]), copyButton("复制任务 ID", t.id)),
      h("div", { class: "only", role: "group", "aria-label": "筛选消息" }, Object.entries(ONLY).map(([k, [label]]) => h("button", {
        type: "button", class: "small", "aria-pressed": String(c.only === k), "data-k": `only-${k}`,
        onclick: () => { c.only = c.only === k ? "" : k; c.query = ""; clearUnread(c); drawHead(c); drawAll(c); },
      }, label))),
      h("form", { role: "search", onsubmit: (e) => { e.preventDefault(); search(c, new FormData(e.target).get("q").trim()); } },
        h("input", { type: "search", name: "q", maxlength: "200", placeholder: "搜索这个任务的消息", "aria-label": "搜索这个任务的消息", value: c.query, "data-k": "chat-find" }),
        h("button", { type: "submit", "data-k": "chat-go" }, "搜索"))));
}

const ONLY = { files: ["仅附件", "带附件的消息"], waiting: ["仅等回应", "还在等回应的消息"] };
const toAll = (m) => m.asks.some((n) => n === "*" || n === "all");
const isOpen = (c) => c.task && !["done", "failed"].includes(c.task.phase);

/** 这条消息点了名、之后还没说过话的人；发给大家的，有任何人说过话就算回应了。 */
function unanswered(c, m) {
  const after = c.msgs.slice(c.msgs.indexOf(m) + 1).map((x) => x.sender).filter((n) => n !== "system" && n !== m.sender);
  if (toAll(m)) return after.length ? [] : ["大家"];
  return m.asks.filter((n) => n !== m.sender && !after.includes(n));
}
const kept = (c, m) => !c.only || (c.only === "files" ? m.attachments?.length > 0 : m.sender !== "system" && isOpen(c) && unanswered(c, m).length > 0);

/** 这条消息点了谁的名、对方回了没有。 */
function askText(c, m) {
  if (Array.isArray(m.waiting_on) && !m.waiting_on.length) return h("span", { class: "chip" }, "同步，不用回");
  if (!m.asks.length) return "";
  if (toAll(m)) return h("span", { class: "small" }, "→ 发给大家");
  const left = unanswered(c, m);
  if (!left.length) return h("span", { class: "small soft" }, `→ ${m.asks.join("、")}，已回复`);
  const open = isOpen(c);
  return h("span", { class: open ? "chip stuck" : "small soft" }, `→ ${open ? "等 " : ""}${left.join("、")}${open ? " 回复" : "，没有回复"}`);
}

function attachments(keys, hub, via, taskId) {
  if (!keys?.length) return "";
  return h("div", { class: "attachments" }, keys.map((key) => {
    const { name, live, local, unsure } = findFiles(key, hub, taskId);
    return h("div", {}, h("span", { class: "iso" }, `附件：${name}`),
      h("span", { class: "soft small" }, live ? [size(live.size), "，", when(live.expires_at, "left")] : !unsure && "Hub 上已经没有了", local && "，已下载到本机"),
      fileActions(name, live ?? (unsure ? { via, key } : null), local));
  }));
}

function messageItem(c, m) {
  if (m.sender === "system") return h("li", { class: "sys", "data-id": m.id }, m.content.replace(/^\[系统审计\]\s*/, ""), " ", when(m.created_at, "clock"));
  const body = markdown(m.content);
  return h("li", { class: `msg${isLocal(c.hub, m.sender) ? " mine" : ""}`, "data-id": m.id },
    face(m.sender, true),
    h("div", {},
      h("div", { class: "who" }, h("span", { class: "name" }, m.sender), h("span", { class: "ask" }, askText(c, m)), h("span", { class: "soft small" }, when(m.created_at, "clock"))),
      h("div", { class: "bubble" }, body, h("div", { class: "files" }, attachments(m.attachments, c.hub, c.via, c.id)))));
}

function fold(items) {
  const tall = items.map((el) => el.querySelector(".md")).filter((md) => md && md.scrollHeight > 420);
  for (const md of tall) {
    md.classList.add("fold");
    const button = h("button", { type: "button", class: "more small", "aria-expanded": "false" }, `展开全文（约 ${md.textContent.length} 字）`);
    button.addEventListener("click", () => {
      const folded = md.classList.toggle("fold");
      button.textContent = folded ? `展开全文（约 ${md.textContent.length} 字）` : "收起";
      button.setAttribute("aria-expanded", String(!folded));
      if (folded) md.closest("li").scrollIntoView({ block: "nearest" });
    });
    md.after(button);
  }
}

function append(c, msgs) {
  const items = [];
  for (const m of msgs) {
    const day = dayName(new Date(m.created_at));
    if (day !== c.lastDay) items.push(h("li", { class: "day" }, day));
    c.lastDay = day;
    items.push(messageItem(c, m));
  }
  c.list.append(...items);
  fold(items);
  for (const m of c.msgs) { // 新消息可能就是在回复前面的点名
    const slot = m.asks.length && c.list.querySelector(`[data-id="${CSS.escape(m.id)}"] .ask`);
    if (slot) slot.replaceChildren(askText(c, m));
  }
}

function drawAll(c, keep) {
  c.lastDay = "";
  const open = new Set([...c.list.querySelectorAll('.more[aria-expanded="true"]')].map((b) => b.closest("li").dataset.id));
  paint(c.list);
  const first = !c.hasMore && c.prompt ? [{ id: "prompt", sender: c.task.from_agent, content: c.prompt, created_at: c.task.created_at, asks: c.msgs.length || c.task.to_agent === "all" ? [] : [c.task.to_agent], attachments: c.task.attachments }] : [];
  const all = [...first, ...c.msgs];
  const shown = all.filter((m) => kept(c, m));
  const older = (label, limit) => h("button", { type: "button", class: "older", onclick: () => loadOlder(c, limit) }, label);
  if (c.only) {
    paint(c.bar, `已加载的 ${all.length} 条里，${shown.length ? `有 ${shown.length} 条` : "没有"}${ONLY[c.only][1]}。`, c.hasMore ? older("再加载更早的 100 条", 100) : "这是全部消息。");
  } else {
    paint(c.bar);
    if (c.hasMore) c.list.append(h("li", { class: "sys" }, older("看更早的消息", 30)));
  }
  append(c, shown);
  if (!c.msgs.length && !c.only) c.list.append(h("li", { class: "sys" }, "还没有人回复。"));
  for (const id of open) c.list.querySelector(`[data-id="${CSS.escape(id)}"] .more`)?.click();
  if (!keep) toBottom(c);
}

async function loadAttachments(c) {
  if (![c.task, ...c.msgs].some((m) => m.attachments?.length)) return;
  await loadFiles();
  if (chat !== c) return;
  const stick = atBottom(c);
  for (const m of [{ id: "prompt", attachments: c.task.attachments }, ...c.msgs]) {
    if (m.attachments?.length) c.list.querySelector(`[data-id="${CSS.escape(m.id)}"] .files`)?.replaceChildren(attachments(m.attachments, c.hub, c.via, c.id));
  }
  if (stick && !c.query) toBottom(c);
}

// ---- 搜索 ----
function marked(text, words) {
  const low = text.toLowerCase();
  const out = [];
  let from = 0;
  // 少数字符转小写后长度会变，位置就对不上，这时不标记
  for (let i = low.indexOf(words); i >= 0 && low.length === text.length; i = low.indexOf(words, from)) {
    out.push(text.slice(from, i), h("mark", {}, text.slice(i, i + words.length)));
    from = i + words.length;
  }
  return [...out, text.slice(from)];
}

async function search(c, words) {
  c.query = words;
  clearUnread(c);
  if (words && c.only) {
    c.only = "";
    paint(c.bar);
    drawHead(c);
  }
  if (!words) return drawAll(c);
  const back = h("button", { type: "button", onclick: () => { c.query = ""; drawHead(c); drawAll(c); } }, "回到对话");
  paint(c.list, h("li", { class: "loading" }, "正在搜索…"));
  try {
    const d = await api(`/api/tasks/${encodeURIComponent(c.id)}/search?${new URLSearchParams({ via: c.via, q: words })}`);
    if (chat !== c || c.query !== words) return;
    paint(c.list,
      h("li", {}, back, ` 找到 ${d.matches.length} 条包含“${words}”的消息${d.has_more ? "（只列最近的）" : ""}`),
      d.matches.length ? h("li", { class: "card" }, d.matches.map((m) => h("div", { class: "hit" },
        agent(m.sender), " ", h("span", { class: "soft small" }, when(m.created_at, "at")),
        h("p", { class: "iso" }, marked(m.snippet ?? "", words.toLowerCase())),
        h("button", { type: "button", class: "small", onclick: () => goTo(c, m.id) }, "看前后对话")))) : "");
    c.log.scrollTop = 0;
  } catch (e) {
    if (chat === c) paint(c.list, h("li", { class: "empty" }, h("p", {}, `搜索没有成功：${e.message}。`), back));
  }
}

/** 跳到某条消息；还没载入的就往前翻，直到找到。 */
async function goTo(c, id) {
  c.query = "";
  c.only = "";
  drawHead(c);
  drawAll(c);
  for (let i = 0; i < 20 && c.hasMore && !c.msgs.some((m) => m.id === id); i += 1) {
    toast("正在往前翻…");
    if (!(await loadOlder(c, 100))) return;
  }
  const el = c.list.querySelector(`[data-id="${CSS.escape(id)}"]`);
  if (!el) return toast(c.hasMore ? "往前翻了两千条，还没有找到这条消息" : "没有找到这条消息，可能已经删除");
  toast("");
  el.classList.add("found");
  setTimeout(() => el.classList.remove("found"), 4000);
  el.scrollIntoView({ block: "center" });
  c.log.focus({ preventScroll: true });
}

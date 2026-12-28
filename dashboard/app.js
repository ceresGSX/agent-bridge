/** Agent Bridge 看板：总览、节点、文件三页，以及页面切换和自动更新。 */
import { chat, closeChat, poll, taskList, taskRow, tasksPage } from "./chat.js";
import { pollWhileVisible } from "./live.js";
import { fileActions } from "./preview.js";
import { GROUPS, agent, facts, files, forgetFiles, isLocal, loadFiles, memberFacts, ov, plain, processText, setOverview, taskHref, watchText, workText } from "./state.js";
import { $, api, copyButton, h, markdown, openDialog, paint, refreshTimes, size, when } from "./ui.js";

const main = $("main");
let ovError = ""; // 看板程序本身没回应

async function loadOverview(fresh = false) {
  $("refresh").disabled = true;
  const before = ov && JSON.stringify({ ...ov, at: 0 });
  const hadError = ovError;
  try {
    setOverview(await api(`/api/overview${fresh ? "?fresh=1" : ""}`));
    ovError = "";
  } catch (e) {
    ovError = e.message;
  }
  $("refresh").disabled = false;
  if (ovError !== hadError || !ov || JSON.stringify({ ...ov, at: 0 }) !== before) renderPage(true);
  renderStatus();
}

// ---------------------------------------------------------------------------
// 顶栏状态和横幅
// ---------------------------------------------------------------------------
const MINE = new Set(["token", "redirect", "config", "state"]); // 要机主动手的问题；其余多半是网络，会自己恢复
const HOW = {
  token: "请检查这份配置里的 api_token，改好后重启看板。",
  redirect: "请检查这份配置里的 hub_url，改好后重启看板。",
  config: "请修好这份配置后重启看板；不需要它的话，可以写进 skip_config_files。",
  state: "看板不会改动这个文件。请在本机的 .watch_state 目录里查看并修好它。",
};
const problemTitle = (p) => (p.kind === "config" ? `配置文件 ${p.agent} 不能用：${p.text}` : p.agent ? `${p.agent}：${p.text}` : p.text);

function renderStatus() {
  const banner = $("banner");
  const freshEl = $("fresh");
  const stale = Boolean(ovError || (ov && !ov.ok));
  freshEl.className = stale ? "fresh old" : "fresh";
  if (!ov) paint(freshEl, ovError ? "没有连上" : "正在读取…");
  else if (stale) paint(freshEl, "数据没有更新");
  else paint(freshEl, "更新于 ", when(ov.at, "clock"));

  const rows = [];
  if (ovError) {
    rows.push(ov ? [`${ovError}。下面是`, when(ov.at, "at"), "的旧数据。"] : [`${ovError}。`]);
  } else if (ov) {
    const shown = ov.problems.filter((p) => !(route().page === "home" && MINE.has(p.kind)));
    const down = shown.filter((p) => p.shown_from !== undefined && !MINE.has(p.kind));
    if (!ov.ok && down.length) {
      const from = down.map((p) => p.shown_from).filter(Boolean).sort()[0];
      rows.push([`${down[0].text}。`, from ? ["下面是", when(from, "at"), "的旧数据，恢复后会自动更新。"] : "现在看不到任务，恢复后会自动显示。"]);
    } else {
      for (const p of shown) {
        rows.push([`${problemTitle(p)}。`, p.shown_from === undefined ? "" : p.shown_from ? ["它的任务显示的是", when(p.shown_from, "at"), "的旧数据。"] : "只有它能看到的任务没有显示。"]);
      }
      const missed = ov.tasks.filter((t) => t.failed).length;
      if (missed) rows.push([`有 ${missed} 个任务这次没有读到最新状态，稍后会自动重试。`]);
    }
  }
  banner.className = stale ? "bad" : "";
  paint(banner, ...rows.map((r) => h("p", {}, r)));

  const n = todoCount();
  document.title = `${n ? `（${n}）` : ""}Agent Bridge 看板`;
}
const myProblems = () => ov?.problems.filter((p) => MINE.has(p.kind)) ?? [];
const todoCount = () => (ov ? ov.attention.length + myProblems().length : 0);

// ---------------------------------------------------------------------------
// 总览
// ---------------------------------------------------------------------------
const REASONS = {
  draft_saved: "写好了回复草稿，要你确认才会发出",
  needs_human: "拿不定主意，需要你决定",
  no_reply: "被点名了，但没有回复",
  retry_exhausted: "自动处理失败了好几次，已经停下",
  post_conflict: "回复没有发出去：准备发送时对话里又有了新消息",
  legacy_draft: "有一份以前留下的草稿还没有处理",
};

const seeMessage = (a, id) => id && h("p", { class: "see" }, h("a", { href: `${taskHref(a.via, a.task_id)}/${encodeURIComponent(id)}`, "data-k": `see-${a.hub}-${a.task_id}-${id}` }, "看这条消息"));

function pendingReason(a, r, key) {
  const latest = r.messages[r.messages.length - 1];
  const kinds = [...new Set(r.messages.map((m) => REASONS[m.reason] ?? "有消息等你处理"))];
  return [
    h("p", {}, agent(r.agent), " ", kinds.join("；"), "。", h("span", { class: "soft" }, r.messages.length > 1 ? `共 ${r.messages.length} 条消息，` : "", when(latest.recorded_at))),
    r.messages.filter((m) => m.text).slice(-2).map((m) => h("p", { class: "quote" }, h("span", { class: "name" }, `${m.sender}：`), h("span", { class: "iso" }, plain(m.text) + (m.text.length >= 200 ? "…" : "")))),
    seeMessage(a, latest.message_id),
    r.drafts.map((d, i) => h("details", { class: "draft", "data-k": `draft-${key}-${i}` },
      h("summary", { "data-k": `draft-s-${key}-${i}` }, "看草稿（还没有发出）"), markdown(d.text), copyButton("复制草稿", d.text))),
    r.messages.some((m) => m.detail) && h("details", { class: "draft", "data-k": `why-${key}` }, h("summary", { "data-k": `why-s-${key}` }, "看原因"),
      [...new Set(r.messages.map((m) => m.detail).filter(Boolean))].map((d) => h("p", { class: "quote" }, d))),
    h("p", { class: "how small" }, `怎么办：到 ${r.agent} 的对话窗口里告诉它怎么回，或者说“不用回”。它处理完，这里会自动消失。`),
  ];
}

function reason(a, r, key) {
  if (r.kind === "pending") return pendingReason(a, r, key);
  if (r.kind === "human") {
    return [h("p", {}, agent(r.agent), " 在等你决定", r.note ? `：${r.note}` : "。", " ", h("span", { class: "soft" }, when(r.at))), seeMessage(a, r.message_id),
      h("p", { class: "how small" }, `怎么办：到 ${r.agent} 的对话窗口里答复它。`)];
  }
  const text = { stale: "的监听断了，不会自动收到新消息", expired: "的监听到期停了，不会自动收到新消息", off: "没有在监听", died: "的监听程序已经不在了，不会自动收到新消息" }[r.watch];
  const local = { alive: "本机的监听程序还在运行，可能是网络不通。先看看网络；一直不恢复，再", unknown: "无法确认本机的监听程序是否还在。" }[r.process] ?? "";
  return [
    h("p", {}, agent(r.agent), ` ${text}`, r.asked_by ? `，而 ${r.asked_by} 正在等它回复。` : "。", r.at && h("span", { class: "soft" }, "最后一次检查是", when(r.at))),
    r.asked_by && seeMessage(a, r.message_id),
    h("p", { class: "how small" }, `怎么办：${local}到 ${r.agent} 的对话窗口里说“开始监督”。`),
  ];
}

function todoCard(a) {
  const key = `${a.hub}-${a.task_id}`;
  return h("li", { class: `card todo-card${a.reasons.every((r) => r.kind === "watch") ? " mild" : ""}` },
    h("h3", {}, h("a", { class: "iso", href: taskHref(a.via, a.task_id), "data-k": `todo-${key}` }, a.title || `任务 ${a.task_id}`),
      a.phase === "done" && h("span", { class: "soft small" }, "（任务已完成）")),
    a.reasons.map((r, i) => h("div", { class: "reason" }, reason(a, r, `${key}-${i}`))));
}

function homePage() {
  const problems = myProblems();
  const n = todoCount();
  const by = (phases) => ov.tasks.filter((t) => phases.includes(t.phase));
  const listed = new Set(ov.attention.map((a) => `${a.hub} ${a.task_id}`)); // 上面已经列出的，下面不再重复
  const [stuck, going, quiet, unknown] = GROUPS.map(([, phases]) => by(phases).filter((t) => !listed.has(`${t.hub} ${t.id}`)));
  const shown = ov.tasks.filter((t) => listed.has(`${t.hub} ${t.id}`)).length;
  const rest = ov.tasks.length - shown - stuck.length - going.length - quiet.length - unknown.length;
  const blind = !ov.ok && !ov.tasks.length;
  const title = n ? `有 ${n} 件事需要你处理` : blind ? "现在看不到任务情况" : ov.ok ? "没有需要你处理的事" : "旧数据里没有需要你处理的事";
  const lede = blind ? (n ? "任务情况读不到，下面只有本机记录和配置问题。" : "没有连上 Hub，所以不知道有没有任务在等你。")
    : ov.tasks.length ? `${n ? "其他任务里，" : ""}${going.length} 个在推进，${stuck.length} 个停住了，${quiet.length} 个没有人在等回复${unknown.length ? `，${unknown.length} 个没有读到状态` : ""}。`
    : "Hub 上还没有任务。让 Agent 派出第一个任务后，这里会自动显示。";
  const locals = nodes().filter((x) => x.local);
  return h("div", { class: "page overview" },
    h("header", {}, h("h1", {}, title), h("p", { class: "lede" }, lede)),
    h("div", {},
      n > 0 && h("ul", { class: "plain", "aria-label": "需要你处理" },
        ov.attention.map(todoCard),
        problems.map((p) => h("li", { class: "card todo-card" }, h("h3", {}, problemTitle(p)), h("p", { class: "how soft small" }, HOW[p.kind], p.file ? `配置文件：${p.file}。` : "", p.shown_from === "" ? "在那之前，只有它能看到的任务不会显示。" : "")))),
      stuck.length > 0 && [h("h2", {}, "停住了", h("span", { class: "soft" }, stuck.length)), h("ul", { class: "plain rows" }, stuck.map((t) => taskRow(t)))],
      going.length > 0 && [h("h2", {}, "推进中", h("span", { class: "soft" }, going.length)), h("ul", { class: "plain rows" }, going.map((t) => taskRow(t)))],
      quiet.length > 0 && [h("h2", {}, "没有人在等", h("span", { class: "soft" }, quiet.length)), h("ul", { class: "plain rows" }, quiet.map((t) => taskRow(t)))],
      unknown.length > 0 && [h("h2", {}, "没有读到状态", h("span", { class: "soft" }, unknown.length)), h("ul", { class: "plain rows" }, unknown.map((t) => taskRow(t)))],
      rest > 0 && h("p", { class: "lede" }, h("a", { href: "#/tasks", "data-k": "rest" }, `还有 ${rest} 个搁置、暂停或已结束的任务`))),
    h("aside", { class: "side" },
      h("h2", {}, "本机节点"),
      h("div", { class: "rows" }, locals.map((x) => h("div", { class: "node" }, agent(x.name), h("p", { class: "small soft" }, nodeText(x))))),
      h("p", { class: "lede small" }, h("a", { href: "#/agents", "data-k": "all-nodes" }, "看全部节点"))));
}

// ---------------------------------------------------------------------------
// 节点
// ---------------------------------------------------------------------------
function nodes() {
  const map = new Map();
  const get = (hub, name) => {
    const key = `${hub} ${name}`;
    if (!map.has(key)) map.set(key, { hub, name, local: isLocal(hub, name), watches: [], reports: [], info: null });
    return map.get(key);
  };
  for (const p of ov.profiles) get(p.hub, p.agent);
  for (const a of ov.agents) get(a.hub, a.id).info = a;
  for (const t of ov.tasks) {
    for (const m of t.members) if (m.version) get(t.hub, m.agent).reports.push(m);
    if (!["done", "failed", "idle", "paused"].includes(t.phase)) for (const m of t.members) get(t.hub, m.agent).watches.push({ t, m });
  }
  const broken = ({ m }) => ["stale", "expired"].includes(m.watch);
  for (const x of map.values()) x.watches.sort((a, b) => broken(b) - broken(a));
  return [...map.values()].sort((a, b) => b.local - a.local || (a.info?.status === "revoked") - (b.info?.status === "revoked") || b.watches.length - a.watches.length || a.name.localeCompare(b.name));
}

function nodeText(x) {
  if (x.info?.status === "revoked") return ["已停用，只保留历史"];
  const pick = (f) => x.watches.filter(({ m }) => f(m));
  const human = pick((m) => m.work === "waiting_human");
  const busy = pick((m) => m.work === "working");
  const broken = pick((m) => ["stale", "expired"].includes(m.watch));
  const live = pick((m) => ["watching", "processing"].includes(m.watch));
  const parts = [];
  if (human.length) parts.push(`${human.length} 个任务在等机主决定`);
  if (busy.length) parts.push(`正在处理 ${busy.length} 个任务`);
  if (broken.length) parts.push(h("span", { class: "warn" }, `${broken.length} 个任务的监听断了或已过期`));
  if (live.length) {
    const latest = live.map(({ m }) => m.checked_at).filter(Boolean).sort().at(-1);
    parts.push([`在监听 ${live.length} 个任务`, latest && ["，", when(latest), "检查过"]]);
  }
  if (!parts.length) parts.push(ov.ok ? "没有在监听进行中的任务" : "现在读不到监听状态");
  // 看板自己也用本机节点的身份读 Hub，会刷新它的“最近联系”时间，所以本机节点不显示这一项
  if (!live.length && !x.local && x.info?.last_seen) parts.push([when(x.info.last_seen), "联系过 Hub"]);
  return parts.flatMap((p, i) => (i ? ["；", p] : [p]));
}

/** 节点正在用的版本：看进行中的任务；都没有就看最后一次上报。同一节点的几个会话可能版本不同，有一个落后就算落后。 */
function versionOf(x) {
  const active = x.watches.map(({ m }) => m).filter((m) => m.version);
  const used = active.length ? active : x.reports.slice().sort((a, b) => b.checked_at.localeCompare(a.checked_at)).slice(0, 1);
  return { all: [...new Set(used.map((m) => m.version))], behind: used.some((m) => m.behind) };
}

function versionTable(hub, all) {
  const rows = all.filter((x) => x.hub === hub.hub && x.info?.status !== "revoked").map((x) => ({ x, ...versionOf(x) }));
  const state = (r) => (!r.all.length ? "没有上报过版本" : !hub.recommended ? "" : r.behind ? (r.all.length > 1 ? "落后，有会话还在用旧版" : "落后，要更新") : "已是最新");
  const count = (text) => rows.filter((r) => state(r) === text).length;
  rows.sort((a, b) => b.behind - a.behind || !a.all.length - !b.all.length);
  const behind = rows.filter((r) => r.behind);
  return [
    h("h2", {}, "版本", h("span", { class: "soft" }, ov.hubs.length > 1 ? hub.hub : "")),
    h("p", { class: "lede" }, !hub.recommended ? "Hub 没有说明推荐用哪个版本。"
      : [behind.length ? h("b", { class: "warn" }, `${behind.map((r) => r.x.name).join("、")} 落后了`) : count("已是最新") ? "没有节点落后" : "还看不出谁落后",
        `。推荐 ${hub.recommended}，${count("已是最新")} 个节点已是最新${count("没有上报过版本") ? `，${count("没有上报过版本")} 个没有上报过版本` : ""}。`]),
    h("div", { class: "rows" }, h("table", { class: "versions" },
      h("thead", {}, h("tr", {}, ["节点", "版本", "情况"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, rows.map((r) => h("tr", {}, h("td", {}, agent(r.x.name)), h("td", {}, r.all.join("、") || "—"),
        h("td", {}, h("span", { class: r.behind ? "chip stuck" : "soft" }, state(r)))))))),
  ];
}

function nodeCard(x) {
  const { all: versions, behind } = versionOf(x);
  return h("li", { class: "card node" },
    h("h3", {}, agent(x.name), " ", behind && h("span", { class: "chip stuck" }, "版本落后")),
    h("p", {}, nodeText(x)),
    x.watches.length > 0 && h("ul", { class: "plain watch" }, x.watches.map(({ t, m }) => h("li", {},
      h("a", { class: "iso", href: taskHref(t.via, t.id), "data-k": `n-${x.hub}-${x.name}-${t.id}` }, t.title),
      h("p", { class: "soft" }, watchText(m)), processText(t, m) && h("p", { class: "soft" }, processText(t, m)), workText(m) && h("p", { class: "soft iso" }, workText(m))))),
    h("details", { "data-k": `node-${x.hub}-${x.name}` }, h("summary", { class: "small", "data-k": `node-s-${x.hub}-${x.name}` }, "技术细节"),
      facts([["说明", x.info?.role], ["显示名", x.info?.name], ["客户端版本", versions.join("、")], ["Hub", x.hub]]),
      x.watches.map(({ t, m }) => [h("p", { class: "small iso" }, t.title), memberFacts(m)])));
}

function agentsPage() {
  const all = nodes();
  const group = (title, list) => list.length > 0 && [h("h2", {}, title, h("span", { class: "soft" }, list.length)), h("ul", { class: "plain nodes" }, list.map(nodeCard))];
  return h("div", { class: "page" }, h("h1", {}, "节点"),
    h("p", { class: "lede" }, "节点就是一台电脑上的一个 Agent。监听状态来自最近还在进行的任务。"),
    ov.hubs.map((k) => (k.ok ? versionTable(k, all) : null)),
    group("本机", all.filter((x) => x.local)), group("其他电脑", all.filter((x) => !x.local)));
}

// ---------------------------------------------------------------------------
// 文件
// ---------------------------------------------------------------------------
const filter = { text: "", place: "all" };

/** 同一任务里同名同大小的 Hub 文件和本机文件算一份。 */
function fileGroups() {
  const groups = new Map();
  const add = (taskId, title, row) => {
    if (!groups.has(taskId)) groups.set(taskId, { id: taskId, title, rows: [], latest: "" });
    const g = groups.get(taskId);
    g.title ||= title;
    if (row.at > g.latest) g.latest = row.at;
    g.rows.push(row);
  };
  const locals = [...files.local.files];
  for (const f of files.hub.files) {
    const i = locals.findIndex((l) => l.task_id === f.task_id && l.name === f.name && l.size === f.size);
    add(f.task_id, f.task_title, { name: f.name, size: f.size, at: f.uploaded_at, hub: f, local: i < 0 ? null : locals.splice(i, 1)[0] });
  }
  for (const l of locals) add(l.task_id, "", { name: l.name, size: l.size, at: l.modified_at, local: l });
  return [...groups.values()].sort((a, b) => !a.id - !b.id || b.latest.localeCompare(a.latest));
}

function fileRow(r) {
  const soon = r.hub && new Date(r.hub.expires_at) - Date.now() < 86400e3;
  return h("li", { class: "file" },
    h("div", {}, h("div", { class: "name" }, r.name), h("div", { class: "small soft" }, size(r.size), " · ",
      r.hub ? [`${r.hub.uploaded_by} `, when(r.at), "上传"] : [when(r.at), "下载"])),
    h("div", { class: "small where" },
      r.hub && h("div", { class: soon ? "warn" : "" }, "Hub 上，", r.hub.expires_at ? when(r.hub.expires_at, "left") : "过期时间不明"),
      r.local && h("div", {}, "已下载到本机")),
    h("div", { class: "act small" }, fileActions(r.name, r.hub, r.local)));
}

function filesPage() {
  const results = h("div", { "aria-live": "polite" });
  const draw = () => {
    if (!files) return paint(results, h("p", { class: "loading" }, "正在读取文件…"));
    const words = filter.text.toLowerCase();
    const title = (g) => (g.id ? g.title || ov?.tasks.find((t) => t.id === g.id)?.title || `任务 ${g.id}` : "没有归到任务的文件");
    const groups = fileGroups().map((g) => ({
      ...g, title: title(g),
      rows: g.rows.filter((r) => (filter.place === "all" || r[filter.place]) &&
        (!words || `${r.name} ${title(g)} ${r.hub?.uploaded_by ?? ""}`.toLowerCase().includes(words))),
    })).filter((g) => g.rows.length);
    const failed = files.hub.error || files.local.error;
    const notes = [
      files.hub.error && `Hub 上的文件没有读到：${files.hub.error}。下面只有本机文件。`,
      files.local.error && `本机文件没有读到：${files.local.error}。`,
      files.local.failed?.length && `有些本机文件夹打不开：${files.local.failed.join("、")}`,
      files.hub.problems?.length && `这些节点的文件没有读到，列表可能不全：${files.hub.problems.map((p) => `${p.agent}（${p.text}）`).join("、")}`,
      files.hub.truncated && "Hub 上的文件太多，只显示了最近的一部分。",
    ].filter(Boolean);
    paint(results,
      ...notes.map((n) => h("p", { class: "warn lede" }, n)),
      ...groups.flatMap((g) => {
        const t = ov?.tasks.find((x) => x.id === g.id);
        return [h("h2", {}, t ? h("a", { class: "iso", href: taskHref(t.via, t.id) }, g.title) : h("span", { class: "iso" }, g.title), h("span", { class: "soft" }, g.rows.length)),
          h("ul", { class: "plain rows" }, g.rows.map(fileRow))];
      }),
      groups.length ? "" : h("p", { class: "empty" }, words || filter.place !== "all" ? "没有符合条件的文件。" : failed ? "没有可以显示的文件。" : "还没有文件。Agent 上传附件后会出现在这里。"));
  };
  draw();
  loadFiles().then(draw);
  return h("div", { class: "page" }, h("h1", {}, "文件"), h("p", { class: "lede" }, "Hub 上的文件只保留 3 天，要留的请及时下载。在这里下载不会删除 Hub 上的文件。"),
    h("div", { class: "filters" },
      h("input", { type: "search", placeholder: "按文件名、任务或上传者查找", "aria-label": "查找文件", value: filter.text, "data-k": "file-find", oninput: (e) => { filter.text = e.target.value.trim(); draw(); } }),
      h("select", { "aria-label": "文件在哪里", "data-k": "file-place", onchange: (e) => { filter.place = e.target.value; draw(); } },
        [["all", "全部位置"], ["hub", "Hub 上的"], ["local", "本机的"]].map(([v, text]) => h("option", { value: v, selected: v === filter.place }, text)))),
    results);
}

// ---------------------------------------------------------------------------
// 页面切换和自动更新
// ---------------------------------------------------------------------------
function route() {
  const [page, via, id, msg = ""] = location.hash.replace(/^#\/?/, "").split("/");
  if (page === "t" && via && id) {
    try {
      return { page: "tasks", via: decodeURIComponent(via), id: decodeURIComponent(id), msg: decodeURIComponent(msg) };
    } catch { /* 地址写坏了，当作任务列表 */ }
  }
  return { page: { t: "tasks", tasks: "tasks", agents: "agents", files: "files" }[page] ?? "home" };
}

function renderPage(auto = false) {
  const r = route();
  for (const a of $("nav").children) {
    const on = a.getAttribute("href") === { home: "#/", tasks: "#/tasks", agents: "#/agents", files: "#/files" }[r.page];
    a[on ? "setAttribute" : "removeAttribute"]("aria-current", "page");
  }
  document.body.classList.toggle("fixed", r.page === "tasks");
  document.body.classList.toggle("reading", r.page === "tasks" && Boolean(r.id));
  if (r.page !== "tasks") closeChat();
  if (!ov) {
    paint(main, ovError ? h("div", { class: "empty" }, h("p", {}, `${ovError}。`), h("button", { type: "button", onclick: () => loadOverview(true) }, "再试一次")) : h("p", { class: "loading" }, "正在读取任务和节点…"));
    return;
  }
  if (auto && r.page === "files" && main.querySelector(".filters")) return; // 文件页自己更新
  if (auto && r.page === "tasks" && main.querySelector(".tasklist")) { // 只换列表，不碰正在读的对话
    const old = main.querySelector(".tasklist");
    const top = old.querySelector(".scroll").scrollTop;
    const caret = document.activeElement?.dataset.k === "task-find" ? document.activeElement.selectionStart : null;
    const box = main.querySelector(".tasks");
    const next = taskList();
    old.replaceWith(next);
    next.querySelector(".scroll").scrollTop = top;
    if (caret !== null) {
      const input = box.querySelector('[data-k="task-find"]');
      input.focus();
      input.setSelectionRange(caret, caret);
    }
    return;
  }
  const picked = window.getSelection();
  if (auto && picked && !picked.isCollapsed && main.contains(picked.anchorNode)) return; // 正在选字，下次再换
  const log = chat?.log.scrollTop;
  const kept = chat;
  const listTop = main.querySelector(".tasklist .scroll")?.scrollTop;
  paint(main, { home: homePage, tasks: () => tasksPage(r), agents: agentsPage, files: filesPage }[r.page]());
  if (kept && kept === chat) chat.log.scrollTop = log;
  if (listTop && r.page === "tasks") main.querySelector(".tasklist .scroll").scrollTop = listTop;
}

function refresh() {
  forgetFiles();
  loadOverview(true);
  if (chat && !chat.query) poll(chat);
  if (route().page === "files") renderPage();
}

const THEMES = { "": "自动", light: "浅色", dark: "深色" };
function setTheme(name) {
  if (name) document.documentElement.dataset.theme = name;
  else delete document.documentElement.dataset.theme;
  $("theme").textContent = `外观：${THEMES[name]}`;
  try {
    localStorage.setItem("theme", name);
  } catch { /* 存不了就只在这次生效 */ }
}
let theme = "";
try {
  theme = localStorage.getItem("theme") ?? "";
} catch { /* 同上 */ }
setTheme(theme in THEMES ? theme : "");
$("theme").addEventListener("click", () => {
  const names = Object.keys(THEMES);
  setTheme(names[(names.indexOf(document.documentElement.dataset.theme ?? "") + 1) % names.length]);
});

$("refresh").addEventListener("click", refresh);
document.querySelector(".skip").addEventListener("click", (e) => {
  e.preventDefault();
  main.focus();
});
window.addEventListener("hashchange", () => {
  renderPage();
  renderStatus();
  window.scrollTo(0, 0);
  if (chat) chat.log.focus({ preventScroll: true });
  else main.focus({ preventScroll: true });
});

document.addEventListener("tasks-changed", () => renderPage(true));

// ---- 快捷键 ----
const KEYS = [
  ["1 2 3 4", "总览、任务、节点、文件"], ["J K", "下一个、上一个任务（在任务页）"], ["/", "跳到这一页的搜索框"],
  ["R", "刷新"], ["?", "打开或收起这份说明"], ["Esc", "关掉弹出的窗口，或离开输入框"],
];
const showKeys = () => openDialog("快捷键", facts(KEYS.map(([k, text]) => [k.split(" ").map((x) => [h("kbd", {}, x), " "]), text])),
  h("p", { class: "small soft" }, "在输入框里打字，或同时按着 Ctrl、Cmd、Alt 时，这些键不起作用。"));

function nextTask(step) {
  const links = [...main.querySelectorAll(".tasklist a.title")];
  if (!links.length) return;
  const at = links.findIndex((a) => a.hasAttribute("aria-current"));
  const to = links[at < 0 ? 0 : Math.max(0, Math.min(links.length - 1, at + step))];
  location.hash = to.getAttribute("href");
  to.scrollIntoView({ block: "nearest" });
}

document.addEventListener("keydown", (e) => {
  if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || // 229：输入法正在处理，Safari 有时不标 isComposing
    e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) {
    if (e.key === "Escape") e.target.blur();
    return;
  }
  const help = e.key === "?" || e.key === "？";
  if ($("dialog").open) {
    if (help) $("dialog").close();
    return;
  }
  const act = help ? showKeys : {
    1: () => (location.hash = "#/"), 2: () => (location.hash = "#/tasks"), 3: () => (location.hash = "#/agents"), 4: () => (location.hash = "#/files"),
    j: () => nextTask(1), k: () => nextTask(-1), r: refresh,
    "/": () => (main.querySelector('[data-k="chat-find"]') ?? main.querySelector('input[type="search"]'))?.focus(),
  }[e.key.toLowerCase()];
  if (!act || (e.repeat && act === refresh)) return;
  e.preventDefault();
  act();
});
$("keys").addEventListener("click", showKeys);
$("dialog").addEventListener("click", (e) => e.target === e.currentTarget && e.currentTarget.close()); // 点在窗口外面

// ---- 自动更新：看得见时总览 45 秒、对话 15 秒一次 ----
let overviewAt = 0;
let chatAt = 0;
pollWhileVisible(() => {
  overviewAt = chatAt = Date.now();
  refreshTimes();
  loadOverview(true);
  if (chat) poll(chat);
}, () => {
  const now = Date.now();
  if (now - overviewAt >= 45e3) {
    overviewAt = now;
    loadOverview();
  }
  if (now - chatAt >= 15e3) {
    chatAt = now;
    refreshTimes();
    if (chat) poll(chat);
  }
}, 3e3);
renderPage();

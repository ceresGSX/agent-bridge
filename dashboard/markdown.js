/**
 * Markdown → DOM。消息是不可信内容：只用 createElement 和文本节点，从不拼 HTML 字符串；
 * 链接只允许 http / https / mailto；图片不加载，只给链接。
 */

export function safeUrl(raw) {
  try {
    const url = new URL(raw);
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

const node = (tag, ...kids) => {
  const el = document.createElement(tag);
  el.append(...kids);
  return el;
};

function link(text, raw) {
  const href = safeUrl(raw);
  if (!href) return node("span", text);
  const a = node("a", text);
  a.href = href;
  a.title = href; // 文字和真实地址可能不一致，悬停能看到
  a.target = "_blank";
  a.rel = "noopener noreferrer nofollow";
  return a;
}

// 每种写法都限制在一行、限制长度，避免恶意内容让正则跑很久
const INLINE = new RegExp(
  [
    /\\([\\`*_{}[\]()#+\-.!|~>])/, // 1 转义
    /(`{1,3})([^\n]{1,2000}?)\2(?!`)/, // 2,3 行内代码
    /(!?)\[([^\]\n]{0,500})\]\(<?([^\s()<>]{1,2000}(?:\([^\s()<>]{0,200}\)[^\s()<>]{0,500})?)>?(?:\s"[^"\n]{0,200}")?\)/, // 4,5,6 链接和图片
    /(https?:\/\/[^\s<>"'`，。；、！？）】》」]{1,2000})/, // 7 网址
    /\*\*(?=\S)([^\n]{1,1000}?\S|\S)\*\*/, // 8 粗体
    /~~(?=\S)([^\n]{1,1000}?)~~/, // 9 删除线
    /(?<![\w*])\*(?=[^\s*])([^*\n]{1,500})\*(?![\w*])/, // 10 斜体
    /(?<!\w)_(?=[^\s_])([^_\n]{1,500})_(?!\w)/, // 11 斜体
  ].map((r) => r.source).join("|"),
  "g",
);

function inline(text, depth = 0) {
  const out = [];
  if (depth > 4) return [text];
  let last = 0;
  for (const m of text.matchAll(INLINE)) {
    out.push(text.slice(last, m.index));
    last = m.index + m[0].length;
    if (m[1]) out.push(m[1]);
    else if (m[2]) out.push(node("code", m[3].trim() || m[3]));
    else if (m[6]) out.push(m[4] ? link(`图片：${m[5] || "未命名"}`, m[6]) : link(m[5] || m[6], m[6]));
    else if (m[7]) {
      const tail = m[7].match(/[.,;:!?)\]*_]{1,10}$/)?.[0] ?? "";
      const url = m[7].slice(0, m[7].length - tail.length);
      out.push(link(url, url), tail);
    } else if (m[8]) out.push(node("strong", ...inline(m[8], depth + 1)));
    else if (m[9]) out.push(node("del", ...inline(m[9], depth + 1)));
    else out.push(node("em", ...inline(m[10] ?? m[11], depth + 1)));
  }
  out.push(text.slice(last));
  return out.filter((x) => x !== "");
}

const lines = (rows) => rows.flatMap((row, i) => (i ? [node("br"), ...inline(row)] : inline(row)));
const cells = (row) => row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim());

const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([\w+#.-]*)[^`]*$/;
const HEADING = /^ {0,3}(#{1,6})\s+(.+)$/;
const RULE = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
const ITEM = /^(\s*)([-*+•]|\d{1,9}[.)])\s+(.*)$/;
const isTableRule = (row = "") => row.includes("|") && row.includes("-") && row.length < 2000 && cells(row).every((c) => /^:?-+:?$/.test(c));
const startsBlock = (row) => FENCE.test(row) || HEADING.test(row) || RULE.test(row) || ITEM.test(row) || /^\s{0,3}>/.test(row);

function list(rows, start, depth) {
  const first = rows[start].match(ITEM);
  const base = first[1].length;
  const ordered = /\d/.test(first[2]);
  const el = document.createElement(ordered ? "ol" : "ul");
  if (ordered) el.start = parseInt(first[2], 10);
  let i = start;
  while (i < rows.length) {
    const m = rows[i].match(ITEM);
    if (!m || m[1].length < base || (m[1].length < base + 2 && /\d/.test(m[2]) !== ordered)) break;
    const body = [m[3]];
    const indent = m[1].length + 2;
    i += 1;
    // 缩进更深的行都归这一项；空行之后仍有缩进才继续
    while (i < rows.length) {
      const pad = rows[i].match(/^\s*/)[0].length;
      if (rows[i].trim() ? pad >= indent : /^\s{2,}\S/.test(rows[i + 1] ?? "") && (rows[i + 1].match(/^\s*/)[0].length >= indent)) {
        body.push(rows[i].slice(Math.min(pad, indent)));
        i += 1;
      } else break;
    }
    const li = document.createElement("li");
    const task = body[0].match(/^\[([ xX])\]\s+(.*)$/);
    if (task) {
      body[0] = task[2];
      li.className = "todo";
      li.append(node("span", task[1] === " " ? "☐ " : "☑ "));
    }
    const [head, ...rest] = body;
    li.append(...inline(head));
    if (rest.length) li.append(...blocks(rest, depth + 1));
    el.append(li);
    while (i < rows.length && !rows[i].trim() && ITEM.test(rows[i + 1] ?? "")) i += 1;
  }
  return [el, i];
}

function blocks(rows, depth = 0) {
  const out = [];
  let i = 0;
  while (i < rows.length) {
    const row = rows[i];
    let m;
    if (!row.trim()) {
      i += 1;
    } else if ((m = row.match(FENCE))) {
      const end = rows.findIndex((r, j) => j > i && r.trim().startsWith(m[1]) && !r.trim().replace(/[`~]/g, ""));
      const stop = end < 0 ? rows.length : end; // 没有收尾就一直算到最后
      const pre = node("pre", node("code", rows.slice(i + 1, stop).join("\n")));
      pre.tabIndex = 0; // 太宽时可以用键盘横向滚动
      out.push(pre);
      i = stop + 1;
    } else if ((m = row.match(HEADING))) {
      out.push(node(`h${Math.min(m[1].length + 2, 6)}`, ...inline(m[2].trim())));
      i += 1;
    } else if (RULE.test(row)) {
      out.push(node("hr"));
      i += 1;
    } else if (/^\s{0,3}>/.test(row) && depth < 6) {
      const quoted = [];
      while (i < rows.length && /^\s{0,3}>/.test(rows[i])) quoted.push(rows[i++].replace(/^\s{0,3}>\s?/, ""));
      out.push(node("blockquote", ...blocks(quoted, depth + 1)));
    } else if (ITEM.test(row) && depth < 6) {
      const [el, next] = list(rows, i, depth);
      out.push(el);
      i = next;
    } else if (row.includes("|") && isTableRule(rows[i + 1])) {
      const head = cells(row);
      const table = node("table", node("thead", node("tr", ...head.map((c) => node("th", ...inline(c))))));
      const body = node("tbody");
      for (i += 2; i < rows.length && rows[i].includes("|") && rows[i].trim(); i += 1) {
        const row = cells(rows[i]);
        body.append(node("tr", ...head.map((_, k) => node("td", ...inline(row[k] ?? "")))));
      }
      table.append(body);
      const wrap = node("div", table);
      wrap.className = "table-wrap";
      wrap.tabIndex = 0;
      out.push(wrap);
    } else {
      const para = [row.trim()];
      i += 1;
      while (i < rows.length && rows[i].trim() && !startsBlock(rows[i])) para.push(rows[i++].trim());
      out.push(node("p", ...lines(para)));
    }
  }
  return out;
}

export function renderMarkdown(text) {
  const root = node("div", ...blocks(String(text ?? "").replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n")));
  root.className = "md";
  return root;
}

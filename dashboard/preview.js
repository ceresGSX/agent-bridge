/** 文件预览。能不能预览、按什么类型显示，都由看板程序按扩展名决定（文件信息里的 preview）。 */
import { files } from "./state.js";
import { copyButton, h, markdown, openDialog, size } from "./ui.js";

const BIG_MARKDOWN = 200e3; // 再长就按纯文本显示，免得页面卡住

const link = (href, label) => h("a", { href, target: "_blank", rel: "noopener" }, label);
const downloadUrl = (hub) => `/api/files/download?${new URLSearchParams({ via: hub.via, key: hub.key })}`;

/** 附件对应的 Hub 文件和本机文件。unsure：文件列表没读全，不能说“已经没有了”。 */
export function findFiles(key, hub, taskId) {
  const name = key.split("/").pop();
  return {
    name,
    live: files?.hub.files.find((f) => f.key === key && f.hub === hub),
    local: files?.local.files.find((f) => f.task_id === taskId && f.name === name),
    unsure: !files || files.hub.error || files.hub.problems.length || files.hub.truncated,
  };
}

/** 预览、下载、复制路径。hub 至少要有 via 和 key；本机有的就读本机的，不用再问 Hub。 */
export function fileActions(name, hub, local) {
  const from = local ?? hub;
  const url = local ? `/api/local-downloads/preview?${new URLSearchParams({ id: local.id })}`
    : hub && `/api/files/preview?${new URLSearchParams({ via: hub.via, key: hub.key })}`;
  const others = () => [hub && link(downloadUrl(hub), "下载"), local && copyButton("复制路径", local.path)];
  const kind = from?.preview;
  return [
    kind === "big" && h("span", { class: "soft" }, "太大，不能预览"),
    kind === "pdf" && h("a", { href: url, target: "_blank", rel: "noopener", title: "在新标签页打开" }, "预览 ↗"),
    ["text", "markdown", "json", "image"].includes(kind) && h("button", { type: "button", "data-k": `see-${url}`, onclick: () => preview(name, kind, url, from, others) }, "预览"),
    ...others(),
  ];
}

/** 中文 Windows 上的文本常常不是 UTF-8。 */
export function decode(buffer) {
  const [a, b] = new Uint8Array(buffer, 0, Math.min(2, buffer.byteLength));
  if (a === 0xff && b === 0xfe) return new TextDecoder("utf-16le").decode(buffer);
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(buffer);
  } catch {
    return new TextDecoder("gb18030").decode(buffer);
  }
}

/** 只重排缩进，不改内容：JSON.parse 再输出会让很长的编号变样。不是有效的 JSON 时抛错。 */
export function formatJson(text) {
  JSON.parse(text);
  let out = "";
  let depth = 0;
  let before = "";
  const line = () => `\n${"  ".repeat(Math.min(depth, 40))}`;
  for (const [token] of text.matchAll(/"[^"\\]*(?:\\.[^"\\]*)*"|[{}[\],:]|[^\s{}[\],:"]+/g)) {
    const closes = token === "}" || token === "]";
    if (closes) depth -= 1;
    if (before && ("{[,".includes(before) ? !(closes && before !== ",") : closes)) out += line();
    out += token === ":" ? ": " : token;
    if (token === "{" || token === "[") depth += 1;
    before = token;
  }
  return out;
}

function show(kind, buffer) {
  const text = decode(buffer);
  if (text.includes("\0")) return h("p", { class: "note" }, "这个文件不是文本，不能预览，请下载后打开。");
  if (!text.trim()) return h("p", { class: "note" }, "文件是空的。");
  if (kind === "markdown" && text.length <= BIG_MARKDOWN) return markdown(text);
  let shown = text;
  let note = kind === "markdown" ? "文件较长，按纯文本显示。" : "";
  if (kind === "json") {
    try {
      shown = formatJson(text);
    } catch {
      note = "这不是有效的 JSON，按原样显示。";
    }
  }
  return [note && h("p", { class: "note warn" }, note), h("div", { class: "code" }, h("pre", { tabindex: "0" }, h("code", {}, shown)), copyButton("复制", text))];
}

async function preview(name, kind, url, from, others) {
  const body = h("div", { class: "preview" }, h("p", { class: "note" }, "正在读取…"));
  openDialog(name, h("p", { class: "acts small" }, h("span", { class: "soft" }, `${size(from.size)}，${from.path ? "本机文件" : "Hub 上的文件"}`), others()), body);
  const fail = (text) => body.replaceChildren(h("p", { class: "note warn" }, `${text}。`));
  const read = async () => {
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) throw new Error(await r.text());
    return r;
  };
  const offline = (e) => fail(e instanceof TypeError ? "看板程序没有回应" : e.message);
  if (kind === "image") {
    const img = h("img", { src: url, alt: name });
    img.addEventListener("load", () => body.replaceChildren(img));
    img.addEventListener("error", () => read().then(() => fail("图片打不开，可能已损坏"), offline)); // 再问一次，拿到原因
    return;
  }
  try {
    body.replaceChildren(...[show(kind, await (await read()).arrayBuffer())].flat().filter(Boolean));
  } catch (e) {
    offline(e);
  }
}

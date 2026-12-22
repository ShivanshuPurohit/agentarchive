// Zero-dependency Markdown, syntax highlighting, unified diff, and ANSI rendering.

export function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeHref(url) {
  const trimmed = String(url || "").trim();
  return /^(https?:|mailto:|#)/i.test(trimmed) ? trimmed : "#";
}

// ── Lightweight Syntax Highlighter ──────────────────────────────────────────

const LANG_KEYWORDS = {
  py: /\b(?:and|as|assert|async|await|break|class|continue|def|del|elif|else|except|False|finally|for|from|global|if|import|in|is|lambda|None|nonlocal|not|or|pass|raise|return|True|try|while|with|yield)\b/g,
  js: /\b(?:async|await|break|case|catch|class|const|continue|default|delete|do|else|export|extends|false|finally|for|from|function|if|import|in|instanceof|let|new|null|of|return|static|super|switch|this|throw|true|try|typeof|undefined|var|void|while|yield)\b/g,
  rs: /\b(?:as|async|await|break|const|continue|crate|dyn|else|enum|extern|false|fn|for|if|impl|in|let|loop|match|mod|move|mut|pub|ref|return|self|Self|static|struct|super|trait|true|type|unsafe|use|where|while)\b/g,
  c: /\b(?:auto|bool|break|case|char|const|continue|default|do|double|else|enum|extern|false|float|for|goto|if|inline|int|long|namespace|nullptr|NULL|register|return|short|signed|sizeof|static|struct|switch|template|this|true|typedef|typename|union|unsigned|using|virtual|void|volatile|while|__global__|__device__|__shared__|__host__)\b/g,
  sh: /\b(?:case|do|done|elif|else|esac|export|fi|for|function|if|in|local|readonly|return|set|then|unset|until|while|cd|echo|grep|rg|sed|awk|cat|head|tail|find|ls|git|python3|uv|npm|cargo|ssh)\b/g,
  sql: /\b(?:SELECT|FROM|WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|LIMIT|OFFSET|INSERT|INTO|VALUES|UPDATE|SET|DELETE|CREATE|TABLE|INDEX|DROP|ALTER|AND|OR|NOT|IN|IS|NULL|AS|DISTINCT|COUNT|SUM|AVG|MIN|MAX|UNION|ALL|CASE|WHEN|THEN|ELSE|END|PRAGMA|VACUUM)\b/gi,
};

function langGroup(lang) {
  const l = String(lang || "").toLowerCase();
  if (["python", "py"].includes(l)) return "py";
  if (["javascript", "js", "jsx", "typescript", "ts", "tsx"].includes(l)) return "js";
  if (["rust", "rs"].includes(l)) return "rs";
  if (["c", "cpp", "c++", "cc", "h", "hpp", "cuda", "cu"].includes(l)) return "c";
  if (["bash", "sh", "zsh", "shell"].includes(l)) return "sh";
  if (["sql", "sqlite"].includes(l)) return "sql";
  if (["json", "jsonc"].includes(l)) return "json";
  if (["diff", "patch"].includes(l)) return "diff";
  return "";
}

export function highlightCode(text, lang = "") {
  const src = String(text ?? "");
  const group = langGroup(lang);
  if (!group || src.length > 80000) return esc(src);

  if (group === "diff") {
    return src.split("\n").map((line) => {
      if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add-inline" style="color:var(--diff-add-fg)">${esc(line)}</span>`;
      if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del-inline" style="color:var(--diff-del-fg)">${esc(line)}</span>`;
      if (line.startsWith("@@")) return `<span class="tok-fn">${esc(line)}</span>`;
      return esc(line);
    }).join("\n");
  }

  if (group === "json") {
    const tokenRe = /("(?:\\.|[^"\\])*"\s*:)|("(?:\\.|[^"\\])*")|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;
    let out = "", last = 0, m;
    while ((m = tokenRe.exec(src))) {
      out += esc(src.slice(last, m.index));
      if (m[1]) out += `<span class="tok-fn">${esc(m[1])}</span>`;
      else if (m[2]) out += `<span class="tok-str">${esc(m[2])}</span>`;
      else if (m[3]) out += `<span class="tok-kw">${esc(m[3])}</span>`;
      else if (m[4]) out += `<span class="tok-num">${esc(m[4])}</span>`;
      last = tokenRe.lastIndex;
    }
    return out + esc(src.slice(last));
  }

  const hashComment = group === "py" || group === "sh";
  const slashComment = group === "js" || group === "rs" || group === "c";
  const dashComment = group === "sql";
  const kwRe = LANG_KEYWORDS[group];

  const parts = [];
  if (slashComment) parts.push("(\\/\\/[^\\n]*|\\/\\*[\\s\\S]*?\\*\\/)");
  else if (hashComment) parts.push("(#[^\\n]*)");
  else if (dashComment) parts.push("(--[^\\n]*)");
  else parts.push("(?!)");
  parts.push(`("(?:\\\\.|[^"\\\\\\n])*"|'(?:\\\\.|[^'\\\\\\n])*'|\`(?:\\\\.|[^\`\\\\])*\`)`);
  parts.push(`((?<![\\w\\-./])(?:0x[0-9a-fA-F_]+|\\d+(?:\\.\\d+)?)(?![\\w\\-./]))`);
  const master = new RegExp(parts.join("|"), "g");

  let out = "", last = 0, m;
  const highlightPlain = (segment) => {
    const escaped = esc(segment);
    if (!kwRe) return escaped;
    kwRe.lastIndex = 0;
    return escaped.replace(kwRe, (w) => `<span class="tok-kw">${w}</span>`);
  };
  while ((m = master.exec(src))) {
    if (m.index > last) out += highlightPlain(src.slice(last, m.index));
    if (m[1]) out += `<span class="tok-com">${esc(m[1])}</span>`;
    else if (m[2]) out += `<span class="tok-str">${esc(m[2])}</span>`;
    else if (m[3]) out += `<span class="tok-num">${esc(m[3])}</span>`;
    last = master.lastIndex;
  }
  if (last < src.length) out += highlightPlain(src.slice(last));
  return out;
}

// ── Inline Markdown ─────────────────────────────────────────────────────────

function renderInline(raw) {
  const codeSlots = [];
  let text = String(raw || "").replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${esc(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  text = esc(text);

  // Links: [label](url)
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const href = safeHref(url.replace(/&amp;/g, "&"));
    return `<a href="${esc(href)}" target="_blank" rel="noreferrer noopener">${label}</a>`;
  });

  // Bare URLs
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<.,;:!?)])/g, (full, pre, url) => {
    return `${pre}<a href="${url}" target="_blank" rel="noreferrer noopener">${url}</a>`;
  });

  // Bold, italic, strikethrough
  text = text.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/__([^_\n]+)__/g, "<strong>$1</strong>");
  text = text.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  text = text.replace(/(^|[^\w])\*([^*\n]+)\*(?!\w)/g, "$1<em>$2</em>");

  return text.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSlots[Number(i)]);
}

function renderCsvTable(text) {
  const rows = String(text || "").trim().split(/\r?\n/).filter(Boolean).slice(0, 100).map((line) => {
    const cols = [];
    let cur = "", inQ = false;
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (inQ) {
        if (ch === '"' && line[i + 1] === '"') { cur += '"'; i++; }
        else if (ch === '"') inQ = false;
        else cur += ch;
      } else if (ch === '"') inQ = true;
      else if (ch === ",") { cols.push(cur); cur = ""; }
      else cur += ch;
    }
    cols.push(cur);
    return cols;
  });
  if (!rows.length) return "";
  const head = rows[0].map((c) => `<th>${esc(c.trim())}</th>`).join("");
  const body = rows.slice(1).map((r) => `<tr>${r.map((c) => `<td>${esc(c.trim())}</td>`).join("")}</tr>`).join("");
  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

function renderCodeBlock(content, lang) {
  const cleanLang = String(lang || "").trim().toLowerCase();
  const body = String(content || "").replace(/\n$/, "");
  if (cleanLang === "csv") return renderCsvTable(body);
  const label = cleanLang || "text";
  let extra = "";
  if (cleanLang === "html" || cleanLang === "svg") {
    const doc = `<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; base-uri 'none'"><style>body{font:14px system-ui;padding:12px;margin:0;overflow-wrap:anywhere}img,svg{max-width:100%}</style>${body.replace(/<script[\s\S]*?<\/script>/gi, "")}`;
    extra = `<details class="raw-disclosure"><summary>Preview ${esc(cleanLang.toUpperCase())}</summary><iframe class="html-preview-frame" sandbox="" referrerpolicy="no-referrer" srcdoc="${esc(doc)}"></iframe></details>`;
  }
  const block = `<div class="code-block"><div class="cmd-bar"><span>${esc(label)}</span><button class="copy-btn" data-copy="${esc(body)}">Copy</button></div><pre><code>${highlightCode(body, cleanLang)}</code></pre></div>${extra}`;
  if (cleanLang === "json" || cleanLang === "jsonc") {
    const nLines = body.split("\n").length;
    if (nLines > 6) {
      return `<details class="raw-disclosure"><summary>JSON · ${nLines} lines</summary>${block}</details>`;
    }
  }
  return block;
}

// ── Block Markdown Renderer ─────────────────────────────────────────────────

export function renderMarkdown(source) {
  const text = String(source ?? "").replace(/\r\n?/g, "\n");
  if (!text.trim()) return "";

  const lines = text.split("\n");
  const out = [];
  let i = 0;

  const isTableSep = (line) => /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
  const splitRow = (line) => line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());

  while (i < lines.length) {
    const line = lines[i];

    // Blank line
    if (!line.trim()) { i++; continue; }

    // Fenced code block (``` or ~~~)
    const fence = line.match(/^(\s*)(`{3,}|~{3,})(.*)$/);
    if (fence) {
      const marker = fence[2][0];
      const len = fence[2].length;
      const lang = fence[3].trim().split(/\s+/)[0] || "";
      const codeLines = [];
      i++;
      while (i < lines.length) {
        const end = lines[i].match(new RegExp(`^\\s*${marker}{${len},}\\s*$`));
        if (end) { i++; break; }
        codeLines.push(lines[i]);
        i++;
      }
      out.push(renderCodeBlock(codeLines.join("\n"), lang));
      continue;
    }

    // Horizontal rule
    if (/^\s*(?:[-*_]\s*){3,}$/.test(line)) {
      out.push("<hr>");
      i++;
      continue;
    }

    // Heading
    const heading = line.match(/^\s*(#{1,4})\s+(.*)$/);
    if (heading) {
      const lvl = heading[1].length;
      out.push(`<h${lvl}>${renderInline(heading[2].replace(/\s+#+\s*$/, ""))}</h${lvl}>`);
      i++;
      continue;
    }

    // Blockquote
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      out.push(`<blockquote>${renderMarkdown(qLines.join("\n"))}</blockquote>`);
      continue;
    }

    // GFM Table
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const headers = splitRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      const ths = headers.map((h) => `<th>${renderInline(h)}</th>`).join("");
      const trs = rows.map((r) => `<tr>${headers.map((_, ci) => `<td>${renderInline(r[ci] || "")}</td>`).join("")}</tr>`).join("");
      out.push(`<table><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table>`);
      continue;
    }

    // Unordered / Ordered List (with nested indented code blocks)
    const listStart = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
    if (listStart) {
      const ordered = /\d+\./.test(listStart[2]);
      const tag = ordered ? "ol" : "ul";
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!m || (/\d+\./.test(m[2]) !== ordered)) break;
        const itemLines = [m[3]];
        i++;
        while (i < lines.length) {
          if (!lines[i].trim()) {
            if (i + 1 < lines.length && /^\s{2,}/.test(lines[i + 1])) {
              itemLines.push("");
              i++;
              continue;
            }
            break;
          }
          if (/^\s{2,}/.test(lines[i]) && !/^\s*([-*+]|\d+\.)\s+/.test(lines[i])) {
            itemLines.push(lines[i].replace(/^\s{2,4}/, ""));
            i++;
          } else {
            break;
          }
        }
        const body = itemLines.length > 1 && itemLines.some((l) => /^```/.test(l))
          ? renderMarkdown(itemLines.join("\n"))
          : renderInline(itemLines.join(" "));
        items.push(`<li>${body}</li>`);
      }
      out.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }

    // Paragraph
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\s*(?:```|~~~|#{1,4}\s|>\s?|[-*+]\s|\d+\.\s|(?:[-*_]\s*){3,}$)/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))
    ) {
      para.push(lines[i]);
      i++;
    }
    if (para.length) {
      out.push(`<p>${para.map(renderInline).join("<br>")}</p>`);
    } else {
      i++;
    }
  }

  return `<div class="md">${out.join("")}</div>`;
}

// ── ANSI Terminal Output Renderer ───────────────────────────────────────────

export function applyTerminalControls(raw) {
  const text = String(raw ?? "").replace(/\r\n/g, "\n");
  if (!text.includes("\r") && !/\x1b\[\d*[A-D]/.test(text)) return text;
  const lines = [""];
  let row = 0;
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\n") {
      row++;
      if (row >= lines.length) lines.push("");
      i++;
    } else if (ch === "\r") {
      lines[row] = "";
      i++;
    } else if (ch === "\x1b" && text[i + 1] === "[") {
      const m = text.slice(i).match(/^\x1b\[(\d*)([A-Za-z])/);
      if (m) {
        const n = Number(m[1] || "1");
        if (m[2] === "A") row = Math.max(0, row - n);
        else if (m[2] === "B") { row += n; while (lines.length <= row) lines.push(""); }
        else if (m[2] === "K") lines[row] = "";
        else if (m[2] === "m") lines[row] += m[0];
        i += m[0].length;
        continue;
      }
      i++;
    } else {
      lines[row] += ch;
      i++;
    }
  }
  return lines.join("\n");
}

export function renderAnsi(raw) {
  const normalized = applyTerminalControls(raw);
  const re = /\x1b\[([0-9;]*)m/g;
  let out = "", last = 0, m;
  let classes = [];
  const flush = (chunk) => {
    if (!chunk) return;
    if (classes.length) out += `<span class="${classes.join(" ")}">${esc(chunk)}</span>`;
    else out += esc(chunk);
  };
  while ((m = re.exec(normalized))) {
    flush(normalized.slice(last, m.index));
    const codes = (m[1] || "0").split(";").map(Number);
    for (const code of codes) {
      if (code === 0) classes = [];
      else if (code === 1) classes.push("ansi-bold");
      else if (code === 2) classes.push("ansi-dim");
      else if ((code >= 30 && code <= 37) || (code >= 90 && code <= 97)) {
        classes = classes.filter((c) => !/^ansi-(?:3|9)\d$/.test(c));
        classes.push(`ansi-${code}`);
      }
    }
    last = re.lastIndex;
  }
  flush(normalized.slice(last));
  return out;
}

// ── Unified Diff Renderer (LCS + Patch text) ────────────────────────────────

export function buildLineDiff(oldText, newText) {
  const a = String(oldText ?? "").split("\n");
  const b = String(newText ?? "").split("\n");
  if (a.length * b.length > 250000) {
    return [
      ...a.map((line) => ({ type: "del", text: line })),
      ...b.map((line) => ({ type: "add", text: line })),
    ];
  }
  const m = a.length, n = b.length;
  const dp = Array.from({ length: m + 1 }, () => new Int32Array(n + 1));
  for (let i = m - 1; i >= 0; i--) {
    for (let j = n - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const ops = [];
  let i = 0, j = 0;
  while (i < m && j < n) {
    if (a[i] === b[j]) { ops.push({ type: "ctx", text: a[i] }); i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { ops.push({ type: "del", text: a[i] }); i++; }
    else { ops.push({ type: "add", text: b[j] }); j++; }
  }
  while (i < m) ops.push({ type: "del", text: a[i++] });
  while (j < n) ops.push({ type: "add", text: b[j++] });
  return ops;
}

export function renderDiffOps(ops, header = "") {
  const rows = ops.map((op) => {
    const sign = op.type === "add" ? "+" : op.type === "del" ? "-" : op.type === "hunk" ? "" : " ";
    return `<div class="diff-line ${op.type}"><span class="diff-sign">${sign}</span><span>${esc(op.text)}</span></div>`;
  }).join("");
  const bar = header ? `<div class="cmd-bar"><span>${esc(header)}</span></div>` : "";
  return `<div class="diff-box">${bar}<div class="diff-body">${rows}</div></div>`;
}

export function renderUnifiedPatch(patchText, header = "") {
  const ops = String(patchText || "").split("\n").map((line) => {
    if (line.startsWith("@@") || line.startsWith("*** ")) return { type: "hunk", text: line };
    if (line.startsWith("+") && !line.startsWith("+++")) return { type: "add", text: line.slice(1) };
    if (line.startsWith("-") && !line.startsWith("---")) return { type: "del", text: line.slice(1) };
    return { type: "ctx", text: line.startsWith(" ") ? line.slice(1) : line };
  });
  return renderDiffOps(ops, header);
}

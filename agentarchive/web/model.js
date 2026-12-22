// Transcript normalization, Claude Desktop tool grouping, and receipt parsing.

export const parse = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

export const millis = (value) => {
  const n = Date.parse(value);
  return Number.isFinite(n) ? n : null;
};

export const elapsed = (ms) =>
  ms < 1000
    ? `${Math.round(ms)}ms`
    : ms < 60000
      ? `${(ms / 1000).toFixed(1)}s`
      : `${Math.floor(ms / 60000)}m ${Math.round((ms % 60000) / 1000)}s`;

export const displayValue = (value) =>
  typeof value === "string" ? value : JSON.stringify(value, null, 2);

const shortName = (p) => String(p || "").split("/").filter(Boolean).slice(-1)[0] || String(p || "");

export function cleanUserContent(text) {
  const raw = String(text ?? "");
  // Unwrap Claude Desktop <pasted_content id="...">...</pasted_content> (paired or split across blocks)
  return raw
    .replace(/<pasted_content\b[^>]*>\s*([\s\S]*?)\s*<\/pasted_content>/gi, (_, inner) => `\n${inner.trim()}\n`)
    .replace(/<\/?pasted_content\b[^>]*>/gi, "")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export function jsonSequence(text) {
  const values = [];
  let start = -1, depth = 0, quoted = false, escaped = false, end = 0;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (start < 0) {
      if (!/\s/.test(c)) {
        if (c !== "{" && c !== "[") return null;
        start = i;
        depth = 1;
      }
      continue;
    }
    if (quoted) {
      if (escaped) escaped = false;
      else if (c === "\\") escaped = true;
      else if (c === '"') quoted = false;
      continue;
    }
    if (c === '"') quoted = true;
    else if (c === "{" || c === "[") depth++;
    else if (c === "}" || c === "]") {
      if (--depth === 0) {
        const value = parse(text.slice(start, i + 1));
        if (value === null) return null;
        values.push(value);
        start = -1;
        end = i + 1;
      }
    }
  }
  return values.length && !text.slice(end).trim() ? values : null;
}

export function receiptStatus(text) {
  const decoded = parse(text);
  if (decoded && typeof decoded === "object") {
    if (
      decoded.isError ||
      decoded.is_error ||
      (Number.isInteger(decoded.exit_code) && decoded.exit_code !== 0)
    ) return "error";
    if (decoded.session_id != null && decoded.exit_code == null) return "yielded";
  }
  const exit = /(?:Process|Command) exited with code\s+(-?\d+)/i.exec(text);
  if ((exit && Number(exit[1]) !== 0) || /Script failed/i.test(text)) return "error";
  if (/(?:Script running with cell ID|Process running with session ID)/i.test(text)) return "yielded";
  return "done";
}

export function resultReceipts(text) {
  const envelope = /^(?:Chunk ID:|Wall time:|Script completed|Script running|Script failed)[\s\S]*?\b(?:Output|Final output):\s*([\s\S]*)$/i.exec(text);
  const body = envelope ? envelope[1] : text;
  const decoded = jsonSequence(body);
  const values = decoded || [body];
  return values.map((value) => {
    const wrapped = value && typeof value === "object" && value.status === "fulfilled";
    const payload = wrapped ? value.value : value;
    const metadata = payload && typeof payload === "object" ? payload : {};
    const output = metadata.output ?? metadata.content ?? payload;
    return {
      index: wrapped && Number.isInteger(value.i) ? value.i : null,
      payload,
      output,
      exit: metadata.exit_code,
      seconds: metadata.wall_time_seconds,
      status: receiptStatus(displayValue(payload)),
    };
  });
}

function cleanCommandLabel(cmd) {
  const line = String(cmd || "").trim().split("\n")[0].trim();
  const stripped = line.replace(/^cd\s+(?:'[^']*'|"[^"]*"|\S+)\s*&&\s*/i, "");
  return stripped.length > 96 ? stripped.slice(0, 95) + "…" : stripped;
}

const INTERNAL_HIDDEN_TOOLS = new Set([
  "mcp__ccd_turn__update_plan",
  "mcp__ccd_turn__wrap_up",
  "mcp__ccd_session__mark_chapter",
  "todowrite",
  "todo_write",
]);

export function isHiddenInternalTool(item) {
  const name = String(item?.tool_name || "").toLowerCase();
  return INTERNAL_HIDDEN_TOOLS.has(name);
}

function isMemoryRecall(nameKey, input, command, path) {
  if (/memory_read|memory_list|recall_memory/.test(nameKey)) return true;
  const target = String(command || path || "");
  if (/\/\.claude\/projects\/[^/\s]+\/memory\b|\/MEMORY\.md\b/i.test(target)) return true;
  const desc = String(input?.description || "");
  if (/\bmemor(?:y|ies)\b/i.test(desc) && /\bread|recall|check|list/i.test(desc)) return true;
  return false;
}

export function toolModel(item, parts = item.components || []) {
  const request = parts.find((p) => p.phase === "request") || {};
  const input = parse(request.text_preview) ?? request.text_preview ?? "";
  const name = item.tool_name || request.tool_name || "Tool";
  const key = name.toLowerCase();
  const command = input?.cmd ?? input?.command ?? input?.CommandLine;
  const filePath = input?.file_path || input?.path || input?.Path || input?.TargetFile || "";
  const isScript = /(?:^|__)exec$|functions\.exec/.test(key) && typeof input === "string";

  let category = "other";
  let kind = "generic";
  if (isMemoryRecall(key, input, command, filePath)) {
    category = "memory";
    kind = command != null ? "shell" : "read";
  } else if (isScript) {
    category = "bash";
    kind = "script";
  } else if (command != null || /bash|exec_command|write_stdin|run_command|power_shell/.test(key)) {
    category = "bash";
    kind = "shell";
  } else if (/edit|write|apply_patch|replace_file_content|notebook_edit/.test(key)) {
    category = "edit";
    kind = "diff";
  } else if (/read|view_file|view_image|view_code_item/.test(key)) {
    category = "read";
    kind = "read";
  } else if (/search_web|web_?search|web_?fetch|read_url/.test(key)) {
    category = "web";
    kind = "search";
  } else if (/search|grep|glob|find_by_name|list_dir/.test(key)) {
    category = "search";
    kind = "search";
  } else if (/spawn|agent|task|subagent/.test(key)) {
    category = "agent";
    kind = "agent";
  }

  const results = parts.filter((p) => !["request", "start"].includes(p.phase));
  const resultParts = results.filter((p) => p.phase === "result");
  const output = resultParts.map((p) => p.text_preview).join("\n");
  const lastResult = resultParts.at(-1);
  const status =
    item.status === "error"
      ? "error"
      : lastResult
        ? receiptStatus(lastResult.text_preview || "")
        : results.some((p) => p.phase === "lifecycle" && p.status)
          ? "done"
          : "unresolved";

  const start = parts.find((p) => p.phase === "start");
  const end = [...parts].reverse().find((p) => p.phase === "lifecycle") || lastResult;
  const from = millis((start || request).timestamp);
  const to = millis(end?.timestamp);
  const timing = from != null && to != null && to >= from
    ? { from, to, ms: to - from }
    : null;

  // Human-readable Claude Desktop step label
  const desc = item.description || request.description || input?.description || input?.toolSummary || input?.Description || "";
  let label = desc;
  if (!label) {
    if (kind === "read" && filePath) label = `Read ${shortName(filePath)}`;
    else if (kind === "diff" && filePath) label = `${/write/i.test(key) ? "Wrote" : "Edited"} ${shortName(filePath)}`;
    else if (kind === "search") {
      const q = input?.pattern || input?.Pattern || input?.query || input?.Query || "";
      label = q ? `Searched for "${String(q).slice(0, 64)}"` : (filePath ? `Listed ${shortName(filePath)}` : name);
    } else if (kind === "agent") {
      label = input?.Role || input?.subagent_type || input?.prompt?.slice(0, 72) || "Ran subagent";
    } else if (command != null) {
      label = cleanCommandLabel(command);
    } else if (isScript) {
      const firstCall = /tools\.(\w+)/.exec(input);
      label = firstCall ? `Ran ${firstCall[1]} script` : "Ran orchestration script";
    } else {
      label = item.title || name;
    }
  }

  // Extract edit/patch pairs if present
  let diffPair = null;
  if (input && typeof input === "object") {
    const oldStr = input.old_string ?? input.Target ?? input.TargetContent;
    const newStr = input.new_string ?? input.Replacement ?? input.ReplacementContent;
    if (typeof oldStr === "string" && typeof newStr === "string") {
      diffPair = { path: filePath || "file", oldStr, newStr };
    } else if (typeof input.Content === "string" && filePath && /write/i.test(key)) {
      diffPair = { path: filePath, oldStr: "", newStr: input.Content };
    } else if (typeof input.content === "string" && filePath && /write/i.test(key)) {
      diffPair = { path: filePath, oldStr: "", newStr: input.content };
    }
  }
  const rawPatch =
    typeof input === "string" && /^\*\*\* Begin Patch|^@@ /m.test(input)
      ? input
      : typeof input?.patch === "string"
        ? input.patch
        : null;

  return {
    name,
    category,
    kind,
    label,
    status,
    timing,
    input,
    request,
    results,
    resultParts,
    output,
    code: isScript ? input : command,
    cwd: input?.cwd || input?.workdir || input?.Cwd || "",
    filePath,
    diffPair,
    rawPatch,
  };
}

// ── Exact Claude Desktop Work-Group Summary Builder ─────────────────────────

export function summarizeWorkGroup(steps) {
  const counts = { memory: 0, bash: 0, read: 0, edit: 0, search: 0, web: 0, agent: 0, other: 0 };
  let failed = 0;
  let thoughts = 0;

  for (const step of steps) {
    if (step.type === "thinking") {
      thoughts++;
      continue;
    }
    const cat = step.model.category;
    counts[cat] = (counts[cat] || 0) + 1;
    if (step.model.status === "error") failed++;
  }

  const phrases = [];
  if (counts.memory) phrases.push(counts.memory === 1 ? "recalled a memory" : `recalled ${counts.memory} memories`);
  if (counts.read) phrases.push(counts.read === 1 ? "read a file" : `read ${counts.read} files`);
  if (counts.search) phrases.push(counts.search === 1 ? "searched code" : `searched ${counts.search} times`);
  if (counts.web) phrases.push(counts.web === 1 ? "searched the web" : `ran ${counts.web} web lookups`);
  if (counts.edit) phrases.push(counts.edit === 1 ? "edited a file" : `edited ${counts.edit} files`);
  if (counts.bash) phrases.push(counts.bash === 1 ? "ran a command" : `ran ${counts.bash} commands`);
  if (counts.agent) phrases.push(counts.agent === 1 ? "ran an agent" : `ran ${counts.agent} agents`);
  if (counts.other) phrases.push(counts.other === 1 ? "used a tool" : `used ${counts.other} tools`);
  if (failed) phrases.push(`${failed} failed`);

  let summary = phrases.join(", ");
  if (summary) summary = summary[0].toUpperCase() + summary.slice(1);
  else if (thoughts) summary = thoughts === 1 ? "Thought process" : `Thought ${thoughts} times`;
  else summary = "Worked";

  return { summary, thoughts, failed, toolCount: steps.length - thoughts };
}

export function thoughtPreview(text, maxChars = 96) {
  const clean = String(text || "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
  return clean.length > maxChars ? clean.slice(0, maxChars - 1) + "…" : clean;
}

// ── Group Flat API Items into Claude Desktop Visual Blocks ──────────────────

export function groupItems(items, { verbose = false } = {}) {
  const filtered = [];
  for (const item of items || []) {
    const vis = item.visibility || "verbose";
    if (!verbose && vis === "verbose") continue;
    if (!verbose && item.kind === "tool" && isHiddenInternalTool(item)) continue;
    filtered.push(item);
  }

  const blocks = [];
  let pendingWork = [];

  const flushWork = () => {
    if (!pendingWork.length) return;
    const hasTools = pendingWork.some((s) => s.type === "tool");
    if (!hasTools) {
      for (const t of pendingWork) {
        blocks.push({ type: "thinking", item: t.item, line: t.item.line });
      }
    } else {
      const meta = summarizeWorkGroup(pendingWork);
      blocks.push({
        type: "work_group",
        line: pendingWork[0].item.line,
        steps: pendingWork,
        ...meta,
      });
    }
    pendingWork = [];
  };

  for (const item of filtered) {
    if (item.kind === "tool") {
      pendingWork.push({ type: "tool", item, model: toolModel(item) });
    } else if (item.kind === "reasoning") {
      pendingWork.push({ type: "thinking", item });
    } else if (item.kind === "message" && item.role === "assistant" && !String(item.text_preview || "").trim()) {
      continue;
    } else {
      flushWork();
      blocks.push({ type: item.kind, item, line: item.line });
    }
  }
  flushWork();

  return blocks;
}

export function formatTokens(n) {
  if (n == null || !Number.isFinite(Number(n))) return "—";
  const v = Number(n);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  return String(Math.round(v));
}

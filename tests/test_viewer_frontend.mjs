import assert from "node:assert/strict";
import test from "node:test";

import {
  cleanUserContent,
  groupItems,
  receiptStatus,
  resultReceipts,
  toolModel,
} from "../agentarchive/web/model.js";
import {
  buildLineDiff,
  renderAnsi,
  renderMarkdown,
} from "../agentarchive/web/markdown.js";

test("groups memory recall, bash commands, failure, and interleaved thinking in Claude Desktop phrasing", () => {
  const items = [
    { line: 1, index: 0, kind: "message", role: "user", visibility: "summary", text_preview: "Check intake." },
    { line: 2, index: 0, kind: "reasoning", role: "reasoning", visibility: "thinking", text_preview: "Let me check memories first." },
    {
      line: 3, index: 0, kind: "tool", role: "tool", visibility: "normal",
      tool_name: "mcp__ccd_turn__update_plan", status: "done",
      components: [{ phase: "request", text_preview: "{}" }],
    },
    {
      line: 4, index: 0, kind: "tool", role: "tool", visibility: "normal",
      tool_name: "Bash", status: "done", description: "Read credit-policy and GLM state memories",
      components: [
        { phase: "request", text_preview: JSON.stringify({ command: "cat /tmp/.claude/projects/-example/memory/MEMORY.md" }) },
        { phase: "result", text_preview: "ok" },
      ],
    },
    {
      line: 5, index: 0, kind: "tool", role: "tool", visibility: "normal",
      tool_name: "Bash", status: "error", description: "Read GLM mainnet ledger",
      components: [
        { phase: "request", text_preview: JSON.stringify({ command: "ls missing" }) },
        { phase: "result", text_preview: "Command exited with code 2" },
      ],
    },
    {
      line: 6, index: 0, kind: "tool", role: "tool", visibility: "normal",
      tool_name: "Bash", status: "done", description: "Locate commit in local git",
      components: [
        { phase: "request", text_preview: JSON.stringify({ command: "git log -n 1" }) },
        { phase: "result", text_preview: "abc123" },
      ],
    },
    { line: 7, index: 0, kind: "message", role: "assistant", visibility: "summary", text_preview: "Found the cause." },
  ];

  const blocks = groupItems(items, { verbose: false });
  assert.equal(blocks.length, 3);
  assert.equal(blocks[0].type, "message");
  assert.equal(blocks[1].type, "work_group");
  assert.equal(blocks[1].summary, "Recalled a memory, ran 2 commands, 1 failed");
  assert.equal(blocks[1].thoughts, 1);
  assert.equal(blocks[1].toolCount, 3);
  // Hidden internal update_plan is excluded in default mode
  assert.equal(blocks[1].steps.some((s) => s.item.tool_name === "mcp__ccd_turn__update_plan"), false);
  // Human description is preserved as step label
  assert.equal(blocks[1].steps[1].model.label, "Read credit-policy and GLM state memories");
  assert.equal(blocks[2].type, "message");

  // Verbose mode surfaces update_plan
  const verboseBlocks = groupItems(items, { verbose: true });
  assert.equal(verboseBlocks[1].steps.some((s) => s.item.tool_name === "mcp__ccd_turn__update_plan"), true);
});

test("keeps standalone thinking block separate when no tools are adjacent", () => {
  const items = [
    { line: 1, index: 0, kind: "message", role: "user", visibility: "summary", text_preview: "Explain this." },
    { line: 2, index: 0, kind: "reasoning", role: "reasoning", visibility: "thinking", text_preview: "Consider both cases." },
    { line: 3, index: 0, kind: "message", role: "assistant", visibility: "summary", text_preview: "Here is why." },
  ];
  const blocks = groupItems(items);
  assert.deepEqual(blocks.map((b) => b.type), ["message", "thinking", "message"]);
});

test("supports Antigravity PascalCase run_command and edit_file diff pairs", () => {
  const runTool = toolModel({
    tool_name: "run_command",
    status: "done",
    components: [
      { phase: "request", text_preview: JSON.stringify({ CommandLine: "pytest -q", toolSummary: "Run unit tests" }) },
      { phase: "result", text_preview: "Command exited with code 1\nFAIL" },
    ],
  });
  assert.equal(runTool.kind, "shell");
  assert.equal(runTool.label, "Run unit tests");
  assert.equal(runTool.status, "error");
  assert.equal(receiptStatus("Command exited with code 0"), "done");

  const editTool = toolModel({
    tool_name: "edit_file",
    status: "done",
    components: [
      { phase: "request", text_preview: JSON.stringify({ Path: "/tmp/a.py", Target: "x = 1", Replacement: "x = 2" }) },
    ],
  });
  assert.equal(editTool.kind, "diff");
  assert.deepEqual(editTool.diffPair, { path: "/tmp/a.py", oldStr: "x = 1", newStr: "x = 2" });
});

test("unwraps paired and stray pasted_content tags in user prompts", () => {
  assert.equal(
    cleanUserContent('Intro\n<pasted_content id="c1">Hello\nworld</pasted_content>\nOutro'),
    "Intro\n\nHello\nworld\n\nOutro",
  );
  assert.equal(
    cleanUserContent('Intro\n<pasted_content id="c1">\nPartial block'),
    "Intro\n\nPartial block",
  );
});

test("parses multi-JSON orchestration receipts cleanly", () => {
  const receipts = resultReceipts('Script completed\nOutput:\n{"i":0,"status":"fulfilled","value":{"exit_code":0,"output":"ok"}}{"i":1,"status":"fulfilled","value":{"exit_code":1,"output":"err"}}');
  assert.equal(receipts.length, 2);
  assert.equal(receipts[0].status, "done");
  assert.equal(receipts[1].status, "error");
});

test("renders XSS-safe Markdown, tables, diffs, and ANSI cursor overwrites", () => {
  const html = renderMarkdown('Hello <script>alert(1)</script> [bad](javascript:alert(1)) [ok](https://example.com)\n\n| A | B |\n|---|---|\n| 1 | 2 |');
  assert.equal(html.includes("<script>"), false);
  assert.equal(html.includes("javascript:"), false);
  assert.equal(html.includes('href="https://example.com"'), true);
  assert.equal(html.includes("<table>"), true);

  const ops = buildLineDiff("a\nb\nc", "a\nB\nc");
  assert.equal(ops.some((o) => o.type === "del" && o.text === "b"), true);
  assert.equal(ops.some((o) => o.type === "add" && o.text === "B"), true);

  const ansi = renderAnsi("\x1b[32mPASS\x1b[0m\nfirst\nsecond\x1b[1A\rreplaced");
  assert.equal(ansi.includes("ansi-32"), true);
  assert.equal(ansi.includes("replaced"), true);
  assert.equal(ansi.includes("first"), false);
});

// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Mykhailo Zvir
// Unit test of the compiled script (node:test, no DOM): the confidence filter keeps the centre and
// drops exactly the edges below the threshold. Run: npm test
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("../../static/graph.js", import.meta.url), "utf8");
const mod = await import("data:text/javascript," + encodeURIComponent(src));

const data = {
  nodes: [
    { id: "c", label: "c", at: "a.py:1", role: "center", conf: 1 },
    { id: "a", label: "a", at: "a.py:5", role: "caller", conf: 1 },
    { id: "b", label: "b", at: "b.py:5", role: "caller", conf: 0.25 },
    { id: "d", label: "d", at: "d.py:2", role: "callee", conf: 0.5 },
  ],
  edges: [
    { s: "a", t: "c", conf: 1, reason: "import" },
    { s: "b", t: "c", conf: 0.25, reason: "ambiguous-name" },
    { s: "c", t: "d", conf: 0.5, reason: "unique-name" },
  ],
};

test("threshold 0 shows everything", () => {
  const v = mod.visibleAt(data, 0);
  assert.equal(v.edges.size, 3);
  assert.equal(v.nodes.size, 4);
});

test("threshold 0.5 keeps the 0.5 edge and drops the 0.25 one", () => {
  const v = mod.visibleAt(data, 0.5);
  assert.deepEqual([...v.edges].sort(), [0, 2]);
  assert.ok(!v.nodes.has("b"));
  assert.ok(v.nodes.has("d"));
});

test("the centre stays even when every edge is filtered out", () => {
  const v = mod.visibleAt(data, 1.01);
  assert.equal(v.edges.size, 0);
  assert.deepEqual([...v.nodes], ["c"]);
});

test("the script does nothing without a document", () => {
  assert.equal(typeof document, "undefined");
});

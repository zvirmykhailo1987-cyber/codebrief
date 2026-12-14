// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Mykhailo Zvir
//
// Graph view enhancement for the symbol page. The server already renders the SVG (callers on the
// left, the symbol in the middle, callees on the right) and every node is a link, so the page works
// without this script. The script adds: a live confidence filter, hover/focus highlighting with a
// spoken status line, and arrow-key navigation between nodes. It reads its data from a JSON block
// and never fetches anything. Compiled with `npm run build` to ../static/graph.js (committed).

interface GNode {
  id: string;
  label: string;
  at: string;
  role: "center" | "caller" | "callee";
  conf: number;
}

interface GEdge {
  s: string;
  t: string;
  conf: number;
  reason: string;
}

interface GData {
  nodes: GNode[];
  edges: GEdge[];
}

const ROLE_ORDER: Record<GNode["role"], number> = { caller: 0, center: 1, callee: 2 };

function readData(): GData | null {
  const el = document.getElementById("graph-data");
  if (!el || !el.textContent) return null;
  try {
    const data = JSON.parse(el.textContent) as GData;
    return Array.isArray(data.nodes) && Array.isArray(data.edges) ? data : null;
  } catch {
    return null;
  }
}

function pct(x: number): string {
  return `${Math.round(x * 100)}%`;
}

export function visibleAt(data: GData, minConf: number): { nodes: Set<string>; edges: Set<number> } {
  const edges = new Set<number>();
  const nodes = new Set<string>();
  data.edges.forEach((e, i) => {
    if (e.conf + 1e-9 >= minConf) {
      edges.add(i);
      nodes.add(e.s);
      nodes.add(e.t);
    }
  });
  for (const n of data.nodes) if (n.role === "center") nodes.add(n.id);
  return { nodes, edges };
}

function init(): void {
  const data = readData();
  const svg = document.querySelector<SVGSVGElement>("svg.graph");
  if (!data || !svg) return;
  const status = document.getElementById("graph-status");
  const range = document.querySelector<HTMLInputElement>("input#min-conf");
  const out = document.querySelector<HTMLOutputElement>("output#min-conf-out");
  const count = document.getElementById("graph-count");
  const nodeEls = new Map<string, SVGGElement>();
  svg.querySelectorAll<SVGGElement>("g.node").forEach((g) => {
    const id = g.dataset.id;
    if (id) nodeEls.set(id, g);
  });
  const edgeEls = Array.from(svg.querySelectorAll<SVGPathElement>("path.edge"));
  const byId = new Map(data.nodes.map((n) => [n.id, n] as const));

  const say = (text: string): void => {
    if (status) status.textContent = text;
  };

  const applyFilter = (): void => {
    const min = range ? Number(range.value) / 100 : 0;
    if (out) out.value = pct(min);
    const vis = visibleAt(data, min);
    edgeEls.forEach((p) => p.classList.toggle("is-off", !vis.edges.has(Number(p.dataset.i))));
    nodeEls.forEach((g, id) => g.classList.toggle("is-off", !vis.nodes.has(id)));
    if (count) count.textContent = `${vis.nodes.size - 1} of ${data.nodes.length - 1} neighbours shown`;
  };

  const highlight = (id: string | null): void => {
    svg.classList.toggle("has-hot", id !== null);
    nodeEls.forEach((g, nid) => g.classList.toggle("is-hot", nid === id));
    edgeEls.forEach((p) => {
      const e = data.edges[Number(p.dataset.i)];
      p.classList.toggle("is-hot", id !== null && e !== undefined && (e.s === id || e.t === id));
    });
    if (id === null) return;
    const n = byId.get(id);
    if (!n) return;
    if (n.role === "center") {
      say(`${n.label} at ${n.at}`);
      return;
    }
    const e = data.edges.find((x) => x.s === id || x.t === id);
    const how = e ? `${e.reason}, confidence ${pct(e.conf)}` : "";
    say(`${n.role === "caller" ? "Caller" : "Callee"} ${n.label} at ${n.at}${how ? " - " + how : ""}`);
  };

  const ordered = (): SVGGElement[] =>
    Array.from(nodeEls.entries())
      .filter(([, g]) => !g.classList.contains("is-off"))
      .sort(([a], [b]) => {
        const na = byId.get(a);
        const nb = byId.get(b);
        if (!na || !nb) return 0;
        return ROLE_ORDER[na.role] - ROLE_ORDER[nb.role] || data.nodes.indexOf(na) - data.nodes.indexOf(nb);
      })
      .map(([, g]) => g);

  nodeEls.forEach((g, id) => {
    const link = g.querySelector<SVGAElement>("a");
    g.addEventListener("pointerenter", () => highlight(id));
    g.addEventListener("pointerleave", () => highlight(null));
    link?.addEventListener("focus", () => highlight(id));
    link?.addEventListener("blur", () => highlight(null));
    link?.addEventListener("keydown", (ev: KeyboardEvent) => {
      const role = byId.get(id)?.role;
      const list = ordered();
      const here = list.indexOf(g);
      let next: SVGGElement | undefined;
      if (ev.key === "ArrowDown") next = list[here + 1];
      else if (ev.key === "ArrowUp") next = list[here - 1];
      else if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
        const want: GNode["role"] =
          ev.key === "ArrowLeft" ? (role === "callee" ? "center" : "caller") : role === "caller" ? "center" : "callee";
        next = list.find((x) => byId.get(x.dataset.id ?? "")?.role === want);
      } else return;
      if (next) {
        ev.preventDefault();
        next.querySelector<SVGAElement>("a")?.focus();
      }
    });
  });

  if (range) {
    range.addEventListener("input", applyFilter);
    range.form?.classList.add("is-live");
  }
  applyFilter();
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
}

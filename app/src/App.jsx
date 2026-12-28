import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { VaultRail } from "./components/VaultRail.jsx";
import { VaultIndex } from "./components/VaultIndex.jsx";
import { NodeDetail } from "./components/NodeDetail.jsx";
import { GraphView } from "./components/GraphView.jsx";
import { ReviewList } from "./components/ReviewList.jsx";
import { Settings } from "./components/Settings.jsx";
import { Setup } from "./components/Setup.jsx";
import { CommandPalette } from "./components/CommandPalette.jsx";
import { useI18n } from "./lib/I18nProvider.jsx";
import { getNodes, getNode, getNodeNeighbors, getRecentNodes, getGraph, getTypes } from "./lib/api.js";

// A note has an address, `#/node/<uid>`, so a chat can link straight to it. The
// hash, not the path, so it works the same under vite and the packaged server.
const NODE_HASH = /^#\/node\/([A-Za-z0-9_-]+)\/?$/;
const uidFromHash = () => NODE_HASH.exec(window.location.hash)?.[1] ?? null;

export default function App() {
  const { t } = useI18n();
  const [selectedUid, setSelectedUid] = useState(uidFromHash);
  const [section, setSection] = useState(() => uidFromHash() ? "node" : "all");
  // The rail row narrowing a type view: "s:<subtype>" or "u:<user type>", or null.
  const [activeChild, setActiveChild] = useState(null);
  const [cmdOpen, setCmdOpen] = useState(false);
  const [paper, setPaper] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [showGhost, setShowGhost] = useState(false);

  // Always fetch all nodes (including archived + ghost); toggles filter client-side
  const { data: allNodesRaw = [], isError: nodesError } = useQuery({
    queryKey: ["nodes"],
    queryFn: () => getNodes({ state: "all" }),
    staleTime: 30_000,
  });

  // Type vocabulary from the registry — the type chips and, per type, the subtype chips.
  const { data: types = [] } = useQuery({
    queryKey: ["types"],
    queryFn: getTypes,
    staleTime: 30_000,
  });

  // Active-only subset for the rail's total count — excludes archived regardless of toggle
  const allNodes = allNodesRaw.filter(n => n.state !== "archived" && n.path);

  // Recent nodes for "recent" section
  const { data: recentNodes = [] } = useQuery({
    queryKey: ["nodes/recent"],
    queryFn: getRecentNodes,
    staleTime: 30_000,
  });

  // Selected node detail
  const { data: nodeData, error: nodeError } = useQuery({
    queryKey: ["node", selectedUid],
    queryFn: () => getNode(selectedUid),
    enabled: !!selectedUid,
    staleTime: 30_000,
    // A link to a deleted note says so at once instead of retrying.
    retry: (count, error) => !error.message.startsWith("404") && count < 3,
  });

  // Neighbors for the selected node
  const { data: neighbors = [] } = useQuery({
    queryKey: ["neighbors", selectedUid],
    queryFn: () => getNodeNeighbors(selectedUid),
    enabled: !!selectedUid,
    staleTime: 30_000,
  });

  // Graph data (only when on topology section)
  const { data: rawGraphData } = useQuery({
    queryKey: ["graph"],
    queryFn: getGraph,
    enabled: section === "graph",
    staleTime: 60_000,
  });

  // Address bar follows the open note... Only `#/node/` hashes are ours: any
  // other one (a footnote, a heading) is left alone.
  const firstSync = useRef(true);
  useEffect(() => {
    const first = firstSync.current;
    firstSync.current = false;
    const current = window.location.hash;
    const hash = section === "node" && selectedUid ? `#/node/${selectedUid}` : "";
    if (current !== hash && (hash || current.startsWith("#/node/"))) {
      const { pathname, search } = window.location;
      // On load we only tidy the address, which must not add a Back step.
      const write = first ? "replaceState" : "pushState";
      window.history[write](null, "", pathname + search + hash);
    }
    // Each screen's history entry remembers it and its rail row, so Back returns
    // there however the note was opened.
    if (section !== "node") window.history.replaceState({ section, child: activeChild }, "");
  }, [section, selectedUid, activeChild]);

  // ...and the screen follows the address bar (Back, Forward, a pasted link).
  useEffect(() => {
    const onAddress = () => {
      const uid = uidFromHash();
      if (uid) {
        setSelectedUid(uid);
        setSection("node");
        setCmdOpen(false);
      } else if (window.history.state?.section) {
        // One of our screens, whatever hash its address happens to carry.
        setSection(window.history.state.section);
        setActiveChild(window.history.state.child ?? null);
        setCmdOpen(false);
      } else if (!window.location.hash) {
        setSection(s => s === "node" ? "all" : s);
        setCmdOpen(false);
      }
    };
    window.addEventListener("popstate", onAddress);
    window.addEventListener("hashchange", onAddress);
    return () => {
      window.removeEventListener("popstate", onAddress);
      window.removeEventListener("hashchange", onAddress);
    };
  }, []);

  // Keyboard shortcuts
  useEffect(() => {
    const onKey = (e) => {
      if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        setCmdOpen(o => !o);
        return;
      }
      if (e.key === "g" && !e.metaKey && !e.ctrlKey && !e.altKey) {
        setSection(s => s === "graph" ? "all" : "graph");
        return;
      }
      if (e.key === "r" && !e.metaKey && !e.ctrlKey) {
        setPaper(p => !p);
        return;
      }
      if (e.key === "Escape") {
        if (cmdOpen) { setCmdOpen(false); return; }
        if (section === "node") { setSection("all"); return; }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [cmdOpen, section]);

  // Flatten API node response for NodeDetail
  const selectedNode = nodeData ? {
    uid: nodeData.uid,
    ...nodeData.frontmatter,
    body: nodeData.body,
    asset: nodeData.asset || null,
  } : null;

  // Normalise graph data edges: rel_type → type for GraphView
  const graphData = rawGraphData ? {
    nodes: rawGraphData.nodes,
    edges: rawGraphData.edges.map(e => ({ source: e.source, target: e.target, type: e.rel_type })),
  } : null;

  const handleOpenNode = (uid) => {
    setSelectedUid(uid);
    setSection("node");
    setCmdOpen(false);
  };

  const handleNav = (id) => {
    if (id === "cmd") { setCmdOpen(true); return; }
    // A rail child only means something within its type, so leaving the type drops it.
    if (id !== section) setActiveChild(null);
    setSection(id);
  };

  const handleChildSelect = useCallback((key) => {
    setActiveChild(prev => prev === key ? null : key);
  }, []);

  // Main types head the top bar; user-defined types extend one and live in the rail under it.
  const mainTypes = useMemo(() => types.filter(t => !t.extends), [types]);
  const activeType = section.startsWith("t:") ? section.slice(2) : null;

  // A user type has no chip of its own: any route to it (palette, node detail, a
  // stale link) lands on its root main type narrowed to it. Runs once the types
  // have loaded, so a link followed before that resolves too; a type that no
  // longer exists falls back to "all".
  useEffect(() => {
    if (!types.length || !activeType) return;
    const t = types.find(x => x.name === activeType);
    if (!t) { setSection("all"); return; }
    if (!t.extends) return;
    let root = t;
    const seen = new Set([t.name]);
    while (root.extends && !seen.has(root.extends)) {
      const parent = types.find(x => x.name === root.extends);
      if (!parent) break;
      root = parent;
      seen.add(root.name);
    }
    setSection(`t:${root.name}`);
    setActiveChild(`u:${t.name}`);
  }, [types, activeType]);

  // Every user type below the active one, however deeply it extends.
  const userTypes = useMemo(() => {
    if (!activeType) return [];
    const found = [];
    const seen = new Set([activeType]);
    let level = [activeType];
    while (level.length) {
      const next = types.filter(t => t.extends && level.includes(t.extends) && !seen.has(t.name)).map(t => t.name);
      next.forEach(n => seen.add(n));
      found.push(...next);
      level = next;
    }
    return found;
  }, [types, activeType]);

  // Determine which nodes to show in VaultIndex
  const visibleNodes = useMemo(
    () => showArchived ? allNodesRaw : allNodesRaw.filter(n => n.state !== "archived"),
    [showArchived, allNodesRaw]);
  const baseNodes = useMemo(() => {
    if (section === "recent") return recentNodes;
    if (!activeType) return visibleNodes;
    const family = new Set([activeType, ...userTypes]);
    return visibleNodes.filter(n => family.has(n.type));
  }, [section, recentNodes, visibleNodes, activeType, userTypes]);
  // Rail counts reflect what the type filter left, then the chosen row narrows further.
  // A rail child only applies inside a type view: every path back to "all"
  // (node back, Escape, graph) would otherwise keep narrowing the
  // index with no row on screen to show why.
  const childCounts = useMemo(() => {
    const counts = {};
    for (const n of baseNodes) {
      if (n.subtype) counts[`s:${n.subtype}`] = (counts[`s:${n.subtype}`] || 0) + 1;
      if (activeType && n.type !== activeType) counts[`u:${n.type}`] = (counts[`u:${n.type}`] || 0) + 1;
    }
    return counts;
  }, [baseNodes, activeType]);
  const effectiveChild = activeType ? activeChild : null;
  const withChild = !effectiveChild ? baseNodes
    : effectiveChild.startsWith("s:") ? baseNodes.filter(n => n.subtype === effectiveChild.slice(2))
    : baseNodes.filter(n => n.type === effectiveChild.slice(2));
  const indexNodes = showGhost ? withChild : withChild.filter(n => n.path);

  // Active rail id (for VaultIndex sections we highlight the specific type/all/recent)
  const railActive = section;

  return (
    <div
      data-motion="subtle"
      data-density="regular"
      style={{
        height: "100vh", width: "100%", display: "flex", minHeight: 0, overflow: "hidden",
        "--flow-dur": "3s",
        "--bezel-dur": "240s",
        "--meridian-opacity": 0.35,
      }}
    >
      <VaultRail
        active={railActive}
        onNav={handleNav}
        nodes={allNodes}
        types={mainTypes}
        userTypes={userTypes}
        activeType={activeType}
        childCounts={childCounts}
        activeChild={effectiveChild}
        onChildSelect={handleChildSelect}
      />

      {/* main content area */}
      <div style={{ flex: 1, position: "relative", minWidth: 0, minHeight: 0, display: "flex", flexDirection: "column" }}>
        {nodesError && (
          <div data-testid="api-error" style={{
            padding: "10px 20px", background: "rgba(192,57,43,0.15)",
            borderBottom: "1px solid rgba(192,57,43,0.4)", flexShrink: 0,
            fontFamily: "var(--font-mono)", fontSize: 12, color: "var(--vault-danger)",
            display: "flex", alignItems: "center", gap: 10,
          }}>
            <span>⚠</span>
            <span>{t("Cannot reach API — is")} <code>make dev-api</code>{t(" running?")}</span>
          </div>
        )}
        <div style={{ flex: 1, position: "relative", minWidth: 0, minHeight: 0, display: "flex" }}>
        {/* Screens */}
        {(section === "all" || section === "recent" || section.startsWith("t:")) && (
          <VaultIndex
            nodes={indexNodes}
            selectedUid={selectedUid}
            onOpen={handleOpenNode}
            section={section}
            onNav={handleNav}
            types={mainTypes}
            showArchived={showArchived}
            onToggleArchived={() => setShowArchived(v => !v)}
            showGhost={showGhost}
            onToggleGhost={() => setShowGhost(v => !v)}
          />
        )}

        {section === "node" && (
          <NodeDetail
            node={selectedNode}
            missingUid={nodeError?.message.startsWith("404") ? selectedUid : null}
            neighbors={neighbors}
            onOpenUid={handleOpenNode}
            onBack={() => setSection("all")}
            onShowTopology={() => setSection("graph")}
            paper={paper}
          />
        )}

        {section === "graph" && graphData && (
          <div style={{ flex: 1, display: "flex", flexDirection: "column" }}>
            <div style={{
              height: 46, display: "flex", alignItems: "center", padding: "0 20px",
              background: "rgba(6,9,20,0.9)", borderBottom: "1px solid var(--t-rule)", gap: 14,
              flexShrink: 0, zIndex: 3, position: "relative",
            }}>
              <span style={{ fontFamily: "var(--font-display)", fontStyle: "italic", fontSize: 13, color: "var(--t-bronze)", letterSpacing: "0.04em" }}>
                topologia · locorum chartæ
              </span>
              <span style={{ flex: 1 }}/>
              <button onClick={() => setSection("all")} className="t-btn" style={{ padding: "4px 12px", fontSize: 11 }}>
                {t("← back")} <span className="key">g</span>
              </button>
            </div>
            <div style={{ flex: 1, display: "flex", minHeight: 0 }}>
              <GraphView
                graphData={graphData}
                onOpen={handleOpenNode}
                focusUid={selectedUid}
              />
            </div>
          </div>
        )}

        {section === "graph" && !graphData && (
          <div style={{ flex: 1, display: "grid", placeItems: "center", background: "var(--t-bg)" }}>
            <span className="tel">{t("loading topology…")}</span>
          </div>
        )}

        {section === "review" && (
          <ReviewList/>
        )}

        {section === "setup" && (
          <Setup/>
        )}

        {section === "settings" && (
          <Settings/>
        )}

        {/* Command palette overlay */}
        {cmdOpen && (
          <CommandPalette
            open={cmdOpen}
            onClose={() => setCmdOpen(false)}
            onOpen={handleOpenNode}
          />
        )}
        </div>
      </div>
    </div>
  );
}

import {
  addableModels,
  adoptLiveReply,
  buildTranscript,
  startJoin,
  startLiveTurn,
  stopLiveTurn,
  synthesizableIds,
  turnKey,
  updateLiveReply,
} from "./turns";
import type { Message, TreeNode } from "./types";

const node = (id: string, model: string, turn: string, extra: Partial<TreeNode> = {}): TreeNode => ({
  id,
  data: { label: id },
  position: { x: 0, y: 0 },
  metadata: { role: "ai", active_peer: model, turn_id: turn, preview: `${id} excerpt` },
  ...extra,
});
const q: Message = { id: "q", role: "user", content: "Q" };
const reply = (id: string, model: string, turn: string): Message => ({
  id,
  role: "assistant",
  content: `${model} whole`,
  model,
  checkpoint_id: id,
  turn_id: turn,
});

describe("live turns", () => {
  it("starts one streaming reply per model, in the order asked", () => {
    const t = startLiveTurn(["b", "a"], "k");
    expect(t.replies.map((r) => [r.model, r.streaming])).toEqual([
      ["b", true],
      ["a", true],
    ]);
  });

  it("gives each reply the angle it was sent with", () => {
    const t = startLiveTurn(["a", "b"], "k", { a: "cost" });
    expect(t.replies.map((r) => [r.model, r.angle])).toEqual([
      ["a", "cost"],
      ["b", null],
    ]);
  });

  it("takes the turn id from the first reply that has one, and ignores unknown models", () => {
    let t = startLiveTurn(["a", "b"], "k");
    t = updateLiveReply(t, "a", { turn_id: "t1", content: "x" });
    t = updateLiveReply(t, "zzz", { content: "y" });
    expect(t.turnId).toBe("t1");
    expect(t.replies[0].content).toBe("x");
  });

  it("Stop cuts off only what is still streaming", () => {
    let t = startLiveTurn(["a", "b"], "k");
    t = updateLiveReply(t, "a", { streaming: false, checkpoint_id: "n" });
    const stopped = stopLiveTurn(t)!;
    expect(stopped.replies.map((r) => !!r.stopped)).toEqual([false, true]);
    expect(stopLiveTurn(null)).toBeNull();
    expect(stopLiveTurn(startLiveTurn(["a", "b"], "k"), "b")!.replies.map((r) => !!r.stopped)).toEqual([false, true]);
  });

  it("adopts the replies of a turn this tab didn't send, in the order they arrive", () => {
    const old = startLiveTurn(["a"], "k");
    let t = adoptLiveReply(old, "t9", { model: "b", content: "x", streaming: true });
    expect(t).toEqual({ key: "live-t9", turnId: "t9", replies: [{ model: "b", content: "x", streaming: true }] });
    t = adoptLiveReply(t, "t9", { model: "a", content: "y", streaming: true });
    t = adoptLiveReply(t, "t9", { model: "b", content: "xx", streaming: true });
    expect(t.replies.map((r) => [r.model, r.content])).toEqual([["b", "xx"], ["a", "y"]]);
  });
});

describe("buildTranscript", () => {
  const nodes = [node("a1", "a", "t1"), node("b1", "b", "t1"), node("a0", "a", "t0")];

  it("turns a path reply with turn-mates into a grid with the path's reply whole", () => {
    const items = buildTranscript({ messages: [q, reply("a1", "a", "t1")], nodes, edges: [], selected: ["a", "b"], replyTexts: {}, live: null });
    expect(items.map((i) => i.kind)).toEqual(["message", "turn"]);
    const turn = items[1];
    if (turn.kind !== "turn") throw new Error();
    expect(turn.cards.map((c) => [c.model, c.full, c.shown, c.text])).toEqual([
      ["a", true, true, "a whole"],
      ["b", false, false, "b1 excerpt"],
    ]);
  });

  describe("a synthesis on the path", () => {
    const synth = (extra: Partial<Message> = {}): Message => ({
      id: "s1", role: "assistant", content: "merged", model: "a", checkpoint_id: "s1", kind: "synthesis", ...extra,
    });
    const synthNode = (answers?: string[]) =>
      node("s1", "a", "", { type: "synthesis", metadata: { role: "ai", active_peer: "a", kind: "synthesis", synthesis_answers: answers } });
    const edges = [
      { id: "e1", source: "qn", target: "a1" },
      { id: "e2", source: "qn", target: "b1" },
      { id: "e3", source: "qn", target: "s1" },
    ];

    it("shows the answers it was written from above it, under the turn's own key", () => {
      const items = buildTranscript({
        messages: [q, synth()], nodes: [...nodes, synthNode(["a1", "b1"])], edges, selected: ["a", "b"], replyTexts: { b1: "b streamed" }, live: null,
      });
      expect(items.map((i) => i.kind)).toEqual(["message", "turn", "message"]);
      const basis = items[1];
      if (basis.kind !== "turn") throw new Error();
      expect(basis.key).toBe(turnKey("t1"));
      expect(basis.basis).toBe(true);
      expect(basis.cards.map((c) => [c.key, c.id, c.shown, c.full, c.text])).toEqual([
        ["a", "a1", false, false, "a1 excerpt"],
        ["b", "b1", false, true, "b streamed"],
      ]);
    });

    it("finds the turn under its question when an older synthesis names no answers", () => {
      const items = buildTranscript({
        messages: [q, synth()], nodes: [...nodes, synthNode()], edges, selected: ["a", "b"], replyTexts: {}, live: null,
      });
      const basis = items[1];
      if (basis.kind !== "turn") throw new Error();
      expect(basis.cards.map((c) => c.id)).toEqual(["a1", "b1"]);
    });

    it("draws nothing extra for a synthesis of fewer than two answers it can find", () => {
      const items = buildTranscript({
        messages: [q, synth()], nodes: [...nodes, synthNode(["a1", "gone"])], edges: [], selected: ["a"], replyTexts: {}, live: null,
      });
      expect(items.map((i) => i.kind)).toEqual(["message", "message"]);
    });
  });

  it("shows each card's angle, from the path or the tree", () => {
    const angled = [
      node("a1", "a", "t1", { metadata: { role: "ai", active_peer: "a", turn_id: "t1", angle: "from the tree" } }),
      node("b1", "b", "t1"),
    ];
    const items = buildTranscript({
      messages: [q, reply("a1", "a", "t1")], nodes: angled, edges: [], selected: ["a", "b"], replyTexts: {}, live: null,
    });
    const turn = items[1];
    if (turn.kind !== "turn") throw new Error();
    expect(turn.cards.map((c) => [c.model, c.angle])).toEqual([
      ["a", "from the tree"],
      ["b", null],
    ]);
  });

  it("keeps a lone reply a bubble", () => {
    const items = buildTranscript({ messages: [q, reply("a0", "a", "t0")], nodes, edges: [], selected: ["a"], replyTexts: {}, live: null });
    expect(items.map((i) => i.kind)).toEqual(["message", "message"]);
  });

  it("puts the streaming turn after its question, then keeps its key once the path holds it", () => {
    let live = startLiveTurn(["a", "b"], "live-key");
    const streaming = buildTranscript({ messages: [q], nodes: [], edges: [], selected: ["a", "b"], replyTexts: {}, live });
    expect(streaming.at(-1)).toMatchObject({ kind: "turn", key: "live-key", live: true });

    live = updateLiveReply(updateLiveReply(live, "a", { turn_id: "t1", checkpoint_id: "a1", streaming: false }), "b", {
      checkpoint_id: "b1",
      streaming: false,
      content: "b streamed",
    });
    const settled = buildTranscript({
      messages: [q, reply("a1", "a", "t1")],
      nodes,
      edges: [],
      selected: ["a", "b"],
      replyTexts: { b1: "b streamed" },
      live,
    });
    expect(settled).toHaveLength(2);
    expect(settled[1]).toMatchObject({ kind: "turn", key: "live-key" });
    if (settled[1].kind !== "turn") throw new Error();
    expect(settled[1].cards.map((c) => [c.key, c.text, c.full])).toEqual([
      ["a", "a whole", true],
      ["b", "b streamed", true],
    ]);
  });

  it("keeps a failed model's card in the settled turn", () => {
    const live = updateLiveReply(
      updateLiveReply(startLiveTurn(["a", "b", "c"], "k"), "a", { turn_id: "t1", checkpoint_id: "a1", streaming: false }),
      "c",
      { streaming: false, error: "boom" },
    );
    const items = buildTranscript({ messages: [q, reply("a1", "a", "t1")], nodes, edges: [], selected: ["a", "b", "c"], replyTexts: {}, live });
    const turn = items[1];
    if (turn.kind !== "turn") throw new Error();
    expect(turn.cards.map((c) => [c.model, c.error])).toEqual([
      ["a", null],
      ["b", null],
      ["c", "boom"],
    ]);
    expect(synthesizableIds(turn.cards, nodes)).toEqual(["a1", "b1"]);
  });

  it("gives each card its metrics: live from stream_end, else the path's, else the tree node's", () => {
    const m = (cost: number) => ({
      ttft_ms: 1, total_ms: 2, input_tokens: 3, output_tokens: 4, reasoning_tokens: null, cached_input_tokens: null, cost_usd: cost,
    });
    const withMetrics = [
      node("a1", "a", "t1", { metadata: { role: "ai", active_peer: "a", turn_id: "t1", metrics: m(1) } }),
      node("b1", "b", "t1", { metadata: { role: "ai", active_peer: "b", turn_id: "t1", metrics: m(2) } }),
      node("c1", "c", "t1", { metadata: { role: "ai", active_peer: "c", turn_id: "t1" } }),
    ];
    const live = updateLiveReply(startLiveTurn(["a", "b", "c"], "k"), "c", { turn_id: "t1", checkpoint_id: "c1", streaming: false, metrics: m(3) });
    const items = buildTranscript({
      messages: [q, { ...reply("a1", "a", "t1"), metrics: m(9) }],
      nodes: withMetrics,
      edges: [],
      selected: ["a", "b", "c"],
      replyTexts: {},
      live,
    });
    const turn = items[1];
    if (turn.kind !== "turn") throw new Error();
    expect(turn.cards.map((c) => c.metrics?.cost_usd)).toEqual([9, 2, 3]);
    // An older turn without metrics: none, not zeros.
    const old = buildTranscript({ messages: [q, reply("a1", "a", "t1")], nodes, edges: [], selected: ["a", "b"], replyTexts: {}, live: null });
    if (old[1].kind !== "turn") throw new Error();
    expect(old[1].cards.map((c) => c.metrics)).toEqual([null, null]);
  });

  it("says what a card's answer left out: live from stream_end, else the path's, else the tree node's", () => {
    const cut = (message: string) => ({ kind: "cut_off" as const, message });
    const live = updateLiveReply(startLiveTurn(["a", "b", "c"], "k"), "c", { turn_id: "t1", checkpoint_id: "c1", streaming: false, incomplete: cut("live") });
    const items = buildTranscript({
      messages: [q, { ...reply("a1", "a", "t1"), incomplete: cut("path") }],
      nodes: [
        node("a1", "a", "t1"),
        node("b1", "b", "t1", { metadata: { role: "ai", active_peer: "b", turn_id: "t1", incomplete: cut("node") } }),
        node("c1", "c", "t1"),
        node("d1", "d", "t1"),
      ],
      edges: [],
      selected: ["a", "b", "c", "d"],
      replyTexts: {},
      live,
    });
    const turn = items[1];
    if (turn.kind !== "turn") throw new Error();
    expect(turn.cards.map((c) => c.incomplete?.message ?? null)).toEqual(["path", "node", "live", null]);
  });

  it("does not draw the latest turn under another branch the person opened", () => {
    const live = updateLiveReply(startLiveTurn(["a", "b"], "k"), "a", { turn_id: "t9", checkpoint_id: "z", streaming: false });
    const items = buildTranscript({ messages: [q, reply("a0", "a", "t0")], nodes, edges: [], selected: ["a"], replyTexts: {}, live });
    expect(items.every((i) => i.kind === "message")).toBe(true);
  });
});

describe("adding a model to a finished turn", () => {
  const nodes = [node("a1", "a", "t1"), node("b1", "b", "t1"), node("a0", "a", "t0")];
  const q2: Message = { id: "q2", role: "user", content: "Next" };

  it("streams under the turn's own grid key, as a join", () => {
    expect(startJoin("t0", "c")).toEqual({
      key: turnKey("t0"),
      turnId: "t0",
      replies: [{ model: "c", content: "", streaming: true }],
      joins: true,
    });
    expect(adoptLiveReply(null, "t0", { model: "c", content: "x", streaming: true }, true)).toMatchObject({
      key: turnKey("t0"),
      joins: true,
    });
  });

  it("offers only the models not already in the turn", () => {
    expect(addableModels(["a", "b", "c", "d"], ["b", "a"])).toEqual(["c", "d"]);
  });

  it("turns a lone reply into a two-card grid while a model joins it, and keeps that grid once it settles", () => {
    const messages = [q, reply("a0", "a", "t0")];
    let live = startJoin("t0", "c");
    const joining = buildTranscript({ messages, nodes, edges: [], selected: ["a"], replyTexts: {}, live });
    expect(joining.map((i) => i.kind)).toEqual(["message", "turn"]);
    const grid = joining[1];
    if (grid.kind !== "turn") throw new Error();
    expect(grid.key).toBe(turnKey("t0"));
    expect(grid.turnId).toBe("t0");
    expect(grid.cards.map((c) => [c.model, c.shown, c.streaming])).toEqual([
      ["a", true, false],
      ["c", false, true],
    ]);

    live = updateLiveReply(live, "c", { streaming: false, checkpoint_id: "c0", content: "c whole" });
    const settled = buildTranscript({
      messages,
      nodes: [...nodes, node("c0", "c", "t0")],
      edges: [],
      selected: ["a"],
      replyTexts: { c0: "c whole" },
      live,
    });
    const after = settled[1];
    if (after.kind !== "turn") throw new Error();
    expect(after.key).toBe(grid.key);
    expect(after.cards.map((c) => [c.model, c.id, c.text])).toEqual([
      ["a", "a0", "a whole"],
      ["c", "c0", "c whole"],
    ]);
  });

  it("adds the card to an earlier turn's grid and never after the last message", () => {
    const messages = [q, reply("a1", "a", "t1"), q2];
    const items = buildTranscript({ messages, nodes, edges: [], selected: ["a", "b"], replyTexts: {}, live: startJoin("t1", "c") });
    expect(items.map((i) => i.kind)).toEqual(["message", "turn", "message"]);
    const grid = items[1];
    if (grid.kind !== "turn") throw new Error();
    expect(grid.key).toBe(turnKey("t1"));
    expect(grid.cards.map((c) => [c.model, c.streaming])).toEqual([
      ["a", false],
      ["b", false],
      ["c", true],
    ]);
  });

  it("leaves another turn's lone reply a bubble", () => {
    const items = buildTranscript({ messages: [q, reply("a0", "a", "t0")], nodes, edges: [], selected: ["a"], replyTexts: {}, live: startJoin("t1", "c") });
    expect(items.map((i) => i.kind)).toEqual(["message", "message"]);
  });
});

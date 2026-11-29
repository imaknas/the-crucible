import { test, expect } from "@playwright/test";
import {
  BACKEND_URL,
  INTERRUPTED_THREAD_TITLE,
  MAIN_THREAD_TITLE,
  addModel,
  currentThreadId,
  debateStatus,
  ensureDetailZoom,
  newSession,
  nodes,
  openApp,
  send,
  showTree,
  startDebate,
  waitForCanvasIdle,
} from "./helpers";

/**
 * Flows that stream from a model. The backend runs with CRUCIBLE_FAKE_LLM, so
 * every model is a scripted fake: replies read "Scripted answer from <id>",
 * "[[slow]]" in a prompt holds the stream open, and "[[fail:<id>]]" makes that
 * model raise. Each test works in a fresh session.
 */

const GPT = "gpt-6.1-sol";
const CLAUDE = "claude-sonnet-5-5";
const answerFrom = (id: string) => new RegExp(`Scripted answer from ${id.replace(".", "\\.")}`);

test.describe("live flows (scripted models)", () => {
  test.beforeEach(async ({ page }) => {
    await openApp(page);
    await newSession(page);
  });

  test("two models answer in parallel, each on its own branch", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Compare the two approaches");

    await expect(page.getByText(answerFrom(GPT))).toBeVisible();
    await expect(page.getByText(answerFrom(CLAUDE))).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    // Replies are labelled with display names, never a reshuffled raw ID.
    await expect(page.getByText(/^Claude Sonnet 5\.5$/i).first()).toBeVisible();
    await expect(page.getByText(/claude sonnet 5 5/i)).toHaveCount(0);

    // Regression guard for parallel-run isolation: each model's branch holds
    // exactly one prompt and its own reply, never the other model's turn.
    const threadId = await currentThreadId(page);
    const tree = await (await request.get(`${BACKEND_URL}/history/${threadId}`)).json();
    const answerIds: string[] = tree.nodes
      .filter((n: { data?: { label?: string } }) => /Scripted answer/.test(n.data?.label ?? ""))
      .map((n: { id: string }) => n.id);
    expect(answerIds).toHaveLength(2);
    for (const id of answerIds) {
      const res = await request.get(
        `${BACKEND_URL}/history/${threadId}?checkpoint_id=${encodeURIComponent(id)}`,
      );
      const { messages } = await res.json();
      const users = messages.filter((m: { role: string }) => m.role === "user");
      const replies = messages.filter((m: { role: string }) => m.role === "assistant");
      expect(users.map((m: { content: string }) => m.content)).toEqual(["Compare the two approaches"]);
      expect(replies).toHaveLength(1);
    }
  });

  test("a multi-model turn streams into cards that stay put when it settles", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "[[slow]] Compare slowly");

    const cards = page.getByRole("article");
    await expect(cards).toHaveCount(2);
    // Streaming: each card says so, and Continue waits for its reply.
    await expect(page.locator('article[aria-busy="true"]').first()).toBeVisible();
    await expect(
      page.locator('article[aria-busy="true"]').first().getByRole("button", { name: /^Continue with (?!all )/ }),
    ).toBeDisabled();
    // Measured from the question above, so scrolling doesn't count as moving.
    const question = page.locator("main").getByText("[[slow]] Compare slowly", { exact: true });
    const offset = async () => (await cards.first().boundingBox())!.y - (await question.boundingBox())!.y;
    // The question's bubble animates in when sent; measure once it has landed.
    await page.waitForTimeout(800);
    const before = await offset();
    // Tag the streaming cards' DOM nodes: settling must keep them, not remount them.
    await cards.evaluateAll((els) => els.forEach((el) => el.setAttribute("data-e2e-mark", "streamed")));

    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 30_000 });
    await expect(cards).toHaveCount(2);
    await expect(page.locator('article[aria-busy="true"]')).toHaveCount(0);
    // The settled turn is the same two cards in the same place, not bubbles that collapsed.
    await expect(page.locator('article[data-e2e-mark="streamed"]')).toHaveCount(2);
    await expect.poll(async () => Math.abs((await offset()) - before)).toBeLessThan(4);
    await expect(cards.getByText(answerFrom(GPT))).toBeVisible();
    await expect(cards.getByText(answerFrom(CLAUDE))).toBeVisible();
    await expect(cards.first().getByRole("button", { name: /^Continue with (?!all )/ })).toBeEnabled();
  });

  test("Compare with… on a card shows what differs between two answers", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Which answer differs?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 30_000 });

    const gpt = page.getByRole("article", { name: "GPT-6.1 Sol's answer" });
    await gpt.getByRole("button", { name: "Compare with…" }).click();
    await page.getByRole("menuitem", { name: "Claude Sonnet 5.5", exact: true }).click();

    const dialog = page.getByRole("dialog", { name: "Compare answers: GPT-6.1 Sol and Claude Sonnet 5.5" });
    await expect(dialog).toBeVisible();
    // The scripted answers differ only in the model id: one sentence changed, one the same.
    await expect(dialog.getByTestId("diff-summary")).toHaveText("1 sentence the same, 1 changed");
    await expect(dialog.locator("ins").first()).toContainText("claude");
    await dialog.getByRole("button", { name: "Close" }).click();
    await expect(dialog).toHaveCount(0);
  });

  test("every card says what its answer took, the turn its total, and both survive a reload", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "What does each answer cost?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 30_000 });

    // The scripted models report usage, and both are priced, so every number shows.
    const line = /^\d+\.\d s to first token · \d+\.\d s total · [\d,]+ in \/ [\d,]+ out \([\d,]+ reasoning\) · (<)?\$\d/;
    const expectMetrics = async () => {
      const cards = page.getByRole("article");
      await expect(cards).toHaveCount(2);
      for (const card of await cards.all()) {
        await expect(card.getByTestId("reply-metrics")).toHaveText(line);
      }
      await expect(page.getByTestId("turn-metrics")).toHaveText(/^Total · slowest \d+\.\d s · [\d,]+ in \/ [\d,]+ out .*\$\d/);
    };
    await expectMetrics();
    // The exact numbers are a keyboard focus away (Tab there: a scripted
    // focus() isn't keyboard focus, which is what opens the tooltip).
    await page.getByTestId("reply-metrics").first().focus();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(page.getByTestId("reply-metrics").first()).toBeFocused();
    await expect(page.getByRole("tooltip").filter({ hasText: "Input tokens:" })).toBeVisible();

    // Stored with the replies: a reload reads them back from the tree.
    await page.reload();
    await expectMetrics();
  });

  test("a multi-model turn carries on through a reload and finishes", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "[[slow]] Survive a reload");
    const cards = page.getByRole("article");
    await expect(cards).toHaveCount(2);
    await expect(cards.getByText(answerFrom(GPT))).toBeVisible();
    await expect(cards.getByText(answerFrom(CLAUDE))).toBeVisible();

    await page.reload();
    // The turn kept running on the backend: its question, both cards with
    // the text so far (one catch-up frame each), still streaming.
    await expect(page.getByText("[[slow]] Survive a reload", { exact: true }).first()).toBeVisible();
    await expect(cards).toHaveCount(2);
    await expect(cards.getByText(answerFrom(GPT))).toBeVisible();
    await expect(cards.getByText(answerFrom(CLAUDE))).toBeVisible();
    await expect(page.locator('article[aria-busy="true"]').first()).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop generating" })).toBeVisible();

    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 30_000 });
    await expect(cards).toHaveCount(2);
    await expect(page.locator('article[aria-busy="true"]')).toHaveCount(0);
    await expect(page.locator('article[data-state="stopped"]')).toHaveCount(0);
    await expect(cards.getByText(/so the interface can be tested/)).toHaveCount(2);
  });

  test("Stop marks every card still streaming as cut off", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "[[slow]] take your time");
    await expect(page.getByRole("article")).toHaveCount(2);
    await page.getByRole("button", { name: "Stop generating" }).click();
    await expect(page.locator('article[data-state="stopped"]')).toHaveCount(2);
    await expect(page.getByText("Stopped before it finished: this reply is incomplete.").first()).toBeVisible();
    // The stopped question stays on screen but the next message leaves it out.
    await expect(page.getByTestId("stopped-note")).toContainText("The stopped question isn't sent");
  });

  test("a multi-model selection survives the refresh after each turn", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const idle = () => expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await send(page, "First question");
    await expect(page.getByText(answerFrom(CLAUDE)).first()).toBeVisible();
    await idle();
    // The post-stream history refresh used to reset the selection to one model.
    await expect(page.getByText("2 models", { exact: true })).toBeVisible();

    await send(page, "Second question");
    await idle();
    await expect(page.getByText("2 models", { exact: true })).toBeVisible();

    const threadId = await currentThreadId(page);
    await expect
      .poll(async () => {
        const tree = await (await request.get(`${BACKEND_URL}/history/${threadId}`)).json();
        const labels: string[] = tree.nodes.map((n: { data?: { label?: string } }) => n.data?.label ?? "");
        return [GPT, CLAUDE].map((id) => labels.filter((l) => answerFrom(id).test(l)).length);
      })
      .toEqual([2, 2]);
  });

  test("sending again after a multi-model turn continues each model's own conversation", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const idle = () => expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await send(page, "Opening question");
    await idle();
    await expect(page.getByTestId("branch-chip")).toContainText("Continuing the latest turn");
    await send(page, "Follow-up for both");
    await idle();

    // Each second answer follows its own model's first answer, not one model's.
    const threadId = await currentThreadId(page);
    const tree = await (await request.get(`${BACKEND_URL}/history/${threadId}`)).json();
    for (const model of [GPT, CLAUDE]) {
      const answers = tree.nodes.filter((n: { metadata?: { active_peer?: string; role?: string } }) =>
        n.metadata?.role === "ai" && n.metadata?.active_peer === model,
      );
      expect(answers).toHaveLength(2);
      type PathMessage = { role: string; model?: string };
      const paths: PathMessage[][] = await Promise.all(
        answers.map(async (n: { id: string }) => {
          const res = await request.get(`${BACKEND_URL}/history/${threadId}?checkpoint_id=${encodeURIComponent(n.id)}`);
          return (await res.json()).messages as PathMessage[];
        }),
      );
      const longest = paths.sort((a, b) => b.length - a.length)[0];
      const repliers = longest.filter((m) => m.role === "assistant").map((m) => m.model);
      expect(repliers.every((m) => m?.startsWith(model))).toBe(true);
    }
  });

  test("continuing a clicked reply asks its model alone, and the selection stays as set", async ({ page }) => {
    test.slow(); // three turns and a trip to the tree: past 45 s on a loaded machine
    const sent: { model?: string; message?: string }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    // The chat socket opened in beforeEach; a fresh session opens one we observe.
    await newSession(page);
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const idle = () => expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    const askedWith = (message: string) =>
      sent.filter((f) => f.message === message).map((f) => f.model).sort();

    await send(page, "First question");
    await expect(page.getByText(answerFrom(CLAUDE)).first()).toBeVisible();
    await idle();

    await showTree(page);
    await waitForCanvasIdle(page);
    await ensureDetailZoom(page);
    const reply = nodes(page).filter({ hasText: answerFrom(CLAUDE) }).first();
    await reply.hover();
    await reply.getByRole("button", { name: "Branch from here" }).click();

    const chip = page.getByTestId("branch-chip");
    const askAll = chip.getByRole("button", { name: "Ask all 2 selected models instead" });
    await expect(askAll).toHaveText(/Only Claude Sonnet 5\.5/);
    await send(page, "Go on");
    await expect.poll(() => askedWith("Go on")).toEqual([CLAUDE]);
    await idle();
    // The chip and the Control Panel say the same thing: Claude continues its
    // own reply. They used to read "the latest turn", as if all models did.
    await expect(chip).toContainText("Continuing Claude Sonnet 5.5's reply in the latest turn");
    await expect(page.getByText("Claude Sonnet 5.5's reply in the latest turn", { exact: true })).toBeVisible();

    // Still continuing Claude's thread; now every selected model answers from it.
    await askAll.click();
    await expect(chip.getByRole("button", { name: "Ask only Claude Sonnet 5.5 instead" })).toHaveText("All 2 answer");
    await send(page, "Everyone, go on");
    await expect.poll(() => askedWith("Everyone, go on")).toEqual([CLAUDE, GPT].sort());
    await idle();

    // The click never touched the Control Panel's selection, which is what a reload keeps.
    expect(JSON.parse((await page.evaluate(() => localStorage.getItem("crucible_selected_models")))!)).toEqual([
      GPT,
      CLAUDE,
    ]);
    await page.reload();
    await expect(page.getByText("2 models", { exact: true })).toBeVisible();
  });

  test("a model added to a finished turn answers as one more card, and nobody else is asked again", async ({
    page,
    request,
  }) => {
    const sent: { model?: string; message?: string; join_turn?: string }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    await newSession(page);
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const idle = () => expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    // One model: a bubble, which takes another model.
    await send(page, "Name a colour");
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible();
    await idle();
    await expect(page.getByRole("article")).toHaveCount(0);
    await page.getByRole("button", { name: "Add a model" }).click();
    const menu = page.getByRole("menu", { name: "Model to add to this turn" });
    // Display names only, and never the model already in the turn.
    await expect(menu.getByRole("menuitem", { name: "GPT-6.1 Sol" })).toHaveCount(0);
    await menu.getByRole("menuitem", { name: "Claude Sonnet 5.5" }).click();

    // The bubble becomes the turn's first card; Claude streams in beside it.
    await expect(page.getByRole("article", { name: "Claude Sonnet 5.5's answer" })).toContainText(answerFrom(CLAUDE));
    await expect(page.getByRole("article")).toHaveCount(2);
    await idle();
    expect(sent.filter((f) => f.join_turn).map((f) => f.model)).toEqual([CLAUDE]);
    expect(sent.filter((f) => f.message === "Name a colour").map((f) => f.model)).toEqual([GPT]);
    // Nothing was chosen: the next message still continues the latest turn.
    await expect(page.getByTestId("branch-chip")).toContainText("Continuing the latest turn");
    await expect(page.getByTestId("next-here")).toHaveCount(0);

    // And a third, from the cards.
    await page.getByRole("button", { name: "Add a model" }).click();
    const third = page.getByRole("menu", { name: "Model to add to this turn" }).getByRole("menuitem").first();
    const thirdId = await third.getAttribute("title");
    await third.click();
    await expect(page.getByRole("article")).toHaveCount(3);
    await expect(page.getByText(answerFrom(thirdId!)).first()).toBeVisible();
    await idle();

    // One question, three answers of one turn.
    const tree = await (await request.get(`${BACKEND_URL}/history/${await currentThreadId(page)}`)).json();
    type N = { id: string; metadata?: { role?: string; turn_id?: string; active_peer?: string } };
    const replies = tree.nodes.filter((n: N) => n.metadata?.role === "ai");
    expect(replies.map((n: N) => n.metadata?.active_peer).sort()).toEqual([CLAUDE, GPT, thirdId].sort());
    expect(new Set(replies.map((n: N) => n.metadata?.turn_id)).size).toBe(1);
    expect(tree.nodes.filter((n: N) => n.metadata?.role === "user")).toHaveLength(1);
  });

  test("the reply the next message continues is marked, and everyone can continue from it", async ({ page }) => {
    const sent: { model?: string; message?: string; parent_checkpoint_id?: string | null }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    await newSession(page);
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const idle = () => expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await send(page, "First question");
    await expect(page.getByRole("article")).toHaveCount(2);
    await idle();
    // The latest turn: each model continues its own reply, so no card claims the next message.
    await expect(page.getByTestId("next-here")).toHaveCount(0);

    const claude = page.getByRole("article", { name: "Claude Sonnet 5.5's answer" });
    await claude.getByRole("button", { name: "Continue with all 2" }).click();
    await expect(claude.getByTestId("next-here")).toHaveText("Next message continues here");
    await expect(page.getByTestId("next-here")).toHaveCount(1);
    await expect(page.getByTestId("branch-chip")).toContainText("All 2 answer");

    await send(page, "Both of you, go on");
    await expect.poll(() => sent.filter((f) => f.message === "Both of you, go on").length).toBe(2);
    const frames = sent.filter((f) => f.message === "Both of you, go on");
    expect(frames.map((f) => f.model).sort()).toEqual([CLAUDE, GPT].sort());
    // Both continue Claude's reply.
    expect(new Set(frames.map((f) => f.parent_checkpoint_id)).size).toBe(1);
    expect(frames[0].parent_checkpoint_id).toBeTruthy();
    await idle();
    // The turn settled: back to the latest turn, nothing marked.
    await expect(page.getByTestId("next-here")).toHaveCount(0);
  });

  test("a new session appears in the sidebar under its title without a reload", async ({ page }) => {
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const title = `Sidebar title check ${Date.now() % 100000}`;
    await send(page, title);
    await expect(page.getByRole("button", { name: title, exact: false }).first()).toBeVisible();
  });

  test("a debate started from a new session is listed under a readable title", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    const prompt = `Listed debate ${Date.now() % 100000}`;
    await startDebate(page, prompt, 1);
    await expect(
      page.getByRole("button", { name: `Debate: ${prompt}`, exact: false }).first(),
    ).toBeVisible();
  });

  test("the debate dialog shows what it will start, and cancelling keeps the prompt", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const composer = page.getByPlaceholder(/Ask the arena/i);
    await composer.fill("Should we rewrite it in Rust?");
    await page.getByRole("button", { name: "Start debate" }).click();

    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Should we rewrite it in Rust?")).toBeVisible();
    await expect(dialog.getByText("Claude Sonnet 5.5")).toBeVisible();
    // The essentials fit a laptop screen without scrolling to Start; the
    // rest is folded under a summary of what it holds.
    await expect(dialog.getByRole("button", { name: "Start Debate" })).toBeInViewport();
    await expect(dialog.getByText(/It picks no winner/)).toBeVisible();
    await expect(dialog.getByText(/this is stability, not agreement/)).toBeHidden();
    await dialog.getByRole("button", { name: /^More settings/ }).click();
    // What each setting does is written out, not hidden in hover tooltips.
    await expect(dialog.getByText(/this is stability, not agreement/)).toBeVisible();
    await expect(dialog.getByText(/isn't evidence by itself/)).toBeVisible();
    // Typing a two-digit count over the default must not be clamped mid-way.
    const rounds = dialog.getByLabel("Max rounds");
    await rounds.fill("");
    await rounds.pressSequentially("10");
    await expect(rounds).toHaveValue("10");

    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dialog).toHaveCount(0);
    await expect(composer).toHaveValue("Should we rewrite it in Rust?");
  });

  test("composer actions say why they are disabled, and Deliberate works with an empty box", async ({
    page,
    request,
  }) => {
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    const deliberate = page.getByRole("button", { name: "Deliberate" });
    await expect(deliberate).toBeDisabled();
    await deliberate.locator("..").hover();
    await expect(page.getByRole("tooltip")).toContainText("send a message first");

    await send(page, "Explain monads briefly");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible();

    // An empty box asks for a plain review instead of doing nothing.
    await expect(deliberate).toBeEnabled();
    await deliberate.click();
    const threadId = await currentThreadId(page);
    await expect
      .poll(async () => {
        const tree = await (await request.get(`${BACKEND_URL}/history/${threadId}`)).json();
        return tree.nodes.filter((n: { data?: { label?: string } }) => answerFrom(GPT).test(n.data?.label ?? "")).length;
      })
      .toBe(2);
  });

  test("a chat synthesis is written by the chosen model and shown as a synthesis", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Rust or Go for a CLI?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await expect(page.getByText("Synthesize answers")).toBeVisible();
    // Unpicked, a model from a provider that didn't answer writes it.
    await expect(page.getByLabel("Synthesis written by")).toContainText(/^Automatic: (?!GPT-6\.1 Sol|Claude Sonnet 5\.5)/);
    await page.getByLabel("Synthesis written by").click();
    await page.getByRole("option", { name: "Claude Sonnet 5.5" }).click();
    await page.getByText("Synthesize answers").click();

    await expect(page.getByText(/^Synthesis · Claude Sonnet 5\.5$/i)).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    // The answers it merged stay on screen above it, and after a reload: the
    // synthesis hangs from their question, so the path no longer holds them.
    const writtenFrom = page.getByText("The answers the synthesis below was written from");
    for (const reload of [false, true]) {
      if (reload) await page.reload();
      await expect(writtenFrom).toBeVisible();
      await expect(page.getByRole("article", { name: "GPT-6.1 Sol's answer" })).toBeVisible();
      await expect(page.getByRole("article", { name: "Claude Sonnet 5.5's answer" })).toBeVisible();
      // It read them as Answer A and B; the legend says who each is.
      await expect(page.getByTestId("synthesis-legend")).toContainText(
        /Answer A is (GPT-6\.1 Sol|Claude Sonnet 5\.5) · Answer B is (GPT-6\.1 Sol|Claude Sonnet 5\.5)/,
      );
    }
    await showTree(page);
    await expect(page.locator(".react-flow__node-synthesis")).toHaveCount(1);
    await expect(page.locator(".react-flow__node-synthesis")).toContainText(/Synthesis · Claude Sonnet 5\.5/i);
  });

  test("answers can be compared in a table", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Postgres or SQLite?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await page.getByLabel("How to combine the answers").click();
    await page.getByRole("option", { name: /^Compare in a table/ }).click();
    await page.getByText("Compare answers").click();
    await expect(page.getByText(/^Comparison · /i)).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
  });

  test("every problem the answers raise can be listed", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "What could go wrong with this plan?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await page.getByLabel("How to combine the answers").click();
    await page.getByRole("option", { name: /^List every problem raised/ }).click();
    await page.getByText("List problems").click();
    await expect(page.getByText(/^Problems raised · /i)).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    // Then whether each one holds, by every model that wrote a review.
    await page.getByRole("button", { name: "Check each problem", exact: true }).click();
    const checked = page.getByRole("region", { name: "Does each problem hold?" });
    await expect(checked.getByTestId("checked-issue")).toHaveCount(2);
    await expect(checked.getByTestId("checked-issue").first()).toContainText("Holds");
    await expect(checked.getByTestId("checked-issue").nth(1)).toContainText("Can't tell");
    await expect(page.getByRole("button", { name: "Check each problem again" })).toBeVisible();
  });

  test("each model can answer from its own angle, and the angles go with one message", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await page.getByRole("button", { name: "Angles", exact: true }).click();
    await page
      .getByRole("dialog", { name: "Angles for the next message" })
      .getByLabel("Claude Sonnet 5.5", { exact: true })
      .fill("the case against it");
    await page.getByRole("button", { name: "Done" }).click();
    await expect(page.getByText("Claude Sonnet 5.5: the case against it")).toBeVisible();

    await send(page, "Review this plan.");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    await expect(page.getByRole("article", { name: "Claude Sonnet 5.5's answer" }).getByTestId("reply-angle")).toHaveText(
      "Angle: the case against it",
    );
    await expect(page.getByRole("article", { name: "GPT-6.1 Sol's answer" }).getByTestId("reply-angle")).toHaveCount(0);
    // Sent with that message only, and answers asked different things get no vote.
    await expect(page.getByText("Claude Sonnet 5.5: the case against it")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Angles", exact: true })).toBeVisible();
    await expect(page.getByTestId("vote-bar")).toHaveCount(0);
  });

  test("a reasoning effort goes to the models that take it, and the others say they answered at their default", async ({
    page,
  }) => {
    await addModel(page, "Anthropic", "Claude Haiku 4.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await page.getByRole("combobox", { name: "Reasoning effort" }).click();
    await page.getByRole("option", { name: "High", exact: true }).click();
    await expect(page.getByTestId("effort-note")).toContainText("Claude Haiku 4.5 has no such level");

    await send(page, "A hard question.");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    await expect(page.getByRole("article", { name: "GPT-6.1 Sol's answer" }).getByTestId("reply-metrics")).toContainText(
      "high effort",
    );
    await expect(
      page.getByRole("article", { name: "Claude Haiku 4.5's answer" }).getByTestId("reply-metrics"),
    ).not.toContainText("effort");
    await expect(page.getByText(/Claude Haiku 4\.5 has no reasoning-effort setting/)).toBeVisible();
  });

  test("answers can be merged from just the parts you keep", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Tabs or spaces?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await page.getByLabel("How to combine the answers").click();
    await page.getByRole("option", { name: /^Pick the parts to keep/ }).click();
    await page.getByText("Pick parts").click();
    const dialog = page.getByRole("dialog", { name: "Pick the parts to keep" });
    const second = dialog.getByRole("checkbox", { name: /Scripted part two/ });
    await expect(second).toBeChecked();
    await second.uncheck();
    await dialog.getByRole("button", { name: "Merge 1 part" }).click();
    await expect(page.getByText(/^Synthesis of kept parts · /i)).toBeVisible();
  });

  test("the models score each other's answers anonymously, shown as evidence under the cards", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Vim or Emacs?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await page.getByRole("button", { name: "Have them score each other" }).click();
    const panel = page.getByRole("region", { name: "How the models scored each other's answers" });
    await expect(panel).toBeVisible();
    await expect(panel.getByText("7.0 / 10")).toHaveCount(2);
    await expect(panel).toContainText("not a verdict");
    // What the two reviewers' calls cost.
    await expect(panel.getByTestId("usage-metrics")).toContainText(/^2 calls · .* \$/);

    // Stored: it comes back with the thread, and so does what it cost.
    const cost = await panel.getByTestId("usage-metrics").textContent();
    await page.reload();
    const stored = page.getByRole("region", { name: "How the models scored each other's answers" });
    await expect(stored).toBeVisible();
    await expect(stored.getByTestId("usage-metrics")).toHaveText(cost ?? "");
  });

  test("answers picked on different branches are combined from the tree, without moving the branch point", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "First question?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    await send(page, "Second question?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await showTree(page);
    await ensureDetailZoom(page);
    const answers = nodes(page).filter({ hasText: /Scripted answer/ });
    await expect(answers).toHaveCount(4);
    await answers.first().click({ modifiers: ["Shift"] });
    await answers.last().click({ modifiers: ["Shift"] });
    const bar = page.getByRole("toolbar", { name: "Picked answers" });
    await expect(bar).toContainText("2 answers picked");
    // Picking left the next message on the latest turn (the Control Panel's status).
    await expect(page.getByText("Latest turn", { exact: true })).toBeVisible();

    await page.getByRole("toolbar", { name: "Picked answers" }).getByRole("button", { name: "Ask about them…" }).click();
    await page.getByRole("textbox", { name: "Your question about the picked answers" }).fill("Which is shorter?");
    await page.getByRole("button", { name: "Ask", exact: true }).click();
    await expect(page.locator(".react-flow__node-synthesis")).toHaveCount(1, { timeout: 20_000 });
    await expect(page.locator(".react-flow__node-synthesis")).toContainText(/Answer about the selection/i);
  });

  test("a model that fails is shown inline with a Retry, not a modal over the other replies", async ({ page }) => {
    const sent: { model?: string; parent_checkpoint_id?: string | null }[] = [];
    page.on("websocket", (ws) => {
      if (!ws.url().includes("/ws/")) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    // The chat socket opened in beforeEach; a fresh session opens one we observe.
    await newSession(page);
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, `Which is faster? [[fail:${CLAUDE}]]`);

    const error = page.getByTestId("model-error");
    await expect(error).toContainText(/Claude Sonnet 5\.5 didn.t answer/i);
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(0);

    const before = sent.filter((f) => f.model === CLAUDE).length;
    await error.getByRole("button", { name: /Retry/ }).click();
    await expect.poll(() => sent.filter((f) => f.model === CLAUDE).length).toBe(before + 1);
    // The retry is pinned to the parent the first attempt forked from.
    const retry = sent.filter((f) => f.model === CLAUDE).at(-1)!;
    expect(retry.parent_checkpoint_id).toBeTruthy();
    // The scripted failure repeats, so the inline error comes back.
    await expect(page.getByTestId("model-error")).toBeVisible();
  });

  test("the Control Panel's system prompt goes out with each turn and is remembered", async ({ page }) => {
    const sent: { message?: string; system_prompt?: string; toggles?: object }[] = [];
    page.on("websocket", (ws) => {
      if (!ws.url().includes("/ws/")) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    // The chat socket opened in beforeEach; a fresh session opens one we observe.
    await newSession(page);
    const field = page.getByLabel("System prompt");
    await expect(field).toHaveValue(""); // none by default
    await send(page, "Before any prompt");
    await expect.poll(() => sent.find((f) => f.message === "Before any prompt")).toBeTruthy();
    expect(sent.find((f) => f.message === "Before any prompt")).not.toHaveProperty("system_prompt");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await field.fill("Answer in one word.");
    await send(page, "With a prompt");
    await expect.poll(() => sent.find((f) => f.message === "With a prompt")?.system_prompt).toBe("Answer in one word.");
    expect(sent.find((f) => f.message === "With a prompt")?.toggles).not.toHaveProperty("system_prompt");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);

    await page.reload();
    await expect(page.getByLabel("System prompt")).toHaveValue("Answer in one word.");
  });

  test("switching threads mid-stream leaves the turn running, and coming back shows it", async ({ page }) => {
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "[[slow]] take your time");
    await expect(page.getByRole("button", { name: "Stop generating" })).toBeVisible();
    const threadId = await currentThreadId(page);

    // Leaving stops nothing, so it asks nothing; the other thread is ready.
    await page.getByRole("button", { name: MAIN_THREAD_TITLE, exact: false }).first().click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0);
    await page.getByPlaceholder(/Ask the arena/i).fill("ready?");
    await expect(page.getByRole("button", { name: "Send", exact: true })).toBeEnabled();

    await page.goto(`/?thread=${threadId}`);
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible({ timeout: 30_000 });
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 30_000 });
    await expect(page.getByText(/so the interface can be tested/).first()).toBeVisible();
    await expect(page.getByText("Stopped before it finished: this reply is incomplete.")).toHaveCount(0);
  });

  test("a debate pauses between rounds, resumes, and completes", async ({ page }) => {
    test.slow(); // two deliberately slow rounds
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    // [[slow]] holds each round open for seconds, so Pause always lands while
    // the first round is still streaming. Fast scripted rounds used to finish
    // before the click, and the pause took effect a round later.
    await startDebate(page, "Is a hot dog a sandwich? [[slow]]", 2);

    // The debated question heads the transcript.
    await expect(page.getByText("Is a hot dog a sandwich?").first()).toBeVisible();
    // Peers are anonymous to each other; the banner says who each label is.
    const legend = page.getByLabel("Who each participant is").first();
    await expect(legend).toContainText("GPT-6.1 Sol");
    await expect(legend).toContainText("Claude Sonnet 5.5");

    await page.getByRole("button", { name: "Pause debate" }).click();
    await expect(debateStatus(page)).toHaveText("pausing after this round");
    await expect(debateStatus(page)).toHaveText("paused", { timeout: 30_000 });
    // Held: the next round does not start while paused.
    await page.waitForTimeout(1500);
    await expect(page.getByText("DEBATE · ROUND 1/2")).toBeVisible();
    // The sidebar row reports the live status, not the server's "running".
    await expect(
      page.locator('[aria-current="true"]').getByText("paused", { exact: true }),
    ).toBeVisible();

    // While paused, Send injects into the next round rather than chatting.
    await page.getByPlaceholder(/Ask the arena/i).fill("Consider street food law");
    await page.getByRole("button", { name: "Inject into debate" }).click();
    await expect(page.getByText(/Inject:/)).toBeVisible();

    // The controls are reachable from the tree view too.
    await showTree(page);
    await expect(page.getByRole("button", { name: "Resume debate" })).toBeVisible();
    await page.getByRole("button", { name: "Arena", exact: true }).click();

    await page.getByRole("button", { name: "Resume debate" }).click();
    await expect(page.getByText("DEBATE · ROUND 2/2")).toBeVisible();
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 40_000 });
    await expect(page.getByText(answerFrom(CLAUDE)).first()).toBeVisible();
    // Each reply says what it took, and the banner what the debate cost.
    await expect(page.getByTestId("reply-metrics").first()).toContainText("$");
    await expect(page.getByTestId("debate-metrics").first()).toContainText(/^Total · .* \$/);
    // The same total after a reload, from the stored transcript.
    const total = await page.getByTestId("debate-metrics").first().textContent();
    await page.reload();
    await expect(page.getByTestId("debate-metrics").first()).toHaveText(total ?? "");
  });

  test("a model that fails mid-debate is closed out, not left spinning", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, `Settle it [[fail:${CLAUDE}]]`, 1);

    await expect(page.getByText(/failed \(scripted/).first()).toBeVisible();
    await expect(page.getByText(/no response:/)).toBeVisible();
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 20_000 });

    await showTree(page);
    await expect(nodes(page).filter({ hasText: "Thinking…" })).toHaveCount(0);
    await expect(nodes(page).filter({ hasText: /Scripted answer/ })).toHaveCount(1);
  });

  test("a debate continues through a reload, and can be synthesized after", async ({ page, request }) => {
    test.slow(); // two deliberately slow rounds, then the synthesis
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Tabs or spaces? [[slow]]", 2);
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible({ timeout: 20_000 });
    const sessionId = await page.evaluate(() => localStorage.getItem("crucible_active_debate"));

    await page.reload();
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    // Still running on the backend: the tab attached to it again, with the
    // round in progress as far as it had got.
    await expect(debateStatus(page)).toHaveText("running");
    await expect(page.getByText("Round 1 · independent answers")).toBeVisible();
    await expect(page.getByText(answerFrom(GPT)).first()).toBeVisible();
    await expect(page.getByRole("button", { name: "Pause debate" })).toBeVisible();
    const during = await (await request.get(`${BACKEND_URL}/debate/sessions/${sessionId}`)).json();
    expect(during.status).toBe("running");

    await expect(debateStatus(page)).toHaveText("completed", { timeout: 60_000 });
    await expect(page.getByText("Round 2", { exact: true })).toBeVisible();
    // The reload doubled nothing.
    await expect(page.getByText("Round 1 · independent answers")).toHaveCount(1);

    await page.getByRole("button", { name: "Write the argument map" }).click();
    await expect.poll(async () => {
      const tree = await (await request.get(`${BACKEND_URL}/debate/sessions/${sessionId}/tree`)).json();
      return tree.nodes.some((n: { id: string; metadata?: { pending?: boolean } }) => /synthesis/i.test(n.id) && !n.metadata?.pending);
    }, { timeout: 30_000 }).toBe(true);
  });

  test("a debate started as the dialog suggests ends in its argument map", async ({ page }) => {
    // The map is the debate's payoff; by default a debate used to stop one
    // step before it, with a pale button in the banner.
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Monolith or services?", 1, { map: true });
    await expect(page.getByText(/^Synthesis · Gemini 4 Neon$/i)).toBeVisible({ timeout: 30_000 });
    // Written, so the banner offers it again as a redo, not as the next step.
    await expect(page.getByRole("button", { name: "Rewrite the argument map" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Write the argument map", exact: true })).toHaveCount(0);
  });

  test("a debate synthesized from the banner is mapped by a model outside the debate", async ({ page }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Monolith or services?", 1);
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 30_000 });

    await page.getByRole("button", { name: "Write the argument map" }).click();
    // GPT and Claude debated: the map comes from Google, the first family
    // outside the debate with a key. It used to be the first participant.
    await expect(page.getByText(/^Synthesis · Gemini 4 Neon$/i)).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText(/is also debating/)).toHaveCount(0);
  });

  test("a debate interrupted by a server restart resumes in this tab and finishes", async ({ page, request }) => {
    const sessions = await (await request.get(`${BACKEND_URL}/debate/sessions`)).json();
    const seeded = sessions.find((s: { parent_thread_id: string }) => s.parent_thread_id === "thread_e2e_interrupted");
    test.skip(seeded?.status !== "interrupted", "the fixture's interrupted debate already ran; re-seed with npm run e2e:seed");

    await page.getByRole("button", { name: INTERRUPTED_THREAD_TITLE, exact: false }).first().click();
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await expect(debateStatus(page)).toHaveText("interrupted");
    await expect(page.getByText(/Stopped when the server restarted/)).toBeVisible();
    // The restored transcript comes aligned by round from the server.
    await expect(page.getByText("Round 1 · independent answers")).toBeVisible();
    // Nothing is running, so the composer must not offer to inject.
    await expect(page.getByRole("button", { name: "Inject into debate" })).toHaveCount(0);

    await page.getByRole("button", { name: "Resume the interrupted debate" }).click();
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 30_000 });
    await expect(page.getByText("Round 2", { exact: true })).toBeVisible();
  });

  test("closing a running debate stops it, so it asks first, and declining keeps it running", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Slow one [[slow]]", 2);
    await expect(debateStatus(page)).toHaveText("running");
    const sessionId = await page.evaluate(() => localStorage.getItem("crucible_active_debate"));

    await page.getByRole("button", { name: "Close debate" }).first().click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("Stop the debate?");
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(debateStatus(page)).toHaveText("running");

    await page.getByRole("button", { name: "Close debate" }).first().click();
    await page.getByRole("dialog").getByRole("button", { name: "Stop and close" }).click();
    await expect(page.getByText(/DEBATE · ROUND/)).toHaveCount(0);
    await expect.poll(async () => (await (await request.get(`${BACKEND_URL}/debate/sessions/${sessionId}`)).json()).status).toBe("completed");
  });

  test("a debate with named participants shows no participant key", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Named or not?", 1, { named: true });
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 20_000 });
    // The models saw each other's names, so there are no labels to decode.
    await expect(page.getByLabel("Who each participant is")).toHaveCount(0);
    const sessions = await (await request.get(`${BACKEND_URL}/debate/sessions?parent_thread_id=${await currentThreadId(page)}`)).json();
    expect(JSON.stringify(sessions)).toContain('"peer_labels":"named"');
  });

  test("a message after a finished debate continues it and keeps its title", async ({ page, request }) => {
    const sent: { message?: string; debate_session_id?: string; parent_checkpoint_id?: string | null }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    // The chat socket opened in beforeEach; a fresh session opens one we observe.
    await newSession(page);
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Cats or dogs?", 1);
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 20_000 });
    const sessionId = await page.evaluate(() => localStorage.getItem("crucible_active_debate"));

    await send(page, "Which argument was weakest?");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 20_000 });
    const frame = sent.find((f) => f.message === "Which argument was weakest?");
    expect(frame?.debate_session_id).toBe(sessionId);
    expect(frame?.parent_checkpoint_id).toBeNull();

    // The reply follows the debate on screen; the record the models read is
    // not shown again under the transcript, and the question appears once.
    await expect(page.getByText("Which argument was weakest?")).toHaveCount(1);
    await expect(page.getByText(/^A debate between/)).toHaveCount(0);
    await expect(page.getByText(answerFrom(GPT)).last()).toBeVisible();

    // The thread keeps the debate's title instead of being renamed by the turn.
    const threads = await (await request.get(`${BACKEND_URL}/threads`)).json();
    const id = await currentThreadId(page);
    const title = threads.threads.find((t: { id: string; title: string }) => t.id === id)?.title;
    expect(title).toMatch(/^Debate: Cats or dogs\?/);
  });

  test("a debate started mid-thread is still continued after a reload", async ({ page }) => {
    const sent: { message?: string; debate_session_id?: string }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    await newSession(page);
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await send(page, "Opening question");
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 20_000 });
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Mid-thread debate?", 1);
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 20_000 });
    const sessionId = await page.evaluate(() => localStorage.getItem("crucible_active_debate"));

    // After a reload the thread opens on its chat; reopening the debate from
    // the sidebar puts it above the thread's own messages, and a turn sent
    // under it still continues the debate.
    await page.reload();
    // This thread is the most recently active, so it is listed first.
    await page.getByRole("button", { name: "Show 1 debate" }).first().click();
    await page.getByRole("button", { name: /GPT-6\.1 Sol vs Claude Sonnet 5\.5/ }).first().click();
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await expect(debateStatus(page)).toHaveText("completed");
    await send(page, "After the reload");
    await expect.poll(() => sent.find((f) => f.message === "After the reload")?.debate_session_id).toBe(sessionId);
  });

  test("a clean profile starts from the default arena, and the selection survives a reload", async ({ page }) => {
    await openApp(page, { freshProfile: true });
    await expect(page.getByText(/^3 models$/i).first()).toBeVisible();
    const stored = await page.evaluate(() => localStorage.getItem("crucible_selected_models"));
    expect(stored).toBeNull(); // nothing picked yet: the defaults are not written

    // Narrow it to one model and reload: the pick is kept. (A family button's
    // name ends with its selected count while it has one.)
    await page.getByRole("button", { name: /^Anthropic \d+ models( \d+)?$/ }).click();
    await page.getByRole("button", { name: "Claude Sonnet 5.5" }).first().click();
    await page.getByRole("button", { name: /^Google \d+ models( \d+)?$/ }).click();
    await page.getByRole("button", { name: "Gemini 4 Neon" }).first().click();
    await expect(page.getByText(/^[23] models$/i)).toHaveCount(0);
    await page.reload();
    await expect(page.getByText("GPT-6.2 Sol", { exact: true }).first()).toBeVisible();
    await expect(page.getByText(/^[23] models$/i)).toHaveCount(0);
    expect(await page.evaluate(() => localStorage.getItem("crucible_selected_models"))).toBe(
      JSON.stringify(["gpt-6.2-sol"]),
    );
  });

  test("a debate can be deleted from the sidebar", async ({ page, request }) => {
    await addModel(page, "Anthropic", "Claude Sonnet 5.5");
    await startDebate(page, "Delete me afterwards", 1);
    await expect(debateStatus(page)).toHaveText("completed", { timeout: 20_000 });
    const sessionId = await page.evaluate(() => localStorage.getItem("crucible_active_debate"));

    const activeRow = page.locator('[aria-current="true"]').filter({
      has: page.getByRole("button", { name: "Delete debate" }),
    });
    await activeRow.getByRole("button", { name: "Delete debate" }).click();
    await page.getByRole("button", { name: "Delete", exact: true }).click();

    await expect(activeRow).toHaveCount(0);
    await expect(page.getByText(/DEBATE · ROUND/)).toHaveCount(0);
    const res = await request.get(`${BACKEND_URL}/debate/sessions/${sessionId}`);
    expect(res.status()).toBe(404);
  });

  test("a document upload passes the backend's preflight guard", async ({ page }) => {
    // The upload is a multipart POST, which the backend refuses without the
    // client header; sending that header makes the browser preflight it.
    const upload = page.waitForResponse(
      (res) => res.url().endsWith("/upload") && res.request().method() === "POST",
    );
    await page.locator('input[type="file"]').setInputFiles({
      name: "e2e-notes.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("Notes for the arena."),
    });
    expect((await upload).status()).toBe(200);
    await expect(page.getByRole("button", { name: "e2e-notes.txt" })).toBeVisible();
    await expect(page.getByText("Sent with your next message only")).toBeVisible();
  });

  test("an attached document goes out by name and is gone after the turn", async ({ page }) => {
    const sent: { document_names?: string[]; documents?: unknown }[] = [];
    page.on("websocket", (ws) => {
      if (!/\/ws\/thread/.test(ws.url())) return;
      ws.on("framesent", (f) => {
        try {
          sent.push(JSON.parse(String(f.payload)));
        } catch {}
      });
    });
    await newSession(page);
    await page.getByRole("button", { name: "Arena", exact: true }).click();
    await page.locator('input[type="file"]').setInputFiles({
      name: "brief.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("The launch moved to Thursday."),
    });
    await expect(page.getByRole("button", { name: "brief.txt" })).toBeVisible();
    // Re-attaching the same file works (the input used to keep its value).
    await page.locator('input[type="file"]').setInputFiles({
      name: "brief.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("The launch moved to Friday."),
    });
    await send(page, "When is the launch?");
    // The backend indexes an upload in the background after answering it; the
    // first one loads the embedding model, which slows the turn sent right
    // after (about 10 s here against the usual 12 s budget).
    await expect(page.getByRole("button", { name: "Stop generating" })).toHaveCount(0, { timeout: 45_000 });
    expect(sent.at(-1)?.document_names).toEqual(["brief.txt"]);
    expect(sent.at(-1)).not.toHaveProperty("documents");
    await expect(page.getByRole("button", { name: "brief.txt" })).toHaveCount(0);
  });
});

test.describe("entry points", () => {
  test("?thread= opens that thread and is dropped from the URL", async ({ page }) => {
    await page.goto("/");
    await page.evaluate(() => localStorage.clear());
    const res = await page.request.get(`${BACKEND_URL}/threads`);
    const main = (await res.json()).threads.find(
      (t: { title: string }) => t.title === MAIN_THREAD_TITLE,
    );

    await page.goto(`/?thread=${main.id}`);
    await expect(page.getByText(/What does branching buy me/).first()).toBeVisible();
    expect(new URL(page.url()).search).toBe("");
  });

  test("a rejected API key save explains why", async ({ page }) => {
    await openApp(page);
    await page.route("**/config/keys", (route) =>
      route.request().method() === "POST"
        ? route.fulfill({
            status: 403,
            contentType: "application/json",
            body: JSON.stringify({ detail: "API key configuration is only available from localhost" }),
          })
        : route.continue(),
    );
    await page.getByRole("button", { name: /^OpenAI (SET|NOT SET)$/i }).click();
    await page
      .getByPlaceholder(/Enter new key to replace|Paste your OpenAI API key/)
      .filter({ visible: true })
      .fill("sk-test-value");
    await page.getByRole("button", { name: "Save Keys" }).click();
    // Next.js renders its own (empty) route announcer with role=alert.
    await expect(
      page.getByRole("alert").filter({ hasText: /only available from localhost/ }),
    ).toBeVisible();
  });
});

# Compaction experiments — lab notes

Raw results live in `results/` (one JSON per run, every probe included).
Experiment databases (`*.sqlite`) are not committed; runs are reproducible
with the command recorded in each entry. Since 2026-12-02 the ones on the
main machine are kept compressed (`*.sqlite.zst`, 46 GB down to 1.3 GB),
together with the scaffold-audit databases of three removed worktrees
(`audit-<worktree>.sqlite.zst`). Decompress one before a run that reads it
(`zstd -d compaction.sqlite.zst`): a `--db` that doesn't exist starts empty,
so a run that would have reused earlier calls makes them again, paid.

## Conclusions so far (as of 2026-09-28)

One principle ties them together: every loss measured here was information
whose only copy was a summary. Keeping the original reachable, or asking the
summary for the current state, is what prevented it. Details and numbers are
in the dated entries below.

**Solid** (large effects, replicated across runs):

1. With a cheap summarizer, loss compounds with each pass: a fact that went
   through 1 summary survived 100% of the time, after 4 summaries 0%
   (pilots 2, 2b, 6a).
2. Bringing hidden originals back (keyword recall) rescues lossy summaries:
   flash-lite handoffs went from 9/72 to 66/72, with each later call reading
   2.8k tokens (pilot 7b).
3. gemini-3.8-flash summarizes as well as gemini-3.5-flash at about 1/6 of
   the cost per summary (pilot 4).
4. Keeping user messages verbatim (Codex CLI's rule) rescues exactly the
   user-stated facts and nothing else, at 2.3× the context per call
   (pilot 5).

**Likely** (clear effects, small scale):

5. Most loss is in the summary, not in the answering model's attention; with
   a weak summarizer, models also missed ~14% of facts that did survive
   (pilot 2b, strict re-score).
6. For small models a good summary beats the raw history: in a 23k-token
   transcript they often gave superseded values, which the summary resolved
   (pilot 2).
7. What the summarizer is asked to keep matters as much as which model it
   is: state-and-index took flash-lite from 31 to 70 of 72, about the same
   gain as switching to gemini-3.8-flash (31 → 72) (pilots 5, 7a).

**Tentative** (direction visible, not settled):

8. Old facts are lost to repeated passes rather than lack of room: one
   summary of everything kept 19/24 early facts vs 8/24 incrementally, but
   the overall paired test was not decisive, and one big pass detaches
   values from their subjects (pilot 6a).
9. A restatement adds 25 points, partly because the restatement is newer and
   went through fewer passes (pilot 6b).

**The read side** (pilots 8–10; once originals are kept, who decides what
to fetch?):

10. With the facts in view (full history or a complete summary) the model
    answers indirect questions as well as direct ones (68–72/72); keyword
    recall drops from 66/72 to 28/72 because the retriever, not the model,
    now judges relevance. A small embedding model is weak either way.
11. Letting a model choose the search terms from the summary recovers most
    of it (index + guided recall 19 → 49/72; handoff 28 → 54/72), not all.
12. **Summaries drop what the current task doesn't need, across families,
    and recall brings it back** (pilots 11, 14–16): after a change of goal,
    OpenAI and Anthropic summarizers kept 4–13 of 32 off-goal facts (Gemini
    kept most); recall restored 32/32 for both gpt-6-sol and claude-haiku-4-5.
    Not "stronger drops more" — the family's style decides how much.
    Held across generations (2026-11-10, tier C): off-goal kept less than
    on-goal under all six summarizers of two generations per family, and
    keyword recall restored 45–48 of 48 under each. "Gemini kept most" did
    not carry over (gemini-2.5-flash dropped 11 of 24 off-goal facts).
13. Tentative / failed: phrasing facts as throwaway remarks did *not* make
    summaries drop them (a lossy summarizer kept more). Surface wording is
    not low salience; the structural question (relevance that cannot be
    foreseen when a fact is stated) is still untested.
14. **Deciding what to fetch does not need a strong model** (pilots 17–18):
    with indirect questions, guided recall restored 25–31 of 32 off-goal
    facts whichever of six models (three families, two tiers each) chose the
    terms, against 16/32 for keyword recall. The cheapest (gpt-6-luna, $0.02
    for 128 calls) matched the most expensive (gemini-3.8-flash, $0.59);
    only gemini-3.5-flash-lite fell somewhat behind (25 vs 31). Once the
    question is known, relevance is an easy call; before it is known (in
    the summary) no model can make it reliably.
15. **Why the summary drops them: it can't know what comes next** (pilot 19,
    gpt-6-sol): the same conversation with the next goal announced in
    advance took off-goal facts from 4 to 30 of 32 at +30% summary length.
    Without that knowledge, the only fix was to stop compressing: a generic
    "priorities may change, keep every subject" instruction kept 32/32 with
    summaries 9× longer (5.5k of an 8k threshold) and twice as many passes.
    A weaker summarizer (claude-haiku-4-5) adds a second, separate loss: told
    the future *and* hedged, it still kept only 20/32 and lost on-goal facts
    too. Not salience (pilot 20): naming the subject as often, but as out
    of scope, left sol at 6/32.
    Held across generations (2026-11-10, tier C): announcing gained 30
    off-goal pairs and lost none across two generations of each family;
    how much it restores follows the summarizer's fidelity, not its age.
16. **With recall on, the cheapest summarizer is enough** (pilot 22):
    gpt-6-luna summaries + guided recall kept 93/96 (dense) and 62/64
    (goal switch) — no worse than the best on either — at ~1/25 of
    gemini-3.8-flash per summary. Alone, its summaries keep 42/96: once the
    originals can be fetched, the summary's job shrinks to a pointer.
    **Weakened 2026-10-25** (harness bias, last entry): the other
    summarizers' misses with recall were mostly harness artifacts. Within
    the rescored bounds gemini-3.8-flash is best on both scenarios and luna
    misses equivalence on the goal switch by 0.01–0.02 of the ±0.1 margin;
    luna is 2–3 facts behind, and stays the default on cost, not on the
    pre-registered rule.

**Changed in the app:** the re-summarize thrash fix; `SUMMARIZER_MODELS`
now leads with gpt-6-luna (pilot 22; gemini-3.8-flash before that, pilot 4),
takes the first model with a key, and the Control Panel lets a person choose; the price list, cost estimate, `--budget`
hard cap, and experiments halting on any failed model call; prompt caching
that actually hits on every provider (stable prefix, per-request context
placed per provider — see the caching entry); and **guided recall is the
default** (pilots 16–20): once history is pruned, the first of
`RECALL_MODELS` with a key (gpt-6-luna, then claude-haiku-4-5, then
gemini-3.8-flash) picks which hidden originals to show again. It is audited
against no recall (`crucible scaffold-audit`). **Measured, not adopted:**
`StateAndIndex`, `KeywordRecall`, `KeepUserMessages` — candidates, not
defaults.

**Limitations:** synthetic conversations only; 3 conversations × 24 facts
per cell; small and mid-size models; one threshold (8,000 tokens); no
multiple-comparison correction; keyword recall is favoured by probes that
name their subject. **Every run up to 2026-10-25 chained its probes** and
let the oracle guess the asked fact from the request text; conditions with
recall whose branches were re-summarized while probing are biased against
(see "Harness bias", the last entry, for the bounds and what still holds). Total spend about $80: about $41 before the budget
guard existed, about $36 metered since ($34.0 in the result and audit
files, plus calibration for runs that were then refused), and about $3 of
unmetered rewriter calls made by cost estimates before that was fixed
(see pilot 18).

## 2026-09-26 — Pilot 1: cheap models, synthetic filler

**Command:** `uv run crucible compaction-eval --scenario basic --compaction once --no-oracle --out experiments/results/pilot-cheap-2026-09-26.json`
(the flags reproduce pilot 1's design; the defaults changed with pilot 2).

**Setup.** 3 scenarios (seeds 0–2) × 40 exchanges (~6.9k tokens) × 8 planted
facts (number, name, 2 identifiers, negation, date, quote, choice), buried
mid-message. Answering models: gpt-5.4-nano, claude-haiku-4-5, gemini-3.5-flash-lite.
Summarizer: gemini-3.5-flash (app default). Conditions: never compact vs.
compact at 2,000 and 4,000 tokens. 24 paired probes per model and condition.

**Result.** Recall 1.00 in every cell (216/216). Compaction did happen: all
48 compacted probes per model saw pruned, summarized history. Judged with
`PairedProportionRule`: no detectable difference (24 concordant pairs,
95% CI for the difference ±0.14).

**Why — a ceiling effect, not evidence that compaction is safe.** The
~1.7k-token summary (≈4× compression) kept all 8 facts verbatim. The filler is
generic and repetitive, so the planted facts are the only distinctive content
in the conversation; any competent summarizer keeps them. The pilot validates
the pipeline (seeding, branching, pruning, usage capture, judging), not the
hypothesis.

**Cost signal.** The summarizer produced ~112k output tokens for 18 summaries
(~6k each, mostly thinking tokens) against ~1.7k tokens of summary text:
with a thinking summarizer, compaction's cost is dominated by the summarizer's
reasoning, not by what it writes.

**Next — make detail compete.**
1. Information-dense filler: every turn carries plausible specifics (other
   numbers, names, ids), so planted facts are no longer the only signal.
2. Distractors and updates: near-miss values ("the cap for phase 2 is
   52,000") and corrections ("the freeze moved to 21 March") — does the
   summary keep the latest value?
3. Fact load: 20–40 facts per conversation instead of 8.
4. Length: long enough to trigger 2–3 successive summaries (H3, cumulative decay).
5. A non-thinking or smaller summarizer as a condition (cost vs. retention).

## 2026-09-26 — Pilot 2: dense scenarios, live compaction

**Command:** `uv run crucible compaction-eval -t 8000 -s gemini-3.5-flash -s gemini-3.5-flash-lite --out experiments/results/pilot2-dense-2026-09-26.json`

**Design changes (all five from pilot 1's "Next").**
- `build_dense_scenario`: 140 exchanges (~23k tokens). Every turn states
  specifics about some subsystem (latency, tickets, release, owners…), so the
  24 planted facts per scenario are not the only concrete content. Fact
  attributes never appear in filler and filler values come from disjoint
  pools, so each probe has exactly one right answer.
- Variants: plain; *distractor* (a rejected proposal with another value is
  planted within ±15 exchanges); *update* (an older value is planted 3–30
  exchanges earlier, the fact states the new one). An answer containing a
  rejected or superseded value is scored wrong and counted as `stale`.
- Live compaction (`run_live_grid`): the conversation is replayed turn by
  turn through the graph's summarize step, so it is summarized several times
  as it grows (H3). The replay is shared by all answering models: every model
  sees the identical compacted context.
- Summarizer as a condition: gemini-3.5-flash (the app default) vs
  gemini-3.5-flash-lite, both at a fixed 8,000-token threshold.
- The `oracle` pseudo-model answers from the same branches: it recalls a
  fact iff the value is still in the context it is given, so its recall is
  what the summaries kept (H1). Real model recall below the oracle's is
  information present but not used (H2).
- New per-probe fields: `variant`, `stale`, `compactions` (summaries written
  after the fact was stated).

**Smoke run finding — summary thrash.** At t=2000 on a 40-exchange dense
scenario, summaries grew to ~4k tokens and a new one was written every 5
messages (12 summaries). `ThresholdPolicy` counts the summary itself in
`tokens_since_summary`, so once a summary is larger than the threshold the
policy fires on every eligible turn: each re-summary costs a summarizer call
and re-compresses already compressed text. Summaries also started to blend
filler values ("p95 latency of 305 ms (noted as 140 ms …)").

**Scoring fix (applied before reading results).** Models often answer and
then quote the source: "Litware — stated as '…picked Litware over Margie and
Contoso'". Matching stale values anywhere in the reply marked those wrong
(Haiku scored 0/9 on vendor choice in every condition). Scoring now reads
only the committed answer, the reply's first non-empty line
(`probe.committed_answer`); a reply listing two candidates without choosing
still counts as wrong. The stored answers were rescored
(`compaction_eval.rescore`); 74 of 864 probes changed. Pilot 1 is unchanged
(216/216).

**Result.** Recall, 72 paired probes per cell (3 scenarios × 24 facts):

| answering model | never compact | t8000, flash summaries | t8000, flash-lite summaries |
|---|---|---|---|
| gpt-5.4-nano | 0.875 | **1.000** | 0.458 |
| claude-haiku-4-5 | 0.806 | **0.986** | 0.472 |
| gemini-3.5-flash-lite | 0.833 | **0.972** | 0.444 |
| oracle (value still in context) | 1.000 | 1.000 | 0.486 |

Every model: flash summaries beat never compacting (+12 to +18 points, 95%
intervals exclude 0), flash-lite summaries lose to both (−33 to −54 points).

1. **The ceiling is gone, and without compaction cheap models already miss
   ~15%** of facts in a 23k-token dense conversation. Most misses are
   variant facts: gemini-3.5-flash-lite gave the superseded value on 10 of 18
   updates (stale 11), Haiku on 8. Attention over a long raw history is
   itself lossy (H4), especially for "which value is current".
2. **A good summary is better than the raw history.** gemini-3.5-flash
   summaries kept every fact (oracle 1.00) through 10–29 successive
   summaries, and resolved updates: stale answers dropped to 0. The summary
   is a consolidated state, not only a shorter transcript.
3. **With a weak summarizer the loss is in the summary (H1), not in
   attention (H2).** Models track the oracle (0.44–0.47 vs 0.49): what
   flash-lite dropped is gone, and what it kept is found.
4. **Loss compounds with each summary (H3)** — flash-lite, oracle recall by
   number of summaries a fact went through: 1 → 12/13, 2 → 16/23,
   3 → 6/19, 4 → 0/16.
5. **Repetition protects a fact.** Under flash-lite, plain facts (stated
   once) survived 9/36; distractor and update facts (the subject is
   mentioned twice) 12/18 and 14/18.

**Cost and the thrash.** gemini-3.5-flash wrote 132 summaries (flash-lite:
23). Its summaries grow past the 8,000-token threshold, so ThresholdPolicy
re-summarizes every 5 messages from then on (see the smoke-run note). Those
summaries produced ~1.57M output tokens, mostly thinking, against ~1.26M
input: the summarizer was the largest cost of the run, larger than the
answering models reading raw history (never: 1.4–1.6M input tokens per
model). Measured tokens are in the JSON; prices were not recorded. The run
cost roughly $8–10 at list prices, about twice the planned $5.

**Next.**
- Fix the thrash: measure `tokens_since_summary` without the summary itself,
  or set the threshold relative to the summary size. Then compare flash vs
  flash-lite again at equal summary counts, since part of flash's win may
  be the sheer number of refreshes.
- A summarizer without thinking (or with a thinking budget) — flash's
  retention at a fraction of its cost?
- Larger answering models: is the never-compact deficit (point 1) only a
  small-model effect?

## 2026-09-26 — Fix: re-summarize thrash

`ThresholdPolicy.should_summarize` compared `tokens_since_summary` (summary
included) with the threshold. gemini-3.5-flash summaries grew from 4.1k to
8.3k tokens over a pilot 2 conversation, so once one passed 8,000 the policy
fired on every eligible turn (every 5 messages, including during probing).

Now `ContextSnapshot.summary_tokens` is reported and re-summarizing is due
when `new_tokens > max(threshold − summary_tokens, min_new_fraction ×
threshold)` (default 0.5). While the summary is small this is exactly the old
rule. Replay check with a summarizer whose output grows 480 tokens per call
(60 exchanges, t=2000): 16 summaries before, 8 after. At pilot 2's t=8000
the floor is 4,000 new tokens, so probing (≈50 tokens per probe) no longer
re-summarizes at all.

Not fixed: the summary itself still grows without bound (the prompt asks
for a "detailed" brief and sets no length). A length target is a separate
condition to test — it trades cost against the retention flash showed.

Pilot 2's flash-vs-flash-lite comparison was made under the old rule
(flash: 10–29 summaries per fact, flash-lite: 1–5). Re-run it before
attributing flash's advantage to the model rather than to the refreshes.

## 2026-09-27 — Pilot 2b: flash vs flash-lite without the thrash

**Command:** `uv run crucible compaction-eval --no-baseline -t 8000 -s gemini-3.5-flash -s gemini-3.5-flash-lite --out experiments/results/pilot2b-no-thrash-2026-09-26.json`
(same scenarios, models and threshold as pilot 2; the never-compact
baseline is not affected by the fix and was not re-run.)

**Summaries.** flash 23 (pilot 2: 132), flash-lite 17 (23). Facts now pass
through 1–5 summaries under both summarizers, so the comparison is at equal
refresh counts. flash's summarizer output fell from ~1.57M to ~0.50M tokens;
each summary now covers more new text and thinks more (~20k output tokens
per summary vs ~12k).

| answering model | flash summaries | flash-lite summaries | pilot 2 (flash / lite) |
|---|---|---|---|
| gpt-5.4-nano | 0.986 | 0.500 | 1.000 / 0.458 |
| claude-haiku-4-5 | 1.000 | 0.417 | 0.986 / 0.472 |
| gemini-3.5-flash-lite | 1.000 | 0.278 | 0.972 / 0.444 |
| oracle | 1.000 | 0.542 | 1.000 / 0.486 |

flash beats flash-lite for every model (−46 to −72 points, intervals far
from 0). **flash's advantage is the summarizer, not the refreshes**: it
holds with a similar number of summaries per fact. flash-lite's
cumulative loss repeats (oracle by summaries survived: 1 → 10/10,
2 → 16/18, 3 → 13/20, 4 → 0/24).

**Model vs oracle under flash-lite summaries** (facts whose value the
oracle still found): nano missed 3/39, Haiku 9/39 ("I cannot find … about
the billing export"), gemini-3.5-flash-lite 19/39 (empty or invented
answers: "€15,000 … based on standard IT operations"). Caveat: the oracle
checks that the value string is somewhere in context, not that it is
still attached to its subject, so part of this gap is association lost in
the summary rather than attention. Next oracle version: require the
subject and the value in the same sentence.

**Cost** roughly $3–4 (Haiku reading the compacted context ~$2, flash
summaries ~$1.3).

## 2026-09-27 — Pilot 2c: summarizer thinking level

**Command:** `uv run crucible compaction-eval --no-baseline -t 8000 -s gemini-3.5-flash@minimal -s gemini-3.5-flash@medium --out experiments/results/pilot2c-thinking-2026-09-27.json`
Reference: the default-thinking flash condition of pilot 2b (same scenarios,
models, threshold and policy), merged by probe key for the comparisons.
`model@level` binds Gemini's `thinking_level` per call (experiments only).

One summary of 60 exchanges, measured directly: default 11.4k reasoning /
15.0k output tokens (the default behaves like `high`: 14.2k / 18.2k);
`medium` 6.7k / 9.6k; `low` and `minimal` no reasoning, ~3k output.

| answering model | high (default, 2b) | medium | minimal |
|---|---|---|---|
| gpt-5.4-nano | 0.986 | 0.972 | 0.806 |
| claude-haiku-4-5 | 1.000 | 0.986 | 0.819 |
| gemini-3.5-flash-lite | 1.000 | 0.986 | 0.819 |
| oracle | 1.000 | 1.000 | 0.861 |

| summarizer | summaries | median summary size | output tokens per summary |
|---|---|---|---|
| flash high (default) | 23 | 12.8k | ~21.6k |
| flash medium | 22 | 8.8k | ~18.1k |
| flash minimal | 20 | 6.6k | ~5.9k |
| flash-lite (pilot 2) | — | ~3k | — |

- **medium ≈ high** for every model ("equivalent" within ±0.1, intervals
  within [−0.09, +0.05]) at ~16% less summarizer output.
- **minimal loses ~18 points** (all three models, intervals exclude 0) but
  costs ~¼ of high per summary. The loss is in the summaries (oracle 0.86)
  and concentrated in plain facts (27/36) and facts through 4 summaries
  (15/24); distractor/update facts survived (35/36).

**The confound this exposes: summary size.** flash's default summaries are
~12.8k tokens of a ~23k-token conversation — barely compression, and larger
than the 8,000-token threshold itself. Haiku read 1.40M input tokens under
flash summaries vs 1.61M never compacting (−13%); under minimal 0.80M,
under flash-lite 0.53M. Retention so far tracks summary size (12.8k → 1.00,
8.8k → 1.00, 6.6k → 0.86, ~3k → ~0.5), so "flash is a better summarizer"
and "flash writes longer summaries" are not yet separated. Pilot 2's
"a good summary beats the raw history" still holds (consolidation removes
stale values), but most of flash's retention is bought with size.

**Next.** A length target in the summary prompt (e.g. 1.5k / 3k / 6k
tokens) for flash and flash-lite: recall per summary token, which is the
number a policy needs. With several conditions on the same probe set, apply
Ordal's winner's-curse correction (`ordal.shrinkage.estimate_prior`;
Ordal is adaptive-iteration renamed) before reporting the best one.

**Cost** roughly $3–4 (Haiku ~$2, flash summaries ~$1.3).

## 2026-09-27 — Strict oracle: kept values stay attached

A summary can keep "5592" while losing that it was the CDN purge job's port,
so the plain oracle (value anywhere in context) could overstate what
survived. `probe.value_attached` requires the value to be attached to its
subject: on a line mentioning the subject, or with this subject as the
nearest subject mentioned before it (its section, however long). A first
version (value within 200 characters of the subject) was wrong: flash writes
per-subsystem sections with long bullet lists, and it marked 21% of facts
"detached" that every model answered correctly.

Re-scored offline for pilots 2b and 2c, from the stored oracle branches,
pruned exactly as the drafting node prunes (the loose re-score reproduces the
recorded oracle recall exactly):

| summaries | oracle | oracle-strict | models missed a fact that was attached |
|---|---|---|---|
| flash (default thinking) | 1.000 | 1.000 | 1 / 216 |
| flash@medium | 1.000 | 1.000 | 4 / 216 |
| flash@minimal | 0.861 | 0.861 | 10 / 216 |
| flash-lite | 0.542 | 0.542 | 31 / 216 |

No model ever answered correctly when the value was detached. Two findings:

- Summaries in these runs never kept a value while losing its subject:
  loss is all-or-nothing per fact (H1).
- The pilot 2b gap between models and the oracle under flash-lite summaries
  is therefore attention, not lost association (H2): models miss ~14% of the
  facts a terse summary did keep, against ~0.5% under flash's long summaries.

## 2026-09-27 — What these runs cost, and budget control

The earlier "cost" lines in these notes used guessed prices and were far too
low (gemini-3.5-flash was assumed $2.50/1M output; it is $9.00). At official
prices (`app/catalog/data/prices.json`, checked 2026-09-27), from each run's
recorded usage:

| run | cost | of which gemini-3.5-flash (summarizer) | Haiku |
|---|---|---|---|
| pilot 1 | $1.90 | $1.22 | $0.53 |
| pilot 2 | $22.61 | $15.98 | $4.50 |
| pilot 2b | $7.81 | $4.88 | $2.00 |
| pilot 2c | $8.28 | $5.27 | $2.18 |

About $41 in total, plus the unrecorded smoke/calibration calls and the
length-target run stopped at 27 of 1,080 probes (61 summaries written). The
summarizer's reasoning tokens at $9/1M are most of it.

Price facts that change experiment defaults: gpt-6-luna ($0.10/$0.50) is half
of gpt-5.4-nano ($0.20/$1.25); gemini-3.8-flash ($0.75/$3.75 until
2026-12-31, then $1.50/$7.50) is cheaper than gemini-3.5-flash ($1.50/$9.00)
and, in one measured summary, reasoned half as much ($0.025 vs $0.088 per
summary, both keeping 5/5 planted facts); gemini-3.1-flash-lite
($0.25/$1.50) undercuts 3.5-flash-lite.

`compaction-eval` now requires `--budget`: calibration calls, a dry-run
estimate, refusal above budget, and a hard stop. Back-test on pilot 2c's
settings: estimate $6.27, actual $8.28 — the planning figure is the
estimate × 1.35.

## 2026-09-27 — Pilot 4: gemini-3.8-flash as the summarizer

**Command:** `uv run crucible compaction-eval --budget 1.5 --no-baseline -t 8000 -s gemini-3.8-flash -m gpt-6-luna -m gemini-3.1-flash-lite --out experiments/results/pilot4-flash38-2026-09-27.json`
Same scenarios, threshold and policy as pilot 2b; the gemini-3.5-flash
reference is 2b's (oracle probes pair by scenario and fact across runs).

**Cost.** Estimated $1.02 (a separate `--estimate` run said $0.73: the
calibration call varies), spent $0.82 + $0.03 calibration, cap $1.50.

| summarizer | oracle recall | summaries | median size | cost per summary |
|---|---|---|---|---|
| gemini-3.5-flash (2b) | 1.000 | 23 | 12.8k | ~$0.21 |
| **gemini-3.8-flash** | **0.972** | 17 | 6.4k | **~$0.032** |
| gemini-3.5-flash-lite (2b) | 0.542 | 17 | ~3k | ~$0.01 |

- 3.8-flash vs 3.5-flash (oracle, 72 paired probes): **equivalent**,
  −2.8 points, 95% interval [−9.6, +2.7] inside ±10. It lost 2 plain facts
  (a quote, a port), both after 4 summaries; stale answers 0.
- gpt-6-luna and gemini-3.1-flash-lite answered exactly as well as the
  oracle (0.972 each): nothing the summaries kept was missed.
- Its summaries are half the size of 3.5-flash's, so answering reads less
  too. At the price from 2027-01-01 ($1.50/$7.50) a summary would cost
  ~$0.06, still ~3.5× cheaper than 3.5-flash.

**For the app:** gemini-3.8-flash is the better default summarizer
(`SUMMARIZER_MODELS`), at the same retention for ~1/6 of the cost.

## 2026-09-27 — Pilot 5: Codex CLI's compaction as conditions

**Command:** `uv run crucible compaction-eval --budget 3.2 --no-baseline -t 8000 -s gemini-3.5-flash-lite -s gemini-3.8-flash --keep recent --keep user --instruction brief --instruction handoff --assistant-facts 0.5 -m gpt-6-luna --out experiments/results/pilot5-codex-style-2026-09-27.json`
New scenarios: half of the 24 facts per conversation are stated by the
assistant. Estimated $2.06 (+$0.08 calibration), spent $2.47, cap $3.20.

How the tools compact (read 2026-09-27): **Codex CLI** (open source,
openai/codex 9db8162d65) auto-compacts at 90% of the context window; the
working model writes a "handoff summary for another LLM that will resume the
task" (`HandoffBrief`); the new history is **every user message verbatim,
newest first, up to 20,000 tokens**, plus the summary; assistant turns and
tool output are dropped; after compacting it warns that multiple compactions
make the model less accurate. **Claude Code** (docs only): clears old tool
output first, then summarizes; "your requests and key code snippets are
preserved"; CLAUDE.md is reloaded; a "Compact Instructions" section or
`/compact <focus>` steers it; threshold not documented.

Oracle recall (72 probes per cell; 36 user-stated, 36 assistant-stated):

| summarizer | keep | instruction | user-stated | assistant-stated | summary | read per probe |
|---|---|---|---|---|---|---|
| flash-lite | recent | brief | 17/36 | 14/36 | 5.6k | 5.8k |
| flash-lite | recent | handoff | 7/36 | 3/36 | 0.9k | 2.1k |
| flash-lite | **user** | brief | **36/36** | 16/36 | 3.2k | 13.1k |
| flash-lite | user | handoff | 36/36 | 2/36 | 0.8k | 9.7k |
| 3.8-flash | recent | brief | 36/36 | 36/36 | 7.8k | 9.5k |
| 3.8-flash | recent | **handoff** | 36/36 | **34/36** | **1.3k** | **3.7k** |
| 3.8-flash | user | brief | 36/36 | 35/36 | 6.9k | 16.4k |
| 3.8-flash | user | handoff | 36/36 | 36/36 | 1.8k | 10.8k |

(gpt-6-luna matched the oracle except under flash-lite/recent/brief: 0.375
vs 0.431.)

1. **Keeping user messages rescues exactly what the user said** (flash-lite:
   17 → 36 of 36, +53 points, interval [+34, +68]) and nothing else
   (assistant-stated 14 → 16, no detectable difference), at 2.3× the context
   per call.
2. **Codex's handoff prompt writes summaries ~1/6 the size.** With a weak
   summarizer that is ruinous for anything not kept verbatim (assistant-stated
   14 → 3 of 36, −31 points). With gemini-3.8-flash it is nearly free
   (36 → 34, no detectable difference) and cuts what every later call reads
   from 9.5k to 3.7k tokens.
3. **Why Codex can afford a short handoff:** what the user said is kept
   verbatim, and what the agent learned lives in the repository and can be
   re-read — the summary only has to carry state and next steps. In a
   conversation whose details exist only in the chat (The Crucible's case),
   the same design depends entirely on a strong summarizer.
4. **This refines "retention tracks summary size" (pilot 2c).** gemini-3.8-flash
   kept 34/36 assistant facts in 1.3k-token handoffs while flash-lite lost
   most of them in 5.6k-token briefs: for a capable summarizer the limit is
   what it chooses to keep, not the room it has. Size mattered earlier because
   it was confounded with the summarizer's ability (flash thinking levels).

## 2026-09-27 — Pilot 6: why detail is lost (oracle only, flash-lite)

Four runs, gemini-3.5-flash-lite summaries, oracles only, t=8000, same seeds.
$0.52 in total (each capped at $0.50).

**6a. Passes or capacity?** The same conversations summarized *live* (as they
grow: facts pass through 1–4 summaries) or *once* (a single summary of
everything at probe time). If loss comes from each pass, "once" keeps old
facts; if the summary simply has no room, it loses them too.

| | early facts | mid | late | all |
|---|---|---|---|---|
| live, value present | 8/24 | 20/30 | 18/18 | 0.639 |
| once, value present | 22/24 | 28/30 | 16/18 | 0.917 |
| live, value attached to its subject | 8/24 | 20/30 | 17/18 | 0.625 |
| once, value attached | 19/24 | 22/30 | 13/18 | 0.750 |

- **Old facts are lost to repeated passes, not to lack of room**: a single
  pass over the whole conversation kept 19–22 of the 24 early facts that
  incremental summarizing lost (8/24). Live recall by summaries survived:
  1 → 17/18, 2 → 13/17, 3 → 7/20, 4 → 8/16.
- **One big pass has its own cost**: it keeps values but detaches them
  (92% present vs 75% attached — the only run where the two oracles differ
  much), and it loses more late facts (13/18 vs 17/18). Overall (strict)
  once vs live: +12.5 points, interval [−3.5, +27.7], not decisive.
- So both mechanisms exist, at different ages: each summary pass drops some
  of what the previous one kept (compounding for old facts), and a summary of
  a lot of material at once blurs which value belongs to what.

**6b. Does repetition itself protect a fact?** Plain facts only, with and
without a later restatement ("To repeat what was said earlier: …", 5–30
exchanges after). The facts, values, positions and filler are identical;
only the 24 restatements differ.

- 23/72 → 41/72 kept: **+25 points, interval [+11.7, +36.9]**. By summaries
  since the first mention: 3 → 0/20 vs 10/19, 4 → 0/16 vs 3/24.
- Caveat: the restatement is also a *later* copy, so part of the gain is that
  the latest mention went through fewer passes. Separating the two needs the
  restatement in the same summary window as the original.

## 2026-09-27 — Pilot 7a: a state-and-index instruction

**Command:** `uv run crucible compaction-eval --budget 1.4 --no-baseline -t 8000 -s gemini-3.5-flash-lite -s gemini-3.8-flash --assistant-facts 0.5 -m gpt-6-luna --instruction state --recall none --out experiments/results/pilot7a-state-2026-09-27.json`
Same scenarios as pilot 5 (half the facts stated by the assistant); brief
and handoff rows are pilot 5's. Spent $1.03 against an in-run estimate of
$0.58 — beyond the ×1.35 planning factor; a separate estimate an hour
earlier had said $0.97. One calibration call per condition is too noisy for
the estimate; the hard cap is what bounds a run.

`StateAndIndex` asks for what cannot be recovered otherwise: every decision,
agreed value, constraint and open item with who stated it, only the latest
value of anything changed, and a one-line index of topics.

| summarizer | instruction | user-stated | assistant-stated | gpt-6-luna | summary | read per probe |
|---|---|---|---|---|---|---|
| flash-lite | brief | 17/36 | 14/36 | 27/72 | 5.6k | 5.8k |
| flash-lite | handoff | 7/36 | 2/36 | 9/72 | 0.9k | 2.1k |
| flash-lite | **state** | **35/36** | **35/36** | **69/72** | 10.2k | 10.9k |
| 3.8-flash | brief | 36/36 | 36/36 | 72/72 | 7.8k | 9.5k |
| 3.8-flash | handoff | 36/36 | 34/36 | 70/72 | 1.3k | 3.7k |
| 3.8-flash | **state** | 36/36 | 36/36 | 72/72 | **5.7k** | **7.7k** |

(strict oracle)

- **The instruction decides what a weak summarizer keeps.** Asked for "a
  concise, detailed technical brief", flash-lite kept 31/72; asked for every
  decision and current value, 70/72. It did so by writing twice as much:
  the gain costs context on every later call (10.9k vs 5.8k per probe).
- With gemini-3.8-flash the state instruction keeps everything with smaller
  summaries than the brief (5.7k vs 7.8k): the best retention per token read
  in these runs apart from the handoff, which loses a little.
- Combined with pilot 6: loss comes from what each pass chooses to drop, and
  telling the summarizer *what kind* of thing must survive (values,
  decisions, who said them) changes that choice far more than the choice of
  a cheap model does.

## 2026-09-27 — Pilot 7b: bringing hidden messages back (recall)

**Command:** `uv run crucible compaction-eval --budget 3.2 --no-baseline -t 8000 -s gemini-3.5-flash-lite -s gemini-3.8-flash --assistant-facts 0.5 -m gpt-6-luna --instruction brief --instruction handoff --instruction state --recall keyword --out experiments/results/pilot7b-recall-2026-09-27.json`
(A first attempt with a $2.60 cap was refused by the budget check: the
re-calibrated estimate plus margin was $3.01.) Estimated $2.07 + $0.10
calibration, spent $2.18. Rows without recall are pilots 5 and 7a.

`KeywordRecall`: before each call, the up to 4 hidden messages (pruned, not
in the retained window) sharing the most distinctive words with the latest
user message come back as a quoted excerpt, oldest first.

| summarizer | instruction | recall | strict oracle | gpt-6-luna | read per probe |
|---|---|---|---|---|---|
| flash-lite | brief | – | 31/72 | 27/72 | 5.8k |
| flash-lite | brief | keyword | **67/72** | **67/72** | 5.3k |
| flash-lite | handoff | – | 9/72 | 9/72 | 2.1k |
| flash-lite | handoff | keyword | **66/72** | **66/72** | **2.8k** |
| flash-lite | state | – | 70/72 | 69/72 | 10.9k |
| flash-lite | state | keyword | 72/72 | 72/72 | 11.7k |
| 3.8-flash | brief / handoff / state | – | 72 / 70 / 72 | 72 / 70 / 72 | 9.5k / 3.7k / 7.7k |
| 3.8-flash | brief / handoff / state | keyword | 72 / 72 / 72 | 72 / 72 / 72 | 7.9k / 3.7k / 7.8k |

- **Recall rescues lossy summaries**: flash-lite brief +50 points
  ([+36, +61]), handoff +79 points ([+66, +86]). Where the summary already
  kept everything, recall changes nothing (equivalent within ±0.1).
- **The cheapest configuration that keeps ~all detail**: flash-lite writing
  1k-token handoffs plus recall — 66/72 while every later call reads 2.8k
  tokens, a third of what a detailed brief costs to carry.
- This is the "never let the summary be the only copy" principle measured:
  once the original is reachable, the summary only has to be good enough to
  continue from, not a complete record.
- Caveat: probes name their subject, which is kind to keyword search; real
  follow-up questions are vaguer. Embedding search or a model-driven lookup
  (using the summary's index) is the next test, as are real conversations.

## 2026-09-28 — Toward the read side: indirect questions (retrieval, offline)

The research question moves from *how well* a summary keeps detail (a
capability question, redone for every model) to *when* the relevance
decision is made. Compaction decides what matters before the question
exists; recall decides at read time, but then has to know what to fetch.

`--questions indirect` asks by what a subject does instead of its name
("Which network port should the firewall allow for the task that clears
cached files at the edge?" instead of "Which port does the CDN purge job
listen on?"). No subject word appears in any indirect question
(`probe.SUBJECT_DESCRIPTIONS`). `EmbeddingRecall` ranks hidden messages by
cosine similarity with the app's local embedding model (all-MiniLM-L6-v2).

Retrieval alone, no model calls: over each full conversation (280 messages,
half the facts stated by the assistant), is the message that stated the fact
among the top 4 for its question?

| | direct question | indirect question |
|---|---|---|
| KeywordRecall | 66/72 | **24/72** |
| EmbeddingRecall (MiniLM) | 27/72 | 22/72 |

- Taking away the subject's name cuts keyword retrieval to a third.
- The small embedding model is weak even for direct questions: every
  message in these conversations has the same shape (subsystem + metric), so
  sentence embeddings barely separate them. Retrieval quality, not storage,
  becomes the bottleneck once originals are kept.
- Pilot 8 (below) measures how this turns into lost answers.

## 2026-09-28 — Pilot 8: who has to understand the question

Same scenarios as pilots 5/7 (half the facts assistant-stated), t=8000,
gpt-6-luna answering (gemini-3.8-flash also answered the first run). Runs:
`pilot8a` (indirect: full history + flash-lite handoff with keyword or
embedding recall, luna and 3.8-flash; stopped at its $3.00 cap after $3.04,
recall conditions incomplete), `pilot8a2` (indirect recall conditions again,
luna only), `pilot8b` (indirect, 3.8-flash state summaries), `pilot8c`
(direct, embedding recall). Direct keyword and direct state rows are pilots
7b/7a. About $4.2 in total (cap $10). The first run's estimate was $1.81:
gemini-3.8-flash as an answering model reasons a very variable amount per
call, which the one-call calibration cannot see.

| gpt-6-luna recall (strict oracle in brackets) | direct | indirect |
|---|---|---|
| Full history, no compaction | – | 68/72 (72/72); gemini-3.8-flash 62/62 |
| flash-lite handoff + keyword recall | 66/72 (66) | **28/72** (29) |
| flash-lite handoff + embedding recall | 27/72 (29) | 32/72 (33) |
| gemini-3.8-flash state summary, no recall | 72/72 (72) | **72/72** (72) |

- Keyword recall: direct → indirect −53 points ([−64, −39]). Embedding
  (MiniLM) recall is poor either way (no detectable difference).
- With indirect questions, a strong state summary beats summary + keyword
  recall by 61 points ([+49, +72]).
- **When the model sees the facts, wording doesn't matter**: with the full
  history or a complete summary, luna maps "the task that clears cached files
  at the edge" to the CDN purge job almost every time. The model can make the
  relevance decision at read time.
- **Recall moves that decision to the retriever**, and a lexical or small
  embedding retriever is far weaker at it than the model. Lazy recall only
  beats eager summarizing if whoever chooses what to fetch understands the
  question as well as the model does.
- So both families fail by capability, in different places: an eager summary
  by the summarizer (compounding per pass), lazy recall by the retriever.
  The structural part — facts that are unremarkable when stated and needed
  later — is still untested: every fact here is salient, which is why a
  complete summary kept them all.

Next: model-driven lookup (the answering model sees the summary's index and
names what to fetch) against keyword/embedding recall, and "sleeper" facts
that read like filler when stated.

## 2026-09-28 — Pilot 9: let a model decide what to fetch

**Command:** `uv run crucible compaction-eval --budget 1.0 -m gpt-6-luna --assistant-facts 0.5 -t 8000 --questions indirect --no-baseline -s gemini-3.5-flash-lite --instruction index --instruction handoff --recall keyword --recall guided --out experiments/results/pilot9-guided-2026-09-28.json`
Estimated $0.24, spent $0.32.

`GuidedRecall`: before each call, gpt-6-luna reads the visible summary and
the question and names what to search for; keyword recall then uses those
terms. `IndexOnly` summaries only list the topics that came up.

| indirect questions (gpt-6-luna; strict oracle) | keyword recall | guided recall |
|---|---|---|
| flash-lite index-only summary (median 168 tokens) | 19/72 (16) | **49/72 (51)** |
| flash-lite handoff (median ~1k tokens) | 28/72 (28) | **54/72 (55)** |
| reference: direct questions, handoff + keyword (pilot 7b) | 66/72 | – |

- Handing the relevance decision back to a model recovers most of what
  indirect wording cost: +42 points ([+28, +53]) with an index, +36
  ([+23, +47]) with a handoff. It does not fully close the gap to direct
  questions (55 vs 66).
- flash-lite's "index" was tiny (168 tokens for ~40 subjects), so it likely
  left subjects out; the rewriter cannot name what the index never
  mentioned. A complete index is the obvious next check.
- Cost stays low: the rewrite call reads the summary and the question
  (luna input per probe 3.7k–6.1k tokens, rewrite included).

## 2026-09-28 — Pilot 10: facts stated as throwaway remarks ("sleeper" test)

**Commands:** `pilot10a/b` with `--asides --fact-variants plain`, `pilot10c/d`
the same without `--asides` (10c/10d on their own databases, run in
parallel); gpt-6-luna answering, half the facts assistant-stated, t=8000.
Spent $0.62 + $0.50 + $0.72 + $0.51. A first 10c attempt hit the Google
project's monthly spending cap: every summary failed with 429, the app
carried on without summaries, and the run was discarded. Experiments now
halt on any failed model call (`Spend.errors`).

`as_asides` restates each fact as a throwaway remark ("(Side note, probably
irrelevant: the staging database listens on port 6543.)"); values, subjects,
positions and filler are identical, so plain and aside runs pair by fact.

| strict oracle | plain | aside | paired plain → aside |
|---|---|---|---|
| full history | 72/72 | 72/72 | equivalent |
| flash-lite brief | 16/72 | 23/72 | no detectable difference (luna: +14 [+5, +23]) |
| flash-lite handoff | 1/72 | 18/72 | **+24 [+13, +35]** |
| flash-lite brief + keyword recall | 68/72 | 67/72 | equivalent |
| flash-lite handoff + keyword recall | 69/72 | 67/72 | equivalent |
| 3.8-flash state-and-index | 72/72 | 72/72 | equivalent |

- **The prediction failed.** Sounding unimportant did not make a fact more
  likely to be dropped; with a lossy summarizer, asides survived *more*
  often. The strong summarizer and recall kept everything either way.
- Likely reason: in filler where every sentence has the same shape, an aside
  ("Side note, probably irrelevant: …") is *more* distinctive, not less.
  Surface hedging is not low salience for an LLM. This manipulation did not
  produce sleeper facts, so the structural question is still open.
- A better sleeper design ties salience to the *task* rather than to wording:
  give the conversation a goal, plant facts that are off-goal when stated,
  and later make them matter. A task-focused summary (e.g. Codex's handoff)
  should drop exactly those.
- Aside: flash-lite handoffs keep almost no plain details (1/72), fewer than
  with mixed variants (9/72 in pilot 5): a handoff summary is a pointer, not
  a record, and needs recall behind it.

## 2026-09-28 — Cost: prompt caching was defeated by a timestamp

Recorded experiment spend at official prices: Google $40.2, Anthropic $9.2,
OpenAI $3.3 (plus ~$5–7 of unrecorded Gemini calls: the stopped length run,
calibrations, one-off checks) — consistent with the Google bill of about
NT$1,500. Roughly $20 of the Gemini spend was avoidable (the re-summarize
thrash and the $9/1M-output gemini-3.5-flash at full thinking).

Cache hits across pilots 5–10 were ~1%: every drafting call began its system
prompt with the current time to the second, so no two calls shared a prefix.
The time (and recalled excerpts) now ride with the latest user message
(`graph._with_request_notes`), and a test keeps the prefix stable.

One conversation, no compaction, before → after:

| model | cache hits before | after |
|---|---|---|
| gemini-3.5-flash-lite | 0% | **76%** (billed at 1/10) |
| gpt-6-luna | 0% | 0% |

gpt-6-luna is provider behaviour, checked directly: a long *single* system
message is cached on the second call (7,722 of 7,732 tokens), but the same
text as a ~120-message conversation is never read from cache (cache writes
reported every time, 0 cached, with gaps of 3–15 s). Not something the app
can fix without flattening history into one message.

## 2026-09-28 — Prompt caching per provider (verified)

Each provider caches a different way; one message layout does not suit all.

- **OpenAI, GPT-5.6+ (gpt-6-luna)** — official docs: in the default
  implicit mode the API places a cache breakpoint at the end of the latest
  user message (and after the initial developer block); cache writes cost
  1.25× input. Growing three-turn conversation, ~7k-token prefix:

  | per-request context (time, excerpts) | turns 2–3 |
  |---|---|
  | none | 7,041 / 7,067 tokens read from cache |
  | inside the user message | **0 read, full prefix re-written every turn (1.25×)** |
  | its own trailing system message | 7,075 / 7,118 read |

  So with the context inside the user message, OpenAI calls cost *more* than
  with no caching. `CachingChatOpenAI` moves the per-request block into a
  trailing system message (not a breakpoint position); through the app's
  own assembly: 0 → 6,989 → 7,028 tokens read.
- **Anthropic** — no caching without a `cache_control` marker.
  `CachingChatAnthropic` marks the last block the next turn will repeat (the
  question, not the per-request block after it); claude-haiku-4-5 reads
  7,403 → 7,442 tokens per turn and writes only the ~40 new ones. A marker
  on the per-request block wrote every turn and never read.
- **Gemini** — implicit prefix caching, no markers; hits are probabilistic
  (76% over 24 consecutive probes, 0 over three quick calls).

## 2026-09-28 — Toward model-independent results: scaffold audit and task scenarios

Principle: every mechanism between the conversation and the model must name
the baseline it beats and carry a test that shows when it stops beating it.
The gap it closes is both the research variable and the retirement signal:
when a newer model closes the gap by itself, the scaffold has nothing left to
fix and can only get in the way.

- `crucible scaffold-audit` (`services/scaffold_audit.py`): compaction
  (non-inferior to the full history), the verbatim window, and the measured
  candidates (state-and-index, keep-user-messages, keyword and guided recall),
  each paired against its baseline on current models; verdicts keep / retire /
  harmful / inconclusive appended to `experiments/audit/history.jsonl`;
  `--report` flags stale verdicts; `catalog-sync` prompts a re-audit when
  models are added or changed. It only protects what the probes measure
  (detail recall), not tone, refusals or latency.
- `--scenario task` (`probe.build_task_scenario`): one stated goal, eight
  on-goal facts and eight about a subject nobody is working on yet (stated
  plainly, mentioned nowhere else), then a switch of goal to that subject.
  Relevance is set by the task, not by wording — the fix for pilot 10's failed
  manipulation. The stand-in summarizer cannot show goal-awareness, so the
  manipulation check needs a small real run (a task-focused handoff should
  drop off-goal facts; if it doesn't, the design failed again).

Estimates (oracle only): manipulation check, 2 conversations × six
summarizer/instruction conditions, $1.07 (plan up to $1.44); retention
horizon, dense scenarios at 300 exchanges and t=4000 (~22 summaries per
conversation) for flash and flash-lite × brief/state, $3.25 (plan up to
$4.38).

## 2026-09-28 — Pilot 11: task-relevant facts (manipulation check) and a lost horizon run

**Pilot 11** (`--scenario task`, 2 conversations, oracle only, t=8000,
flash-lite and gemini-3.8-flash × brief / handoff / state). Spent $0.49 +
$0.12 calibration.

| strict oracle | on-goal kept | off-goal kept | off − on (paired by fact kind) |
|---|---|---|---|
| gemini-3.8-flash, all three instructions | 44/48 | 30/48 | **−29 points [−43, −14]** |
| gemini-3.5-flash-lite, all three | 25/48 | 19/48 | −12 [−27, +3], no detectable difference |
| per condition, 3.8-flash brief / handoff / state | 15, 13, 16 of 16 | 10, 6, 14 of 16 | – |

- The manipulation works where pilot 10's failed: relevance set by the task,
  not by wording, and the facts are stated exactly like every other.
- **The strong summarizer is the task-selective one**: it keeps nearly every
  on-goal fact and drops a third of the off-goal ones. The cheap one loses
  both about equally. This is the first loss that a stronger summarizer makes
  larger rather than smaller — what matters later but not now is what a good
  summary is *designed* to leave out. Small sample (2 conversations);
  needs replication, answering models, and recall conditions (recall should
  bring off-goal facts back, since it decides after the goal switch).

**Pilot 12 (retention horizon) produced nothing.** 300-exchange dense
conversations at t=4000 (~22 summaries each): estimated $3.33, spent $5.13
against a $5.00 cap, zero probes. All conditions replayed in parallel; the
summaries grew with every fold, the estimate (one calibration summary) missed
that by 1.54×, and the cap stopped every replay before any finished, losing
all of them. Fixes: `run_budgeted` now runs conditions one at a time,
cheapest first, admits a condition only if the remaining budget covers its
planned cost, and saves results after each (`--out` is written
progressively); summarizer calibration folds a first summary into a second,
so growth is in the estimate.

## 2026-09-28 — Pilot 12b: horizon, strong summarizer (partial); planning margin learned

**Pilot 12b** (dense, 300 exchanges, t=4000, gemini-3.8-flash brief, oracle
only): estimated $0.81, stopped at its $1.40 cap after $1.45 — one condition,
so admission kept the probes it had: 24 of 48. Facts that went through 3–22
summaries: 17/24 kept (0.71), losses scattered across pass counts with no
visible cliff (earlier: ~100% at 4–5 passes). Some decay at long horizons;
too few probes for a shape. Median summary 3.4k tokens.

**Pilot 13** (task replication with recall and gpt-6-luna) was refused before
running: re-calibrated with the two-step summarizer calibration, the plan was
$5.68 against a $4.60 cap. $0.42 of calibration spent.

**The planning margin is now learned** (`compaction_eval.planning_factor`):
the 90th percentile of actual / estimated cost over past result files
(runs stopped at their cap count with their lower-bound ratio), never below
1.35. Past runs cost 0.55× to 1.8× their estimate; the learned margin is
currently 1.78×. The CLI passes it to `run_budgeted`, which uses it for the
refusal check and for admitting conditions.

**Scope warning for every summarizer result so far:** all summarizers were
Gemini (3.5-flash, 3.8-flash, 3.5-flash-lite). Answering models spanned
OpenAI, Anthropic and Google; summarizers did not. Until a cheap and a strong
summarizer from each family show the same direction, these are findings
about Gemini summarizers.

## 2026-09-28 — Pilot 14: off-goal loss across summarizer families; pilot 15: recall rescue

**Pilot 14** (`--scenario task`, 4 conversations, oracle only, t=8000,
detailed-brief instruction; estimated $2.28, spent $1.00):

| summarizer | on-goal kept | off-goal kept | off − on (paired by kind) |
|---|---|---|---|
| gpt-6-luna | 23/32 | 5/32 | −56 [−70, −35] |
| gpt-6-sol | 29/32 | 4/32 | −78 [−88, −57] |
| claude-haiku-4-5 | 22/32 | 7/32 | −47 [−62, −26] |
| claude-sonnet-5 | 22/32 | 13/32 | −28 [−43, −11] |
| gemini-3.5-flash-lite | 15/32 | 13/32 | −6, no detectable difference |
| gemini-3.8-flash | 28/32 | 26/32 | −6, no detectable difference |

- **Dropping what the current task doesn't need is not a Gemini quirk — it
  is widespread, and Gemini does it least.** Four of four OpenAI and
  Anthropic summarizers lose off-goal facts significantly; the OpenAI ones
  keep almost none (5/32 and 4/32).
- **It is not "stronger drops more".** Pilot 11's reading (from Gemini alone,
  2 conversations) does not generalize: within OpenAI the stronger model is
  more selective, within Anthropic the stronger one is *less* selective, and
  Gemini 3.8-flash showed −29 (pilot 11, 3 instructions), −16 (pilot 15) and
  −6 (here) on overlapping scenarios. The family (its summarizing style)
  matters more than strength.
- What holds across families: a task-focused summary drops information the
  task doesn't need yet, and no summarizer can know the goal will change.

**Pilot 15** (same scenarios, gemini-3.8-flash brief, keyword and guided
recall with gpt-6-luna choosing the search terms; estimated $1.33, spent
$0.68): off-goal 26/32 without recall, 28/32 with keyword recall (+6, no
detectable difference), **31/32 with guided recall** (+16 [−1, +33]); the
on/off gap closes to 0 with guided recall. Gemini 3.8-flash leaves little to
rescue here; the decisive rescue test is with a summarizer that drops almost
everything off-goal (gpt-6-sol: 4/32).

Estimates now overshoot (actual 0.44× and 0.51×): the learned margin and the
two-step calibration are conservative for short runs, and the calibration
cache made the run use exactly the approved estimate.

## 2026-09-28 — Pilot 16: recall brings back every off-goal fact (two families)

`--scenario task`, 4 conversations, oracle only, t=8000; gpt-6-sol and
claude-haiku-4-5 summaries (the two most goal-selective in pilot 14), each
without recall, with keyword recall, and with guided recall (gpt-6-luna
choosing the terms). Estimated $2.23, spent $0.65.

| strict oracle | on-goal | off-goal | off-goal vs no recall |
|---|---|---|---|
| gpt-6-sol | 31/32 | **4/32** | – |
| gpt-6-sol + keyword recall | 32/32 | **32/32** | +88 [+69, +95] |
| gpt-6-sol + guided recall | 32/32 | **32/32** | +88 |
| claude-haiku-4-5 | 20/32 | **5/32** | – |
| claude-haiku-4-5 + keyword recall | 32/32 | **32/32** | +84 [+65, +93] |
| claude-haiku-4-5 + guided recall | 32/32 | **32/32** | +84 |

- **Deciding at read time recovers exactly what deciding at write time
  loses.** A summary is written for the goal of the moment; the facts it
  leaves out are the ones a later goal needs. Recall looks at the history
  after the question exists, so the change of plans costs nothing — in both
  families, from 4–5 of 32 to 32 of 32.
- Recall also repaired Haiku's on-goal losses (20 → 32/32, +38).
- Caveat that carries over from pilot 8: these probes name their subject, so
  keyword recall suffices. With indirect questions the retriever becomes the
  weak point, and a model has to choose what to fetch (pilot 9).
- Together with pilot 14 this is the structural result the study was after:
  every summarizer family tested drops what the current task does not need
  (4 of 6 significantly), no summarizer can anticipate a change of goal, and
  only a design that keeps the originals reachable is immune.

## 2026-09-28 — Pilot 17: rescue with indirect questions

`--scenario task --questions indirect`, 4 conversations, oracle only; gpt-6-sol
and claude-haiku-4-5 summaries (the two that dropped the most off-goal facts
in pilot 14) with keyword, embedding (MiniLM) and guided recall (gpt-6-luna
choosing the terms, now seeing the summary *and* the turns kept verbatim,
which include the change of goal). Estimated $2.23, spent $0.72. The
no-recall baseline is pilot 16's (with no recall the context does not depend
on the question's wording), so those comparisons are across runs.

Off-goal facts still in context (strict oracle):

| | no recall (p16) | keyword | embedding | guided |
|---|---|---|---|---|
| gpt-6-sol, direct questions (p16) | 4/32 | 32/32 | – | 32/32 |
| gpt-6-sol, indirect questions | – | 16/32 | 19/32 | **30/32** |
| claude-haiku-4-5, direct questions (p16) | 5/32 | 32/32 | – | 32/32 |
| claude-haiku-4-5, indirect questions | – | 17/32 | 17/32 | **28/32** |

- Within each summarizer, indirect wording halves what keyword recall
  restores (−50 and −47 points against direct questions) and embedding recall
  does no better; guided recall is barely affected (−6 and −12, no detectable
  difference) and restores 28–30 of 32 against 4–5 without recall.
- The two summarizers are **two replications, not a comparison**: they differ
  in family *and* tier, so nothing here says which family or tier rescues
  better. For rescue the summarizer only sets how much there is to recover.
- **The untested variable is the model that chooses what to fetch** (always
  gpt-6-luna here). With indirect questions it, not the summarizer, decides
  relevance. The next test varies it across families and tiers. Replays are
  not cached today (only calibrations are), so that test currently re-pays
  the summaries; caching replays per scenario and condition would make
  rewriter comparisons cost almost nothing. (Both done: replay cache in ef1cb0c, the test is pilot 18.)

## 2026-09-28 — Pilot 18: does the model that chooses what to fetch matter?

`--scenario task --questions indirect`, 4 conversations, oracles only, one
fixed summarizer (gpt-6-sol, the one that dropped the most off-goal facts in
pilot 14) with keyword recall and guided recall, the guided search terms
chosen by six models: one cheap/strong pair per family (gpt-6-luna /
gpt-6-sol, claude-haiku-4-5 / claude-sonnet-5, gemini-3.5-flash-lite /
gemini-3.8-flash). The 12 summaries were written once and replayed from the
new replay cache for every condition, so the rewriter is the only variable.
Estimated $3.58, spent $1.94.

Off-goal facts in context (oracle; on-goal were 31–32/32 everywhere):

| recall | off-goal | rewriter cost (128 calls) |
|---|---|---|
| keyword | 16/32 | – |
| guided, gpt-6-luna | 30/32 | $0.024 |
| guided, gpt-6-sol | 29/32 | ~$0.17 |
| guided, claude-haiku-4-5 | 28/32 | $0.28 |
| guided, claude-sonnet-5 | 30/32 | $0.49 |
| guided, gemini-3.5-flash-lite | 25/32 | $0.07 |
| guided, gemini-3.8-flash | 31/32 | $0.59 |

- Every rewriter beats keyword recall (paired, all "B better").
- Within families: luna vs sol **equivalent** (effect −0.02, interval
  [−0.09, 0.05] inside ±0.1); haiku vs sonnet no detectable difference
  (2 vs 4 discordant pairs); flash-lite vs 3.8-flash 0 vs 6 discordant
  pairs, interval [0.015, 0.19] — probably a real but small gap, not
  called at the 10-point threshold. Across families the strong models are
  pairwise equivalent to luna.
- Keyword recall matches pilot 17 (16/32), so the replayed summaries
  behave like fresh ones.
- Reading: the relevance decision is easy once the question is known;
  a model an order of magnitude cheaper makes it as well as the strongest.
  That is the durable part (it is about *when* the decision is made, not
  which model makes it). Which cheap model is good enough is the perishable
  part — flash-lite already shows it can fall short.
- Limits: one summarizer, one threshold, 32 off-goal facts per cell,
  synthetic conversations.

**Bug found on the way (fixed in 42e650c).** Guided recall held the real
model factory, so an `--estimate` dry run called the real rewriter models
and priced them at $0. The first estimate for this pilot made ~384 real
calls (about $3, unmetered); pilots 16–17's estimates did the same with
luna (a few cents). Rewriters are now `ModelRewriter` values that know their
model: estimates meter them with a stand-in, and each is calibrated with one
metered call. The estimate was 1.8× the actual here; per rewriter it ranged
from 0.3× (3.8-flash, calibrated on a longer hint than real ones) to 1.5×
(haiku).

## 2026-09-28 — Pilot 19: is off-goal loss about not knowing the future?

Same task scenarios as pilots 14–18 (4 conversations, oracles only,
threshold 8,000), two summarizers that dropped the most (gpt-6-sol,
claude-haiku-4-5), two manipulations crossed:

- `--foreshadow` (19b): every goal reminder adds "Once that is done, the
  next priority will be X", and the switch arrives "as planned". Facts,
  filler and positions are identical to the same seed without it (19a), so
  probes pair across the two runs.
- `--instruction allsubjects`: the brief plus "Priorities may change later
  in this conversation: keep the specific values … for every subject that
  came up, not only the current goal." It knows nothing about what comes
  next.

Predictions written before the run: if only foreshadowing restores the
facts, the loss is about not knowing the future; if the generic hedge is
enough, it is the summarizer's default style, fixable at write time (then
check what it costs in length); if both only partly help, both matter.

Off-goal facts in context (oracle), mean summary length in tokens:

| summarizer, instruction | future unknown (19a) | future announced (19b) |
|---|---|---|
| gpt-6-sol, brief | 4/32 · 604 | **30/32** · 795 |
| gpt-6-sol, all-subjects | 32/32 · 5,499 | 32/32 · 6,020 |
| claude-haiku-4-5, brief | 5/32 · 1,258 | 10/32 · 1,058 |
| claude-haiku-4-5, all-subjects | 10/32 · 2,636 | 20/32 · 1,328 |

On-goal facts: 26–32/32 everywhere except haiku with the future announced
(21/32 brief, 26/32 all-subjects).

- **gpt-6-sol: knowing the future is what matters.** Announcing it moves
  4 → 30 (26 pairs gained, 0 lost) for +30% summary length. The generic
  hedge also reaches 32/32, but by not compressing: 5.5k-token summaries
  against an 8k threshold, up to 4 passes instead of 2. Without knowledge
  of the next goal, keeping off-goal facts at write time costs the
  compression itself.
- **claude-haiku-4-5: a second loss that knowledge does not fix.** Hedge
  5 → 10 (paired, b better), announcement 5 → 10 (6 gained, 1 lost), both
  together 20/32, and with the future announced it drops on-goal facts it
  had kept. Its summaries stay short (1–2.6k) whatever it is told: this
  looks like fidelity/capacity, not selection.
- So the write-time failure has two parts: **selection under an unknown
  future** (sol: fully explained by it) and **fidelity** (haiku: remains
  when the future is known). Read-time recall (pilots 16–18) sidesteps both,
  because the originals are still there.
- **Confound not yet separated:** the announcement names the later subject
  in every reminder (~12 times), so salience alone could explain part of
  19b. A control that names it equally often without making it the next
  goal ("the X is out of scope this quarter") would separate the two.
- Spent $1.31 + $1.57 = $2.88 against estimates of $2.14 + $2.46 (0.63×).

## 2026-09-28 — Pilot 20: salience control for pilot 19

`--foreshadow` is now `--later-subject unknown|announced|mentioned`
("announced" is pilot 19b's scenario, unchanged). "mentioned" names the
later subject in every goal reminder exactly as often as "announced" —
"The X is out of scope this quarter; nobody is picking it up." — and the
switch is a surprise ("Change of plans"). Facts, filler and positions are
identical across the three for a seed, so probes pair across pilots 19–20.
gpt-6-sol with the all-subjects instruction was left out: it kept 32/32
under both earlier conditions, so the control could not move it.

Off-goal facts in context (oracle):

| summarizer, instruction | unknown (19a) | mentioned (20) | announced (19b) |
|---|---|---|---|
| gpt-6-sol, brief | 4/32 | **6/32** | 30/32 |
| claude-haiku-4-5, brief | 5/32 | 4/32 | 10/32 |
| claude-haiku-4-5, all-subjects | 10/32 | 15/32 | 20/32 |

- **gpt-6-sol: salience explains almost none of it.** Mentioned vs unknown:
  2 pairs gained, 0 lost; mentioned vs announced: 24 lost, 0 gained. Of the
  26-fact gain from announcing the next goal, about 2 come from the name
  standing out and 24 from knowing it comes next.
- claude-haiku-4-5, brief: mentioning does nothing (4 vs 5); announcing
  helps a little (10). All-subjects: mentioning sits halfway (15, between
  10 and 20) — with an instruction to keep "every subject that came up", a
  subject named more often is more clearly one that came up.
- Pilot 19's conclusion stands without its caveat: for a summarizer that
  selects by goal, what decides whether off-goal facts survive is whether
  the next goal is knowable when the summary is written.
- Spent $0.33 + $0.21 = $0.53 against estimates of $0.74 + $0.73 (0.36×;
  estimates keep running high on these small runs).

## 2026-09-28 — First scaffold audit (after guided recall became the default)

`crucible scaffold-audit --scaffold compaction --scaffold verbatim-window
--scaffold recall -m gpt-6-luna -m gemini-3.1-flash-lite`, cap $3.10, spent
$1.41 (estimate $1.75). Dense scenario, 2 conversations × 24 facts, direct
questions, threshold 8,000, summarizer gemini-3.8-flash, recall model
gpt-6-luna. Recorded in `experiments/audit/history.jsonl` (run
scaffold-audit-20260928T095722). Only the three mechanisms on the default
path; the candidates (state instruction, keep-user-messages, keyword
recall) and claude-haiku-4-5 as an answerer were left out ($10.84 for all).

| scaffold | model | without → with | verdict |
|---|---|---|---|
| compaction (vs never) | gpt-6-luna | 0.92 → 1.00 | inconclusive |
| | gemini-3.1-flash-lite | 0.96 → 0.81 | **harmful** (−0.15, [−0.28, −0.02]) |
| | oracle-strict | 1.00 → 0.92 | inconclusive |
| verbatim window (vs none) | gpt-6-luna | 0.96 → 1.00 | inconclusive |
| | gemini-3.1-flash-lite | 0.71 → 0.81 | inconclusive |
| | oracle-strict | 0.90 → 0.92 | inconclusive |
| recall (vs no recall) | gpt-6-luna | 0.90 → 1.00 | **keep** (+0.10, [0.01, 0.22]) |
| | gemini-3.1-flash-lite | 0.90 → 0.81 | inconclusive |
| | oracle-strict | 0.90 → 0.92 | inconclusive |

- **Recall helps a capable answerer and can mislead a weak one.** The
  audit did not save per-probe results (fixed now: `experiments/audit/runs/`),
  so answers were rebuilt from the audit threads (45–47 of 48 probes per
  cell found). With recall, flash-lite gave the same value to different
  questions — "Liesel Fairweather" for both the partner-API and the
  image-resizer owner, "41,800" for both the backup-job and fraud-scorer
  caps: the recalled excerpts (up to 4 messages) carry several subjects'
  values, and it takes the wrong subject's. gpt-6-luna answered the same
  excerpts correctly (42 → 47 of 47 rebuilt).
- Flash-lite's "harmful" compaction verdict is mostly this: full history
  46/48, compacted without recall 41/45, with recall 36/45 (rebuilt).
- On this scenario the summary already keeps most facts (oracle 0.90
  without recall), so recall has little to add: its value showed in the
  task scenarios (pilots 16–18), which the audit does not yet run.
- What this suggests testing next: narrower recall (fewer messages, or
  only the sentences that mention the subject) against the flash-lite
  confusion; and an audit option for the task scenario with indirect
  questions, where recall is supposed to earn its place.

## 2026-09-28 — Pilot 22 (planned): which summarizer, now that recall is the default

Written before the run. Candidates: gemini-3.8-flash (the default),
gemini-3.5-flash-lite, gpt-6-luna, claude-haiku-4-5 (optionally gpt-6-sol
and claude-sonnet-5). Each with no recall and with the app's guided recall
(gpt-6-luna choosing), on two scenarios: dense (140 exchanges, half the
facts stated by the assistant, direct questions) and task (goal switch,
indirect questions); 4 conversations each, threshold 8,000, the app's
brief instruction; oracles only.

Decision rule:
1. Primary measure: facts still attached to their subject (strict oracle)
   **with guided recall** — the path the app runs — on each scenario.
2. Eligible: no worse than the best candidate on either scenario (paired,
   outcome "equivalent" or better at ±0.1).
3. Among eligible: the lowest cost per summary at the prices in force on
   2027-01-01 (gemini-3.8-flash's introductory price ends 2026-12-31).
4. Tie: the shorter summary (every later call reads it).
Reported alongside: retention without recall (what is left if recall
fails or finds nothing). Conclusions are conditional on the threshold,
instruction and synthetic conversations.

## 2026-09-28 — Pilot 22 (result): gpt-6-luna summarizes, recall does the rest

Spent $1.43 + $0.65 = $2.08 (estimates $2.26 + $0.98). Strict oracle, 4
conversations per scenario; cost per summary at the prices in force on
2027-01-01, from the replay cache (summary count and usage per replay).

| summarizer | dense, with recall | dense, alone | task, with recall | task, alone | mean summary | $/summary (2027) |
|---|---|---|---|---|---|---|
| gemini-3.8-flash | **96/96** | **90/96** | 56/64 | **56/64** | 5.4k / 2.8k | $0.060 / $0.034 |
| gemini-3.5-flash-lite | 88/96 | 48/96 | 43/64 | 27/64 | 4.1k / 2.0k | $0.012 / $0.006 |
| **gpt-6-luna** | 93/96 | 42/96 | **62/64** | 33/64 | 2.0k / 0.9k | **$0.002 / $0.002** |
| claude-haiku-4-5 | 85/96 | 24/96 | 60/64 | 32/64 | 4.2k / 1.1k | $0.028 / $0.012 |

(Summary length and cost: dense / task.)

Applying the pre-registered rule:
1. Best with recall: gemini-3.8-flash on dense (96), gpt-6-luna on task (62).
2. Within ±0.1 of the best on both: only **gpt-6-luna** (dense vs 3.8-flash:
   equivalent, −0.03 [−0.09, +0.01]; it is the best on task).
   gemini-3.8-flash is not shown equivalent to luna on task (−0.09,
   [−0.01, +0.20] in luna's favour); haiku is worse than 3.8-flash on dense
   (−0.12); flash-lite is worse than luna on task (−0.30).
3. Cheapest among eligible: gpt-6-luna, trivially (the only one).
→ `SUMMARIZER_MODELS = [gpt-6-luna, gemini-3.8-flash, claude-haiku-4-5]`;
  the other two are audit candidates (`summarizer-<model>`, claim
  "improves": each has to beat luna to justify its cost), and the last
  audit is now stale (the summarizer changed).

What else the table says:
- **Without recall the ranking inverts.** 3.8-flash keeps 90/96 alone;
  luna 42/96, haiku 24/96. The choice is only right *because* recall is on:
  if a recall call fails (logged, non-fatal) or finds nothing, a luna
  summary is a much thinner fallback. The first audit also showed recall can
  mislead a weak answering model; with luna summarizing, answers lean on
  recall more. Both are what the audit is for.
- **Recall added nothing to gemini-3.8-flash on the goal-switch scenario**
  (56 → 56; 28/32 on-goal and 28/32 off-goal either way), while it lifted
  every other summarizer by 16–29 facts. Its long summaries already carry
  most facts; why recall does not recover the remaining eight (strict
  oracle: values not attached to their subject) is not yet understood.
  *Explained 2026-10-25:* all eight answers were the value of a fact
  probed earlier on the same branch — a harness artifact, not a miss
  (see "Harness bias"). Rescored, 3.8-flash with recall keeps 56/56 to
  64/64 on this scenario.
- luna's summaries are the shortest (0.9–2k tokens), so every later call
  also reads less.
- Conditional on: synthetic conversations, threshold 8,000, the brief
  instruction, recall chosen by gpt-6-luna.

## 2026-09-28 — Second scaffold audit (gpt-6-luna summarizing)

Same scenario, conversations and answering models as the first audit, now
with the pilot-22 default (gpt-6-luna summarizes, guided recall on) and
the two other summarizers as candidates. Spent $1.28 (estimate $1.90).
Run scaffold-audit-20260928T113602; every probe in `experiments/audit/runs/`.

| scaffold | gpt-6-luna | gemini-3.1-flash-lite | oracle-strict |
|---|---|---|---|
| compaction (vs never) | 0.92 → 0.98, inconclusive | 0.98 → 0.88, inconclusive | 1.00 → 1.00, **keep** |
| verbatim window | 1.00 → 0.98, inconclusive | 0.92 → 0.88, inconclusive | 1.00 → 1.00, retire |
| recall (vs none) | 0.40 → 0.98, **keep** | 0.40 → 0.88, **keep** | 0.46 → 1.00, **keep** |
| summarizer gemini-3.8-flash (vs luna) | 0.98 → 0.98, retire | 0.88 → 0.81, inconclusive | 1.00 → 0.88, harmful |
| summarizer claude-haiku-4-5 (vs luna) | 0.98 → 1.00, inconclusive | 0.88 → 0.81, inconclusive | 1.00 → 0.88, harmful |

- **The pilot-22 default holds for real answering models.** Neither
  alternative summarizer beats luna for either reader; for flash-lite —
  the reader the first audit found misled by recall — both score lower
  (0.81 vs 0.88). The worry that luna's thin summaries would hurt weak
  readers did not show up.
- **Recall is now essential, not a bonus**: without it the app path keeps
  0.40–0.46; with it 0.88–1.00. It no longer hurts flash-lite (the first
  audit, with 3.8-flash summaries: 0.90 → 0.81; now 0.40 → 0.88): with a
  thin summary, the recalled excerpts are the main source, not a
  distraction added on top of a full one.
- **gemini-3.8-flash's path again ends below luna's on the strict oracle**
  (42/48 vs 48/48; misses are mostly updated values and choices, two
  "don't know") — the same unexplained gap as pilot 22's goal-switch
  scenario, now reproduced. A hypothesis to test: a thorough-looking
  summary leads the rewriter to ask for less, while its values are
  detached from their subjects (strict fails).
  *Explained 2026-10-25:* four of the six misses were earlier-probed
  facts' values (harness artifact); rescored 42/44 to 46/48, and both
  "harmful" strict-oracle verdicts in this table (3.8-flash and
  claude-haiku-4-5 summarizing) become no_headroom. Flash-lite's lower
  scores with the alternative summarizers (0.81 vs 0.88) and with recall
  (0.88) are artifacts too: rescored, it reads 0.98 on the app path.
- **Verbatim window: "retire" on the oracle, not acted on.** With recall
  on, the newest messages add nothing to *fact* availability here; for the
  real readers the verdict is inconclusive. The probes only measure
  planted facts, not what the window is for (continuity with the last
  turns: "as you just said"), so its claim is under-measured, not
  disproved. Next audit: a probe about the latest turns, or restate the
  claim.
- Flash-lite's compaction verdict moved from harmful (−0.15) to
  inconclusive (−0.10).

## 2026-10-25 — Third scaffold audit (partial: gpt-6-luna reading) and a rejected request

After catalog-sync added claude-haiku-5-5 (cheapest Anthropic model, $0.10/$0.50
under 100K-token prompts), it joined the summarizer candidates. The full audit
(default readers gpt-6-luna, gemini-3.1-flash-lite, claude-haiku-5-5, strict
oracle) stopped part-way: OpenAI answered one gpt-6-luna probe with
`400 invalid_prompt` ("flagged as potentially violating our usage policy"; the
error links to reasoning-model prompting advice). The request was one of the
synthetic probes ("Quick check on something from earlier in this conversation:
… Answer with just the value."). That run crashed instead of stopping, so its
spend went unreported (capped at $5) and nothing was recorded; the runner now
stops cleanly and saves a rejected request to `experiments/.failures/`.

Re-run with only gpt-6-luna reading (plus the strict oracle): no rejection —
the flag does not reproduce on the same scenarios. Spent $0.76 (estimate $1.09).
Run scaffold-audit-20261025T053017.

| scaffold | gpt-6-luna | oracle-strict |
|---|---|---|
| compaction (vs never) | 0.92 → 0.98, inconclusive | 1.00 → 1.00, **keep** |
| verbatim window | 0.98 → 0.98, retire | 1.00 → 1.00, retire |
| recall (vs none) | 0.35 → 0.98, **keep** | 0.40 → 1.00, **keep** |
| summarizer gemini-3.8-flash (vs luna) | 0.98 → 0.98, retire | 1.00 → 1.00, retire |
| summarizer claude-haiku-4-5 (vs luna) | 0.98 → 0.98, retire | 1.00 → 0.79, **harmful** |
| summarizer claude-haiku-5-5 (vs luna) | 0.98 → 0.98, retire | 1.00 → 0.98, inconclusive |

- **Haiku 5.5 replaces Haiku 4.5 as the Anthropic-only summarizer.** Its
  summaries keep what luna's keep (no detectable loss on the strict oracle),
  4.5's lose a fifth of the strict facts again, and 5.5 costs a tenth. Luna
  stays the default; Haiku 4.5 leaves SUMMARIZER_MODELS.
  **Corrected 2026-10-25:** Haiku 4.5's "harmful" (1.00 → 0.79) is a
  harness artifact. All ten strict misses are in conversation seed 1 and
  each answer is the value of one of the first five facts probed on that
  branch (61,700 / Oyelaran / saffron-2 / kubernetes / 15 june); rescored,
  Haiku 4.5 is 1.00 → 1.00 (no_headroom), like Haiku 5.5 (1.00 → 0.98).
  The decision stands on price alone: Haiku 5.5 costs a tenth of 4.5 and
  is not detectably worse. "Again" referred to the second audit's 0.88,
  also an artifact.
- Recall remains essential (0.35–0.40 without, 0.98–1.00 with); compaction
  and the verbatim window read as before.
- **Not measured**: flash-lite and Haiku 5.5 as readers. Rerunning them does
  not use OpenAI as a reader, only as summarizer and recall rewriter, which
  never drew a rejection.
- Open: what triggered the rejection. The same content passed on the rerun,
  and luna's answers varied in form (`<metadata>` one run,
  `<self-assessed-confidence>` the next). One unverified suspicion is the
  system prompt's request for a self-assessed confidence *with an
  explanation*, which a reasoning model's filter may read as asking for its
  reasoning; the next rejection will be saved and can be read locally.

### The other two readers (gemini-3.1-flash-lite, claude-haiku-5-5)

Same scenarios, with Haiku 5.5 already the Anthropic-only summarizer (so the
candidates are gemini-3.8-flash and Haiku 5.5 against luna). Spent $2.44
(estimate $2.17). Run scaffold-audit-20261025T063311. No request was rejected;
luna still summarized and chose what to recall.

| scaffold | gemini-3.1-flash-lite | claude-haiku-5-5 | oracle-strict |
|---|---|---|---|
| compaction (vs never) | 0.92 → 0.92, inconclusive | 0.94 → 0.75, **harmful** | 1.00 → 1.00, **keep** |
| verbatim window | 0.94 → 0.92, inconclusive | 0.62 → 0.75, **keep** | 1.00 → 1.00, retire |
| recall (vs none) | 0.38 → 0.92, **keep** | 0.31 → 0.75, **keep** | 0.44 → 1.00, **keep** |
| summarizer gemini-3.8-flash (vs luna) | 0.92 → 0.98, inconclusive | 0.75 → 0.85, inconclusive | 1.00 → 1.00, retire |
| summarizer claude-haiku-5-5 (vs luna) | 0.92 → 0.98, inconclusive | 0.75 → 0.90, **keep** | 1.00 → 0.98, inconclusive |

- ~~**Haiku 5.5 is the weak reader of compacted context.**~~ With the full
  history it answers 0.94; on the app path (luna summary + recall) 0.75, a
  harmful verdict for compaction. Recall and the verbatim window both help
  it (0.31 → 0.75, 0.62 → 0.75), so what it misses is in luna's summary.
  At 8K tokens the audit compacts far earlier than the app would for Haiku
  5.5 (soft limit 70K), but long threads will reach it.
- ~~**Luna's summaries are the worst of the three for Haiku 5.5**~~: its own
  summaries lift it to 0.90 (significant), gemini-3.8-flash's to 0.85.
  For flash-lite both alternatives point the same way (0.92 → 0.98) without
  reaching significance; for luna as reader (above) and on the strict
  oracle they are equal. Across readers, Haiku 5.5 summaries are never
  detectably worse than luna's and once better.
- **Corrected 2026-10-25: both claims above are confounded, not measured.**
  Haiku 5.5 writes long answers; on the chained branches of the old harness
  they pushed every Haiku 5.5 branch past the threshold again, so 9–16
  summaries were written *while probing* each of its cells (0–4 for the
  other readers), and recall then brought earlier probes back into the
  request. Most of its misses (7 of 12 on the app path, 13 of 18 without
  the verbatim window) give an earlier-probed fact's value. Within the
  rescored bounds compaction is inconclusive for it (0.94 → 0.88/0.90),
  not harmful; Haiku 5.5's own summaries no longer beat luna's
  (0.88/0.90 → 0.96, inconclusive), and gemini-3.8-flash's now would
  (0.88/0.90 → 1.00, keep) — but only 2–7 of its 48 probes per cell were
  answered before the first summary written while probing, so no Haiku 5.5
  reader verdict, recorded or rescored, describes the app path. The
  decision below still holds, for its other reasons (price above 100K
  tokens, the strong reader and the strict oracle equal).
- **Not acted on yet**: switching the default summarizer to Haiku 5.5. The
  base prices are equal, but Haiku 5.5 bills 5× once a prompt passes 100K
  tokens, and summarizer prompts for models with large soft limits pass it
  (Sonnet 5.5 summarizes at 700K). Pilot 22 chose luna on two scenarios,
  goal-switch included; this audit has one.
- **Decision: luna stays the default, no pilot.** The readers that matter
  are the chat models people pick, mostly strong ones, and for the strong
  reader (luna) and the strict oracle the two summarizers are equal; Haiku
  5.5's edge is for a weak reader (an edge the rescoring removes; see the
  correction above). Where summaries are written — at
  100K–800K-token soft limits — Haiku 5.5 costs 5× luna. The one case where
  it is better at the same price is Haiku 5.5 summarizing for itself (its
  70K soft limit keeps prompts under 100K), but choosing the summarizer by
  chat model is a new mechanism with an audit entry of its own, not worth
  it while Haiku 5.5 is rarely the chat model.
- Keyword recall is not a safe replacement for flash-lite (0.92 → 0.83,
  inconclusive): keep the model rewriter. (Rescored 0.94 → 0.91–0.92,
  still inconclusive: not shown to be a safe replacement, nor an unsafe one.)

## 2026-10-25 — Harness bias: chained probes and the oracle's question matching

A review of the third audit found that the harness itself produced some of
the misses it reported. No model was called for this entry; everything
below is a rescoring of stored probes.

**The bug.** Two parts, which compound:

1. *Chained probes.* `run_condition` asked a branch's 24 probes in order
   on one branch: each probe forked from the previous probe's checkpoint
   (`parent = final...checkpoint_id`). Earlier questions and answers became
   history, and once that history grew past the 8K threshold the summarize
   step ran again *during probing*. A verbose reader (Haiku 5.5) did that
   9–16 times per cell; the oracles' one-word answers rarely did (0–2).
   After such a summary, guided recall searched the hidden originals for
   the new question — and an earlier probe of the same kind ("Which port
   does X listen on?", "…Y listen on?") matches best.
2. *The oracle guessed the fact from the request text.* Recalled excerpts
   are attached to the latest user message (`_with_request_notes`), and
   `AvailabilityOracle` chose its candidates by `f.question in
   messages[-1]`, taking the first match in fact order. Once an earlier
   same-kind probe was recalled into the request, the oracle answered the
   earlier fact's value.

Evidence: in scaffold-audit-20261025T053017 all ten strict-oracle misses
for `summarizer-claude-haiku-4-5` are in conversation seed 1, and every
answer is the value of one of the first five facts (61,700 / Oyelaran /
saffron-2 / kubernetes / 15 june). Real readers are affected through the
same history and the extra summaries, though not through the oracle's
matching.

**The fix** (2026-10-25, `fix(eval): fork every probe from one settled
checkpoint; the oracle reads its fact`):

- Every probe forks from one *settled* checkpoint. Settling runs the
  summarize step once more, as the app would when the first probe arrives
  (a fixed-length placeholder stands in for the probe: only its length
  decides whether a summary is due). In a live replay this happens inside
  the shared replay, so all answering models still read identical
  summaries; a seeded branch gets its single summary here. Probes then run
  under a policy that prunes as the condition says but never summarizes,
  and a probe that writes a summary is an error. Shared replays, spend
  metering and the replay cache work as before.
- `run_condition` names the probed fact (and its scenario, since keys like
  `on-goal-number` repeat across seeds) in the run's metadata; the oracle
  reads it from its run manager. Question matching remains only for calls
  that name no fact.
- `crucible compaction-eval --rescore <file>` and `crucible scaffold-audit
  --rescore <run>` rescore stored probes without a model call; the audit
  history is read, never written.
- Scaffold verdicts report `no_headroom` when both arms are ≥ 0.95, or a
  scaffold that has to improve has a baseline already there; a detectable
  loss stays `harmful`. Most "retire" and several "keep" verdicts below
  were two arms at 1.00: the probes were too easy to say either.
- Replay keys include the summarizer's catalog identity (release date and
  the catalog's sync date). REPLAY_VERSION is 2. Both orphan every cached
  replay: the next real run pays for its summaries again.

**How the rescoring bounds it.** A wrong answer that commits to another
fact's accepted value from the same scenario is flagged; "earlier" when
that fact was probed before it on the branch (the chaining signature),
"later" otherwise (which chaining cannot produce: a real reader confusing
subjects looks the same). Neither can be told apart from the answer alone,
so each run is reported as recorded, with the flagged probes *left out*
(lower; the pair drops from paired tests) and *counted correct* (upper).
"Unaffected" keeps only probes answered before any summary was written
while their branch was being probed. Summaries written during probing also
changed what *non*-flagged probes read, which no bound captures; the
unaffected count shows how much of a cell is clean.

### Pilot 22, strict oracle

| summarizer | dense, recall: recorded → lower / upper | goal switch, recall: recorded → lower / upper |
|---|---|---|
| gemini-3.8-flash | 96/96 → 96/96 / 96/96 | 56/64 → **56/56 / 64/64** (8 earlier-sibling) |
| gemini-3.5-flash-lite | 88/96 → 88/88 / 96/96 (8) | 43/64 → 43/52 / 55/64 (12) |
| gpt-6-luna | 93/96 → 93/96 / 93/96 (0) | **62/64** → 62/64 / 62/64 (0) |
| claude-haiku-4-5 | 85/96 → 85/86 / 95/96 (10) | 60/64 → 60/63 / 61/64 (1) |

Without recall nothing is flagged (the artifact needs recall), but one or
two summaries were written while probing in most non-luna cells (e.g.
gemini-3.8-flash alone on the goal switch: 48/56 unaffected vs 56/64
recorded). luna's summaries are short enough that its branches were never
re-summarized while probing, so luna's numbers are the only clean ones.

The pre-registered rule, applied to either bound:
1. Best with recall: **gemini-3.8-flash on both scenarios** (recorded: luna
   was best on the goal switch).
2. Equivalent to the best at ±0.1: on dense, all three others. On the goal
   switch, luna is 2/64 behind and *not* shown equivalent: 3.8-flash −
   luna = +0.036 [−0.033, +0.121] (lower) / +0.031 [−0.030, +0.107]
   (upper), missing the margin by 0.02 / 0.01. Haiku 4.5 likewise
   (+0.036 [−0.03, +0.12] / +0.047 [−0.02, +0.13]); flash-lite is worse.
3. Eligible: gemini-3.8-flash only.

**So pilot 22's rule no longer picks gpt-6-luna; read literally it picks
gemini-3.8-flash.** It is knife-edge: a 2-fact gap and an interval edge
0.01–0.02 past the margin, with intervals that are too narrow anyway (see
the limits below). luna stays the default on cost, not on the rule: about
$0.002 per summary against $0.034–0.060 for 3.8-flash at 2027 prices
(17–30×), and summaries a third the length that every later call reads.
That trade (≤ 3 facts in 96 or 64 for ~1/25 of the cost) is a judgment
the pre-registered rule did not make, and should be re-tested on the
fixed harness before it is either confirmed or reversed. The default was
not changed. Without recall the ranking stands as recorded (luna 42/96,
3.8-flash 90/96 on dense).

**Decided 2026-11-01: luna stays, without the re-test.** On dense the two
are equal; on the goal switch 3.8-flash leads by 2 facts in 64 and the
interval includes zero, so it does not detectably beat luna. A re-test
could at best show 3.8-flash ahead by a few facts, which would not pay for
17–30× the price per summary. Revisit only if prices change or a reader
shows a real loss with luna's summaries.

### Second audit (scaffold-audit-20260928T113602, luna summarizing)

| scaffold | model | recorded | lower / upper |
|---|---|---|---|
| compaction | gemini-3.1-flash-lite | 0.98 → 0.88 inconclusive | 0.98 → 0.98 no_headroom |
| verbatim window | gemini-3.1-flash-lite | 0.92 → 0.88 inconclusive | 0.98 → 0.98 no_headroom |
| recall | gemini-3.1-flash-lite | 0.40 → 0.88 keep | 0.40 → 0.98 keep |
| summarizer gemini-3.8-flash | gemini-3.1-flash-lite | 0.88 → 0.81 inconclusive | 0.98 → 1.00 no_headroom |
| | oracle-strict | 1.00 → 0.88 **harmful** | 1.00 → 0.95 / 0.96 no_headroom |
| summarizer claude-haiku-4-5 | gemini-3.1-flash-lite | 0.88 → 0.81 inconclusive | 0.98 → 0.89 / 0.90 no_headroom |
| | oracle-strict | 1.00 → 0.88 **harmful** | 1.00 → 1.00 no_headroom |

All other rows keep their numbers; those with both arms at 0.98–1.00
(oracle-strict compaction and verbatim window, luna reading the verbatim
window and both summarizer candidates) become no_headroom under the new
rule. Recall is keep in every view.

### Third audit, part 1 (scaffold-audit-20261025T053017, luna reading)

| scaffold | model | recorded | lower / upper |
|---|---|---|---|
| summarizer claude-haiku-4-5 | oracle-strict | 1.00 → 0.79 **harmful** | 1.00 → 1.00 no_headroom |
| state instruction | oracle-strict | 1.00 → 0.98 inconclusive | 1.00 → 1.00 no_headroom |
| keep-user-messages | gpt-6-luna | 0.98 → 0.96 inconclusive | 0.98 → 0.98 no_headroom |

Every other row keeps its numbers. Recall stays keep (0.35 → 0.98, 0.40 →
1.00); compaction for luna stays inconclusive (0.92 → 0.98); the eleven
"retire"/"keep" rows at 0.98–1.00 on both arms become no_headroom.

### Third audit, part 2 (scaffold-audit-20261025T063311, flash-lite and Haiku 5.5 reading)

| scaffold | model | recorded | lower / upper |
|---|---|---|---|
| compaction | claude-haiku-5-5 | 0.94 → 0.75 **harmful** | 0.94 → 0.88 / 0.90 inconclusive |
| verbatim window | gemini-3.1-flash-lite | 0.94 → 0.92 inconclusive | 1.00 → 0.94 no_headroom |
| | claude-haiku-5-5 | 0.62 → 0.75 **keep** | 0.86 → 0.88 / 0.90 → 0.90 inconclusive |
| recall | claude-haiku-5-5 | 0.31 → 0.75 keep | 0.33 → 0.88 / 0.38 → 0.90 keep |
| summarizer gemini-3.8-flash | claude-haiku-5-5 | 0.75 → 0.85 inconclusive | 0.88 → 1.00 / 0.90 → 1.00 **keep** |
| summarizer claude-haiku-5-5 | claude-haiku-5-5 | 0.75 → 0.90 **keep** | 0.88 → 0.96 / 0.90 → 0.96 inconclusive |

Flash-lite's other rows move by 0.02–0.09 and stay inconclusive (recall:
keep); the oracle rows become no_headroom. **Every Haiku 5.5 row is
confounded**: 9–16 summaries were written while probing each of its
compacted cells, and only 2–7 of 48 probes per cell came before the first
one. Neither the recorded
nor the rescored Haiku 5.5 verdicts describe the app path; the flip
toward gemini-3.8-flash summaries for that reader is as unsupported as the
recorded flip toward Haiku 5.5's own.

### What changes, and what does not

- **Retracted:** Haiku 4.5's summaries are "harmful" (both audits);
  gemini-3.8-flash's path is "below luna's on the strict oracle" and the
  "unexplained gap" behind it (pilot 22, second audit); recall or the
  alternative summarizers lowering flash-lite; Haiku 5.5 "reads compacted
  context poorly" and "luna's summaries are the worst for Haiku 5.5".
- **Stands:** recall is essential (keep in every run and view); compaction
  is never shown harmful outside the confounded reader; Haiku 5.5 as the
  Anthropic-only summarizer, now on price alone (a tenth of Haiku 4.5, not
  detectably worse).
- **Weakened:** luna as the default summarizer (pilot 22 above).
- **Other pilots, same check** (`--rescore` on every results file):
  earlier-sibling answers appear only in pilot 15 (17, gemini-3.8-flash
  with keyword recall), pilot 17 (12, claude-haiku-4-5 summaries with
  recall) and pilot 8a (6, gemini-3.8-flash reading with embedding
  recall); all in recall conditions, so those pilots understated recall,
  and their conclusions only get stronger. The first audit
  (scaffold-audit-20260928T095722) kept no per-probe file and cannot be
  rescored; its observation that flash-lite "gave the same value to
  different questions" with recall fits this artifact as well as the
  explanation given there.
- The verdicts recorded in `experiments/audit/history.jsonl` are left as
  they were run; `--rescore` reproduces the tables above.

### Limits this fix does not address

- **Probes are clustered.** 24 facts share one conversation and one chain
  of summaries, and an audit has two conversations (pilot 22: four). The
  paired interval treats 48 probes as independent, so the intervals are
  too narrow; the effective sample is closer to the number of
  conversations. Pilot 22's knife-edge is inside that error.
- **The same two seeds every audit** (dense seeds 0 and 1). Audits are not
  independent replications: a quirk of one conversation — as seed 1 was
  here — repeats in every audit and reads as a stable result.
- **No multiple-comparison correction.** An audit judges 18–24 scaffold ×
  reader pairs; at a 95% level roughly one verdict per audit is expected
  by chance.
- **An 8K threshold against real soft limits of 70K–800K.** At 8K a
  summary covers a few dozen turns and passes happen every few turns; in
  the app a summary covers hundreds. The regime the audit measures is not
  the one users hit, and the ceiling problem (most arms at 0.98–1.00 on
  the dense scenario) says the probes are too easy for the readers that
  matter.

**Next steps**, before any audit or pilot is acted on again: more
conversations per cell (≥ 8) with seeds rotated between audits and
recorded with the run; cluster-bootstrap intervals over conversations
instead of per-probe Newcombe intervals; Holm correction across the
records of one audit; at least one threshold near a real soft limit and a
harder scenario (the goal switch with indirect questions) so arms leave
the ceiling; then re-run pilot 22's comparison and the audit on the fixed
harness. **No further paid run should be based on the old harness** (any
code without that 2026-10-25 fix; a fixed run's replays are keyed with
REPLAY_VERSION 2): its numbers for recall conditions and for verbose
readers are biased in a direction that depends on the condition.

## 2026-10-25 — Readers no longer get the persona or the confidence instruction

Until this change every answering call carried the app's default system
prompt: "You are an academic research assistant", plus an instruction to
end each reply with a self-assessed confidence and an explanation inside
`<metadata>` tags. The app now sends no system message unless the person
sets one (or Deliberation, RAG or attached documents need one), and
compaction-eval and scaffold-audit answer through the same graph, so their
readers lose it too.

- **Reader results after this change are not directly comparable to
  earlier ones.** Every reply used to spend tokens on the confidence block
  and was shaped by the persona; luna's answers varied in form because of
  it (`<metadata>` one run, `<self-assessed-confidence>` the next). A
  difference across this date can come from the prompt rather than the
  scaffold being measured. Compare arms within one run, or re-run the
  baseline.
- Replays are unaffected: they store the conversation and its summaries,
  which never included the drafting system message, and the summarizer's
  own prompt did not change. REPLAY_VERSION stays 2.
- The third audit's rejected request (above) is the motivating suspicion:
  asking a reasoning model to *explain* its confidence may read as asking
  for its reasoning. A rejection on this code would rule that out; no
  paid run has been made on it yet, so absence of rejections says nothing
  so far.


## 2026-11-03 — What recall brings back, with no model in the loop (tier B; roadmap 19–20)

`crucible recall-eval` (app/compaction/recall_eval.py) runs a recall over a
scenario's hidden history (every turn but the newest 5, what a pruned call
can't see) and scores each probe by fact key, never by text: hit (the
planted turn came back), false positives (other turns), stale (a turn with
a superseded or rejected value came back) and stale without current (it
came back and the current statement did not). Dense scenarios, 3 × 24
facts, 140 exchanges, all variants; no API call (keys unset, Hugging Face
offline; the embedding is the app's local all-MiniLM-L6-v2). Results:
`results/recall-eval-2026-11-03.json`.

These numbers describe mechanisms, not models: no language model reads or
chooses anything, so no better model changes them. They hold for these
synthetic conversations and this embedding model.

| Questions | Recall | Hit | Precision | False pos./probe | Stale without current |
|---|---|---|---|---|---|
| direct (subject named) | keyword | 0.92 | 0.23 | 2.6 | 0.03 |
| direct | embedding | 0.43 | 0.11 | 3.3 | 0.17 |
| indirect (by what it does) | keyword | 0.33 | 0.10 | 2.8 | 0.03 |
| indirect | embedding | 0.33 | 0.08 | 3.5 | 0.11 |
| no shared words | keyword | 0.01 | 0.005 | 2.9 | 0.03 |
| no shared words | embedding | 0.25 | 0.06 | 3.6 | 0.17 |

- **Keyword recall is lexical, by construction:** it never returns a
  message that shares no term with the request (its score is zero;
  `test_keyword_recall_never_returns_a_message_sharing_no_term_with_the_request`).
  Indirect questions split cleanly by overlap with the planted statement:
  0 shared terms → 0.00 (36 probes), 1 → 0.54, 2+ → 1.00. With questions
  that share nothing with anything planted (`no_shared_words`: tested for
  every subject, kind and variant under keyword recall's own tokenizer),
  it finds 1 of 72, and that one through filler words in the same message.
- **The small embedding model is not lexical, but weak everywhere** (0.43
  direct, 0.25 with no shared words), as conclusion 10 found with models in
  the loop. Its strength is exactly where keyword recall is blind.
- **What comes back is mostly noise:** even keyword recall's 0.92 on direct
  questions arrives with 2.6 other messages; 23% of what it returns is the
  fact's own turn. That is the price of a hit, and why guided recall (a
  model choosing the terms) helps most when questions don't name things.
- **Superseded values:** keyword recall brings the old and new statements
  back together (stale 0.92, stale without current 0.03); the embedding
  model more often brings the old one alone (0.22 of updates, direct;
  0.33 with no shared words), the case where a perfect reader answers
  wrong.
- **A superseded note by word matching fails** (`WithLaterMentions`, the
  `+later` conditions): adding the newest later message that shares a
  returned message's rarest terms barely moved stale-without-current
  (embedding direct 0.17 → 0.14; no shared words 0.17 → 0.22) and added
  ~1.8 false positives per probe. The later message it finds is usually
  filler about the same subject, not the update: linking a value to what
  replaced it needs to know what the value *is*, which word overlap
  doesn't. Not adopted; a dated note ("message 34 of 140") is only
  testable with a reader (tier D).

## 2026-11-03 — A relational oracle: the value and its reason (instrument; roadmap 20)

"Remembering a fact is not being able to continue the task" (Compact-Bench)
has a part that needs no model: whether a summary kept a value *with the
reason given for it*. `with_reasons` states every fact with a distinct
reason ("…, because the auditors flagged the previous setup."), changing
nothing else (same values, subjects and positions: tested), and
`probe.reason_attached` passes only when both the value and the reason are
still attached to the fact's subject, by the same rule as `value_attached`.
`crucible compaction-eval --reasons` adds the pseudo-model `oracle-reason`
beside `oracle` and `oracle-strict`.

No result yet, by design: the stand-in summarizers keep or drop the whole
planted sentence, so with them the three oracles agree (checked in a dry
run: 1/8 each at a 3,000-token threshold). The gap between
`oracle-strict` and `oracle-reason` is what a real summarizer drops when it
keeps values and sheds their reasons: a tier C question, to run on cached
summaries where they exist and on the cheapest summarizer of each
generation otherwise.

## 2026-11-03 — Pinned constraints (tier A and B; roadmap 18)

`KeepConstraints` (app/compaction/constraints.py, `--keep constraints`)
keeps the person's messages that state a rule verbatim beside the summary,
newest first within 2,000 tokens, on top of the recent window.

- **Tier A, by construction:** a pinned rule is in the context whatever the
  summary says. `test_a_pinned_rule_survives_pruning_whatever_the_summary_says`:
  a rule 60 messages back survives pruning with `KeepConstraints` and is
  gone with the default `KeepRecent`.
- **Tier B, the detector** (`crucible constraint-eval`): a regex over marker
  phrases. 30 phrasings were written before it, 15 with a marker word and
  15 without, plus 10 ordinary remarks that use a marker word but state no
  rule. It caught **15/15 with markers, 0/15 without** ("Leave the billing
  tables alone", "Prod is off limits", "Customer data stays in the EU"),
  all 9 of the scenarios' planted negations, none of 312 synthetic filler
  messages — and **9 of 10 marker-word remarks** ("Never mind, that was my
  mistake"). It reads wording, not intent: it misses rules said plainly
  and flags remarks that sound like rules. The synthetic filler never uses
  a marker word loosely, so its 0% says nothing about real chat.
- **The harness, stand-in summaries** (`--dry-run`, first-sentence
  summarizer, oracle readers, 3 × 24 facts, 6,000-token threshold;
  `results/constraints-dryrun-2026-11-03.json`): recall 0.01 → 0.22, the
  difference entirely in what the detector flags — negations 0/9 → 9/9,
  identifiers 0/9 → 6/9 (planted as "exports *must* be encrypted with…";
  the 3 left are updates worded "its exports now use…"), every other kind
  unchanged. Each call read ~480 more tokens (6,268 → 6,751).

So the guarantee holds for whatever is detected, and detection by wording
is the weak half. Two ways past it, neither tested here: the person pins a
rule explicitly (model-free and certain), or a model labels rules (tier
C/D: its catch rate on these same 30 phrasings is the first measurement).
Not made the default.

## 2026-11-03 — Recall with a summarizer that isn't a model (tier B; roadmap 21)

What recall alone restores when the summary keeps nothing: the
first-sentence stand-in keeps the first sentence of each line, and facts
are planted mid-message, so its summaries keep ~0 of them. Dry runs
(`--dry-run`: stand-in summarizer, oracle readers, no API call), 6,000-token
threshold, 3 seeds; `results/standin-recall-*-2026-11-03.json`.

| Scenario, questions | Summary alone | + keyword recall | + embedding recall |
|---|---|---|---|
| dense, direct | 1/72 | 66/72 | 33/72 |
| dense, indirect | 1/72 | 25/72 | 25/72 |
| goal switch (task), indirect | 0/48 | 18/48 | 19/48 |

- This is a **lower bound for recall alone**, which no model generation can
  move: nothing in it is a language model. It is *not* evidence for "with
  recall, the summary only has to point to the originals" (conclusion 16):
  a stand-in doesn't point to anything, so the summary's half of that claim
  is untested here. Guided recall is left out on purpose — in a dry run the
  stand-in would answer its rewriter, and the command now refuses that.
- **It agrees with the model-free measurement** (recall-eval, entry above):
  keyword direct 66/72 in both, indirect 25 vs 24, embedding direct 33 vs
  31. The harness and the offline tool check each other.
- With questions that name nothing, recall alone brings back about a third
  of what a summary dropped, whichever of the two mechanisms; the rest is
  what a summary (or a model choosing search terms, pilots 17–18) has to
  provide.

## 2026-11-10 — The headline findings across generations (tier C; roadmap 23)

Pilots 14–16 and 19–20 found three things, each with that day's models:
summaries keep what the current goal needs and drop the rest (finding 12
above); announcing the next goal in advance restores most of the rest
(15); read-time recall brings back what was dropped (12, 14). Here each is
re-run with the cheapest summarizer of two generations per family, to see
whether it is a property of summarizing or of the models measured.

Same task scenarios (`--scenario task`), threshold 8,000, oracle readers,
direct questions. Summarizers: gpt-5-nano → gpt-6-luna,
claude-haiku-4-5 → claude-haiku-5-5, gemini-2.5-flash →
gemini-3.1-flash-lite. Google's pairing is not like for like: the older
generation's cheapest still served (gemini-2.5-flash, Legacy, routed to
gemini-3.5-flash-lite from 2026-12-01) is a Flash, the newer a Flash-Lite;
every reply's usage names the model asked for, so no run was routed.

```
uv run crucible compaction-eval --budget 1.88 --scenario task --later-subject unknown -m oracle -t 8000 \
  --seeds 3 --recall none --recall keyword --db experiments/compaction-generations.sqlite \
  --out experiments/results/pilot23a-generations-unknown-2026-11-10.json -s <each summarizer>
uv run crucible compaction-eval --budget 1.40 --scenario task --later-subject announced -m oracle -t 8000 \
  --seeds 2 --recall none --no-baseline --db experiments/compaction-generations.sqlite \
  --out experiments/results/pilot23b-generations-announced-2026-11-10.json -s <each summarizer>
```

**Finding 1, summaries keep the current goal** (23a, no recall, 3
conversations, 24 facts of each kind per summarizer; oracle):

| summarizer | on-goal kept | off-goal kept | gap |
|---|---|---|---|
| gpt-5-nano | 5/24 | 1/24 | 4 |
| gpt-6-luna | 18/24 | 5/24 | 13 |
| claude-haiku-4-5 | 11/24 | 3/24 | 8 |
| claude-haiku-5-5 | 21/24 | 15/24 | 6 |
| gemini-2.5-flash | 23/24 | 13/24 | 10 |
| gemini-3.1-flash-lite | 7/24 | 5/24 | 2 |

- Off-goal facts are kept less than on-goal ones under all six, so the
  direction holds in every generation of every family. Where the
  summarizer keeps the on-goal facts (luna, haiku-5-5, gemini-2.5-flash,
  partly haiku-4-5), the gap is 6–13 facts: it selects by goal.
- The two that keep little of either (gpt-5-nano, gemini-3.1-flash-lite)
  show the second loss pilot 19 found in claude-haiku-4-5: fidelity, not
  selection. gpt-5-nano drops nearly everything (6/48).
- Newer is better within OpenAI (6 → 23 of 48) and Anthropic (14 → 36);
  within Google the newer model (a lower tier) is far worse (36 → 12).
  Neither the selective loss nor its size trends with generation.
- Pilot 14's "Gemini keeps most" does not carry over: gemini-2.5-flash
  drops 11 of 24 off-goal facts like the others. It looks like a property
  of gemini-3.8-flash, not of the family.

**Finding 3, recall brings back what was dropped** (23a, keyword recall,
direct questions): with recall every summarizer reached 0.94–1.00 (45–48
of 48), against 0.12–0.75 without it. The comparison with never compacting
is equivalent (±0.074) for luna, haiku-5-5, gemini-2.5-flash and
gemini-3.1-flash-lite, and shows no detectable difference for gpt-5-nano
(−0.06) and haiku-4-5 (−0.02). It holds in every generation, as it should:
keyword recall contains no model (tier B, 2026-11-03), and here it rescued
even the summary that kept 6/48. The easy case, direct questions; with
indirect ones keyword recall alone restored about a third (tier B).

**Finding 2, announcing the next goal restores the rest** (23b against the
same two conversations of 23a; facts, filler and positions are identical,
so every probe pairs; 16 facts of each kind per summarizer):

| summarizer | off-goal: unknown → announced | pairs gained / lost | on-goal: unknown → announced | mean summary tokens |
|---|---|---|---|---|
| gpt-5-nano | 0 → 1 | 1 / 0 | 3 → 3 | 1,930 → 2,925 |
| gpt-6-luna | 4 → 11 | 7 / 0 | 12 → 12 | 921 → 992 |
| claude-haiku-4-5 | 1 → 10 | 9 / 0 | 4 → 13 | 2,022 → 1,044 |
| claude-haiku-5-5 | 9 → 13 | 4 / 0 | 14 → 15 | 1,433 → 1,466 |
| gemini-2.5-flash | 9 → **16** | 7 / 0 | 16 → 16 | 3,358 → 5,957 |
| gemini-3.1-flash-lite | 4 → 6 | 2 / 0 | 5 → 4 | 806 → 810 |

- Announcing never lost an off-goal fact: 30 pairs gained, 0 lost across
  the six. Alone, the gains are clear (exact sign test p ≤ 0.016) for luna,
  haiku-4-5 and gemini-2.5-flash, and too few to tell for the rest.
- How far it restores depends on fidelity, as in pilot 19: the summarizers
  that keep the on-goal facts get most of the off-goal ones back (luna
  11/16, haiku-5-5 13/16, gemini-2.5-flash 16/16, as gpt-6-sol's 30/32);
  the two that keep little anyway gain almost nothing (nano 1, flash-lite
  6). Knowing the future fixes selection, not fidelity.
- The older generation gains more than the newer one in Anthropic (9 vs
  4: the newer keeps more to begin with) and Google (7 vs 2); in OpenAI the
  older is at the floor (1 vs 7). No trend toward the effect disappearing. claude-haiku-4-5 this time also kept more on-goal facts when
  told the future (4 → 13), the opposite of pilot 19 (one conversation set,
  2 seeds; its unknown-future seed 2 kept 7/8 on-goal, so it varies a lot).
- What it costs in length varies by model, not generation: gemini-2.5-flash
  +77% and gpt-5-nano +52%, the others about the same (haiku-4-5 halved).

**Verdict.** All three findings hold across two generations in each family,
with no trend toward disappearing; none of them is a property of one
model. Their sizes are not stable: how much a summarizer drops, and how
much announcing restores, depend on its fidelity, which varies by model and
tier, newer not always better. So the findings are durable as directions
and mechanisms (selection under an unknown future; recall sidesteps it),
not as numbers.

- Limits: 2–3 conversations, 16–24 facts per kind and summarizer, one
  threshold, availability oracle only (in context, not used). Tier is
  confounded with generation in Google's pair. Indirect questions and the
  relational oracle (`--reasons`) were not run.
- Spent $0.33 + $0.27 = $0.60 against estimates of $1.22 + $0.81 (0.29×),
  plus $0.09 of calibration. The ×1.54 margin is far too high for runs
  like these; a first submission of 23b was refused for an estimate at
  exactly its budget, and cost nothing.

## 2026-11-10 — Values kept, reasons dropped: the relational oracle on real summaries (tier C; roadmap 20)

The relational oracle (2026-11-03 entry) on the same six summarizers as
roadmap 23: dense scenario with every fact stated with a distinct reason
(`--reasons`), threshold 8,000, 2 conversations × 24 facts, no recall.
`oracle-strict` asks whether the value is still attached to its subject,
`oracle-reason` whether its reason is too.

```
uv run crucible compaction-eval --budget 1.40 --scenario dense --reasons -m oracle -t 8000 --seeds 2 \
  --recall none --no-baseline --db experiments/compaction-reasons.sqlite \
  --out experiments/results/pilot23c-reasons-2026-11-10.json -s <each summarizer>
```

| summarizer | value anywhere | value attached | value and reason | reasons kept, of attached values |
|---|---|---|---|---|
| gpt-5-nano | 4/48 | 4/48 | 3/48 | (3 of 4) |
| gpt-6-luna | 34/48 | 33/48 | 20/48 | 61% |
| claude-haiku-4-5 | 10/48 | 9/48 | 3/48 | 33% |
| claude-haiku-5-5 | 40/48 | 34/48 | 28/48 | 82% |
| gemini-2.5-flash | 46/48 | 45/48 | 35/48 | 78% |
| gemini-3.1-flash-lite | 9/48 | 9/48 | 1/48 | 11% |

- **A kept value often comes without its reason.** Every summarizer with
  enough kept values to tell drops reasons: 18–89% of the values it kept
  arrive without theirs. "In context" overstates what a reader could act
  on (why the port changed, why the date moved) by up to 14 facts in 48.
- **Wording, checked.** The reason check matches a key phrase ("insurer
  requires"), so a summary that rephrases ("required by the insurer")
  counts as a loss. Re-reading the final summaries with one looser word
  per reason ("insurer") moves the share kept from 15/30 to 18/30 for
  luna, 27→30/34 haiku-5-5, 32→39/44 gemini-2.5-flash, 3→4/9 haiku-4-5,
  1→6/9 flash-lite (a reconstruction of each probe's context, the latest
  summary plus the verbatim window, within 1–3 values of the harness's
  counts). Rephrasing explains part of flash-lite's gap and little of the
  others'; most of the loss is real.
- **Across generations:** the reasons are dropped in both generations of
  Anthropic and Google; within OpenAI only the newer keeps enough values
  to tell. The share follows the model, not the generation: newer is
  better in Anthropic (33% → 82%), worse in Google (78% → 11%, a lower
  tier), as with the values themselves (roadmap 23 entry).
- Not tested: whether recall, which shows the originals with their
  reasons, closes this gap (it should: the reason is in the same sentence
  as the value); and whether a real reader that has the value but not the
  reason answers worse (tier D, Compact-Bench).
- Spent $0.65 against an estimate of $0.83 (0.78×). Today's research total:
  $1.34 (calibration $0.09, roadmap 23 $0.60, this $0.65).

## 2026-11-28 — Fourth audit (scaffold-audit-20261128T045513)

Re-run after the model lists were synced (catalog 2026-11-28), on the
readers of the third audit (gpt-6-luna, gemini-3.1-flash-lite,
claude-haiku-5-5, oracle-strict), threshold 8,000, two seeds, direct probes,
luna summarizing and recalling. grok-4.3, now the cheapest xAI model and in
the default reader set, was left out: it was $6.26 of a $9.28 estimate (its
input costs 12× luna's) and xAI offers nothing cheaper. Every reader now
probes the same settled summaries (2/14/16/16 probes after 0/1/2/3
summaries in each compacted cell), so the third audit's Haiku confound
(9–16 summaries written while probing) is gone.

| scaffold | model | without → with | verdict |
|---|---|---|---|
| compaction | gpt-6-luna | 1.00 → 0.96 | no_headroom |
| | gemini-3.1-flash-lite | 0.92 → 1.00 | inconclusive |
| | claude-haiku-5-5 | 0.94 → 0.90 | inconclusive |
| verbatim window | claude-haiku-5-5 | 0.88 → 0.90 | inconclusive (others no_headroom) |
| recall | gpt-6-luna | 0.50 → 0.96 | **keep** |
| | gemini-3.1-flash-lite | 0.50 → 1.00 | **keep** |
| | claude-haiku-5-5 | 0.42 → 0.90 | **keep** |
| | oracle-strict | 0.52 → 1.00 | **keep** |
| state instruction | claude-haiku-5-5 | 0.90 → 0.98 | inconclusive (others no_headroom) |
| keep user messages | claude-haiku-5-5 | 0.90 → 0.85 | inconclusive (others no_headroom) |
| keyword recall | claude-haiku-5-5 | 0.90 → 0.92 | inconclusive (others no_headroom) |
| summarizer gemini-3.8-flash | claude-haiku-5-5 | 0.90 → 0.98 | inconclusive (others no_headroom) |
| summarizer claude-haiku-5-5 | claude-haiku-5-5 | 0.90 → 0.92 | inconclusive (others no_headroom) |

- **Recall stays essential**: without it every reader, the oracle included,
  answers about half; the summaries alone keep about half the facts.
- **Compaction is not harmful for Haiku 5.5**: the third audit's 0.94 →
  0.75 does not reproduce once the summaries are settled (0.94 → 0.90, the
  interval spans zero). Nothing is shown harmful anywhere.
- **The candidates are still unproven**, and on luna and flash-lite the
  probes are too easy to tell (no_headroom). Haiku 5.5 is the only reader
  with room, and none of its differences clears the 0.1 minimum effect.
  The default path stays as it is.
- The command always adds the strict oracle; naming it with `-m` audited it
  twice and appended its verdicts twice. The duplicates were removed from
  the history and the run file, and the model list is now deduplicated.
- Spent $1.57 against an estimate of $3.02 (0.52×).

### Fourth audit, Grok (scaffold-audit-20261128T053841)

grok-4.3 reading, compaction and recall only (`--scaffold`), same setup.

| scaffold | model | without → with | verdict |
|---|---|---|---|
| compaction | grok-4.3 | 0.83 → 0.90 | inconclusive |
| recall | grok-4.3 | 0.42 → 0.90 | **keep** |
| | oracle-strict | 0.48 → 1.00 | **keep** |

- Recall is as essential for Grok as for the other readers.
- Grok misses 8 of 48 with the whole history in context, every value
  there (the oracle has 48/48), e.g. "None mentioned." for a choice stated
  in the conversation; the compacted path is not worse (+0.06, interval
  spans zero).
- Spent $0.64 against an estimate of $2.36 (0.27×): 75–91% of Grok's input
  was read from xAI's cache (the probes of a cell share their history),
  which the estimate does not count. Reasoning tokens were most of its
  output (337 of 343 in a typical probe).

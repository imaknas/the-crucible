// ─── Shared Types ───────────────────────────────────────────────────────────
// Single source of truth for all shared data types across the frontend.

import type { ReplyMetrics, TurnMetrics, UsageSummary } from "@/lib/metrics";
import type { ReplyContext } from "@/lib/context";

/** A row of the session list (GET /threads). */
export interface Thread {
  id: string;
  /** Never the raw id: the backend names an untitled thread. */
  title: string;
  /**
   * Nobody titled the thread: `title` is its first message (or its debate's
   * question), or "Untitled conversation". Shown as provisional; Rename sets a real one.
   */
  title_derived?: boolean;
  updated_at?: string | null;
}

/** A person's vote on one turn's answers (services/votes.py). */
export interface AnswerVote {
  thread_id: string;
  turn_id: string;
  outcome: "best" | "tie" | "all_bad";
  winner_checkpoint_id: string | null;
  answers: { checkpoint_id: string; model: string; model_name: string; letter: string }[];
  reason: string | null;
  task_type: string;
  blind: boolean;
  created_at: string;
}

/** Win rates from the person's votes (GET /votes/stats). */
export interface VoteStats {
  task_type: string | null;
  task_types: Record<string, number>;
  votes: number;
  models: {
    model: string;
    model_name: string;
    wins: number;
    losses: number;
    ties: number;
    all_bad: number;
    votes: number;
    win_rate: number | null;
  }[];
}

/** A node's subtree, summarized by the summarizer model (services/subtree.py). */
export interface SubtreeSummary {
  text: string;
  model: string | null;
  /** How many messages it covers. */
  nodes: number | null;
}

/**
 * What a finished reply left out (the backend's message_format.reply_incomplete):
 * "cut_off" ends mid-text, "no_answer" has none. The message names no model.
 */
export interface ReplyIncomplete {
  kind: "cut_off" | "no_answer";
  message: string;
}

export interface Message {
  /** Stable client-side key: the tree node id once the server has one, so a refresh doesn't remount it. */
  id: string;
  role: string;
  content: string;
  type?: string;
  model?: string;
  /** Display name for `model`, from the backend; the raw ID stays in `model`. */
  model_name?: string;
  /** "synthesis" for a reply that merged sibling answers (set by the backend). */
  kind?: string | null;
  streaming?: boolean;
  /** Cut off before it finished (Stop, or the connection dropped): what is shown is partial. */
  stopped?: boolean;
  sources?: { text: string; filename: string }[];
  /** The tree node this message is (path messages and stream_end carry it). */
  checkpoint_id?: string | null;
  /** The person's message and every reply sent with it share one. */
  turn_id?: string | null;
  /** The model family's colour, from the backend. */
  model_color?: string | null;
  /** Synthesis replies: how it was asked for (lib/synthesis), and the question for "ask". */
  synthesis_mode?: string | null;
  synthesis_question?: string | null;
  /** Synthesis replies: the tree nodes of the answers it was written from (empty for older ones). */
  synthesis_answers?: string[];
  /** Synthesis replies: who each lettered answer it read is; null when it read them by name. */
  synthesis_legend?: SynthesisLegendEntry[] | null;
  /** Debate transcripts: the round this reply answered (0-based). */
  round?: number;
  /** A reply's time, tokens and cost (stream_end and path messages); null if it recorded none. */
  metrics?: ReplyMetrics | null;
  /** What a reply was written from: the summary, what recall brought back (lib/context). */
  context?: ReplyContext | null;
  /** The angle the person asked this model to answer from (lib/angles); null for none. */
  angle?: string | null;
  /** The reasoning effort it answered at (lib/effort); null at the model's default. */
  effort?: ReplyEffort | null;
  /** Set when the reply lacks its end, or any text; null for a whole one. */
  incomplete?: ReplyIncomplete | null;
}

/** One model's failed turn, shown inline with a Retry instead of a modal. */
export interface ModelError {
  id: string;
  model: string;
  message: string;
  /** The exact frame that failed, its parent pinned, so Retry asks again from the same point. */
  frame: Record<string, unknown>;
}

export interface Toggles {
  use_rag: boolean;
  use_web_search: boolean;
}

/**
 * A synthesizer reads answers as "Answer A", "Answer B", … , never by model
 * (backend arena.blind_labels), and writes about them so: this says who each is.
 */
export interface SynthesisLegendEntry {
  label: string;
  model: string;
  model_name: string;
  checkpoint_id: string | null;
}

export interface TreeNode {
  id: string;
  data: {
    label: string;
  };
  position: { x: number; y: number };
  metadata?: {
    role?: string;
    active_peer?: string;
    /** Human-facing model label, e.g. "Claude Haiku 4.5". Prefer this over active_peer. */
    model_name?: string;
    has_thoughts?: boolean;
    /** Longer excerpt, revealed when the node is selected. */
    preview?: string;
    /** Debate mode: lane column, debate round, and the family colour. */
    lane_index?: number;
    round_num?: number;
    model_color?: string;
    pending?: boolean;
    /** "synthesis" for a chat synthesis reply. */
    kind?: string;
    /** The person's message and every reply sent with it share one; absent on older threads. */
    turn_id?: string;
    /** Synthesis nodes: how it was asked for (lib/synthesis), and the question for "ask". */
    synthesis_mode?: string | null;
    synthesis_question?: string | null;
    /** Synthesis nodes: the answers it was written from (empty for older ones). */
    synthesis_answers?: string[];
    /** Synthesis nodes: who each lettered answer it read is; null when read by name. */
    synthesis_legend?: SynthesisLegendEntry[] | null;
    /** A reply's time, tokens and cost; null if it recorded none. */
    metrics?: ReplyMetrics | null;
    /** What a reply was written from (lib/context); null for older replies. */
    context?: ReplyContext | null;
    /** The angle the person asked this model to answer from (lib/angles); null for none. */
    angle?: string | null;
    /** The reasoning effort it answered at (lib/effort); null at the model's default. */
    effort?: ReplyEffort | null;
    /** Set when the reply lacks its end, or any text; null for a whole one. */
    incomplete?: ReplyIncomplete | null;
    /** The person's notes on the node (PATCH /history/{thread}/nodes/{node}). */
    name?: string | null;
    bookmarked?: boolean;
    /** A summary of the node and everything below it, shown when it is collapsed. */
    subtree_summary?: SubtreeSummary | null;
    [key: string]: unknown;
  };
  /** "synthesis" renders the node as a SynthesisTreeNode. */
  type?: string;
  [key: string]: unknown;
}

export interface TreeEdge {
  id: string;
  source: string;
  target: string;
  [key: string]: unknown;
}

export interface TerminationPolicy {
  max_rounds: number;
  convergence_threshold: number | null;
  llm_judge: string | null;
  mode: "any" | "all";
}

/**
 * How debaters see each other: "anonymous" as Participant A/B…, "named" by
 * model id. Anonymous is the default: seeing a peer's model name invites
 * deference to the stronger-sounding brand.
 */
export type PeerLabels = "anonymous" | "named";

export interface DebateDefaults extends TerminationPolicy {
  auto_synthesize: boolean;
  synthesizer_model: string | null;
  peer_labels: PeerLabels;
}

export interface DebateSession {
  session_id: string;
  parent_thread_id: string;
  participants: string[];
  thread_ids: Record<string, string>;
  current_round: number;
  // "pending": created, not started yet. "interrupted": the process running it
  // stopped mid-debate (a server restart, a cancelled command); nothing is
  // running. A closed tab doesn't interrupt a debate: the server runs it.
  status: "pending" | "running" | "paused" | "completed" | "interrupted";
  /** The question being debated now (a redirect replaces it). */
  question?: string | null;
  /** Every question asked, with the round it started at. */
  questions?: { round: number; prompt: string }[];
  /** When the session was created (SQLite UTC timestamp). */
  created_at?: string | null;
  termination_policy: TerminationPolicy;
  auto_synthesize: boolean;
  synthesizer_model: string | null;
  /** How participants saw each other; null for sessions stored before the choice existed (named). */
  peer_labels?: PeerLabels | null;
  /** The judge or synthesizer is also debating (it may favour its own arguments). */
  warnings?: string[];
  /** How the participants were told to argue (backend services/stances.py). */
  stance?: DebateStance;
  /** Model id → what it was told to argue; empty in an open debate. */
  stance_notes?: Record<string, string>;
}

/**
 * How a debate's participants are told to argue: "open" (each says what it
 * thinks), "sides" (each argues the side it was given, whatever it thinks),
 * "advocate" (one argues against the others' common ground from round 2).
 */
export type StanceMode = "open" | "sides" | "advocate";

export interface DebateStance {
  mode: StanceMode;
  /** "sides": model id → the side it argues. */
  sides?: Record<string, string> | null;
  /** "advocate": the participant that argues against the others. */
  advocate?: string | null;
}

/** What starts a debate: the dialog's settings, and this debate's stance. */
export interface DebateStartConfig extends DebateDefaults {
  stance?: DebateStance | null;
}

/**
 * Debate status as the UI tracks it. "pausing" = pause requested, current round
 * finishing. A debate that stopped early is "converged" when a judge found the
 * models agree, "stable" when their answers only stopped changing.
 */
export type DebateUiStatus =
  | "running"
  | "pausing"
  | "paused"
  | "converged"
  | "stable"
  | "completed"
  | "interrupted";

/** GET /debate/sessions/{id}/transcript: the whole debate, rounds aligned by number. */
export interface DebateTranscript {
  question: string;
  session?: Pick<DebateSession, "stance" | "stance_notes">;
  /** Model id → "Participant A" when peers were anonymous. */
  labels?: Record<string, string>;
  rounds: {
    round: number;
    /** The question this round answered (it changes at a redirect). */
    question: string;
    responses: Record<string, string>;
    /** A model that failed this round: its slot holds the reason, later rounds don't shift. */
    errors?: Record<string, string>;
    score?: number | null;
    /** Each reply's time, tokens and cost (with the calls made for it). */
    metrics?: Record<string, ReplyMetrics | null>;
    /** The agreement judge's calls that round. */
    judge_usage?: UsageSummary | null;
  }[];
  synthesis: {
    model: string;
    model_name?: string | null;
    content: string;
    metrics?: ReplyMetrics | null;
  } | null;
  injected?: { round: number; message: string }[];
  /** Every completed call of the debate together (services/debate.rounds_total). */
  total?: TurnMetrics | null;
}

export interface DebateRoundState {
  round: number;
  responses: Record<string, string>;
  checkpoint_ids: Record<string, string>;
  convergence_score?: number;
}

export interface DebateLane {
  model_id: string;
  /** Human-facing label; falls back to model_id for older payloads. */
  label?: string;
  /**
   * What the other models called this participant ("Participant A") when
   * peers were anonymous; null when they saw model ids. Replies and the
   * argument map refer to participants by it.
   */
  peer_label?: string | null;
  /** What it was told to argue ("assigned to argue: Yes", "devil's advocate from round 2"); null in an open debate. */
  stance_note?: string | null;
  lane_index: number;
  color: string;
}

export interface DebateTreeResponse {
  nodes: TreeNode[];
  edges: TreeEdge[];
  lanes: DebateLane[];
  session_metadata: {
    session_id: string;
    status: string;
    current_round: number;
    /** Stability per round (each model vs its own previous answer), keyed by round number as a string. */
    round_scores?: Record<string, number>;
    max_round?: number;
    /** How the participants were told to argue. */
    stance?: StanceMode;
  };
}

/** An anonymous peer review of a set of answers (backend services/review.py). */
/** What a run asked for (`choice`) and the provider level sent (`level`). */
export interface ReplyEffort {
  choice: string;
  level: string;
}

/** A problem-by-problem check of an issue list (POST /synthesis/checks). */
export type IssueVerdict = "holds" | "does_not_hold" | "cant_tell";

export interface IssueCheck {
  thread_id: string;
  /** The issue list's tree node. */
  checkpoint_id: string;
  question: string;
  documents: string[];
  source_truncated: boolean;
  checkers: { model: string; model_name: string }[];
  issues: {
    number: number;
    problem: string;
    raised_by: string;
    why: string;
    verdicts: { checker: string; checker_name: string; verdict: IssueVerdict; reason: string; own: boolean }[];
    disagree: boolean;
  }[];
  errors: Record<string, string>;
  /** What the checkers' calls cost; null on a check stored before it was kept. */
  usage?: UsageSummary | null;
}

export interface AnswerReview {
  review_key: string;
  thread_id: string;
  checkpoint_ids: string[];
  question: string;
  answers: {
    label: string;
    checkpoint_id: string;
    model: string;
    model_name: string;
    average: number | null;
    scores: { reviewer: string; reviewer_name: string; score: number; reason: string }[];
  }[];
  errors: Record<string, string>;
  /** What the reviewers' calls cost; null on a review stored before it was kept. */
  usage?: UsageSummary | null;
}

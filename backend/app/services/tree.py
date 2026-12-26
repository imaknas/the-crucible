import asyncio
from collections import deque
from typing import List, Dict, Optional, Any, Set, Tuple
from app.core import database as db
from app.core.database import load_node_positions
from app.core.schema import SUMMARY_MARKER, is_summary_message
from app.registry import SYNTHESIS_COLOR, display_name, model_color
from app.services.message_format import message_model, message_sources, reply_angle, reply_context, reply_effort, reply_incomplete
from app.services.metrics import message_metrics, snapshot_day
from app.services.runs import (
    DEBATE_RECORD_KEY,
    SYNTHESIS_ANSWERS_KEY,
    SYNTHESIS_LABELS_KEY,
    SYNTHESIS_MODE_KEY,
    SYNTHESIS_QUESTION_KEY,
    SYNTHESIS_TURN,
    TURN_ID_KEY,
    TURN_KIND_KEY,
    is_seed,
)
from app.utils.helpers import extract_text, get_preview_text

# Chat synthesis prompts written before they were flagged (by the frontend)
# contain this sentence.
SYNTHESIS_PROMPT_MARKER = "Please act as the Crucible Lead. Synthesize these viewpoints"


def get_checkpoint_role(state_obj) -> str:
    m_list = state_obj.values.get("messages", [])
    if not m_list:
        return "system"
    last = m_list[-1]
    if hasattr(last, "type"):
        return "user" if last.type == "human" else "assistant"
    elif isinstance(last, dict):
        return (
            "user"
            if last.get("role") == "user" or last.get("type") == "human"
            else "assistant"
        )
    return "assistant"


def _content_of(msg) -> str:
    if hasattr(msg, "content"):
        content = msg.content
    elif isinstance(msg, dict):
        content = msg.get("content", "")
    else:
        content = msg
    return content if isinstance(content, str) else str(content)


DEBATE_RECORD_NAME = "Debate"


def is_debate_record(state_obj) -> bool:
    """Whether this checkpoint's last message is the record of a debate,
    written onto the parent thread when a chat turn continued it.

    The message carries the flag, not only the checkpoint: the next turn's
    run-input checkpoint also ends on the record and has no such metadata."""
    m_list = state_obj.values.get("messages", [])
    if not m_list or get_checkpoint_role(state_obj) != "assistant":
        return False
    return bool(_extra_of(m_list[-1]).get(DEBATE_RECORD_KEY))


def _extra_of(msg) -> dict:
    extra = getattr(msg, "additional_kwargs", None)
    if extra is None and isinstance(msg, dict):
        extra = msg.get("additional_kwargs")
    return extra if isinstance(extra, dict) else {}


def is_synthesis_prompt(msg) -> bool:
    """Whether a message is a synthesis turn's prompt, which readers hide.

    chat.build_turn_input flags it; older threads are recognised by the
    sentence the frontend's prompt contained."""
    if _extra_of(msg).get(TURN_KIND_KEY) == SYNTHESIS_TURN:
        return True
    return getattr(msg, "type", None) != "ai" and SYNTHESIS_PROMPT_MARKER in _content_of(msg)


def is_synthesis_reply(state_obj) -> bool:
    """Whether this checkpoint's last message is a chat synthesis reply.

    Synthesis turns are tagged in checkpoint metadata. Threads from before the
    tag are recognised by the prompt the reply answers.
    """
    if get_checkpoint_role(state_obj) != "assistant":
        return False
    meta = getattr(state_obj, "metadata", None)
    if isinstance(meta, dict) and meta.get(TURN_KIND_KEY) == SYNTHESIS_TURN:
        return True
    m_list = state_obj.values.get("messages", [])
    return len(m_list) >= 2 and is_synthesis_prompt(m_list[-2])


def synthesis_details(state_obj) -> dict:
    """How a synthesis reply was asked for: its mode ("merge" for replies
    written before modes existed) and, for "ask", the reader's question.
    From the checkpoint metadata, else the prompt message it answers."""
    meta = getattr(state_obj, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    m_list = state_obj.values.get("messages", [])
    prompt = _extra_of(m_list[-2]) if len(m_list) >= 2 else {}
    mode = meta.get(SYNTHESIS_MODE_KEY) or prompt.get(SYNTHESIS_MODE_KEY) or "merge"
    question = meta.get(SYNTHESIS_QUESTION_KEY) or prompt.get(SYNTHESIS_QUESTION_KEY)
    answers = [a for a in (meta.get(SYNTHESIS_ANSWERS_KEY) or prompt.get(SYNTHESIS_ANSWERS_KEY) or "").split(",") if a]
    labels = meta.get(SYNTHESIS_LABELS_KEY) or prompt.get(SYNTHESIS_LABELS_KEY) or ""
    return {"synthesis_mode": mode, "synthesis_question": question, "synthesis_answers": answers,
            "synthesis_legend": synthesis_legend(labels, answers)}


def synthesis_legend(labels: str, answers: list) -> Optional[list]:
    """Who wrote each lettered answer a synthesis read ("A=model,B=model",
    parallel to its answers): [{label, model, model_name, checkpoint_id}],
    or None for one that read them by name (every synthesis before letters,
    and a reader's own question)."""
    pairs = [p.split("=", 1) for p in labels.split(",") if "=" in p]
    if not pairs:
        return None
    return [
        {"label": f"Answer {letter}", "model": model, "model_name": display_name(model),
         "checkpoint_id": answers[i] if i < len(answers) else None}
        for i, (letter, model) in enumerate(pairs)
    ]


def get_content_key(state_obj) -> str:
    m_list = state_obj.values.get("messages", [])
    if not m_list:
        return "EMPTY"
    last = m_list[-1]
    if hasattr(last, "content"):
        content = last.content
    elif isinstance(last, dict):
        content = last.get("content", "")
    else:
        content = str(last)

    extracted = extract_text(content)
    role = get_checkpoint_role(state_obj)
    # A reply is its message, not its text: models in one turn often answer
    # alike ("Red"), and merging siblings by text dropped all but one of them
    # from the tree. The checkpoints of the run that wrote a reply all carry
    # the same message id. The person's question is written once per model's
    # run, each copy with its own id, so it still merges by text.
    reply_id = getattr(last, "id", None) if getattr(last, "type", None) == "ai" else None
    if isinstance(reply_id, str) and reply_id:
        return f"{len(m_list)}|{role}|id:{reply_id}"
    return f"{len(m_list)}|{role}|{extracted}"


# ─── Step 0: Load Checkpoint States ──────────────────────────────


async def load_thread_states(graph_app, thread_id: str) -> List[Any]:
    """
    Load every checkpoint state for a thread.

    ``aget_state_history`` walks the whole thread in a single saver pass. The
    previous approach issued one ``aget_state`` per checkpoint, and LangGraph
    writes 4-6 checkpoints per turn — so a long thread meant hundreds of round
    trips, repeated on every node click and on every debate-tree poll.

    Anything the history walk does not surface (parallel branches outside the
    main lineage) is still fetched individually, so coverage is unchanged.
    """
    known_ids = {row[0] for row in db.get_thread_checkpoint_graph(thread_id)}
    states: List[Any] = []
    seen: Set[str] = set()

    cfg = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    try:
        async for snapshot in graph_app.aget_state_history(cfg):
            if not snapshot or not snapshot.values:
                continue
            cid = snapshot.config.get("configurable", {}).get("checkpoint_id")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            states.append(snapshot)
    except Exception:
        states, seen = [], set()

    missing = [cid for cid in known_ids if cid not in seen]
    if missing:

        async def _one(cid: str):
            try:
                return await graph_app.aget_state(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_id": cid,
                            "checkpoint_ns": "",
                        }
                    }
                )
            except Exception:
                return None

        for extra in await asyncio.gather(*[_one(cid) for cid in missing]):
            if extra and extra.values:
                states.append(extra)

    return states


# ─── Step 1: Build Parent-Child Graph ─────────────────────────────


def build_graph_structure(all_states: List[Any]) -> Tuple[Dict, Dict, List[str]]:
    """Returns (child_map, state_map, roots)."""
    child_map: Dict[str, List[str]] = {}
    state_map: Dict[str, Any] = {}
    roots = []

    for state in all_states:
        cp_id = state.config["configurable"]["checkpoint_id"]
        state_map[cp_id] = state
        parent_id = (
            state.parent_config["configurable"]["checkpoint_id"]
            if state.parent_config
            else None
        )
        if parent_id:
            child_map.setdefault(parent_id, []).append(cp_id)
        else:
            roots.append(cp_id)

    return child_map, state_map, roots


# ─── Step 2: Deduplicate Checkpoints ─────────────────────────────


def deduplicate_checkpoints(
    roots: List[str], child_map: Dict, state_map: Dict
) -> Tuple[Dict[str, str], Set[str]]:
    """Returns (id_to_vis mapping, significant_ids set)."""
    id_to_vis: Dict[str, str] = {}
    # Track (parent_vis_id, content_key) -> first_vis_id to merge siblings
    merged_siblings: Dict[Tuple[Optional[str], str], str] = {}

    # Process nodes in topological order using BFS to avoid KeyError
    queue = deque(roots)
    processed = set()

    while queue:
        cp_id = queue.popleft()
        if cp_id in processed:
            continue
        processed.add(cp_id)

        state = state_map[cp_id]
        parent_id = (
            state.parent_config["configurable"]["checkpoint_id"]
            if state.parent_config
            else None
        )
        p_vis = id_to_vis.get(parent_id) if parent_id else None

        content_key = get_content_key(state)
        merge_key = (p_vis, content_key)

        if merge_key in merged_siblings:
            # COLLAPSE SIBLINGS: If a sibling with same content and parent already exists
            id_to_vis[cp_id] = merged_siblings[merge_key]
        elif (
            p_vis
            and p_vis in state_map
            and content_key == get_content_key(state_map[p_vis])
        ):
            # COLLAPSE INTO PARENT: Standard LangGraph redundancy
            id_to_vis[cp_id] = p_vis
        else:
            # Distinct node
            id_to_vis[cp_id] = cp_id
            merged_siblings[merge_key] = cp_id

        for child in child_map.get(cp_id, []):
            queue.append(child)

    significant_ids = set(id_to_vis.values())

    # Handle branch points: a node is significant if it has >1 distinct VISUAL child
    # We must collect children from ALL raw nodes that were merged into the vis_id
    vis_child_map: Dict[str, Set[str]] = {}
    for cp_id, vis_id in id_to_vis.items():
        for raw_child in child_map.get(cp_id, []):
            child_vis = id_to_vis.get(raw_child)
            if child_vis and child_vis != vis_id:
                vis_child_map.setdefault(vis_id, set()).add(child_vis)

    # FINAL PASS: Filter out technical synthesis prompts from significant_ids
    # We want them to be "pass-through" nodes so the AI result attaches to the parent
    synthesis_ids = set()
    for vis_id in significant_ids:
        state = state_map[vis_id]
        m_list = state.values.get("messages", [])
        if m_list and is_synthesis_prompt(m_list[-1]):
            synthesis_ids.add(vis_id)

    significant_ids = significant_ids - synthesis_ids

    # 3. Filter out technical Summarization nodes
    # These are usually created by the system to compress memory and don't represent a user/AI turn
    summary_ids = set()
    for vis_id in significant_ids:
        state = state_map[vis_id]
        m_list = state.values.get("messages", [])
        if m_list:
            last = m_list[-1]
            content = ""
            if hasattr(last, "content"):
                content = last.content
            elif isinstance(last, dict):
                content = last.get("content", "")

            if content and is_summary_message(last):
                summary_ids.add(vis_id)

    significant_ids = significant_ids - summary_ids

    return id_to_vis, significant_ids


# ─── Step 3: Layout Nodes & Edges ────────────────────────────────

# Layout constants. NODE_SPACING_X must stay wider than the frontend's rendered
# node width (220px) so neighbouring columns never touch.
NODE_SPACING_X = 260
LEVEL_HEIGHT_Y = 150
ROOT_GAP_X = 120


def build_significant_forest(
    id_to_vis: Dict[str, str],
    state_map: Dict,
    significant_ids: Set[str],
) -> Tuple[Dict[str, List[str]], Dict[str, Optional[str]], List[str]]:
    """
    Collapse the raw visual graph down to significant nodes only.

    Non-significant nodes (synthesis prompts, summarisation checkpoints) become
    pass-throughs: their children are re-parented onto the nearest significant
    ancestor. Child lists are sorted — checkpoint IDs are monotonic, so this
    yields chronological order and a layout that is stable across refetches.

    Returns (children, parents, roots) over significant IDs only.
    """
    raw_children: Dict[str, Set[str]] = {}
    raw_parent: Dict[str, Optional[str]] = {}

    for cp_id, vis_id in id_to_vis.items():
        state = state_map[cp_id]
        parent_id = (
            state.parent_config["configurable"]["checkpoint_id"]
            if state.parent_config
            else None
        )
        p_vis = id_to_vis.get(parent_id) if parent_id else None
        if p_vis and p_vis != vis_id:
            raw_children.setdefault(p_vis, set()).add(vis_id)
            raw_parent.setdefault(vis_id, p_vis)

    def nearest_significant_ancestor(v_id: str) -> Optional[str]:
        seen = {v_id}
        curr = raw_parent.get(v_id)
        while curr is not None and curr not in significant_ids:
            if curr in seen:  # defensive: never loop on malformed parent links
                return None
            seen.add(curr)
            curr = raw_parent.get(curr)
        return curr

    children: Dict[str, List[str]] = {}
    parents: Dict[str, Optional[str]] = {}
    roots: List[str] = []

    for v_id in sorted(significant_ids):
        ancestor = nearest_significant_ancestor(v_id)
        parents[v_id] = ancestor
        if ancestor is None:
            roots.append(v_id)
        else:
            children.setdefault(ancestor, []).append(v_id)

    for kids in children.values():
        kids.sort()

    return children, parents, roots


def tidy_tree_layout(
    roots: List[str], children: Dict[str, List[str]]
) -> Dict[str, Dict[str, int]]:
    """
    Reingold-Tilford style layout: every leaf gets its own column and every
    parent is centred over its children.

    This replaces the old per-level grid, which packed each depth independently
    and therefore interleaved siblings from different parents — the cause of the
    crossing edges whenever a thread had more than one branch.
    """
    positions: Dict[str, Dict[str, int]] = {}
    cols: Dict[str, float] = {}
    next_leaf_col = 0.0

    for root in roots:
        # Iterative post-order: a long linear thread must not blow the stack.
        stack: List[Tuple[str, int, bool]] = [(root, 0, False)]
        while stack:
            v_id, depth, expanded = stack.pop()
            kids = children.get(v_id, [])
            if kids and not expanded:
                stack.append((v_id, depth, True))
                for kid in reversed(kids):
                    stack.append((kid, depth + 1, False))
                continue
            if kids:
                col = (cols[kids[0]] + cols[kids[-1]]) / 2
            else:
                col = next_leaf_col
                next_leaf_col += 1.0
            cols[v_id] = col
            positions[v_id] = {
                "x": int(round(col * NODE_SPACING_X)),
                "y": depth * LEVEL_HEIGHT_Y,
            }
        # Gutter between independent roots
        next_leaf_col += ROOT_GAP_X / NODE_SPACING_X

    return positions


def _node_content(state) -> Tuple[str, str, bool]:
    """Returns (extracted_text, raw_content_as_str, has_thoughts)."""
    m_list = state.values.get("messages", [])
    if not m_list:
        return "", "", False
    last = m_list[-1]
    if hasattr(last, "content"):
        raw = last.content
    elif isinstance(last, dict):
        raw = last.get("content", "")
    else:
        raw = str(last)
    has_thoughts = "<think>" in raw if isinstance(raw, str) else False
    return extract_text(raw), raw if isinstance(raw, str) else "", has_thoughts


def build_graph_layout(
    id_to_vis: Dict[str, str],
    roots: List[str],
    child_map: Dict,
    state_map: Dict,
    significant_ids: Set[str],
    saved_positions: Dict,
) -> Tuple[List[Dict], List[Dict]]:
    """Returns (nodes, edges)."""
    nodes: List[Dict] = []
    edges: List[Dict] = []

    children, parents, forest_roots = build_significant_forest(
        id_to_vis, state_map, significant_ids
    )
    positions = tidy_tree_layout(forest_roots, children)

    for v_id in sorted(significant_ids):
        state = state_map.get(v_id)
        if state is None:
            continue

        # A position the user dragged always wins; the computed layout is only
        # the default. Because layout is computed independently of iteration
        # order, one pinned node no longer shifts its siblings.
        pos = saved_positions.get(v_id) or positions.get(v_id) or {"x": 0, "y": 0}

        role = get_checkpoint_role(state)
        visual_role = "ai" if role == "assistant" else role
        content, _raw, has_thoughts = _node_content(state)

        m_list = state.values.get("messages", [])
        if m_list and is_synthesis_prompt(m_list[-1]):
            display_label = "Consensus Convergence"
        else:
            display_label = get_preview_text(content, max_length=40)

        node = {
                "id": v_id,
                "data": {"label": display_label or "Start"},
                "position": pos,
                "metadata": {
                    "role": visual_role,
                    "active_peer": state.values.get("active_peer")
                    if visual_role == "ai"
                    else None,
                    "model_name": display_name(state.values.get("active_peer"))
                    if visual_role == "ai"
                    else None,
                    "has_thoughts": has_thoughts,
                    # Longer excerpt, revealed when the node is selected
                    "preview": get_preview_text(content, max_length=400),
                    "model_color": model_color(state.values.get("active_peer"))
                    if visual_role == "ai"
                    else None,
                    # Replies sent together share it, across branches.
                    "turn_id": _turn_id(state),
                    # The text as written (the label and preview drop markdown).
                    "excerpt": content[:300],
                    "created_at": getattr(state, "created_at", None),
                    "metrics": message_metrics(m_list[-1], day=snapshot_day(state))
                    if visual_role == "ai" and m_list
                    else None,
                    "context": reply_context(m_list[-1]) if visual_role == "ai" and m_list else None,
                    # The angle the person gave this model for the turn.
                    "angle": reply_angle(m_list[-1]) if visual_role == "ai" and m_list else None,
                    "effort": reply_effort(m_list[-1]) if visual_role == "ai" and m_list else None,
                    # Cut off, or no text at all (message_format.reply_incomplete).
                    "incomplete": reply_incomplete(m_list[-1]) if visual_role == "ai" and m_list else None,
                },
            }
        # A synthesis reply hangs off the same prompt as the answers it merged;
        # its own node type keeps it from reading as one more answer.
        if visual_role == "ai" and is_synthesis_reply(state):
            node["type"] = "synthesis"
            node["metadata"]["kind"] = "synthesis"
            node["metadata"].update(synthesis_details(state))
        elif is_debate_record(state):
            node["metadata"]["kind"] = "debate"
            node["metadata"]["model_name"] = DEBATE_RECORD_NAME
        nodes.append(node)

        parent = parents.get(v_id)
        if parent:
            edges.append({"id": f"e-{parent}-{v_id}", "source": parent, "target": v_id})

    return nodes, edges


# ─── Step 4: Format Messages ─────────────────────────────────────


def _seeded_length(states) -> int:
    """How many leading messages of a thread were seeded from another thread."""
    return max(
        (len(s.values.get("messages", [])) for s in states if is_seed(s)),
        default=0,
    )


def format_messages(active_state_id: str, state_map: Dict) -> List[Dict]:
    """The transcript on the path from the root to ``active_state_id``.

    Walks parent links backwards, taking each checkpoint's last message.
    LangGraph writes several checkpoints per turn that end on the same
    message; only consecutive repeats are dropped, so two identical replies
    on one path (two "OK"s) both stay. Each message carries the checkpoint
    of its tree node (the first checkpoint it ends) and its turn id.
    """
    path_messages: List[Dict] = []
    previous_key = None
    curr_id = active_state_id
    # Messages seeded from another thread (a debate's parent conversation)
    # are context, not messages said on this one. The seed checkpoint and the
    # run-input checkpoint after it both end on the seed's last message, so
    # every checkpoint no longer than the seed is skipped.
    seeded = _seeded_length(state_map.values())

    while curr_id in state_map:
        state = state_map[curr_id]
        m_list = state.values.get("messages", [])
        key = None

        if len(m_list) > seeded:
            msg = m_list[-1]
            role = "user"
            if hasattr(msg, "type"):
                role = "user" if msg.type == "human" else "assistant"
            elif isinstance(msg, dict):
                role = msg.get("role") or ("user" if msg.get("type") == "human" else "assistant")
            content = _content_of(msg)
            key = (role, id(msg) if not content else content)

            is_technical = is_synthesis_prompt(msg) or getattr(msg, "type", "") == "remove"
            if is_technical or not content.strip():
                key = None
            elif is_summary_message(msg):
                # Where the history was summarized, shown as a marker: later
                # replies were written from this summary, not the messages
                # above it. It is not a tree node, so it names none.
                if key != previous_key:
                    path_messages.append(summary_entry(msg, curr_id))
            elif key == previous_key and path_messages:
                # The same message one checkpoint up: its node is further up.
                path_messages[-1]["checkpoint_id"] = curr_id
                path_messages[-1]["turn_id"] = _turn_id(state) or path_messages[-1]["turn_id"]
            else:
                debate_record = role == "assistant" and is_debate_record(state)
                msg_model = message_model(msg)
                if not msg_model and role == "assistant":
                    msg_model = (state.values or {}).get("active_peer")
                if debate_record:
                    msg_model = "debate"
                if not msg_model:
                    msg_model = "assistant" if role == "assistant" else "user"
                path_messages.append(
                    {
                        "role": role,
                        "content": extract_text(getattr(msg, "content", content), wrap_thinking=True),
                        "type": role,
                        "model": msg_model,
                        # What a person reads; the raw id stays in `model`.
                        "model_name": DEBATE_RECORD_NAME
                        if debate_record
                        else display_name(msg_model)
                        if role == "assistant"
                        else None,
                        "model_color": model_color(msg_model) if role == "assistant" and not debate_record else None,
                        "kind": "synthesis"
                        if role == "assistant" and is_synthesis_reply(state)
                        else "debate"
                        if debate_record
                        else None,
                        "sources": message_sources(msg) if role == "assistant" else None,
                        # Time, tokens and cost (services/metrics.py); None
                        # for replies that recorded none.
                        "metrics": message_metrics(msg, day=snapshot_day(state))
                        if role == "assistant" and not debate_record
                        else None,
                        # What the reply was written from (graph.reply_context).
                        "context": reply_context(msg) if role == "assistant" else None,
                        "angle": reply_angle(msg) if role == "assistant" else None,
                        "effort": reply_effort(msg) if role == "assistant" else None,
                        "incomplete": reply_incomplete(msg) if role == "assistant" else None,
                        "checkpoint_id": curr_id,
                        "turn_id": _turn_id(state),
                        **(synthesis_details(state) if role == "assistant" and is_synthesis_reply(state) else {}),
                    }
                )
        previous_key = key

        curr_id = (
            state.parent_config["configurable"]["checkpoint_id"]
            if state.parent_config
            else None
        )

    return list(reversed(path_messages))


def apply_node_notes(nodes: List[Dict], notes: Dict[str, Dict]) -> None:
    """What the person wrote on each node (core/database node_notes), in its
    metadata: ``name``, ``bookmarked``, and ``subtree_summary`` {text, model,
    nodes} once its subtree was summarized. Every node carries the keys."""
    for node in nodes:
        note = notes.get(node["id"]) or {}
        meta = node.setdefault("metadata", {})
        meta["name"] = note.get("name")
        meta["bookmarked"] = bool(note.get("bookmarked"))
        meta["subtree_summary"] = (
            {"text": note["summary"], "model": note.get("summary_model"), "nodes": note.get("summary_nodes")}
            if note.get("summary")
            else None
        )


def summary_entry(msg, checkpoint_id: Optional[str]) -> Dict[str, Any]:
    """A summary on a path, as the transcript shows it: its text without the
    marker it starts with."""
    text = extract_text(getattr(msg, "content", "") if hasattr(msg, "content") else msg.get("content", ""))
    if text.startswith(SUMMARY_MARKER):
        text = text[len(SUMMARY_MARKER):].lstrip()
    return {
        "id": f"summary-{checkpoint_id}",
        "role": "system",
        "type": "system",
        "kind": "summary",
        "content": text,
        "model": None,
        "model_name": None,
        "checkpoint_id": None,
        "turn_id": None,
    }


def _turn_id(state) -> Optional[str]:
    meta = getattr(state, "metadata", None)
    return meta.get(TURN_ID_KEY) if isinstance(meta, dict) else None


# ─── Debate Tree ──────────────────────────────────────────────────

# Kept in sync with the frontend (useDebateTree.addPendingNode / TreeCanvas
# lane headers) so optimistic pending nodes land exactly where the real node
# will appear once the round is persisted.
LANE_WIDTH = 300
ROUND_HEIGHT = 160
SYNTHESIS_GAP = 140
PROMPT_NODE_ID = "debate::prompt"


def build_single_thread_for_debate(
    model_id: str,
    all_states: List[Any],
    lane_index: int,
    model_color: str = "#6366f1",
) -> Tuple[List[Dict], List[Dict], str]:
    """
    Build namespaced nodes and edges for one model's lane in debate mode.

    Only AI responses become lane nodes. Each round also writes a human
    checkpoint (round 0 the original prompt, round 1+ a long generated
    cross-examination prompt); rendering those in every lane both duplicated
    the question N times and made `round_num` count checkpoint depth rather
    than debate rounds, which put optimistic pending nodes on top of real ones.

    Node IDs are prefixed: "{model_id}::{checkpoint_id}".
    Returns (nodes, edges, root_prompt_text).
    """
    if not all_states:
        return [], [], ""

    child_map, state_map, roots = build_graph_structure(all_states)
    id_to_vis, significant_ids = deduplicate_checkpoints(roots, child_map, state_map)
    children, _parents, forest_roots = build_significant_forest(
        id_to_vis, state_map, significant_ids
    )
    seeded = _seeded_length(all_states)

    nodes: List[Dict] = []
    edges: List[Dict] = []
    root_prompt = ""

    for forest_root in forest_roots:
        # (vis_id, round prompts seen so far, last emitted namespaced node id).
        # A round begins with its prompt, so a reply's round is the prompts
        # before it, less one: counting replies instead put every reply after
        # a round the model failed one round early, unlike the transcript.
        stack: List[Tuple[str, int, Optional[str]]] = [(forest_root, 0, None)]
        while stack:
            v_id, prompts, prev_node_id = stack.pop()
            state = state_map.get(v_id)
            if state is None:
                continue

            if len(state.values.get("messages", [])) <= seeded:
                # The parent conversation the debate started from (the seed,
                # and the run-input checkpoint that still ends on it): context
                # for every round, not a round, and not the debate question.
                for kid in reversed(children.get(v_id, [])):
                    stack.append((kid, prompts, prev_node_id))
                continue

            role = get_checkpoint_role(state)
            content, _raw, _ = _node_content(state)

            if role != "assistant":
                # Prompt checkpoint: not rendered in the lane, but the very
                # first one is the debate question shown above all lanes.
                if not root_prompt and content:
                    root_prompt = content
                for kid in reversed(children.get(v_id, [])):
                    stack.append((kid, prompts + 1, prev_node_id))
                continue

            round_num = max(prompts - 1, 0)

            namespaced_id = f"{model_id}::{v_id}"
            nodes.append(
                {
                    "id": namespaced_id,
                    "data": {"label": get_preview_text(content, max_length=40) or "…"},
                    "position": {
                        "x": lane_index * LANE_WIDTH,
                        "y": round_num * ROUND_HEIGHT,
                    },
                    "metadata": {
                        "role": "ai",
                        "active_peer": model_id,
                        "model_name": display_name(model_id),
                        "lane_index": lane_index,
                        "round_num": round_num,
                        "model_color": model_color,
                        "preview": get_preview_text(content, max_length=400),
                    },
                }
            )
            if prev_node_id:
                edges.append(
                    {
                        "id": f"e-{prev_node_id}-{namespaced_id}",
                        "source": prev_node_id,
                        "target": namespaced_id,
                    }
                )

            for kid in reversed(children.get(v_id, [])):
                stack.append((kid, prompts, namespaced_id))

    return nodes, edges, root_prompt


def _synthesis_coming(session: Dict[str, Any]) -> bool:
    """Whether a synthesis will follow: the session synthesizes automatically
    and is still running (auto-synthesis runs before the status changes).
    A debate with nothing configured, or one that has ended, gets no
    placeholder; a manual synthesis draws its node once it is written."""
    return (
        bool(session.get("auto_synthesize"))
        and session.get("status") in ("running", "paused")
    )


def build_debate_tree(
    session: Dict[str, Any],
    all_thread_states: Dict[str, List[Any]],
    synthesis_states: List[Any],
    family_colors: Optional[Dict[str, str]] = None,
    peer_labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Merge all model lanes + the shared prompt + synthesis into one React Flow
    graph. Returns { nodes, edges, lanes, session_metadata }.

    `peer_labels` (model id → "Participant A") is what the models called each
    other; each lane carries its label as `peer_label` so a reader can decode
    replies and syntheses that refer to participants by label.
    """
    peer_labels = peer_labels or {}
    participants = session["participants"]
    all_nodes: List[Dict] = []
    all_edges: List[Dict] = []
    lanes = []
    max_round = 0
    debate_prompt = ""

    first_node_per_model: Dict[str, str] = {}
    last_node_per_model: Dict[str, str] = {}

    for lane_idx, model_id in enumerate(participants):
        color = (family_colors or {}).get(model_id) or model_color(model_id)
        nodes, edges, prompt_text = build_single_thread_for_debate(
            model_id, all_thread_states.get(model_id, []), lane_idx, color
        )
        all_nodes.extend(nodes)
        all_edges.extend(edges)
        lanes.append(
            {
                "model_id": model_id,
                "label": display_name(model_id),
                "peer_label": peer_labels.get(model_id),
                "lane_index": lane_idx,
                "color": color,
            }
        )
        if prompt_text and not debate_prompt:
            debate_prompt = prompt_text

        if nodes:
            first_node_per_model[model_id] = min(
                nodes, key=lambda n: n["metadata"]["round_num"]
            )["id"]
            last = max(nodes, key=lambda n: n["metadata"]["round_num"])
            last_node_per_model[model_id] = last["id"]
            max_round = max(max_round, last["metadata"]["round_num"])

    lane_center_x = int(((len(participants) - 1) / 2) * LANE_WIDTH)

    # Shared prompt node above every lane, so the question is stated once.
    if debate_prompt and first_node_per_model:
        all_nodes.append(
            {
                "id": PROMPT_NODE_ID,
                "data": {"label": get_preview_text(debate_prompt, max_length=60)},
                "position": {"x": lane_center_x, "y": -ROUND_HEIGHT},
                "metadata": {
                    "role": "user",
                    "round_num": -1,
                    "preview": get_preview_text(debate_prompt, max_length=400),
                },
            }
        )
        for model_id, first_id in first_node_per_model.items():
            all_edges.append(
                {
                    "id": f"e-prompt-{model_id}",
                    "source": PROMPT_NODE_ID,
                    "target": first_id,
                }
            )

    synthesis_y = (max_round + 1) * ROUND_HEIGHT + SYNTHESIS_GAP

    if synthesis_states:
        syn_model = db.session_synthesizer(session)
        syn_color = (family_colors or {}).get(syn_model) or model_color(syn_model, default=SYNTHESIS_COLOR)
        syn_nodes, syn_edges, _ = build_single_thread_for_debate(
            "synthesis", synthesis_states, lane_index=0, model_color=syn_color
        )
        for n in syn_nodes:
            n["position"]["x"] = lane_center_x
            n["position"]["y"] = synthesis_y + n["metadata"]["round_num"] * ROUND_HEIGHT
            n["type"] = "synthesis"
            n["metadata"]["role"] = "synthesis"
            # Who wrote it, not the lane's name ("Synthesis").
            n["metadata"]["active_peer"] = syn_model
            n["metadata"]["model_name"] = display_name(syn_model)
        all_nodes.extend(syn_nodes)
        all_edges.extend(syn_edges)

        if syn_nodes:
            syn_root = min(syn_nodes, key=lambda n: n["metadata"]["round_num"])
            for model_id, last_node_id in last_node_per_model.items():
                all_edges.append(
                    {
                        "id": f"e-synthesis-{model_id}",
                        "source": last_node_id,
                        "target": syn_root["id"],
                        "type": "synthesis_edge",
                    }
                )
    elif last_node_per_model and _synthesis_coming(session):
        all_nodes.append(
            {
                "id": "synthesis::pending",
                "type": "synthesis",
                "data": {"label": "Synthesis pending..."},
                "position": {"x": lane_center_x, "y": synthesis_y},
                "metadata": {"role": "synthesis", "pending": True},
            }
        )
        for model_id, last_node_id in last_node_per_model.items():
            all_edges.append(
                {
                    "id": f"e-synthesis-{model_id}",
                    "source": last_node_id,
                    "target": "synthesis::pending",
                    "type": "synthesis_edge",
                }
            )

    return {
        "nodes": all_nodes,
        "edges": all_edges,
        "lanes": lanes,
        "session_metadata": {
            "session_id": session["session_id"],
            "status": session.get("status", "running"),
            "current_round": session.get("current_round", 0),
            # Per-round convergence, keyed by round number as a string.
            "round_scores": session.get("round_scores", {}),
            "max_round": max_round,
        },
    }


# ─── Orchestrator ─────────────────────────────────────────────────


def build_history_tree(
    thread_id: str,
    all_states: List[Any],
    active_state: Any,
    vis_active_id_override: Optional[str] = None,
) -> Dict:
    child_map, state_map, roots = build_graph_structure(all_states)
    id_to_vis, significant_ids = deduplicate_checkpoints(roots, child_map, state_map)
    saved_positions = load_node_positions(thread_id)
    nodes, edges = build_graph_layout(
        id_to_vis, roots, child_map, state_map, significant_ids, saved_positions
    )
    apply_node_notes(nodes, db.load_node_notes(thread_id))

    # NEW: Reconstruct history from graph path
    active_id = active_state.config.get("configurable", {}).get("checkpoint_id")
    messages = format_messages(active_id, state_map)

    vis_active_id = id_to_vis.get(active_id, active_id) if active_id else None

    return {
        "nodes": nodes,
        "edges": edges,
        "current_checkpoint": vis_active_id,
        "messages": messages,
        "state_map": state_map,
        "child_map": child_map,
    }

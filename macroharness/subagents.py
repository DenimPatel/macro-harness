"""Subagents: one `task` tool that runs a nested loop with a fresh context.

The point is context isolation, not concurrency. A subagent gets its own message
list, the same tools and the same policy, and hands back only its final answer,
so a large search does not have to live in the parent's transcript forever.
"""

from .tools import Registry, Tool

TASK_SCHEMA = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "description": "A self-contained task. The subagent cannot see this conversation.",
        },
    },
    "required": ["prompt"],
}

TASK_DESCRIPTION = (
    "Delegate a self-contained subtask to a fresh agent. The subagent has its own "
    "message list, the same tools and the same permissions, and returns only its "
    "final answer. Use it to keep large searches or file reads out of this "
    "conversation. Subagents cannot ask the user anything, and cannot delegate."
)


def task_tool(spawn):
    """Build the `task` tool around a spawn(prompt) -> text callable."""
    def task(prompt):
        # Issue #49: a spawner that raises (e.g. an unwritable sessions
        # dir, or a failing model in a direct spawn) must surface as an
        # error result, not propagate out of the tool call.
        try:
            return spawn(prompt)
        except Exception as error:
            return "error: subagent failed: %s: %s" % (
                type(error).__name__, error)
    return Tool("task", TASK_DESCRIPTION, TASK_SCHEMA, task, read_only=False)


def subagent_registry(parent_registry, spawn):
    """A copy of the parent registry with `task` rebound to `spawn`.

    The parent's `task` tool closes over the parent's spawner (depth 0), so
    sharing the parent registry would let a subagent spawn sub-subagents.
    The subagent instead gets its own registry: every other tool (built-ins
    and MCP alike) is shared unchanged, but `task` is bound to a spawner at
    depth 1, which refuses. If the parent has no `task` tool, none is added.
    """
    registry = Registry()
    for name in parent_registry.names():
        tool = parent_registry.get(name)
        if name == "task":
            tool = task_tool(spawn)
        registry.register(tool)
    return registry

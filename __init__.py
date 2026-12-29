"""Profile MoA plugin entry point: registers the profile_moa tool and /profile-moa command."""

from __future__ import annotations


TOOL_SCHEMA = {
    "name": "profile_moa",
    "description": (
        "Run a Mixture-of-Agents panel over Hermes agent profiles: selected profiles "
        "independently answer the query using their own persona, skills, memory and configured "
        "model, then an aggregator profile synthesizes one answer. Use when several specialist "
        "profiles' perspectives should be compared and merged into a final answer."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The question or task to put to the profile panel.",
            },
            "profiles": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Profile names to consult as advisors. Omit to use the default panel "
                    "from plugin settings."
                ),
            },
            "aggregator": {
                "type": "string",
                "description": (
                    "Profile name that synthesizes the final answer. Omit to use the "
                    "configured aggregator (the current profile by default)."
                ),
            },
            "include_worker_outputs": {
                "type": "boolean",
                "description": "Include each advisor's raw answer and status in the result.",
            },
        },
        "required": ["query"],
    },
}


def register(ctx) -> None:
    # Import inside register(): discovery imports the package before handlers run.
    from . import engine

    def _profile_moa_tool(args):
        return engine.handle_tool(args, get_config=ctx.get_config)

    def _profile_moa_command(raw_args: str):
        return engine.handle_command(raw_args, get_config=ctx.get_config)

    ctx.register_tool(
        name="profile_moa",
        toolset="profile_moa",
        schema=TOOL_SCHEMA,
        handler=_profile_moa_tool,
        emoji="🧬",
        description="Mixture-of-Agents over Hermes agent profiles.",
    )
    ctx.register_command(
        "profile-moa",
        _profile_moa_command,
        description="Run a Profile MoA panel (multiple Hermes profiles, one synthesized answer).",
        args_hint="<question | list | @profile ... | --profiles a,b --aggregator c>",
    )

"""Profile MoA: Mixture-of-Agents over Hermes agent profiles.

Each advisor is a one-shot Hermes CLI run in its own profile home, so it keeps that
profile's SOUL, skills, memory, model and toolsets. The aggregator is another
one-shot profile run (the caller's profile by default) that synthesizes the panel.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

MAX_PROFILES = 8
# Mirrors Hermes hermes_constants.PROFILE_ID_RE: lowercase, digits, '_' and '-'.
_SAFE_PROFILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
# Mirrors Hermes hermes_constants._PROFILE_IDENTITY_MARKERS.
_PROFILE_IDENTITY_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
_DELETED_PROFILES_DIR = ".deleted"
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<![\w.+-])"
    r"(?:\+?1[ .-])?"
    r"(?:\(\d{3}\)[ .-]?|\d{3}[.-])"
    r"\d{3}[.-]\d{4}"
    r"(?![\w-])"
)


def _redact_reference_text(text: Any) -> Any:
    """Redact reference text: central secrets redactor when available, then email/phone PII."""
    if not isinstance(text, str) or not text:
        return text
    try:
        from agent.redact import redact_sensitive_text

        text = redact_sensitive_text(text, force=True, code_file=True)
    except Exception:
        pass
    text = _EMAIL_RE.sub("[redacted email]", text)
    return _PHONE_RE.sub("[redacted phone]", text)


def _profile_label(profile: str) -> str:
    return f"profile:{profile}"


def _degraded_notice(failed: list[str], policy: str) -> str:
    if not failed or (policy or "").strip().lower() == "silent":
        return ""
    return f"[Reference profiles unavailable: {', '.join(_profile_label(p) for p in failed)}]"


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = [part.strip() for part in value.replace("@", "").split(",")]
        return [item for item in raw if item]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                out.extend(p.strip() for p in item.replace("@", "").split(",") if p.strip())
        return out
    return []


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()


def profile_root() -> Path:
    """The Hermes root containing the default home and profiles/<name>."""
    home = _hermes_home()
    if home.parent.name == "profiles":
        return home.parent.parent
    return home


def current_profile_name() -> str:
    for env_name in ("HERMES_PROFILE_NAME", "HERMES_PROFILE"):
        value = (os.environ.get(env_name) or "").strip()
        if value:
            return value
    home = _hermes_home()
    try:
        if home.parent.name == "profiles" and _SAFE_PROFILE.match(home.name):
            return home.name
    except Exception:
        pass
    return "default"


def _read_description(profile_dir: Path) -> str:
    path = profile_dir / "profile.yaml"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
        if isinstance(data, dict) and isinstance(data.get("description"), str):
            return " ".join(data["description"].split())[:300]
    except Exception:
        pass
    match = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
    if match:
        return " ".join(match.group(1).strip().strip("\"'").split())[:300]
    return ""


@dataclass
class ProfileInfo:
    name: str
    home: Path
    description: str = ""


def _has_profile_identity(home: Path) -> bool:
    """Same rule as Hermes named_profile_has_identity (including dangling symlinked markers)."""
    return any((home / marker).is_file() or (home / marker).is_symlink() for marker in _PROFILE_IDENTITY_MARKERS)


def discover_profiles() -> dict[str, ProfileInfo]:
    """Discover the default profile and live named profiles under profiles/ (Hermes agent rules)."""
    root = profile_root()
    found: dict[str, ProfileInfo] = {"default": ProfileInfo("default", root, _read_description(root))}
    profiles_dir = root / "profiles"
    if profiles_dir.is_dir():
        try:
            entries = sorted(profiles_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            entries = []
        for child in entries:
            if child.name == "default" or child.name.startswith("."):
                continue
            if not child.is_dir() or not _SAFE_PROFILE.match(child.name):
                continue
            if not _has_profile_identity(child):
                continue
            if (profiles_dir / _DELETED_PROFILES_DIR / child.name).exists():
                continue
            found[child.name] = ProfileInfo(child.name, child, _read_description(child))
    return found


@dataclass
class Settings:
    profiles: list[str] = field(default_factory=lambda: ["researcher", "ops", "software-engineer"])
    aggregator: str = ""
    timeout_seconds: int = 180
    aggregator_timeout_seconds: int = 240
    max_parallel: int = 4
    max_prompt_chars: int = 12000
    max_output_chars: int = 8000
    analysis_only: bool = True
    max_turns: int = 4
    degraded_reference_policy: str = "loud"
    privacy_filter: str = ""


def load_settings(get_config: Callable[[str, Any], Any] | None = None) -> Settings:
    def cfg(key: str, default: Any) -> Any:
        if get_config is None:
            return default
        try:
            if get_config is not None:
                value = get_config(key, default)
                return default if value is None else value
        except TypeError:
            try:
                return get_config(key)  # type: ignore[misc]
            except Exception:
                return default
        except Exception:
            return default

    return Settings(
        profiles=_as_str_list(cfg("profiles", ["researcher", "ops", "software-engineer"])),
        aggregator=str(cfg("aggregator", "") or "").strip(),
        timeout_seconds=_as_int(cfg("timeout_seconds", 180), 180, 15, 900),
        aggregator_timeout_seconds=_as_int(cfg("aggregator_timeout_seconds", 240), 240, 15, 900),
        max_parallel=_as_int(cfg("max_parallel", 4), 4, 1, MAX_PROFILES),
        max_prompt_chars=_as_int(cfg("max_prompt_chars", 12000), 12000, 200, 32000),
        max_output_chars=_as_int(cfg("max_output_chars", 8000), 8000, 500, 24000),
        analysis_only=_as_bool(cfg("analysis_only", True), True),
        max_turns=_as_int(cfg("max_turns", 4), 4, 1, 12),
        degraded_reference_policy=(
            str(cfg("degraded_reference_policy", "loud") or "loud").strip().lower()
            if str(cfg("degraded_reference_policy", "loud") or "loud").strip().lower() in {"loud", "silent"}
            else "loud"
        ),
        privacy_filter=(
            str(cfg("privacy_filter", "") or "").strip().lower()
            if str(cfg("privacy_filter", "") or "").strip().lower() in {"", "display", "full"}
            else ""
        ),
    )


def _hermes_prefix() -> list[str]:
    override = (os.environ.get("PROFILE_MOA_HERMES_BIN") or "").strip()
    if override:
        return [override]
    candidates = [
        shutil.which("hermes"),
        str(Path.home() / ".local" / "bin" / "hermes"),
        str(Path.home() / ".hermes" / "bin" / "hermes"),
        str(Path.home() / ".hermes" / "hermes-agent" / ".hermes" / "bin" / "hermes"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return [candidate]
    return [sys.executable, "-m", "hermes_cli.main"]


def _clean_profile_list(raw: Iterable[str] | None, default: list[str], available: dict[str, ProfileInfo], aggregator: str) -> list[str]:
    names = _as_str_list(list(raw) if raw is not None else default)
    if not names:
        preferred = ["researcher", "ops", "software-engineer"]
        names = [name for name in preferred if name in available]
        if not names:
            names = [name for name in available if name != aggregator and name != "default"]
        if not names:
            names = [name for name in available if name != aggregator]
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        if name == aggregator:
            continue
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _parse_stream_result(stdout: str, stderr: str, exit_code: int) -> tuple[str | None, str | None, dict[str, Any]]:
    """Extract the terminal `result` event from `--format stream-json` output."""
    result_obj: dict[str, Any] | None = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            result_obj = obj
    if result_obj is not None:
        text = result_obj.get("text")
        error = result_obj.get("error")
        meta = {
            "session_id": result_obj.get("session_id") or "",
            "tokens": result_obj.get("tokens") or {},
            "exit_code": result_obj.get("exit_code", exit_code),
        }
        if not error and (result_obj.get("exit_code", exit_code) or exit_code) not in (0, None) and not (text or "").strip():
            error = f"profile run exited with code {result_obj.get('exit_code', exit_code)}"
        if error:
            return None, str(error)[:1200], meta
        text = (text or "").strip()
        if not text:
            return None, "profile run returned an empty answer", meta
        return text, None, meta
    detail = (stderr or "").strip()
    if len(detail) > 1200:
        detail = detail[-1200:]
    if exit_code != 0:
        return None, f"profile run exited with code {exit_code}" + (f": {detail}" if detail else ""), {"exit_code": exit_code}
    text = (stdout or "").strip()
    if text and not text.startswith("{"):
        return text, None, {"exit_code": exit_code}
    return None, "profile run produced no final answer" + (f": {detail}" if detail else ""), {"exit_code": exit_code}


def run_one_profile(
    profile: str,
    prompt: str,
    settings: Settings,
    timeout: float | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run one profile as a one-shot Hermes session and return its answer."""
    started = time.perf_counter()
    timeout_s = float(timeout if timeout is not None else settings.timeout_seconds)
    workdir: str | None = None
    if cwd:
        try:
            if Path(cwd).is_dir():
                workdir = str(cwd)
        except OSError:
            workdir = None
    cmd = [
        *_hermes_prefix(),
        "-p",
        profile,
        "chat",
        "--query-file",
        "-",
        "--oneshot",
        "--quiet",
        "--format",
        "stream-json",
        "--source",
        "tool",
        "--max-turns",
        str(settings.max_turns),
    ]
    if settings.analysis_only:
        cmd.extend(["-t", "todo"])
    env = os.environ.copy()
    env["PROFILE_MOA_CHILD"] = "1"
    try:
        completed = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
            cwd=workdir,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "profile": profile,
            "ok": False,
            "answer": None,
            "error": f"timed out after {timeout_s:g}s",
            "elapsed_s": round(time.perf_counter() - started, 2),
        }
    except OSError as exc:
        return {
            "profile": profile,
            "ok": False,
            "answer": None,
            "error": f"could not start Hermes: {exc}",
            "elapsed_s": round(time.perf_counter() - started, 2),
        }
    text, error, meta = _parse_stream_result(completed.stdout, completed.stderr, completed.returncode)
    elapsed = round(time.perf_counter() - started, 2)
    if error:
        return {"profile": profile, "ok": False, "answer": None, "error": error, "elapsed_s": elapsed, **meta}
    answer = (text or "").strip()
    if len(answer) > settings.max_output_chars:
        answer = answer[: settings.max_output_chars].rstrip() + "\n… [truncated]"
    return {"profile": profile, "ok": True, "answer": answer, "error": None, "elapsed_s": elapsed, **meta}


_REFERENCE_GUIDANCE = (
    "You are a reference advisor in a Mixture of Agents (Profile MoA) process. You are NOT the "
    "acting agent and you do NOT execute anything: you cannot call tools, run commands, browse, "
    "or access files, repositories, or URLs, and you should not try to or apologize for being "
    "unable to. A separate aggregator profile synthesizes your guidance, and the calling agent "
    "will take any real actions.\n\n"
    "CRITICAL: You must NEVER claim or imply that you have executed a command, downloaded a file, "
    "accessed a URL, or performed any action. You can only analyze and advise based on the "
    "question and context provided.\n\n"
    "Use the expertise, persona, skills and memory of your Hermes profile to give your most "
    "intelligent judgement: understand the goal, reason about the problem, and advise on what to "
    "do next. Surface the best approach, concrete next steps, likely pitfalls and risks, and "
    "anything the acting agent may have missed or gotten wrong. If the question is outside your "
    "profile's expertise, say so briefly and give what you can.\n\n"
    "Respond with your advice directly — no preamble. Advise in prose: never emit a tool call or "
    "a JSON tool-call object. Your response is private guidance handed to the aggregator, not a "
    "final answer shown to the user."
)


def build_worker_prompt(profile: str, description: str, query: str) -> str:
    profile_note = f"Your profile is {_profile_label(profile)}."
    if description:
        profile_note += f" Profile description: {description}"
    return (
        f"{_REFERENCE_GUIDANCE}\n\n"
        f"{profile_note}\n\n"
        "QUESTION:\n"
        f"{query}\n\n"
        "[Give your most intelligent judgement: what is going on, what should happen next, "
        "what risks or mistakes you see, and how the aggregator should proceed.]"
    )


def build_aggregator_prompt(
    query: str,
    results: list[dict[str, Any]],
    *,
    aggregator: str = "default",
    degraded_policy: str = "loud",
    privacy_full: bool = False,
) -> str:
    successful = [item for item in results if item.get("ok")]
    failed = [item["profile"] for item in results if not item.get("ok")]
    notice = _degraded_notice(failed, degraded_policy)
    if not successful:
        if notice:
            guidance = (
                "[Mixture of Agents reference context]\n"
                f"Preset: profile-moa\nAggregator: {_profile_label(aggregator)}\n\n"
                "All reference profiles failed — no advisory guidance is available. "
                "Act on your own judgment.\n\n"
                f"{notice}"
            )
        else:
            guidance = ""
    else:
        refs: list[str] = []
        for idx, item in enumerate(successful, start=1):
            text = item.get("answer") or ""
            if privacy_full:
                text = _redact_reference_text(text)
            refs.append(f"Reference {idx} — {_profile_label(item['profile'])}:\n{text}")
        guidance = (
            "[Mixture of Agents reference context]\n"
            f"Preset: profile-moa\n"
            f"Aggregator: {_profile_label(aggregator)}\n"
            f"References: {', '.join(_profile_label(item['profile']) for item in successful)}\n\n"
            "Use the reference responses below as private context. You are the aggregator: "
            "answer the user directly. They may disagree or overlap; resolve contradictions by "
            "reasoning, merge complementary points, surface material uncertainty, and do not "
            "average wrong answers. Do not invent facts, do not mention the panel mechanics unless "
            "it helps, and do not claim actions were executed.\n\n"
            + "\n\n".join(refs)
            + (f"\n\n{notice}" if notice else "")
        )
    parts = [f"Original request:\n{query}"]
    if guidance:
        parts.append(guidance)
    parts.append("FINAL ANSWER:")
    return "\n\n".join(parts)


def run_profile_moa(
    query: str,
    *,
    profiles: list[str] | None = None,
    aggregator: str | None = None,
    settings: Settings | None = None,
    available: dict[str, ProfileInfo] | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Run the advisor panel and aggregate. Returns a JSON-serialisable dict."""
    started = time.perf_counter()
    if os.environ.get("PROFILE_MOA_CHILD") == "1":
        return {
            "ok": False,
            "error": "profile-moa cannot be called recursively from inside a profile-moa run",
            "profiles": [],
            "aggregator": aggregator or "",
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    if settings is None:
        settings = load_settings()
    if available is None:
        available = discover_profiles()
    query = (query or "").strip() if isinstance(query, str) else ""
    if not query:
        return {"ok": False, "error": "a question is required", "profiles": [], "aggregator": "", "answer": None, "panel": [], "elapsed_s": 0.0}
    if len(query) > settings.max_prompt_chars:
        return {
            "ok": False,
            "error": f"question is {len(query)} chars, over the {settings.max_prompt_chars}-char limit",
            "profiles": [],
            "aggregator": aggregator or "",
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    agg = (aggregator or settings.aggregator or current_profile_name()).strip()
    if not _SAFE_PROFILE.match(agg) or agg not in available:
        return {
            "ok": False,
            "error": f"unknown aggregator profile '{agg}'" + (f" (available: {', '.join(sorted(available))})" if available else ""),
            "profiles": [],
            "aggregator": agg,
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    workers = _clean_profile_list(profiles, settings.profiles, available, agg)
    if not workers:
        return {
            "ok": False,
            "error": "no advisor profiles selected (and the aggregator cannot also be its only advisor)",
            "profiles": [],
            "aggregator": agg,
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    if len(workers) > MAX_PROFILES:
        return {
            "ok": False,
            "error": f"too many advisor profiles ({len(workers)}); maximum is {MAX_PROFILES}",
            "profiles": workers,
            "aggregator": agg,
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    unknown = [name for name in workers if not _SAFE_PROFILE.match(name) or name not in available]
    if unknown:
        return {
            "ok": False,
            "error": f"unknown profile(s): {', '.join(unknown)}" + (f" (available: {', '.join(sorted(available))})" if available else ""),
            "profiles": workers,
            "aggregator": agg,
            "answer": None,
            "panel": [],
            "elapsed_s": 0.0,
        }
    requested = list(workers)
    raw_names = _as_str_list(list(profiles) if profiles is not None else settings.profiles)
    notes: list[str] = []
    if agg in raw_names:
        notes.append(f"aggregator '{agg}' removed from the advisor panel")

    prompts = {
        name: build_worker_prompt(name, available[name].description, query)
        for name in requested
    }
    results_by_name: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(settings.max_parallel, len(requested))) as pool:
        futures = {
            pool.submit(run_one_profile, name, prompts[name], settings, settings.timeout_seconds, cwd): name
            for name in requested
        }
        for future in concurrent.futures.as_completed(futures):
            name = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # defensive: a worker thread must never crash the panel
                result = {
                    "profile": name,
                    "ok": False,
                    "answer": None,
                    "error": f"worker crashed: {exc}",
                    "elapsed_s": 0.0,
                }
            results_by_name[name] = result
    ordered = [results_by_name[name] for name in requested]
    successes = [item for item in ordered if item.get("ok")]
    failed = [item for item in ordered if not item.get("ok")]
    panel = [
        {
            "profile": item["profile"],
            "ok": bool(item.get("ok")),
            "elapsed_s": item.get("elapsed_s"),
            "error": item.get("error"),
        }
        for item in ordered
    ]
    if not successes:
        notes.append("all advisor profiles failed; aggregator answered alone")
    if failed and settings.degraded_reference_policy == "loud":
        notes.append("degraded: " + ", ".join(item["profile"] for item in failed) + " unavailable")
    aggregator_prompt = build_aggregator_prompt(
        query,
        ordered,
        aggregator=agg,
        degraded_policy=settings.degraded_reference_policy,
        privacy_full=settings.privacy_filter == "full",
    )
    agg_result = run_one_profile(agg, aggregator_prompt, settings, settings.aggregator_timeout_seconds, cwd)
    elapsed = round(time.perf_counter() - started, 2)

    def displayed_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if settings.privacy_filter not in {"display", "full"}:
            return items
        out: list[dict[str, Any]] = []
        for item in items:
            copy = dict(item)
            if copy.get("answer"):
                copy["answer"] = _redact_reference_text(copy["answer"])
            out.append(copy)
        return out

    shown = displayed_results(ordered)
    if not agg_result.get("ok"):
        return {
            "ok": False,
            "error": f"aggregator profile '{agg}' failed: {agg_result.get('error')}",
            "profiles": requested,
            "aggregator": agg,
            "answer": None,
            "panel": panel,
            "worker_results": shown,
            "notes": notes,
            "elapsed_s": elapsed,
        }
    return {
        "ok": True,
        "error": None,
        "profiles": requested,
        "aggregator": agg,
        "answer": agg_result["answer"],
        "panel": panel,
        "worker_results": shown,
        "notes": notes,
        "degraded": bool(failed),
        "failed_profiles": [item["profile"] for item in failed],
        "elapsed_s": elapsed,
    }


def _help_text(available: dict[str, ProfileInfo], settings: Settings) -> str:
    default_panel = _clean_profile_list(settings.profiles, settings.profiles, available, settings.aggregator or current_profile_name())
    agg = settings.aggregator or current_profile_name()
    lines = [
        "**Profile MoA** — multiple Hermes profiles answer independently, then one profile aggregates.",
        "",
        "Usage:",
        "  `/profile-moa <question>` — use the default panel",
        "  `/profile-moa @researcher @ops <question>` — choose advisor profiles inline",
        "  `/profile-moa --profiles researcher,ops --aggregator default <question>`",
        "  `/profile-moa --show <question>` — also print each advisor's raw answer",
        "  `/profile-moa list` — list profiles and current defaults",
        "",
        f"Default panel: {', '.join(default_panel) if default_panel else '(none)'}",
        f"Aggregator: {agg}",
        f"Advisor mode: {'analysis-only' if settings.analysis_only else 'normal profile toolsets'} · timeout {settings.timeout_seconds}s",
        f"Degraded reference policy: {settings.degraded_reference_policy} · privacy filter: {settings.privacy_filter or 'off'}",
        "",
        "Profiles:",
    ]
    for name, info in available.items():
        desc = f" — {info.description}" if info.description else ""
        lines.append(f"- `{name}`{desc}")
    return "\n".join(lines)


def parse_command_args(raw_args: str) -> dict[str, Any]:
    """Parse /profile-moa arguments while preserving the question text."""
    raw = (raw_args or "").strip()
    if not raw:
        return {"mode": "help"}
    lowered = raw.lower()
    if lowered in {"help", "--help", "-h", "list", "--list"}:
        return {"mode": "help"}

    s = raw
    n = len(s)
    i = 0

    def skip_ws(pos: int) -> int:
        while pos < n and s[pos].isspace():
            pos += 1
        return pos

    def token_at(pos: int) -> tuple[str, int]:
        pos = skip_ws(pos)
        start = pos
        while pos < n and not s[pos].isspace():
            pos += 1
        return s[start:pos], pos

    profiles: list[str] = []
    aggregator: str | None = None
    show_workers = False
    while i < n:
        i = skip_ws(i)
        if i >= n:
            break
        tok, after = token_at(i)
        if tok == "--":
            i = after
            break
        if tok.startswith("@") and len(tok) > 1:
            profiles.extend(p for p in tok[1:].split(",") if p)
            i = after
            continue
        if tok in {"-p", "--profiles", "--profile"}:
            val, after2 = token_at(after)
            if not val:
                return {"mode": "error", "error": f"{tok} needs a profile list"}
            profiles.extend(p for p in val.replace("@", "").split(",") if p)
            i = after2
            continue
        if tok.startswith("--profiles=") or tok.startswith("--profile="):
            val = tok.split("=", 1)[1]
            profiles.extend(p for p in val.replace("@", "").split(",") if p)
            i = after
            continue
        if tok in {"-a", "--aggregator"}:
            val, after2 = token_at(after)
            if not val:
                return {"mode": "error", "error": f"{tok} needs a profile name"}
            aggregator = val.lstrip("@")
            i = after2
            continue
        if tok in {"--show", "-s"}:
            show_workers = True
            i = after
            continue
        if tok.startswith("--aggregator="):
            aggregator = tok.split("=", 1)[1].lstrip("@")
            i = after
            continue
        if tok in {"-h", "--help", "help"}:
            return {"mode": "help"}
        # First free token starts the question; keep the original tail verbatim.
        break
    query = s[i:].strip()
    if not query:
        return {"mode": "error", "error": "a question is required after the options"}
    return {"mode": "ask", "profiles": profiles, "aggregator": aggregator, "query": query, "show": show_workers}


def format_command_result(result: dict[str, Any], show_workers: bool = False) -> str:
    if not result.get("ok"):
        lines = [f"**Profile MoA failed** — {result.get('error') or 'unknown error'}"]
        panel = result.get("panel") or []
        if panel:
            lines.append("")
            lines.append("Panel:")
            for item in panel:
                state = "ok" if item.get("ok") else f"failed: {item.get('error') or 'unknown'}"
                lines.append(f"- `{item.get('profile')}` — {state} ({item.get('elapsed_s', 0)}s)")
        raw = result.get("worker_results") or []
        if raw and result.get("answer") is None:
            answers = [f"**{item['profile']}:**\n{item['answer']}" for item in raw if item.get("ok") and item.get("answer")]
            if answers:
                lines.append("")
                lines.append("Advisor answers (aggregation failed):")
                lines.extend(answers)
        return "\n".join(lines)
    lines = [
        f"**Profile MoA** — advisors: {', '.join(result.get('profiles') or [])} · aggregator: {result.get('aggregator')} · {result.get('elapsed_s', 0)}s"
    ]
    for note in result.get("notes") or []:
        lines.append(f"_Note: {note}_")
    failed = [item for item in (result.get("panel") or []) if not item.get("ok")]
    if failed:
        lines.append("_Failed seats: " + "; ".join(f"{item['profile']} ({item.get('error') or 'error'})" for item in failed) + "_")
    lines.extend(["", result.get("answer") or ""])
    if show_workers:
        workers = [item for item in result.get("worker_results") or [] if item.get("ok") and item.get("answer")]
        if workers:
            lines.extend(["", "---", "**Advisor answers**"])
            for item in workers:
                lines.extend(["", f"**{item['profile']}:**", item["answer"]])
    return "\n".join(lines)


def handle_tool(
    args: dict[str, Any],
    get_config: Callable[[str, Any], Any] | None = None,
    cwd: str | None = None,
) -> str:
    """Tool handler: always returns a JSON string and never raises."""
    try:
        if not isinstance(args, dict):
            return json.dumps({"ok": False, "error": "arguments must be an object"})
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return json.dumps({"ok": False, "error": "query is required and must be a non-empty string"})
        profiles = args.get("profiles")
        if profiles is not None and not isinstance(profiles, (list, tuple, str)):
            return json.dumps({"ok": False, "error": "profiles must be a list of profile names"})
        if isinstance(profiles, str):
            profiles = [p.strip() for p in profiles.split(",") if p.strip()]
        aggregator = args.get("aggregator")
        if aggregator is not None and not isinstance(aggregator, str):
            return json.dumps({"ok": False, "error": "aggregator must be a profile name"})
        settings = load_settings(get_config)
        result = run_profile_moa(query, profiles=profiles, aggregator=aggregator, settings=settings, cwd=cwd)
        if result.get("ok"):
            out: dict[str, Any] = {
                "ok": True,
                "answer": result.get("answer"),
                "profiles": result.get("profiles"),
                "aggregator": result.get("aggregator"),
                "elapsed_s": result.get("elapsed_s"),
                "panel": result.get("panel"),
                "notes": result.get("notes") or [],
            }
            if _as_bool(args.get("include_worker_outputs"), False):
                out["worker_outputs"] = [
                    {
                        "profile": item.get("profile"),
                        "ok": item.get("ok"),
                        "answer": item.get("answer"),
                        "error": item.get("error"),
                        "elapsed_s": item.get("elapsed_s"),
                    }
                    for item in result.get("worker_results") or []
                ]
            return json.dumps(out, ensure_ascii=False)
        out = {
            "ok": False,
            "error": result.get("error"),
            "profiles": result.get("profiles"),
            "aggregator": result.get("aggregator"),
            "elapsed_s": result.get("elapsed_s"),
            "panel": result.get("panel"),
            "notes": result.get("notes") or [],
        }
        if _as_bool(args.get("include_worker_outputs"), False):
            out["worker_outputs"] = result.get("worker_results") or []
        return json.dumps(out, ensure_ascii=False)
    except Exception as exc:  # never raise out of a tool handler
        return json.dumps({"ok": False, "error": f"profile_moa failed: {exc}"}, ensure_ascii=False)


def handle_command(
    raw_args: str,
    get_config: Callable[[str, Any], Any] | None = None,
    cwd: str | None = None,
) -> str:
    try:
        settings = load_settings(get_config)
        available = discover_profiles()
        parsed = parse_command_args(raw_args or "")
        if parsed["mode"] == "help":
            return _help_text(available, settings)
        if parsed["mode"] == "error":
            return f"Profile MoA error: {parsed['error']}\n\n" + _help_text(available, settings)
        result = run_profile_moa(
            parsed["query"],
            profiles=parsed.get("profiles") or None,
            aggregator=parsed.get("aggregator"),
            settings=settings,
            available=available,
            cwd=cwd,
        )
        return format_command_result(result, show_workers=bool(parsed.get("show")))
    except Exception as exc:
        return f"Profile MoA error: {exc}"

import contextlib
import itertools
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from marestail import config as config_module
from marestail import hunks, nice, pipeline, prompts, ran_against, reported, runner, task_file
from marestail import route as dandelion
from marestail.config import Config
from marestail.perf import db as perf_db
from marestail.perf import hygiene as perf_hygiene
from marestail.perf import review as perf_review
from marestail.perf import samples as perf_samples
from marestail.perf import settings as perf_settings
from marestail.perf import trees as perf_trees
from marestail.perf.trees import Session, Tree
from marestail.pipeline import Judge, Worker, find
from marestail.report import Result
from marestail.route import Choice
from marestail.runner import JudgeProgress, Run
from tests.conftest import commit_all

CRITIC = Judge("critic", None, bounce_to="specifier")
PERF = Judge("perf", None, bounce_to="coder", writes=("perf/**",), pinned_bounce=True, optional=True)
COMPLETE_LINE = ran_against.finish("app", True)[0]
CODER = Worker("coder", None)
QA = Worker("qa", "qa")


def make_state(root: Path, raw: dict[str, Any] | None = None, **fields: Any) -> Run:
    base: dict[str, Any] = {"model": "m", "effort": "e", "agent": "claude", "retries": 1}
    return Run(config=Config(root=root, raw=raw or {}), task=root / "tasks" / "task.md", **{**base, **fields})


class Recorder:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if args and args[0] is None:
            raise TypeError("arg")
        self.calls.append(args + tuple(kwargs.items()))
        return self.replies.pop(0) if len(self.replies) > 1 else (self.replies[0] if self.replies else None)


def patch(monkeypatch: pytest.MonkeyPatch, target: object, name: str, *replies: Any) -> Recorder:
    recorder = Recorder(*replies)
    monkeypatch.setattr(target, name, recorder)
    return recorder


def test_pick_scope_focus_paths_enable_changed_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "resolve_focus", lambda config, paths: paths)
    monkeypatch.setattr(runner, "hook_focus", lambda config: set())
    config = Config(root=tmp_path, raw={})
    assert runner.pick_scope(config, None, ["src/a.py"]) == (True, False, {"src/a.py"}, False)
    none, _, empty, _ = runner.pick_scope(config, None, None)
    assert (none, empty) == (False, set())


def test_pick_scope_hyper_gates_the_diff_without_focus(tmp_path: Path) -> None:
    config = Config(root=tmp_path, raw={})
    assert runner.pick_scope(config, "hyper", None) == (True, False, set(), True)
    with pytest.raises(SystemExit, match="--focus cannot be combined with --scope hyper; hyper gates the diff and nothing else"):
        runner.pick_scope(config, "hyper", ["a.py"])
    with pytest.raises(SystemExit, match=r"--focus cannot be combined with --scope all$"):
        runner.pick_scope(config, "all", ["a.py"])


def test_share_scope_exports_hyper_with_empty_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARESTAIL_FOCUS", "stale")
    runner.share_scope(True, False, set(), True)
    assert (os.environ["MARESTAIL_SCOPE"], os.environ["MARESTAIL_FOCUS"]) == ("hyper", "")
    runner.share_scope(True, True, {"a"})
    assert os.environ["MARESTAIL_SCOPE"] == "hard"


def test_disabled_reads_the_enabled_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, ...]] = []

    def get(_self: Config, section: str, key: str, default: Any = None) -> bool:
        seen.append((section, key, default))
        return True

    monkeypatch.setattr(Config, "get", get)
    assert runner.disabled(make_state(tmp_path), PERF) is False
    assert seen == [(PERF.name, runner.ENABLED, True)]


def test_judge_round_passes_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    judged = patch(monkeypatch, runner, "run_judge", (runner.PASS, None, "ok"))
    assert runner.judge_round(state, CRITIC, runner.NO_BOUNCE, 0) == (True, runner.NO_BOUNCE)
    assert judged.calls == [(state, CRITIC)]


@pytest.mark.parametrize(
    ("fields", "flags", "hard_focus"),
    [
        ({}, "", None),
        ({"scope_changed": True, "focus": {"b.py", "a.py"}}, " --scope changed --focus a.py --focus b.py", None),
        ({"scope_changed": True, "focus": {"a.py"}, "hard": True}, " --scope hard --focus a.py", {"a.py"}),
        ({"scope_changed": True, "hyper": True}, " --scope hyper", None),
    ],
)
def test_run_scope_properties(tmp_path: Path, fields: dict[str, Any], flags: str, hard_focus: set[str] | None) -> None:
    state = make_state(tmp_path, **fields)
    assert state.gate_flags == flags
    assert state.hard_focus == hard_focus


def test_run_paths_and_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gates = patch(monkeypatch, runner, "run_gates", [Result(gate="g", ok=True, summary="s", seconds=0.0)])
    state = make_state(tmp_path, scope_changed=True, focus={"a.py"}, hard=True)
    assert state.task_name == "task"
    assert state.folder == tmp_path / ".marestail" / "runs" / "task"
    assert state.handoffs == tmp_path / ".marestail" / "handoffs" / "task"
    first = state.next_report("coder")
    first.write_text("x")
    assert (first.name, state.next_report("critic").name) == ("01-coder.md", "02-critic.md")
    assert state.gates("fast") == [Result(gate="g", ok=True, summary="s", seconds=0.0)]
    assert gates.calls == [("fast", True, None, {"a.py"}, True, False)]


def test_judge_progress_author_requested() -> None:
    progress = JudgeProgress(author_left=1)
    progress.author_requested()
    assert (progress.author_left, progress.feedback) == (0, runner.AUTHOR_AGAIN)
    progress.author_requested()
    assert (progress.author_left, progress.feedback) == (0, runner.AUTHOR_DONE)


def remember_nice(order: list[str], calls: list[Config]) -> Callable[[Config], None]:
    def apply(loaded: Config) -> None:
        order.append("nice")
        calls.append(loaded)
        nice.level(loaded)

    return apply


def remember_read(order: list[str], calls: list[Path]) -> Callable[[Path], task_file.TaskFile]:
    def read(path: Path) -> task_file.TaskFile:
        order.append("read")
        calls.append(path)
        return task_file.TaskFile(path.stem, path, (), None, "", False)

    return read


def recording_read(real: Callable[[Path], task_file.TaskFile], order: list[str], calls: list[Path]) -> Callable[[Path], task_file.TaskFile]:
    def read(path: Path) -> task_file.TaskFile:
        order.append("read")
        calls.append(path)
        return real(path)

    return read


def remember_pick(
    order: list[str], original: Callable[..., tuple[str | None, str | None, str | None]]
) -> Callable[..., tuple[str | None, str | None, str | None]]:
    def pick_model(loaded: Config, model: str | None, agent: str | None, effort: str | None) -> tuple[str | None, str | None, str | None]:
        order.append("pick_model")
        return original(loaded, model, agent, effort)

    return pick_model


@pytest.fixture
def pipeline_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setenv("MARESTAIL_SCOPE", "unset")
    monkeypatch.setenv("MARESTAIL_FOCUS", "unset")
    monkeypatch.delenv("MARESTAIL_TASK", raising=False)
    monkeypatch.delenv("MARESTAIL_NICE", raising=False)
    config = Config(root=tmp_path, raw={"agent": {"model": "cfg-model", "effort": "cfg-effort"}})
    seen_load: list[Path] = []
    order: list[str] = []
    nice_calls: list[Config] = []

    def load(start: Path) -> Config:
        seen_load.append(start)
        return config

    monkeypatch.setattr(config_module, "load", load)
    seen: dict[str, Any] = {
        "require": patch(monkeypatch, dandelion, "require"),
        "start": patch(monkeypatch, perf_trees, "record_start"),
        "resolve": patch(monkeypatch, runner, "resolve_focus", {"src/a.py"}),
        "hook": patch(monkeypatch, runner, "hook_focus", {"src/hook.py"}),
        "real_apply": nice.apply,
    }
    read_calls: list[Path] = []
    real_read = task_file.read
    monkeypatch.setattr(nice, "apply", remember_nice(order, nice_calls))
    monkeypatch.setattr(task_file, "read", remember_read(order, read_calls))
    monkeypatch.setattr(runner, "pick_model", remember_pick(order, runner.pick_model))

    def steps(state: Run, window: list[Any], auto: bool) -> int:
        seen["state"], seen["window"], seen["auto"] = state, window, auto
        state.perf_changes = seen.get("changes", "")
        return 7

    monkeypatch.setattr(runner, "run_steps", steps)
    seen["load"] = seen_load
    seen["config"] = config
    seen["nice"] = nice_calls
    seen["order"] = order
    seen["read"] = read_calls
    seen["real_read"] = real_read
    return seen


def test_run_pipeline_uses_config_defaults(pipeline_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    pipeline_env["changes"] = "perf changes"
    assert runner.run_pipeline(Path("t.md"), "coder", "cleaner", True, None, 2) == 7
    state = pipeline_env["state"]
    assert (state.model, state.effort, state.route, state.agent, state.retries) == ("cfg-model", "cfg-effort", None, None, 2)
    assert (state.scope_changed, state.hard, state.focus) == (False, False, set())
    assert state.task == Path("t.md").resolve()
    assert [step.name for step in pipeline_env["window"]] == ["coder", "cleaner"]
    assert pipeline_env["auto"] is True
    assert pipeline_env["start"].calls == [(state.config, "t")]
    assert pipeline_env["load"] == [Path.cwd()]
    assert os.environ["MARESTAIL_SCOPE"] == "unset"
    assert os.environ["MARESTAIL_TASK"] == "t"
    assert capsys.readouterr().out == "\nperf changes\n"


def test_run_pipeline_routes_and_scopes(pipeline_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    runner.run_pipeline(Path("t.md"), None, None, False, "dandelion/route", 0, scope="changed", focus=[" ", "src/a.py"])
    state = pipeline_env["state"]
    assert (state.model, state.effort, state.route) == (None, None, "dandelion/route")
    assert pipeline_env["require"].calls == [()]
    assert pipeline_env["resolve"].calls[0][0] is pipeline_env["config"]
    assert pipeline_env["resolve"].calls[0][1] == {"src/a.py"}
    assert pipeline_env["hook"].calls[0][0] is pipeline_env["config"]
    assert (state.scope_changed, state.hard, state.focus) == (True, False, {"src/a.py", "src/hook.py"})
    assert os.environ["MARESTAIL_SCOPE"] == "changed"
    assert os.environ["MARESTAIL_FOCUS"] == os.pathsep.join(["src/a.py", "src/hook.py"])
    assert capsys.readouterr().out == "\n"


def test_run_pipeline_puts_the_visual_judge_after_the_hardener_only_with_a_visual_section(pipeline_env: dict[str, Any]) -> None:
    runner.run_pipeline(Path("t.md"), "hardener", "qa", True, None, 0)
    assert [step.name for step in pipeline_env["window"]] == ["hardener", "qa"]
    pipeline_env["config"].raw["visual"] = {}
    runner.run_pipeline(Path("t.md"), "hardener", "qa", True, None, 0)
    assert [step.name for step in pipeline_env["window"]] == ["hardener", "visual", "qa"]


def test_run_pipeline_keeps_the_agent(pipeline_env: dict[str, Any]) -> None:
    runner.run_pipeline(Path("t.md"), None, None, True, "opus", 3, agent="claude")
    assert pipeline_env["state"].agent == "claude"
    assert pipeline_env["state"].retries == 3


def test_run_pipeline_hard_scope_and_explicit_effort(pipeline_env: dict[str, Any]) -> None:
    runner.run_pipeline(Path("t.md"), None, None, False, "opus", 0, effort="low", scope="hard")
    state = pipeline_env["state"]
    assert (state.model, state.effort, state.hard, state.scope_changed) == ("opus", "low", True, True)
    assert os.environ["MARESTAIL_SCOPE"] == "hard"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"model": "dandelion/route", "agent": "grok"},
            "--model dandelion/route picks the backend and effort before every session; drop --agent and --effort",
        ),
        (
            {"model": "dandelion/route-best", "effort": "high"},
            "--model dandelion/route-best picks the backend and effort before every session; drop --agent and --effort",
        ),
        ({"model": "x", "scope": "all", "focus": ["a.py"]}, "--focus cannot be combined with --scope all"),
        (
            {"model": "x", "scope": "hard"},
            "--scope hard needs at least one focus path: pass --focus or set [focus] paths in marestail.toml",
        ),
    ],
)
def test_run_pipeline_rejects_bad_flags(
    pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], message: str
) -> None:
    patch(monkeypatch, runner, "resolve_focus", set())
    patch(monkeypatch, runner, "hook_focus", set())
    arguments = {"task": Path("t.md"), "start": None, "stop": None, "auto": True, "retries": 1, **kwargs}
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(**arguments)
    assert str(raised.value) == message


def test_run_pipeline_all_scope_without_focus(pipeline_env: dict[str, Any]) -> None:
    runner.run_pipeline(Path("t.md"), None, None, True, "x", 1, scope="all", focus=[])
    assert pipeline_env["state"].scope_changed is False


def test_run_pipeline_applies_nice_once_before_pick_model(pipeline_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    assert runner.run_pipeline(Path("t.md"), "coder", "coder", True, None, 1) == 7
    assert pipeline_env["nice"] == [pipeline_env["config"]]
    assert pipeline_env["order"] == ["nice", "read", "pick_model"]
    assert pipeline_env["read"] == [Path("t.md")]
    captured = capsys.readouterr()
    assert "oom_score_adj" not in captured.out
    assert "ionice" not in captured.out
    assert "setpriority" not in captured.out


def test_run_pipeline_nice_follows_config_and_environment(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline_env["config"].raw["run"] = {"nice": 5}
    assert runner.run_pipeline(Path("t.md"), None, None, True, None, 1) == 7
    assert nice.level(pipeline_env["config"]) == 5
    monkeypatch.setenv("MARESTAIL_NICE", "7")
    pipeline_env["config"].raw["run"] = {"nice": 19}
    assert runner.run_pipeline(Path("t.md"), None, None, True, None, 1) == 7
    assert nice.level(pipeline_env["config"]) == 7
    monkeypatch.setenv("MARESTAIL_NICE", "0")
    assert runner.run_pipeline(Path("t.md"), None, None, True, None, 1) == 7
    assert nice.level(pipeline_env["config"]) is None
    monkeypatch.setenv("MARESTAIL_NICE", "")
    assert runner.run_pipeline(Path("t.md"), None, None, True, None, 1) == 7
    assert nice.level(pipeline_env["config"]) is None
    assert pipeline_env["nice"][-1] is pipeline_env["config"]
    assert pipeline_env["order"][0] == "nice"


@pytest.mark.parametrize(
    ("env", "raw", "message"),
    [
        ("high", {}, "nice must be an integer 0-19, got 'high'"),
        ("1.5", {}, "nice must be an integer 0-19, got '1.5'"),
        ("-4", {}, "nice must be an integer 0-19, got -4"),
        ("true", {}, "nice must be an integer 0-19, got 'true'"),
        ("false", {}, "nice must be an integer 0-19, got 'false'"),
        (None, {"run": {"nice": -1}}, "nice must be an integer 0-19, got -1"),
        (None, {"run": {"nice": 1.5}}, "nice must be an integer 0-19, got 1.5"),
        (None, {"run": {"nice": "high"}}, "nice must be an integer 0-19, got 'high'"),
    ],
)
def test_run_pipeline_raises_a_bad_nice_before_steps(
    pipeline_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: str | None,
    raw: dict[str, Any],
    message: str,
) -> None:
    if env is not None:
        monkeypatch.setenv("MARESTAIL_NICE", env)
    pipeline_env["config"].raw.update(raw)
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), "critic", "critic", True, None, 1)
    assert str(raised.value) == message
    assert pipeline_env["order"] == ["nice"]
    assert "state" not in pipeline_env
    assert capsys.readouterr().out == ""


def test_run_pipeline_raises_a_bad_nice_before_a_bad_model(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARESTAIL_NICE", "high")
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), None, None, True, "dandelion/route", 1, agent="grok")
    assert str(raised.value) == "nice must be an integer 0-19, got 'high'"
    assert "drop --agent" not in str(raised.value)
    assert pipeline_env["order"] == ["nice"]
    assert "state" not in pipeline_env


def test_run_pipeline_reports_a_bad_model_when_nice_is_valid(pipeline_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), None, None, True, "dandelion/route", 1, agent="grok")
    assert str(raised.value) == ("--model dandelion/route picks the backend and effort before every session; drop --agent and --effort")
    assert pipeline_env["order"] == ["nice", "read", "pick_model"]
    assert "state" not in pipeline_env
    assert capsys.readouterr().out == ""


def test_run_pipeline_stops_on_a_broken_task_before_the_model(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    problems = [
        "unknown front matter key 'depend'; allowed keys are depends and stack",
        "front matter has no depends; write depends = [] for a task with no dependencies",
    ]

    def read(path: Path) -> task_file.TaskFile:
        pipeline_env["order"].append("read")
        pipeline_env["read"].append(path)
        raise task_file.TaskFileError(problems)

    monkeypatch.setattr(task_file, "read", read)
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), "critic", "critic", True, None, 1)
    assert str(raised.value) == "\n".join(f"t.md: {problem}" for problem in problems)
    assert not str(raised.value).endswith("\n")
    assert pipeline_env["order"] == ["nice", "read"]
    assert pipeline_env["read"] == [Path("t.md")]
    assert "state" not in pipeline_env


def test_run_pipeline_accepts_a_valid_block_without_its_dependency(
    pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(task_file, "read", recording_read(pipeline_env["real_read"], pipeline_env["order"], calls))
    plain = tmp_path / "t.md"
    absent = tmp_path / "019-absent.md"
    plain.write_text("# Add one\n")
    absent.write_text('+++\ndepends = ["099-missing"]\nstack = false\n+++\n# Absent\n')
    assert runner.run_pipeline(plain, "critic", "critic", True, None, 1) == 7
    assert runner.run_pipeline(absent, "critic", "critic", True, None, 1) == 7
    assert calls == [plain, absent]
    assert pipeline_env["order"] == ["nice", "read", "pick_model", "nice", "read", "pick_model"]
    assert pipeline_env["state"].task_name == "019-absent"
    assert "does not exist" not in capsys.readouterr().out
    assert not (tmp_path / "099-missing.md").exists()


def test_run_pipeline_lets_a_missing_task_raise(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_file, "read", pipeline_env["real_read"])
    with pytest.raises(FileNotFoundError) as raised:
        runner.run_pipeline(Path("tasks/missing.md"), "critic", "critic", True, None, 1)
    assert "tasks/missing.md" in str(raised.value)
    assert pipeline_env["order"] == ["nice"]
    assert "state" not in pipeline_env


def ionice_exits(real: Any) -> Any:
    def run(cmd: list[str] | tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
        if cmd and cmd[0] == "ionice":
            return subprocess.CompletedProcess(cmd, 3, "", "")
        return real(cmd, *args, **kwargs)

    return run


def test_run_pipeline_finishes_when_ionice_exits_nonzero(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    root = pipeline_env["config"].root
    monkeypatch.setattr(os, "setpriority", lambda *args, **kwargs: None)
    monkeypatch.setattr(subprocess, "run", ionice_exits(subprocess.run))
    monkeypatch.setattr(nice, "_score_path", lambda: root / "oom_score_adj")
    monkeypatch.setattr(nice, "apply", pipeline_env["real_apply"])
    assert runner.run_pipeline(Path("t.md"), "coder", "coder", True, None, 1) == 7
    assert (root / "oom_score_adj").read_bytes() == b"500"


def test_run_pipeline_missing_toml_raises_before_nice(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    calls: list[Config] = []
    monkeypatch.setattr(nice, "apply", lambda config: calls.append(config))
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), "critic", "critic", True, None, 1)
    assert str(raised.value) == f"no marestail.toml found above {tmp_path.resolve()}"
    assert calls == []


@pytest.fixture
def steps_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Recorder]:
    return {
        "archive": patch(monkeypatch, runner, "archive_handoffs"),
        "approve": patch(monkeypatch, runner, "approve", False),
    }


def test_run_steps_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_env: dict[str, Recorder], capsys: Any) -> None:
    run_step = patch(monkeypatch, runner, "run_step", True)
    state = make_state(tmp_path)
    assert runner.run_steps(state, [find("specifier"), find("critic"), find("coder")], True) == 0
    assert [call[1].name for call in run_step.calls] == ["specifier", "critic", "coder"]
    assert [call[0] for call in run_step.calls] == [state, state, state]
    assert steps_env["archive"].calls == [(state,)]
    assert steps_env["approve"].calls == []
    assert capsys.readouterr().out == "pipeline complete\n"


def test_run_steps_stops_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_env: dict[str, Recorder], capsys: Any) -> None:
    patch(monkeypatch, runner, "run_step", True, False)
    assert runner.run_steps(make_state(tmp_path), [find("specifier"), find("coder"), find("qa")], True) == 1
    assert steps_env["archive"].calls == []
    assert capsys.readouterr().out == "pipeline stopped at coder\n"


def test_run_steps_pauses_for_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_env: dict[str, Recorder]) -> None:
    patch(monkeypatch, runner, "run_step", True)
    state = make_state(tmp_path)
    assert runner.run_steps(state, [find("specifier"), find("critic"), find("coder")], False) == 1
    assert steps_env["approve"].calls == [(state,)]
    steps_env["approve"].replies = [True]
    assert runner.run_steps(state, [find("critic"), find("coder")], False) == 0


def test_run_step_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = patch(monkeypatch, runner, "run_worker", False)
    state = make_state(tmp_path)
    assert runner.run_step(state, CODER) is False
    assert worker.calls == [(state, CODER, "")]


def test_run_named_worker_routes_qa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    qa = patch(monkeypatch, runner, "run_qa", True)
    worker = patch(monkeypatch, runner, "run_worker", True)
    state = make_state(tmp_path)
    assert runner.run_named_worker(state, cast(Worker, find("qa"))) is True
    assert qa.calls == [(state, find("qa"))]
    assert worker.calls == []
    assert runner.run_named_worker(state, CODER) is True
    assert worker.calls == [(state, CODER, "")]


def test_parse_ran_against_exact_lines() -> None:
    assert ran_against.parse("ran-against: app\n") == "app"
    assert ran_against.parse("note\nran-against: harness\n") == "harness"
    assert ran_against.parse("ran-against: nothing") == "nothing"
    assert ran_against.parse("We ran-against: app on a harness.\n") is None
    assert ran_against.parse("ran-against: app elsewhere\n") is None
    assert ran_against.parse("") is None


def test_latest_qa_text_and_read(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    assert runner.latest_qa_text(state) == ""
    handoffs = state.handoffs
    handoffs.mkdir(parents=True)
    (handoffs / "01-qa.md").write_text("old\n")
    (handoffs / "02-qa.md").write_text("ran-against: harness\n")
    assert runner.latest_qa_text(state) == "ran-against: harness\n"
    assert runner.read_qa_ran_against(state) == "harness"


def test_completion_reason_is_the_printed_line(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    state.ran_against = "harness"
    state.ending_line = "kept from the printed line"
    steps = [find("qa")]
    assert runner.completion_reason(0, state, steps) is None
    assert runner.completion_reason(3, state, steps) == "kept from the printed line"
    assert runner.completion_reason(-1, state, steps) == "kept from the printed line"
    state.ending_line = "pipeline complete"
    assert runner.completion_reason(1, state, steps) == "pipeline complete"
    assert runner.completion_reason(3, state) == "pipeline complete"
    assert runner.completion_reason(0, state) is None
    assert runner.completion_reason(3, state, None) == "pipeline complete"
    assert runner.completion_reason(3, state, steps) != ran_against.finish("harness", True)[0]


def test_qa_ending_and_not_verified(capsys: Any) -> None:
    harness_line, harness_code = ran_against.finish("harness", True)
    nothing_line, nothing_code = ran_against.finish("nothing", True)
    assert runner.qa_ending("app") == 0
    assert capsys.readouterr().out == f"{COMPLETE_LINE}\n"
    assert runner.qa_ending("harness") == harness_code
    assert capsys.readouterr().out == harness_line + "\n"
    assert runner.qa_ending("nothing") == nothing_code
    assert capsys.readouterr().out == nothing_line + "\n"
    assert "a harness" in harness_line
    assert runner.say_complete() == 0
    assert capsys.readouterr().out == f"{COMPLETE_LINE}\n"


def test_includes_qa_and_ending_for(tmp_path: Path, capsys: Any) -> None:
    assert runner.includes_qa([find("coder")]) is False
    assert runner.includes_qa([find("qa")]) is True
    state = make_state(tmp_path)
    assert state.ending_line == ""
    assert runner.ending_for(state, [find("coder")]) == 0
    assert state.ending_line == COMPLETE_LINE
    assert capsys.readouterr().out == f"{COMPLETE_LINE}\n"
    state.ran_against = "harness"
    assert runner.ending_for(state, [find("qa")]) == 3
    assert ran_against.NOTE in capsys.readouterr().out
    state.ran_against = None
    assert runner.ending_for(state, [find("qa")]) == 3


def test_complete_pipeline_archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    archive = patch(monkeypatch, runner, "archive_handoffs")
    state = make_state(tmp_path)
    assert runner.complete_pipeline(state, [find("coder")]) == 0
    assert archive.calls == [(state,)]
    assert capsys.readouterr().out == f"{COMPLETE_LINE}\n"


def test_settle_and_retry_ran_against(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    assert runner.settle_ran_against(state, QA, "app") is True
    assert state.ran_against == "app"
    worker = patch(monkeypatch, runner, "run_worker", True)
    patch(monkeypatch, runner, "read_qa_ran_against", None)
    state.ran_against = cast(str | None, None)
    assert runner.settle_ran_against(state, QA, None) is True
    assert state.ran_against == "nothing"
    assert worker.calls[0] == (state, QA, runner.MISSING_RAN_AGAINST)
    worker.replies = [False]
    assert runner.retry_qa_ran_against(state, QA) is False
    assert worker.calls[1] == (state, QA, runner.MISSING_RAN_AGAINST)


def test_retry_honours_second_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    worker = patch(monkeypatch, runner, "run_worker", True)
    patch(monkeypatch, runner, "read_qa_ran_against", "harness")
    assert runner.retry_qa_ran_against(state, QA) is True
    assert state.ran_against == "harness"
    assert worker.calls[0] == (state, QA, runner.MISSING_RAN_AGAINST)


def test_run_qa_success_and_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    patch(monkeypatch, runner, "run_worker", False)
    assert runner.run_qa(state, QA) is False
    worker = patch(monkeypatch, runner, "run_worker", True)
    settle = patch(monkeypatch, runner, "settle_ran_against", True)
    patch(monkeypatch, runner, "read_qa_ran_against", "app")
    assert runner.run_qa(state, QA) is True
    assert worker.calls[0] == (state, QA, "")
    assert settle.calls[0] == (state, QA, "app")


def test_run_steps_qa_ending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps_env: dict[str, Recorder], capsys: Any) -> None:
    patch(monkeypatch, runner, "run_step", True)
    state = make_state(tmp_path, ran_against="app")
    assert runner.run_steps(state, [find("qa")], True) == 0
    assert capsys.readouterr().out == f"{COMPLETE_LINE}\n"
    state.ran_against = "harness"
    assert runner.run_steps(state, [find("qa")], True) == 3
    assert ran_against.NOTE in capsys.readouterr().out


def write_rulebook_file(folder: Path, markdown: bool) -> None:
    folder.mkdir()
    name = "g.md" if markdown else "g.txt"
    (folder / name).write_text("g")


@pytest.mark.parametrize(
    ("judge", "raw", "markdown", "expected"),
    [
        (PERF, {"perf": {"enabled": False}}, False, "perf disabled in marestail.toml; skipping\n"),
        (PERF, {"perf": {}}, False, ""),
        (PERF, {"perf": {"enabled": True}}, False, ""),
        (PERF, {}, False, ""),
        (CRITIC, {"critic": {"enabled": False}}, False, ""),
        (find("practices"), {}, False, "practices: no guidance files; skipping\n"),
        (find("practices"), {}, True, ""),
        (find("design"), {}, False, "design: no pattern rulebooks; skipping\n"),
        (find("design"), {"design": {"enabled": False}}, False, "design disabled in marestail.toml; skipping\n"),
        (find("design"), {"design": {"enabled": False}}, True, "design disabled in marestail.toml; skipping\n"),
        (find("design"), {"design": {"enabled": True}}, True, ""),
    ],
)
def test_run_step_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, judge: Any, raw: dict[str, Any], markdown: bool, expected: str
) -> None:
    loop = patch(monkeypatch, runner, "run_judge_loop", "looped")
    write_rulebook_file(tmp_path / "guidance", markdown)
    write_rulebook_file(tmp_path / "guidance" / "patterns", markdown)
    state = make_state(tmp_path, raw=raw)
    outcome = runner.run_step(state, judge)
    assert capsys.readouterr().out == expected
    assert outcome == (True if expected else "looped")
    assert loop.calls == ([] if expected else [(state, judge)])


def test_design_skips_when_only_top_guidance_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    loop = patch(monkeypatch, runner, "run_judge_loop", "looped")
    write_rulebook_file(tmp_path / "guidance", True)
    state = make_state(tmp_path)
    step = cast(Judge, find("design"))
    outcome = runner.run_step(state, step)
    assert capsys.readouterr().out == "design: no pattern rulebooks; skipping\n"
    assert outcome is True
    assert loop.calls == []


def test_design_runs_when_only_patterns_guidance_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    loop = patch(monkeypatch, runner, "run_judge_loop", True)
    (tmp_path / "guidance" / "patterns").mkdir(parents=True)
    (tmp_path / "guidance" / "patterns" / "ts.md").write_text("ts")
    state = make_state(tmp_path)
    step = cast(Judge, find("design"))
    assert runner.run_step(state, step) is True
    assert capsys.readouterr().out == ""
    assert loop.calls == [(state, step)]


def test_design_bounces_to_the_architect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("PASS", None, "ok"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    state = make_state(tmp_path)
    assert runner.run_judge_loop(state, cast(Judge, find("design"))) is True
    assert worker.calls == [(state, find("architect"), "1. a")]


def test_design_loop_stops_on_repeated_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1.  same\nnote a"), ("BOUNCE", None, " 1. same \nnote b"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    state = make_state(tmp_path)
    assert runner.run_judge_loop(state, cast(Judge, find("design"))) is False
    assert worker.calls == [(state, find("architect"), "1.  same\nnote a")]
    assert capsys.readouterr().out == "design repeated the same findings twice; the worker is not making progress, stopping for a human\n"


def test_judge_loop_passes_after_rework(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", "coder", "1. a"), ("BOUNCE", None, "1. b"), ("PASS", None, "ok"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    patch(monkeypatch, runner, "head", "tree-1", "tree-2")
    trees = patch(monkeypatch, runner, "same_tree", False)
    state = make_state(tmp_path)
    assert runner.run_judge_loop(state, CRITIC) is True
    assert worker.calls == [(state, find("coder"), "1. a"), (state, find("specifier"), "1. b")]
    assert trees.calls == [(state.config, "", "tree-1"), (state.config, "tree-1", "tree-2")]


def test_judge_loop_stops_on_repeated_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1.  same\nnote a"), ("BOUNCE", None, " 1. same \nnote b"))
    patch(monkeypatch, runner, "run_worker", True)
    assert runner.run_judge_loop(make_state(tmp_path), CRITIC) is False
    assert capsys.readouterr().out == ("critic repeated the same findings twice; the worker is not making progress, stopping for a human\n")


def test_judge_loop_stops_after_bounce_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("BOUNCE", None, "1. b"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    judge = Judge("hardener", None, bounce_to="coder", bounces=1)
    assert runner.run_judge_loop(make_state(tmp_path), judge) is False
    assert len(worker.calls) == 1
    assert capsys.readouterr().out == "hardener still bouncing after 1 rounds; stopping for a human\n"


def test_judge_loop_stops_after_max_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    rounds = patch(monkeypatch, runner, "judge_round", (None, "x"))
    assert runner.run_judge_loop(state, CRITIC) is False
    assert len(rounds.calls) == 1000
    assert rounds.calls[0] == (state, CRITIC, runner.NO_BOUNCE, 0)
    assert rounds.calls[1] == (state, CRITIC, "x", 1)
    assert rounds.calls[-1] == (state, CRITIC, "x", 999)


def test_author_round_pins_config_session_and_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    session = Session(task="task")
    note = tmp_path / "note.md"
    note.write_text("n")
    benches = patch(monkeypatch, perf_review, "bench_scripts", ["perf/b.py"])
    section = patch(monkeypatch, perf_trees, "prompt_section", "trees")
    heads = patch(monkeypatch, runner, "head", "abc")
    invoke = patch(monkeypatch, runner, "invoke")
    discard = patch(monkeypatch, runner, "discard_edits")
    stage = patch(monkeypatch, runner, "stage_writes")
    recorded = patch(monkeypatch, runner, "record_staged")
    restore = patch(monkeypatch, runner, "restore_files")
    ignored = patch(monkeypatch, runner, "drop_ignored_since", ["x"])
    prints = patch(monkeypatch, runner, "fingerprints", {"perf/b.py": "1"}, {"perf/b.py": "2"})
    prompt = patch(monkeypatch, prompts, "perf_author_prompt", "PROMPT")
    patch(monkeypatch, runner, "agent_label", "claude")
    assert runner.author_round(state, PERF, session, note, "fb") is True
    assert benches.calls == [(state.config,), (state.config,)]
    assert section.calls == [(state.config, session)]
    assert heads.calls == [(state.config,)]
    assert prompt.calls == [(state.config, state.task, state.task_name, "trees", note, "fb")]
    assert invoke.calls == [(state, "note", "PROMPT")]
    assert discard.calls == [(state.config, ("keep", note), ("writes", PERF.writes))]
    assert stage.calls == [(state.config, PERF.writes)]
    assert recorded.calls == [(state.config, "note benches", "perf", "claude")]
    assert ignored.calls == [(state.config, "abc")]
    assert restore.calls == [(state.config, ["x"])]
    assert prints.calls == [(state.config, ["perf/b.py"]), (state.config, ["perf/b.py"])]


@pytest.mark.parametrize(("target", "worked", "calls"), [("critic", True, 0), (None, False, 1)])
def test_judge_loop_stops_when_rework_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str | None, worked: bool, calls: int
) -> None:
    judged = patch(monkeypatch, runner, "run_judge", ("BOUNCE", target, "1. a"))
    worker = patch(monkeypatch, runner, "run_worker", worked)
    assert runner.run_judge_loop(make_state(tmp_path), CRITIC) is False
    assert len(worker.calls) == calls
    assert len(judged.calls) == 1


def commit_file(root: Path, path: str, text: str) -> str:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    commit_all(root, path)
    return runner.head(Config(root=root, raw={}))


def reworking(root: Path, path: str) -> Callable[..., bool]:
    def rework(*_args: Any) -> bool:
        commit_file(root, path, f"{path} {time.monotonic_ns()}\n")
        return True

    return rework


def test_judge_loop_stops_when_the_worker_changed_nothing_outside_marestail(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    commit_file(git_repo, "src/a.py", "x = 1\n")
    judged = patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("BOUNCE", None, "1. reworded a"), ("PASS", None, "ok"))
    monkeypatch.setattr(runner, "run_worker", reworking(git_repo, ".marestail/handoffs/t/02-coder.md"))
    state = make_state(git_repo)
    hardener = Judge("hardener", "full", bounce_to="coder")
    reason = "hardener bounced the same tree twice; coder changed nothing in between, stopping for a human"
    assert runner.run_judge_loop(state, hardener) is False
    assert len(judged.calls) == 2
    assert state.stop_reason == reason
    assert capsys.readouterr().out == reason + "\n"


def test_judge_loop_names_the_worker_the_last_bounce_went_to(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_file(git_repo, "src/a.py", "x = 1\n")
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", "specifier", "1. a"), ("BOUNCE", "coder", "1. b"))
    patch(monkeypatch, runner, "run_worker", True)
    state = make_state(git_repo)
    assert runner.run_judge_loop(state, Judge("hardener", "full", bounce_to="coder")) is False
    assert state.stop_reason == "hardener bounced the same tree twice; specifier changed nothing in between, stopping for a human"


def test_judge_loop_goes_on_while_the_worker_changes_the_tree(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_file(git_repo, "src/a.py", "x = 1\n")
    judged = patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("BOUNCE", None, "1. b"), ("PASS", None, "ok"))
    monkeypatch.setattr(runner, "run_worker", reworking(git_repo, "src/a.py"))
    state = make_state(git_repo)
    assert runner.run_judge_loop(state, Judge("hardener", "full", bounce_to="coder")) is True
    assert len(judged.calls) == 3
    assert state.stop_reason is None


def test_judge_loop_passes_after_a_rework_that_changed_nothing(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_file(git_repo, "src/a.py", "x = 1\n")
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("PASS", None, "ok"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    state = make_state(git_repo)
    assert runner.run_judge_loop(state, Judge("hardener", "full", bounce_to="coder")) is True
    assert len(worker.calls) == 1


@pytest.mark.parametrize(
    ("findings", "expected"),
    [("1.  a", "hardener repeated the same findings twice"), ("1. b", "hardener still bouncing after 1 rounds")],
)
def test_stall_reason_keeps_the_older_rules_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, findings: str, expected: str) -> None:
    trees = patch(monkeypatch, runner, "same_tree", True)
    judge = Judge("hardener", "full", bounce_to="coder", bounces=1)
    previous, current = runner.Bounced("1. a", "t1", "coder", "s"), runner.Bounced(findings, "t1", "coder", "s")
    assert runner.stall_reason(Config(root=tmp_path, raw={}), judge, previous, current, 1).startswith(expected)
    assert trees.calls == []


def hidden_spec_rework(root: Path, spec: str, texts: list[str]) -> Callable[..., bool]:
    def rework(*_args: Any) -> bool:
        (root / spec).write_text(texts.pop(0))
        commit_file(root, ".marestail/handoffs/task/02-specifier.md", f"handoff {time.monotonic_ns()}\n")
        return True

    return rework


def hide_specs_from_git(root: Path, spec: str) -> None:
    commit_file(root, "src/a.py", "x = 1\n")
    (root / ".git" / "info" / "exclude").write_text("features/\nqa/\n")
    (root / spec).parent.mkdir()
    (root / spec).write_text("first\n")


@pytest.mark.parametrize("spec", ["features/task.feature", "qa/task.md"])
def test_judge_loop_goes_on_when_the_rework_rewrote_a_spec_file_git_does_not_see(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, spec: str
) -> None:
    hide_specs_from_git(git_repo, spec)
    judged = patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("BOUNCE", None, "1. b"), ("PASS", None, "ok"))
    monkeypatch.setattr(runner, "run_worker", hidden_spec_rework(git_repo, spec, ["second\n", "third\n"]))
    state = make_state(git_repo)
    before = runner.head(state.config)
    assert runner.run_judge_loop(state, Judge("critic", "full", bounce_to="specifier")) is True
    assert len(judged.calls) == 3
    assert state.stop_reason is None
    assert runner.same_tree(state.config, before, runner.head(state.config)) is True


@pytest.mark.parametrize("spec", ["features/task.feature", "qa/task.md"])
def test_judge_loop_stops_when_the_rework_left_a_spec_file_git_does_not_see_as_it_was(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, spec: str
) -> None:
    hide_specs_from_git(git_repo, spec)
    judged = patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("BOUNCE", None, "1. b"), ("PASS", None, "ok"))
    monkeypatch.setattr(runner, "run_worker", hidden_spec_rework(git_repo, spec, ["first\n"]))
    state = make_state(git_repo)
    assert runner.run_judge_loop(state, Judge("critic", "full", bounce_to="specifier")) is False
    assert len(judged.calls) == 2
    assert state.stop_reason == "critic bounced the same tree twice; specifier changed nothing in between, stopping for a human"


def test_unchanged_reason_needs_the_same_tree_and_the_same_spec_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trees = patch(monkeypatch, runner, "same_tree", True)
    config, judge = Config(root=tmp_path, raw={}), Judge("critic", "full", bounce_to="specifier")
    previous = runner.Bounced("1. a", "t1", "specifier", "old")
    assert runner.unchanged_reason(config, judge, previous, runner.Bounced("1. b", "t1", "specifier", "new")) == ""
    reason = "critic bounced the same tree twice; specifier changed nothing in between, stopping for a human"
    assert runner.unchanged_reason(config, judge, previous, runner.Bounced("1. b", "t2", "specifier", "old")) == reason
    assert trees.calls == [(config, "t1", "t1"), (config, "t1", "t2")]


def test_same_tree_ignores_marestail_and_compares_everything_else(git_repo: Path) -> None:
    config = Config(root=git_repo, raw={})
    first = commit_file(git_repo, "src/a.py", "x = 1\n")
    handoff = commit_file(git_repo, ".marestail/handoffs/t/01-coder.md", "done\n")
    nested = commit_file(git_repo, "src/.marestail/kept.md", "kept\n")
    assert runner.same_tree(config, first, handoff) is True
    assert runner.same_tree(config, first, first) is True
    assert runner.same_tree(config, handoff, nested) is False
    assert runner.same_tree(config, "", first) is False
    assert runner.same_tree(config, "not-a-commit", first) is False


def test_same_tree_from_a_subfolder_root_still_sees_the_whole_repo(git_repo: Path) -> None:
    first = commit_file(git_repo, "app/src/a.py", "x = 1\n")
    outside = commit_file(git_repo, "lib/b.py", "y = 1\n")
    handoff = commit_file(git_repo, "app/.marestail/handoffs/t/01-coder.md", "done\n")
    config = Config(root=git_repo / "app", raw={})
    assert runner.same_tree(config, first, outside) is False
    assert runner.same_tree(config, outside, handoff) is True


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [("", "", False), ("1. a", "1.   a\nprose", True), ("1. a", "1. b", False), ("text", "other", True)],
)
def test_same_findings(previous: str, current: str, expected: bool) -> None:
    assert runner.same_findings(previous, current) is expected


def test_normalise_findings() -> None:
    assert runner.normalise_findings("  1.  a \t b\nnot\n2.x\n- 3. c") == ["1. a b", "2.x"]


def test_attempts() -> None:
    assert list(runner.attempts(1)) == [1]
    assert list(runner.attempts(2)) == [1, 2]
    assert list(itertools.islice(runner.attempts(0), 4)) == [1, 2, 3, 4]
    assert list(itertools.islice(runner.attempts(-1), 2)) == [1, 2]
    assert runner.attempt_limit(0) == runner.ATTEMPT_CAP
    assert runner.attempt_limit(-1) == runner.ATTEMPT_CAP
    assert runner.attempt_limit(3) == 3
    assert list(runner.attempts(0))[-1] == runner.ATTEMPT_CAP
    assert len(list(runner.attempts(0))) == runner.ATTEMPT_CAP


def test_attempts_shown() -> None:
    assert runner.attempts_shown(0) == "unlimited"
    assert runner.attempts_shown(-1) == "unlimited"
    assert runner.attempts_shown(1) == "1"
    assert runner.attempts_shown(2) == "2"


def test_runner_constants() -> None:
    assert runner.labels_of(None) == set()
    assert runner.labels_of({"a"}) == {"a"}


def test_renamed_path_keeps_plain_and_splits_on_arrow() -> None:
    assert runner.renamed_path("src/a.py") == "src/a.py"
    assert runner.renamed_path("old.py -> new.py") == "new.py"
    assert runner.renamed_path("a -> b -> c") == "b -> c"
    assert runner.renamed_path(" -> dest") == "dest"


def test_after_marker_and_until_heading() -> None:
    assert runner.after_marker("pre## Config change\nbody\n## Next\n", runner.CONFIG_CHANGE) == "\nbody\n## Next\n"
    assert runner.after_marker("nope", runner.CONFIG_CHANGE) == "nope"
    assert runner.until_heading("body\n## Next\nrest") == "body"
    assert runner.until_heading("only") == "only"
    assert runner.until_heading("\n## First\nrest") == ""
    assert runner.until_heading("a\n## One\nmid\n## Two\nend") == "a"


@pytest.mark.parametrize(
    ("problems", "shape"),
    [("3 errors in 1.5s", "# errors in #s"), ("  a\n\n b ", "a b"), ("v2.10.3", "v#.#")],
)
def test_problem_shape(problems: str, shape: str) -> None:
    assert runner.problem_shape(problems) == shape


@pytest.fixture
def worker_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Recorder]:
    return {
        "head": patch(monkeypatch, runner, "head", "before"),
        "prompt": patch(monkeypatch, prompts, "worker_prompt", "PROMPT"),
        "invoke": patch(monkeypatch, runner, "invoke"),
        "drop": patch(monkeypatch, runner, "drop_ignored_since", {"a.log": b"x"}),
        "fold": patch(monkeypatch, runner, "fold_handoff"),
        "restore": patch(monkeypatch, runner, "restore_files"),
    }


def test_run_worker_succeeds_after_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_env: dict[str, Recorder], capsys: Any
) -> None:
    verify = patch(monkeypatch, runner, "verify_worker", "missing handoff", "")
    state = make_state(tmp_path, retries=3, scope_changed=True, focus={"a.py"}, hard=True, labels={"x"})
    assert runner.run_worker(state, CODER, "first feedback") is True
    reports = [state.handoffs / "01-coder.md", state.handoffs / "01-coder.md"]
    assert [call[5] for call in worker_env["prompt"].calls] == ["first feedback", "missing handoff"]
    assert worker_env["prompt"].calls[0] == (
        state.config,
        CODER,
        state.task,
        "task",
        reports[0],
        "first feedback",
        "claude/m e",
        " --scope hard --focus a.py",
        {"a.py"},
        False,
        {},
    )
    assert worker_env["invoke"].calls == [(state, "01-coder", "PROMPT"), (state, "01-coder", "PROMPT")]
    assert verify.calls[1] == (state, CODER, reports[1], "before")
    assert worker_env["drop"].calls == [(state.config, "before")]
    assert worker_env["fold"].calls == [(state.config, "coder", reports[1], "before", "claude/m e", {"x"})]
    assert worker_env["restore"].calls == [(state.config, {"a.log": b"x"})]
    assert worker_env["head"].calls == [(state.config,), (state.config,), (state.config,)]
    assert capsys.readouterr().out == "== coder (01-coder) attempt 1\nmissing handoff\n== coder (01-coder) attempt 2\n"


def test_run_worker_gives_up_after_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_env: dict[str, Recorder], capsys: Any
) -> None:
    patch(monkeypatch, runner, "verify_worker", "problem a", "problem b")
    assert runner.run_worker(make_state(tmp_path, retries=2), CODER, "") is False
    assert worker_env["fold"].calls == []
    assert capsys.readouterr().out.splitlines()[-1] == "problem b"


def test_run_worker_stops_on_repeated_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_env: dict[str, Recorder], capsys: Any
) -> None:
    verify = patch(monkeypatch, runner, "verify_worker", "3 errors", "4 errors", "5 errors", "6 errors")
    assert runner.run_worker(make_state(tmp_path, retries=0), CODER, "") is False
    assert len(verify.calls) == 3
    assert capsys.readouterr().out.splitlines()[-1] == (
        "coder got the same problems back 3 times in a row; the worker is not making progress, stopping for a human"
    )


@contextlib.contextmanager
def fake_measuring(session: Session, log: list[str]) -> Iterator[Session]:
    log.append("enter")
    yield session
    log.append("exit")


@pytest.fixture
def perf_session(monkeypatch: pytest.MonkeyPatch) -> tuple[Session, list[str]]:
    session = Session(task="task", trees=[Tree("head", "sha", Path("/h"))])
    log: list[str] = []
    monkeypatch.setattr(perf_trees, "measuring", lambda config, task: fake_measuring(session, log))
    monkeypatch.setattr(perf_db, "prepare", lambda config, s: log.append("prepare"))
    monkeypatch.setattr(perf_db, "release", lambda config, s: log.append("release"))
    return session, log


def test_measuring_only_for_perf(tmp_path: Path, perf_session: tuple[Session, list[str]]) -> None:
    session, log = perf_session
    state = make_state(tmp_path)
    with runner.measuring(state, CRITIC) as none:
        assert none is None
    assert log == []
    with pytest.raises(RuntimeError), runner.measuring(state, PERF) as measured:
        assert measured is session
        raise RuntimeError
    assert log == ["enter", "prepare", "release"]


def test_run_judge_retries_until_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    attempt = patch(monkeypatch, runner, "judge_attempt", (None, "retry feedback"), (("PASS", None, "ok"), ""))
    state = make_state(tmp_path, retries=0)
    assert runner.run_judge(state, CRITIC) == ("PASS", None, "ok")
    assert [call[5] for call in attempt.calls] == ["", "retry feedback"]
    assert attempt.calls[0][1:5] == (CRITIC, state.handoffs / "01-critic.md", ("", True, []), None)
    assert capsys.readouterr().out == "== critic (01-critic) attempt 1\n== critic (01-critic) attempt 2\n"


def test_run_judge_gives_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "judge_attempt", (None, "again"))
    assert runner.run_judge(make_state(tmp_path, retries=2), CRITIC) == ("BOUNCE", None, "critic produced no verdict after 2 attempts")


def test_run_judge_unlimited_shown_when_retries_are_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "attempts", lambda _retries: [1])
    patch(monkeypatch, runner, "judge_attempt", (None, "again"))
    assert runner.run_judge(make_state(tmp_path, retries=0), CRITIC) == (
        "BOUNCE",
        None,
        "critic produced no verdict after unlimited attempts",
    )


def test_run_judge_perf_authoring_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, perf_session: tuple[Session, list[str]]) -> None:
    session, _ = perf_session
    author = patch(monkeypatch, runner, "author_phase", "authored")
    fill = patch(monkeypatch, runner, "fill_samples")
    attempt = patch(monkeypatch, runner, "judge_attempt", (("AUTHOR", None, ""), "authored"), (("PASS", None, "done"), ""))
    state = make_state(tmp_path, retries=0)
    assert runner.run_judge(state, PERF) == ("PASS", None, "done")
    assert [call[3] for call in author.calls] == ["", runner.AUTHOR_AGAIN]
    assert len(fill.calls) == 2
    assert attempt.calls[0][4] is session
    assert attempt.calls[1][5] == "authored"


def test_run_judge_perf_with_failed_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, perf_session: tuple[Session, list[str]]) -> None:
    patch(monkeypatch, runner, "run_gates", [Result(gate="g", ok=False, summary="bad", seconds=0.0)])
    author = patch(monkeypatch, runner, "author_phase", "authored")
    fill = patch(monkeypatch, runner, "fill_samples")
    patch(monkeypatch, runner, "judge_attempt", (("BOUNCE", None, "x"), ""))
    judge = Judge("perf", "full", bounce_to="coder")
    assert runner.run_judge(make_state(tmp_path), judge) == ("BOUNCE", None, "x")
    assert (author.calls, fill.calls) == ([], [])


def test_prepare_perf_skips_authoring_without_rounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    author = patch(monkeypatch, runner, "author_phase", "authored")
    fill = patch(monkeypatch, runner, "fill_samples")
    progress = JudgeProgress(feedback="kept", author_left=0)
    session = Session(task="task")
    state = make_state(tmp_path)
    runner.prepare_perf(state, PERF, True, session, progress)
    runner.prepare_perf(state, PERF, True, None, progress)
    assert author.calls == []
    assert fill.calls == [(state, session)]
    assert progress.feedback == "kept"


def test_prepare_perf_authors_when_one_round_is_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    author = patch(monkeypatch, runner, "author_phase", "authored")
    fill = patch(monkeypatch, runner, "fill_samples")
    progress = JudgeProgress(feedback="old", author_left=1)
    session = Session(task="task")
    state = make_state(tmp_path)
    runner.prepare_perf(state, PERF, True, session, progress)
    assert author.calls == [(state, PERF, session, "old")]
    assert fill.calls == [(state, session)]
    assert progress.feedback == "authored"


def test_has_author_round_is_true_for_one_left() -> None:
    assert runner.has_author_round(1) is True
    assert runner.has_author_round(0) is False


def test_next_streak_starts_and_grows() -> None:
    first = runner.next_streak([], "3 errors")
    assert first == ["3 errors"]
    assert runner.next_streak(first, "4 errors") == ["3 errors", "4 errors"]
    assert runner.next_streak(first, "other") == ["other"]


def test_judged_prepares_perf_for_its_own_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare = patch(monkeypatch, runner, "prepare_perf")
    patch(monkeypatch, runner, "judge_attempt", ((runner.PASS, None, "ok"), ""))
    state = make_state(tmp_path)
    progress = JudgeProgress(author_left=1)
    assert runner.judged(state, CRITIC, ("", True, []), progress, 1) == (runner.PASS, None, "ok")
    assert prepare.calls == [(state, CRITIC, True, None, progress)]


def test_judged_after_last_authoring_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "judge_attempt", (("AUTHOR", None, ""), "fb"))
    progress = JudgeProgress(author_left=0)
    assert runner.judged(make_state(tmp_path), CRITIC, ("", True, []), progress, 1) is None
    assert progress.feedback == runner.AUTHOR_DONE


@pytest.fixture
def judge_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "head": patch(monkeypatch, runner, "head", "before"),
        "prompt": patch(monkeypatch, prompts, "judge_prompt", "PROMPT"),
        "trees": patch(monkeypatch, perf_trees, "prompt_section", "TREES"),
        "discard": patch(monkeypatch, runner, "discard_edits"),
        "stage": patch(monkeypatch, runner, "stage_writes"),
        "drop": patch(monkeypatch, runner, "drop_ignored_since", {"f": b"1"}),
        "commit": patch(monkeypatch, runner, "record_commit"),
        "restore": patch(monkeypatch, runner, "restore_files"),
        "files": {},
    }

    def invoke(state: Run, label: str, prompt: str) -> None:
        state.folder.mkdir(parents=True, exist_ok=True)
        for name, text in env["files"].items():
            (state.folder / name if name.endswith(".json") else state.handoffs / name).write_text(text)

    monkeypatch.setattr(runner, "invoke", invoke)
    return env


def attempt_judge(
    tmp_path: Path, judge: Judge, gate: tuple[str, bool, list[Result]] = ("", True, []), session: Session | None = None
) -> Any:
    state = make_state(tmp_path, hard=True, focus={"a.py"})
    report = state.next_report(judge.name)
    return state, report, runner.judge_attempt(state, judge, report, gate, session, "old feedback")


def test_judge_attempt_records_bounce(tmp_path: Path, judge_env: dict[str, Any], capsys: Any) -> None:
    judge_env["files"] = {"01-hardener.md": "VERDICT: bounce coder\n1. fix"}
    judge = Judge("hardener", None, bounce_to="coder", writes=("docs/**",))
    state, report, outcome = attempt_judge(tmp_path, judge)
    assert outcome == (("BOUNCE", "coder", "VERDICT: bounce coder\n1. fix"), "")
    assert judge_env["prompt"].calls == [
        (state.config, judge, state.task, "task", report, "", "", "old feedback", {"a.py"}, False, None, {}),
    ]
    assert judge_env["discard"].calls == [(state.config, ("keep", report), ("writes", ("docs/**",)))]
    assert judge_env["stage"].calls == [(state.config, ("docs/**",))]
    assert judge_env["commit"].calls == [
        (state.config, "hardener verdict: BOUNCE to coder", "VERDICT: bounce coder\n1. fix", "hardener", "claude/m e"),
    ]
    assert judge_env["restore"].calls == [(state.config, {"f": b"1"})]
    assert judge_env["drop"].calls == [(state.config, "before")]
    assert capsys.readouterr().out == "   verdict BOUNCE to coder\n"


def test_judge_attempt_writes_verdict_from_output(tmp_path: Path, judge_env: dict[str, Any], capsys: Any) -> None:
    judge_env["files"] = {"01-critic.json": '{"result": "VERDICT: PASS"}'}
    _, report, outcome = attempt_judge(tmp_path, CRITIC)
    assert outcome == (("PASS", None, "VERDICT: PASS\n"), "")
    assert report.read_text() == "VERDICT: PASS\n"
    assert judge_env["commit"].calls[0][1] == "critic verdict: PASS"
    assert capsys.readouterr().out == "   verdict PASS\n"


def test_judge_attempt_writes_bounce_target_from_output(tmp_path: Path, judge_env: dict[str, Any]) -> None:
    judge_env["files"] = {"01-critic.json": "VERDICT: BOUNCE specifier"}
    _, report, _ = attempt_judge(tmp_path, CRITIC)
    assert report.read_text() == "VERDICT: BOUNCE specifier\n"


def test_judge_attempt_without_verdict(tmp_path: Path, judge_env: dict[str, Any], capsys: Any) -> None:
    _, report, outcome = attempt_judge(tmp_path, CRITIC)
    assert outcome == (None, runner.no_verdict_feedback(report))
    assert judge_env["commit"].calls == []
    assert capsys.readouterr().out == "critic wrote no verdict; retrying\n"


def test_no_verdict_feedback() -> None:
    assert runner.no_verdict_feedback(Path("/r.md")) == (
        "Your session produced no verdict I could find: no file at /r.md and no line starting `VERDICT:` in your output. "
        "Write the verdict file yourself, first line `VERDICT: PASS` or `VERDICT: BOUNCE`, "
        "or print the `VERDICT:` line in your final output."
    )


@pytest.mark.parametrize(("judge", "author"), [(PERF, True), (CRITIC, False)])
def test_judge_attempt_author_request(tmp_path: Path, judge_env: dict[str, Any], judge: Judge, author: bool) -> None:
    judge_env["files"] = {f"01-{judge.name}.json": "  verdict: author\nVERDICT: PASS"}
    _, _, outcome = attempt_judge(tmp_path, judge)
    assert (outcome == (("AUTHOR", None, ""), "old feedback")) is author


def test_judge_attempt_pinned_bounce_and_failed_gate(tmp_path: Path, judge_env: dict[str, Any]) -> None:
    judge_env["files"] = {"01-practices.md": "VERDICT: PASS"}
    _, _, outcome = attempt_judge(tmp_path, cast(Judge, find("practices")), ("GATE FAILED", False, []))
    assert outcome == (("BOUNCE", None, "GATE FAILED\n\nVERDICT: PASS"), "")
    judge_env["files"] = {"02-practices.md": "VERDICT: BOUNCE critic"}
    _, _, pinned = attempt_judge(tmp_path, cast(Judge, find("practices")))
    assert pinned == (("BOUNCE", None, "VERDICT: BOUNCE critic"), "")


def test_judge_attempt_perf_rejected(tmp_path: Path, judge_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    review = patch(monkeypatch, runner, "review_measurements", "- missing samples")
    judge_env["files"] = {"01-perf.md": "VERDICT: PASS"}
    session = Session(task="task")
    state, report, outcome = attempt_judge(tmp_path, PERF, session=session)
    assert outcome == (None, "- missing samples")
    assert review.calls == [(state, session, report, "PASS", "VERDICT: PASS")]
    assert judge_env["prompt"].calls[0][6] == "TREES"
    assert judge_env["discard"].calls[0][2] == ("writes", ())
    assert capsys.readouterr().out == "   perf verdict rejected; retrying\n"


def test_judge_attempt_perf_accepted(tmp_path: Path, judge_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    patch(monkeypatch, runner, "review_measurements", "")
    scratch = patch(monkeypatch, perf_hygiene, "discard_scratch", ["perf/tmp.txt"])
    judge_env["files"] = {"01-perf.md": "VERDICT: PASS"}
    state, _, outcome = attempt_judge(tmp_path, PERF, session=Session(task="task"))
    assert outcome == (("PASS", None, "VERDICT: PASS"), "")
    assert judge_env["stage"].calls[0][1] == ()
    assert scratch.calls == [(state.config.root,)]
    assert capsys.readouterr().out == "   removed perf scratch perf/tmp.txt\n   verdict PASS\n"


@pytest.fixture
def author_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env: dict[str, Any] = {
        "version": 0,
        "changes": 0,
        "head": patch(monkeypatch, runner, "head", "before"),
        "prompt": patch(monkeypatch, prompts, "perf_author_prompt", "AUTHOR PROMPT"),
        "trees": patch(monkeypatch, perf_trees, "prompt_section", "TREES"),
        "benches": patch(monkeypatch, perf_review, "bench_scripts", ["perf/a.py", "perf/b.py"]),
        "discard": patch(monkeypatch, runner, "discard_edits"),
        "stage": patch(monkeypatch, runner, "stage_writes"),
        "staged": patch(monkeypatch, runner, "record_staged"),
        "drop": patch(monkeypatch, runner, "drop_ignored_since", {"k": b"v"}),
        "restore": patch(monkeypatch, runner, "restore_files"),
        "invoke": patch(monkeypatch, runner, "invoke"),
    }

    def invoke(state: Run, label: str, prompt: str) -> None:
        env["invoke"](state, label, prompt)
        env["version"] += 1 if env["changes"] > 0 else 0
        env["changes"] -= 1

    monkeypatch.setattr(runner, "invoke", invoke)
    monkeypatch.setattr(perf_hygiene, "fingerprint", lambda root, bench: f"{bench}@{env['version']}")
    return env


def test_author_phase_stops_when_benches_settle(tmp_path: Path, author_env: dict[str, Any], capsys: Any) -> None:
    author_env["changes"] = 1
    state = make_state(tmp_path)
    session = Session(task="task")
    assert runner.author_phase(state, PERF, session, "fb") == f"fb\n\n{runner.BENCHES_CHANGED}"
    note = state.folder / "perf-author-1.md"
    assert author_env["trees"].calls[0] == (state.config, session)
    assert author_env["prompt"].calls[0] == (state.config, state.task, "task", "TREES", note, "fb")
    assert author_env["invoke"].calls[0] == (state, "perf-author-1", "AUTHOR PROMPT")
    assert author_env["discard"].calls[0] == (state.config, ("keep", note), ("writes", ("perf/**",)))
    assert author_env["stage"].calls[0] == (state.config, ("perf/**",))
    assert author_env["staged"].calls[0] == (state.config, "perf-author-1 benches", "perf", "claude/m e")
    assert author_env["restore"].calls[0] == (state.config, {"k": b"v"})
    assert capsys.readouterr().out == (
        "   perf-author-1: benches changed; stale samples dropped, re-authoring\n   perf-author-2: benches unchanged\n"
    )


def test_author_phase_runs_three_rounds_at_most(tmp_path: Path, author_env: dict[str, Any], capsys: Any) -> None:
    author_env["changes"] = 5
    feedback = runner.author_phase(make_state(tmp_path), PERF, Session(task="task"), "")
    assert feedback == "\n\n".join([runner.BENCHES_CHANGED] * 3)
    assert len(author_env["invoke"].calls) == 3
    assert capsys.readouterr().out.count("benches changed") == 3


@pytest.fixture
def samples_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return {
        "benches": patch(monkeypatch, perf_review, "bench_scripts", ["b.py"]),
        "policy": patch(monkeypatch, perf_settings, "policy", SimpleNamespace(min_runs=3)),
        "stale": patch(monkeypatch, perf_samples, "drop_stale", 2),
        "records": patch(monkeypatch, perf_review, "load_records", []),
        "db": patch(monkeypatch, perf_db, "for_run", (None, "no database")),
        "take": patch(monkeypatch, perf_samples, "take_sample", ""),
        "fingerprint": patch(monkeypatch, perf_hygiene, "fingerprint", "fp"),
    }


def two_trees() -> Session:
    return Session(task="task", trees=[Tree("t1", "s1", Path("/1")), Tree("t2", "s2", Path("/2"))])


def test_fill_samples_without_benches(tmp_path: Path, samples_env: dict[str, Any]) -> None:
    samples_env["benches"].replies = [[]]
    state = make_state(tmp_path)
    runner.fill_samples(state, two_trees())
    assert samples_env["benches"].calls == [(state.config,)]
    assert samples_env["policy"].calls == []


def test_fill_samples_tops_up_each_tree(tmp_path: Path, samples_env: dict[str, Any], capsys: Any) -> None:
    samples_env["records"].replies = [
        [
            {"script": "b.py", "tree": "t1", "sample": 1, "fingerprint": "fp"},
            {"script": "b.py", "tree": "t1", "sample": 2, "fingerprint": "fp"},
            {"script": "b.py", "tree": "t1", "sample": 3, "fingerprint": "old"},
            {"script": "c.py", "tree": "t2", "sample": 1, "fingerprint": "fp", "db": True},
            {"script": "b.py", "tree": "t2", "sample": 1, "fingerprint": "fp", "db": False},
        ]
    ]
    session = two_trees()
    state = make_state(tmp_path)
    runner.fill_samples(state, session)
    assert samples_env["stale"].calls == [(state.config, "b.py", "fp")]
    assert [call[3:] for call in samples_env["take"].calls] == [(3, (None, "fp")), (2, (None, "fp")), (3, (None, "fp"))]
    assert [call[2] for call in samples_env["take"].calls] == [session.trees[0], session.trees[1], session.trees[1]]
    assert [call[1] for call in samples_env["take"].calls] == ["b.py", "b.py", "b.py"]
    assert capsys.readouterr().out == (
        "   dropped 2 stale b.py samples\n   filling b.py on t1: 1 sample(s)\n   filling b.py on t2: 2 sample(s)\n"
    )


def test_fill_samples_skips_full_trees_and_stops_on_problems(tmp_path: Path, samples_env: dict[str, Any], capsys: Any) -> None:
    samples_env["stale"].replies = [0]
    samples_env["records"].replies = [[{"script": "b.py", "tree": "t1", "sample": n, "fingerprint": "fp"} for n in (1, 2, 3)]]
    samples_env["take"].replies = ["disk full", ""]
    runner.fill_samples(make_state(tmp_path), two_trees())
    assert [call[3] for call in samples_env["take"].calls] == [1]
    assert capsys.readouterr().out == "   filling b.py on t2: 3 sample(s)\n   fill_samples: disk full\n"


def test_fill_samples_needs_database(tmp_path: Path, samples_env: dict[str, Any], capsys: Any) -> None:
    samples_env["stale"].replies = [0]
    samples_env["records"].replies = [[{"script": "b.py", "tree": "t9", "sample": 1, "db": True}]]
    runner.fill_samples(make_state(tmp_path), Session(task="task", trees=[Tree("t1", "s", Path("/1"))]))
    assert samples_env["take"].calls == []
    assert capsys.readouterr().out == "   fill_samples: no database\n"
    database = object()
    samples_env["db"].replies = [(database, "")]
    runner.fill_samples(make_state(tmp_path), Session(task="task", trees=[Tree("t1", "s", Path("/1"))]))
    assert samples_env["take"].calls[0][4] == (database, "fp")


def test_review_measurements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = SimpleNamespace(problems=[])
    review = patch(monkeypatch, perf_review, "review", SimpleNamespace(problems=["a", "b"]), outcome)
    summary = patch(monkeypatch, perf_review, "changes_summary", "CHANGES")
    table = patch(monkeypatch, perf_review, "record_table")
    state = make_state(tmp_path)
    session = Session(task="task")
    report = tmp_path / "r.md"
    assert runner.review_measurements(state, session, report, "PASS", "text") == "- a\n- b"
    assert state.perf_changes == ""
    assert runner.review_measurements(state, session, report, "PASS", "text") == ""
    assert state.perf_changes == "CHANGES"
    assert table.calls == [(state.config, session, outcome)]
    assert runner.review_measurements(state, session, report, "BOUNCE", "text") == ""
    assert table.calls == [(state.config, session, outcome)]
    assert review.calls[0] == (state.config, session, report, "PASS")
    assert summary.calls[0] == (outcome, "text", session)


@pytest.mark.parametrize(
    ("text", "extra", "expected"),
    [
        (None, "log\nverdict: pass Coder", ("PASS", "coder")),
        (None, '{"result": "...\nVERDICT: BOUNCE to coder"}', ("BOUNCE", "coder")),
        ("VERDICT: BOUNCE nobody", "", ("BOUNCE", None)),
        ("VERDICT:  bounce", "", ("BOUNCE", None)),
        ("VERDICT: PASS\nVERDICT: BOUNCE coder", "", ("PASS", None)),
        ("nothing", "here", None),
    ],
)
def test_parse_verdict(tmp_path: Path, text: str | None, extra: str, expected: Any) -> None:
    report = tmp_path / "r.md"
    if text is not None:
        report.write_text(text)
    assert runner.parse_verdict(report, extra) == expected


def test_judge_session_passes_config_and_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    report = tmp_path / "01-critic.md"
    report.write_text("x")
    session = Session(task="t")
    section = patch(monkeypatch, perf_trees, "prompt_section", "TREES")
    prompt = patch(monkeypatch, prompts, "judge_prompt", "PROMPT")
    patch(monkeypatch, runner, "head", "abc")
    invoke = patch(monkeypatch, runner, "invoke")
    discard = patch(monkeypatch, runner, "discard_edits")
    assert runner.judge_session(state, CRITIC, report, "gate", session, "fb") == "abc"
    assert section.calls == [(state.config, session)]
    assert prompt.calls[0][6] == "TREES"
    assert invoke.calls == [(state, "01-critic", "PROMPT")]
    assert discard.calls[0][0] is state.config


def test_judge_session_without_trees_uses_empty_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    report = tmp_path / "01-critic.md"
    report.write_text("x")
    section = patch(monkeypatch, perf_trees, "prompt_section", "TREES")
    prompt = patch(monkeypatch, prompts, "judge_prompt", "PROMPT")
    patch(monkeypatch, runner, "head", "abc")
    patch(monkeypatch, runner, "invoke")
    patch(monkeypatch, runner, "discard_edits")
    runner.judge_session(state, CRITIC, report, "gate", None, "fb")
    assert section.calls == []
    assert prompt.calls[0][6] == ""
    assert prompt.calls[0][-2] is None
    assert prompt.calls[0][-1] == {}


def test_judge_session_gives_blast_the_review_since_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path, hyper=True, start="s0")
    report = tmp_path / "05-blast.md"
    review = patch(monkeypatch, hunks, "review", {"Diff stat": "DS", "Diff": "D", "Hunks": "H"})
    prompt = patch(monkeypatch, prompts, "judge_prompt", "PROMPT")
    patch(monkeypatch, runner, "head", "abc")
    patch(monkeypatch, runner, "invoke")
    patch(monkeypatch, runner, "discard_edits")
    runner.judge_session(state, Judge("blast", None, bounce_to="coder"), report, "", None, "")
    assert review.calls == [(state.config, "s0", state.handoffs)]
    assert prompt.calls[0][-2] == {"Diff stat": "DS", "Diff": "D", "Hunks": "H"}


def test_parse_verdict_without_extra_reads_the_report(tmp_path: Path) -> None:
    report = tmp_path / "r.md"
    report.write_text("VERDICT: PASS")
    assert runner.parse_verdict(report) == ("PASS", None)


def test_read_or_empty_missing_is_blank(tmp_path: Path) -> None:
    assert runner.read_or_empty(tmp_path / "missing.md") == ""
    path = tmp_path / "a.md"
    path.write_text("hi")
    assert runner.read_or_empty(path) == "hi"


@pytest.fixture
def invoke_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(runner, "LIMIT_WAIT_SECONDS", 120)
    ticks = itertools.count(0, 30)
    monkeypatch.setattr(time, "time", lambda: next(ticks))
    return {
        "sleep": patch(monkeypatch, time, "sleep"),
        "backend": patch(monkeypatch, runner, "run_backend", (0, '{"total_cost_usd": 0.5, "num_turns": 2, "result": "ok"}')),
    }


def test_invoke_reuses_an_existing_folder(tmp_path: Path, invoke_env: dict[str, Any], capsys: Any) -> None:
    state = make_state(tmp_path)
    state.folder.mkdir(parents=True, exist_ok=True)
    runner.invoke(state, "01-critic", "the prompt")
    assert (state.folder / "01-critic.prompt.md").read_text() == "the prompt"


def test_invoke_success(tmp_path: Path, invoke_env: dict[str, Any], capsys: Any) -> None:
    state = make_state(tmp_path)
    runner.invoke(state, "01-critic", "the prompt")
    prompt_file = state.folder / "01-critic.prompt.md"
    assert prompt_file.read_text() == "the prompt"
    assert invoke_env["backend"].calls == [(state, "claude", "the prompt", prompt_file)]
    assert (state.folder / "01-critic.json").read_text() == '{"total_cost_usd": 0.5, "num_turns": 2, "result": "ok"}'
    assert capsys.readouterr().out == "   01-critic finished in 0.5 min: turns=2 api-equivalent=$0.50 'ok'\n"
    assert invoke_env["sleep"].calls == []


def test_invoke_waits_on_rate_limit(tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    hit = patch(monkeypatch, dandelion, "hit")
    invoke_env["backend"].replies = [(1, "rate limit"), (0, "done")]
    runner.invoke(make_state(tmp_path), "x", "p")
    assert hit.calls == []
    assert invoke_env["sleep"].calls == [(120,)]
    assert capsys.readouterr().out == "   rate limited; waiting 2 min before retrying x\n   x finished in 0.5 min: done\n"


def test_invoke_gives_up_after_waits(tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(runner, "LIMIT_WAITS", 2)
    invoke_env["backend"].replies = [(1, "rate limit")]
    runner.invoke(make_state(tmp_path), "x", "p")
    assert len(invoke_env["sleep"].calls) == 2
    assert capsys.readouterr().out.splitlines()[-1] == "   x: still rate limited after 2 waits"


def test_invoke_stops_when_grok_is_locked(tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(runner, "LIMIT_WAITS", 1)
    invoke_env["backend"].replies = [(1, "always-approve is disabled by policy")]
    runner.invoke(make_state(tmp_path, agent="grok"), "x", "p")
    assert invoke_env["sleep"].calls == []
    assert capsys.readouterr().out == "   x: grok always-approve is locked; cannot run unattended\n"


def test_invoke_keeps_a_successful_grok_session(tmp_path: Path, invoke_env: dict[str, Any], capsys: Any) -> None:
    invoke_env["backend"].replies = [(0, "always-approve is disabled by policy")]
    runner.invoke(make_state(tmp_path, agent="grok"), "x", "p")
    assert capsys.readouterr().out == "   x finished in 0.5 min: always-approve is disabled by policy\n"


def test_invoke_keeps_a_successful_session_that_mentions_a_limit(tmp_path: Path, invoke_env: dict[str, Any], capsys: Any) -> None:
    invoke_env["backend"].replies = [(0, "rate limit")]
    runner.invoke(make_state(tmp_path), "x", "p")
    assert invoke_env["sleep"].calls == []
    assert capsys.readouterr().out == "   x finished in 0.5 min: rate limit\n"


def test_invoke_grok_unlocked_uses_grok_readers(tmp_path: Path, invoke_env: dict[str, Any], capsys: Any) -> None:
    invoke_env["backend"].replies = [(0, '{"text": "t", "num_turns": 1}')]
    runner.invoke(make_state(tmp_path, agent="grok"), "x", "p")
    assert capsys.readouterr().out == "   x finished in 0.5 min: turns=1 't'\n"


def test_invoke_routes_each_session(tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    choice = Choice(line="picked claude opus", backend="claude", model="opus", effort="high", env={"K": "v"})
    choose = patch(monkeypatch, dandelion, "choose", (None, "no quota left"), (choice, ""))
    state = make_state(tmp_path, agent=None, model=None, effort=None, route="dandelion/route")
    runner.invoke(state, "x", "Commit as [dandelion/route] here")
    prompt_file = state.folder / "x.prompt.md"
    assert choose.calls == [("dandelion/route", tmp_path), ("dandelion/route", tmp_path)]
    assert invoke_env["backend"].calls == [(state, "claude", "Commit as [claude/opus high] here", prompt_file)]
    assert prompt_file.read_text() == "Commit as [claude/opus high] here"
    assert (state.agent, state.model, state.effort, state.account_env, state.labels) == (
        "claude",
        "opus",
        "high",
        {"K": "v"},
        {"claude/opus high"},
    )
    assert invoke_env["sleep"].calls == [(120,)]
    assert capsys.readouterr().out.splitlines()[:2] == [
        "   dandelion/route: no quota left; waiting 2 min before retrying x",
        "   dandelion/route: picked claude opus",
    ]


GROK_LIMIT = (
    '{"type":"error","message":"You\u2019ve reached your free Grok Build usage limit for now. Get SuperGrok for much higher limits, '
    'or try again later: https://grok.com/supergrok?referrer=grok-build"}\n'
)
CLAUDE_DONE = '{"total_cost_usd": 0.5, "num_turns": 2, "result": "ok"}'
GROK_ROUTE = dandelion.parse("grok-4.7 xhigh grok")
CLAUDE_ROUTE = dandelion.parse("claude-opus-5-5 high claude")
HELD = "2026-11-25T01:10:00.000Z"
GROK_HELD = f"   grok hit its limit; dandelion holds it until {HELD}"
LIMIT_WAIT = {"reason": "rate-limit", "seconds": 120}


class FakeHit:
    def __init__(self, reply: tuple[str, str]) -> None:
        self.reply = reply
        self.calls: list[tuple[str, Path, str]] = []

    def __call__(self, provider: str, output: Path) -> tuple[str, str]:
        self.calls.append((provider, output, output.read_text()))
        return self.reply


def routed_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hit: tuple[str, str], *routes: Any) -> tuple[Run, Recorder, FakeHit]:
    choose = patch(monkeypatch, dandelion, "choose", *routes)
    fake = FakeHit(hit)
    monkeypatch.setattr(dandelion, "hit", fake)
    return make_state(tmp_path, agent=None, model=None, effort=None, route="dandelion/route"), choose, fake


def test_invoke_reports_a_routed_limit_to_dandelion_and_retries_at_once_on_the_next_account(
    tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    invoke_env["backend"].replies = [(1, GROK_LIMIT), (0, CLAUDE_DONE)]
    state, choose, hit = routed_run(tmp_path, monkeypatch, (HELD, ""), (GROK_ROUTE, ""), (CLAUDE_ROUTE, ""))
    runner.invoke(state, "81-hardener", "p")
    assert hit.calls == [("grok", state.folder / "81-hardener.json", GROK_LIMIT)]
    assert choose.calls == [("dandelion/route", tmp_path), ("dandelion/route", tmp_path)]
    assert [call[1] for call in invoke_env["backend"].calls] == ["grok", "claude"]
    assert (invoke_env["sleep"].calls, state.attempt_waits, state.next_route, state.routed_to) == ([], [], None, "claude")
    assert capsys.readouterr().out.splitlines() == [
        "   dandelion/route: grok-4.7 xhigh grok",
        f"{GROK_HELD}; retrying 81-hardener on claude-opus-5-5 high claude",
        "   dandelion/route: claude-opus-5-5 high claude",
        "   81-hardener finished in 0.5 min: turns=2 api-equivalent=$0.50 'ok'",
    ]


@pytest.mark.parametrize(
    "after_hit",
    [(dandelion.parse("grok-4.6 high grok"), ""), (None, "no subscription has quota left")],
    ids=["the same account", "none"],
)
def test_invoke_waits_when_dandelion_names_the_limited_account_again_or_none(
    tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any, after_hit: tuple[Choice | None, str]
) -> None:
    invoke_env["backend"].replies = [(1, GROK_LIMIT), (0, CLAUDE_DONE)]
    state, choose, hit = routed_run(tmp_path, monkeypatch, (HELD, ""), (GROK_ROUTE, ""), after_hit, (CLAUDE_ROUTE, ""))
    runner.invoke(state, "x", "p")
    assert [call[0] for call in hit.calls] == ["grok"]
    assert len(choose.calls) == 3
    assert (invoke_env["sleep"].calls, state.attempt_waits, state.next_route) == ([(120,)], [LIMIT_WAIT], None)
    assert capsys.readouterr().out.splitlines()[:4] == [
        "   dandelion/route: grok-4.7 xhigh grok",
        GROK_HELD,
        "   rate limited; waiting 2 min before retrying x",
        "   dandelion/route: claude-opus-5-5 high claude",
    ]


def test_invoke_logs_a_failing_dandelion_hit_and_waits(
    tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    invoke_env["backend"].replies = [(1, GROK_LIMIT), (0, CLAUDE_DONE)]
    failure = "dandelion hit failed with exit 2: dandelion: hit: unknown account grok"
    state, choose, _ = routed_run(tmp_path, monkeypatch, ("", failure), (GROK_ROUTE, ""), (CLAUDE_ROUTE, ""))
    runner.invoke(state, "x", "p")
    assert len(choose.calls) == 2
    assert (invoke_env["sleep"].calls, state.attempt_waits) == ([(120,)], [LIMIT_WAIT])
    assert capsys.readouterr().out.splitlines()[:4] == [
        "   dandelion/route: grok-4.7 xhigh grok",
        f"   {failure}",
        "   rate limited; waiting 2 min before retrying x",
        "   dandelion/route: claude-opus-5-5 high claude",
    ]


def test_invoke_drops_the_next_account_when_it_gives_up(
    tmp_path: Path, invoke_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(runner, "LIMIT_WAITS", 1)
    invoke_env["backend"].replies = [(1, GROK_LIMIT)]
    state, _, _ = routed_run(tmp_path, monkeypatch, (HELD, ""), (GROK_ROUTE, ""), (CLAUDE_ROUTE, ""))
    runner.invoke(state, "x", "p")
    assert (invoke_env["sleep"].calls, state.next_route) == ([], None)
    assert capsys.readouterr().out.splitlines()[-1] == "   x: still rate limited after 1 waits"


class FakeStdin:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


def test_approve_non_interactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(sys, "stdin", FakeStdin(False))
    state = make_state(tmp_path)
    assert runner.approve(state) is True
    state.next_report("specifier").write_text("first")
    state.next_report("coder").write_text("middle")
    state.next_report("critic").write_text("last")
    assert runner.approve(state) is True
    note = "non-interactive: continuing without approval (use --to critic to stop here)\n"
    assert capsys.readouterr().out == f"{note}\nlast\n{note}"


@pytest.mark.parametrize(("answer", "expected"), [(" Y ", True), ("n", False), ("", False)])
def test_approve_interactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, expected: bool) -> None:
    monkeypatch.setattr(sys, "stdin", FakeStdin(True))
    asked = Recorder(answer)
    monkeypatch.setattr("builtins.input", asked)
    assert runner.approve(make_state(tmp_path)) is expected
    assert asked.calls == [("continue to coder? [y/N] ",)]


def test_commit_verdict_passes_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def drop_ignored_since(config: Config, before: str) -> dict[str, bytes]:
        if before is None:
            raise TypeError("before")
        seen.append(before)
        return {}

    monkeypatch.setattr(runner, "drop_ignored_since", drop_ignored_since)
    monkeypatch.setattr(runner, "stage_writes", lambda *args: None)
    monkeypatch.setattr(runner, "record_commit", lambda *args: None)
    monkeypatch.setattr(runner, "restore_files", lambda *args: None)
    monkeypatch.setattr(runner, "agent_label", lambda state: "L")
    runner.commit_verdict(make_state(tmp_path), CRITIC, "abc", (runner.PASS, None, "ok"))
    assert seen == ["abc"]


def test_fingerprints_pass_each_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fingerprint(root: Path, bench: str) -> str:
        if bench is None:
            raise TypeError("bench")
        seen.append(bench)
        return "fp"

    monkeypatch.setattr(perf_hygiene, "fingerprint", fingerprint)
    assert runner.fingerprints(Config(root=tmp_path, raw={}), ["perf/a.py"]) == {"perf/a.py": "fp"}
    assert seen == ["perf/a.py"]


def test_take_samples_pass_the_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def take_sample(config: Config, bench: str, tree: Tree, number: int, harness: object) -> str:
        if bench is None:
            raise TypeError("bench")
        seen.append(bench)
        return ""

    monkeypatch.setattr(perf_samples, "take_sample", take_sample)
    tree = Tree("head", "deadbeef", tmp_path)
    runner.take_samples(Config(root=tmp_path, raw={}), "perf/a.py", tree, range(1, 2), (None, ""))
    assert seen == ["perf/a.py"]


def test_fold_handoff_forwards_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[set[str] | None] = []

    def stamp_history(config: Config, before: str, label: str, used: set[str] | None = None) -> None:
        if used is None:
            raise TypeError("used")
        seen.append(used)

    monkeypatch.setattr(runner, "stamp_history", stamp_history)
    monkeypatch.setattr(runner, "head", lambda config: "other")
    monkeypatch.setattr(runner, "run", lambda *args, **kwargs: (0, "msg"))
    report = tmp_path / "handoff.md"
    report.write_text("body")
    runner.fold_handoff(Config(root=tmp_path, raw={}), "coder", report, "before", "L", {"O"})
    assert seen == [{"O"}]


def test_make_run_carries_hyper(tmp_path: Path) -> None:
    config = Config(root=tmp_path, raw={})
    state = runner.make_run(config, tmp_path / "t.md", 0, None, (None, None, None), (True, False, set(), True))
    assert (state.scope_changed, state.hard, state.focus, state.hyper) == (True, False, set(), True)


def test_run_pipeline_records_the_start_commit(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "head", "abc")
    runner.run_pipeline(Path("t.md"), None, None, True, "x", 1, scope="hyper")
    assert pipeline_env["state"].start == "abc"


def test_run_pipeline_hyper_runs_the_short_pipeline(pipeline_env: dict[str, Any]) -> None:
    runner.run_pipeline(Path("t.md"), None, None, True, "x", 1, scope="hyper")
    window = pipeline_env["window"]
    assert [step.name for step in window] == ["specifier", "critic", "coder", "architect", "blast", "hardener", "qa"]
    assert [step.tier for step in window] == [None, None, "full", "full", None, "full", "qa"]


@pytest.mark.parametrize(("start", "stop"), [("cleaner", None), (None, "cleaner")])
def test_run_pipeline_hyper_rejects_a_role_it_lacks(pipeline_env: dict[str, Any], start: str | None, stop: str | None) -> None:
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), start, stop, True, "x", 1, scope="hyper")
    assert str(raised.value) == "unknown role cleaner; choose from specifier, critic, coder, architect, blast, hardener, qa"
    assert "window" not in pipeline_env


@pytest.mark.parametrize(("start", "stop"), [("bogus", None), (None, "bogus")])
def test_run_pipeline_rejects_an_unknown_role(pipeline_env: dict[str, Any], start: str | None, stop: str | None) -> None:
    with pytest.raises(SystemExit) as raised:
        runner.run_pipeline(Path("t.md"), start, stop, True, "x", 1)
    assert str(raised.value) == (
        "unknown role bogus; choose from specifier, critic, coder, cleaner, architect, design, practices, perf, hardener, qa"
    )
    assert "window" not in pipeline_env


@pytest.mark.parametrize(("scope", "focus"), [("hard", ["src.py"]), ("changed", None), ("all", None)])
def test_run_pipeline_outside_hyper_keeps_all_nine_roles(pipeline_env: dict[str, Any], scope: str, focus: list[str] | None) -> None:
    runner.run_pipeline(Path("t.md"), None, None, True, "x", 1, scope=scope, focus=focus)
    window = pipeline_env["window"]
    assert [step.name for step in window] == pipeline.names()
    assert [step.tier for step in window if step.tier] == ["fast", "sonar", "sonar", "full", "qa"]


def test_known_target_follows_the_mode() -> None:
    assert runner.known_target("Cleaner") == "cleaner"
    assert runner.known_target("cleaner", "hyper") is None
    assert runner.known_target("coder", "hyper") == "coder"


def test_parse_verdict_under_hyper_drops_a_role_it_lacks(tmp_path: Path) -> None:
    report = tmp_path / "r.md"
    report.write_text("VERDICT: BOUNCE cleaner")
    assert runner.parse_verdict(report, "", "hyper") == ("BOUNCE", None)
    assert runner.parse_verdict(report, "", "hard") == ("BOUNCE", "cleaner")


def test_judge_loop_under_hyper_sends_a_refused_bounce_to_a_full_tier_coder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch(monkeypatch, runner, "run_judge", ("BOUNCE", None, "1. a"), ("PASS", None, "ok"))
    worker = patch(monkeypatch, runner, "run_worker", True)
    state = make_state(tmp_path, scope_changed=True, hyper=True)
    assert runner.run_judge_loop(state, cast(Judge, find("hardener"))) is True
    assert worker.calls == [(state, Worker("coder", "full", audit=True), "1. a")]


def test_judge_attempt_under_hyper_refuses_a_bounce_to_cleaner(tmp_path: Path, judge_env: dict[str, Any]) -> None:
    judge_env["files"] = {"01-hardener.md": "VERDICT: BOUNCE cleaner\n1. tidy"}
    state = make_state(tmp_path, scope_changed=True, hyper=True)
    report = state.next_report("hardener")
    verdict, _ = runner.judge_attempt(state, cast(Judge, find("hardener", "hyper")), report, ("", True, []), None, "")
    assert verdict is not None
    assert verdict[:2] == ("BOUNCE", None)
    assert judge_env["prompt"].calls[0][-3] is True


def test_ending_for_a_pass_nobody_saw(tmp_path: Path, capsys: Any) -> None:
    state = make_state(tmp_path, unseen=True)
    assert runner.ending_for(state, [find("coder")]) == 3
    assert capsys.readouterr().out == "pipeline complete, NOT verified by eye\n"
    state.ran_against = "app"
    assert runner.ending_for(state, [find("qa")]) == 3
    assert capsys.readouterr().out == "pipeline complete, NOT verified by eye\n"
    state.ran_against = "harness"
    assert runner.ending_for(state, [find("qa")]) == 3
    assert capsys.readouterr().out == ran_against.finish("harness", True)[0] + "\n"


def test_run_pipeline_keeps_the_reproduction_and_stops_when_it_fails(pipeline_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    first = patch(monkeypatch, reported, "reproduce_first", ("CAPTURE", True), (None, False))
    assert runner.run_pipeline(Path("t.md"), "specifier", "critic", True, None, 0) == 7
    state = pipeline_env["state"]
    assert state.reproduction == "CAPTURE"
    assert first.calls == [(state.config, state.task, ["specifier", "critic"])]
    pipeline_env.pop("state")
    assert runner.run_pipeline(Path("t.md"), "specifier", "critic", True, None, 0) == 1
    assert "state" not in pipeline_env


class Terminal:
    def __init__(self, tty: bool) -> None:
        self.tty = tty
        self.text = ""
        self.flushes = 0
        self.encoding = "utf-8-test"

    def write(self, data: str) -> int:
        self.text += data
        return len(data)

    def flush(self) -> None:
        self.flushes += 1

    def isatty(self) -> bool:
        return self.tty


def test_pipeline_log_copies_every_write_and_appends(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "t" / "pipeline.log"
    path.parent.mkdir(parents=True)
    path.write_text("before\n")
    terminal = Terminal(True)
    log = runner.PipelineLog(terminal, path)
    assert log.write("héllo\n") == 6
    assert path.read_text(encoding="utf-8") == "before\nhéllo\n"
    log.flush()
    assert terminal.flushes == 1
    assert log.isatty() is True
    assert log.encoding == "utf-8-test"
    assert log.primary is terminal
    assert log.file.encoding == "utf-8"
    log.close()
    assert log.file.closed is True
    assert terminal.text == "héllo\n"


def test_pipeline_log_makes_its_folder_and_reports_a_plain_terminal(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "pipeline.log"
    log = runner.PipelineLog(Terminal(False), path)
    assert log.isatty() is False
    log.close()
    assert path.read_text() == ""


def test_logged_tees_stdout_while_the_pipeline_runs_and_restores_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = Terminal(False)
    monkeypatch.setattr(sys, "stdout", terminal)
    state = cast(Run, SimpleNamespace(folder=tmp_path / "runs" / "t"))
    seen: list[object] = []

    def execute() -> int:
        seen.append(sys.stdout)
        print("stage one")
        return 3

    assert runner.logged(state, execute) == 3
    assert sys.stdout is terminal
    assert isinstance(seen[0], runner.PipelineLog)
    assert seen[0].file.closed is True
    assert (tmp_path / "runs" / "t" / "pipeline.log").read_text() == "stage one\n"
    assert terminal.text == "stage one\n"


def test_logged_restores_stdout_when_the_pipeline_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    terminal = Terminal(False)
    monkeypatch.setattr(sys, "stdout", terminal)
    state = cast(Run, SimpleNamespace(folder=tmp_path / "runs" / "t"))

    def execute() -> int:
        print("partial")
        raise SystemExit(4)

    with pytest.raises(SystemExit):
        runner.logged(state, execute)
    assert sys.stdout is terminal
    assert (tmp_path / "runs" / "t" / "pipeline.log").read_text() == "partial\n"


def test_a_run_copies_its_terminal_text_into_pipeline_log(git_repo: Path) -> None:
    (git_repo / "tasks").mkdir()
    (git_repo / "tasks" / "t.md").write_text("# t\n")
    (git_repo / ".gitignore").write_text(".marestail/\n")
    (git_repo / "marestail.toml").write_text('[git]\nbase = "main"\n[perf]\nenabled = false\n[practices]\nenabled = false\n')
    commit_all(git_repo, "init")
    env = {key: value for key, value in os.environ.items() if key not in ("MARESTAIL_CLAUDE", "MUTANT_UNDER_TEST")}
    command = [sys.executable, str(Path(runner.__file__).resolve().parent / "cli.py"), "run", "tasks/t.md"]
    command += ["--from", "specifier", "--to", "specifier", "--auto", "--retries", "1", "--model", "m", "--agent", "claude"]
    completed = subprocess.run(command, cwd=git_repo, capture_output=True, env={**env, "PATH": "/usr/bin:/bin"}, check=False)
    assert (completed.returncode, completed.stderr) == (1, b"")
    assert b"pipeline stopped at specifier" in completed.stdout
    assert b"missing handoff .marestail/handoffs/t/01-specifier.md" in completed.stdout
    assert (git_repo / ".marestail" / "runs" / "t" / "pipeline.log").read_bytes() == completed.stdout

"""The assistant of the user's subscription answers the DEEP queue (src/deep/agent.py)."""
import json
import sys

from src.deep import agent, llm


def _request(q, key, stage):
    (q / f"{key}.request.json").write_text(json.dumps({"key": key, "stage": stage, "system": "s", "user": "u"}),
                                           encoding="utf-8")


def _fake_assistant(tmp_path, monkeypatch, q):
    """A stand-in program that answers every request it is told about and records its arguments."""
    script = tmp_path / "fake_agent.py"
    script.write_text(
        "import sys, re, pathlib, json, os\n"
        "text = sys.stdin.read()\n"
        f"q = pathlib.Path({str(q)!r})\n"
        "for name in re.findall(r'- (\\S+)\\.request\\.json', text):\n"
        "    (q / f'{name}.response.json').write_text('{}')\n"
        f"open({str(tmp_path / 'calls.txt')!r}, 'a').write(' '.join(sys.argv[1:]) + ' key=' + os.getenv('OPENAI_API_KEY', '-') + '\\n')\n",
        encoding="utf-8")
    cfg = json.loads(json.dumps(agent.load()))
    cfg["agents"]["codex"]["args"] = [str(script), "-m", "{model}"]
    agent.load.cache_clear()
    monkeypatch.setattr(agent, "load", lambda: cfg)
    monkeypatch.setattr(agent, "chosen", lambda: "codex")
    monkeypatch.setattr(agent, "executable", lambda name: sys.executable)
    monkeypatch.setattr(llm, "backend", lambda: "skill")
    monkeypatch.setattr(llm, "queue_dir", lambda: q)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-used")
    return cfg


def test_cheap_model_for_readings_better_one_for_the_rest_and_no_api_key(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    cfg = _fake_assistant(tmp_path, monkeypatch, q)
    _request(q, "a1", "reading:0001:0")
    _request(q, "a2", "news:DECK")
    _request(q, "b1", "thesis:DECK")
    _request(q, "b2", "review:FHI:2026-12-05")

    assert agent.answer_queue(echo=lambda s: None) == 4
    calls = (tmp_path / "calls.txt").read_text().splitlines()
    light, strong = cfg["agents"]["codex"]["models"]["light"], cfg["agents"]["codex"]["models"]["strong"]
    assert [c.split()[1] for c in calls] == [light, strong]
    assert all(c.endswith("key=-") for c in calls)      # the subscription, never a paid key
    assert agent.unanswered() == []


def test_the_step_runs_again_until_the_queue_is_empty(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    cfg = _fake_assistant(tmp_path, monkeypatch, q)
    cfg["max_rounds"] = 2
    runs = []
    from src import db
    conn = db.connect(tmp_path / "test.db")
    monkeypatch.setattr(llm, "backend", lambda conn=None: "skill")

    def step():                       # like DEEP: picks up the answers and asks the next stage once
        runs.append(1)
        if llm.ask(conn, "reading:0001:0", "s", "u")[1] is not None:
            llm.ask(conn, "thesis:DECK", "s", "u")

    agent.run_until_answered(step, echo=lambda s: None)
    assert len(runs) == 3 and not list(q.iterdir())


def test_codex_sends_each_document_fragment_to_stdin_and_only_queues_json_objects(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    cfg = _fake_assistant(tmp_path, monkeypatch, q)
    script = tmp_path / "last_message.py"
    script.write_text(
        "import pathlib, sys\n"
        "prompt = sys.stdin.read()\n"
        "assert 'Instrucciones:\\ns' in prompt\n"
        "assert (('literal accepted' in prompt) != ('literal rejected' in prompt))\n"
        "value = '{\"facts\": [\"literal accepted\"]}' if 'literal accepted' in prompt else '[]'\n"
        "pathlib.Path(sys.argv[1]).write_text(value, encoding='utf-8')\n",
        encoding="utf-8",
    )
    cfg["agents"]["codex"]["args"] = [str(script), "{output}"]
    for key in ("accepted", "rejected"):
        (q / f"{key}.request.json").write_text(json.dumps({"key": key, "stage": "reading:1:0", "system": "s",
                                                          "user": f"literal {key}"}), encoding="utf-8")

    assert agent.answer_queue(echo=lambda s: None) == 1
    assert json.loads((q / "accepted.response.json").read_text(encoding="utf-8")) == {"facts": ["literal accepted"]}
    assert [entry.name for entry in agent.unanswered()] == ["rejected.request.json"]


def test_codex_output_after_cancellation_is_ignored(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    cfg = _fake_assistant(tmp_path, monkeypatch, q)
    _request(q, "late", "reading:1:0")
    script = tmp_path / "late.py"
    script.write_text(
        "import pathlib, sys\n"
        "sys.stdin.read()\n"
        "pathlib.Path(sys.argv[2]).unlink()\n"
        "pathlib.Path(sys.argv[1]).write_text('{}')\n", encoding="utf-8")
    cfg["agents"]["codex"]["args"] = [str(script), "{output}", str(q / "late.request.json")]
    assert agent.answer_queue(echo=lambda s: None) == 0
    assert not list(q.iterdir())


def test_without_llm_nothing_is_launched(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "backend", lambda: "none")
    assert agent.answer_queue(echo=lambda s: None) == 0


def test_agent_only_handles_requests_of_the_current_step(tmp_path, monkeypatch):
    from src import db

    q = tmp_path / "queue"
    q.mkdir()
    _fake_assistant(tmp_path, monkeypatch, q)
    _request(q, "paused", "reading:other:0")
    conn = db.connect(tmp_path / "test.db")
    monkeypatch.setattr(llm, "backend", lambda conn=None: "skill")
    _, _ = llm.ask(conn, "macro", "s", "resume")
    results = []
    agent.run_until_answered(lambda: results.append(llm.ask(conn, "macro", "s", "resume")[1]))
    assert results == [None, {}]
    assert not (q / "paused.response.json").exists()
    agent.run_until_answered(lambda: None)
    assert not (q / "paused.response.json").exists()


def test_claude_stdin_strips_paid_keys_and_handles_missing_binary(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    cfg = _fake_assistant(tmp_path, monkeypatch, q)
    cfg["agents"]["claude"]["args"] = cfg["agents"]["codex"]["args"]
    monkeypatch.setattr(agent, "chosen", lambda: "claude")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")
    script = tmp_path / "fake_agent.py"
    script.write_text(script.read_text().replace("OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN"))
    _request(q, "a", "thesis:A")
    (q / "broken.request.json").write_text("{")
    assert agent.answer_queue() == 1
    assert "key=-" in (tmp_path / "calls.txt").read_text()
    _request(q, "b", "thesis:B")
    monkeypatch.setattr(agent, "executable", lambda name: str(tmp_path / "missing.exe"))
    assert agent.answer_queue() == 0
    assert (q / "b.request.json").exists()


def test_malformed_and_orphan_responses_never_enter_cache(tmp_path, monkeypatch):
    from src import db

    monkeypatch.setattr(llm, "queue_dir", lambda: tmp_path)
    conn = db.connect(tmp_path / "test.db")
    key, _ = llm.ask(conn, "thesis:X", "sys", "doc")
    resp = tmp_path / f"{key}.response.json"
    for bad in ("{}", "[]", "null", "{", '{"n":NaN}', '{"n":1e999}'):
        if bad == "{}":
            (tmp_path / f"{key}.request.json").unlink()
        resp.write_text(bad)
        assert llm.ask(conn, "thesis:X", "sys", "doc")[1] is None
        assert llm.cached(conn, key) is None and llm.pending() == 1
    resp.write_text('{"valid":true}', encoding="utf-8-sig")
    assert llm.ask(conn, "thesis:X", "sys", "doc")[1] == {"valid": True}


def test_antigravity_passes_prompt_as_arg_with_hydrogen_and_neon_models_and_strips_gemini_keys(tmp_path, monkeypatch):
    q = tmp_path / "queue"
    q.mkdir()
    script = tmp_path / "fake_agy.py"
    script.write_text(
        "import sys, re, pathlib, os\n"
        "argv = sys.argv[1:]\n"
        "model = argv[argv.index('--model') + 1]\n"
        "prompt_text = argv[argv.index('-p') + 1]\n"
        f"q = pathlib.Path({str(q)!r})\n"
        "for name in re.findall(r'- (\\S+)\\.request\\.json', prompt_text):\n"
        "    (q / f'{name}.response.json').write_text('{}')\n"
        f"open({str(tmp_path / 'agy_calls.txt')!r}, 'a').write("
        "f\"{model} gemini={os.getenv('GEMINI_API_KEY', '-')} google={os.getenv('GOOGLE_API_KEY', '-')}\\n\")\n",
        encoding="utf-8",
    )
    agent.load.cache_clear()
    cfg = json.loads(json.dumps(agent.load()))
    assert cfg["agents"]["antigravity"]["models"] == {
        "light": "gemini-4-hydrogen-medium",
        "strong": "gemini-4-neon-medium",
    }
    cfg["agents"]["antigravity"]["args"] = [str(script), "--model", "{model}", "-p", "{prompt}"]
    monkeypatch.setattr(agent, "load", lambda: cfg)
    monkeypatch.setattr(agent, "chosen", lambda: "antigravity")
    monkeypatch.setattr(agent, "executable", lambda name: sys.executable)
    monkeypatch.setattr(llm, "backend", lambda: "skill")
    monkeypatch.setattr(llm, "queue_dir", lambda: q)
    monkeypatch.setenv("GEMINI_API_KEY", "paid-gemini-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "paid-google-key")

    _request(q, "r1", "reading:0001:0")
    _request(q, "t1", "thesis:DECK")
    assert agent.answer_queue(echo=lambda s: None) == 2
    calls = (tmp_path / "agy_calls.txt").read_text(encoding="utf-8").splitlines()
    assert calls == [
        "gemini-4-hydrogen-medium gemini=- google=-",
        "gemini-4-neon-medium gemini=- google=-",
    ]
    assert agent.unanswered() == []


def test_assistant_env_drops_a_posix_home_on_windows(monkeypatch):
    """Launched from Git Bash, HOME=/c/Users/x hid Codex's trusted projects («Not inside a trusted directory»)."""
    import os
    from src.deep import agent

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("HOME", "/c/Users/someone")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    env = agent.assistant_env()
    assert "HOME" not in env and "OPENAI_API_KEY" not in env
    monkeypatch.setenv("HOME", r"C:\Users\someone")
    assert agent.assistant_env()["HOME"] == r"C:\Users\someone"

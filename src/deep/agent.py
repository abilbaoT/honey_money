"""Answers the DEEP queue with the coding assistant of the user's subscription (config/llm_agent.json).

There is no paid API: every LLM request of federales is a file in data/deep/queue/ and the assistant
(Codex by default, Antigravity or Claude Code) answers it following config/deep_prompts/deep_llm_skill.md, run without a window.
Light stages (readings, news) go to the cheap model and the rest to the better one. API keys are
removed from the assistant's environment so it always uses the subscription, never paid tokens.
"""
import glob
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, List, Optional

from src.deep import llm
from src.paths import app_home_dir, config_dir

CONFIG_PATH = config_dir() / "llm_agent.json"
SKILL_PATH = config_dir() / "deep_prompts" / "deep_llm_skill.md"
ROOT = app_home_dir()


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def chosen() -> str:
    """The assistant chosen in Ajustes, else the default of config/llm_agent.json."""
    from src import user_settings
    name = user_settings.stored().get("deep_agent") or load()["default_agent"]
    return name if name in load()["agents"] else load()["default_agent"]


def choices() -> Dict[str, str]:
    return {k: v["label"] for k, v in load()["agents"].items()}


def executable(name: str) -> Optional[str]:
    """Path of the assistant's program: DEEP_AGENT_PATH, the PATH, its Windows app package or a glob."""
    spec = load()["agents"][name]
    if os.getenv("DEEP_AGENT_PATH"):
        return os.getenv("DEEP_AGENT_PATH")
    found = shutil.which(spec["executable"])
    if found:
        return found
    if spec.get("appx_package") and os.name == "nt":
        try:       # the WindowsApps folder cannot be listed: ask Windows where the package lives
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"(Get-AppxPackage -Name {spec['appx_package']}).InstallLocation"],
                capture_output=True, text=True, timeout=30,
                creationflags=_no_window_flags()).stdout.strip().splitlines()
        except (OSError, subprocess.SubprocessError):
            out = []
        for loc in out:
            exe = Path(loc.strip()) / spec["appx_relative_path"]
            if exe.is_file():
                return str(exe)
    if spec.get("glob"):
        hits = sorted(glob.glob(os.path.expandvars(spec["glob"])), key=os.path.getmtime)
        if hits:
            return hits[-1]       # the newest installed version
    return None


def unanswered() -> List[Path]:
    q = llm.queue_dir()
    if not q.is_dir():
        return []
    return sorted(p for p in q.glob("*.request.json")
                  if not p.with_name(p.name.replace(".request.json", ".response.json")).is_file())


def tier(stage: str) -> str:
    return "light" if stage.split(":")[0] in load()["light_stages"] else "strong"


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def prompt(files: List[Path]) -> str:
    names = "\n".join(f"- {p.name}" for p in files)
    return (f"Ejecución automática de cola (NO leas PROJECT_MEMORY.md ni ROADMAP.md ni otros documentos del repositorio). "
            f"Sigue SOLO el archivo `{SKILL_PATH}` y contesta estas peticiones de `{llm.queue_dir()}` "
            f"escribiendo en disco cada <clave>.response.json y comprobando que el fichero existe:\n{names}\n"
            "No toques nada más: ni el código, ni la base de datos, ni las peticiones. No ejecutes `honey_money`.")


def _uses_prompt_arg(name: str) -> bool:
    return any("{prompt}" in a for a in load()["agents"][name]["args"])


def command(name: str, exe: str, model: str, text: str = "", output: str = "") -> List[str]:
    # Real paths: Codex refuses a path through a junction or symlink ("reparse point"), e.g. a data folder
    # moved to another disk and linked back.
    vals = {"project": str(ROOT.resolve()), "queue": str(llm.queue_dir().resolve()), "model": model, "prompt": text,
            "output": output}
    return [exe] + [a.format(**vals) for a in load()["agents"][name]["args"]]


def _answer_request(name: str, exe: str, model: str, req: Path, skill: str, env: Dict[str, str],
                    log_dir: Path, timeout: int) -> Optional[str]:
    """Send the complete request in stdin and publish Codex's JSON from the parent process."""
    response = req.with_name(req.name.replace(".request.json", ".response.json"))
    try:
        item = json.loads(req.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None  # The job was cancelled or another worker already consumed the request.
    text = ("Las reglas de contenido de deep-llm figuran abajo. La petición completa se entrega aquí. "
            "Devuelve un solo objeto JSON como mensaje final. No leas ni escribas archivos ni ejecutes herramientas. "
            f"\n\nSkill deep-llm:\n{skill}\n\nInstrucciones:\n{item['system']}\n\nPetición y evidencia:\n{item['user']}")
    log = log_dir / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{name}-{req.name.removesuffix('.request.json')}.log"
    try:
        with TemporaryDirectory(dir=log_dir) as scratch, log.open("w", encoding="utf-8") as out:
            output = Path(scratch).resolve() / "answer.json"
            proc = subprocess.run(command(name, exe, model, output=str(output)), input=text, encoding="utf-8",
                                  cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT,
                                  timeout=timeout, creationflags=_no_window_flags())
            if proc.returncode:
                return f"{req.name}: error {proc.returncode}; detalle en {log}"
            answer = llm.parse_json(output.read_text(encoding="utf-8-sig"))
            if req.is_file() and json.loads(req.read_text(encoding="utf-8")) == item and not response.exists():
                output.write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
                output.replace(response)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return f"{req.name}: {type(exc).__name__}; detalle en {log}"
    return None


def assistant_env(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Environment of an assistant process: without paid API keys, and on Windows without a POSIX `HOME`
    (Git Bash sets /c/Users/...), which keeps Codex from finding its own trusted projects and login."""
    cfg = cfg or load()
    strip = {k for a in cfg["agents"].values() for k in a["strip_env"]}
    env = {k: v for k, v in os.environ.items() if k not in strip}
    if os.name == "nt" and env.get("HOME", "").startswith("/"):
        env.pop("HOME")
    return env


def answer_queue(echo: Callable[[str], None] = print, *, requests: Optional[set[Path]] = None) -> int:
    """Runs the chosen assistant on the unanswered requests (cheap model for light stages, better
    model for the rest). Returns how many new answers it wrote."""
    if not llm.is_llm_enabled():
        return 0
    todo = [p for p in unanswered() if requests is None or p in requests]
    if not todo:
        return 0
    name = chosen()
    spec, cfg = load()["agents"][name], load()
    exe = executable(name)
    if not exe:
        echo(f"No encuentro {spec['label']} en este equipo: instálalo o elige otro asistente en Ajustes. "
             f"Las {len(todo)} peticiones siguen en {llm.queue_dir()}.")
        return 0
    groups: Dict[str, List[Path]] = {"light": [], "strong": []}
    for p in todo:
        try:
            item = json.loads(p.read_text(encoding="utf-8"))
            stage = item["stage"]
            if not all(isinstance(item[k], str) for k in ("stage", "system", "user")):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            echo(f"Petición ilegible: {p.name}")
            continue
        groups[tier(stage)].append(p)
    env = assistant_env(cfg)
    log_dir = llm.queue_dir().parent / "agent_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    for level, files in groups.items():
        if not files or not llm.is_llm_enabled():
            continue
        model = spec["models"][level]
        echo(f"{spec['label']} ({model}) contesta {len(files)} petición(es)…")
        if "{output}" in spec["args"]:
            skill = SKILL_PATH.read_text(encoding="utf-8")
            with ThreadPoolExecutor(max_workers=spec["parallel_requests"]) as executor:
                errors = executor.map(lambda req: _answer_request(name, exe, model, req, skill, env, log_dir,
                                                                  cfg["timeout_seconds"]), files)
                for error in errors:
                    if error:
                        echo(f"  {spec['label']}: {error}")
            continue
        log = log_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{name}-{level}.log"
        text = prompt(files)
        uses_arg = _uses_prompt_arg(name)
        io_kwargs: Dict[str, Any] = {"stdin": subprocess.DEVNULL} if uses_arg else {"input": text}
        with open(log, "w", encoding="utf-8") as out:
            try:
                res = subprocess.run(command(name, exe, model, text), text=True, encoding="utf-8",
                                     cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT,
                                     timeout=cfg["timeout_seconds"], creationflags=_no_window_flags(),
                                     **io_kwargs)
                code = res.returncode
            except subprocess.TimeoutExpired:
                code = "tiempo agotado"
            except OSError as exc:
                code = type(exc).__name__
        if code != 0:
            echo(f"  {spec['label']} terminó con error ({code}); detalle en {log}")
    done = sum(p.with_name(p.name.replace(".request.", ".response.")).is_file() for p in todo)
    echo(f"  {done} de {len(todo)} peticiones contestadas.")
    return done


def run_until_answered(step: Callable[[], None], echo: Callable[[str], None] = print) -> None:
    """Runs a federales step; while it leaves requests in the queue, lets the assistant answer them and
    runs the step again (it picks the answers up and may ask the next ones), up to max_rounds.

    Automatically retries up to `max_zero_retries` consecutive times when an assistant pass finishes
    with 0 newly written answers (avoids forcing the user to click multiple times on transient misses).
    """
    cfg = load()
    max_rounds = int(cfg["max_rounds"])
    max_zero_retries = int(cfg["max_zero_retries"])
    zero_streak = 0
    def run_step() -> set[Path]:
        pending: set[Path] = set()
        token = llm.requested.set(pending)
        try:
            step()
        finally:
            llm.requested.reset(token)
        return pending

    pending = run_step()
    for _ in range(max_rounds):
        if not pending or not llm.is_llm_enabled():
            return
        answered_now = answer_queue(echo, requests=pending)
        if answered_now > 0:
            zero_streak = 0
        else:
            zero_streak += 1
            if zero_streak > max_zero_retries:
                echo(f"El asistente no contestó nuevas peticiones tras {zero_streak} intentos; se detiene la cola.")
                return
            echo(f"  Reintentando automáticamente ({zero_streak}/{max_zero_retries}) las peticiones pendientes…")
        pending = run_step()
    if pending:
        echo(f"Quedan {len(pending)} peticiones tras {max_rounds} vueltas; vuelve a lanzar la tarea.")

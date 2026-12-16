"""FastAPI application for the local federales web interface."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Undefined

from src.db import connect, resolve_path
from src.deep import fmt as F
from src.portfolio import store as pf_store
from src.portfolio.market import industry_label, sector_label
from src.screening.config.settings import settings
from src.ui import data as D
from src.ui.jobs import TaskConflictError, job_manager
from src.ui.registry import get_module, nav_blocks


UI_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = UI_DIR / "templates"
STATIC_DIR = UI_DIR / "static"

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_TICKER = re.compile(r"^[A-Za-z0-9.-]{1,12}$")


# ---------------------------------------------------------------------------
# Locale-aware display filters (no business logic; presentation only)
# ---------------------------------------------------------------------------

def _fmt_pct(v: Any, dec: int = 1, signed: bool = False) -> str:
    if v is None or isinstance(v, Undefined) or v == "":
        return "—"
    try:
        f = float(v) * 100.0
    except (TypeError, ValueError):
        return "—"
    from src import i18n
    s = f"{f:+.{dec}f}" if signed else f"{f:.{dec}f}"
    if i18n.active_lang() == "en":
        return s + "%"
    return s.replace(".", ",") + "\u00a0%"


def _fmt_pts(v: Any, dec: int = 2, signed: bool = False) -> str:
    if v is None or isinstance(v, Undefined) or v == "":
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    from src import i18n
    s = f"{f:+.{dec}f}" if signed else f"{f:.{dec}f}"
    if i18n.active_lang() == "en":
        return s + "%"
    return s.replace(".", ",") + "\u00a0%"


def _fmt_usd(v: Any, dec: int = 2, signed: bool = False) -> str:
    if v is None or isinstance(v, Undefined) or v == "":
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    from src import i18n
    return i18n.fmt_money_usd(f, decimals=dec, sign=signed) or "—"


def _fmt_eur(v: Any, dec: int = 2, signed: bool = False) -> str:
    if v is None or isinstance(v, Undefined) or v == "":
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    from src import i18n
    return i18n.fmt_money_eur(f, decimals=dec, sign=signed) or "—"


def _fmt_num(v: Any, dec: int = 2, signed: bool = False) -> str:
    if v is None or isinstance(v, Undefined) or v == "":
        return "—"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "—"
    from src import i18n
    s = f"{f:+.{dec}f}" if signed else f"{f:.{dec}f}"
    return s if i18n.active_lang() == "en" else s.replace(".", ",")


_STATES_ES = {
    "estres": "estrés", "panico": "pánico", "ensanchandose": "ensanchándose", "estrechandose": "estrechándose",
    "empinandose_tras_inversion": "empinándose tras una inversión", "sin_dato": "sin dato", "correccion": "corrección",
    "bajo_media_200": "bajo la media de 200 sesiones", "mercado_bajista": "mercado bajista", "invertida": "invertida",
    "altos": "alto", "bajos": "bajo", "medios": "medio", "neutral": "normal", "moderados": "moderado",
}

_TERMS_ES = {
    "HIGH": "Alta",
    "MEDIUM": "Media",
    "LOW": "Baja",
    "STRONG": "Fuerte",
    "WEAK": "Débil",
    "MODERATE": "Moderada",
    "AVAILABLE": "Disponible",
    "PENDING": "Pendiente",
    "FILLED": "Ejecutado",
    "BLOCKED": "Bloqueada",
    "NORMAL": "Normal",
    "EXTENDED": "Extendida",
    "HIGHLY_EXTENDED": "Muy extendida",
    "OVEREXTENDED": "Sobreextendida",
    "OVERSOLD": "Sobreventa",
    "BROKEN_RESISTANCE": "Resistencia rota",
    "BROKEN_SUPPORT": "Soporte roto",
    "OUTPERFORMING": "Superando al índice",
    "UNDERPERFORMING": "Por debajo del índice",
    "INLINE": "En línea con el índice",
    "UPTREND": "Tendencia alcista",
    "STRONG_UPTREND": "Tendencia alcista fuerte",
    "DOWNTREND": "Tendencia bajista",
    "STRONG_DOWNTREND": "Tendencia bajista fuerte",
    "RANGE": "Rango lateral",
    "TRANSITION": "Transición",
    "TREND_BROKEN": "Fin de tendencia",
    "EARLY_WARNING": "Aviso temprano",
    "INTACT": "Tendencia intacta",
    "INSUFFICIENT_DATA": "Sin datos suficientes",
    "INITIAL": "Inicial",
    "PULLBACK": "Retroceso",
    "AVERAGE_DOWN": "Promediación",
    "PYRAMID": "Piramidación",
    "green": "Verde",
    "amber": "Ámbar",
    "red": "Rojo",
    "none": "Sin dato",
    "GREEN": "Verde",
    "AMBER": "Ámbar",
    "RED": "Rojo",
}


def _fmt_term_es(v: Any) -> str:
    from src import i18n
    from src.labels import DEEP_STAGE_LABELS, deep_stage_label

    s = str(v or "").strip()
    if not s:
        return "—"
    if s in _TERMS_ES:
        return i18n.t(f"labels.terms.{s}", default=_TERMS_ES[s])
    if s.upper() in _TERMS_ES:
        return i18n.t(f"labels.terms.{s.upper()}", default=_TERMS_ES[s.upper()])
    if s in DEEP_STAGE_LABELS:
        return deep_stage_label(s)
    return s.replace("_", " ")


def _fmt_state(v: Any) -> str:
    """Internal state codes (estrechandose, sin_dato…) translated to the active language."""
    from src import i18n

    s = str(v or "")
    if s in _STATES_ES:
        return i18n.t(f"labels.states.{s}", default=_STATES_ES[s])
    return s.replace("_", " ")


def _fmt_date(v: Any) -> str:
    from src import i18n

    return i18n.fmt_date_short(v)


def _fmt_plan_status(v: Any) -> str:
    from src.technical.report import STATUS_ES

    return STATUS_ES.get(str(v or ""), str(v or "—"))


def _to_json_safe(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def _opt_float(raw: Optional[str]) -> Optional[float]:
    if raw is None or not str(raw).strip():
        return None
    return float(str(raw).strip().replace(",", "."))


def _redirect_msg(url: str, msg: str = "", err: str = "") -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if err:
        return RedirectResponse(f"{url}{sep}err={quote(err)}", status_code=303)
    if msg:
        return RedirectResponse(f"{url}{sep}msg={quote(msg)}", status_code=303)
    return RedirectResponse(url, status_code=303)


def create_app(
    auto_update: bool = False,
    auto_shutdown: bool = False,
    shutdown_enabled: bool = False,
    shutdown_callback: Optional[Callable[[], None]] = None,
    heartbeat_timeout_seconds: float = 65.0,
    demo_mode: bool = False,
) -> FastAPI:
    is_demo = bool(demo_mode or os.getenv("HONEY_MONEY_DEMO") == "1")
    hb_state: Dict[str, Any] = {
        "last_seen": None,
        "stop_event": threading.Event(),
        "shutdown_triggered": False,
    }

    def _trigger_shutdown() -> None:
        if hb_state["shutdown_triggered"]:
            return
        hb_state["shutdown_triggered"] = True
        hb_state["stop_event"].set()
        if shutdown_callback is not None:
            shutdown_callback()
        elif shutdown_enabled or auto_shutdown:
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            except OSError:
                pass

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        # Clean orphaned LLM queue files gently at real startup (never in demo mode)
        if auto_update and not is_demo:
            try:
                from src.db import db_path
                from src.deep import llm as _deep_llm
                if db_path().is_file():
                    with connect() as _c:
                        _deep_llm.prune_orphan_queue_files(_c)
                    # Weekly background disk cache pruning (non-blocking, respects 7-day cadence)
                    def _bg_prune():
                        try:
                            from src.monitoring.maintenance import prune_disk_caches
                            with connect() as _cm:
                                prune_disk_caches(conn=_cm)
                        except Exception:
                            pass
                    threading.Thread(target=_bg_prune, daemon=True, name="hm-cache-prune").start()
                if "global:update" not in job_manager.active_scopes():
                    job_manager.start(
                        action="update_full",
                        label="Actualización automática inicial (Macro y seguidas)",
                        cli_args=["macro", "--include-tracked"],
                        scope_key="global:update",
                    )
            except Exception:
                pass
        if auto_shutdown:
            def _watch_heartbeat() -> None:
                stop_ev = hb_state["stop_event"]
                while not stop_ev.wait(5.0):
                    last_ts = hb_state["last_seen"]
                    if last_ts is None:
                        continue
                    idle = time.monotonic() - float(last_ts)
                    if idle >= float(heartbeat_timeout_seconds) and job_manager.running_count() == 0:
                        _trigger_shutdown()
                        return
            threading.Thread(target=_watch_heartbeat, daemon=True, name="hm-heartbeat").start()
        try:
            yield
        finally:
            hb_state["stop_event"].set()

    app = FastAPI(title="Honey Money", docs_url=None, redoc_url=None, lifespan=_lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    from src import i18n

    @app.middleware("http")
    async def _i18n_middleware(request: Request, call_next):
        q_lang = request.query_params.get("lang")
        with i18n.language_context(q_lang):
            return await call_next(request)

    from src.labels import projection_bias_label, reconcile_verdict_label, thesis_state_label

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["t"] = i18n.t
    templates.env.globals["choose"] = i18n.choose
    templates.env.globals["current_lang"] = i18n.active_lang
    templates.env.globals["supported_langs"] = i18n.SUPPORTED_LANGS
    templates.env.filters["pct"] = _fmt_pct
    templates.env.filters["clean_text"] = F.clean_text
    templates.env.filters["sector"] = sector_label
    templates.env.filters["industry"] = industry_label
    templates.env.filters["strategy"] = D.strategy_label
    templates.env.filters["thesis_state_label"] = thesis_state_label
    templates.env.filters["reconcile_verdict_label"] = reconcile_verdict_label
    templates.env.filters["projection_bias_label"] = projection_bias_label
    templates.env.filters["state"] = _fmt_state
    templates.env.filters["term_es"] = _fmt_term_es
    templates.env.filters["date_short"] = _fmt_date
    from src.user_settings import NO_LLM_BLIND_SPOTS
    templates.env.globals["no_llm_blind_spots"] = NO_LLM_BLIND_SPOTS
    templates.env.filters["plan_status"] = _fmt_plan_status
    templates.env.filters["pts"] = _fmt_pts
    templates.env.filters["usd"] = _fmt_usd
    templates.env.filters["eur"] = _fmt_eur
    templates.env.filters["num"] = _fmt_num
    from src.labels import stage_color, stage_label
    templates.env.filters["stage_label"] = stage_label
    templates.env.filters["stage_color"] = stage_color
    templates.env.filters["tojson_safe"] = _to_json_safe

    def _ctx(request: Request, active: str, page_title: str, **extra: Any) -> Dict[str, Any]:
        from src.deep import llm as deep_llm

        return {
            "request": request,
            "active_slug": active,
            "page_title": page_title,
            "nav_blocks": nav_blocks(),
            "running_jobs": job_manager.running_count(),
            "active_scopes": job_manager.active_scopes(),
            "llm_queue": D.llm_queue_state(job_manager.running_count() > 0),
            "llm_enabled": deep_llm.is_llm_enabled(),
            "llm_mode_label": deep_llm.mode_label(deep_llm.mode()),
            "auto_shutdown_enabled": bool(auto_shutdown),
            "shutdown_enabled": bool(shutdown_enabled or auto_shutdown),
            "demo_mode": is_demo,
            "today_iso": date.today().isoformat(),
            "flash_msg": request.query_params.get("msg", ""),
            "flash_err": request.query_params.get("err", ""),
            **extra,
        }

    # --- App lifecycle: browser heartbeat & explicit shutdown ---
    @app.post("/settings/language")
    def settings_language_toggle(
        request: Request,
        lang: str = Form("es"),
        next_url: str = Form(""),
    ):
        from src import user_settings

        code = i18n.normalize_lang(lang) or i18n.DEFAULT_LANG
        with connect() as conn:
            user_settings.save(conn, {"ui_language": code})
        target = next_url.strip()
        if not (target.startswith("/") and not target.startswith("//")):
            ref = request.headers.get("referer") or ""
            if ref:
                from urllib.parse import urlsplit

                sp = urlsplit(ref)
                cand = sp.path + (f"?{sp.query}" if sp.query else "")
                target = cand if (cand.startswith("/") and not cand.startswith("//")) else "/"
            else:
                target = "/"
        return RedirectResponse(target, status_code=303)

    @app.post("/api/heartbeat")
    def api_heartbeat():
        hb_state["last_seen"] = time.monotonic()
        return JSONResponse({
            "ok": True,
            "auto_shutdown": bool(auto_shutdown),
            "running_jobs": job_manager.running_count(),
        })

    @app.post("/api/shutdown")
    def api_shutdown():
        if not (shutdown_enabled or auto_shutdown or shutdown_callback is not None):
            return JSONResponse({"ok": True, "simulated": True, "message": "Cierre simulado en modo de prueba."})
        threading.Timer(0.25, _trigger_shutdown).start()
        return JSONResponse({"ok": True, "message": "Cerrando Honey Money… ya puedes cerrar esta pestaña."})

    # --- Dashboard (2 tabs: Resumen & Desde tu última revisión) ---
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, tab: str = "resumen"):
        active_tab = tab if tab in ("resumen", "revision") else "resumen"
        summary = D.load_dashboard_summary()
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            _ctx(request, "dashboard", "Inicio", summary=summary, active_tab=active_tab),
        )

    # --- Macro ---
    @app.get("/macro", response_class=HTMLResponse)
    def macro_page(request: Request, cutoff: Optional[str] = None, years: int = 3):
        years = max(1, min(years, 10))
        view = D.load_macro_view(cutoff=cutoff, years=years)
        return templates.TemplateResponse(
            request,
            "macro.html",
            _ctx(request, "macro", "Macro y clima de mercado", view=view),
        )

    # --- FAST ---
    @app.get("/fast", response_class=HTMLResponse)
    def fast_page(request: Request, run: Optional[str] = None):
        view = D.load_fast_run_view(run_name=run)
        return templates.TemplateResponse(
            request,
            "fast.html",
            _ctx(request, "fast", "FAST · Filtro y puntuación", view=view),
        )

    @app.get("/api/fast/{run_name}/companies")
    def api_fast_companies(run_name: str):
        if not _SAFE_TOKEN.match(run_name):
            raise HTTPException(status_code=400, detail="Nombre de corte inválido")
        view = D.load_fast_run_view(run_name=run_name)
        if not view["available"] or view["selected"]["name"] != run_name:
            raise HTTPException(status_code=404, detail="Corte FAST no encontrado")
        return JSONResponse({"companies": view["companies"]})

    # --- DEEP ---
    @app.get("/deep", response_class=HTMLResponse)
    def deep_index(request: Request, strategy: Optional[str] = None, all_versions: bool = False):
        view = D.list_deep_analyses(strategy_filter=strategy or None, latest_only=not all_versions)
        optimism_watch: List[Dict[str, Any]] = []
        try:
            from src.study import track_record as TR
            with connect() as _c:
                cal = TR.load_projection_calibration(_c, include_controls=False, include_xbrl=False)
                optimism_watch = list(cal.get("upside_notes") or [])
        except Exception:
            optimism_watch = []
        return templates.TemplateResponse(
            request,
            "deep_index.html",
            _ctx(
                request,
                "deep",
                "DEEP · Análisis fundamental",
                view=view,
                all_versions=all_versions,
                optimism_watch=optimism_watch,
            ),
        )

    @app.post("/deep/cancel")
    def deep_cancel(cik: str = Form(...), strategy_id: str = Form(...), ticker: str = Form("")):
        from src.deep.current import in_progress_analyses
        from src.deep.run import discard_unfinished

        conn = connect()
        try:
            live = [a for a in in_progress_analyses(conn) if a["cik"] == cik and a["strategy_id"].upper() == strategy_id.upper()]
            if any(a.get("running") for a in live):
                return _redirect_msg("/deep", err=f"{ticker or cik}: el análisis se está ejecutando; espera a que termine o cancela la tarea.")
            removed = discard_unfinished(conn, cik, strategy_id)
        finally:
            conn.close()
        if not removed:
            return _redirect_msg("/deep", err=f"{ticker or cik}: no hay análisis a medias que cancelar.")
        return _redirect_msg("/deep", msg=f"{ticker or cik} ({D.strategy_label(strategy_id)}): análisis a medias cancelado. Si lo relanzas, empezará de cero.")

    @app.post("/deep/mark-read")
    def deep_mark_read(analysis_ids: str = Form(""), return_to: str = Form("/")):
        from src.monitoring.triggers import mark_deep_read

        dest = return_to if return_to.startswith("/") else "/"
        ids = [int(tok) for tok in re.split(r"[\s,]+", analysis_ids.strip()) if tok.isdigit()]
        if ids:
            conn = connect()
            try:
                mark_deep_read(conn, ids)
            finally:
                conn.close()
        return RedirectResponse(dest, status_code=303)

    @app.get("/deep/{analysis_id}", response_class=HTMLResponse)
    def deep_detail(request: Request, analysis_id: int):
        """Renders the DEEP sheet directly inside the unified Vista 360° (HTTP 200, no separate layout)."""
        from src.monitoring.triggers import mark_deep_read

        conn = connect()
        try:
            row = conn.execute(
                "SELECT a.id, a.cik, a.strategy_id, a.cutoff, c.ticker "
                "FROM analysis a JOIN company c ON c.cik = a.cik WHERE a.id = ?",
                (analysis_id,),
            ).fetchone()
            if row:
                mark_deep_read(conn, [int(row["id"])])
        finally:
            conn.close()
        if not row:
            raise HTTPException(status_code=404, detail="Análisis DEEP no encontrado")
        tok = (row["ticker"] or row["cik"]).upper()
        view_360 = D.load_company_360_view(
            ticker_or_cik=tok,
            strategy_id=row["strategy_id"] or None,
            analysis_id=analysis_id,
            active_tab="deep",
        )
        if view_360 and view_360.get("deep_view"):
            return templates.TemplateResponse(
                request,
                "company_360.html",
                _ctx(request, "deep", f"{view_360['ticker']} — DEEP ({row['cutoff']})", view=view_360),
            )
        view = D.load_deep_company_view(analysis_id)
        if not view:
            raise HTTPException(status_code=404, detail="Análisis DEEP no encontrado")
        return templates.TemplateResponse(
            request,
            "deep_detail.html",
            _ctx(request, "deep", f"{view['ticker']} — DEEP ({view['cutoff']})", view=view),
        )

    @app.get("/deep/{analysis_id}/diff", response_class=HTMLResponse)
    def deep_diff_page(request: Request, analysis_id: int, prev: Optional[int] = None):
        view = D.load_deep_diff_view(analysis_id, prev_analysis_id=prev)
        if not view:
            raise HTTPException(status_code=404, detail="Análisis DEEP no encontrado")
        return templates.TemplateResponse(
            request,
            "deep_diff.html",
            _ctx(request, "deep", f"{view['ticker']} — Diferencias DEEP", view=view),
        )

    @app.post("/deep/{analysis_id}/reconcile")
    def deep_reconcile_trigger(request: Request, analysis_id: int, prev: Optional[int] = Form(None)):
        from src.deep import llm as deep_llm, reconcile as REC

        dest = f"/deep/{analysis_id}/diff" + (f"?prev={prev}" if prev else "")
        conn = connect()
        try:
            row = conn.execute(
                "SELECT a.id, a.cik, a.strategy_id, c.ticker FROM analysis a JOIN company c ON c.cik = a.cik WHERE a.id = ?",
                (analysis_id,),
            ).fetchone()
            if not row:
                return _redirect_msg("/deep", err="Análisis DEEP no encontrado.")
            pid = prev or REC.previous_analysis_id(conn, row["cik"], row["strategy_id"], analysis_id)
            if not pid:
                return _redirect_msg(f"/deep/{analysis_id}", err="No existe un análisis anterior de la misma estrategia para comparar.")
            diff = REC.compute_diff(conn, pid, analysis_id)
            if not REC.needs_llm_reconciliation(diff):
                return _redirect_msg(dest, msg="La comparación numérica no detecta cambios relevantes; no hace falta reconciliación con LLM.")
            llm_on = deep_llm.is_llm_enabled(conn)
            if not llm_on:
                REC.reconcile(conn, analysis_id, prev_analysis_id=pid, run_llm=False)
                return _redirect_msg(dest, msg="Diferencias numéricas actualizadas (modo mecánico activo).")

            cli_args = ["deep", "reconcile", "--analysis-id", str(analysis_id), "--prev-id", str(pid)]
            scope = f"pair:{row['cik']}:{row['strategy_id']}"
            try:
                job = job_manager.start(
                    action="deep_reconcile",
                    label=f"Conciliación DEEP ({row['ticker']})",
                    cli_args=cli_args,
                    scope_key=scope,
                    cik=row["cik"],
                    strategy_id=row["strategy_id"],
                    ticker=row["ticker"],
                    result_url=dest,
                )
            except TaskConflictError as exc:
                if request.headers.get("HX-Request"):
                    return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "conflict_msg": str(exc)})
                return _redirect_msg(dest, err=str(exc))

            if request.headers.get("HX-Request"):
                return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "job": job.to_dict()})
            return _redirect_msg(dest, msg=f"Tarea iniciada en segundo plano: Conciliación DEEP ({row['ticker']}).")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    # --- Technical ---
    @app.get("/technical", response_class=HTMLResponse)
    def technical_page(request: Request, ticker: Optional[str] = None, strategy: Optional[str] = None):
        view = D.load_technical_view(ticker=ticker, strategy_id=strategy)
        return templates.TemplateResponse(
            request,
            "technical.html",
            _ctx(request, "technical", "Análisis técnico y plan de entrada", view=view),
        )

    # --- Watchlist (Phase 3) ---
    @app.get("/watchlist", response_class=HTMLResponse)
    def watchlist_page(request: Request):
        view = D.load_watchlist_view()
        return templates.TemplateResponse(
            request,
            "watchlist.html",
            _ctx(request, "watchlist", "Watchlist · Lista de seguimiento", view=view),
        )

    @app.post("/watchlist/add")
    def watchlist_add(
        ticker: str = Form(...),
        strategy_id: str = Form(""),
        target_price: Optional[str] = Form(None),
        notes: str = Form(""),
        return_to: str = Form("/watchlist"),
    ):
        dest = return_to if return_to.startswith("/") else "/watchlist"
        conn = connect()
        try:
            tk_clean = ticker.strip().upper()
            sid_clean = strategy_id.strip()
            if "|" in tk_clean:
                tk_clean, sid_from_sel = tk_clean.split("|", 1)
                if not sid_clean:
                    sid_clean = sid_from_sel
            item = pf_store.add_to_watchlist(
                conn,
                ticker_or_cik=tk_clean,
                strategy_id=sid_clean,
                target_price=_opt_float(target_price),
                notes=notes,
            )
            return _redirect_msg(dest, msg=f"{item['ticker']} ({D.strategy_label(item['strategy_id'])}) añadida a Watchlist.")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.post("/watchlist/{item_id}/update")
    def watchlist_update(
        item_id: int,
        target_price: Optional[str] = Form(None),
        notes: str = Form(""),
    ):
        conn = connect()
        try:
            it = pf_store.update_watchlist_item(conn, item_id, target_price=_opt_float(target_price), notes=notes)
            return _redirect_msg("/watchlist", msg=f"{it['ticker']} actualizada en Watchlist.")
        except Exception as exc:
            return _redirect_msg("/watchlist", err=str(exc))
        finally:
            conn.close()

    @app.post("/watchlist/{item_id}/archive")
    def watchlist_archive(item_id: int, reason: str = Form("")):
        conn = connect()
        try:
            it = pf_store.archive_watchlist_item(conn, item_id, reason=reason)
            return _redirect_msg("/watchlist", msg=f"{it['ticker']} archivada de la Watchlist.")
        except Exception as exc:
            return _redirect_msg("/watchlist", err=str(exc))
        finally:
            conn.close()

    @app.post("/watchlist/{item_id}/reactivate")
    def watchlist_reactivate(item_id: int):
        conn = connect()
        try:
            it = pf_store.reactivate_watchlist_item(conn, item_id)
            return _redirect_msg("/watchlist", msg=f"{it['ticker']} reactivada en Watchlist.")
        except Exception as exc:
            return _redirect_msg("/watchlist", err=str(exc))
        finally:
            conn.close()

    # --- Portfolio (3 tabs: Posiciones, Rentabilidad y análisis, Dinero nuevo) ---
    @app.get("/portfolio/export.csv")
    def portfolio_export_csv(format: str = "excel"):
        from src.portfolio.export import export_portfolio_csv

        conn = connect()
        try:
            fname, content = export_portfolio_csv(conn, fmt=format)
        finally:
            conn.close()
        return Response(
            content=content.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/portfolio", response_class=HTMLResponse)
    def portfolio_page(
        request: Request,
        tab: str = "posiciones",
        prefill_ticker: str = "",
        prefill_strategy: str = "",
        amount: float = 1000.0,
        currency: str = "EUR",
        strategy: Optional[str] = None,
    ):
        active_tab = tab if tab in ("posiciones", "rentabilidad", "dinero-nuevo") else "posiciones"
        view = D.load_portfolio_view()
        alloc_view = (
            D.load_allocate_view(amount=amount, currency=currency, strategy_filter=strategy or None)
            if active_tab == "dinero-nuevo"
            else None
        )
        return templates.TemplateResponse(
            request,
            "portfolio.html",
            _ctx(
                request,
                "portfolio",
                "Cartera",
                view=view,
                alloc_view=alloc_view,
                active_tab=active_tab,
                prefill_ticker=prefill_ticker.upper(),
                prefill_strategy=prefill_strategy,
            ),
        )

    @app.get("/api/portfolio/autofill")
    def api_portfolio_autofill(ticker: str, trade_date: Optional[str] = None):
        tk = ticker.strip().upper()
        if not tk or not _SAFE_TICKER.match(tk):
            raise HTTPException(status_code=400, detail="Ticker inválido")
        conn = connect()
        try:
            info = pf_store.lookup_autofill(conn, tk, trade_date=trade_date, online=False)
            return JSONResponse(info)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        finally:
            conn.close()

    @app.get("/api/portfolio/price-check")
    def api_portfolio_price_check(ticker: str, trade_date: str = "", price_usd: str = ""):
        conn = connect()
        try:
            tk_clean = ticker.strip().upper().split("|", 1)[0]
            td = trade_date or date.today().isoformat()
            px = float(price_usd.replace(",", "."))
            warn = pf_store.check_trade_price(conn, tk_clean, td, px, online=False)
            if warn is None and not os.getenv("PYTEST_CURRENT_TEST"):
                # Brand-new external ticker not yet in local cache: fetch close once online so BUY is checked like SELL
                try:
                    warn = pf_store.check_trade_price(conn, tk_clean, td, px, online=True)
                except Exception:
                    warn = None
            return JSONResponse({"warning": warn["message"] if warn else None})
        except ValueError:
            return JSONResponse({"warning": None})     # the trade form reports invalid input itself
        finally:
            conn.close()

    @app.post("/portfolio/trade")
    def portfolio_trade(
        ticker: str = Form(...),
        trade_type: str = Form("BUY"),
        trade_date: str = Form(""),
        shares: str = Form(...),
        price_usd: str = Form(...),
        strategy_id: str = Form(""),
        entry_mode: str = Form(""),
        fx_eurusd: str = Form(""),
        commission_usd: str = Form(""),
        notes: str = Form(""),
        close_reason: str = Form(""),
        exit_reason: str = Form(""),
        target_weight_pct: str = Form(""),
        cash_source: str = Form("new_money"),
        price_confirmed: str = Form(""),
        return_to: str = Form("/portfolio"),
    ):
        dest = return_to if return_to.startswith("/") else "/portfolio"
        conn = connect()
        try:
            tk_clean = ticker.strip().upper()
            sid_clean = strategy_id.strip()
            # Support unified selector value "TICKER|STRATEGY_ID"
            if "|" in tk_clean:
                tk_clean, sid_from_sel = tk_clean.split("|", 1)
                if not sid_clean:
                    sid_clean = sid_from_sel
            if entry_mode.strip().lower() == "external":
                sid_clean = "EXTERNAL"

            px = float(price_usd.replace(",", "."))
            is_sell = str(trade_type or "").strip().upper() == "SELL"
            if not is_sell and entry_mode.strip().lower() != "external" and sid_clean and sid_clean != "EXTERNAL":
                from src.portfolio.metrics import deep_snapshot_for_pair
                from src.portfolio.market import resolve_us_company
                try:
                    comp_chk = resolve_us_company(conn, tk_clean)
                    has_open = conn.execute(
                        "SELECT 1 FROM portfolio_position WHERE cik=? AND status='open' LIMIT 1",
                        (comp_chk["cik"],),
                    ).fetchone()
                    if has_open is None:
                        snap_chk = deep_snapshot_for_pair(conn, comp_chk["cik"], sid_clean, px, trade_date or date.today().isoformat())
                        max_p_chk = snap_chk.get("max_acceptable_price")
                        if max_p_chk is not None and px > float(max_p_chk):
                            return _redirect_msg(
                                dest,
                                err=f"{tk_clean} supera su precio máximo aceptable DEEP ({_fmt_usd(max_p_chk)} frente a {_fmt_usd(px)}). No se puede añadir como nueva entrada de estrategia.",
                            )
                except ValueError:
                    pass
            if price_confirmed != "1":
                td_chk = trade_date or date.today().isoformat()
                warn = pf_store.check_trade_price(conn, tk_clean, td_chk, px, online=False)
                if warn is None and not os.getenv("PYTEST_CURRENT_TEST"):
                    try:
                        warn = pf_store.check_trade_price(conn, tk_clean, td_chk, px, online=True)
                    except Exception:
                        warn = None
                if warn:
                    return _redirect_msg(dest, err=warn["message"] + " No se ha registrado: vuelve a enviarla y confirma el aviso.")
            tw_raw = _opt_float(target_weight_pct)
            tw = (tw_raw / 100.0) if tw_raw is not None else None
            comm_opt = _opt_float(commission_usd)
            res = pf_store.record_trade(
                conn,
                ticker_or_cik=tk_clean,
                trade_type=trade_type,
                trade_date=trade_date or date.today().isoformat(),
                shares=float(shares.replace(",", ".")),
                price_usd=px,
                strategy_id=sid_clean or None,
                fx_eurusd=_opt_float(fx_eurusd),
                commission_usd=comm_opt,
                notes=notes,
                close_reason=close_reason,
                exit_reason=exit_reason,
                target_weight=tw,
                require_exit_reason=is_sell,
                online=False,
                cash_source=cash_source,
            )
            tr = res["trade"]
            kind_es = "Compra" if tr["trade_type"] == "BUY" else "Venta"
            cash_note = ""
            if res.get("new_cash_eur") is not None:
                cash_note = f" Liquidez actualizada a {_fmt_eur(res['new_cash_eur'], 2)}."
            return _redirect_msg(
                dest,
                msg=f"{kind_es} registrada: {_fmt_num(tr['shares'], 4).rstrip('0').rstrip(',')} acc. de {tr['ticker']} a {_fmt_usd(tr['price_usd'])}.{cash_note}",
            )
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.post("/portfolio/trade/{trade_id}/void")
    def portfolio_trade_void(trade_id: int, return_to: str = Form("/portfolio?tab=rentabilidad")):
        dest = return_to if return_to.startswith("/") else "/portfolio?tab=rentabilidad"
        conn = connect()
        try:
            pos = pf_store.void_trade(conn, trade_id)
            cash_note = ""
            if pos.get("new_cash_eur") is not None:
                cash_note = f" Liquidez restaurada a {_fmt_eur(pos['new_cash_eur'], 2)}."
            return _redirect_msg(dest, msg=f"Operación #{trade_id} anulada en {pos['ticker']}.{cash_note}")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.post("/portfolio/position/{position_id}/strategy")
    def portfolio_assign_strategy(position_id: int, strategy_id: str = Form(...)):
        conn = connect()
        try:
            pos = pf_store.assign_position_strategy(conn, position_id, strategy_id)
            return _redirect_msg("/portfolio", msg=f"Estrategia {D.strategy_label(pos['strategy_id'])} asignada a {pos['ticker']}.")
        except Exception as exc:
            return _redirect_msg("/portfolio", err=str(exc))
        finally:
            conn.close()

    @app.post("/portfolio/split")
    def portfolio_split(
        ticker: str = Form(...),
        split_date: str = Form(...),
        ratio: str = Form(...),
    ):
        conn = connect()
        try:
            sp = pf_store.record_split(conn, ticker, split_date, float(ratio.replace(",", ".")), source="manual")
            return _redirect_msg("/portfolio", msg=f"Split {sp['ratio']:g}:1 registrado para {sp['ticker']} ({sp['split_date']}).")
        except Exception as exc:
            return _redirect_msg("/portfolio", err=str(exc))
        finally:
            conn.close()

    @app.post("/portfolio/dividend/manual")
    def portfolio_dividend_manual(
        ticker: str = Form(...),
        ex_date: str = Form(...),
        amount_per_share_usd: str = Form(...),
        shares_at_ex: str = Form(""),
        withholding_pct: str = Form("15"),
        fx_eurusd: str = Form(""),
    ):
        conn = connect()
        try:
            wh = (float(withholding_pct.replace(",", ".")) / 100.0) if withholding_pct.strip() else None
            dv = pf_store.record_manual_dividend(
                conn,
                ticker_or_cik=ticker,
                ex_date=ex_date,
                amount_per_share_usd=float(amount_per_share_usd.replace(",", ".")),
                shares_at_ex=_opt_float(shares_at_ex),
                withholding_rate=wh,
                fx_eurusd=_opt_float(fx_eurusd),
                online=False,
            )
            return _redirect_msg("/portfolio", msg=f"Dividendo registrado: {dv['ticker']} ({dv['net_usd']:.2f} $ netos).")
        except Exception as exc:
            return _redirect_msg("/portfolio", err=str(exc))
        finally:
            conn.close()

    @app.post("/portfolio/dividend/{div_id}/decide")
    def portfolio_dividend_decide(
        div_id: int,
        action: str = Form(...),
        withholding_pct: str = Form(""),
        amount_per_share_usd: str = Form(""),
        fx_eurusd: str = Form(""),
    ):
        conn = connect()
        try:
            wh = (float(withholding_pct.replace(",", ".")) / 100.0) if withholding_pct.strip() else None
            dv = pf_store.decide_dividend(
                conn,
                div_id=div_id,
                action=action,
                withholding_rate=wh,
                amount_per_share_usd=_opt_float(amount_per_share_usd),
                fx_eurusd=_opt_float(fx_eurusd),
            )
            label = "confirmado" if dv["status"] == "confirmed" else "descartado"
            return _redirect_msg("/portfolio", msg=f"Dividendo de {dv['ticker']} ({dv['ex_date']}) {label}.")
        except Exception as exc:
            return _redirect_msg("/portfolio", err=str(exc))
        finally:
            conn.close()

    # --- Settings (2 tabs: Tus ajustes & Calidad de datos SEC) ---
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, tab: str = "general"):
        active_tab = tab if tab in ("general", "datos") else "general"
        view = D.load_settings_health_view()
        return templates.TemplateResponse(
            request,
            "settings.html",
            _ctx(request, "settings", "Ajustes", view=view, user=D.load_user_settings_view(), active_tab=active_tab),
        )

    @app.post("/settings/user")
    async def settings_user_save(request: Request):
        from src import user_settings

        form = await request.form()
        conn = connect()
        try:
            # An emptied field goes back to its default.
            values = {}
            for k in (s["key"] for s in user_settings.SETTINGS if s["key"] in form):
                raw = str(form[k]).strip()
                values[k] = user_settings.validate(k, raw) if raw else user_settings.default(k)
            changed = user_settings.save(conn, values)
            return _redirect_msg("/settings", msg=f"Ajustes guardados ({len(changed)} cambiados)." if changed else "Sin cambios.")
        except ValueError as exc:
            return _redirect_msg("/settings", err=str(exc))
        finally:
            conn.close()

    @app.post("/settings/user/reset")
    def settings_user_reset():
        from src import user_settings

        conn = connect()
        try:
            user_settings.reset(conn)
            return _redirect_msg("/settings", msg="Ajustes restablecidos a los valores por defecto.")
        finally:
            conn.close()

    @app.get("/settings/backup")
    def settings_backup():
        from src.db import backup_bytes

        return Response(
            content=backup_bytes(),
            media_type="application/vnd.sqlite3",
            headers={"Content-Disposition": f'attachment; filename="honey_money_{date.today().isoformat()}.db"'},
        )

    @app.post("/settings/restore")
    async def settings_restore(backup_file: UploadFile = File(...)):
        """Validates an uploaded SQLite backup, saves a safety copy of the current DB and restores it."""
        from src import state as st
        from src import user_settings
        from src.db import db_path, migrate

        if job_manager.running_count() > 0:
            return _redirect_msg(
                "/settings",
                err="Hay una tarea en curso. Espera a que termine o cancélala antes de restaurar una copia.",
            )
        raw = await backup_file.read()
        if not raw or len(raw) < 100 or not raw.startswith(b"SQLite format 3\x00"):
            return _redirect_msg("/settings", err="El fichero subido no es una base de datos SQLite válida.")

        required_tables = {"company", "analysis", "portfolio_position", "watchlist_item"}
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(prefix="hm_restore_", suffix=".db", delete=False) as tf:
                tf.write(raw)
                tmp_path = Path(tf.name)

            # Integrity + schema check on uploaded file
            src_conn = sqlite3.connect(str(tmp_path))
            try:
                chk = src_conn.execute("PRAGMA integrity_check").fetchone()
                if not chk or str(chk[0]).lower() != "ok":
                    return _redirect_msg("/settings", err="La copia de seguridad está dañada (falló integrity_check).")
                tables = {
                    str(r[0]) for r in src_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                missing = sorted(required_tables - tables)
                if missing:
                    return _redirect_msg(
                        "/settings",
                        err=f"La copia no corresponde a esta aplicación (faltan tablas: {', '.join(missing)}).",
                    )

                target = db_path()
                target.parent.mkdir(parents=True, exist_ok=True)
                safety_note = ""
                if target.is_file():
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                    safety = target.with_name(f"federales.pre_restore_{stamp}.bak")
                    cur_conn = sqlite3.connect(str(target))
                    bak_conn = sqlite3.connect(str(safety))
                    try:
                        cur_conn.backup(bak_conn)
                    finally:
                        bak_conn.close()
                        cur_conn.close()
                    safety_note = f" Copia previa guardada en {safety.name}."

                dst_conn = sqlite3.connect(str(target))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()

            # Apply any pending migrations & sync state cleanly
            from src.db import reset_migration_cache
            reset_migration_cache()
            with connect(db_path()) as c_new:
                migrate(c_new)
                user_settings.clear_caches()
                st.sync_all_states(c_new)
            return _redirect_msg("/settings", msg=f"Copia restaurada correctamente.{safety_note}")
        except sqlite3.DatabaseError as exc:
            return _redirect_msg("/settings", err=f"No se pudo leer la base de datos: {exc}")
        except Exception as exc:
            return _redirect_msg("/settings", err=f"Error al restaurar la copia: {exc}")
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @app.post("/settings/health/proposal/{proposal_id}/decide")
    def settings_health_decide(
        proposal_id: int,
        action: str = Form(...),
        prop_type: str = Form(""),
        concept: str = Form(""),
        tag: str = Form(""),
    ):
        from src.financials import health

        accept = action.strip().lower() == "accept"
        override = None
        if accept and (prop_type.strip() or concept.strip() or tag.strip()):
            override = {
                "type": prop_type.strip(),
                "concept": concept.strip(),
                "tag": tag.strip(),
            }
        conn = connect()
        try:
            result = health.decide(conn, proposal_id, accept=accept, override=override)
            extra = (
                " Sube la versión de config/financial_data.json: la próxima ejecución volverá a extraer los datos."
                if accept and "financial_data.json" in result
                else ""
            )
            return _redirect_msg("/settings", msg=f"Propuesta #{proposal_id}: {result}.{extra}")
        except Exception as exc:
            return _redirect_msg("/settings", err=str(exc))
        finally:
            conn.close()

    # --- News & Unified Calendar (now tabs inside /journal; /news stays compatible) ---
    @app.get("/news", response_class=HTMLResponse)
    def news_calendar_page(
        request: Request,
        tab: str = "noticias",
        scope: str = "all",
        event_type: str = "all",
        agenda_days: int = 30,
        show_resolved: bool = False,
    ):
        active_tab = tab if tab in ("noticias", "calendario") else "noticias"
        clean_scope = scope if scope in ("all", "portfolio", "watchlist") else "all"
        clean_type = event_type if event_type in ("all", "earnings", "dividend", "milestone") else "all"
        journal_view = D.load_journal_view()
        news_view = D.load_news_calendar_view(
            scope=clean_scope,
            event_type=clean_type,
            agenda_days=agenda_days,
            show_resolved=show_resolved,
        )
        return templates.TemplateResponse(
            request,
            "journal.html",
            _ctx(
                request,
                "journal",
                "Noticias, calendario y diario",
                view=journal_view,
                news_view=news_view,
                active_tab=active_tab,
            ),
        )

    @app.get("/api/calendar/events")
    def api_calendar_events(
        start: Optional[str] = None,
        end: Optional[str] = None,
        scope: str = "all",
        event_type: str = "all",
    ):
        from datetime import timedelta

        today = date.today()
        s = (start or (today - timedelta(days=30)).isoformat())[:10]
        e = (end or (today + timedelta(days=180)).isoformat())[:10]
        clean_scope = scope if scope in ("all", "portfolio", "watchlist") else "all"
        clean_type = event_type if event_type in ("all", "earnings", "dividend", "milestone") else "all"
        return JSONResponse(D.calendar_events_for_fullcalendar(s, e, scope=clean_scope, event_type=clean_type))

    @app.post("/monitoring/events/{event_id}/status")
    def monitoring_event_status(
        event_id: int,
        status: str = Form(...),
        return_to: str = Form("/"),
    ):
        from src.monitoring.triggers import update_event_status

        dest = return_to if return_to.startswith("/") else "/"
        conn = connect()
        try:
            ev = update_event_status(conn, event_id, status)
            lbl = {"read": "marcado como leído", "dismissed": "descartado", "unread": "reabierto", "resolved": "resuelto"}.get(ev["status"], ev["status"])
            return _redirect_msg(dest, msg=f"Aviso de {ev['ticker']} {lbl}.")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.post("/monitoring/weekly-reviewed")
    def monitoring_weekly_reviewed(return_to: str = Form("/")):
        from src.monitoring.triggers import mark_weekly_reviewed

        dest = return_to if return_to.startswith("/") else "/"
        conn = connect()
        try:
            mark_weekly_reviewed(conn)
            return _redirect_msg(dest, msg="Revisión semanal registrada. El próximo resumen partirá desde hoy.")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    # --- Phase 5: News, Calendar & Investment Journal (3 tabs: Noticias | Calendario | Diario) ---
    @app.get("/journal", response_class=HTMLResponse)
    def journal_page(
        request: Request,
        tab: Optional[str] = None,
        ticker: Optional[str] = None,
        strategy: Optional[str] = None,
        scope: str = "all",
        event_type: str = "all",
        agenda_days: int = 30,
        show_resolved: bool = False,
    ):
        if tab in ("noticias", "calendario", "diario"):
            active_tab = tab
        elif ticker or strategy:
            active_tab = "diario"
        else:
            active_tab = "noticias"
        clean_scope = scope if scope in ("all", "portfolio", "watchlist") else "all"
        clean_type = event_type if event_type in ("all", "earnings", "dividend", "milestone") else "all"
        view = D.load_journal_view(ticker_filter=ticker, strategy_filter=strategy)
        news_view = D.load_news_calendar_view(
            scope=clean_scope,
            event_type=clean_type,
            agenda_days=agenda_days,
            show_resolved=show_resolved,
        )
        return templates.TemplateResponse(
            request,
            "journal.html",
            _ctx(
                request,
                "journal",
                "Noticias, calendario y diario",
                view=view,
                news_view=news_view,
                active_tab=active_tab,
            ),
        )

    @app.post("/journal/note")
    def journal_note_add(
        ticker: str = Form(...),
        content: str = Form(...),
        note_date: str = Form(""),
        tag: str = Form("reflexion"),
        strategy_id: str = Form(""),
        position_id: str = Form(""),
        return_to: str = Form("/journal"),
    ):
        from src.portfolio import journal as pf_journal

        dest = return_to if return_to.startswith("/") else "/journal"
        conn = connect()
        try:
            pid = int(position_id) if position_id.strip().isdigit() else None
            n = pf_journal.add_note(
                conn,
                ticker_or_cik=ticker,
                content=content,
                note_date=note_date or date.today().isoformat(),
                tag=tag,
                strategy_id=strategy_id,
                position_id=pid,
            )
            return _redirect_msg(dest, msg=f"Nota guardada para {n['ticker']} ({n['note_date']}).")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.post("/journal/note/{note_id}/archive")
    def journal_note_archive(note_id: int, return_to: str = Form("/journal")):
        from src.portfolio import journal as pf_journal

        dest = return_to if return_to.startswith("/") else "/journal"
        conn = connect()
        try:
            n = pf_journal.archive_note(conn, note_id)
            return _redirect_msg(dest, msg=f"Nota de {n['ticker']} archivada.")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    @app.get("/allocate", response_class=HTMLResponse)
    def allocate_page(
        request: Request,
        amount: float = 1000.0,
        currency: str = "EUR",
        strategy: Optional[str] = None,
    ):
        view = D.load_portfolio_view()
        alloc_view = D.load_allocate_view(amount=amount, currency=currency, strategy_filter=strategy or None)
        return templates.TemplateResponse(
            request,
            "portfolio.html",
            _ctx(
                request,
                "portfolio",
                "Cartera",
                view=view,
                alloc_view=alloc_view,
                active_tab="dinero-nuevo",
                prefill_ticker="",
                prefill_strategy="",
            ),
        )

    def _safe_referer_path(request: Request, fallback: str = "/") -> str:
        ref = request.headers.get("Referer") or ""
        if ref:
            parsed = urlparse(ref)
            if parsed.path and parsed.path.startswith("/") and not parsed.path.startswith("/company/search"):
                return parsed.path + (f"?{parsed.query}" if parsed.query else "")
        return fallback

    def _infer_company_slug(request: Request, from_section: str, view: Dict[str, Any]) -> str:
        valid = {"dashboard", "macro", "fast", "deep", "technical", "watchlist", "portfolio", "journal", "track-record", "settings"}
        cleaned = (from_section or "").strip().lower()
        if cleaned == "news":
            return "journal"
        if cleaned in valid:
            return cleaned
        ref = request.headers.get("Referer") or ""
        if ref:
            path = urlparse(ref).path or ""
            prefix_map = (
                ("/fast", "fast"),
                ("/deep", "deep"),
                ("/technical", "technical"),
                ("/watchlist", "watchlist"),
                ("/portfolio", "portfolio"),
                ("/allocate", "portfolio"),
                ("/journal", "journal"),
                ("/news", "journal"),
                ("/track-record", "track-record"),
                ("/macro", "macro"),
                ("/settings", "settings"),
            )
            for pref, slug in prefix_map:
                if path == pref or path.startswith(pref + "/"):
                    return slug
            if path == "/":
                return "dashboard"
        if view.get("open_position"):
            return "portfolio"
        if view.get("watchlist_item"):
            return "watchlist"
        return "deep"

    @app.get("/company/search")
    def company_search(request: Request, q: str = ""):
        raw = q.strip()
        back = _safe_referer_path(request, "/")
        if not raw:
            return _redirect_msg(back, err="Introduce un ticker, nombre o CIK de una empresa estadounidense (ej. DECK o Deckers).")
        resolved = D.search_company_token(raw)
        if not resolved:
            return _redirect_msg(back, err=f"No se encontró ninguna empresa estadounidense para «{raw}».")
        from_slug = _infer_company_slug(request, "", {})
        return RedirectResponse(f"/company/{quote(resolved)}?from={quote(from_slug)}", status_code=303)

    @app.get("/company/{ticker_or_cik}", response_class=HTMLResponse)
    def company_360_page(
        request: Request,
        ticker_or_cik: str,
        strategy: Optional[str] = None,
        tab: str = "resumen",
        analysis_id: Optional[int] = None,
        from_section: str = Query("", alias="from"),
    ):
        tok = ticker_or_cik.strip()
        back = _safe_referer_path(request, "/")
        if not tok or not _SAFE_TICKER.match(tok):
            return _redirect_msg(back, err=f"«{tok}» no es un ticker ni CIK válido.")
        view = D.load_company_360_view(
            ticker_or_cik=tok,
            strategy_id=strategy or None,
            analysis_id=analysis_id,
            active_tab=tab,
        )
        if not view:
            return _redirect_msg(back, err=f"Empresa «{tok.upper()}» no encontrada en el universo estadounidense.")
        if view.get("active_tab") == "deep" and view.get("selected_analysis_id"):
            from src.monitoring.triggers import mark_deep_read

            with connect() as _c_read:
                mark_deep_read(_c_read, [int(view["selected_analysis_id"])])
        origin_slug = _infer_company_slug(request, from_section, view)
        return templates.TemplateResponse(
            request,
            "company_360.html",
            _ctx(request, origin_slug, f"{view['ticker']} — Vista 360°", view=view, origin_slug=origin_slug),
        )

    @app.post("/company/{ticker_or_cik}/target-weight")
    def company_target_weight(
        ticker_or_cik: str,
        target_weight_pct: str = Form(""),
        strategy_id: str = Form(""),
        return_to: str = Form(""),
    ):
        dest = return_to if return_to.startswith("/") else f"/company/{ticker_or_cik.strip().upper()}"
        conn = connect()
        try:
            raw = _opt_float(target_weight_pct)
            tw = (raw / 100.0) if raw is not None else None
            res = pf_store.set_company_target_weight(conn, ticker_or_cik, tw, strategy_id=strategy_id or None)
            lbl = f"{res['target_weight']*100:.1f} %" if res["target_weight"] is not None else "recomendación por defecto"
            return _redirect_msg(dest, msg=f"Peso objetivo de {res['ticker']} actualizado a {lbl}.")
        except Exception as exc:
            return _redirect_msg(dest, err=str(exc))
        finally:
            conn.close()

    # --- Track record & Historical strategy comparison (Fase 7) ---
    @app.get("/track-record", response_class=HTMLResponse)
    def track_record_page(
        request: Request,
        tab: str = "history",
        strategy: Optional[str] = None,
        controls: int = 0,
    ):
        from src.study import track_record as TR

        # Map legacy `calibration` tab cleanly into `forward` (Seguimiento real)
        if tab == "calibration":
            active_tab = "forward"
        elif tab in ("history", "methodology", "forward"):
            active_tab = tab
        else:
            active_tab = "history"
        include_ctrl = bool(controls)
        study_view = TR.load_study_summary()
        conn = connect()
        try:
            fwd_view = TR.load_forward_registry(
                conn,
                include_controls=include_ctrl,
                strategy_filter=strategy or None,
            )
            cal_view = TR.load_projection_calibration(
                conn, include_controls=include_ctrl, include_xbrl=(active_tab == "forward"),
            )
        finally:
            conn.close()
        return templates.TemplateResponse(
            request,
            "track_record.html",
            _ctx(
                request,
                "track-record",
                "Registro del motor",
                active_tab=active_tab,
                study=study_view,
                forward=fwd_view,
                calibration=cal_view,
                include_controls=include_ctrl,
            ),
        )

    @app.get("/track-record/echarts.min.js")
    def track_record_echarts_asset():
        js_path = STATIC_DIR / "vendor" / "echarts.min.js"
        if not js_path.is_file():
            raise HTTPException(status_code=404, detail="Recurso no encontrado")
        return FileResponse(str(js_path), media_type="application/javascript; charset=utf-8")

    @app.get("/track-record/report.{ext}")
    def track_record_report_file(ext: str):
        from src.study import track_record as TR

        if ext != "html":
            raise HTTPException(status_code=404, detail="Formato no disponible")
        path = TR.study_dir() / "report.html"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Informe aún no generado")
        return FileResponse(str(path), media_type="text/html; charset=utf-8")

    # --- Upcoming planned modules ---
    @app.get("/upcoming/{slug}", response_class=HTMLResponse)
    def upcoming_module(request: Request, slug: str):
        if slug == "news":
            return RedirectResponse("/news", status_code=303)
        if slug == "journal":
            return RedirectResponse("/journal", status_code=303)
        if slug == "track-record":
            return RedirectResponse("/track-record", status_code=303)
        mod = get_module(slug)
        if not mod:
            raise HTTPException(status_code=404, detail="Módulo no encontrado")
        return templates.TemplateResponse(
            request,
            "upcoming.html",
            _ctx(request, mod.slug, mod.title, module=mod),
        )

    # --- Background Jobs (HTMX endpoints) ---
    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        return templates.TemplateResponse(
            request,
            "jobs.html",
            _ctx(
                request,
                "jobs",
                "Centro de tareas",
                jobs=job_manager.list_jobs(),
                has_running=job_manager.running_count() > 0,
                **D.llm_queue_state(job_manager.running_count() > 0),
            ),
        )

    @app.get("/jobs/queue", response_class=HTMLResponse)
    def jobs_queue(request: Request, compact: bool = False):
        return templates.TemplateResponse(
            request,
            "partials/llm_queue.html",
            {"request": request, "compact": compact, **D.llm_queue_state(job_manager.running_count() > 0)},
        )

    @app.get("/jobs/panel", response_class=HTMLResponse)
    def jobs_panel(request: Request):
        return templates.TemplateResponse(
            request,
            "partials/jobs_panel.html",
            {"request": request, "jobs": job_manager.list_jobs(), "has_running": job_manager.running_count() > 0},
        )

    @app.get("/jobs/badge", response_class=HTMLResponse)
    def jobs_badge(request: Request):
        return templates.TemplateResponse(
            request,
            "partials/jobs_badge.html",
            {"request": request, "running_jobs": job_manager.running_count()},
        )

    @app.get("/jobs/update-banner/{job_id}", response_class=HTMLResponse)
    def jobs_update_banner(request: Request, job_id: str):
        job = job_manager.get_job(job_id)
        if not job:
            return HTMLResponse("")
        resp = templates.TemplateResponse(
            request,
            "partials/update_banner.html",
            {"request": request, "job": job},
        )
        # Refresh page automatically on completion EXCEPT DEEP runs (so the "Leer análisis ->" button stays visible)
        if job["status"] == "done" and job["action"] not in ("deep_single", "deep_review", "deep_resume"):
            resp.headers["HX-Refresh"] = "true"
        return resp

    @app.post("/jobs/run", response_class=HTMLResponse)
    def jobs_run(
        request: Request,
        action: str = Form(...),
        strategy: str = Form(""),
        cutoff: str = Form(""),
        ticker: str = Form(""),
        run_name: str = Form(""),
        offline: Optional[str] = Form(None),
        explain: Optional[str] = Form(None),
        inline_banner: Optional[str] = Form(None),
    ):
        from src.labels import default_cli_key, normalize_strategy_id, strategy_cli_key

        if is_demo:
            demo_notice = (
                "Modo demo: las descargas y tareas de red están desactivadas. "
                "Explora libremente las cuatro empresas ficticias en esta base temporal."
            )
            if request.headers.get("HX-Request"):
                return templates.TemplateResponse(
                    request,
                    "partials/update_banner.html",
                    {"request": request, "conflict_msg": demo_notice},
                )
            ref = request.headers.get("Referer") or ""
            if ref and "text/html" in (request.headers.get("Accept") or ""):
                parsed = urlparse(ref)
                return _redirect_msg(parsed.path or "/", msg=demo_notice)
            return JSONResponse({"demo_mode": True, "detail": demo_notice}, status_code=200)

        is_offline = offline in ("1", "true", "on", "yes")
        is_explain = explain in ("1", "true", "on", "yes")
        clean_cutoff = cutoff.strip()
        if clean_cutoff and not re.match(r"^\d{4}-\d{2}-\d{2}$", clean_cutoff):
            raise HTTPException(status_code=400, detail="Fecha inválida (usa AAAA-MM-DD)")

        clean_tickers: List[str] = []
        if ticker.strip():
            for tok in re.split(r"[\s,]+", ticker.strip().upper()):
                if tok:
                    if "|" in tok:
                        tok, s_part = tok.split("|", 1)
                        if not strategy or strategy == default_cli_key():
                            strategy = s_part
                    if not _SAFE_TICKER.match(tok):
                        raise HTTPException(status_code=400, detail=f"Ticker inválido: {tok}")
                    clean_tickers.append(tok)

        eff_strategy = strategy or default_cli_key()
        norm_sid = normalize_strategy_id(eff_strategy, allow_external=False)
        cli_strat = strategy_cli_key(eff_strategy)

        def _resolve_cik(tk: str) -> Optional[str]:
            conn = connect()
            try:
                r = conn.execute("SELECT cik FROM company WHERE UPPER(ticker)=? OR cik=? LIMIT 1", (tk.upper(), tk)).fetchone()
                return r["cik"] if r else None
            finally:
                conn.close()

        cli_args: List[str]
        label: str
        scope_key: str
        job_cik: Optional[str] = None
        job_sid: Optional[str] = norm_sid or None
        job_ticker = clean_tickers[0] if len(clean_tickers) == 1 else ""

        if action == "update_full":
            cli_args = ["macro", "--include-tracked"]
            if clean_cutoff:
                cli_args += ["--cutoff", clean_cutoff]
            if is_offline:
                cli_args.append("--offline")
            label = "Actualización general (Macro y empresas seguidas)"
            scope_key = "global:update"
        elif action == "update_fast":
            cli_args = ["update", "--fast"]
            if clean_cutoff:
                cli_args += ["--cutoff", clean_cutoff]
            if is_offline:
                cli_args.append("--offline")
            label = "Actualización rápida de precios"
            scope_key = "global:update"
        elif action == "macro":
            from src.deep import llm as _deep_llm
            # Follow Ajustes LLM mode automatically when explain is not explicitly forced off
            use_explain = _deep_llm.is_llm_enabled() if explain is None else is_explain
            cli_args = ["macro"]
            if clean_cutoff:
                cli_args += ["--cutoff", clean_cutoff]
            if is_offline:
                cli_args.append("--offline")
            if use_explain:
                cli_args.append("--explain")
            label = "Actualizar Macro" + (" (con LLM)" if use_explain else " (sin LLM)")
            scope_key = "global:update"
        elif action == "deep_review":
            if not clean_tickers:
                raise HTTPException(status_code=400, detail="Indica una empresa para revisar DEEP.")
            job_cik = _resolve_cik(clean_tickers[0])
            cli_args = ["deep", "review", "--only", *clean_tickers]
            if norm_sid:
                cli_args += ["--strategy", norm_sid]
            if clean_cutoff:
                cli_args += ["--cutoff", clean_cutoff]
            if is_offline:
                cli_args.append("--offline")
            label = f"Revisar DEEP de {', '.join(clean_tickers)}"
            scope_key = f"pair:{job_cik or clean_tickers[0]}:{norm_sid or 'ANY'}"
        elif action == "technical":
            cli_args = ["technical"]
            if clean_tickers:
                cli_args += ["--only", *clean_tickers]
                job_cik = _resolve_cik(clean_tickers[0])
            if norm_sid:
                cli_args += ["--strategy", norm_sid]
            if clean_cutoff:
                cli_args += ["--cutoff", clean_cutoff]
            if is_offline:
                cli_args.append("--offline")
            if is_explain:
                cli_args.append("--explain")
            label = "Análisis técnico (" + (", ".join(clean_tickers) if clean_tickers else "todas DEEP") + ")"
            scope_key = f"pair:{job_cik or clean_tickers[0]}:{norm_sid or 'ANY'}" if clean_tickers else "global:technical"
        elif action == "deep_resume":
            cli_args = ["deep", "resume"]
            if is_offline:
                cli_args.append("--offline")
            label = "Continuar DEEP"
            scope_key = "global:deep_resume"
        elif action == "deep_single":
            if not clean_tickers:
                raise HTTPException(status_code=400, detail="Indica una empresa para analizar en DEEP.")
            job_cik = _resolve_cik(clean_tickers[0])
            all_runs = D.list_fast_runs()
            if run_name and _SAFE_TOKEN.match(run_name):
                match = next((r for r in all_runs if r["name"] == run_name), None)
            else:
                match = next((r for r in all_runs if r["strategy_id"] == norm_sid), all_runs[0] if all_runs else None)
            if not match:
                raise HTTPException(status_code=404, detail="No existe ningún corte FAST disponible.")
            run_path = str(resolve_path(match["path"]))
            job_sid = match["strategy_id"]
            cli_args = ["deep", "--run-dir", run_path, "--only", *clean_tickers]
            if is_offline:
                cli_args.append("--offline")
            label = f"DEEP ({', '.join(clean_tickers)} · {D.strategy_label(job_sid)})"
            scope_key = f"pair:{job_cik or clean_tickers[0]}:{job_sid}"
        elif action == "health_review":
            if not run_name or not _SAFE_TOKEN.match(run_name):
                raise HTTPException(status_code=400, detail="Nombre de corte inválido")
            all_runs = D.list_fast_runs()
            match = next((r for r in all_runs if r["name"] == run_name), None)
            run_path = str(resolve_path(match["path"])) if match else str(settings.DATA_DIR / "runs" / run_name)
            cli_args = ["health", "--run-dir", run_path, "--review"]
            label = f"Revisión calidad de datos ({run_name})"
            scope_key = f"health:{run_name}"
        elif action == "fast_run":
            if not _SAFE_TOKEN.match(cli_strat):
                raise HTTPException(status_code=400, detail="Estrategia inválida")
            cli_args = ["run", "--strategy", cli_strat]
            if is_offline:
                cli_args.append("--offline")
                cli_args += ["--cutoff", clean_cutoff or date.today().isoformat()]
            label = f"FAST ({D.strategy_label(norm_sid or cli_strat)})"
            scope_key = f"fast:{norm_sid or cli_strat}"
        elif action == "study_compare":
            cli_args = ["study", "compare", "--workers", "6"]
            if is_offline:
                cli_args.append("--offline")
            label = "Comparativa histórica de estrategias"
            scope_key = "global:study_compare"
        else:
            raise HTTPException(status_code=400, detail=f"Acción no soportada: {action}")

        try:
            job = job_manager.start(
                action=action,
                label=label,
                cli_args=cli_args,
                scope_key=scope_key,
                cik=job_cik,
                strategy_id=job_sid,
                ticker=job_ticker,
            )
        except TaskConflictError as exc:
            if request.headers.get("HX-Request"):
                return templates.TemplateResponse(
                    request,
                    "partials/update_banner.html",
                    {"request": request, "conflict_msg": str(exc)},
                )
            return JSONResponse({"error": str(exc)}, status_code=409)

        if request.headers.get("HX-Request"):
            # Point 37: full logs live ONLY in /jobs; every other page receives the compact banner
            return templates.TemplateResponse(
                request,
                "partials/update_banner.html",
                {"request": request, "job": job.to_dict()},
            )
        ref = request.headers.get("Referer") or ""
        if ref and "accept" in {k.lower() for k in request.headers.keys()} and "text/html" in (request.headers.get("Accept") or ""):
            from urllib.parse import urlparse
            parsed = urlparse(ref)
            safe_path = parsed.path or "/"
            return _redirect_msg(safe_path, msg=f"Tarea iniciada en segundo plano: {label}.")
        return JSONResponse({"job": job.to_dict()})

    @app.post("/jobs/{job_id}/cancel", response_class=HTMLResponse)
    def jobs_cancel(request: Request, job_id: str):
        job_manager.cancel(job_id)
        return templates.TemplateResponse(
            request,
            "partials/jobs_panel.html",
            {"request": request, "jobs": job_manager.list_jobs(), "has_running": job_manager.running_count() > 0},
        )

    # --- Strategy Laboratory (/lab) ---
    @app.get("/lab", response_class=HTMLResponse)
    def lab_page(
        request: Request,
        slug: Optional[str] = None,
        tab: str = "estrategias",
        inspect: str = "",
    ):
        from src import lab as LAB

        workspace = LAB.list_workspace()
        catalog = LAB.metric_catalog()
        drafts = workspace["drafts"]
        sel_slug = (slug or "").strip()
        if not sel_slug and drafts and tab != "estrategias":
            sel_slug = drafts[0]["slug"]

        draft = None
        validation = None
        flat_rules: List[Dict[str, Any]] = []
        has_complex_rules = False
        inspected = None
        if sel_slug:
            try:
                draft = LAB.load_draft(sel_slug)
            except ValueError:
                draft = None
        if draft is not None:
            validation = LAB.validate_draft(draft)
            flat_rules, has_complex_rules = LAB.extract_flat_mandate_rules(draft["strategy"])
            if inspect.strip():
                inspected = LAB.inspect_company(sel_slug, inspect.strip())

        valid_tabs = ("estrategias", "filtro", "puntuacion", "deep", "probar", "historico")
        active_tab = tab if tab in valid_tabs else "estrategias"
        if draft is None and active_tab != "estrategias":
            active_tab = "estrategias"

        return templates.TemplateResponse(
            request,
            "lab.html",
            _ctx(
                request,
                "lab",
                "Laboratorio de estrategias",
                workspace=workspace,
                catalog=catalog,
                draft=draft,
                selected_slug=draft["slug"] if draft else "",
                active_tab=active_tab,
                validation=validation,
                flat_rules=flat_rules,
                has_complex_rules=has_complex_rules,
                inspect_query=inspect.strip(),
                inspected=inspected,
                latest_cutoff=LAB.latest_local_cutoff(),
            ),
        )

    @app.post("/lab/new")
    def lab_new(
        source_key: str = Form("value-investing"),
        display_name: str = Form(""),
        color: str = Form("#7c3aed"),
    ):
        from src import lab as LAB

        name = display_name.strip() or f"Copia de {source_key}"
        try:
            d = LAB.create_draft(source_key=source_key, display_name=name, color=color)
        except Exception as exc:
            return _redirect_msg("/lab", err=f"No se pudo crear el borrador: {exc}")
        return _redirect_msg(
            f"/lab?slug={quote(d['slug'])}&tab=filtro",
            msg=f"Borrador «{name}» creado. Ajusta el filtro y pulsa «Probar hoy» para ver el embudo real.",
        )

    @app.post("/lab/{slug}/save-filter")
    async def lab_save_filter(request: Request, slug: str):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        form = await request.form()
        display_name = str(form.get("display_name") or "")
        mcap_min_m = _opt_float(str(form.get("mcap_min_m") or ""))
        mcap_max_m = _opt_float(str(form.get("mcap_max_m") or ""))
        exclude_profiles = [str(x) for x in form.getlist("exclude_profiles")]
        exclude_foreign = str(form.get("exclude_foreign") or "") == "1"
        keep_complex = str(form.get("keep_complex_rules") or "1") == "1"

        metrics_l = [str(x) for x in form.getlist("rule_metric")]
        ops_l = [str(x) for x in form.getlist("rule_op")]
        vals_l = [str(x) for x in form.getlist("rule_value")]
        reasons_l = [str(x) for x in form.getlist("rule_reason")]
        miss_l = [str(x) for x in form.getlist("rule_if_missing")]
        flat_rules: List[Dict[str, Any]] = []
        for idx, m in enumerate(metrics_l):
            m_clean = m.strip()
            if not m_clean:
                continue
            v_num = _opt_float(vals_l[idx] if idx < len(vals_l) else "0")
            flat_rules.append({
                "metric": m_clean,
                "op": (ops_l[idx] if idx < len(ops_l) else "GTE"),
                "value": 0.0 if v_num is None else v_num,
                "reason": (reasons_l[idx] if idx < len(reasons_l) else ""),
                "if_missing": (miss_l[idx] if idx < len(miss_l) else "insufficient"),
            })

        try:
            LAB.apply_filter_edits(
                draft,
                display_name=display_name,
                mcap_min_m=mcap_min_m,
                mcap_max_m=mcap_max_m,
                exclude_profiles=exclude_profiles,
                exclude_foreign=exclude_foreign,
                flat_rules=flat_rules,
                keep_complex_rules=keep_complex,
            )
            LAB.save_draft(slug, draft)
            v = LAB.validate_draft(draft)
            if not v["valid"]:
                return _redirect_msg(f"/lab?slug={quote(slug)}&tab=filtro", err="Guardado con avisos de validación: " + " | ".join(v["errors"]))
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=filtro", err=str(exc))
        return _redirect_msg(f"/lab?slug={quote(slug)}&tab=filtro", msg="Filtro (higiene y mandato) guardado en el borrador.")

    @app.post("/lab/{slug}/save-scoring")
    async def lab_save_scoring(request: Request, slug: str):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        form = await request.form()
        try:
            pillars_payload = json.loads(str(form.get("pillars_json") or "[]"))
            val_yields = json.loads(str(form.get("valuation_yields_json") or "[]"))
            peer_group_by = str(form.get("peer_group_by") or "industry")
            min_quality = float(form.get("min_quality") or 55.0)
            quality_exponent = float(form.get("quality_exponent") or 0.70)
            auto_threshold = float(form.get("auto_threshold") or 85.0)
            manual_threshold = float(form.get("manual_threshold") or 75.0)
            max_auto_companies = int(form.get("max_auto_companies") or 10)
            penalty_floor = float(form.get("penalty_floor") or 0.5)
            active_signals = [str(x) for x in form.getlist("active_signals")]

            LAB.apply_scoring_edits(
                draft,
                pillars_payload=pillars_payload,
                peer_group_by=peer_group_by,
                valuation_yields=val_yields,
                min_quality=min_quality,
                quality_exponent=quality_exponent,
                auto_threshold=auto_threshold,
                manual_threshold=manual_threshold,
                max_auto_companies=max_auto_companies,
                penalty_floor=penalty_floor,
                active_signals=active_signals,
            )
            LAB.save_draft(slug, draft)
            v = LAB.validate_draft(draft)
            if not v["valid"]:
                return _redirect_msg(f"/lab?slug={quote(slug)}&tab=puntuacion", err="Guardado con errores: " + " | ".join(v["errors"]))
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=puntuacion", err=f"Error al guardar puntuación: {exc}")
        return _redirect_msg(f"/lab?slug={quote(slug)}&tab=puntuacion", msg="Pilares, valoración y puertas guardados en el borrador.")

    @app.post("/lab/{slug}/auto-calibrate")
    def lab_auto_calibrate(slug: str, metric_id: str = Form("")):
        from src import lab as LAB

        try:
            res = LAB.auto_calibrate_curves(slug, metric_id=metric_id.strip() or None)
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=puntuacion", err=f"No se pudo auto-calibrar: {exc}")
        if res["count"] == 0:
            return _redirect_msg(
                f"/lab?slug={quote(slug)}&tab=puntuacion",
                msg="No había métricas con curva absoluta o mixta para calibrar (las métricas por percentil se calibran solas).",
            )
        return _redirect_msg(
            f"/lab?slug={quote(slug)}&tab=puntuacion",
            msg=f"Auto-calibradas {res['count']} curva(s) con percentiles reales (P10→P98) del universo.",
        )

    @app.post("/lab/{slug}/save-deep")
    async def lab_save_deep(request: Request, slug: str):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        form = await request.form()
        try:
            LAB.apply_deep_and_exit_edits(
                draft,
                deep_template_key=str(form.get("deep_template_key") or "").strip() or None,
                discount_rate=float(form.get("discount_rate_pct") or 10.0) / 100.0,
                terminal_growth=float(form.get("terminal_growth_pct") or 2.5) / 100.0,
                show_no_growth_bar=str(form.get("show_no_growth_bar") or "") == "1",
                strategy_focus=str(form.get("strategy_focus") or ""),
                danger_short_label=str(form.get("danger_short_label") or ""),
                use_deep_entry_veto=str(form.get("use_deep_entry_veto") or "") == "1",
                macro_profile=str(form.get("macro_profile") or "quality_growth"),
                benchmark=str(form.get("benchmark") or "SPY"),
                deterioration_mode=str(form.get("deterioration_mode") or "quality_or_mandate"),
                combined_below=_opt_float(str(form.get("combined_below") or "75")),
                deterioration_persist_runs=int(form.get("deterioration_persist_runs") or 2),
                quality_drop_from_entry=_opt_float(str(form.get("quality_drop_from_entry") or "")),
                enable_overextension=str(form.get("enable_overextension") or "") == "1",
                overextension_vprof_below=_opt_float(str(form.get("overextension_vprof_below") or "35")),
                overextension_step1_sma_weeks=int(form.get("overextension_step1_sma_weeks") or 30),
                overextension_sma_weeks=int(form.get("overextension_sma_weeks") or 50),
                overextension_split_first=float(form.get("overextension_split_first_pct") or 50.0) / 100.0,
                entry_tranche_expiry_weeks=int(form.get("entry_tranche_expiry_weeks") or 8),
            )
            LAB.save_draft(slug, draft)
            v = LAB.validate_draft(draft)
            if not v["valid"]:
                return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", err="Guardado con errores: " + " | ".join(v["errors"]))
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", err=str(exc))
        return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", msg="Perfil DEEP, reglas de salida y perfil Macro guardados.")

    @app.post("/lab/{slug}/save-json")
    def lab_save_json(slug: str, strategy_json: str = Form(...), deep_json: str = Form(...)):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        try:
            draft["strategy"] = json.loads(strategy_json)
            draft["deep_profile"] = json.loads(deep_json)
            LAB.save_draft(slug, draft)
            v = LAB.validate_draft(draft)
            if not v["valid"]:
                return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", err="JSON guardado con errores: " + " | ".join(v["errors"]))
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", err=f"JSON inválido: {exc}")
        return _redirect_msg(f"/lab?slug={quote(slug)}&tab=deep", msg="JSON avanzado (FAST + DEEP) validado y guardado.")

    @app.post("/lab/{slug}/evaluate")
    def lab_evaluate(request: Request, slug: str, sync: int = Form(0), force: int = Form(0), return_tab: str = Form("probar")):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        v = LAB.validate_draft(draft)
        if not v["valid"]:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab={quote(return_tab)}", err="Corrige primero: " + " | ".join(v["errors"]))

        cut = LAB.latest_local_cutoff()
        if not cut:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab={quote(return_tab)}", err="Sin corte local de universo SEC en data/universe/.")

        cache_file = LAB.lab_cache_dir() / f"screen_{cut}_{LAB._eval_cache_key(draft['strategy'], cut, 0)}.pkl"
        if sync or (cache_file.is_file() and not force):
            try:
                res = LAB.evaluate_draft_today(slug, cutoff=cut, force=bool(force))
                fn = res["funnel"]
                return _redirect_msg(
                    f"/lab?slug={quote(slug)}&tab={quote(return_tab)}",
                    msg=f"Evaluación completada en {res['elapsed_s']} s: {fn['passed_mandate']} pasan mandato ({fn['auto_selected']} auto / {fn['manual_eligible']} manual).",
                )
            except Exception as exc:
                return _redirect_msg(f"/lab?slug={quote(slug)}&tab={quote(return_tab)}", err=str(exc))

        # Launch background extraction job so UI remains responsive while reading companyfacts.zip
        cli_args = ["lab", "eval", "--slug", slug, "--cutoff", cut]
        if force:
            cli_args.append("--force")
        try:
            job = job_manager.start(
                action="lab_eval",
                label=f"Laboratorio · evaluar «{slug}» hoy",
                cli_args=cli_args,
                scope_key=f"lab:eval:{slug}",
                result_url=f"/lab?slug={quote(slug)}&tab={quote(return_tab)}",
            )
        except TaskConflictError as exc:
            if request.headers.get("HX-Request"):
                return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "conflict_msg": str(exc)})
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab={quote(return_tab)}", err=str(exc))
        if request.headers.get("HX-Request"):
            return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "job": job.to_dict()})
        return _redirect_msg(
            f"/lab?slug={quote(slug)}&tab={quote(return_tab)}",
            msg="Evaluación iniciada en segundo plano (extrayendo métricas SEC de companyfacts.zip). Recarga al finalizar.",
        )

    @app.get("/lab/{slug}/inspect", response_class=HTMLResponse)
    def lab_inspect(request: Request, slug: str, q: str = ""):
        from src import lab as LAB

        item = LAB.inspect_company(slug, q) if q.strip() else None
        return templates.TemplateResponse(
            request,
            "partials/lab_inspect.html",
            {"request": request, "slug": slug, "query": q.strip(), "item": item},
        )

    @app.post("/lab/{slug}/backtest")
    def lab_backtest(request: Request, slug: str, mode: str = Form("quick"), rebuild: int = Form(0)):
        from src import lab as LAB

        draft = LAB.load_draft(slug)
        if draft is None:
            return _redirect_msg("/lab", err=f"Borrador «{slug}» no encontrado.")
        v = LAB.validate_draft(draft)
        if not v["valid"]:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=historico", err="Corrige primero: " + " | ".join(v["errors"]))

        clean_mode = "full" if mode == "full" else "quick"
        cli_args = ["lab", "backtest", "--slug", slug, "--mode", clean_mode]
        if rebuild:
            cli_args.append("--rebuild")
        lbl = f"Laboratorio · {'estudio completo' if clean_mode == 'full' else 'backtest rápido'} «{slug}»"
        try:
            job = job_manager.start(
                action="lab_backtest",
                label=lbl,
                cli_args=cli_args,
                scope_key=f"lab:backtest:{slug}",
                result_url=f"/lab?slug={quote(slug)}&tab=historico",
            )
        except TaskConflictError as exc:
            if request.headers.get("HX-Request"):
                return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "conflict_msg": str(exc)})
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=historico", err=str(exc))
        if request.headers.get("HX-Request"):
            return templates.TemplateResponse(request, "partials/update_banner.html", {"request": request, "job": job.to_dict()})
        return _redirect_msg(
            f"/lab?slug={quote(slug)}&tab=historico",
            msg=f"Tarea iniciada en segundo plano: {lbl}. Puedes seguir su avance en Centro de tareas.",
        )

    @app.post("/lab/{slug}/activate")
    def lab_activate(slug: str):
        from src import lab as LAB

        try:
            res = LAB.activate_draft(slug)
        except Exception as exc:
            return _redirect_msg(f"/lab?slug={quote(slug)}&tab=estrategias", err=str(exc))
        return _redirect_msg(
            f"/lab?slug={quote(slug)}&tab=estrategias",
            msg=f"Estrategia «{res['strategy_id']}» activada en la aplicación (FAST, DEEP, Macro, Cartera y Watchlist).",
        )

    @app.post("/lab/{slug}/delete")
    def lab_delete(slug: str):
        from src import lab as LAB

        LAB.delete_draft(slug)
        return _redirect_msg("/lab", msg=f"Borrador «{slug}» eliminado.")

    @app.post("/lab/strategy/{slug_or_id}/toggle")
    def lab_toggle_strategy(slug_or_id: str, active: int = Form(1)):
        from src import lab as LAB

        try:
            res = LAB.set_strategy_active(slug_or_id, bool(active))
        except Exception as exc:
            return _redirect_msg("/lab", err=str(exc))
        state_txt = "reactivada" if res["active"] else "archivada (su historial se conserva en SQLite)"
        return _redirect_msg("/lab", msg=f"Estrategia «{res['strategy_id']}» {state_txt}.")

    return app

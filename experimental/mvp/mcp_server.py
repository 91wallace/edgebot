"""Provider-independent stdio MCP adapter over EdgeBot's existing MVP services."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import threading
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from experimental.mvp.ashby_provider import AshbyJobProvider
from experimental.mvp.application_assist import ApplicationAssistStore
from experimental.mvp.auth_remote import RemoteAuthBridge
from experimental.mvp.extension_bridge import ExtensionBridgeError, ExtensionBridgeServer
from experimental.mvp.human_tasks import HumanTaskStore, OPERATIONS
from experimental.mvp.intelligent_matching import evaluate_opportunity, prepare_application_draft
from experimental.mvp.job_discovery import (DiscoveredJobStore, JobDiscoveryPipeline,
                                            LinkedInJobProvider, GupyJobProvider, CathoJobProvider)
from experimental.mvp.opportunity_store import OpportunityStore
from experimental.mvp.profile_workspace import (ProfileWorkspace, render_docx, render_pdf,
                                                 resume_sections)
from experimental.mvp.remotive_provider import SearchCancelSignal


SERVER = FastMCP("EdgeBot Employability")
_ACTIVE_LOCK = threading.RLock()
_ACTIVE: dict[str, tuple[threading.Thread, SearchCancelSignal]] = {}
_SOURCE_LOCKS = {"remotive": threading.Lock(), "ashby": threading.Lock()}
_REMOTE_AUTH_LOCK = threading.RLock()
_REMOTE_AUTH_STARTING = False
_REMOTE_AUTH: dict[str, tuple[RemoteAuthBridge, Any]] = {}
_EXTENSION_BRIDGE_STATE: tuple[asyncio.AbstractEventLoop, ExtensionBridgeServer] | None = None
_SERVER_READY = False


async def _ensure_extension_bridge() -> ExtensionBridgeServer:
    global _EXTENSION_BRIDGE_STATE
    loop = asyncio.get_running_loop()
    if _EXTENSION_BRIDGE_STATE is not None:
        bound_loop, bridge = _EXTENSION_BRIDGE_STATE
        if bound_loop is loop and not bound_loop.is_closed() and bridge._server is not None:
            return bridge
    host = os.environ.get("EDGEBOT_EXTENSION_HOST", "127.0.0.1")
    port = int(os.environ.get("EDGEBOT_EXTENSION_PORT", "8766"))
    poll_timeout = float(os.environ.get("EDGEBOT_EXTENSION_POLL_TIMEOUT", "20"))
    bridge = ExtensionBridgeServer(host=host, port=port, poll_timeout=poll_timeout)
    await bridge.start()
    _EXTENSION_BRIDGE_STATE = (loop, bridge)
    return bridge


def _bridge_actual_port(bridge: ExtensionBridgeServer) -> int:
    return bridge.port


async def _stop_extension_bridge() -> dict:
    global _EXTENSION_BRIDGE_STATE
    if _EXTENSION_BRIDGE_STATE is None:
        return {"ok": True, "stopped": False, "message": "Extension bridge não estava ativo."}
    _, bridge = _EXTENSION_BRIDGE_STATE
    _EXTENSION_BRIDGE_STATE = None
    await bridge.stop()
    return {"ok": True, "stopped": True}


async def _run_ext_command(action_fn) -> dict:
    try:
        bridge = await _ensure_extension_bridge()
        if not bridge.is_connected:
            # The extension polls on demand; give its next alarm a chance to
            # reconnect instead of failing the tool call immediately.
            wait_seconds = float(os.environ.get("EDGEBOT_EXTENSION_WAIT_SECONDS", "10"))
            if wait_seconds > 0:
                try:
                    await bridge.wait_until_connected(timeout=wait_seconds)
                except asyncio.TimeoutError:
                    pass
        result = await action_fn(bridge)
        return {"ok": True, "result": result}
    except (ExtensionBridgeError, TimeoutError, asyncio.TimeoutError, OSError, ValueError) as exc:
        return {"ok": False, "error": {"code": "extension_bridge_error", "message": str(exc)[:240]}}


def _paths(catalog: str | Path | None,
           workspace: ProfileWorkspace | None = None) -> tuple[Path, ProfileWorkspace]:
    from edgebot_web import DEFAULT_CATALOG
    path = Path(catalog).expanduser() if catalog else DEFAULT_CATALOG
    if not path.is_absolute():
        raise ValueError("catalog path must be absolute")
    if path.name != "edgebot-jobs.sqlite3" or not path.parent.is_dir():
        raise ValueError("select an existing EdgeBot edgebot-jobs.sqlite3 catalog")
    return path.resolve(), workspace or ProfileWorkspace()


def _public_task(task: dict | None) -> dict:
    if task is None:
        return {"ok": False, "error": {"code": "not_found", "message": "Tarefa não encontrada."}}
    return {"ok": True, "task": {key: task[key] for key in
            ("task_id", "request_type", "state", "created_at", "updated_at", "expires_at",
             "message", "checkpoint", "source", "job_id", "profile_revision", "result")}}


def _profile(workspace: ProfileWorkspace):
    public = workspace.public_profile()
    profile = workspace.profile_for_matching() if public.get("revision_id") else None
    return public, profile


def _auth_bind_address(preferred: str | None = None) -> str:
    """Use an explicit bind or select a private host address without changing network settings."""
    import ipaddress
    import socket
    selected = preferred or os.environ.get("EDGEBOT_AUTH_REMOTE_BIND")
    if selected:
        return selected
    candidates = []
    try:
        candidates = [item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None,
            family=socket.AF_INET, type=socket.SOCK_STREAM)]
    except OSError:
        pass
    addresses = []
    for value in dict.fromkeys(candidates):
        try:
            address = ipaddress.ip_address(value)
            tailscale = address in ipaddress.ip_network("100.64.0.0/10")
            if (address.is_private or tailscale) and not address.is_loopback and not address.is_link_local:
                addresses.append((0 if tailscale else 1, value))
        except ValueError:
            continue
    return sorted(addresses)[0][1] if addresses else "127.0.0.1"


def _safe_profile(public: dict) -> dict:
    fields = public.get("fields", {})
    states = public.get("field_states", {})
    confirmed = {key: value for key, value in fields.items()
                 if states.get(key) == "confirmed"}
    return {"state": public["state"], "revision_id": public.get("revision_id"),
            "revision_number": public.get("revision_number"), "confirmed_fields": confirmed,
            "field_states": states, "missing_fields": public.get("missing_fields", [])}


def _find_job(path: Path, key: str):
    with DiscoveredJobStore(path) as store:
        pair = store.get(key)
    if pair is None:
        raise KeyError("Oportunidade não encontrada no catálogo.")
    return pair


def _application_browser(job, port: int | None = None):
    """Attach one CDP client to the current EdgeBot Chrome and scope it to this job origin."""
    from urllib.parse import urlsplit
    from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig
    parsed = urlsplit(job.url)
    if parsed.username or parsed.password or parsed.fragment or parsed.scheme not in {"https", "http"}:
        raise ValueError("vaga sem URL navegável segura")
    local = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port
    if parsed.scheme != "https" and not local:
        raise ValueError("formulários de candidatura exigem HTTPS (HTTP somente localhost para teste)")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    chosen_port = port if port is not None else int(os.environ.get("EDGEBOT_CDP_PORT", "9222"))
    config = ChromeCdpConfig(port=chosen_port, timeout_seconds=5,
        allowed_origins=() if local else (origin,), allow_auth_routes=True,
        allow_existing_origin_tabs=not local, allow_session_headers=not local)
    adapter = ChromeCdpAdapter(config)
    try:
        tabs = adapter.initialize()
        tab = next((item for item in tabs if item.url == job.url), None)
        if tab:
            adapter.select_tab(tab.target_id)
        else:
            adapter.open_tab(job.url)
        return adapter
    except BaseException:
        adapter.close()
        raise


def _search_worker(path: Path, workspace: ProfileWorkspace, task_id: str,
                   config: dict, source: str, target_count: int,
                   signal: SearchCancelSignal) -> None:
    from edgebot_web import _run_ashby_search, _run_remotive_search
    try:
        runner = _run_remotive_search if source == "remotive" else _run_ashby_search
        # Avoid concurrent calls to the same public endpoint, even across MCP requests.
        with _SOURCE_LOCKS[source]:
            if signal.is_set():
                return
            result = runner(path, config, signal, workspace)
        result["target_count"] = target_count
        result["target_met"] = result["found_count"] >= target_count
        if not result["target_met"]:
            result["target_note"] = "A fonte não retornou a meta nesta consulta; amplie com outras fontes/boards dentro das regras publicadas."
        with HumanTaskStore(path) as tasks:
            current = tasks.get(task_id)
            if current and current["state"] == "RUNNING":
                tasks.finish_operation(task_id, result=result)
    except Exception as exc:
        with HumanTaskStore(path) as tasks:
            current = tasks.get(task_id)
            if current and current["state"] == "RUNNING":
                tasks.finish_operation(task_id, result={"source": source,
                    "error": str(exc)[:300]}, error_type=type(exc).__name__)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.pop(task_id, None)


def create_server(catalog: str | Path | None = None,
                  workspace: ProfileWorkspace | None = None) -> FastMCP:
    global _SERVER_READY
    if _SERVER_READY:
        return SERVER
    path, workspace = _paths(catalog, workspace)

    @SERVER.tool(name="edgebot_profile_get", description="Retorna apenas o perfil profissional local e campos confirmados; valores importados sem confirmação são omitidos.")
    def profile_get() -> dict:
        public, _ = _profile(workspace)
        return {"ok": True, "profile": _safe_profile(public)}

    @SERVER.tool(name="edgebot_search_preferences", description="Consulta preferências de busca salvas no mesmo catálogo usado pelo painel web.")
    def search_preferences() -> dict:
        with DiscoveredJobStore(path) as store:
            config = store.get_config("web-ui") or {"role": "", "keywords": [], "sources": ["remotive"],
                "location": "", "work_modes": ["remote"], "minimum_score": 0, "ashby_board": ""}
        return {"ok": True, "preferences": config,
                "available_public_sources": ["remotive", "ashby", "linkedin_cdp", "gupy_cdp", "catho_cdp"],
                "unavailable_sources": {}}

    @SERVER.tool(name="edgebot_browser_discover", description="Lê vagas públicas da aba Chrome gerenciada pelo proprietário (LinkedIn/Gupy/Catho), aplica pipeline comum de compatibilidade e persiste no catálogo. Não autentica nem envia candidaturas.")
    def browser_discover(source: str, port: int | None = None, minimum_score: int = 0,
                         allowed_origins: list[str] | None = None) -> dict:
        if source not in {"linkedin", "gupy", "catho"}:
            return {"ok": False, "error": {"code": "unsupported_source", "message": "Escolha linkedin, gupy ou catho."}}
        if type(minimum_score) is not int or not 0 <= minimum_score <= 100:
            return {"ok": False, "error": {"code": "invalid_score", "message": "minimum_score deve ficar entre 0 e 100."}}
        try:
            from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig
            from experimental.mvp.application_flow import MatchPolicy
            chosen_port = port if port is not None else int(os.environ.get("EDGEBOT_CDP_PORT", "9222"))
            defaults = (["https://www.linkedin.com"] if source == "linkedin" else
                        ["https://www.catho.com.br"] if source == "catho" else
                        ["https://www.gupy.io", "https://portal.gupy.io"])
            origins = tuple(allowed_origins or defaults)
            adapter = ChromeCdpAdapter(ChromeCdpConfig(port=chosen_port, allowed_origins=origins))
            try:
                tabs = adapter.initialize()
                public_tabs = [tab for tab in tabs if ("linkedin.com" in tab.url if source == "linkedin" else
                    "catho.com.br" in tab.url if source == "catho" else "gupy.io" in tab.url)]
                if not public_tabs:
                    return {"ok": False, "error": {"code": "tab_unavailable", "message": f"Nenhuma aba gerenciada de {source} está aberta. Abra uma página pública na sessão CDP configurada."}}
                public, profile = _profile(workspace)
                skills = frozenset(str(key) for key in (getattr(profile, "skill_ratings", {}) or {})) if profile else frozenset()
                if source == "linkedin":
                    adapter.select_tab(public_tabs[0].target_id)
                    query = " OR ".join(str(item) for item in (getattr(profile, "skill_ratings", {}) or {}).keys())
                    base_url = "https://www.linkedin.com/jobs/search/"
                    if query:
                        base_url += "?keywords=" + __import__("urllib.parse", fromlist=["quote_plus"]).quote_plus(query)
                    adapter.open_tab(base_url)
                else:
                    selected = public_tabs[0]
                    adapter.select_tab(selected.target_id)
                # New target was created by the same adapter, use it through its
                # selected page and persist with the shared discovery pipeline.
                with DiscoveredJobStore(path) as store:
                    prefs = store.get_config("web-ui") or {}
                    policy = MatchPolicy(required_skills=skills, minimum_score=minimum_score,
                        allowed_work_modes=frozenset(prefs.get("work_modes", ["remote"])),
                        allowed_locations=frozenset({str(prefs.get("location", "")).casefold()} - {""}))
                    provider = (LinkedInJobProvider() if source == "linkedin" else
                                CathoJobProvider() if source == "catho" else GupyJobProvider())
                    result = JobDiscoveryPipeline(provider, store).run(adapter, skills, policy)
                if profile:
                    for job, _match in zip(result.discovered, result.matches):
                        evaluation = evaluate_opportunity(job, profile,
                            location=(prefs.get("location") or ""),
                            work_modes=tuple(prefs.get("work_modes", ())),
                            minimum_score=minimum_score)
                        with OpportunityStore(path) as opportunities:
                            opportunities.save_assessment(job.stable_key, evaluation)
                return {"ok": True, "source": source, "found_count": len(result.discovered), "inserted_count": result.inserted,
                        "jobs": [{"stable_key": job.stable_key, "title": job.title, "company": job.company,
                                  "location": job.location, "work_mode": job.work_mode, "url": job.url,
                                  "description": job.description, "match_score": match.score}
                                 for job, match in zip(result.discovered, result.matches)],
                        "profile_state": public.get("state"), "tab": {"title": adapter.inspect_page().title, "url": adapter.inspect_page().url}}
            finally:
                adapter.close()
        except Exception as exc:
            return {"ok": False, "error": {"code": "browser_discovery_failed", "message": str(exc)[:300]}}

    @SERVER.tool(name="edgebot_company_research", description="Pesquisa um lote de até 10 empresas distintas por vez em mecanismo público. A meta de vagas é independente do lote de empresas; resultados são pistas para verificação.")
    def company_research(role: str, skills: list[str] | None = None, batch_size: int = 10,
                         offset: int = 0, location: str = "Brasil remoto") -> dict:
        if not isinstance(role, str) or not role.strip() or len(role) > 120 or type(batch_size) is not int or not 1 <= batch_size <= 10 or type(offset) is not int or offset < 0:
            return {"ok": False, "error": {"code": "invalid_request", "message": "Informe cargo, lote entre 1 e 10 e offset não negativo."}}
        from urllib.parse import quote_plus, urljoin, urlsplit
        import urllib.request
        terms = " ".join(str(item).strip()[:60] for item in (skills or [])[:8] if str(item).strip())
        query = f'{role} {terms} {location} vagas empresas careers recrutamento'.strip()
        url = "https://www.bing.com/search?q=" + quote_plus(query) + "&count=30&first=" + str(offset + 1)
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 EdgeBot local job research"})
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                html = response.read(1_500_000).decode("utf-8", "replace")
            from html import unescape
            links = re.findall(r'<li class="b_algo"[^>]*>.*?<h2><a href="(https?://[^"#]+)"[^>]*>(.*?)</a>', html, re.I | re.S)
            seen: set[str] = set()
            results = []
            for href, markup in links:
                if any(host in href.casefold() for host in ("bing.com", "youtube.com", "linkedin.com", "facebook.com", "instagram.com")):
                    continue
                title = " ".join(re.sub(r"<[^>]+>", " ", unescape(markup)).split())[:240]
                if len(title) < 12:
                    continue
                host = (urlsplit(href).hostname or "").removeprefix("www.").casefold()
                company = host.split(".")[0].replace("-", " ").title()
                if host and host not in seen:
                    seen.add(host)
                    results.append({"company": company, "domain": host, "title": title, "url": href[:1500],
                        "careers_url_candidate": href[:1500] if re.search(r"career|trabalhe|vaga|jobs|talent|oportun", href+title, re.I) else None,
                        "verified": False})
                if len(results) >= batch_size:
                    break
            # Verify the candidate domain directly and discover a careers link
            # from that site's own navigation. Search snippets alone are not proof.
            for item in results:
                homepage = f"https://{item['domain']}/"
                try:
                    verify_request = urllib.request.Request(homepage, headers={"User-Agent": "Mozilla/5.0 EdgeBot company research"})
                    with urllib.request.urlopen(verify_request, timeout=5) as response:
                        official_html = response.read(400_000).decode("utf-8", "replace")
                        final_host = (urlsplit(response.geturl()).hostname or "").removeprefix("www.").casefold()
                    anchors = re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', official_html, re.I | re.S)
                    careers = next((urljoin(homepage, href) for href, anchor in anchors
                        if re.search(r"careers?|trabalhe|talentos|vagas|oportunidades|jobs", href + " " + re.sub(r"<[^>]+>", " ", anchor), re.I)), None)
                    item["official_site_verified"] = bool(final_host == item["domain"] or final_host.endswith("." + item["domain"]))
                    item["official_site_url"] = response.geturl()
                    item["careers_url"] = careers
                    item["careers_page_verified"] = bool(careers)
                    item["published_vacancy_verified"] = bool(re.search(r"/vagas?/|/jobs?/|job-opening|requisition", item["url"], re.I)
                        and re.search(r"vaga|job|hiring|contrata|engenheir|analista|desenvolvedor|developer", item["title"], re.I))
                    item["verified"] = item["official_site_verified"]
                except Exception:
                    item["official_site_verified"] = False
                    item["careers_url"] = None
                    item["careers_page_verified"] = False
                    item["published_vacancy_verified"] = False
                    item["verified"] = False
            with DiscoveredJobStore(path) as store:
                previous = store.get_config("company-research") or {"hosts": []}
                prior = set(previous.get("hosts", []))
                fresh = [item for item in results if item["domain"] not in prior]
                store.set_config("company-research", {"hosts": sorted(prior | {item["domain"] for item in results}),
                    "last_query": query, "updated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
            return {"ok": True, "query": query, "batch_size": batch_size, "offset": offset,
                "companies": fresh, "duplicate_count": len(results)-len(fresh),
                "verification": {"official_site": "direct HTTPS homepage check", "careers_page": "first career link discovered on official homepage", "published_vacancy": "search result URL/title heuristic; inspect the job page to confirm requirements, location and modality"},
                "note": "Empresas e páginas corporativas têm verificação direta. A vaga continua pendente até abrir sua página e confirmar requisitos, local e modalidade."}
        except Exception as exc:
            return {"ok": False, "error": {"code": "company_search_failed", "message": str(exc)[:240]}}

    @SERVER.tool(name="edgebot_browser_inspect", description="Inspeciona a página e os campos visíveis da aba CDP escolhida; screenshot opcional retorna base64 em memória. Não lê valores de campos nem habilita submissão.")
    def browser_inspect(port: int | None = None, capture_screenshot: bool = False) -> dict:
        try:
            from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig
            allowed = ("https://www.linkedin.com", "https://www.gupy.io", "https://portal.gupy.io", "https://www.catho.com.br")
            adapter = ChromeCdpAdapter(ChromeCdpConfig(port=port or int(os.environ.get("EDGEBOT_CDP_PORT", "9222")), allowed_origins=allowed))
            try:
                tabs = adapter.initialize()
                if not tabs:
                    return {"ok": False, "error": {"code": "no_managed_tab", "message": "Nenhuma aba local ou gerenciada permitida."}}
                selected = next((tab for tab in tabs if any(tab.url.startswith(origin) for origin in allowed)), None)
                if selected is None:
                    return {"ok": False, "error": {"code": "tab_unavailable", "message": "Abra e selecione uma página pública LinkedIn, Gupy ou Catho na sessão CDP gerenciada."}}
                adapter.select_tab(selected.target_id)
                state = adapter.inspect_page()
                payload = {"ok": True, "title": state.title, "url": state.url,
                    "elements": [{"index": item.index, "tag": item.tag, "name": item.name,
                                  "type": item.input_type, "label": item.label, "disabled": item.disabled}
                                 for item in state.elements]}
                if capture_screenshot:
                    import base64
                    payload["screenshot_png_base64"] = base64.b64encode(adapter.visual_capture()).decode("ascii")
                return payload
            finally:
                adapter.close()
        except Exception as exc:
            return {"ok": False, "error": {"code": "browser_inspection_failed", "message": str(exc)[:250]}}

    @SERVER.tool(name="edgebot_auth_remote_start", description="Inicia login assistido temporário no celular usando uma aba da sessão Chrome existente. Cria/persiste checkpoint, vincula o listener somente ao IP LAN/Tailscale selecionado e retorna URL-capacidade. Não lança outro Chrome nem expõe CDP.")
    def auth_remote_start(login_url: str, bind_address: str = "127.0.0.1", task_id: str | None = None,
                          resume_task_id: str | None = None, allowed_origins: list[str] | None = None,
                          port: int = 0, ttl_seconds: int = 600) -> dict:
        global _REMOTE_AUTH_STARTING
        from urllib.parse import urlsplit
        from experimental.m2.f3.chrome_cdp import ChromeCdpConfig
        from experimental.mvp.chrome_session import ChromeSessionManager
        created = False
        manager = None
        bridge = None
        try:
            parsed = urlsplit(login_url)
            local = parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port is not None
            if not ((parsed.scheme == "https" and parsed.hostname) or local) or parsed.username or parsed.password or parsed.fragment:
                raise ValueError("login_url must be an exact HTTPS page (or 127.0.0.1 fixture in local tests)")
            if parsed.scheme == "https" and parsed.port not in (None, 443):
                raise ValueError("remote authentication currently supports standard HTTPS origins")
            origin = f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if local else "")
            origins = tuple(allowed_origins or (() if local else (origin,)))
            if not local and origin not in origins:
                raise ValueError("login_url origin must be included in allowed_origins")
            if task_id is None:
                with HumanTaskStore(path) as tasks:
                    task = tasks.create("login", message="Autenticação humana necessária na sessão Chrome EdgeBot.",
                        checkpoint={"resume_action": "remote-auth", "login_origin": origin,
                                    "resume_task_id": resume_task_id}, ttl_hours=1,
                        source="chrome-session")
                task_id, created = task["task_id"], True
            else:
                with HumanTaskStore(path) as tasks:
                    task = tasks.get(task_id)
                if not task or task["request_type"] not in {"login", "confirmation_code", "mfa"} or task["state"] != "WAITING_FOR_HUMAN":
                    raise ValueError("task_id must name an active human login/MFA checkpoint")
            with _REMOTE_AUTH_LOCK:
                if _REMOTE_AUTH_STARTING or any(not item[0].closed for item in _REMOTE_AUTH.values()):
                    raise ValueError("another task already has the single remote controller")
                if task_id in _REMOTE_AUTH and not _REMOTE_AUTH[task_id][0].closed:
                    raise ValueError("this task already has a live remote controller")
                _REMOTE_AUTH_STARTING = True
            manager = ChromeSessionManager(cdp_config_factory=lambda cdp_port: ChromeCdpConfig(
                port=cdp_port, timeout_seconds=3, allowed_origins=origins,
                allow_auth_routes=True, allow_existing_origin_tabs=True, allow_session_headers=True))
            manager.attach_existing()  # Attaches only; never launches an independent browser.
            adapter = manager.adapter
            if adapter is None:
                raise RuntimeError("existing EdgeBot Chrome session is unavailable")
            tabs = adapter.initialize()
            target = next((tab for tab in tabs if tab.url == login_url), None)
            if target is None:
                target = next((tab for tab in tabs if urlsplit(tab.url).scheme == parsed.scheme and
                               urlsplit(tab.url).netloc == parsed.netloc), None)
            if target is None:
                target = adapter.open_tab(login_url)
            else:
                adapter.select_tab(target.target_id)
                if adapter.inspect_page().url != login_url:
                    adapter.navigate(login_url)
            bridge = RemoteAuthBridge(adapter, path, task_id, login_url, bind_address,
                port=port, ttl_seconds=ttl_seconds)
            safe_login_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme and parsed.netloc else origin
            with HumanTaskStore(path) as tasks:
                task = tasks.get(task_id)
                checkpoint = {**task["checkpoint"], "resume_action": "remote-auth",
                    "login_origin": origin, "login_url": safe_login_url,
                    "remote_access_address": f"{bind_address}:{bridge.port}",
                    "remote_access_state": "active", "expires_in_seconds": ttl_seconds}
                tasks.update_auth_checkpoint(task_id, checkpoint=checkpoint)
            with _REMOTE_AUTH_LOCK:
                _REMOTE_AUTH[task_id] = (bridge, manager)
                _REMOTE_AUTH_STARTING = False
            def cleanup_remote_auth():
                bridge._closed.wait()
                if manager.adapter:
                    manager.adapter.close()  # detach this client; leave Chrome running
                with _REMOTE_AUTH_LOCK:
                    if _REMOTE_AUTH.get(task_id, (None,))[0] is bridge:
                        _REMOTE_AUTH.pop(task_id, None)
            threading.Thread(target=cleanup_remote_auth, name="edgebot-auth-remote-cleanup", daemon=True).start()
            return {"ok": True, "task_id": task_id, "state": "WAITING_FOR_HUMAN",
                "url": bridge.url, "bind_address": bind_address, "port": bridge.port,
                "expires_in_seconds": ttl_seconds, "same_chrome_session": True,
                "panel_hint": "Se o Painel Web (edgebot_web.py) estiver ativo, você também pode abrir a aba diretamente em Intervenções Humanas > Fazer login remotamente.",
                "message": "Abra a URL no celular. Qualquer dispositivo que alcance este endereço durante a janela pode interagir com a aba; use somente LAN/Tailscale. O acesso termina após login, cancelamento ou expiração."}
        except Exception as exc:
            with _REMOTE_AUTH_LOCK:
                _REMOTE_AUTH_STARTING = False
            if bridge is not None and not bridge.closed:
                bridge.cancel("Acesso não pôde ser preparado; listener encerrado.")
            if manager and manager.adapter:
                manager.adapter.close()
            if created and task_id:
                with HumanTaskStore(path) as tasks:
                    task = tasks.get(task_id)
                    if task and task["state"] == "WAITING_FOR_HUMAN":
                        tasks.transition(task_id, "FAILED", expected_revision=task["revision"],
                                         message="Acesso remoto não pôde ser iniciado.")
            return {"ok": False, "error": {"code": "auth_remote_start_failed", "message": str(exc)[:300]}}

    @SERVER.tool(name="edgebot_auth_remote_status", description="Consulta checkpoint e estado do acesso temporário de login pelo celular.")
    def auth_remote_status(task_id: str) -> dict:
        with HumanTaskStore(path) as tasks:
            task = tasks.get(task_id)
        if not task:
            return {"ok": False, "error": {"code": "not_found", "message": "Tarefa não encontrada."}}
        with _REMOTE_AUTH_LOCK:
            active = _REMOTE_AUTH.get(task_id)
        return {"ok": True, "task_id": task_id, "state": task["state"],
            "remote_access_state": task["checkpoint"].get("remote_access_state", "closed"),
            "remote_access_address": task["checkpoint"].get("remote_access_address"),
            "active": bool(active and not active[0].closed), "result": task.get("result")}

    @SERVER.tool(name="edgebot_auth_remote_cancel", description="Encerra imediatamente a porta temporária e cancela o checkpoint de autenticação sem fechar o Chrome EdgeBot.")
    def auth_remote_cancel(task_id: str) -> dict:
        with _REMOTE_AUTH_LOCK:
            active = _REMOTE_AUTH.pop(task_id, None)
        if active:
            active[0].cancel("Acesso encerrado pelo proprietário.")
            if active[1].adapter:
                active[1].adapter.close()
        else:
            with HumanTaskStore(path) as tasks:
                task = tasks.get(task_id)
                if task and task["state"] == "WAITING_FOR_HUMAN":
                    task = tasks.transition(task_id, "CANCELLED", expected_revision=task["revision"],
                                            message="Autenticação remota cancelada.")
        return {"ok": True, "task_id": task_id, "state": "CANCELLED", "port_closed": True}

    @SERVER.tool(name="edgebot_search_start", description="Inicia busca persistente nas APIs públicas Remotive e/ou Ashby. target_count é meta, sem teto definido; cada fonte mantém seus limites e políticas publicados.")
    def search_start(sources: list[str] | None = None, role: str | None = None,
                     keywords: list[str] | None = None, location: str | None = None,
                     work_modes: list[str] | None = None, ashby_board: str | None = None,
                     minimum_score: int | None = None, target_count: int = 50) -> dict:
        if type(target_count) is not int or target_count < 1:
            return {"ok": False, "error": {"code": "invalid_target", "message": "A meta deve ser positiva."}}
        with DiscoveredJobStore(path) as store:
            base = store.get_config("web-ui") or {"role": "", "keywords": [], "sources": ["remotive"],
                "location": "", "work_modes": ["remote"], "minimum_score": 0, "ashby_board": ""}
        config = dict(base)
        for key, value in (("sources", sources), ("role", role), ("keywords", keywords),
                           ("location", location), ("work_modes", work_modes),
                           ("ashby_board", ashby_board), ("minimum_score", minimum_score)):
            if value is not None:
                config[key] = value
        from edgebot_web import _clean_config
        try:
            config = _clean_config(config)
        except ValueError as exc:
            return {"ok": False, "error": {"code": "invalid_search", "message": str(exc)}}
        chosen = [source for source in config["sources"] if source in {"remotive", "ashby"}]
        if not chosen:
            return {"ok": False, "error": {"code": "source_unavailable", "message": "Selecione Remotive ou Ashby."}}
        if len(chosen) != len(config["sources"]):
            return {"ok": False, "error": {"code": "source_unavailable", "message": "LinkedIn/Gupy não estão habilitados para automação; use uma fonte pública configurada."}}
        if len(chosen) != 1:
            return {"ok": False, "error": {"code": "one_source_per_task", "message": "Escolha Remotive ou Ashby para esta busca. Após concluir, inicie a outra fonte; o catálogo combina os resultados."}}
        public, profile = _profile(workspace)
        active = []
        with HumanTaskStore(path) as tasks:
            running = [task for task in tasks.list(include_terminal=False)
                       if task["request_type"] == "job_discovery" and task["state"] == "RUNNING"]
            if running:
                return {"ok": False, "error": {"code": "search_running", "message": "Já existe uma busca ativa; consulte ou cancele sua tarefa.",
                        "task_id": running[0]["task_id"]}}
            for source in chosen:
                source_config = {**config, "sources": [source]}
                try:
                    task = tasks.start_operation("job_discovery", message=f"Buscando vagas públicas em {source}.",
                        checkpoint={"resume_action": "repeat-public-discovery", "config": source_config,
                                    "target_count": target_count}, execution_id=uuid.uuid4().hex,
                        source=source, profile_revision=profile.revision_id if profile else None)
                except RuntimeError as exc:
                    return {"ok": False, "error": {"code": "search_running", "message": str(exc)}}
                signal = SearchCancelSignal()
                thread = threading.Thread(target=_search_worker,
                    args=(path, workspace, task["task_id"], source_config, source, target_count, signal),
                    name=f"edgebot-search-{source}", daemon=True)
                with _ACTIVE_LOCK:
                    _ACTIVE[task["task_id"]] = (thread, signal)
                thread.start()
                active.append({"task_id": task["task_id"], "source": source})
        with DiscoveredJobStore(path) as store:
            before = len([1 for job, _ in store.list_jobs() if job.availability == "listed"])
        return {"ok": True, "tasks": active, "target_count": target_count,
                "catalog_listed_before": before,
                "profile_state": public.get("state"),
                "note": "A meta não limita nem simula resultados. Remotive retorna até 100 por consulta e recomenda no máximo quatro consultas/dia; cada feed Ashby público retorna até 500. A contagem real só é conhecida ao concluir."}

    @SERVER.tool(name="edgebot_task_get", description="Consulta estado e resultado persistentes de uma tarefa EdgeBot.")
    def task_get(task_id: str) -> dict:
        with HumanTaskStore(path) as tasks:
            return _public_task(tasks.get(task_id))

    @SERVER.tool(name="edgebot_task_list", description="Lista tarefas recentes, incluindo buscas e checkpoints recuperáveis.")
    def task_list(include_terminal: bool = True) -> dict:
        with HumanTaskStore(path) as tasks:
            rows = tasks.list(include_terminal=include_terminal)
        return {"ok": True, "tasks": [{key: row[key] for key in
            ("task_id", "request_type", "state", "created_at", "updated_at", "message", "source", "job_id", "result")}
            for row in rows[:100]]}

    @SERVER.tool(name="edgebot_task_cancel", description="Cancela uma busca ativa e registra o estado no checkpoint persistente.")
    def task_cancel(task_id: str) -> dict:
        with _ACTIVE_LOCK:
            active_task = _ACTIVE.get(task_id)
            if active_task:
                active_task[1].set()
        with HumanTaskStore(path) as tasks:
            task = tasks.get(task_id)
            if not task:
                return _public_task(None)
            if task["state"] == "RUNNING":
                task = tasks.transition(task_id, "CANCELLED", expected_revision=task["revision"],
                                        message="Busca cancelada pelo usuário.")
            return _public_task(task)

    @SERVER.tool(name="edgebot_task_resume", description="Retoma uma busca interrompida usando o mecanismo de recuperação já existente; não repete tarefas terminais.")
    def task_resume(task_id: str) -> dict:
        with _ACTIVE_LOCK:
            if task_id in _ACTIVE:
                return {"ok": False, "error": {"code": "task_active", "message": "A tarefa já está em execução."}}
        from edgebot_web import _recover_operation
        try:
            task = _recover_operation(path, workspace, task_id)
            return _public_task(task)
        except Exception as exc:
            return {"ok": False, "error": {"code": "resume_failed", "message": str(exc)[:300]}}

    @SERVER.tool(name="edgebot_opportunities_list", description="Lista oportunidades persistidas com estado de compatibilidade, ATS e revisão.")
    def opportunities_list(limit: int = 50, eligible_only: bool = False) -> dict:
        if type(limit) is not int or not 1 <= limit <= 500:
            return {"ok": False, "error": {"code": "invalid_limit", "message": "limit deve ficar entre 1 e 500."}}
        with DiscoveredJobStore(path) as store, OpportunityStore(path) as opp:
            states, assessments, ats_reviews = opp.states(), opp.assessments(), opp.ats_reviews()
            jobs = store.list_jobs()
        rows = []
        for job, match in jobs:
            if eligible_only and not match.eligible:
                continue
            rows.append({"stable_key": job.stable_key, "source": job.source,
                "title": job.title, "company": job.company, "location": job.location,
                "work_mode": job.work_mode, "url": job.url, "published_at": job.published_at,
                "availability": job.availability, "match_score": match.score,
                "match_eligible": match.eligible, "match_reason": match.reason,
                "status": states.get(job.stable_key, {}).get("status", "new"),
                "ats_review": ats_reviews.get(job.stable_key)})
        return {"ok": True, "count": len(rows[:limit]), "total_matching": len(rows), "opportunities": rows[:limit]}

    @SERVER.tool(name="edgebot_opportunity_get", description="Retorna descrição e evidências registradas para uma oportunidade específica.")
    def opportunity_get(stable_key: str) -> dict:
        try:
            job, match = _find_job(path, stable_key)
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "not_found", "message": str(exc)}}
        with OpportunityStore(path) as opportunities:
            review = opportunities.ats_review(stable_key)
        return {"ok": True, "opportunity": {**asdict(job), "compatibility": asdict(match),
            "ats_review": review}}

    @SERVER.tool(name="edgebot_compatibility_analyze", description="Recalcula compatibilidade com fatos confirmados do perfil e explica requisitos atendidos, ausentes ou desconhecidos.")
    def compatibility_analyze(stable_key: str) -> dict:
        try:
            job, _ = _find_job(path, stable_key)
            public, profile = _profile(workspace)
            if profile is None or public.get("state") == "empty":
                raise ValueError("Perfil não importado.")
            with DiscoveredJobStore(path) as store:
                config = store.get_config("web-ui") or {}
            result = evaluate_opportunity(job, profile, location=config.get("location", ""),
                work_modes=tuple(config.get("work_modes", ())), minimum_score=config.get("minimum_score", 0))
            with OpportunityStore(path) as opportunities:
                opportunities.save_assessment(stable_key, result)
            return {"ok": True, "stable_key": stable_key, "assessment": asdict(result),
                    "profile_revision": profile.revision_id}
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "analysis_failed", "message": str(exc)}}

    @SERVER.tool(name="edgebot_ats_analyze", description="Extrai sinais de requisitos e palavras-chave da vaga e classifica cada um frente ao perfil confirmado; não promete pontuação de ATS externo.")
    def ats_analyze(stable_key: str) -> dict:
        result = compatibility_analyze(stable_key)
        if not result.get("ok"):
            return result
        job, _ = _find_job(path, stable_key)
        public, _profile_value = _profile(workspace)
        confirmed_text = " ".join(str(value) for key, value in public.get("fields", {}).items()
            if public.get("field_states", {}).get(key) == "confirmed")
        description = "\n".join(part for part in (job.title, job.description or "") if part)
        checks = result["assessment"]["checks"]
        confirmed_skills = public.get("fields", {}).get("skill_ratings", {})
        confirmed_skills = confirmed_skills if isinstance(confirmed_skills, dict) else {}
        relevant_terms = sorted({item["requirement"] for item in checks} |
            {str(skill) for skill in confirmed_skills
             if re.search(r"(?<![\w])" + re.escape(str(skill)) + r"(?![\w])", description, re.I)})
        term_coverage = [{"term": term, "present_in_confirmed_profile": term.casefold() in confirmed_text.casefold()}
                         for term in relevant_terms]
        resume_text = "\n".join(text for _kind, text in resume_sections(_profile_value, job=job))
        suggestions = [{"skill": skill, "confirmed_level": level,
            "already_in_resume": str(skill).casefold() in resume_text.casefold(),
            "suggested_wording": (f"Destacar {skill} entre as competências técnicas confirmadas"
                if str(skill).casefold() not in resume_text.casefold() else None)}
            for skill, level in confirmed_skills.items()
            if re.search(r"(?<![\w])" + re.escape(str(skill)) + r"(?![\w])", description, re.I)]
        return {"ok": True, "stable_key": stable_key, "requirements": checks,
            "exclusions": result["assessment"]["exclusions"], "summary": result["assessment"]["summary"],
            "term_coverage": term_coverage, "confirmed_skill_suggestions": suggestions,
            "description_available": bool(description),
            "limitation": "Classificação baseada no texto público da vaga e apenas nos fatos confirmados; não representa decisão nem pontuação de ATS externo."}

    @SERVER.tool(name="edgebot_ats_prepare", description="Gera currículo ATS e carta para revisão. A versão fica pendente e não pode ser usada em preparação de candidatura até aprovação explícita do mesmo digest.")
    def ats_prepare(stable_key: str, selected_fields: list[str] | None = None) -> dict:
        try:
            job, _ = _find_job(path, stable_key)
            public, profile = _profile(workspace)
            if profile is None or public.get("state") == "empty":
                raise ValueError("Perfil não importado.")
            lines = resume_sections(profile, selected_fields=selected_fields, job=job)
            job_text = " ".join((job.title, job.description or ""))
            ratings = getattr(profile, "skill_ratings", {}) or {}
            relevant_skills = [(name, level) for name, level in sorted(ratings.items(), key=lambda item: str(item[0]).casefold())
                if re.search(r"(?<![\w])" + re.escape(str(name)) + r"(?![\w])", job_text, re.I)]
            existing_text = " ".join(text for _kind, text in lines).casefold()
            missing_skills = [(name, level) for name, level in relevant_skills
                              if str(name).casefold() not in existing_text]
            if missing_skills:
                heading_index = next((index for index, (kind, text) in enumerate(lines)
                                      if kind == "heading" and text == "COMPETÊNCIAS TÉCNICAS"), None)
                skill_line = "; ".join(f"{name} (nível {level}/10)" for name, level in missing_skills)
                if heading_index is None:
                    lines.extend([("heading", "COMPETÊNCIAS TÉCNICAS"), ("body", skill_line)])
                else:
                    lines.insert(heading_index + 1, ("body", skill_line))
            draft = prepare_application_draft(job, profile, profile_revision=profile.revision_id)
            letter_lines = [("title", f"Carta de apresentação — {job.title}"), ("body", draft["cover_letter"])]
            resume_pdf, resume_docx = render_pdf(lines), render_docx(lines)
            letter_pdf, letter_docx = render_pdf(letter_lines), render_docx(letter_lines)
            versions = {"resume_pdf": hashlib.sha256(resume_pdf).hexdigest(),
                        "resume_docx": hashlib.sha256(resume_docx).hexdigest(),
                        "letter_pdf": hashlib.sha256(letter_pdf).hexdigest(),
                        "letter_docx": hashlib.sha256(letter_docx).hexdigest()}
            canonical = json.dumps({"resume": lines, "letter": letter_lines, "artifacts": versions,
                "job": stable_key, "job_digest": job.evidence.content_sha256,
                "profile_revision": profile.revision_id}, ensure_ascii=False,
                sort_keys=True, separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha256(canonical).hexdigest()
            for content in (resume_pdf, resume_docx, letter_pdf, letter_docx):
                # Each artifact's own digest is the protected workspace lookup identity.
                item_digest = hashlib.sha256(content).hexdigest()
                ext = "pdf" if content[:5] == b"%PDF-" else "docx"
                workspace.save_generated_document(item_digest, ext, content)
            preparation = {"stable_key": stable_key, "job_digest": job.evidence.content_sha256,
                "profile_revision": profile.revision_id, "resume_sections": lines,
                "cover_letter": draft["cover_letter"], "verified_claims": draft["verified_claims"],
                "keyword_coverage": [name for name, _level in relevant_skills],
                "added_confirmed_skills": [name for name, _level in missing_skills],
                "ats_document_digest": digest, "artifact_digests": versions,
                "missing_information": draft["missing_information"], "state": "PENDING_REVIEW"}
            preparation = workspace.save_preparation(preparation)
            with OpportunityStore(path) as opportunities:
                review = opportunities.request_ats_review(stable_key, document_digest=digest,
                    profile_revision=profile.revision_id, job_digest=job.evidence.content_sha256)
            return {"ok": True, "state": "PENDING_REVIEW", "preparation_id": preparation["preparation_id"],
                "stable_key": stable_key, "document_digest": digest, "review_version": review["version"],
                "profile_revision": profile.revision_id, "company": job.company, "title": job.title,
                "resume_text": "\n".join(text for _kind, text in lines),
                "cover_letter": draft["cover_letter"], "verified_claims": draft["verified_claims"],
                "keyword_coverage": sorted({word.casefold() for word in job.title.split()
                    if len(word) > 2 and any(word.casefold() in text.casefold() for _kind, text in lines)}),
                "artifact_digests": versions, "missing_information": draft["missing_information"],
                "warning": "Revise os arquivos finais antes de aprovar. Aprovação do currículo não autoriza envio."}
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "ats_prepare_failed", "message": str(exc)}}

    @SERVER.tool(name="edgebot_ats_review", description="Consulta o estado de revisão humana do digest ATS exato; não aprova em nome do proprietário.")
    def ats_review(stable_key: str) -> dict:
        try:
            with OpportunityStore(path) as opportunities:
                result = opportunities.ats_review(stable_key)
            return {"ok": True, "review": result,
                    "note": "Somente uma confirmação do proprietário no painel autenticado conclui a aprovação."}
        except ValueError as exc:
            return {"ok": False, "error": {"code": "review_failed", "message": str(exc)}}

    @SERVER.tool(name="edgebot_ats_review_request", description="Solicita revisão do proprietário para o documento ATS exato e cria checkpoint visível no painel autenticado. A LLM não consegue aprovar por ele.")
    def ats_review_request(stable_key: str, document_digest: str) -> dict:
        try:
            job, _ = _find_job(path, stable_key)
            preparation = next((item for item in reversed(workspace.preparations(stable_key))
                               if item.get("ats_document_digest") == document_digest), None)
            profile = workspace.profile_for_matching()
            if (preparation is None or preparation.get("profile_revision") != profile.revision_id
                    or preparation.get("job_digest") != job.evidence.content_sha256):
                raise ValueError("Currículo, vaga ou perfil mudou; gere uma nova versão antes de pedir aprovação.")
            with OpportunityStore(path) as opportunities:
                review = opportunities.ats_review(stable_key)
            if not review or review["document_digest"] != document_digest or review["status"] != "pending_review":
                raise ValueError("não há uma revisão pendente para este documento")
            with HumanTaskStore(path) as tasks:
                existing = next((task for task in tasks.list(include_terminal=False)
                    if task["request_type"] == "document_review" and task["state"] in {"WAITING_FOR_HUMAN", "RESUMING"}
                    and task["checkpoint"].get("resume_action") == "approve-ats-document"
                    and task["checkpoint"].get("document_digest") == document_digest), None)
                if existing:
                    task = existing
                else:
                    task = tasks.create("document_review",
                        message=f"Revise o currículo ATS: {job.title} · {job.company or 'empresa não informada'}.",
                        checkpoint={"resume_action": "approve-ats-document", "stable_key": stable_key,
                                    "document_digest": document_digest, "expected_version": review["version"]},
                        source=job.source, job_id=stable_key, profile_revision=profile.revision_id)
            return {"ok": True, "task_id": task["task_id"], "state": task["state"],
                    "stable_key": stable_key, "document_digest": document_digest,
                    "review_version": review["version"],
                    "message": "Abra o EdgeBot no computador/celular, confira o documento e aprove o checkpoint. A ferramenta MCP não pode aprová-lo por você."}
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "review_request_failed", "message": str(exc)}}

    @SERVER.tool(name="edgebot_ats_export", description="Exporta PDF ou DOCX da versão ATS gerada para o diretório local protegido do workspace, para abertura e revisão pelo proprietário.")
    def ats_export(document_digest: str, file_format: str, kind: str = "resume") -> dict:
        if file_format not in {"pdf", "docx"} or kind not in {"resume", "letter"}:
            return {"ok": False, "error": {"code": "invalid_format", "message": "Escolha currículo/carta e PDF/DOCX."}}
        try:
            preparation = next((item for item in reversed(workspace.preparations())
                               if item.get("ats_document_digest") == document_digest), None)
            if preparation is None:
                raise ValueError("ATS document version not found")
            artifact_key = f"{kind}_{file_format}"
            artifact_digest = preparation.get("artifact_digests", {}).get(artifact_key)
            if not artifact_digest:
                raise ValueError("ATS artifact is unavailable")
            content = workspace.generated_document(artifact_digest, file_format)
            output = workspace.root / "exports"
            output.mkdir(parents=True, exist_ok=True)
            profile = workspace.profile_for_matching(preparation.get("profile_revision"))
            job, _ = _find_job(path, preparation["stable_key"])
            from re import sub
            subject = job.title if kind == "resume" else "Carta_" + job.title
            safe_subject = sub(r"[^A-Za-z0-9]+", "_", subject).strip("_")[:48] or "Oportunidade"
            filename = f"EdgeBot_{safe_subject}_{document_digest[:10]}.{file_format}"
            destination = output / filename
            destination.write_bytes(content)
            workspace.record_export(revision_id=profile.revision_id, kind=f"ats_{kind}",
                                    file_format=file_format, stable_key=preparation["stable_key"])
            return {"ok": True, "path": str(destination), "format": file_format,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "note": "Arquivo gerado localmente para revisão; ainda não aprovado para candidatura."}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": {"code": "export_failed", "message": str(exc)[:250]}}

    @SERVER.tool(name="edgebot_answers_list", description="Lista somente respostas profissionais confirmadas e os contextos permitidos para reutilização.")
    def answers_list(context: str | None = None) -> dict:
        with ApplicationAssistStore(path) as answers:
            return {"ok": True, "answers": answers.answers(context)}

    @SERVER.tool(name="edgebot_answer_confirm", description="Propõe uma resposta para confirmação do proprietário no painel. Só fica reutilizável no banco depois da aprovação humana com evidência e contextos.")
    def answer_confirm(question: str, category: str, answer: str, evidence: str,
                       contexts: list[str], profile_revision: str | None = None) -> dict:
        try:
            if profile_revision:
                public, _ = _profile(workspace)
                if profile_revision != public.get("revision_id"):
                    raise ValueError("profile_revision is not the active confirmed profile")
            with HumanTaskStore(path) as tasks:
                task = tasks.create("operation_approval", message="Confirme a resposta profissional proposta antes de reutilizar em candidaturas.",
                    checkpoint={"resume_action": "approve-professional-answer", "question": question,
                        "category": category, "answer": answer, "evidence": evidence,
                        "contexts": contexts, "profile_revision": profile_revision},
                    source="application_answers", profile_revision=profile_revision)
            return {"ok": True, "status": "WAITING_FOR_OWNER_APPROVAL", "task_id": task["task_id"],
                    "message": "A resposta só poderá ser usada após sua aprovação no painel EdgeBot."}
        except ValueError as exc:
            return {"ok": False, "error": {"code": "answer_invalid", "message": str(exc)}}

    @SERVER.tool(name="edgebot_application_prepare", description="Cria rascunho e checkpoint persistente de candidatura após aprovação do currículo ATS exato. Nenhum envio é feito.")
    def application_prepare(stable_key: str, document_digest: str) -> dict:
        try:
            job, _ = _find_job(path, stable_key)
            public, profile = _profile(workspace)
            if profile is None or public.get("state") == "empty":
                raise ValueError("Perfil não importado.")
            with OpportunityStore(path) as opportunities:
                approval = opportunities.ats_review(stable_key)
            if not approval or approval["status"] != "approved" or approval["document_digest"] != document_digest:
                return {"ok": False, "error": {"code": "approval_required", "message": "A versão ATS desta vaga precisa ser aprovada antes de preparar a candidatura."}}
            if approval["profile_revision"] != profile.revision_id or approval["job_digest"] != job.evidence.content_sha256:
                return {"ok": False, "error": {"code": "approval_stale", "message": "Perfil ou vaga mudou; gere e revise uma nova versão."}}
            existing = next((item for item in reversed(workspace.preparations(stable_key))
                             if item.get("ats_document_digest") == document_digest), None)
            if existing is None:
                return {"ok": False, "error": {"code": "document_unavailable", "message": "A versão aprovada não está disponível no workspace."}}
            result = {"state": "PREPARING", "stable_key": stable_key,
                "document_digest": document_digest, "company": job.company, "title": job.title,
                "url": job.url, "profile_revision": profile.revision_id,
                "missing_information": existing.get("missing_information", []),
                "cover_letter": existing.get("cover_letter"),
                "send_enabled": False,
                "message": "Rascunho local pronto para preencher e revisar; envio exige autorização separada."}
            checkpoint = {"phase": "prepared", "stable_key": stable_key,
                "document_digest": document_digest, "profile_revision": profile.revision_id,
                "filled_values": {}, "attached_document": False}
            with ApplicationAssistStore(path) as store:
                run = store.create_run(stable_key, document_digest, profile.revision_id, checkpoint)
            with HumanTaskStore(path) as tasks:
                operation = tasks.start_operation("application_preparation",
                    message=f"Candidatura assistida: {job.title} · {job.company or 'empresa'}",
                    checkpoint={"resume_action": "assisted-application", "run_id": run["run_id"],
                        "stable_key": stable_key, "document_digest": document_digest, "phase": "prepared",
                        "owner_approved": True, "allow_submission": False},
                    execution_id=run["run_id"], source=job.source, job_id=stable_key,
                    profile_revision=profile.revision_id)
            result.update({"state": "PREPARING", "run_id": run["run_id"], "task_id": operation["task_id"]})
            with OpportunityStore(path) as opportunities:
                opportunities.save_draft(stable_key, result)
                opportunities.set_state(stable_key, "preparing")
            return {"ok": True, "application": result}
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "preparation_failed", "message": str(exc)}}

    @SERVER.tool(name="edgebot_application_inspect", description="Abre/inspeciona a vaga na sessão Chrome EdgeBot existente, lista campos sem ler valores e cria checkpoint. Login detectado inicia a ponte AUTH-REMOTE automaticamente.")
    def application_inspect(run_id: str, port: int | None = None, capture_screenshot: bool = False,
                            auth_bind_address: str | None = None) -> dict:
        adapter = None
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            state = adapter.inspect_page()
            form = adapter.inspect_form()
            login_detected = ("password" in state.url.casefold() or "login" in state.url.casefold()
                or any(field.get("sensitive") and field.get("type") == "password"
                       for frm in form["forms"] for field in frm["fields"]))
            with ApplicationAssistStore(path) as store:
                run = store.checkpoint(run_id, status="WAITING_FOR_AUTH" if login_detected else "FORM_INSPECTED",
                    page_url=state.url, checkpoint={**run["checkpoint"], "phase": "login_required" if login_detected else "form_inspected",
                        "form_count": len(form["forms"]), "field_count": sum(len(f["fields"]) for f in form["forms"])})
            result = {"ok": True, "run_id": run_id, "url": state.url, "title": state.title,
                "forms": form["forms"], "login_required": login_detected,
                "screenshot_png_base64": None}
            if capture_screenshot:
                import base64
                result["screenshot_png_base64"] = base64.b64encode(adapter.visual_capture()).decode("ascii")
            if login_detected:
                with HumanTaskStore(path) as tasks:
                    operation = tasks.get(next((t["task_id"] for t in tasks.list(include_terminal=False)
                        if t.get("execution_id") == run_id and t["request_type"] == "application_preparation"), ""))
                    if operation and operation["state"] == "RUNNING":
                        tasks.transition(operation["task_id"], "WAITING_FOR_HUMAN", expected_revision=operation["revision"],
                                         message="Aguardando autenticação na aba da vaga.")
                    login = tasks.create("login", message="Login necessário para continuar candidatura assistida.",
                        checkpoint={"resume_action": "remote-auth", "resume_task_id": operation["task_id"] if operation else None,
                                    "login_origin": __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(state.url).scheme + "://" + __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(state.url).netloc},
                        source="chrome-session", job_id=run["stable_key"], profile_revision=run["profile_revision"])
                parsed_origin = __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(state.url)
                allowed = [f"{parsed_origin.scheme}://{parsed_origin.netloc}"] if parsed_origin.scheme == "https" else None
                remote = auth_remote_start(state.url, bind_address=_auth_bind_address(auth_bind_address), task_id=login["task_id"],
                    resume_task_id=operation["task_id"] if operation else None, allowed_origins=allowed)
                result["auth_remote"] = remote
                result["state"] = "WAITING_FOR_HUMAN" if remote.get("ok") else "AUTH_BRIDGE_FAILED"
            return result
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_inspection_failed", "message": str(exc)[:300]}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_fill", description="Preenche somente dados confirmados do perfil ou respostas aprovadas; suporta texto, select e checkbox. Valores sensíveis e respostas livres são recusados.")
    def application_fill(run_id: str, actions: list[dict], port: int | None = None) -> dict:
        adapter = None
        try:
            if type(actions) is not list or not 1 <= len(actions) <= 50:
                raise ValueError("informe de 1 a 50 campos")
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            public, _profile_obj = _profile(workspace)
            confirmed = {key: value for key, value in public.get("fields", {}).items()
                if public.get("field_states", {}).get(key) == "confirmed"}
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            form = adapter.inspect_form()
            known = {field["selector"]: field for one in form["forms"] for field in one["fields"]}
            filled = dict(run["checkpoint"].get("filled_values", {}))
            completed, missing = [], []
            with ApplicationAssistStore(path) as answer_store:
                for action in actions:
                    if not isinstance(action, dict) or action.get("selector") not in known:
                        raise ValueError("selector precisa corresponder a um campo inspecionado")
                    selector, field = action["selector"], known[action["selector"]]
                    if field["disabled"] or field["sensitive"] or field["type"] in {"password", "hidden", "file", "submit"}:
                        raise ValueError("campo sensível, bloqueado, upload ou envio deve ser tratado no fluxo específico")
                    if not field.get("visible"):
                        raise ValueError("campo não está visível na etapa atual do formulário")
                    value = None
                    source = action.get("source")
                    if source == "profile":
                        key = action.get("profile_field")
                        if key in confirmed:
                            value = confirmed[key]
                    elif source == "answer":
                        answer = answer_store.get_answer(action.get("answer_id", ""))
                        if answer and (not answer["contexts"] or run["stable_key"] in answer["contexts"] or job.source in answer["contexts"]):
                            value = answer["answer"]
                    if value is None:
                        missing.append({"selector": selector, "label": field["label"], "needs_owner_confirmation": True})
                        continue
                    if type(value) not in {str, int, float} or len(str(value)) > 16_384:
                        missing.append({"selector": selector, "label": field["label"], "needs_owner_confirmation": True,
                                        "reason": "confirmed_value_is_not_a_scalar"})
                        continue
                    with ApplicationAssistStore(path) as store:
                        store.checkpoint(run_id, status="FILLING", page_url=adapter.inspect_page().url,
                            checkpoint={**run["checkpoint"], "phase": "field_action_in_progress",
                                "pending_selector": selector, "filled_values": filled})
                    if field["tag"] == "select":
                        adapter.fill_choice(selector, str(value))
                    elif field["type"] in {"checkbox", "radio"}:
                        adapter.fill_choice(selector, str(action.get("value", "on")), checked=bool(action.get("checked", True)))
                    elif field["tag"] in {"input", "textarea"}:
                        adapter.fill_text(selector, str(value))
                    else:
                        missing.append({"selector": selector, "label": field["label"], "needs_visual_interpretation": True})
                        continue
                    if not adapter.verify_field(selector, str(value), checked=bool(action.get("checked", True)) if field["type"] in {"checkbox", "radio"} else None):
                        raise RuntimeError("campo não confirmou o preenchimento; operação pausada sem repetir")
                    filled[selector] = {"source": source, "field": action.get("profile_field") if source == "profile" else action.get("answer_id"),
                                        "value": str(value)}
                    completed.append(selector)
                    with ApplicationAssistStore(path) as store:
                        run = store.checkpoint(run_id, status="FILLING", page_url=adapter.inspect_page().url,
                            checkpoint={**run["checkpoint"], "phase": "field_verified",
                                "filled_values": filled, "pending_selector": None})
            with ApplicationAssistStore(path) as store:
                run = store.checkpoint(run_id, status="FORM_PARTIALLY_FILLED" if missing else "FORM_FILLED",
                    page_url=adapter.inspect_page().url, checkpoint={**run["checkpoint"], "phase": "filled",
                        "filled_values": filled, "missing_fields": missing})
            return {"ok": True, "run_id": run_id, "filled_fields": completed, "missing_fields": missing,
                    "result": "verified" if not missing else "owner_input_required"}
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_fill_failed", "message": str(exc)[:250], "replay_safe": False}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_attach_resume", description="Anexa PDF/DOCX gerado para a vaga somente após aprovação do digest ATS exato.")
    def application_attach_resume(run_id: str, selector: str, file_format: str = "pdf", port: int | None = None) -> dict:
        adapter = None
        try:
            if file_format not in {"pdf", "docx"}:
                raise ValueError("formato deve ser pdf ou docx")
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            job, _ = _find_job(path, run["stable_key"])
            with OpportunityStore(path) as opportunities:
                approval = opportunities.ats_review(run["stable_key"])
            if not approval or approval["status"] != "approved" or approval["document_digest"] != run["document_digest"]:
                raise PermissionError("currículo ATS desta vaga ainda não está aprovado")
            preparation = next((item for item in reversed(workspace.preparations(run["stable_key"]))
                               if item.get("ats_document_digest") == run["document_digest"]), None)
            artifact_digest = (preparation or {}).get("artifact_digests", {}).get(f"resume_{file_format}")
            if not artifact_digest:
                raise ValueError("arquivo aprovado indisponível")
            content = workspace.generated_document(artifact_digest, file_format)
            output = workspace.root / "exports"
            output.mkdir(parents=True, exist_ok=True)
            destination = output / f"EdgeBot_approved_{run['document_digest'][:16]}.{file_format}"
            if destination.exists() and hashlib.sha256(destination.read_bytes()).hexdigest() != hashlib.sha256(content).hexdigest():
                raise RuntimeError("arquivo existente não corresponde ao documento aprovado")
            if not destination.exists():
                destination.write_bytes(content)
            adapter = _application_browser(job, port)
            with ApplicationAssistStore(path) as store:
                store.checkpoint(run_id, status="ATTACHING_DOCUMENT", page_url=adapter.inspect_page().url,
                    checkpoint={**run["checkpoint"], "phase": "document_attach_in_progress"})
            fields = {f["selector"]: f for form in adapter.inspect_form()["forms"] for f in form["fields"]}
            if selector not in fields or fields[selector]["type"] != "file":
                raise ValueError("selector não é um upload inspecionado")
            if not fields[selector].get("visible"):
                raise ValueError("campo de upload não está visível na etapa atual")
            adapter.set_file_input(selector, str(destination.resolve()))
            if not adapter.verify_file_input(selector):
                raise RuntimeError("Chrome não confirmou o arquivo anexado")
            with ApplicationAssistStore(path) as store:
                store.checkpoint(run_id, status="DOCUMENT_ATTACHED", page_url=adapter.inspect_page().url,
                    checkpoint={**run["checkpoint"], "phase": "resume_attached", "attached_document": True,
                        "attached_digest": run["document_digest"], "attachment_format": file_format})
            return {"ok": True, "run_id": run_id, "attached": True, "document_digest": run["document_digest"], "format": file_format}
        except Exception as exc:
            return {"ok": False, "error": {"code": "resume_attach_failed", "message": str(exc)[:250]}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_advance", description="Avança uma etapa com botão não submit, registra checkpoint e retorna a nova estrutura do formulário.")
    def application_advance(run_id: str, selector: str, port: int | None = None) -> dict:
        adapter = None
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            before_url = adapter.inspect_page().url
            before_form = adapter.inspect_form()
            before_visible = tuple(tuple(field["selector"] for field in form["fields"] if field.get("visible"))
                for form in before_form["forms"] if form.get("visible"))
            with ApplicationAssistStore(path) as store:
                store.checkpoint(run_id, status="ADVANCING", page_url=adapter.inspect_page().url,
                    checkpoint={**run["checkpoint"], "phase": "step_action_in_progress", "pending_selector": selector})
            adapter.click_step(selector)
            form = adapter.inspect_form()
            after_visible = tuple(tuple(field["selector"] for field in item["fields"] if field.get("visible"))
                for item in form["forms"] if item.get("visible"))
            if form["url"] == before_url and after_visible == before_visible:
                raise RuntimeError("etapa não mudou após o clique; confira visualmente antes de continuar")
            with ApplicationAssistStore(path) as store:
                store.checkpoint(run_id, status="FORM_INSPECTED", page_url=form["url"],
                    checkpoint={**run["checkpoint"], "phase": "next_step", "form_count": len(form["forms"])})
            return {"ok": True, "run_id": run_id, "url": form["url"], "forms": form["forms"]}
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_advance_failed", "message": str(exc)[:240], "replay_safe": False}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_visual_action", description="Usa o GUI-FALLBACK-001 existente quando HTML/CDP não consegue operar um controle. Aceita apenas cliques/rolagem/teclas e texto vindo do perfil ou banco confirmado; botões de envio são bloqueados.")
    def application_visual_action(run_id: str, actions: list[dict], fallback_reason: str,
                                  port: int | None = None) -> dict:
        adapter = None
        try:
            if type(actions) is not list or not 1 <= len(actions) <= 20:
                raise ValueError("informe de 1 a 20 ações visuais")
            if fallback_reason not in {"temporarily_unavailable", "unsupported_operation", "navigation_failed"}:
                raise ValueError("fallback_reason inválido")
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            job, _ = _find_job(path, run["stable_key"])
            public, _ = _profile(workspace)
            confirmed = {key: value for key, value in public.get("fields", {}).items()
                if public.get("field_states", {}).get(key) == "confirmed"}
            adapter = _application_browser(job, port)
            from experimental.mvp.gui_interaction import CdpGuiAdapter, GuiAction, execute_authorized_gui_fallback
            planned = []
            visual_filled = []
            form_fields = {field["selector"]: field for form in adapter.inspect_form()["forms"] for field in form["fields"]}
            with ApplicationAssistStore(path) as answers:
                for item in actions:
                    kind = item.get("kind") if isinstance(item, dict) else None
                    if kind in {"click", "double_click", "scroll"}:
                        planned.append(GuiAction(kind, x=item.get("x"), y=item.get("y"),
                            delta_x=item.get("delta_x", 0), delta_y=item.get("delta_y", 0)))
                    elif kind == "press_keys":
                        keys = item.get("keys")
                        if type(keys) is not list or not keys or any(type(key) is not str for key in keys):
                            raise ValueError("keys inválidas")
                        planned.append(GuiAction(kind, keys=tuple(keys)))
                    elif kind == "type_answer":
                        answer = answers.get_answer(item.get("answer_id", ""))
                        if not answer or (answer["contexts"] and run["stable_key"] not in answer["contexts"] and job.source not in answer["contexts"]):
                            raise ValueError("resposta não está confirmada para esta vaga")
                        selector = item.get("field_selector")
                        field = form_fields.get(selector)
                        if not field or not field.get("visible") or field["sensitive"]:
                            raise ValueError("field_selector deve apontar para controle visível e não sensível")
                        planned.append(GuiAction("type_text", text=answer["answer"]))
                        visual_filled.append((selector, answer["answer"], "answer", answer["answer_id"]))
                    elif kind == "type_profile":
                        value = confirmed.get(item.get("profile_field"))
                        selector = item.get("field_selector")
                        field = form_fields.get(selector)
                        if type(value) not in {str, int, float} or not field or not field.get("visible") or field["sensitive"]:
                            raise ValueError("campo e dado escalar do perfil precisam estar confirmados")
                        planned.append(GuiAction("type_text", text=str(value)))
                        visual_filled.append((selector, str(value), "profile", item["profile_field"]))
                    else:
                        raise ValueError("ação visual fora da lista permitida")
            with HumanTaskStore(path) as task_store:
                task_id = next((task["task_id"] for task in task_store.list(include_terminal=False)
                    if task["request_type"] == "application_preparation" and task.get("execution_id") == run_id
                    and task["state"] == "RUNNING"), None)
            if not task_id:
                raise ValueError("checkpoint de candidatura não está ativo; retome antes do fallback visual")
            visual_adapter = CdpGuiAdapter(adapter)
            snapshots = []
            with HumanTaskStore(path) as tasks:
                outcome = execute_authorized_gui_fallback(store=tasks, parent_task_id=task_id,
                    adapter=visual_adapter, actions=tuple(planned), fallback_reason=fallback_reason,
                    allowed_actions=frozenset(action.kind for action in planned) | {"capture"},
                    allow_sensitive_input=False, allow_submission=False,
                    on_session=lambda _operation_id, session: snapshots.append(session.capture()) if session else None)
            for selector, expected, _source, _reference in visual_filled:
                if not adapter.verify_field(selector, expected):
                    raise RuntimeError("GUI fallback não confirmou o texto; revise visualmente e não repita automaticamente")
            with ApplicationAssistStore(path) as store:
                filled_values = dict(run["checkpoint"].get("filled_values", {}))
                for selector, expected, source, reference in visual_filled:
                    filled_values[selector] = {"source": source, "field": reference, "value": expected}
                store.checkpoint(run_id, status="VISUAL_STEP_VERIFIED", page_url=adapter.inspect_page().url,
                    checkpoint={**run["checkpoint"], "phase": "visual_fallback_verified",
                        "visual_task_id": outcome["task_id"], "visual_actions_verified": outcome["actions_verified"],
                        "filled_values": filled_values})
            import base64
            return {"ok": True, "run_id": run_id, "task_id": outcome["task_id"],
                "actions_verified": outcome["actions_verified"],
                "screenshot_png_base64": base64.b64encode(snapshots[0].png).decode("ascii") if snapshots else None,
                "form": adapter.inspect_form()}
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_visual_fallback_failed", "message": str(exc)[:250], "replay_safe": False}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_review", description="Apresenta estado final, campos obrigatórios, documentos e digest imutável para revisão/autorização do proprietário.")
    def application_review(run_id: str, port: int | None = None, capture_screenshot: bool = False) -> dict:
        adapter = None
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            form = adapter.inspect_form()
            required = [{"selector": f["selector"], "label": f["label"], "filled": f["selector"] in run["checkpoint"].get("filled_values", {}) or f.get("type") == "file" and run["checkpoint"].get("attached_document")}
                for one in form["forms"] for f in one["fields"] if f.get("required") and not f["sensitive"]]
            with ApplicationAssistStore(path) as store:
                review_ready = not any(not item["filled"] for item in required)
                run = store.checkpoint(run_id, status="READY_FOR_REVIEW" if review_ready else "NEEDS_INPUT", page_url=form["url"],
                    checkpoint={**run["checkpoint"], "phase": "ready_for_review", "required_fields": required})
                digest = ApplicationAssistStore.review_digest(run, run["checkpoint"].get("filled_values", {}))
                store.checkpoint(run_id, status="READY_FOR_REVIEW" if review_ready else "NEEDS_INPUT", page_url=form["url"],
                    checkpoint={**run["checkpoint"], "review_digest": digest})
            result = {"ok": True, "run_id": run_id, "stable_key": run["stable_key"], "url": form["url"],
                "document_digest": run["document_digest"], "required_fields": required,
                "responses": run["checkpoint"].get("filled_values", {}), "review_digest": digest,
                "ready_for_review": review_ready, "send_authorization_required": True}
            if capture_screenshot:
                import base64
                result["screenshot_png_base64"] = base64.b64encode(adapter.visual_capture()).decode("ascii")
            return result
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_review_failed", "message": str(exc)[:250]}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_authorize_send", description="Solicita aprovação do proprietário no painel para um envio único vinculado à vaga, currículo e respostas do digest final.")
    def application_authorize_send(run_id: str, review_digest: str) -> dict:
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run or run["status"] != "READY_FOR_REVIEW" or run["checkpoint"].get("review_digest") != review_digest:
                raise ValueError("review digest is stale or this application is not ready")
            with HumanTaskStore(path) as tasks:
                pending = next((item for item in tasks.list(include_terminal=False)
                    if item["request_type"] == "operation_approval" and
                    item["checkpoint"].get("resume_action") == "approve-application-send" and
                    item["checkpoint"].get("run_id") == run_id), None)
                task = pending or tasks.create("operation_approval",
                    message=f"Autorizar envio de candidatura: {run['stable_key']} (revise vaga, respostas e currículo).",
                    checkpoint={"resume_action": "approve-application-send", "decision_scope": "application_send",
                        "run_id": run_id, "review_digest": review_digest, "stable_key": run["stable_key"],
                        "document_digest": run["document_digest"]},
                    source="application_assist", job_id=run["stable_key"], profile_revision=run["profile_revision"])
            return {"ok": True, "run_id": run_id, "status": "WAITING_FOR_OWNER_APPROVAL",
                    "task_id": task["task_id"], "review_digest": review_digest,
                    "message": "Aprove o envio no painel EdgeBot. Essa autorização vale somente para esta vaga, documento e respostas."}
        except (KeyError, ValueError, RuntimeError) as exc:
            return {"ok": False, "error": {"code": "send_authorization_failed", "message": str(exc)[:220]}}

    @SERVER.tool(name="edgebot_application_submit", description="Usa uma autorização explícita e única para submeter a candidatura na página atual; resultado sem evidência fica desconhecido e não é repetido automaticamente.")
    def application_submit(run_id: str, submit_selector: str, port: int | None = None) -> dict:
        adapter = None
        submit_attempted = False
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run or run["status"] != "SEND_AUTHORIZED" or not run["authorization_digest"]:
                raise PermissionError("autorização de envio ausente ou já consumida")
            expected = ApplicationAssistStore.review_digest(run, run["checkpoint"].get("filled_values", {}))
            if expected != run["authorization_digest"]:
                raise PermissionError("vaga, documento ou respostas mudaram após a autorização")
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            if adapter.inspect_page().url != run["page_url"]:
                raise PermissionError("a página mudou após a revisão; reinspecione e solicite nova autorização")
            with ApplicationAssistStore(path) as store:
                store.checkpoint(run_id, status="SUBMITTING", page_url=adapter.inspect_page().url,
                    checkpoint={**run["checkpoint"], "phase": "submit_in_progress"})
            submit_attempted = True
            adapter.submit_form(submit_selector)
            import time
            time.sleep(0.5)
            confirmed = adapter.application_confirmation()
            status = "SUBMITTED" if confirmed else "OUTCOME_UNKNOWN"
            result = {"stable_key": run["stable_key"], "document_digest": run["document_digest"],
                "submitted_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
                "status": status, "evidence": "explicit_confirmation_text" if confirmed else None,
                "url": adapter.inspect_page().url}
            with ApplicationAssistStore(path) as store:
                final = store.record_result(run_id, status, result)
            with OpportunityStore(path) as opportunities:
                opportunities.set_state(run["stable_key"], "applied" if confirmed else "outcome_unknown",
                    "Confirmação explícita da página" if confirmed else "Sem evidência inequívoca; não repetir automaticamente.")
            with HumanTaskStore(path) as tasks:
                operation = next((item for item in tasks.list(include_terminal=False)
                    if item["request_type"] == "application_preparation" and item.get("execution_id") == run_id), None)
                if operation and operation["state"] == "RUNNING":
                    tasks.finish_operation(operation["task_id"], result={"run_id": run_id, "status": status,
                        "evidence": result["evidence"], "repeat_automatically": False})
            return {"ok": True, "run_id": run_id, "status": final["status"], "result": final["result"],
                    "repeat_automatically": False}
        except Exception as exc:
            if submit_attempted:
                try:
                    with ApplicationAssistStore(path) as store:
                        store.record_result(run_id, "OUTCOME_UNKNOWN", {"status": "OUTCOME_UNKNOWN",
                            "evidence": None, "error_type": type(exc).__name__, "repeat_automatically": False})
                    with OpportunityStore(path) as opportunities:
                        opportunities.set_state(run["stable_key"], "outcome_unknown", "Submissão tentada; evidência de confirmação ausente.")
                except Exception:
                    pass
            return {"ok": False, "error": {"code": "application_submit_failed", "message": str(exc)[:240], "do_not_retry_automatically": True}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_application_status", description="Consulta o checkpoint persistente de uma candidatura assistida sem repetir ações de formulário.")
    def application_status(run_id: str) -> dict:
        with ApplicationAssistStore(path) as store:
            run = store.get_run(run_id)
        return {"ok": bool(run), "application": run} if run else {"ok": False, "error": {"code": "not_found", "message": "Candidatura não encontrada."}}

    @SERVER.tool(name="edgebot_application_resume", description="Retoma uma candidatura pelo checkpoint, reinspeciona a sessão Chrome e não repete ações interrompidas com resultado ambíguo.")
    def application_resume(run_id: str, port: int | None = None) -> dict:
        adapter = None
        try:
            with ApplicationAssistStore(path) as store:
                run = store.get_run(run_id)
            if not run:
                raise KeyError("application run not found")
            if run["status"] in {"SUBMITTED", "OUTCOME_UNKNOWN", "CANCELLED"}:
                return {"ok": True, "run_id": run_id, "status": run["status"], "resumed": False,
                    "message": "Execução terminal; nenhum passo foi repetido."}
            job, _ = _find_job(path, run["stable_key"])
            adapter = _application_browser(job, port)
            form = adapter.inspect_form()
            phase = run["checkpoint"].get("phase")
            ambiguous = phase in {"field_action_in_progress", "document_attach_in_progress", "step_action_in_progress", "submit_in_progress"}
            if phase == "submit_in_progress":
                with ApplicationAssistStore(path) as store:
                    run = store.record_result(run_id, "OUTCOME_UNKNOWN", {"status": "OUTCOME_UNKNOWN",
                        "evidence": None, "reason": "interruption_during_submit", "repeat_automatically": False})
                with OpportunityStore(path) as opportunities:
                    opportunities.set_state(run["stable_key"], "outcome_unknown", "Submissão interrompida; verifique manualmente antes de qualquer nova tentativa.")
                return {"ok": True, "run_id": run_id, "status": "OUTCOME_UNKNOWN", "replay_performed": False,
                    "message": "O envio foi interrompido em estado ambíguo. Verifique a vaga manualmente."}
            with ApplicationAssistStore(path) as store:
                run = store.checkpoint(run_id, status="RECOVERY_REVIEW_REQUIRED" if ambiguous else "FORM_INSPECTED",
                    page_url=form["url"], checkpoint={**run["checkpoint"], "phase": "recovery_review_required" if ambiguous else "resumed",
                        "last_inspected_form_count": len(form["forms"]), "pending_selector": run["checkpoint"].get("pending_selector")})
            if not ambiguous:
                with HumanTaskStore(path) as tasks:
                    active = next((item for item in tasks.list(include_terminal=False)
                        if item["request_type"] == "application_preparation" and item.get("execution_id") == run_id
                        and item["state"] == "RUNNING"), None)
                    if not active:
                        tasks.start_operation("application_preparation",
                            message=f"Retomando candidatura assistida: {run['stable_key']}",
                            checkpoint={"resume_action": "assisted-application", "run_id": run_id,
                                "stable_key": run["stable_key"], "document_digest": run["document_digest"],
                                "phase": "resumed", "owner_approved": True, "allow_submission": False},
                            execution_id=run_id, source=job.source, job_id=run["stable_key"],
                            profile_revision=run["profile_revision"])
            return {"ok": True, "run_id": run_id, "status": run["status"], "url": form["url"],
                "forms": form["forms"], "replay_performed": False,
                "manual_review_required": ambiguous, "screenshot_png_base64": None}
        except Exception as exc:
            return {"ok": False, "error": {"code": "application_resume_failed", "message": str(exc)[:240]}}
        finally:
            if adapter:
                adapter.close()

    @SERVER.tool(name="edgebot_submission_status", description="Consulta resultado registrado; resultado sem confirmação permanece desconhecido e não deve ser reenviado automaticamente.")
    def submission_status(stable_key: str, run_id: str | None = None) -> dict:
        try:
            job, _ = _find_job(path, stable_key)
            if run_id:
                with ApplicationAssistStore(path) as store:
                    run = store.get_run(run_id)
                if not run or run["stable_key"] != stable_key:
                    return {"ok": False, "error": {"code": "not_found", "message": "Execução não encontrada para esta vaga."}}
                return {"ok": True, "stable_key": stable_key, "status": run["status"],
                        "result": run["result"], "repeat_automatically": False}
            with OpportunityStore(path) as opportunities:
                state = opportunities.states().get(stable_key, {"status": "new"})
            return {"ok": True, "stable_key": stable_key, "status": state["status"],
                    "submission_available": True, "evidence": None,
                    "message": f"Confira o estado da candidatura no site oficial: {job.url}"}
        except (KeyError, ValueError) as exc:
            return {"ok": False, "error": {"code": "not_found", "message": str(exc)}}

    @SERVER.tool(name="edgebot_ext_status", description="Inicia a ponte HTTP local da extensão Chrome (se necessário) e retorna o estado de conexão e clientes conectados.")
    async def ext_status(wait_seconds: float = 0.0) -> dict:
        try:
            bridge = await _ensure_extension_bridge()
            if wait_seconds > 0 and not bridge.is_connected:
                try:
                    await bridge.wait_until_connected(timeout=min(float(wait_seconds), 60.0))
                except (TimeoutError, asyncio.TimeoutError):
                    pass
            return {
                "ok": True,
                "running": True,
                "host": bridge.host,
                "port": _bridge_actual_port(bridge),
                "is_connected": bridge.is_connected,
                "connected_clients": bridge.connected_clients,
            }
        except (ExtensionBridgeError, OSError, ValueError) as exc:
            return {"ok": False, "error": {"code": "extension_bridge_error", "message": str(exc)[:240]}}

    @SERVER.tool(name="edgebot_ext_stop", description="Encerra a ponte local da extensão Chrome.")
    async def ext_stop() -> dict:
        return await _stop_extension_bridge()

    @SERVER.tool(name="edgebot_ext_list_tabs", description="Lista todas as abas abertas no navegador conectado via extensão Chrome EdgeBot.")
    async def ext_list_tabs() -> dict:
        return await _run_ext_command(lambda bridge: bridge.list_tabs())

    @SERVER.tool(name="edgebot_ext_get_active_tab", description="Retorna informações da aba ativa atual via extensão Chrome EdgeBot.")
    async def ext_get_active_tab() -> dict:
        return await _run_ext_command(lambda bridge: bridge.get_active_tab())

    @SERVER.tool(name="edgebot_ext_open_tab", description="Abre uma nova aba no navegador conectado via extensão Chrome EdgeBot.")
    async def ext_open_tab(url: str = "about:blank", active: bool = True) -> dict:
        return await _run_ext_command(lambda bridge: bridge.open_tab(url=url, active=active))

    @SERVER.tool(name="edgebot_ext_close_tab", description="Fecha a aba especificada (ou a aba ativa) via extensão Chrome EdgeBot.")
    async def ext_close_tab(tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.close_tab(tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_activate_tab", description="Ativa e foca uma aba específica pelo tab_id via extensão Chrome EdgeBot.")
    async def ext_activate_tab(tab_id: int) -> dict:
        return await _run_ext_command(lambda bridge: bridge.activate_tab(tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_navigate", description="Navega a aba especificada (ou ativa) para a URL informada via extensão Chrome EdgeBot.")
    async def ext_navigate(url: str, tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.navigate(url=url, tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_reload_tab", description="Recarrega a aba especificada (ou ativa) via extensão Chrome EdgeBot.")
    async def ext_reload_tab(tab_id: int | None = None, bypass_cache: bool = False) -> dict:
        return await _run_ext_command(lambda bridge: bridge.reload_tab(tab_id=tab_id, bypass_cache=bypass_cache))

    @SERVER.tool(name="edgebot_ext_go_back", description="Volta uma página no histórico da aba via extensão Chrome EdgeBot.")
    async def ext_go_back(tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.go_back(tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_go_forward", description="Avança uma página no histórico da aba via extensão Chrome EdgeBot.")
    async def ext_go_forward(tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.go_forward(tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_capture_screenshot", description="Captura screenshot da aba visível via extensão Chrome EdgeBot.")
    async def ext_capture_screenshot(tab_id: int | None = None, fmt: str = "png") -> dict:
        return await _run_ext_command(lambda bridge: bridge.capture_screenshot(tab_id=tab_id, fmt=fmt))

    @SERVER.tool(name="edgebot_ext_get_page_info", description="Retorna metadados da página atual (URL, título, etc.) via extensão Chrome EdgeBot.")
    async def ext_get_page_info(tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.get_page_info(tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_get_dom", description="Lê elementos, texto ou HTML do DOM a partir de um seletor CSS via extensão Chrome EdgeBot.")
    async def ext_get_dom(selector: str = "body", tab_id: int | None = None,
                          all_elements: bool = False, include_html: bool = False,
                          limit: int = 50) -> dict:
        return await _run_ext_command(
            lambda bridge: bridge.get_dom(
                selector=selector,
                tab_id=tab_id,
                all_elements=all_elements,
                include_html=include_html,
                limit=limit,
            )
        )

    @SERVER.tool(name="edgebot_ext_click", description="Clica em um elemento da página pelo seletor CSS via extensão Chrome EdgeBot.")
    async def ext_click(selector: str, tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.click(selector=selector, tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_fill", description="Preenche um campo de entrada pelo seletor CSS via extensão Chrome EdgeBot.")
    async def ext_fill(selector: str, value: str, tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.fill(selector=selector, value=value, tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_select_option", description="Seleciona uma opção em um elemento <select> pelo seletor CSS via extensão Chrome EdgeBot.")
    async def ext_select_option(selector: str, value: str, tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.select_option(selector=selector, value=value, tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_scroll", description="Rola a página ou um elemento específico via extensão Chrome EdgeBot.")
    async def ext_scroll(x: int = 0, y: int = 0, selector: str | None = None,
                         tab_id: int | None = None) -> dict:
        return await _run_ext_command(lambda bridge: bridge.scroll(x=x, y=y, selector=selector, tab_id=tab_id))

    @SERVER.tool(name="edgebot_ext_wait_for_selector", description="Aguarda um elemento aparecer no DOM pelo seletor CSS via extensão Chrome EdgeBot.")
    async def ext_wait_for_selector(selector: str, timeout_ms: int = 10000,
                                    tab_id: int | None = None) -> dict:
        return await _run_ext_command(
            lambda bridge: bridge.wait_for_selector(selector=selector, timeout_ms=timeout_ms, tab_id=tab_id)
        )

    @SERVER.tool(name="edgebot_ext_evaluate", description="Executa JavaScript no contexto da página via extensão Chrome EdgeBot.")
    async def ext_evaluate(script: str, tab_id: int | None = None, world: str = "MAIN") -> dict:
        return await _run_ext_command(lambda bridge: bridge.evaluate(script=script, tab_id=tab_id, world=world))

    _SERVER_READY = True
    return SERVER


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="EdgeBot MCP local stdio server")
    parser.add_argument("--catalog", type=Path, default=None,
                        help="absolute path to the existing edgebot-jobs.sqlite3 catalog")
    args = parser.parse_args(argv)
    create_server(args.catalog)
    SERVER.run(transport="stdio")


if __name__ == "__main__":
    main()

"""Short-lived phone interaction with one existing EdgeBot Chrome tab.

The HTTP listener binds to one explicitly selected private interface. It exposes
only a PNG of the selected tab and bounded input events; CDP stays on loopback.
"""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

from experimental.m2.f3.chrome_cdp import ChromeCdpAdapter
from experimental.mvp.human_tasks import HumanTaskStore


def _private_peer(value: str) -> bool:
    address = ipaddress.ip_address(value)
    # Tailscale IPv4 uses RFC 6598 CGNAT, neither RFC1918-private nor public.
    return address.is_private or address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")


_PAGE = """<!doctype html><meta name=viewport content='width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no'><title>EdgeBot Login Assist</title>
<style>body{font:16px system-ui;background:#101820;color:#fff;margin:0;padding:12px}header{position:sticky;top:0;background:#101820;padding:8px}img{display:block;width:100%;height:auto;touch-action:none;border:1px solid #52606d}input,button{font:inherit;padding:10px;margin:4px}label{display:inline-flex;align-items:center;gap:4px;margin:4px}#keys{display:flex;flex-wrap:wrap}#status{color:#a7dbff}</style>
<header><b>EdgeBot · acesso temporário</b><div id=status>Conectando à sessão Chrome…</div></header>
<img id=screen draggable=false><div id=keys><input id=text autocomplete=off placeholder='Texto para digitar'><label><input id=mask type=checkbox>Ocultar</label><button id=type>Digitar</button><button data-key=TAB>Tab</button><button data-key=ENTER>Enter</button><button data-key=BACKSPACE>⌫</button><button id=up>↑</button><button id=down>↓</button><button id=cancel>Encerrar acesso</button></div>
<p>Este link não pede uma segunda senha. Qualquer dispositivo que consiga alcançar este endereço durante a janela pode tentar interagir com esta aba. Use apenas na sua rede privada/Tailscale e feche ao terminar.</p>
<script>
const base=location.pathname.replace(/\\/$/,''),img=document.querySelector('#screen'),statusBox=document.querySelector('#status'),textEl=document.querySelector('#text'),maskEl=document.querySelector('#mask');let busy=false;
maskEl.onchange=()=>{textEl.type=maskEl.checked?'password':'text'};
async function refresh(){if(busy)return;try{const s=await fetch(base+'/state',{cache:'no-store'}).then(r=>r.json());if(s.closed){statusBox.textContent=s.message||'Sessão encerrada';return}img.src=base+'/screen?t='+Date.now();statusBox.textContent=s.authenticated?'Autenticação detectada; encerrando…':'Sessão Chrome EdgeBot ativa · expira '+s.remaining_seconds+'s'}catch(e){statusBox.textContent='Sessão indisponível'}}
async function act(body){if(busy)return;busy=true;try{await fetch(base+'/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});await refresh()}finally{busy=false}}
async function sendText(pressEnter=false){if(!textEl.value)return;const val=textEl.value;textEl.value='';await act({kind:'type',text:val});if(pressEnter)await act({kind:'key',keys:['ENTER']})}
img.addEventListener('pointerdown',e=>{const r=img.getBoundingClientRect();act({kind:'tap',x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height})});
document.querySelector('#type').onclick=()=>sendText(false);
textEl.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();sendText(true)}});
document.querySelectorAll('[data-key]').forEach(b=>b.onclick=()=>act({kind:'key',keys:[b.dataset.key]}));
document.querySelector('#up').onclick=()=>act({kind:'scroll',delta:-600});document.querySelector('#down').onclick=()=>act({kind:'scroll',delta:600});
document.querySelector('#cancel').onclick=()=>act({kind:'cancel'});
let sy=null;img.addEventListener('touchstart',e=>{sy=e.touches[0].clientY},{passive:true});img.addEventListener('touchend',e=>{if(sy!==null){const d=sy-e.changedTouches[0].clientY;if(Math.abs(d)>20)act({kind:'scroll',delta:Math.max(-1800,Math.min(1800,d*2))});sy=null}},{passive:true});setInterval(refresh,1200);refresh();
</script>"""


def complete_remote_login_task(
    catalog_path,
    task_id: str,
    *,
    issuer: str = "remote-web-panel",
    event_name: str = "remote_panel_login_completed",
    verifying_message: str = "Login confirmado pelo proprietário via painel remoto.",
    resuming_message: str = "Sessão autenticada; retomando a tarefa pausada.",
    workspace=None,
) -> dict:
    """Verify and complete a WAITING_FOR_HUMAN login/MFA task and resume any linked operation."""
    resume_task_id = None
    with HumanTaskStore(catalog_path) as tasks:
        task = tasks.get(task_id)
        if task is None:
            raise KeyError("human task not found")
        if task["request_type"] not in {"login", "confirmation_code", "mfa"}:
            raise ValueError("this checkpoint is not a login, confirmation_code or mfa task")
        if task["state"] == "COMPLETED":
            return task
        if task["state"] != "WAITING_FOR_HUMAN":
            raise RuntimeError("task is not awaiting remote login completion")
        resume_task_id = task["checkpoint"].get("resume_task_id")
        task = tasks.transition(
            task["task_id"],
            "VERIFYING_SESSION",
            expected_revision=task["revision"],
            message=verifying_message,
        )
        task = tasks.transition(
            task["task_id"],
            "RESUMING",
            expected_revision=task["revision"],
            message=resuming_message,
        )
        tasks.record_event(task["task_id"], event_name, {"issuer": issuer})
        completed = tasks.complete_execution(
            task["task_id"],
            expected_revision=task["revision"],
            result={
                "authorization_verified": True,
                "resumed": True,
                "completed": True,
                "issuer": issuer,
            },
        )
    if isinstance(resume_task_id, str) and len(resume_task_id) == 32:
        with HumanTaskStore(catalog_path) as tasks:
            operation = tasks.get(resume_task_id)
            if operation and operation["request_type"] == "job_discovery" and operation["state"] == "WAITING_FOR_HUMAN":
                operation = tasks.transition(
                    operation["task_id"], "RESUMING", expected_revision=operation["revision"],
                    message="Login concluído; recuperando a busca pausada.",
                )
                operation = tasks.transition(
                    operation["task_id"], "RUNNING", expected_revision=operation["revision"],
                    message="Retomando busca após autenticação assistida.",
                )
            elif operation and operation["request_type"] == "application_preparation" and operation["state"] == "WAITING_FOR_HUMAN":
                operation = tasks.transition(
                    operation["task_id"], "RESUMING", expected_revision=operation["revision"],
                    message="Login concluído; retomando o checkpoint da candidatura.",
                )
                operation = tasks.transition(
                    operation["task_id"], "RUNNING", expected_revision=operation["revision"],
                    message="Sessão autenticada; candidatura disponível para continuar.",
                )
        if operation and operation["state"] == "RUNNING":
            if operation["request_type"] == "application_preparation":
                from experimental.mvp.application_assist import ApplicationAssistStore
                run_id = operation["checkpoint"].get("run_id")
                if isinstance(run_id, str):
                    with ApplicationAssistStore(catalog_path) as applications:
                        run = applications.get_run(run_id)
                        if run:
                            applications.checkpoint(
                                run_id,
                                status="AUTHENTICATED_RESUME_REQUIRED",
                                page_url=run["page_url"],
                                checkpoint={
                                    **run["checkpoint"],
                                    "phase": "authenticated",
                                    "resumed_after_login": True,
                                },
                            )
                with HumanTaskStore(catalog_path) as resumed_tasks:
                    resumed_tasks.finish_operation(
                        resume_task_id,
                        result={
                            "resumed": True,
                            "run_id": run_id,
                            "phase": "authenticated",
                            "next_action": "continue application MCP steps",
                        },
                    )
            else:
                from edgebot_web import _recover_operation
                from experimental.mvp.profile_workspace import ProfileWorkspace
                _recover_operation(catalog_path, workspace or ProfileWorkspace(), resume_task_id)
    return completed


class RemoteAuthBridge:
    """One bounded remote controller for an already-running Chrome session."""

    def __init__(self, adapter: ChromeCdpAdapter, catalog_path, task_id: str,
                 original_url: str, bind_address: str, *, port: int = 0,
                 ttl_seconds: int = 600, clock=time.monotonic):
        if type(adapter) is not ChromeCdpAdapter:
            raise TypeError("an existing EdgeBot CDP adapter is required")
        address = ipaddress.ip_address(bind_address)
        if not _private_peer(str(address)) or address.is_unspecified or address.is_multicast:
            raise ValueError("remote auth must bind to one loopback, LAN, or Tailscale address")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 1800:
            raise ValueError("remote access TTL must be between 30 and 1800 seconds")
        state = adapter.inspect_page()
        if (urlsplit(state.url).scheme, urlsplit(state.url).netloc) != (
                urlsplit(original_url).scheme, urlsplit(original_url).netloc):
            raise ValueError("selected Chrome tab and auth URL must use the same origin")
        self.adapter, self.catalog_path, self.task_id = adapter, catalog_path, task_id
        self.original_url, self.bind_address, self.ttl_seconds = original_url, str(address), ttl_seconds
        self._auth_controls_initially_present = adapter.visual_authentication_pending()
        self.clock = clock
        self.started = clock()
        self.expires = self.started + ttl_seconds
        self.token = secrets.token_urlsafe(32)
        self._control_lock = threading.RLock()
        self._owner_ip: str | None = None
        self._closed = threading.Event()
        self._close_reason = "Acesso encerrado."
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "EdgeBotAuth/1"

            def log_message(self, *_args):
                return  # request paths and request bodies can contain sensitive data

            def _authorized(self):
                prefix = f"/{bridge.token}"
                path = self.path.split("?", 1)[0]
                if not path.startswith(prefix) or not hmac.compare_digest(path[len(prefix):len(prefix)+1], "/"):
                    return False
                try:
                    peer = ipaddress.ip_address(self.client_address[0])
                except ValueError:
                    return False
                if not _private_peer(str(peer)):
                    return False
                with bridge._control_lock:
                    if bridge._owner_ip is None:
                        bridge._owner_ip = str(peer)
                    return hmac.compare_digest(bridge._owner_ip, str(peer))

            def _reply(self, code, body, content_type="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'none'; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if not self._authorized():
                    return self._reply(404, b"{}")
                route = self.path.split("?", 1)[0][len(f"/{bridge.token}"):]
                if route == "/":
                    return self._reply(200, _PAGE.encode(), "text/html; charset=utf-8")
                if route == "/screen":
                    try:
                        return self._reply(200, bridge.adapter.visual_capture(), "image/png")
                    except Exception:
                        return self._reply(410, b"{}")
                if route == "/state":
                    remaining = max(0, int(bridge.expires - bridge.clock()))
                    authenticated = bridge._auth_complete()
                    payload = json.dumps({"closed": bridge._closed.is_set() or authenticated,
                        "authenticated": authenticated, "remaining_seconds": remaining,
                        "message": bridge._close_reason}, separators=(",", ":")).encode()
                    return self._reply(200, payload)
                return self._reply(404, b"{}")

            def do_POST(self):
                if not self._authorized():
                    return self._reply(404, b"{}")
                route = self.path.split("?", 1)[0][len(f"/{bridge.token}"):]
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= length <= 9000:
                        return self._reply(413, b"{}")
                    data = json.loads(self.rfile.read(length))
                    if type(data) is not dict:
                        return self._reply(400, b"{}")
                    if route == "/cancel":
                        bridge.cancel("Acesso encerrado pelo proprietário.")
                    elif route == "/action":
                        bridge._perform(data)
                    else:
                        return self._reply(404, b"{}")
                    return self._reply(200, b'{"ok":true}')
                except (ValueError, TypeError, KeyError):
                    return self._reply(400, b'{"ok":false}')
                except Exception:
                    return self._reply(409, b'{"ok":false}')

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server((self.bind_address, port), Handler)
        self.port = self.server.server_address[1]
        url_address = f"[{self.bind_address}]" if address.version == 6 else self.bind_address
        self.url = f"http://{url_address}:{self.port}/{self.token}/"
        self._serve_thread = threading.Thread(target=self.server.serve_forever, name="edgebot-auth-remote-http", daemon=True)
        self._watch_thread = threading.Thread(target=self._watch, name="edgebot-auth-remote-watch", daemon=True)
        self._serve_thread.start()
        self._watch_thread.start()

    @property
    def closed(self):
        return self._closed.is_set()

    def _auth_complete(self) -> bool:
        try:
            if self._auth_controls_initially_present:
                return (not self.adapter.visual_authentication_pending()
                        and not self.adapter.visual_security_challenge())
            return self.adapter.visual_authentication_complete(self.original_url)
        except Exception:
            return False

    def _perform(self, data: dict) -> None:
        if self.closed or self.clock() >= self.expires:
            self.cancel("A janela de acesso expirou.")
            raise RuntimeError("remote auth window closed")
        kind = data.get("kind")
        if kind == "tap":
            x, y = data.get("x"), data.get("y")
            if type(x) not in (int, float) or type(y) not in (int, float) or not 0 <= x <= 1 or not 0 <= y <= 1:
                raise ValueError("tap coordinates must be normalized")
            width, height = self.adapter.visual_viewport()
            self.adapter.visual_click(x * width, y * height)
        elif kind == "type":
            text = data.get("text")
            if type(text) is not str or not 1 <= len(text) <= 8000 or "\x00" in text:
                raise ValueError("text is invalid")
            self.adapter.visual_type_text(text)  # never copied to logs, task data, or audit metadata
        elif kind == "key":
            keys = data.get("keys")
            if type(keys) is not list or not 1 <= len(keys) <= 3 or any(type(key) is not str for key in keys):
                raise ValueError("key sequence is invalid")
            self.adapter.visual_press_keys(tuple(keys))
        elif kind == "scroll":
            delta = data.get("delta")
            if type(delta) not in (int, float) or not -2000 <= delta <= 2000:
                raise ValueError("scroll delta is invalid")
            width, height = self.adapter.visual_viewport()
            self.adapter.visual_scroll(width / 2, height / 2, 0, delta)
        elif kind == "cancel":
            self.cancel("Acesso encerrado pelo proprietário.")
        else:
            raise ValueError("unsupported remote action")

    def _watch(self):
        while not self._closed.wait(.5):
            with HumanTaskStore(self.catalog_path) as tasks:
                task = tasks.get(self.task_id)
                if task is None or task["state"] in {"CANCELLED", "EXPIRED", "FAILED"}:
                    self.cancel("Tarefa cancelada ou expirada.")
                    break
            if self.clock() >= self.expires:
                self._expire_task()
                self.cancel("A janela de acesso expirou.")
                break
            if self._auth_complete():
                try:
                    self._complete_task()
                    self.cancel("Autenticação concluída; tarefa retomada.")
                except Exception:
                    self.cancel("Autenticação detectada; acesso remoto encerrado para recuperação manual.")
                break

    def _complete_task(self):
        try:
            complete_remote_login_task(
                self.catalog_path,
                self.task_id,
                issuer="existing-chrome-session",
                event_name="remote_auth_verified",
                verifying_message="Autenticação detectada na sessão Chrome; encerrando acesso remoto.",
                resuming_message="Sessão autenticada; retomando a tarefa pausada.",
            )
        except (KeyError, ValueError, RuntimeError):
            return

    def _expire_task(self):
        with HumanTaskStore(self.catalog_path) as tasks:
            task = tasks.get(self.task_id)
            if task and task["state"] == "WAITING_FOR_HUMAN":
                tasks.transition(task["task_id"], "EXPIRED", expected_revision=task["revision"],
                                 message="A janela temporária de login expirou.")

    def cancel(self, reason: str = "Acesso remoto encerrado."):
        if self._closed.is_set():
            return
        self._close_reason = reason[:200]
        self._closed.set()
        self.server.shutdown()
        self.server.server_close()
        with HumanTaskStore(self.catalog_path) as tasks:
            task = tasks.get(self.task_id)
            if task and task["state"] in {"WAITING_FOR_HUMAN", "VERIFYING_SESSION"}:
                checkpoint = {**task["checkpoint"], "remote_access_address": None,
                              "remote_access_state": "closed"}
                tasks.update_auth_checkpoint(self.task_id, checkpoint=checkpoint, event="remote_auth_closed")
                task = tasks.get(self.task_id)
                if task and task["state"] == "WAITING_FOR_HUMAN" and "proprietário" in reason:
                    tasks.transition(task["task_id"], "CANCELLED", expected_revision=task["revision"], message=reason)


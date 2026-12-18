"""Small loopback-only EdgeBot catalog UI and JSON API (stdlib only)."""

from __future__ import annotations

from dataclasses import asdict
from email import policy as email_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hmac
import ipaddress
import os
import socket
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import sys
import uuid
from contextlib import closing
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

from experimental.mvp.job_discovery import DiscoveredJobStore
from experimental.mvp.auth_remote import complete_remote_login_task
from experimental.mvp.chrome_session import ChromeSessionError, ChromeSessionManager
from experimental.mvp.human_tasks import HumanTaskStore, GUI_OPERATIONS, OPERATIONS, REQUESTS
from experimental.mvp.local_auth import LocalOwnerAuth
from experimental.mvp.human_authorization import HumanAuthorizationStore
from experimental.mvp.ashby_provider import AshbyJobProvider
from experimental.mvp.intelligent_matching import evaluate_opportunity, prepare_application_draft
from experimental.mvp.opportunity_store import OpportunityStore, STATUSES
from experimental.mvp.profile_workspace import PROFILE_FIELDS, ProfileWorkspace, render_docx, render_pdf, resume_sections
from experimental.mvp.remote_browser import RemoteBrowserController, RemoteBrowserError
from experimental.mvp.remotive_provider import SearchCancelSignal


ROOT = Path(__file__).resolve().parent
DEFAULT_CATALOG = ROOT / "data" / "edgebot-jobs.sqlite3"
CONFIG_KEY = "web-ui"
DEFAULT_CONFIG = {
    "role": "", "keywords": [], "sources": ["remotive"],
    "location": "", "work_modes": ["remote", "hybrid", "onsite"], "ashby_board": "",
    "minimum_score": 0,
}
_SUPPORTED_JOB_KEY = r"(?:linkedin|gupy|remotive):\d+|ashby:[0-9a-f-]{36}"
_RUN_LOCK = threading.Lock()
_RUN_STATUS = {"state": "idle", "message": "Nenhuma busca iniciada.", "error": None,
               "source": None, "found_count": 0, "new_count": 0, "updated_at": None,
               "operation_id": None}
_CANCEL_EVENT = SearchCancelSignal()
_RUN_THREAD: threading.Thread | None = None
_GUI_SESSIONS = {}
_GUI_SESSION_LOCK = threading.RLock()


def _local_interface_addresses() -> list[tuple[str, int]]:
    """Return local interface address/prefix pairs without changing network state."""
    try:
        import psutil
        result = []
        for entries in psutil.net_if_addrs().values():
            for entry in entries:
                if entry.family not in {socket.AF_INET, socket.AF_INET6} or not entry.netmask:
                    continue
                network = ipaddress.ip_interface(f"{entry.address.split('%', 1)[0]}/{entry.netmask}")
                result.append((str(network.ip), network.network.prefixlen))
        return result
    except ImportError:
        # Windows' getaddrinfo enumerates addresses assigned to enabled adapters
        # (including Tailscale's /32), while gethostname may omit virtual adapters.
        # The Windows API path below is preferred there for complete enumeration.
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                class SOCKADDR(ctypes.Structure):
                    _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_ubyte * 14)]

                class SOCKET_ADDRESS(ctypes.Structure):
                    _fields_ = [("lpSockaddr", ctypes.POINTER(SOCKADDR)), ("iSockaddrLength", ctypes.c_int)]

                class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
                    pass

                IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
                    ("Length", wintypes.ULONG), ("Flags", wintypes.DWORD),
                    ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
                    ("Address", SOCKET_ADDRESS), ("PrefixOrigin", ctypes.c_int),
                    ("SuffixOrigin", ctypes.c_int), ("DadState", ctypes.c_int),
                    ("ValidLifetime", wintypes.ULONG), ("PreferredLifetime", wintypes.ULONG),
                    ("LeaseLifetime", wintypes.ULONG), ("OnLinkPrefixLength", ctypes.c_ubyte),
                ]

                class IP_ADAPTER_ADDRESSES(ctypes.Structure):
                    pass

                IP_ADAPTER_ADDRESSES._fields_ = [
                    ("Length", wintypes.ULONG), ("IfIndex", wintypes.DWORD),
                    ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)), ("AdapterName", ctypes.c_char_p),
                    ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
                ]

                get_adapters = ctypes.windll.iphlpapi.GetAdaptersAddresses
                get_adapters.argtypes = [wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                                         ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG)]
                get_adapters.restype = wintypes.ULONG
                size = wintypes.ULONG(15_000)
                buffer = ctypes.create_string_buffer(size.value)
                result_code = get_adapters(0, 0x10, None, buffer, ctypes.byref(size))
                if result_code == 111:
                    buffer = ctypes.create_string_buffer(size.value)
                    result_code = get_adapters(0, 0x10, None, buffer, ctypes.byref(size))
                if result_code != 0:
                    return []
                result = []
                adapter = ctypes.cast(buffer, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
                while adapter:
                    unicast = adapter.contents.FirstUnicastAddress
                    while unicast:
                        item = unicast.contents
                        sockaddr = item.Address.lpSockaddr
                        if sockaddr and sockaddr.contents.sa_family == socket.AF_INET and item.Address.iSockaddrLength >= 16:
                            raw = ctypes.string_at(ctypes.addressof(sockaddr.contents) + 4, 4)
                            result.append((socket.inet_ntoa(raw), int(item.OnLinkPrefixLength)))
                        unicast = item.Next
                    adapter = adapter.contents.Next
                return result
            except (AttributeError, OSError, TypeError, ValueError):
                return []
        return []
    except (ValueError, OSError):
        return []


_HTML = r"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>EdgeBot local</title><style>
:root{font:16px system-ui;color:#182230;background:#f3f6fa}body{margin:0}header{background:#12263a;color:white;padding:20px max(22px,calc((100% - 1200px)/2))}main{max-width:1200px;margin:22px auto;padding:0 18px}.grid{display:grid;grid-template-columns:300px 1fr;gap:18px}.panel,.job{background:white;border:1px solid #dce3eb;border-radius:12px;padding:18px}.panel h2{margin-top:0}label{display:block;font-size:13px;font-weight:650;margin:12px 0 5px}input,select,button{font:inherit}input[type=text],input[type=password],input[type=number],select{box-sizing:border-box;width:100%;padding:9px;border:1px solid #b9c6d3;border-radius:7px}fieldset{border:0;padding:0;margin:8px 0}fieldset label{font-weight:400;display:inline-flex;gap:6px;margin-right:10px}button{border:0;border-radius:7px;padding:10px 14px;background:#1464a5;color:white;cursor:pointer}button:disabled{background:#95a3b2;cursor:not-allowed}.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.toolbar input{max-width:230px}.muted{color:#607080;font-size:13px}.status{padding:10px;background:#edf3f8;border-radius:8px;margin:12px 0}.jobs{display:grid;gap:10px}.job h3{margin:2px 0}.job a{overflow-wrap:anywhere}.badge{font-size:12px;background:#e5f1fb;padding:3px 7px;border-radius:20px}.row{display:flex;justify-content:space-between;gap:12px}.error{color:#a32121}dialog{max-width:680px;border:0;border-radius:12px;box-shadow:0 8px 40px #0004}dialog::backdrop{background:#12263a88}pre{white-space:pre-wrap;overflow-wrap:anywhere}#remote_browser_dialog{max-width:980px;width:min(96vw,980px);padding:14px}.rb-bar{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:8px 0}.rb-bar select{flex:1 1 220px;min-width:160px}.rb-bar input[type=text],.rb-bar input[type=password]{flex:1 1 240px;min-width:160px;max-width:none}.rb-screen-wrap{background:#101820;border:1px solid #52606d;border-radius:8px;overflow:hidden;position:relative}#rb_screen{display:block;width:100%;height:auto;touch-action:none;cursor:pointer;user-select:none}.rb-banner{background:#e6f6ec;border:1px solid #8fd1a6;border-radius:8px;padding:10px;margin:8px 0;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}.btn-ok{background:#16794c}.btn-sec{background:#475569}@media(max-width:760px){.grid{grid-template-columns:1fr}header{padding:18px}#remote_browser_dialog{width:98vw;padding:10px}}
</style></head><body><header><div style="display:flex;justify-content:space-between;align-items:center"><h1>EdgeBot</h1><button id="logout" type="button">Sair</button></div><div>Catálogo local de vagas · APIs públicas Remotive e Ashby</div></header>
<main><div class="grid"><section class="panel"><h2>Preferências</h2><form id="config"><label for="role">Cargo desejado</label><input id="role" type="text" maxlength="120" placeholder="Ex.: Desenvolvedor Python"><label for="keywords">Palavras-chave (separadas por vírgula)</label><input id="keywords" type="text" maxlength="500" placeholder="Python, SQL, APIs"><label>Fontes</label><fieldset><label><input type="checkbox" name="source" value="linkedin">LinkedIn</label><label><input type="checkbox" name="source" value="gupy">Gupy</label></fieldset><label for="location">Localização</label><input id="location" type="text" maxlength="120" placeholder="Ex.: Remoto ou São Paulo"><label>Modalidade</label><fieldset><label><input type="checkbox" name="mode" value="remote">Remoto</label><label><input type="checkbox" name="mode" value="hybrid">Híbrido</label><label><input type="checkbox" name="mode" value="onsite">Presencial</label></fieldset><label for="minimum">Pontuação mínima</label><input id="minimum" type="number" min="0" max="100" value="0"><div class="toolbar" style="margin-top:14px"><button type="submit">Salvar preferências</button><button id="search" type="button" disabled title="Fontes externas não habilitadas">Iniciar busca</button></div></form><div id="runstatus" class="status">Carregando status…</div><div class="muted">O catálogo não contém vagas fictícias. LinkedIn e Gupy externos ainda não estão habilitados para busca nesta versão.</div><div class="panel" style="margin-top:12px"><h3>Chrome do EdgeBot</h3><div id="chrome_status" class="status">Sessão fechada.</div><div class="toolbar"><button id="chrome_open" type="button">Abrir Chrome persistente</button><button id="chrome_close" type="button" disabled>Fechar Chrome</button><button id="chrome_remote_open" type="button">Acessar navegador remotamente</button></div><p class="muted">Perfil exclusivo local, CDP em 127.0.0.1. O usuário navega e autentica diretamente no Chrome (inclusive remotamente pelo painel); o EdgeBot não lê nem exporta cookies, senhas ou códigos.</p></div>
<div class="panel" style="margin-top:14px"><h2>Perfil profissional</h2><div id="profile_status" class="status">Carregando perfil…</div><form id="profile_import"><label for="resume_pdf">Importar currículo PDF (máximo 500 KB)</label><input id="resume_pdf" type="file" accept="application/pdf,.pdf" required><button style="margin-top:8px">Importar currículo</button></form><form id="profile_edit"><div id="profile_fields"></div><button type="submit">Salvar revisão confirmada</button></form><p class="muted">Campos extraídos são sugestões até você confirmar cada um. O arquivo e os dados do perfil ficam criptografados no computador.</p><h3>Prévia do currículo</h3><div id="resume_choices"></div><div class="toolbar"><button type="button" id="preview_resume">Pré-visualizar</button><button type="button" data-export="pdf">Baixar PDF</button><button type="button" data-export="docx">Baixar DOCX</button></div><pre id="resume_preview"></pre><h3>Revisões do perfil</h3><div id="profile_history" class="muted"></div><h3>Preparações</h3><div id="preparation_history" class="muted"></div></div></section>
<section><div class="panel"><div class="toolbar"><h2 style="margin:0 auto 0 0">Vagas encontradas</h2><input id="filter" type="text" placeholder="Filtrar cargo, empresa ou local"><select id="sort"><option value="score">Maior compatibilidade</option><option value="recent">Mais recentes</option><option value="title">Cargo A–Z</option></select><button id="refresh" type="button">Atualizar</button><button id="evaluate" type="button">Avaliar com perfil validado</button></div><div id="count" class="muted" style="margin:10px 0">Lendo catálogo…</div><div id="jobs" class="jobs"></div></div><div class="panel" style="margin-top:14px"><h2>Intervenções humanas</h2><form id="human_request"><label for="human_type">Solicitação sintética</label><select id="human_type"><option value="login">Login no Chrome</option><option value="confirmation_code">Código de confirmação (não informe o código aqui)</option><option value="mfa">MFA (não informe códigos aqui)</option><option value="operation_approval">Aprovação de operação</option><option value="document_review">Revisão de documento</option><option value="unexpected_question">Pergunta inesperada</option></select><button style="margin-top:8px">Criar checkpoint</button></form><p class="muted">Fila protegida. Use OAuth ou device flow somente quando houver provedor oficial configurado; o provedor demonstrativo abaixo serve apenas para testes. Aprovação humana não autentica sessão de site. Senhas e códigos MFA não são coletados.</p><div id="human_tasks"></div></div><div class="panel" style="margin-top:14px"><h2>Tarefas de descoberta e preparação</h2><div id="operations" class="muted">Carregando…</div><p class="muted">Uma busca pública ou preparação local interrompida pode ser retomada com o mesmo checkpoint. A retomada não envia candidaturas.</p></div><div class="panel" style="margin-top:14px"><h2>Histórico</h2><div id="history" class="muted">Carregando…</div></div></section></div></main><dialog id="detail"><button id="close" style="float:right">Fechar</button><div id="detailbody"></div></dialog><dialog id="remote_browser_dialog"><div class="row" style="align-items:center"><b>Navegador remoto (Chrome do EdgeBot no servidor)</b><button id="rb_close" type="button" class="btn-sec">Fechar tela</button></div><div id="rb_status" class="muted" style="margin:6px 0">Conectando…</div><div id="rb_task_banner" class="rb-banner" style="display:none"><span>Quando concluir o login na aba abaixo, clique para retomar a tarefa no servidor.</span><button id="rb_task_complete" type="button" class="btn-ok">Login concluído — retomar tarefa</button></div><div class="rb-bar"><select id="rb_tabs" aria-label="Abas abertas"></select><button id="rb_refresh_tabs" type="button" class="btn-sec">Atualizar abas</button><button id="rb_close_tab" type="button" class="btn-sec">Fechar aba</button></div><div class="rb-bar"><button id="rb_back" type="button" class="btn-sec" title="Voltar">←</button><button id="rb_forward" type="button" class="btn-sec" title="Avançar">→</button><button id="rb_reload" type="button" class="btn-sec" title="Recarregar">↻</button><input id="rb_url" type="text" placeholder="https://..."><button id="rb_go" type="button">Ir</button><button id="rb_new_tab" type="button">Nova aba</button></div><div class="rb-screen-wrap"><img id="rb_screen" alt="Tela da aba do navegador no servidor" draggable="false"></div><div class="rb-bar"><input id="rb_text" type="text" autocomplete="off" placeholder="Digite e-mail, senha ou código na aba…"><label style="display:inline-flex;align-items:center;gap:4px;margin:0"><input id="rb_mask" type="checkbox">Ocultar</label><button id="rb_type" type="button">Digitar</button><button id="rb_type_enter" type="button">Digitar + Enter</button></div><div class="rb-bar"><button type="button" class="btn-sec" data-rb-key="ENTER">Enter</button><button type="button" class="btn-sec" data-rb-key="TAB">Tab</button><button type="button" class="btn-sec" data-rb-key="BACKSPACE">⌫</button><button type="button" class="btn-sec" data-rb-key="ESCAPE">Esc</button><button type="button" class="btn-sec" data-rb-scroll="-600">↑</button><button type="button" class="btn-sec" data-rb-scroll="600">↓</button><button type="button" class="btn-sec" data-rb-combo="CTRL,A">Ctrl+A</button><button id="rb_refresh_screen" type="button" class="btn-sec">↻ Tela</button></div><p class="muted">As interações acima são enviadas diretamente ao Chrome rodando no servidor. Ao fechar esta janela, o Chrome permanece aberto e autenticado no servidor.</p></dialog>
<script>
const $=s=>document.querySelector(s);let allJobs=[],csrfToken=null;$('#logout').onclick=async()=>{await fetch('/api/auth/logout',{method:'POST'});location.reload()};document.querySelector('header div').textContent='APIs públicas Remotive e Ashby · LinkedIn/Gupy seguem prioridades do roadmap';const sourceBox=document.querySelector('input[name=source]').parentElement.parentElement;for(const [value,label] of [['remotive','Remotive (API pública)'],['ashby','Ashby (quadro público)']]){const node=document.createElement('label');node.innerHTML=`<input type="checkbox" name="source" value="${value}">${label}`;sourceBox.append(node)}const boardLabel=document.createElement('label');boardLabel.htmlFor='ashby_board';boardLabel.textContent='Quadro público Ashby (slug da URL da empresa)';const boardInput=document.createElement('input');boardInput.id='ashby_board';boardInput.type='text';boardInput.maxLength=63;boardInput.placeholder='exemplo-inc';$('#location').before(boardLabel,boardInput);$('#search').disabled=false;$('#search').textContent='Buscar vagas';const cancelButton=document.createElement('button');cancelButton.type='button';cancelButton.textContent='Cancelar';cancelButton.disabled=true;$('#search').after(cancelButton);
async function api(path,opts={}){opts.headers={...(opts.headers||{})};if(csrfToken&&['POST','PUT','DELETE'].includes(opts.method))opts.headers['X-CSRF-Token']=csrfToken;const r=await fetch(path,opts);const d=await r.json();if(!r.ok)throw Error(d.error||r.statusText);return d}
async function refreshHumanTasks(){const data=await api('/api/human/tasks');$('#human_tasks').innerHTML=data.items.map(t=>{const flows=t.authorization_flows||[];const events=[...(t.audit||[]),...(t.authorization_audit||[])].sort((a,b)=>(a.occurred_at||0)<(b.occurred_at||0)?-1:1);return `<article class="job"><div class="row"><b>${esc(t.request_type.replaceAll('_',' '))}</b><span class="badge">${esc(t.state)}</span></div><p>${esc(t.message||'Intervenção solicitada')}</p><div class="muted">Execução ${esc((t.execution_id||'').slice(0,8))} · origem ${esc(t.source||'—')} · vaga ${esc(t.job_id||'—')} · perfil ${esc(t.profile_revision||'—')}</div><div class="muted">Criada ${esc(t.created_at)} · expira ${esc(t.expires_at)} · tarefa ${esc(t.task_id.slice(0,8))}</div>${t.checkpoint.resume_action==='approve-ats-document'?`<p>Documento ATS ${esc(t.checkpoint.document_digest)}</p><button data-ats-open="${esc(t.checkpoint.stable_key)}">Abrir vaga e revisar documento</button>`:''}${t.result?`<pre>${esc(JSON.stringify(t.result))}</pre>`:''}${flows.map(f=>`<div class="status"><b>${esc(f.flow_type.toUpperCase())} · ${esc(f.status)}</b><p>Expira ${esc(new Date(f.expires_at*1000).toLocaleString())}${f.user_code?` · código ${esc(f.user_code)}`:''}</p>${f.status==='PENDING'?`<a href="${esc(f.authorization_url||f.verification_uri)}" target="_blank" rel="noreferrer">Abrir autorização simulada</a><div class="toolbar"><button data-flow-poll="${esc(f.flow_id)}">Atualizar resultado</button><button data-flow-revoke="${esc(f.flow_id)}">Revogar</button></div>`:''}</div>`).join('')}<details><summary>Histórico sem segredos</summary><div>${events.map(e=>`<p>${esc(e.occurred_at)} · ${esc(e.event)}</p>`).join('')}</div></details><div class="toolbar">${t.state==='WAITING_FOR_HUMAN'&&['login','confirmation_code','mfa'].includes(t.request_type)?`<button data-remote-login="${esc(t.task_id)}" data-login-url="${esc(t.checkpoint.login_url||t.checkpoint.login_origin||'')}">Fazer login remotamente (abrir aba)</button><button data-auth-start="${esc(t.task_id)}" data-flow-type="oauth">Iniciar OAuth</button><button data-auth-start="${esc(t.task_id)}" data-flow-type="device">Iniciar device flow</button>`:''}${t.state==='WAITING_FOR_HUMAN'&&['operation_approval','document_review','unexpected_question'].includes(t.request_type)?`<button data-task-approve="${esc(t.task_id)}">${t.checkpoint.decision_scope==='one_gui_action'?'Autorizar esta ação':'Aprovar checkpoint'}</button>`:''}${!['COMPLETED','FAILED','CANCELLED','EXPIRED'].includes(t.state)?`<button data-task-cancel="${esc(t.task_id)}" data-revision="${t.revision}">${t.checkpoint.decision_scope==='one_gui_action'?'Negar':'Cancelar'}</button>`:''}</div></article>`}).join('')||'<p class="muted">Nenhuma intervenção pendente.</p>';document.querySelectorAll('[data-remote-login]').forEach(b=>b.onclick=()=>openRemoteBrowser({taskId:b.dataset.remoteLogin,url:b.dataset.loginUrl||''}));document.querySelectorAll('[data-ats-open]').forEach(b=>b.onclick=()=>{const job=allJobs.find(item=>item.stable_key===b.dataset.atsOpen);if(job)showDetail(job)});document.querySelectorAll('[data-task-approve]').forEach(b=>{if(b.closest('article').querySelector('[data-ats-open]')){const id=b.dataset.taskApprove,toolbar=b.closest('article').querySelector('.toolbar');b.remove();toolbar.insertAdjacentHTML('afterbegin',`<button data-ats-decision="${id}" data-decision="approve">Aprovar currículo</button><button data-ats-decision="${id}" data-decision="reject">Rejeitar</button><button data-ats-decision="${id}" data-decision="request_revision">Pedir ajustes</button>`)}});document.querySelectorAll('[data-ats-decision]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/human/tasks/${b.dataset.atsDecision}/decision`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision:b.dataset.decision})});await refreshHumanTasks()}catch(e){alert(`Revisão não concluída: ${e.message}`);b.disabled=false}});document.querySelectorAll('[data-auth-start]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/human/tasks/${b.dataset.authStart}/authorization`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({flow_type:b.dataset.flowType})});await refreshHumanTasks()}catch(e){alert(`Não foi possível iniciar autorização: ${e.message}`)}finally{b.disabled=false}});document.querySelectorAll('[data-task-approve]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/human/tasks/${b.dataset.taskApprove}/approve`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refreshHumanTasks()}catch(e){alert(`Aprovação recusada: ${e.message}`);b.disabled=false}});document.querySelectorAll('[data-task-cancel]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/human/tasks/${b.dataset.taskCancel}/cancel`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({revision:Number(b.dataset.revision)})});await refreshHumanTasks()}catch(e){alert(`Cancelamento recusado: ${e.message}`);b.disabled=false}});document.querySelectorAll('[data-flow-poll]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/auth/flows/${b.dataset.flowPoll}`);await refreshHumanTasks()}catch(e){alert(e.message)}finally{b.disabled=false}});document.querySelectorAll('[data-flow-revoke]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api(`/api/auth/flows/${b.dataset.flowRevoke}/revoke`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});await refreshHumanTasks()}catch(e){alert(`Revogação recusada: ${e.message}`);b.disabled=false}})}
$('#human_request').onsubmit=async e=>{e.preventDefault();const b=e.currentTarget.querySelector('button');b.disabled=true;try{await api('/api/human/tasks',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({request_type:$('#human_type').value})});await refreshHumanTasks()}catch(err){alert(`Não foi possível criar checkpoint: ${err.message}`)}finally{b.disabled=false}};setInterval(()=>{if(document.visibilityState==='visible')refreshHumanTasks().catch(()=>{})},5000);
function selected(name){return [...document.querySelectorAll(`input[name=${name}]:checked`)].map(x=>x.value)}
async function loadConfig(){const c=await api('/api/config');$('#role').value=c.role||'';$('#keywords').value=(c.keywords||[]).join(', ');$('#location').value=c.location||'';$('#ashby_board').value=c.ashby_board||'';$('#minimum').value=c.minimum_score||0;document.querySelectorAll('input[name=source],input[name=mode]').forEach(x=>x.checked=(c.sources||[]).includes(x.value)||(c.work_modes||[]).includes(x.value))}
async function loadChromeSession(){const s=await api('/api/chrome/session');$('#chrome_status').textContent=s.state==='running'?'Chrome EdgeBot aberto · perfil persistente · CDP loopback.':s.state==='failed'?'Sessão Chrome desconectada. Feche o Chrome EdgeBot e tente abrir novamente.':'Chrome EdgeBot fechado.';$('#chrome_status').className=s.state==='failed'?'status error':'status';$('#chrome_open').disabled=s.state==='running';$('#chrome_close').disabled=s.state!=='running'}
$('#chrome_open').onclick=async()=>{const b=$('#chrome_open');b.disabled=true;$('#chrome_status').textContent='Abrindo Chrome persistente…';try{await api('/api/chrome/session/open',{method:'POST'});await loadChromeSession()}catch(e){$('#chrome_status').textContent=`Chrome indisponível: ${e.message}`;$('#chrome_status').className='status error';b.disabled=false}};
$('#chrome_close').onclick=async()=>{const b=$('#chrome_close');b.disabled=true;$('#chrome_status').textContent='Fechando Chrome e salvando a sessão…';try{await api('/api/chrome/session/close',{method:'POST'});await loadChromeSession()}catch(e){$('#chrome_status').textContent=`Chrome ainda não confirmou o fechamento: ${e.message}`;$('#chrome_status').className='status error';b.disabled=false}};
let rbTimer=null,rbBusy=false,rbTaskId=null,rbTouchY=null;
function rbRenderTabs(data){const sel=$('#rb_tabs'),tabs=data.tabs||[],cur=data.selected_target_id||'';sel.innerHTML=tabs.map(t=>`<option value="${esc(t.target_id)}">${esc((t.title||'Sem título')+' — '+(t.url||''))}</option>`).join('')||'<option value="">Nenhuma aba</option>';if(cur)sel.value=cur;const active=tabs.find(t=>t.target_id===cur)||tabs[0];if(active&&document.activeElement!==$('#rb_url'))$('#rb_url').value=active.url&&active.url!=='about:blank'?active.url:'';$('#rb_status').textContent=tabs.length?`${tabs.length} aba(s) no servidor · ${active?.url||''}`:'Nenhuma aba aberta'}
async function rbRefreshScreen(){if(!$('#remote_browser_dialog').open||rbBusy)return;rbBusy=true;try{const sel=$('#rb_tabs').value,q=sel?`&target_id=${encodeURIComponent(sel)}`:'';$('#rb_screen').src=`/api/chrome/remote/screen?t=${Date.now()}${q}`}finally{rbBusy=false}}
async function rbRefreshTabs(){const data=await api('/api/chrome/remote/tabs');if(data.running)rbRenderTabs(data);else $('#rb_status').textContent='Chrome fechado no servidor.'}
async function rbAct(body){rbBusy=true;try{await api('/api/chrome/remote/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});await rbRefreshTabs()}catch(e){$('#rb_status').textContent=`Erro: ${e.message}`}finally{rbBusy=false;await rbRefreshScreen()}}
async function openRemoteBrowser(opts={}){const dlg=$('#remote_browser_dialog');rbTaskId=opts.taskId||null;$('#rb_task_banner').style.display=rbTaskId?'flex':'none';$('#rb_status').textContent='Conectando ao Chrome do servidor…';if(!dlg.open)dlg.showModal();try{const data=await api('/api/chrome/remote/open',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:opts.url||'',open_chrome:true})});rbRenderTabs(data);await loadChromeSession();await rbRefreshScreen();clearInterval(rbTimer);rbTimer=setInterval(()=>rbRefreshScreen().catch(()=>{}),750)}catch(e){$('#rb_status').textContent=`Falha ao conectar: ${e.message}`}}
$('#chrome_remote_open').onclick=()=>openRemoteBrowser();
$('#rb_close').onclick=()=>$('#remote_browser_dialog').close();
$('#remote_browser_dialog').addEventListener('close',()=>{clearInterval(rbTimer);rbTimer=null;rbTaskId=null});
$('#rb_refresh_tabs').onclick=()=>rbRefreshTabs().catch(e=>$('#rb_status').textContent=e.message);
$('#rb_refresh_screen').onclick=()=>rbRefreshScreen();
$('#rb_tabs').onchange=async()=>{try{const data=await api('/api/chrome/remote/tabs/select',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_id:$('#rb_tabs').value})});rbRenderTabs(data);await rbRefreshScreen()}catch(e){$('#rb_status').textContent=e.message}};
$('#rb_close_tab').onclick=async()=>{const id=$('#rb_tabs').value;if(!id)return;try{const data=await api('/api/chrome/remote/tabs/close',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_id:id})});rbRenderTabs(data);await rbRefreshScreen()}catch(e){$('#rb_status').textContent=e.message}};
$('#rb_go').onclick=async()=>{const url=$('#rb_url').value.trim();if(!url)return;try{const data=await api('/api/chrome/remote/navigate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});rbRenderTabs(data);setTimeout(()=>rbRefreshScreen().catch(()=>{}),350)}catch(e){$('#rb_status').textContent=e.message}};
$('#rb_new_tab').onclick=async()=>{const url=$('#rb_url').value.trim()||'about:blank';try{const data=await api('/api/chrome/remote/tabs/open',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});rbRenderTabs(data);setTimeout(()=>rbRefreshScreen().catch(()=>{}),350)}catch(e){$('#rb_status').textContent=e.message}};
$('#rb_url').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('#rb_go').click()}});
$('#rb_back').onclick=()=>rbAct({kind:'back'});$('#rb_forward').onclick=()=>rbAct({kind:'forward'});$('#rb_reload').onclick=()=>rbAct({kind:'reload'});
$('#rb_mask').onchange=()=>{$('#rb_text').type=$('#rb_mask').checked?'password':'text'};
async function rbSendText(pressEnter){const text=$('#rb_text').value;if(!text)return;$('#rb_text').value='';await rbAct({kind:'type',text,press_enter:pressEnter})}
$('#rb_type').onclick=()=>rbSendText(false);$('#rb_type_enter').onclick=()=>rbSendText(true);
$('#rb_text').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();rbSendText(true)}});
document.querySelectorAll('[data-rb-key]').forEach(b=>b.onclick=()=>rbAct({kind:'key',keys:[b.dataset.rbKey]}));
document.querySelectorAll('[data-rb-combo]').forEach(b=>b.onclick=()=>rbAct({kind:'key',keys:b.dataset.rbCombo.split(',')}));
document.querySelectorAll('[data-rb-scroll]').forEach(b=>b.onclick=()=>rbAct({kind:'scroll',delta_y:Number(b.dataset.rbScroll)}));
$('#rb_screen').addEventListener('pointerdown',e=>{const r=$('#rb_screen').getBoundingClientRect();if(r.width&&r.height)rbAct({kind:'tap',x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height})});
$('#rb_screen').addEventListener('dblclick',e=>{const r=$('#rb_screen').getBoundingClientRect();if(r.width&&r.height)rbAct({kind:'click',x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height,click_count:2})});
$('#rb_screen').addEventListener('wheel',e=>{e.preventDefault();const r=$('#rb_screen').getBoundingClientRect();rbAct({kind:'scroll',delta_x:Math.max(-2000,Math.min(2000,e.deltaX)),delta_y:Math.max(-2000,Math.min(2000,e.deltaY)),x:r.width?(e.clientX-r.left)/r.width:0.5,y:r.height?(e.clientY-r.top)/r.height:0.5})},{passive:false});
$('#rb_screen').addEventListener('touchstart',e=>{rbTouchY=e.touches[0].clientY},{passive:true});
$('#rb_screen').addEventListener('touchend',e=>{if(rbTouchY!==null){const d=rbTouchY-e.changedTouches[0].clientY;if(Math.abs(d)>24)rbAct({kind:'scroll',delta_y:Math.max(-1800,Math.min(1800,d*2))});rbTouchY=null}},{passive:true});
$('#rb_task_complete').onclick=async()=>{if(!rbTaskId)return;const b=$('#rb_task_complete');b.disabled=true;try{await api(`/api/human/tasks/${rbTaskId}/remote-login-complete`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});$('#remote_browser_dialog').close();await refreshHumanTasks();await refresh()}catch(e){alert(`Não foi possível confirmar: ${e.message}`)}finally{b.disabled=false}};
function render(){
 const q=$('#filter').value.toLocaleLowerCase(),sources=selected('source'),modes=selected('mode');
 const score=j=>j.assessment?.score??null;const rows=allJobs.filter(j=>[j.title,j.company,j.location,j.source,j.description].join(' ').toLocaleLowerCase().includes(q)&&(score(j)===null||score(j)>=$('#minimum').valueAsNumber)&&(!sources.length||sources.includes(j.source))&&(!modes.length||modes.includes(j.work_mode))).sort((a,b)=>$('#sort').value==='score'?(score(b)??-1)-(score(a)??-1):$('#sort').value==='title'?a.title.localeCompare(b.title):b.captured_at.localeCompare(a.captured_at));
 $('#count').textContent=`${rows.length} vaga(s) no catálogo`;
 $('#jobs').innerHTML=rows.map((j,i)=>`<article class="job"><div class="row"><span class="badge">${j.source==='remotive'?'Remotive · API pública':esc(j.source)} · ${esc(j.opportunity.status)}</span><strong>${score(j)===null?'Compatibilidade não avaliada':`${score(j)}% compatibilidade`}</strong></div><h3>${esc(j.title)}</h3><div>${esc(j.company||'Empresa não informada')} · ${esc(j.location||'Local não informado')}</div><a href="${esc(j.url)}" target="_blank" rel="noreferrer">${esc(j.url)}</a><div class="toolbar" style="margin-top:8px"><button data-detail="${i}">Ver detalhes</button><select data-state="${i}"><option value="new">Nova</option><option value="favorite">Favorita</option><option value="discarded">Descartada</option><option value="preparing">Em preparação</option><option value="applied">Candidatado</option><option value="outcome_unknown">Resultado desconhecido</option></select></div></article>`).join('')||'<div class="status">Nenhuma vaga corresponde aos filtros no catálogo.</div>';
 document.querySelectorAll('[data-detail]').forEach(b=>b.onclick=()=>showDetail(rows[+b.dataset.detail]));
 document.querySelectorAll('[data-state]').forEach(s=>{s.value=rows[+s.dataset.state].opportunity.status;s.onchange=async()=>{await api(`/api/opportunities/${encodeURIComponent(rows[+s.dataset.state].stable_key)}/state`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({status:s.value})});await refresh()}});
}
function esc(x){return String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function showDetail(j){const a=j.assessment;let prep=null;if(j.draft)try{prep=await api(`/api/opportunities/${encodeURIComponent(j.stable_key)}/preparation`)}catch{}$('#detailbody').innerHTML=`<span class="badge">${esc(j.source)} · ${esc(j.source_job_id)} · ${esc(j.opportunity.status)}</span><h2>${esc(j.title)}</h2><p><b>Empresa:</b> ${esc(j.company||'Não informada')}</p><p><b>Local:</b> ${esc(j.location||'Não informado')} · ${esc(j.work_mode||'modalidade não informada')}</p><p><b>Compatibilidade:</b> ${a?`${a.score}% · ${esc(a.summary)}`:'ainda não avaliada com o perfil validado'}</p>${a?`<h3>Critérios</h3><ul>${a.checks.map(c=>`<li><b>${esc(c.category)} · ${esc(c.requirement)}:</b> ${esc(c.state)}${c.evidence?' — '+esc(c.evidence):''}</li>`).join('')}</ul>${a.exclusions.length?'<h3>Motivos de exclusão</h3><ul>'+a.exclusions.map(x=>`<li>${esc(x)}</li>`).join('')+'</ul>':''}`:''}<p><b>Origem/data/ID:</b> ${esc(j.source)} · ${esc(j.captured_at)} · ${esc(j.source_job_id)}</p><p><a href="${esc(j.url)}" target="_blank" rel="noreferrer">Abrir anúncio original</a></p><h3>Descrição</h3><pre>${esc(j.description||'Descrição não disponível')}</pre>${prep?`<h3>Preparação concluída · revisão ${esc(prep.profile_revision||'')}</h3><pre>${esc(prep.resume_highlights)}</pre><h3>Carta · revisar antes de usar</h3><pre>${esc(prep.cover_letter)}</pre><p>Informações ainda faltantes: ${esc((prep.missing_information||[]).join(', ')||'nenhuma identificada')}</p><div class="toolbar"><button data-prep-export="resume" data-format="pdf">Currículo PDF</button><button data-prep-export="resume" data-format="docx">Currículo DOCX</button><button data-prep-export="letter" data-format="pdf">Carta PDF</button><button data-prep-export="letter" data-format="docx">Carta DOCX</button></div><p>${esc(prep.warning)}</p>`:`<button id="prepare">Preparar candidatura (rascunho)</button>`}`;const prepare=$('#prepare');if(prepare)prepare.onclick=async()=>{prepare.disabled=true;prepare.textContent='Preparando…';try{const response=await api(`/api/opportunities/${encodeURIComponent(j.stable_key)}/prepare`,{method:'POST'});await refresh();showDetail({...allJobs.find(x=>x.stable_key===j.stable_key),draft:response})}catch(e){prepare.disabled=false;prepare.textContent='Preparar candidatura (rascunho)';$('#detailbody').insertAdjacentHTML('beforeend',`<p class="error">${esc(e.message)}</p>`)}};document.querySelectorAll('[data-prep-export]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await downloadBinary(`/api/opportunities/${encodeURIComponent(j.stable_key)}/export`,{kind:b.dataset.prepExport,format:b.dataset.format})}catch(e){$('#detailbody').insertAdjacentHTML('beforeend',`<p class="error">Falha de exportação: ${esc(e.message)}</p>`)}finally{b.disabled=false}});if(!$('#detail').open)$('#detail').showModal()}
const showDetailBase=showDetail;showDetail=async function(j){await showDetailBase(j);if(j.ats_preparation){const ats=j.ats_preparation,review=j.ats_review;const block=document.createElement('section');block.className='status';block.innerHTML=`<h3>Currículo ATS para revisão</h3><p>Estado: ${esc(review?.status||'pending_review')} · versão ${esc(ats.ats_document_digest)}</p><p>Perfil ${esc(ats.profile_revision)} · vaga ${esc(j.stable_key)}</p><h4>Prévia do currículo</h4><pre>${esc((ats.resume_sections||[]).map(x=>x[1]).join('\n'))}</pre><h4>Carta de apresentação</h4><pre>${esc(ats.cover_letter||'')}</pre><p>Afirmações baseadas no perfil confirmado. A aprovação vale somente para esses arquivos, perfil e vaga; ela não autoriza envio.</p><div class="toolbar"><button data-ats-kind="resume" data-ats-export="pdf">Currículo PDF</button><button data-ats-kind="resume" data-ats-export="docx">Currículo DOCX</button><button data-ats-kind="letter" data-ats-export="pdf">Carta PDF</button><button data-ats-kind="letter" data-ats-export="docx">Carta DOCX</button></div>`;$('#detailbody').append(block);block.querySelectorAll('[data-ats-export]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await downloadBinary(`/api/opportunities/${encodeURIComponent(j.stable_key)}/export`,{kind:b.dataset.atsKind,format:b.dataset.atsExport,document_digest:ats.ats_document_digest})}catch(error){block.insertAdjacentHTML('beforeend',`<p class="error">${esc(error.message)}</p>`)}finally{b.disabled=false}});return}if(!j.draft)return;const review=j.review,action=review?.status==='approved'?'revoke':review?.status==='review_required'?'approve':'request',label=action==='request'?'Solicitar aprovação humana':action==='approve'?'Aprovar pacote para esta vaga':'Revogar aprovação';const block=document.createElement('section');block.className='status';block.innerHTML=`<b>Revisão de candidatura</b><p>${review?`Estado: ${esc(review.status)} · perfil ${esc(review.profile_revision)}`:'Ainda não solicitada.'}</p><p class="muted">A aprovação vale para esta vaga e esta revisão do perfil. O EdgeBot não envia candidaturas.</p><button id="review_action">${label}</button>`;$('#detailbody').append(block);$('#review_action').onclick=async e=>{const button=e.currentTarget;button.disabled=true;try{await api(`/api/opportunities/${encodeURIComponent(j.stable_key)}/review`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(action==='request'?{action}:{action,version:review.version})});await refresh();showDetail(allJobs.find(x=>x.stable_key===j.stable_key))}catch(error){block.insertAdjacentHTML('beforeend',`<p class="error">${esc(error.message)}</p>`);button.disabled=false}}};
async function downloadBinary(url,body){const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});if(!response.ok){const error=await response.json();throw Error(error.error||'Exportação falhou')}const blob=await response.blob(),name=response.headers.get('Content-Disposition')?.match(/filename="?([^";]+)"?/i)?.[1]||'EdgeBot-document';const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();URL.revokeObjectURL(a.href)}
async function refresh(){const [jobs,hist,status,operations]=await Promise.all([api('/api/jobs'),api('/api/history'),api('/api/status'),api('/api/operations')]);allJobs=jobs.jobs;render();$('#history').innerHTML=hist.items.map(x=>`<div>${esc(x.started_at)} · ${esc(x.provider)} · ${esc(x.state)} · ${x.found_count} vaga(s)${x.error_type?' · erro: '+esc(x.error_type):''}</div>`).join('')||'Ainda não há execuções no histórico.';$('#operations').innerHTML=operations.items.map(function(x){var title=x.request_type==='job_discovery'?'Busca de vagas':x.request_type==='gui_interaction'?'Contingência gráfica':'Preparação de currículo/carta';var fallback='';var audit='';var cancel='';if(x.request_type==='gui_interaction'){fallback='<p>Fallback gráfico · motivo '+esc(x.fallback_reason||'—')+' · etapa '+esc(x.step_state||'—')+'</p>';audit='<details><summary>Histórico gráfico</summary>'+x.audit.map(function(e){return '<p>'+esc(e.occurred_at)+' · '+esc(e.event)+'</p>'}).join('')+'</details>';if(x.active)cancel='<button data-gui-cancel="'+esc(x.task_id)+'">Cancelar fallback</button>'}var recovery=x.state==='RUNNING'&&!x.active?(x.request_type==='gui_interaction'?'<button data-gui-recover="'+esc(x.task_id)+'">Reconciliar após reinício</button>':'<button data-recover="'+esc(x.task_id)+'">Retomar</button>'):'';return '<div class="status">'+title+' · '+esc(x.active?'Em andamento':x.state)+' · '+esc(x.updated_at)+fallback+audit+cancel+recovery+'</div>'}).join('')||'Não há operações interrompidas.';document.querySelectorAll('[data-gui-cancel]').forEach(function(b){b.onclick=async function(){b.disabled=true;try{await api('/api/operations/'+b.dataset.guiCancel+'/cancel',{method:'POST'});await refresh()}catch(e){b.disabled=false;alert('Não foi possível cancelar: '+e.message)}}});document.querySelectorAll('[data-gui-recover]').forEach(function(b){b.onclick=async function(){b.disabled=true;try{await api('/api/operations/'+b.dataset.guiRecover+'/recover',{method:'POST'});await refresh()}catch(e){b.disabled=false;alert('Reconciliação não concluída: '+e.message)}}});document.querySelectorAll('[data-recover]').forEach(function(b){b.onclick=async function(){b.disabled=true;try{await api('/api/operations/'+b.dataset.recover+'/recover',{method:'POST'});await refresh()}catch(e){b.disabled=false;b.textContent='Retomar';$('#operations').insertAdjacentHTML('beforeend','<p class="error">'+esc(e.message)+'</p>')}}});;$('#runstatus').textContent=status.message}
let profileData=null;async function loadProfile(){profileData=await api('/api/profile');const specs=profileData.field_specs||[],unknown=specs.filter(s=>profileData.field_states[s.key]!=='confirmed').length;$('#profile_status').textContent=profileData.state==='empty'?'Perfil incompleto: importe um PDF textual para começar.':`${profileData.state==='ready'?'Perfil utilizável':'Perfil incompleto'} · revisão ${profileData.revision_number||0} · informações desconhecidas/não confirmadas: ${unknown} · faltam confirmar ${profileData.missing_fields.length} campos`;$('#profile_status').className='status';$('#profile_fields').innerHTML=specs.map(s=>{const v=profileData.fields[s.key],value=s.kind==='skills'&&v?Object.entries(v).map(([k,n])=>`${k}: ${n}`).join('\n'):String(v??''),input=s.kind==='long'||s.kind==='skills'?`<textarea data-profile="${s.key}" rows="${s.kind==='skills'?3:4}">${esc(value)}</textarea>`:`<input type="text" data-profile="${s.key}" value="${esc(value)}">`,state=profileData.field_states[s.key]||'unknown';return `<label>${esc(s.label)} <span class="muted">(${esc(state)})</span></label><div class="toolbar">${input}<label style="display:flex;align-items:center;gap:5px"><input type="checkbox" data-confirm="${s.key}" ${state==='confirmed'?'checked':''}>Confirmo</label></div>`}).join('');const exportable=specs.filter(s=>s.exportable);$('#resume_choices').innerHTML=exportable.map(s=>`<label style="display:inline-flex;gap:5px;margin-right:10px"><input type="checkbox" name="resume_field" value="${s.key}" ${(profileData.field_states[s.key]==='confirmed'?'checked':'')}>${esc(s.label)}</label>`).join('');$('#profile_history').innerHTML=(profileData.history||[]).map(x=>`<div>r${x.revision_number} · ${esc(x.created_at)} · ${esc(x.revision_id)}</div>`).join('')||'Sem revisões.';$('#preparation_history').innerHTML=(profileData.preparations||[]).map(x=>`<div>${esc(x.created_at)} · ${esc(x.source)} · ${esc(x.source_job_id)} · perfil ${esc(x.profile_revision)}</div>`).join('')||'Sem candidaturas preparadas.'}
$('#profile_import').onsubmit=async e=>{e.preventDefault();const file=$('#resume_pdf').files[0],button=e.currentTarget.querySelector('button');if(!file)return;if(file.size>512000){$('#profile_status').textContent='PDF excede o limite de 500 KB.';$('#profile_status').className='status error';return}button.disabled=true;button.textContent='Importando…';try{const form=new FormData();form.append('resume',file);await fetch('/api/profile/import',{method:'POST',body:form}).then(async r=>{const d=await r.json();if(!r.ok)throw Error(d.error);return d});await loadProfile()}catch(err){$('#profile_status').textContent=err.message;$('#profile_status').className='status error'}finally{button.disabled=false;button.textContent='Importar currículo'}};
$('#profile_edit').onsubmit=async e=>{e.preventDefault();const button=e.currentTarget.querySelector('button');button.disabled=true;button.textContent='Salvando…';try{const values={},confirmed_fields=[];document.querySelectorAll('[data-profile]').forEach(input=>{let value=input.value;if(input.dataset.profile==='skill_ratings'){value={};for(const line of input.value.split('\n')){const m=line.match(/^\s*(.+?)\s*[:=]\s*(\d+)\s*$/);if(m)value[m[1]]=Number(m[2])}}values[input.dataset.profile]=value});document.querySelectorAll('[data-confirm]:checked').forEach(x=>confirmed_fields.push(x.dataset.confirm));await api('/api/profile/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({values,confirmed_fields})});await loadProfile()}catch(err){$('#profile_status').textContent=`Perfil incompleto ou inválido: ${err.message}`;$('#profile_status').className='status error'}finally{button.disabled=false;button.textContent='Salvar revisão confirmada'}};
async function previewResume(){const selected_fields=[...document.querySelectorAll('input[name=resume_field]:checked')].map(x=>x.value),result=await api('/api/profile/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({selected_fields,revision_id:profileData.revision_id})});$('#resume_preview').textContent=result.lines.map(x=>x.text).join('\n');$('#profile_status').textContent=`Prévia da revisão ${result.revision_id}; campos desconhecidos: ${result.missing_fields.join(', ')||'nenhum'}`}
$('#preview_resume').onclick=()=>previewResume().catch(e=>{$('#profile_status').textContent=`Prévia indisponível: ${e.message}`;$('#profile_status').className='status error'});document.querySelectorAll('[data-export]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await downloadBinary('/api/profile/export',{kind:'resume',format:b.dataset.export,selected_fields:[...document.querySelectorAll('input[name=resume_field]:checked')].map(x=>x.value),revision_id:profileData.revision_id})}catch(e){$('#profile_status').textContent=`Falha de exportação: ${e.message}`;$('#profile_status').className='status error'}finally{b.disabled=false}});
$('#evaluate').onclick=async()=>{try{await api('/api/matching/recalculate',{method:'POST'});await refresh();$('#runstatus').textContent='Compatibilidade atualizada com o perfil validado.'}catch(e){$('#runstatus').textContent=e.message;$('#runstatus').className='status error'}};
$('#config').onsubmit=async e=>{e.preventDefault();try{await api('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({role:$('#role').value,keywords:$('#keywords').value.split(',').map(x=>x.trim()).filter(Boolean),sources:selected('source'),location:$('#location').value,work_modes:selected('mode'),minimum_score:$('#minimum').valueAsNumber,ashby_board:$('#ashby_board').value.trim()})});$('#runstatus').textContent='Preferências salvas no catálogo SQLite.'}catch(e){$('#runstatus').textContent=e.message;$('#runstatus').className='status error'}};
 $('#search').onclick=async()=>{const button=$('#search');button.disabled=true;$('#runstatus').textContent='Iniciando busca…';try{await api('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({role:$('#role').value,keywords:$('#keywords').value.split(',').map(x=>x.trim()).filter(Boolean),sources:selected('source'),location:$('#location').value,work_modes:selected('mode'),minimum_score:$('#minimum').valueAsNumber,ashby_board:$('#ashby_board').value.trim()})});await api('/api/search',{method:'POST'});cancelButton.disabled=false;pollStatus()}catch(e){$('#runstatus').textContent=`Busca indisponível: ${e.message}`;$('#runstatus').className='status error';button.disabled=false}};
cancelButton.onclick=async()=>{try{await api('/api/search/cancel',{method:'POST'});$('#runstatus').textContent='Cancelamento solicitado.'}catch(e){$('#runstatus').textContent=e.message}};
async function pollStatus(){try{const s=await api('/api/status'),stamp=s.updated_at?' · Atualizada em '+new Date(s.updated_at).toLocaleString():'';$('#runstatus').textContent=(s.message||s.state)+stamp;$('#runstatus').className=s.state==='failed'?'status error':'status';cancelButton.disabled=s.state!=='running'||s.source==='recovery';$('#search').disabled=s.state==='running';if(s.state!=='running'){await refresh();$('#runstatus').textContent=(s.message||s.state)+stamp}if(s.state==='running')setTimeout(pollStatus,800)}catch(e){$('#runstatus').textContent=e.message;$('#runstatus').className='status error'}}
$('#refresh').onclick=()=>refresh().then(refreshHumanTasks).catch(e=>{$('#runstatus').textContent=e.message;$('#runstatus').className='status error'});$('#filter').oninput=render;$('#sort').onchange=render;$('#minimum').oninput=render;document.querySelectorAll('#role,#keywords,#location,input[name=source],input[name=mode]').forEach(x=>x.addEventListener('input',render));document.querySelectorAll('input[name=source],input[name=mode]').forEach(x=>x.addEventListener('change',render));$('#close').onclick=()=>$('#detail').close();api('/api/auth/status').then(a=>{csrfToken=a.csrf;return loadConfig()}).then(refresh).then(refreshHumanTasks).then(loadProfile).then(loadChromeSession).catch(e=>{$('#runstatus').textContent=e.message;$('#runstatus').className='status error';if($('#profile_status').textContent.includes('Carregando')){$('#profile_status').textContent='Perfil indisponível: verifique a proteção e o acesso ao workspace local.';$('#profile_status').className='status error'}});
</script></body></html>"""


def _clean_config(value: object) -> dict:
    if type(value) is not dict:
        raise ValueError("config must be a JSON object")
    role, location = value.get("role", ""), value.get("location", "")
    keywords, sources, modes = value.get("keywords", []), value.get("sources", []), value.get("work_modes", [])
    score = value.get("minimum_score", 0)
    if type(role) is not str or len(role) > 120 or type(location) is not str or len(location) > 120:
        raise ValueError("role/location must be text up to 120 characters")
    if type(keywords) is not list or len(keywords) > 30 or any(type(item) is not str or not item.strip() or len(item) > 80 for item in keywords):
        raise ValueError("keywords must be a bounded list of text")
    board = value.get("ashby_board", "")
    if type(board) is not str or (board and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", board)):
        raise ValueError("ashby_board must be a public board name from the Ashby URL")
    if type(sources) is not list or any(type(item) is not str for item in sources) or not set(sources) <= {"linkedin", "gupy", "remotive", "ashby"}:
        raise ValueError("sources must contain LinkedIn, Gupy, Remotive and/or Ashby")
    if "ashby" in sources and not board:
        raise ValueError("configure the public Ashby board slug before selecting Ashby")
    if type(modes) is not list or any(type(item) is not str for item in modes) or not set(modes) <= {"remote", "hybrid", "onsite"}:
        raise ValueError("work_modes are invalid")
    if type(score) is not int or not 0 <= score <= 100:
        raise ValueError("minimum_score must be from 0 to 100")
    return {"role": role.strip(), "keywords": list(dict.fromkeys(item.strip() for item in keywords)),
            "sources": list(dict.fromkeys(sources)), "location": location.strip(),
            "work_modes": list(dict.fromkeys(modes)), "minimum_score": score, "ashby_board": board}


def _jobs_payload(store: DiscoveredJobStore, catalog_path: Path, workspace: ProfileWorkspace) -> list[dict]:
    rows = []
    with OpportunityStore(catalog_path) as opportunities:
        states, assessments, drafts, reviews = (opportunities.states(), opportunities.assessments(),
                                                opportunities.drafts(), opportunities.reviews())
        ats_reviews = opportunities.ats_reviews()
    preparations = workspace.preparations()
    ats_preparations = {}
    for item in preparations:
        drafts[item["stable_key"]] = item
        if item.get("ats_document_digest"):
            ats_preparations[item["stable_key"]] = item
    for job, match in store.list_jobs():
        rows.append({**asdict(job), "score": match.score, "eligible": match.eligible,
                     "match_reason": match.reason, "captured_at": job.evidence.captured_at,
                     "opportunity": states.get(job.stable_key, {"status": "new", "note": ""}),
                     "assessment": assessments.get(job.stable_key), "draft": drafts.get(job.stable_key),
                     "review": reviews.get(job.stable_key),
                     "ats_preparation": ats_preparations.get(job.stable_key),
                     "ats_review": ats_reviews.get(job.stable_key)})
    return rows


def _load_validated_profile(workspace: ProfileWorkspace):
    """Read owner-confirmed facts from the encrypted complementary workspace."""
    return workspace.profile_for_matching()


def _document_payload(workspace: ProfileWorkspace, body: dict, store: DiscoveredJobStore,
                      *, kind: str):
    revision_id = body.get("revision_id")
    profile = workspace.profile_for_matching(revision_id)
    selected = body.get("selected_fields")
    if selected is not None and (type(selected) is not list or any(type(x) is not str for x in selected)):
        raise ValueError("selected_fields must be a list of field names")
    job = None
    key = body.get("stable_key")
    if key is not None:
        if type(key) is not str:
            raise ValueError("invalid opportunity key")
        pair = store.get(key)
        if pair is None:
            raise ValueError("opportunity not found")
        job = pair[0]
    if kind == "resume":
        lines = resume_sections(profile, selected_fields=selected, job=job)
        text = "\n\n".join(value for _section, value in lines)
        missing = workspace.public_profile().get("missing_fields", [])
        return profile, lines, text, missing, key, job
    if kind == "letter" and job is not None:
        draft = prepare_application_draft(job, profile, profile_revision=profile.revision_id)
        lines = [("title", f"Carta para {job.title}"), ("body", draft["cover_letter"])]
        return profile, lines, draft["cover_letter"], draft["missing_information"], key, job
    raise ValueError("document kind must be resume or letter; letter requires a selected vacancy")


def _field_specs() -> list[dict]:
    professional = {"bio_summary_pt", "bio_summary_en", "skill_ratings", "experience_company", "experience_role",
                    "experience_period", "experience_description", "education_degree", "education_institution",
                    "education_status", "education_start_date", "education_end_date"}
    return [{"key": key, "label": label, "kind": kind, "exportable": key in professional}
            for key, label, kind in PROFILE_FIELDS]


def _confirmed_candidate_skills(workspace: ProfileWorkspace | None) -> frozenset[str]:
    if workspace is None:
        return frozenset()
    try:
        profile = workspace.profile_for_matching()
        ratings = getattr(profile, "skill_ratings", {})
        return frozenset(ratings) if type(ratings) is dict else frozenset()
    except (OSError, ValueError):
        return frozenset()


def _run_remotive_search(catalog_path: Path, config: dict, cancel_event: threading.Event,
                         workspace: ProfileWorkspace | None = None) -> dict:
    from experimental.mvp.application_flow import MatchPolicy
    from experimental.mvp.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline
    from experimental.mvp.remotive_provider import RemotiveJobProvider

    if not config["location"]:
        raise ValueError("Configure a localização para filtrar o matching.")
    if "remote" not in config["work_modes"]:
        raise ValueError("Remotive oferece vagas remotas; marque a modalidade Remoto.")
    if not config["role"] and not config["keywords"]:
        raise ValueError("Informe o cargo ou ao menos uma palavra-chave.")
    with DiscoveredJobStore(catalog_path) as store:
        now = datetime.now(timezone.utc)
        for row in store.list_runs(500):
            if row[0] == "remotive":
                elapsed = now - datetime.fromisoformat(row[1])
                if elapsed < timedelta(hours=6):
                    remain = 6 - elapsed.total_seconds() / 3600
                    raise RuntimeError(f"A API recomenda no máximo 4 consultas/dia; próxima busca em {remain:.1f} h.")
                break
        provider = RemotiveJobProvider(role=config["role"], keywords=tuple(config["keywords"]),
                                       cancel_event=cancel_event, timeout_seconds=15, limit=100)
        terms = tuple(term.casefold() for term in (config["role"], *config["keywords"]) if term)
        location_key = config["location"].strip().casefold()
        policy = MatchPolicy(frozenset(terms), config["minimum_score"], frozenset({location_key}),
                             frozenset({"remote"}))
        global_aliases = ("worldwide", "anywhere", "global", "everywhere", "anywhere in the world",
                          "worldwide remote", "remote worldwide")
        locations = {alias: location_key for alias in global_aliases}
        # Search terms describe the vacancy query, not the candidate. Only owner-confirmed
        # resume skills may contribute to a stored discovery match score.
        candidate_skills = _confirmed_candidate_skills(workspace)
        result = JobDiscoveryPipeline(provider, store).run(None, candidate_skills, policy,
                                                            location_refs=locations)
        if not candidate_skills:
            store.mark_unassessed()
        return {"source": "remotive", "found_count": len(result.discovered),
                "new_count": result.inserted, "updated_at": datetime.now(timezone.utc).isoformat()}


def _run_ashby_search(catalog_path: Path, config: dict, cancel_event: threading.Event,
                      workspace: ProfileWorkspace | None = None) -> dict:
    from experimental.mvp.application_flow import MatchPolicy
    from experimental.mvp.job_discovery import DiscoveredJobStore, JobDiscoveryPipeline

    if not config["location"]:
        raise ValueError("Configure a localização para filtrar o matching.")
    if not config["work_modes"]:
        raise ValueError("Selecione ao menos uma modalidade de trabalho.")
    if not config["role"] and not config["keywords"]:
        raise ValueError("Informe o cargo ou ao menos uma palavra-chave.")
    provider = AshbyJobProvider(config["ashby_board"], timeout_seconds=15, cancel_event=cancel_event)
    terms = tuple(term.casefold() for term in (config["role"], *config["keywords"]) if term)
    location_key = config["location"].strip().casefold()
    policy = MatchPolicy(frozenset(terms), config["minimum_score"], frozenset({location_key}),
                         frozenset(config["work_modes"]))
    with DiscoveredJobStore(catalog_path) as store:
        candidate_skills = _confirmed_candidate_skills(workspace)
        result = JobDiscoveryPipeline(provider, store).run(None, candidate_skills, policy,
                                                           location_refs={location_key: location_key})
        if not candidate_skills:
            store.mark_unassessed()
    return {"source": "ashby", "found_count": len(result.discovered),
            "new_count": result.inserted, "updated_at": datetime.now(timezone.utc).isoformat()}


def _run_configured_search(catalog_path: Path, config: dict, cancel_event: threading.Event,
                           workspace: ProfileWorkspace | None = None) -> dict:
    selected_sources = set(config["sources"]) & {"remotive", "ashby"}
    if len(selected_sources) != 1:
        raise ValueError("Selecione uma fonte disponível por busca: Remotive ou Ashby.")
    source = next(iter(selected_sources))
    return (_run_remotive_search if source == "remotive" else _run_ashby_search)(
        catalog_path, config, cancel_event, workspace)


def _owner_login_html(*, setup: bool = False) -> str:
    title = "Bem-vindo ao EdgeBot" if setup else "Entrar no EdgeBot"
    description = "Vamos proteger seu painel. Você só precisa fazer isso uma vez." if setup else "Acesse seu painel com sua senha."
    endpoint = "/api/auth/setup" if setup else "/api/auth/login"
    extra = ('<label for="pairing">Código de segurança</label><input id="pairing" name="pairing" '
             'autocomplete="off" autocapitalize="none" spellcheck="false" required>'
             '<p class="hint">Digite o código mostrado na janela do EdgeBot no computador. Ele vale por 15 minutos.</p>') if setup else ""
    password_label = "Crie sua senha" if setup else "Sua senha"
    password_type = "new-password" if setup else "current-password"
    password_extra = ('<label for="confirm">Confirme sua senha</label><div class="password"><input id="confirm" name="confirm" '
                      'type="password" autocomplete="new-password" required><button class="toggle" type="button" '
                      'aria-label="Mostrar confirmação da senha" aria-pressed="false" data-target="confirm">Mostrar</button></div>') if setup else ""
    password_hint = '<p class="hint">Use pelo menos 12 caracteres. Nos próximos acessos, você precisará apenas desta senha.</p>' if setup else ""
    recovery_note = ('<p class="recovery">Esqueceu a senha? A recuperação precisa ser iniciada no computador. Consulte '
                    '<code>--reset-owner-password</code> ao lado do EdgeBot.</p>') if setup else ""
    submit = "Criar senha e entrar" if setup else "Entrar"
    minlength = ' minlength="12" maxlength="256"' if setup else ' maxlength="256"'
    setup_note = 'if(!document.querySelector("#pairing").value.trim()){showError("Digite o código de segurança mostrado no computador.");return;}if(password!==document.querySelector("#confirm").value){showError("As senhas não coincidem. Confira os dois campos.");return;}if(password.length<12){showError("Sua senha precisa ter pelo menos 12 caracteres.");return;}' if setup else 'if(!password){showError("Digite sua senha para continuar.");return;}'
    payload_extra = ',pairing_code:document.querySelector("#pairing").value' if setup else ""
    return f'''<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
:root{{color-scheme:light;font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#172536;background:#f1f5f9}}*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:20px}}main{{width:min(100%,440px);padding:clamp(22px,6vw,34px);background:#fff;border:1px solid #d9e2ec;border-radius:18px;box-shadow:0 16px 48px #19304a12}}h1{{font-size:clamp(1.6rem,6vw,2rem);line-height:1.2;margin:0 0 10px}}.intro,.hint,.recovery{{color:#526477}}.intro{{margin:0 0 24px}}form{{display:grid;gap:8px}}label{{font-weight:650;margin-top:6px}}input{{width:100%;min-height:48px;padding:11px 12px;border:1px solid #9aabba;border-radius:9px;font:inherit;color:inherit}}input:focus-visible,button:focus-visible{{outline:3px solid #65a9e8;outline-offset:2px}}.hint{{font-size:.9rem;margin:0 0 8px}}.password{{display:flex;gap:8px}}.password input{{flex:1;min-width:0}}button{{font:inherit;cursor:pointer;border:0;border-radius:9px;min-height:48px}}.toggle{{padding:0 12px;background:#e8eef5;color:#20364b}}.submit{{margin-top:10px;padding:12px 16px;background:#145f9b;color:#fff;font-weight:700}}.submit:disabled{{opacity:.65;cursor:wait}}.error{{min-height:1.5em;color:#a32323;margin:14px 0 0}}.recovery{{font-size:.86rem;margin:18px 0 0}}code{{font-size:.92em;overflow-wrap:anywhere}}@media(prefers-reduced-motion:no-preference){{button{{transition:background-color .15s,opacity .15s}}.submit:hover{{background:#104d7e}}}}@media(max-width:360px){{body{{padding:12px}}main{{padding:20px}}.toggle{{padding:0 9px}}}}</style></head><body><main aria-labelledby="title"><h1 id="title">{title}</h1><p class="intro">{description}</p><form id="login" novalidate>{extra}<label for="password">{password_label}</label><div class="password"><input id="password" name="password" type="password" autocomplete="{password_type}"{minlength} required><button class="toggle" type="button" aria-label="Mostrar senha" aria-pressed="false" data-target="password">Mostrar</button></div>{password_hint}{password_extra}{recovery_note}<button class="submit" id="submit" type="submit">{submit}</button></form><p id="error" class="error" role="alert" aria-live="assertive"></p>{('<p class="recovery">Esqueceu a senha? A recuperação precisa ser iniciada no computador. Consulte <code>--reset-owner-password</code>.</p>' if not setup else '')}</main><script>
const form=document.querySelector('#login'),errorBox=document.querySelector('#error'),submitButton=document.querySelector('#submit');function showError(message){{errorBox.textContent=message}}document.querySelectorAll('.toggle').forEach(button=>button.addEventListener('click',()=>{{const input=document.getElementById(button.dataset.target),show=input.type==='password';input.type=show?'text':'password';button.textContent=show?'Ocultar':'Mostrar';button.setAttribute('aria-pressed',String(show));button.setAttribute('aria-label',(show?'Ocultar ':'Mostrar ')+(button.dataset.target==='confirm'?'confirmação da senha':'senha'))}}));form.addEventListener('submit',async event=>{{event.preventDefault();showError('');const password=document.querySelector('#password').value;{setup_note}submitButton.disabled=true;submitButton.textContent='Aguarde…';try{{const body={{password{payload_extra}}};const response=await fetch('{endpoint}',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(body)}});const data=await response.json();if(!response.ok){{const message=(data.error||'').toLowerCase();if(message.includes('pareamento')||message.includes('pairing'))showError('O código não é válido ou expirou. Confira o código no computador e tente novamente.');else if(message.includes('12 e 256'))showError('Sua senha precisa ter entre 12 e 256 caracteres.');else if(message.includes('configurado'))showError('A configuração já foi concluída. Atualize a página e entre com sua senha.');else showError('Não foi possível entrar. Confira os dados e tente novamente.');return}}location.reload()}}catch(_error){{showError('Não foi possível conectar ao EdgeBot. Verifique a conexão e tente novamente.')}}finally{{submitButton.disabled=false;submitButton.textContent='{submit}'}}}});</script></body></html>'''


def _resume_authorized_task(catalog_path: Path, flow: dict) -> dict:
    """Resume exactly once only from a persisted, verified provider result."""
    if flow.get("status") != "AUTHORIZED" or not flow.get("issuer") or not flow.get("subject"):
        raise PermissionError("authorization result is not verified")
    with HumanTaskStore(catalog_path) as tasks:
        task = tasks.get(flow["task_id"])
        if task is None:
            raise KeyError("human task not found")
        if task["state"] == "COMPLETED":
            return task
        if task["state"] == "RESUMING" and task["checkpoint"].get("resume_action") == "verified-provider-flow":
            resumed = task
        elif task["state"] == "RESUMING":
            return task
        elif task["request_type"] not in {"login", "confirmation_code", "mfa"}:
            raise PermissionError("this checkpoint does not permit provider authorization")
        elif task["state"] == "VERIFYING_SESSION":
            resumed = tasks.transition(task["task_id"], "RESUMING", expected_revision=task["revision"],
                                       message="Provedor simulador confirmou a autorização; retomando a tarefa.")
        else:
            raise RuntimeError("task is not awaiting verified authorization")
        tasks.record_event(task["task_id"], "authorization_verified", {"issuer": flow["issuer"],
                                                                         "flow_type": flow["flow_type"]})
        return tasks.complete_execution(task["task_id"], expected_revision=resumed["revision"],
            result={"flow_ref": flow["flow_id"], "flow_type": flow["flow_type"],
                    "issuer": flow["issuer"], "subject": flow["subject"],
                    "authorization_verified": True, "resumed": True, "completed": True})


def _resume_approved_task(catalog_path: Path, task_id: str,
                          workspace: ProfileWorkspace | None = None,
                          ats_decision: str | None = None) -> dict:
    workspace = workspace or ProfileWorkspace()
    with HumanTaskStore(catalog_path) as tasks:
        task = tasks.get(task_id)
        if task is None:
            raise KeyError("human task not found")
        if task["state"] == "COMPLETED":
            return task
        ats_review_task = task["checkpoint"].get("resume_action") == "approve-ats-document"
        if ats_review_task:
            ats_decision = ats_decision or task["checkpoint"].get("decision", "approve")
            if ats_decision not in {"approve", "reject", "request_revision"}:
                raise ValueError("unsupported ATS review decision")
            if task["checkpoint"].get("decision") != ats_decision:
                checkpoint = {**task["checkpoint"], "decision": ats_decision}
                task = tasks.update_review_checkpoint(task_id, checkpoint=checkpoint,
                                                       event="ats_decision_selected")
            checkpoint = task["checkpoint"]
            key = checkpoint.get("stable_key")
            digest = checkpoint.get("document_digest")
            expected_version = checkpoint.get("expected_version")
            if task["request_type"] != "document_review" or not key or not digest or type(expected_version) is not int:
                raise PermissionError("ATS review checkpoint is invalid")
            if task["state"] == "WAITING_FOR_HUMAN":
                task = tasks.transition(task_id, "RESUMING", expected_revision=task["revision"],
                    message="Proprietário confirmou a revisão do currículo ATS; verificando a versão.")
            elif task["state"] != "RESUMING":
                raise RuntimeError("ATS review is no longer awaiting owner approval")
    if ats_review_task:
        # The browser route has already enforced owner session and CSRF. Verify that the
        # checkpoint still names the exact live profile, listing and encrypted document.
        try:
            with DiscoveredJobStore(catalog_path) as jobs:
                pair = jobs.get(key)
            profile = workspace.profile_for_matching()
            prepared = next((item for item in reversed(workspace.preparations(key))
                             if item.get("ats_document_digest") == digest), None)
            if (pair is None or profile.revision_id != task["profile_revision"] or prepared is None
                    or pair[0].evidence.content_sha256 != prepared.get("job_digest")):
                raise ValueError("Perfil, vaga ou documento mudou; gere uma nova versão para revisão.")
            with OpportunityStore(catalog_path) as opportunities:
                current = opportunities.ats_review(key)
                if not current or current["document_digest"] != digest:
                    raise ValueError("ATS review no longer matches the requested document")
                target_status = {"approve": "approved", "reject": "rejected",
                                 "request_revision": "revision_requested"}[ats_decision]
                if current["status"] == "pending_review":
                    opportunities.decide_ats_review(key, document_digest=digest,
                        action=ats_decision, expected_version=expected_version)
                elif current["status"] != target_status:
                    raise RuntimeError("ATS document review is no longer pending")
        except (KeyError, ValueError, RuntimeError):
            with HumanTaskStore(catalog_path) as tasks:
                current_task = tasks.get(task_id)
                if current_task and current_task["state"] == "RESUMING":
                    tasks.transition(task_id, "FAILED", expected_revision=current_task["revision"],
                                     message="Revisão vencida; regenere o documento para continuar.")
            raise
        with HumanTaskStore(catalog_path) as tasks:
            task = tasks.get(task_id)
            if task["state"] == "COMPLETED":
                return task
            tasks.record_event(task_id, "ats_document_approved", {"document_digest": digest})
            return tasks.complete_execution(task_id, expected_revision=task["revision"],
                result={"approved": ats_decision == "approve", "decision": ats_decision,
                        "approver": "owner-session", "document_digest": digest,
                        "profile_revision": profile.revision_id, "job_digest": pair[0].evidence.content_sha256})
    with HumanTaskStore(catalog_path) as tasks:
        task = tasks.get(task_id)
        if task["state"] in {"WAITING_FOR_HUMAN", "RESUMING"} and task["checkpoint"].get("resume_action") == "approve-application-send":
            checkpoint = task["checkpoint"]
            if task["state"] == "WAITING_FOR_HUMAN":
                task = tasks.transition(task_id, "RESUMING", expected_revision=task["revision"],
                    message="Proprietário autorizou o envio desta candidatura; conferindo o digest final.")
            from experimental.mvp.application_assist import ApplicationAssistStore
            with ApplicationAssistStore(catalog_path) as applications:
                authorized = applications.authorize(checkpoint.get("run_id", ""), checkpoint.get("review_digest", ""))
            tasks.record_event(task_id, "application_send_authorized", {
                "stable_key": checkpoint.get("stable_key"), "document_digest": checkpoint.get("document_digest")})
            return tasks.complete_execution(task_id, expected_revision=task["revision"],
                result={"approved": True, "approver": "owner-session", "run_id": authorized["run_id"],
                    "stable_key": authorized["stable_key"], "document_digest": authorized["document_digest"],
                    "one_time": True})
        if task["state"] in {"WAITING_FOR_HUMAN", "RESUMING"} and task["checkpoint"].get("resume_action") == "approve-professional-answer":
            checkpoint = task["checkpoint"]
            if task["state"] == "WAITING_FOR_HUMAN":
                task = tasks.transition(task_id, "RESUMING", expected_revision=task["revision"],
                    message="Proprietário confirmou a resposta profissional; salvando para reutilização.")
            from experimental.mvp.application_assist import ApplicationAssistStore
            with ApplicationAssistStore(catalog_path) as answers:
                saved = answers.confirm_answer(checkpoint["question"], checkpoint["category"],
                    checkpoint["answer"], checkpoint["evidence"], checkpoint["contexts"],
                    checkpoint.get("profile_revision"))
            tasks.record_event(task_id, "professional_answer_confirmed", {"answer_id": saved["answer_id"]})
            return tasks.complete_execution(task_id, expected_revision=task["revision"],
                result={"approved": True, "approver": "owner-session", "answer_id": saved["answer_id"],
                    "category": saved["category"], "contexts": saved["contexts"]})
        if task["state"] == "RESUMING" and task["request_type"] in {"operation_approval", "document_review", "unexpected_question"}:
            return tasks.complete_execution(task_id, expected_revision=task["revision"],
                result={"approved": True, "approver": "owner-session", "resumed": True, "completed": True})
        if task["state"] == "VERIFYING_SESSION":
            resumed = tasks.transition(task_id, "RESUMING", expected_revision=task["revision"],
                                       message="Aprovação humana registrada; retomando a operação permitida.")
        elif task["state"] == "WAITING_FOR_HUMAN":
            resumed = tasks.transition(task_id, "RESUMING", expected_revision=task["revision"],
                                       message="Aprovação humana registrada; retomando a operação permitida.")
        else:
            raise RuntimeError("task is not awaiting human approval")
        tasks.record_event(task_id, "owner_approved", {"operation": "checkpoint-authorized"})
        return tasks.complete_execution(task_id, expected_revision=resumed["revision"],
            result={"approved": True, "approver": "owner-session", "resumed": True, "completed": True})


def _recover_operation(catalog_path: Path, workspace: ProfileWorkspace, task_id: str,
                       cancel_event: threading.Event | None = None) -> dict:
    """Retry an interrupted, read-only search or deterministic local draft once safely."""
    with HumanTaskStore(catalog_path) as tasks:
        tasks.list()  # Apply the existing checkpoint expiry policy before permitting recovery.
        task = tasks.get(task_id)
        if task is None or task["request_type"] not in OPERATIONS:
            raise KeyError("operation checkpoint not found")
        if task["state"] != "RUNNING":
            if task["state"] == "COMPLETED":
                return task
            raise ValueError("only an interrupted operation can be recovered")
        checkpoint = task["checkpoint"]
    try:
        if task["request_type"] == "job_discovery":
            config = _clean_config(checkpoint.get("config", {}))
            with DiscoveredJobStore(catalog_path) as store:
                completed = next((row for row in store.list_runs(500)
                                  if row[0] == task["source"] and
                                  datetime.fromisoformat(row[1]) >= datetime.fromisoformat(task["created_at"])), None)
            if completed and completed[3] == "completed":
                result = {"source": task["source"], "found_count": completed[4],
                          "new_count": 0, "recovered_existing_run": True}
            else:
                result = _run_configured_search(catalog_path, config, cancel_event or threading.Event(), workspace)
            target_count = checkpoint.get("target_count")
            if type(target_count) is int and target_count >= 30:
                result["target_count"] = target_count
                result["target_met"] = result.get("found_count", 0) >= target_count
            with HumanTaskStore(catalog_path) as tasks:
                return tasks.finish_operation(task_id, result=result)

        key = task["job_id"]
        with DiscoveredJobStore(catalog_path) as store:
            pair = store.get(key)
        if pair is None or pair[0].evidence.content_sha256 != checkpoint.get("job_digest"):
            raise ValueError("opportunity changed or is no longer available")
        profile = workspace.profile_for_matching(task["profile_revision"])
        draft = prepare_application_draft(pair[0], profile, profile_revision=task["profile_revision"])
        workspace.save_preparation({"stable_key": key, "job_digest": checkpoint["job_digest"], **draft})
        with OpportunityStore(catalog_path) as opportunities:
            opportunities.save_draft(key, {"state": "preparing", "stable_key": key,
                                           "profile_revision": task["profile_revision"],
                                           "source": pair[0].source, "source_job_id": pair[0].source_job_id,
                                           "url": pair[0].url})
            opportunities.set_state(key, "preparing")
        with HumanTaskStore(catalog_path) as tasks:
            return tasks.finish_operation(task_id, result={"stable_key": key,
                "job_digest": checkpoint["job_digest"], "profile_revision": task["profile_revision"],
                "draft_saved": True, "recovered": True})
    except Exception as exc:
        if task["request_type"] == "job_discovery":
            # Discovery is read-only; transient transport or the provider's cadence cap
            # must leave the persisted operation available for a later safe retry.
            with HumanTaskStore(catalog_path) as tasks:
                tasks.record_event(task_id, "recovery_deferred", {"error_type": type(exc).__name__})
            raise
        with HumanTaskStore(catalog_path) as tasks:
            tasks.finish_operation(task_id, result={"recovery_attempted": True}, error_type=type(exc).__name__)
        raise


def _recover_gui_operation(catalog_path: Path, task_id: str) -> dict:
    """Reconcile persisted GUI state without replaying an uncertain input action."""
    with HumanTaskStore(catalog_path) as tasks:
        task = tasks.get(task_id)
        if task is None or task["request_type"] not in GUI_OPERATIONS:
            raise KeyError("GUI operation checkpoint not found")
        if task["state"] == "FAILED":
            return task
        if task["state"] != "RUNNING":
            raise ValueError("only an interrupted GUI operation can be reconciled")
        checkpoint = task["checkpoint"]
        parent_id = checkpoint.get("parent_task_id")
        parent = tasks.get(parent_id) if parent_id else None
        if (parent is None or parent["state"] not in {"RUNNING", "FAILED"}
                or parent["checkpoint"].get("owner_approved") is not True):
            raise PermissionError("parent task authorization is not active for recovery")
        phase = checkpoint.get("step_state", "not_started")
        ambiguous = phase == "in_progress"
        tasks.record_event(task_id, "gui_restart_reconciled", {
            "step_index": checkpoint.get("step_index", 0),
            "state_class": "ambiguous" if ambiguous else "verified_prefix",
        })
        if ambiguous:
            tasks.create("unexpected_question",
                message="Uma ação gráfica pode ter sido executada antes da interrupção. Confira a aplicação no computador antes de continuar.",
                checkpoint={"operation_ref": task_id, "parent_ref": parent_id,
                            "decision_scope": "gui_reconcile_unknown",
                            "action_kind": checkpoint.get("action_kind", "unknown"),
                            "step_index": checkpoint.get("step_index", 0)},
                source="gui_fallback")
        return tasks.finish_operation(task_id,
            result={"reconciled": True, "state_class": "ambiguous" if ambiguous else "verified_prefix",
                    "verified_prefix_steps": checkpoint.get("step_index", 0),
                    "replay_performed": False, "parent_operation": parent_id},
            error_type="unknown_gui_action_state" if ambiguous else "gui_prefix_requires_replan")


def _mock_provider_page(flow: dict) -> str:
    flow_id = flow["flow_id"]
    if flow["flow_type"] == "oauth":
        details = f"OAuth demonstrativo · solicitação {flow_id[:8]} · state será validado pelo callback."
        endpoint = "/api/auth/simulated/oauth-decision"
    else:
        details = f"Device authorization demonstrativa · código {flow.get('user_code')}."
        endpoint = "/api/auth/simulated/device-decision"
    payload = json.dumps({"flow_id": flow_id, "_state": flow["_state"]}
                         if flow["flow_type"] == "oauth" else {"flow_id": flow_id, "user_code": flow.get("user_code")})
    return f'''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Provedor simulado</title><style>body{{font:16px system-ui;background:#f3f6fa;margin:0;padding:20px}}main{{max-width:540px;margin:10vh auto;background:white;padding:22px;border-radius:12px}}button{{font:inherit;padding:12px;margin:6px;border:0;border-radius:7px;background:#1464a5;color:white}}.deny{{background:#a32121}}</style><main><h1>Provedor de autorização de teste</h1><p>{details}</p><p>Este provedor é apenas uma fixture local; não autentica contas externas.</p><button id="approve">Autorizar</button><button id="deny" class="deny">Negar</button><p id="status" role="status"></p></main><script>const ctx={payload};async function decide(approved){{const s=await fetch('/api/auth/status').then(r=>r.json());const body={{...ctx,approved}};const r=await fetch('{endpoint}',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRF-Token':s.csrf}},body:JSON.stringify(body)}});const d=await r.json();if(!r.ok){{document.querySelector('#status').textContent=d.error||'Falha';return}}if(d.callback_url){{location.href=d.callback_url;return}}document.querySelector('#status').textContent=d.status==='AUTHORIZED'?'Autorização confirmada. Retorne ao painel.':d.status==='DENIED'?'Autorização negada. Retorne ao painel.':'Decisão registrada.'}}document.querySelector('#approve').onclick=()=>decide(true);document.querySelector('#deny').onclick=()=>decide(false)</script></html>'''


def make_handler(catalog_path: str | os.PathLike[str] = DEFAULT_CATALOG, *, search_service=None,
                 navigation_search_service=None, gui_fallback_factory=None,
                 gui_compatibility=None, gui_prohibition_check=None,
                 profile_loader=None, workspace_factory=None, chrome_session_factory=None,
                 remote_browser_factory=None, pairing_code: str | None = None,
                 no_auth: bool = False):
    path = Path(catalog_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    search_service = search_service or _run_configured_search
    workspace = (workspace_factory or ProfileWorkspace)()
    chrome_session = (chrome_session_factory or ChromeSessionManager)()
    remote_browser = (remote_browser_factory or (lambda: RemoteBrowserController(chrome_session)))()
    if pairing_code:
        try:
            with closing(sqlite3.connect(path)) as auth_db:
                LocalOwnerAuth(auth_db).install_pairing(pairing_code)
                auth_db.commit()
        except sqlite3.DatabaseError:
            pass  # Preserve corrupt catalogs; the normal catalog route reports recovery guidance.
    injected_profile_loader = profile_loader
    # Default: open access (no password, no CSRF), still restricted to
    # loopback/Tailscale binds with Host/Origin validation. Use --auth to
    # require the owner password again.
    open_access = bool(no_auth)
    open_csrf_token = secrets.token_urlsafe(32) if open_access else None

    class Handler(BaseHTTPRequestHandler):
        server_version = "EdgeBotLocal/1"
        profile_loader = staticmethod(injected_profile_loader) if injected_profile_loader else None

        def _profile(self):
            return self.profile_loader() if self.profile_loader else _load_validated_profile(workspace)

        def _loopback_request(self) -> bool:
            request_host = self.headers.get("Host", "").casefold()
            bind_host = str(self.server.server_address[0]).casefold()
            expected = f"[{bind_host}]:{self.server.server_port}" if ":" in bind_host else f"{bind_host}:{self.server.server_port}"
            try:
                loopback = ipaddress.ip_address(bind_host).is_loopback
            except ValueError:
                loopback = bind_host == "localhost"
            accepted_hosts = {expected.casefold()}
            if loopback:
                accepted_hosts.update({f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}", f"[::1]:{self.server.server_port}"})
            if request_host not in accepted_hosts:
                self._json(403, {"error": "Host does not match the configured interface"})
                return False
            origin = self.headers.get("Origin")
            if origin:
                parsed = urlsplit(origin)
                origin_host = (parsed.hostname or "").casefold()
                accepted_origins = {bind_host}
                accepted_origins.update({"127.0.0.1", "localhost", "::1"})
                if parsed.scheme != "http" or parsed.port != self.server.server_port or origin_host not in accepted_origins:
                    self._json(403, {"error": "Origin does not match the configured interface"})
                    return False
            return True

        def _send(self, status: int, payload: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, status: int, value: object):
            self._send(status, json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _store(self):
            return DiscoveredJobStore(path)

        def _read_json_body(self, max_bytes: int = 65_536):
            length = int(self.headers.get("Content-Length", "0"))
            if length > max_bytes:
                raise ValueError("request body too large")
            value = json.loads(self.rfile.read(length) or b"{}")
            if type(value) is not dict:
                raise ValueError("request body must be a JSON object")
            return value

        def _cookie(self, name: str) -> str | None:
            header = self.headers.get("Cookie", "")
            match = re.search(rf"(?:^|;\s*){re.escape(name)}=([A-Za-z0-9_-]{{20,100}})(?:;|$)", header)
            return match.group(1) if match else None

        def _auth_db(self):
            db = sqlite3.connect(path, timeout=5, isolation_level=None)
            db.execute("PRAGMA busy_timeout=5000")
            return db

        def _session(self, db):
            return LocalOwnerAuth(db).session(self._cookie("edgebot_session"))

        def _require_auth(self, db, *, mutating: bool = False) -> bool:
            if open_access:
                return True
            session = self._session(db)
            if not session:
                self._json(401, {"error": "autenticação necessária"})
                return False
            if mutating:
                origin = self.headers.get("Origin")
                if origin:
                    parsed = urlsplit(origin)
                    bind_host = str(self.server.server_address[0])
                    try:
                        loopback_bind = ipaddress.ip_address(bind_host).is_loopback
                    except ValueError:
                        loopback_bind = bind_host == "localhost"
                    allowed_origin_hosts = {bind_host}
                    if loopback_bind:
                        allowed_origin_hosts.update({"127.0.0.1", "localhost", "::1"})
                    else:
                        allowed_origin_hosts.update({"127.0.0.1", "localhost", "::1"})
                    if parsed.scheme != "http" or parsed.port != self.server.server_port or parsed.hostname not in allowed_origin_hosts:
                        self._json(403, {"error": "origem não permitida"})
                        return False
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
                    self._json(403, {"error": "token CSRF inválido"})
                    return False
            return True

        def _auth_route(self, route: str, *, post: bool) -> bool:
            if route == "/api/auth/status" and not post:
                try:
                    with closing(self._auth_db()) as db:
                        auth = LocalOwnerAuth(db)
                        session = auth.session(self._cookie("edgebot_session"))
                        if open_access:
                            self._json(200, {"initialized": True, "authenticated": True,
                                             "csrf": open_csrf_token, "expires_at": None})
                        else:
                            self._json(200, {"initialized": auth.initialized(), "authenticated": bool(session),
                                             "csrf": session["csrf"] if session else None,
                                             "expires_at": session["expires"] if session else None})
                except sqlite3.DatabaseError:
                    self._json(500, {"error": "Catálogo ou perfil indisponível (DatabaseError). Verifique os arquivos locais."})
                return True
            if route == "/api/auth/setup" and post:
                try:
                    body = self._read_json_body(2048)
                    if set(body) != {"password", "pairing_code"}:
                        raise ValueError("campos de pareamento inválidos")
                    with closing(self._auth_db()) as db:
                        auth = LocalOwnerAuth(db)
                        remote = self.client_address[0]
                        if auth.blocked(remote):
                            self._json(429, {"error": "tentativas temporariamente limitadas"}); return True
                        auth.set_password(body.get("password"), expected_pairing=body.get("pairing_code"),
                                          pairing_hash=dict(db.execute("SELECT key,value FROM local_auth")).get("pairing_hash"))
                        auth.clear_failures(remote)
                        token, csrf, expires = auth.create_session()
                    self.send_response(200)
                    self.send_header("Set-Cookie", f"edgebot_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={LocalOwnerAuth.SESSION_SECONDS}")
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    payload = json.dumps({"authenticated": True, "csrf": csrf, "expires_at": expires}).encode()
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers(); self.wfile.write(payload)
                except (ValueError, PermissionError, json.JSONDecodeError) as exc:
                    if isinstance(exc, PermissionError):
                        with closing(self._auth_db()) as db:
                            LocalOwnerAuth(db).record_failure(self.client_address[0])
                    self._json(400, {"error": str(exc)})
                return True
            if route == "/api/auth/login" and post:
                try:
                    body = self._read_json_body(2048)
                    if set(body) != {"password"}:
                        raise ValueError("campos de autenticação inválidos")
                    with closing(self._auth_db()) as db:
                        auth = LocalOwnerAuth(db)
                        remote = self.client_address[0]
                        if auth.blocked(remote):
                            self._json(429, {"error": "tentativas temporariamente limitadas"}); return True
                        if not auth.verify_password(body.get("password", "")):
                            auth.record_failure(remote)
                            self._json(401, {"error": "credenciais inválidas"}); return True
                        auth.clear_failures(remote)
                        token, csrf, expires = auth.create_session()
                    self.send_response(200)
                    self.send_header("Set-Cookie", f"edgebot_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={LocalOwnerAuth.SESSION_SECONDS}")
                    payload = json.dumps({"authenticated": True, "csrf": csrf, "expires_at": expires}).encode()
                    self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(payload)
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return True
            if route == "/api/auth/logout" and post:
                with closing(self._auth_db()) as db:
                    LocalOwnerAuth(db).revoke(self._cookie("edgebot_session"))
                self.send_response(200); self.send_header("Set-Cookie", "edgebot_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
                self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", "2"); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b"{}")
                return True
            if route == "/api/auth/revoke-all" and post:
                with closing(self._auth_db()) as db:
                    if not self._require_auth(db, mutating=True): return True
                    LocalOwnerAuth(db).revoke_all()
                self._json(200, {"revoked": True}); return True
            return False

        def do_GET(self):
            if not self._loopback_request():
                return
            route = urlsplit(self.path)
            if route.path == "/api/auth/callback":
                params = parse_qs(route.query, keep_blank_values=True)
                if set(params) != {"flow_id", "state", "code"} or any(len(params[k]) != 1 for k in params):
                    self._json(400, {"error": "OAuth callback parameters are invalid"})
                    return
                try:
                    with closing(self._auth_db()) as db:
                        auth_flows = HumanAuthorizationStore(db)
                        flow = auth_flows.callback(params["flow_id"][0], params["state"][0], params["code"][0])
                    task = _resume_authorized_task(path, flow)
                    self._json(200, {"authorization": {"flow_id": flow["flow_id"], "status": flow["status"]},
                                     "task": task})
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._json(403, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                return
            oauth_page = re.fullmatch(r"/__auth_provider__/oauth/([0-9a-f]{32})", route.path)
            device_page = re.fullmatch(r"/__auth_provider__/device/([0-9a-f]{32})", route.path)
            if oauth_page or device_page:
                with closing(self._auth_db()) as auth_db:
                    if not self._require_auth(auth_db):
                        return
                    flow_id = (oauth_page or device_page).group(1)
                    with closing(self._auth_db()) as flow_db:
                        with HumanAuthorizationStore(flow_db) as auth_flows:
                            flow = auth_flows.get(flow_id)
                            try:
                                state = auth_flows.synthetic_state(flow_id) if oauth_page else None
                            except (KeyError, RuntimeError):
                                state = None
                        if flow is None:
                            self._json(404, {"error": "authorization flow not found"})
                            return
                        if oauth_page:
                            if flow["flow_type"] != "oauth" or flow["status"] != "PENDING" or state is None:
                                self._json(400, {"error": "OAuth state is invalid or expired"})
                                return
                            flow["_state"] = state
                            self._send(200, _mock_provider_page(flow).encode(), "text/html; charset=utf-8")
                            return
                        if flow["flow_type"] != "device" or flow["status"] != "PENDING":
                            self._json(409, {"error": "device flow is not pending"})
                            return
                        self._send(200, _mock_provider_page(flow).encode(), "text/html; charset=utf-8")
                        return
            if self._auth_route(route.path, post=False):
                return
            try:
                with closing(self._auth_db()) as auth_db:
                    auth = LocalOwnerAuth(auth_db)
                    if route.path == "/":
                        if not open_access:
                            if not auth.initialized():
                                self._send(200, _owner_login_html(setup=True).encode(), "text/html; charset=utf-8")
                                return
                            if not self._session(auth_db):
                                self._send(200, _owner_login_html().encode(), "text/html; charset=utf-8")
                                return
                    elif not self._require_auth(auth_db):
                        return
            except sqlite3.DatabaseError:
                self._json(500, {"error": "Catálogo ou perfil indisponível (DatabaseError). Verifique os arquivos locais."})
                return
            if route.path == "/":
                self._send(200, _HTML.encode(), "text/html; charset=utf-8")
                return
            if route.path == "/api/chrome/remote/tabs":
                try:
                    payload = remote_browser.list_tabs(auto_select=True)
                    self._json(200, {"running": True, **payload})
                except RemoteBrowserError:
                    self._json(200, {"running": False, "tabs": [], "selected_target_id": None})
                return
            if route.path == "/api/chrome/remote/screen":
                params = parse_qs(route.query)
                target_id = params.get("target_id", [None])[0]
                fmt = params.get("format", ["jpeg"])[0]
                try:
                    if target_id:
                        current = remote_browser.list_tabs(auto_select=False)
                        if current.get("selected_target_id") != target_id:
                            remote_browser.select_tab(target_id)
                    image, mime_type = remote_browser.screenshot(fmt=fmt)
                    self._send(200, image, mime_type)
                except (RemoteBrowserError, ValueError) as exc:
                    self._json(409, {"error": str(exc)})
                return
            try:
                with self._store() as store:
                    if route.path == "/api/config":
                        self._json(200, store.get_config(CONFIG_KEY) or DEFAULT_CONFIG)
                    elif route.path == "/api/chrome/session":
                        self._json(200, chrome_session.status())
                    elif route.path == "/api/human/tasks":
                        with HumanTaskStore(path) as tasks:
                            items = [item for item in tasks.list() if item["request_type"] in REQUESTS]
                            for item in items:
                                if item["state"] == "RESUMING" and item["request_type"] in {"operation_approval", "document_review", "unexpected_question"}:
                                    _resume_approved_task(path, item["task_id"], workspace)
                                elif item["state"] == "VERIFYING_SESSION" and item["checkpoint"].get("resume_action") == "verified-provider-flow" or item["state"] == "RESUMING" and item["checkpoint"].get("resume_action") == "verified-provider-flow":
                                    with closing(sqlite3.connect(path, timeout=5)) as auth_db:
                                        auth_flows = HumanAuthorizationStore(auth_db)
                                        authorized = next((flow for flow in auth_flows.list_for_task(item["task_id"])
                                                           if flow["status"] == "AUTHORIZED"), None)
                                        auth_flows.close()
                                    if authorized:
                                        _resume_authorized_task(path, authorized)
                            items = [item for item in tasks.list() if item["request_type"] in REQUESTS]
                            with closing(sqlite3.connect(path, timeout=5)) as auth_db:
                                auth_flows = HumanAuthorizationStore(auth_db)
                                for item in items:
                                    item["authorization_flows"] = auth_flows.list_for_task(item["task_id"])
                                    item["authorization_audit"] = auth_flows.audit_for_task(item["task_id"])
                                    item["audit"] = tasks.audit(item["task_id"])
                                auth_flows.close()
                            self._json(200, {"items": items})
                    elif re.fullmatch(r"/api/auth/flows/[0-9a-f]{32}", route.path):
                        flow_id = route.path.rsplit("/", 1)[-1]
                        with closing(sqlite3.connect(path, timeout=5)) as auth_db:
                            auth_flows = HumanAuthorizationStore(auth_db)
                            flow = auth_flows.get(flow_id)
                            auth_flows.close()
                        if flow is None:
                            self._json(404, {"error": "authorization flow not found"})
                        elif flow["status"] == "AUTHORIZED":
                            task = _resume_authorized_task(path, flow)
                            self._json(200, {"flow": flow, "task": task})
                        elif flow["status"] in {"DENIED", "EXPIRED", "REVOKED"}:
                            with HumanTaskStore(path) as tasks:
                                task_state = tasks.get(flow["task_id"])
                                if task_state and task_state["state"] == "VERIFYING_SESSION":
                                    task = tasks.transition(flow["task_id"], "WAITING_FOR_HUMAN",
                                        expected_revision=task_state["revision"],
                                        message=f"Autorização {flow['status'].lower()}; a tarefa permanece pausada.")
                                else:
                                    task = task_state
                            self._json(200, {"flow": flow, "task": task})
                        else:
                            self._json(200, {"flow": flow})
                    elif re.fullmatch(r"/api/auth/flows/[0-9a-f]{32}/audit", route.path):
                        flow_id = route.path.split("/")[-2]
                        with closing(sqlite3.connect(path, timeout=5)) as auth_db:
                            auth_flows = HumanAuthorizationStore(auth_db)
                            if auth_flows.get(flow_id) is None:
                                self._json(404, {"error": "authorization flow not found"})
                            else:
                                self._json(200, {"items": auth_flows.audit(flow_id)})
                    elif route.path == "/api/profile":
                        profile = workspace.public_profile()
                        profile["field_specs"] = _field_specs()
                        profile["preparations"] = workspace.preparations()
                        profile["exports"] = workspace.exports()
                        self._json(200, profile)
                    elif route.path == "/api/preparations":
                        self._json(200, {"items": workspace.preparations()})
                    elif route.path == "/api/jobs":
                        params = parse_qs(route.query)
                        source = params.get("source", [None])[0]
                        query = params.get("q", [""])[0].casefold()
                        jobs = _jobs_payload(store, path, workspace)
                        if source in {"linkedin", "gupy", "remotive", "ashby"}:
                            jobs = [job for job in jobs if job["source"] == source]
                        if query:
                            jobs = [job for job in jobs if query in " ".join(str(job.get(k) or "") for k in ("title", "company", "location", "description")).casefold()]
                        self._json(200, {"jobs": jobs})
                    elif route.path == "/api/history":
                        runs = store.list_runs(100)
                        self._json(200, {"items": [{"provider": row[0], "started_at": row[1], "finished_at": row[2], "state": row[3], "found_count": row[4], "error_type": row[5]} for row in runs]})
                    elif route.path == "/api/operations":
                        with HumanTaskStore(path) as tasks:
                            items = [item for item in tasks.list()
                                     if item["request_type"] in OPERATIONS | GUI_OPERATIONS]
                            operation_items = [{key: item[key] for key in
                                ("task_id", "request_type", "state", "created_at", "updated_at", "message",
                                 "source", "job_id", "profile_revision")} | {
                                     "active": (_RUN_STATUS.get("state") in {"running", "cancelling"}
                                                and (item["task_id"] == _RUN_STATUS.get("operation_id")
                                                     or item["checkpoint"].get("parent_task_id") == _RUN_STATUS.get("operation_id"))),
                                     "fallback_reason": item["checkpoint"].get("fallback_reason"),
                                     "parent_task_id": item["checkpoint"].get("parent_task_id"),
                                     "step_state": item["checkpoint"].get("step_state"),
                                     "audit": tasks.audit(item["task_id"])} for item in items]
                        active_id = _RUN_STATUS.get("operation_id") if _RUN_STATUS.get("state") == "running" else None
                        self._json(200, {"items": [{**item, "active": item["task_id"] == active_id}
                                                     for item in operation_items]})
                    elif route.path == "/api/status":
                        self._json(200, dict(_RUN_STATUS))
                    elif route.path.startswith("/api/jobs/"):
                        key = route.path.removeprefix("/api/jobs/")
                        match = re.fullmatch(_SUPPORTED_JOB_KEY, key)
                        if not match:
                            self._json(400, {"error": "invalid job key"})
                        else:
                            pair = store.get(key)
                            if pair is None:
                                self._json(404, {"error": "job not found"})
                            else:
                                job, result = pair
                                with OpportunityStore(path) as opportunities:
                                    state = opportunities.states().get(key, {"status": "new", "note": ""})
                                    assessment = opportunities.assessments().get(key)
                                    draft = opportunities.drafts().get(key)
                                    review = opportunities.reviews().get(key)
                                draft = next(iter(workspace.preparations(key)[-1:]), draft)
                                self._json(200, {**asdict(job), "score": result.score, "eligible": result.eligible,
                                                 "match_reason": result.reason, "captured_at": job.evidence.captured_at,
                                                 "opportunity": state, "assessment": assessment, "draft": draft,
                                                 "review": review})
                    elif route.path.startswith("/api/opportunities/") and route.path.endswith("/preparation"):
                        key = unquote(route.path.removeprefix("/api/opportunities/").removesuffix("/preparation").strip("/"))
                        items = workspace.preparations(key)
                        self._json(200 if items else 404, items[-1] if items else {"error": "preparation not found"})
                    else:
                        self._json(404, {"error": "not found"})
            except (ValueError, OSError, sqlite3.Error) as exc:
                self._json(500, {"error": f"Catálogo ou perfil indisponível ({type(exc).__name__}). Verifique os arquivos locais."})

        def do_PUT(self):
            if not self._loopback_request():
                return
            with closing(self._auth_db()) as auth_db:
                if not self._require_auth(auth_db, mutating=True):
                    return
            if urlsplit(self.path).path != "/api/config":
                self._json(404, {"error": "not found"})
                return
            try:
                if int(self.headers.get("Content-Length", "0")) > 16_384:
                    raise ValueError("request body too large")
                config = _clean_config(json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")))))
                with self._store() as store:
                    store.set_config(CONFIG_KEY, config)
                self._json(200, config)
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

        def do_POST(self):
            global _RUN_THREAD
            if not self._loopback_request():
                return
            route = urlsplit(self.path).path
            if self._auth_route(route, post=True):
                return
            with closing(self._auth_db()) as auth_db:
                if not self._require_auth(auth_db, mutating=True):
                    return
            opportunity_match = re.fullmatch(rf"/api/opportunities/({_SUPPORTED_JOB_KEY})/(state|prepare|export|review)", unquote(route))
            operation_recovery = re.fullmatch(r"/api/operations/([0-9a-f]{32})/recover", route)
            gui_operation_cancel = re.fullmatch(r"/api/operations/([0-9a-f]{32})/cancel", route)
            if gui_operation_cancel:
                task_id = gui_operation_cancel.group(1)
                with HumanTaskStore(path) as tasks:
                    task = tasks.get(task_id)
                    if task is None or task["request_type"] not in GUI_OPERATIONS:
                        self._json(404, {"error": "GUI operation not found"})
                        return
                    if task["state"] in {"COMPLETED", "FAILED", "CANCELLED", "EXPIRED"}:
                        self._json(409, {"error": "GUI operation is already finished"})
                        return
                with _GUI_SESSION_LOCK:
                    active_gui = _GUI_SESSIONS.get(task_id)
                if active_gui is not None:
                    active_gui.cancel()
                else:
                    with HumanTaskStore(path) as tasks:
                        current = tasks.get(task_id)
                        if current and current["state"] == "RUNNING":
                            tasks.transition(task_id, "CANCELLED", expected_revision=current["revision"],
                                             message="Contingência gráfica cancelada pelo proprietário.")
                self._json(202, {"state": "cancelling", "message": "Cancelamento da contingência solicitado."})
                return
            if operation_recovery:
                task_id = operation_recovery.group(1)
                try:
                    with HumanTaskStore(path) as tasks:
                        checkpointed = tasks.get(task_id)
                    if checkpointed and checkpointed["request_type"] in GUI_OPERATIONS:
                        reconciled = _recover_gui_operation(path, task_id)
                        self._json(200, {"state": reconciled["state"],
                            "state_class": reconciled["result"]["state_class"],
                            "replay_performed": False})
                        return
                    with _RUN_LOCK:
                        if _RUN_STATUS["state"] == "running":
                            self._json(409, {"error": "Wait for the active operation to finish before recovery."})
                            return
                        _CANCEL_EVENT.clear()
                        _RUN_STATUS.update(state="running", source="recovery", operation_id=task_id,
                                           message="Retomando checkpoint persistente…", error=None)
                    result = _recover_operation(path, workspace, task_id, _CANCEL_EVENT)
                    with _RUN_LOCK:
                        _RUN_STATUS.update(state="completed", message=result["message"], error=None,
                                           updated_at=datetime.now(timezone.utc).isoformat())
                    self._json(200, {"state": result["state"], "message": result["message"]})
                except (KeyError, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                    with _RUN_LOCK:
                        _RUN_STATUS.update(state="failed", message="A retomada não foi concluída; o checkpoint foi preservado quando possível.",
                                           error=type(exc).__name__, updated_at=datetime.now(timezone.utc).isoformat())
                    self._json(409, {"error": f"Não foi possível recuperar a operação ({type(exc).__name__})."})
                return
            if route == "/api/human/tasks":
                try:
                    body = self._read_json_body(4096)
                    request_type = body.get("request_type")
                    if request_type not in REQUESTS or set(body) != {"request_type"}:
                        raise ValueError("select one checkpoint type; passwords, cookies and MFA codes are never accepted")
                    label = request_type.replace("_", " ")
                    with HumanTaskStore(path) as tasks:
                        is_approval = request_type in {"operation_approval", "document_review", "unexpected_question"}
                        task = tasks.create(request_type,
                            message=(f"Aprovação humana necessária: {label}." if is_approval else
                                     f"Autorização externa necessária: {label}. Escolha OAuth ou device flow suportado pelo provedor."),
                            checkpoint={"origin": "edgebot-local", "step": "awaiting-owner",
                                        "resume_action": "human-approved" if is_approval else "verified-provider-flow",
                                        "approval_scope": "checkpoint-only"},
                            source="edgebot", job_id="local-task", profile_revision="current")
                    self._json(201, task)
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            task_auth = re.fullmatch(r"/api/human/tasks/([0-9a-f]{32})/authorization", route)
            if task_auth:
                task_id = task_auth.group(1)
                try:
                    body = self._read_json_body(2048)
                    if set(body) != {"flow_type"} or body["flow_type"] not in {"oauth", "device"}:
                        raise ValueError("flow_type must be oauth or device")
                    with HumanTaskStore(path) as tasks:
                        task = tasks.get(task_id)
                        if not task:
                            self._json(404, {"error": "human task not found"}); return
                        if task["request_type"] not in {"login", "confirmation_code", "mfa"} or task["state"] != "WAITING_FOR_HUMAN":
                            raise ValueError("task is not awaiting external authorization")
                        with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as auth_db:
                            flow = HumanAuthorizationStore(auth_db).create(task_id, body["flow_type"])
                        tasks.transition(task_id, "VERIFYING_SESSION", expected_revision=task["revision"],
                                         message=f"Aguardando confirmação do fluxo {body['flow_type']}.")
                    self._json(201, flow)
                except (ValueError, RuntimeError, PermissionError) as exc:
                    self._json(409 if isinstance(exc, RuntimeError) else 400, {"error": str(exc)})
                return
            oauth_decision = re.fullmatch(r"/api/auth/simulated/oauth-decision", route)
            device_decision = re.fullmatch(r"/api/auth/simulated/device-decision", route)
            if oauth_decision or device_decision:
                try:
                    body = self._read_json_body(4096)
                    flow_id = body.get("flow_id")
                    approved = body.get("approved")
                    if type(flow_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", flow_id) or type(approved) is not bool:
                        raise ValueError("invalid provider decision")
                    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as auth_db:
                        auth_flows = HumanAuthorizationStore(auth_db)
                        try:
                            if oauth_decision:
                                if set(body) != {"flow_id", "_state", "approved"}:
                                    raise ValueError("OAuth decision fields are invalid")
                                code = auth_flows.provider_decide_oauth(flow_id, body["_state"], approved=approved)
                                flow = auth_flows.get(flow_id)
                                if code:
                                    callback_state = body["_state"]
                                    callback_url = (f"/api/auth/callback?flow_id={flow_id}&state={callback_state}"
                                                    f"&code={code}")
                                    auth_flows._synthetic_states.pop(flow_id, None)
                                    self._json(200, {"status": "PENDING_CALLBACK", "callback_url": callback_url})
                                    return
                            else:
                                if set(body) != {"flow_id", "user_code", "approved"}:
                                    raise ValueError("device decision fields are invalid")
                                flow = auth_flows.provider_decide_device(flow_id, body["user_code"], approved=approved)
                        finally:
                            auth_flows.close()
                    if flow["status"] == "AUTHORIZED":
                        task = _resume_authorized_task(path, flow)
                        self._json(200, {"status": flow["status"], "task": task})
                    else:
                        with HumanTaskStore(path) as tasks:
                            task_state = tasks.get(flow["task_id"])
                            if task_state and task_state["state"] == "VERIFYING_SESSION":
                                tasks.transition(flow["task_id"], "WAITING_FOR_HUMAN", expected_revision=task_state["revision"],
                                                 message="O proprietário negou a autorização; a tarefa permanece pausada.")
                        self._json(200, {"status": flow["status"]})
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except PermissionError as exc:
                    self._json(403, {"error": str(exc)})
                except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            flow_revoke = re.fullmatch(r"/api/auth/flows/([0-9a-f]{32})/revoke", route)
            if flow_revoke:
                try:
                    flow_id = flow_revoke.group(1)
                    body = self._read_json_body(1024)
                    if body:
                        raise ValueError("request body must be empty")
                    with closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as auth_db:
                        flow = HumanAuthorizationStore(auth_db).revoke(flow_id)
                    with HumanTaskStore(path) as tasks:
                        task = tasks.get(flow["task_id"])
                        if task and task["state"] == "VERIFYING_SESSION":
                            tasks.transition(flow["task_id"], "WAITING_FOR_HUMAN", expected_revision=task["revision"],
                                             message="Autorização revogada; a tarefa permanece pausada.")
                    self._json(200, {"status": flow["status"]})
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                return
            task_approve = re.fullmatch(r"/api/human/tasks/([0-9a-f]{32})/approve", route)
            if task_approve:
                try:
                    body = self._read_json_body(1024)
                    if body:
                        raise ValueError("request body must be empty")
                    task_id = task_approve.group(1)
                    with HumanTaskStore(path) as tasks:
                        task = tasks.get(task_id)
                        if not task:
                            self._json(404, {"error": "human task not found"}); return
                        if task["request_type"] not in {"operation_approval", "document_review", "unexpected_question"}:
                            raise ValueError("this task requires provider verification, not a manual approval click")
                    result = _resume_approved_task(path, task_id, workspace)
                    self._json(200, result)
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                return
            task_decision = re.fullmatch(r"/api/human/tasks/([0-9a-f]{32})/decision", route)
            if task_decision:
                try:
                    body = self._read_json_body(1024)
                    decision = body.get("decision")
                    if set(body) != {"decision"} or decision not in {"approve", "reject", "request_revision"}:
                        raise ValueError("decision must be approve, reject or request_revision")
                    task_id = task_decision.group(1)
                    with HumanTaskStore(path) as tasks:
                        task = tasks.get(task_id)
                        if not task:
                            self._json(404, {"error": "human task not found"}); return
                        if task["checkpoint"].get("resume_action") != "approve-ats-document":
                            raise ValueError("this checkpoint is not an ATS document review")
                    result = _resume_approved_task(path, task_id, workspace, ats_decision=decision)
                    self._json(200, result)
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                return
            task_action = re.fullmatch(r"/api/human/tasks/([0-9a-f]{32})/cancel", route)
            if task_action:
                task_id = task_action.group(1)
                try:
                    body = self._read_json_body(4096)
                    revision = body.get("revision")
                    if type(revision) is not int or set(body) != {"revision"}:
                        raise ValueError("task revision is required")
                    with HumanTaskStore(path) as tasks:
                        task = tasks.get(task_id)
                        if task is None:
                            self._json(404, {"error": "human task not found"})
                            return
                        result = tasks.transition(task_id, "CANCELLED", expected_revision=revision,
                                                  message="Intervenção cancelada pelo proprietário.")
                    self._json(200, result)
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            task_remote_complete = re.fullmatch(r"/api/human/tasks/([0-9a-f]{32})/remote-login-complete", route)
            if task_remote_complete:
                task_id = task_remote_complete.group(1)
                try:
                    body = self._read_json_body(1024)
                    if body:
                        raise ValueError("request body must be empty")
                    updated = complete_remote_login_task(
                        path, task_id, issuer="remote-web-panel",
                        event_name="remote_panel_login_completed",
                        workspace=workspace,
                    )
                    self._json(200, {"ok": True, "task": updated})
                except KeyError as exc:
                    self._json(404, {"error": str(exc)})
                except RuntimeError as exc:
                    self._json(409, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route in {"/api/chrome/session/open", "/api/chrome/session/close"}:
                try:
                    if route.endswith("/close"):
                        remote_browser.close()
                        result = chrome_session.close()
                    else:
                        result = chrome_session.open()
                    self._json(200, result)
                except ChromeSessionError as exc:
                    self._json(409, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": f"Chrome session operation failed ({type(exc).__name__})"})
                return
            if route == "/api/chrome/remote/open":
                try:
                    body = self._read_json_body(8192)
                    open_chrome = body.get("open_chrome", True)
                    url = body.get("url", "")
                    if type(open_chrome) is not bool or type(url) is not str:
                        raise ValueError("open_chrome e url inválidos")
                    if open_chrome and chrome_session.status().get("state") != "running":
                        chrome_session.open()
                    payload = remote_browser.open_or_focus_url(url.strip()) if url.strip() else remote_browser.list_tabs(auto_select=True)
                    self._json(200, {"running": True, **payload})
                except (ChromeSessionError, RemoteBrowserError) as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/chrome/remote/tabs/select":
                try:
                    body = self._read_json_body(2048)
                    target_id = body.get("target_id")
                    if type(target_id) is not str:
                        raise ValueError("target_id obrigatório")
                    payload = remote_browser.select_tab(target_id)
                    self._json(200, {"running": True, **payload})
                except RemoteBrowserError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/chrome/remote/tabs/open":
                try:
                    body = self._read_json_body(8192)
                    url = body.get("url", "about:blank")
                    if type(url) is not str:
                        raise ValueError("url inválida")
                    payload = remote_browser.open_tab(url.strip() or "about:blank")
                    self._json(200, {"running": True, **payload})
                except RemoteBrowserError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/chrome/remote/tabs/close":
                try:
                    body = self._read_json_body(2048)
                    target_id = body.get("target_id")
                    if type(target_id) is not str:
                        raise ValueError("target_id obrigatório")
                    payload = remote_browser.close_tab(target_id)
                    self._json(200, {"running": True, **payload})
                except RemoteBrowserError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/chrome/remote/navigate":
                try:
                    body = self._read_json_body(8192)
                    url = body.get("url")
                    if type(url) is not str:
                        raise ValueError("url obrigatória")
                    payload = remote_browser.navigate(url)
                    self._json(200, {"running": True, **payload})
                except RemoteBrowserError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/chrome/remote/action":
                try:
                    body = self._read_json_body(16_384)
                    result = remote_browser.perform_action(body)
                    self._json(200, result)
                except RemoteBrowserError as exc:
                    self._json(409, {"error": str(exc)})
                except (ValueError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if route == "/api/profile/import":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 540_000:
                        raise ValueError("PDF exceeds 500 KB upload limit")
                    content_type = self.headers.get("Content-Type", "")
                    if not content_type.casefold().startswith("multipart/form-data"):
                        raise ValueError("multipart PDF upload required")
                    envelope = (f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                                + self.rfile.read(length))
                    message = BytesParser(policy=email_policy.default).parsebytes(envelope)
                    uploaded = next((part for part in message.iter_parts()
                                     if part.get_content_disposition() == "form-data"
                                     and part.get_param("name", header="content-disposition") == "resume"), None)
                    if uploaded is None:
                        raise ValueError("PDF file field 'resume' is required")
                    filename = uploaded.get_filename() or "resume.pdf"
                    content = uploaded.get_payload(decode=True)
                    result = workspace.import_resume(filename, content)
                    self._json(200, {**result, "field_specs": _field_specs(),
                                     "preparations": workspace.preparations(), "exports": workspace.exports()})
                except Exception as exc:
                    self._json(400, {"error": f"Importação não concluída ({type(exc).__name__}). Verifique o PDF textual, o limite de 500 KB e tente novamente."})
                return
            if route == "/api/profile/save":
                try:
                    body = self._read_json_body()
                    result = workspace.update_profile(body.get("values"), body.get("confirmed_fields"),
                                                      body.get("unknown_fields", []))
                    result["field_specs"] = _field_specs()
                    result["preparations"] = workspace.preparations()
                    result["exports"] = workspace.exports()
                    self._json(200, result)
                except Exception as exc:
                    self._json(400, {"error": f"Perfil não salvo ({type(exc).__name__}): {str(exc)[:180]}"})
                return
            if route in {"/api/profile/preview", "/api/profile/export"}:
                try:
                    body = self._read_json_body()
                    with self._store() as store:
                        profile, lines, text, missing, key, job = _document_payload(
                            workspace, body, store, kind=body.get("kind", "resume"))
                    file_format = body.get("format", "")
                    if route.endswith("/preview"):
                        self._json(200, {"revision_id": profile.revision_id,
                                         "lines": [{"section": section, "text": value} for section, value in lines],
                                         "missing_fields": missing, "stable_key": key,
                                         "source": getattr(job, "source", None),
                                         "source_job_id": getattr(job, "source_job_id", None)})
                        return
                    if file_format not in {"pdf", "docx"}:
                        raise ValueError("format must be PDF or DOCX")
                    binary = render_pdf(lines) if file_format == "pdf" else render_docx(lines)
                    workspace.record_export(revision_id=profile.revision_id, kind=body.get("kind", "resume"),
                                            file_format=file_format, stable_key=key)
                    filename = f"EdgeBot-{body.get('kind', 'resume')}-{profile.revision_id}.{file_format}"
                    media = "application/pdf" if file_format == "pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                    self.send_response(200)
                    self.send_header("Content-Type", media)
                    self.send_header("Content-Length", str(len(binary)))
                    self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(binary)
                except Exception as exc:
                    self._json(409, {"error": f"Documento não gerado ({type(exc).__name__}): {str(exc)[:160]}"})
                return
            if route == "/api/matching/recalculate":
                try:
                    profile = self._profile()
                    with self._store() as store:
                        config = _clean_config(store.get_config(CONFIG_KEY) or DEFAULT_CONFIG)
                        jobs = store.list_jobs()
                    with OpportunityStore(path) as opportunities:
                        for job, _ in jobs:
                            value = evaluate_opportunity(job, profile, location=config["location"],
                                                         work_modes=tuple(config["work_modes"]),
                                                         minimum_score=config["minimum_score"])
                            opportunities.save_assessment(job.stable_key, value)
                    self._json(200, {"state": "completed", "evaluated": len(jobs)})
                except Exception as exc:
                    self._json(409, {"error": f"Não foi possível carregar o perfil validado ou avaliar vagas ({type(exc).__name__}): {str(exc)[:160]}"})
                return
            if opportunity_match:
                key, action = opportunity_match.groups()
                operation = None
                try:
                    with self._store() as store:
                        pair = store.get(key)
                    if pair is None:
                        self._json(404, {"error": "opportunity not found"})
                        return
                    with OpportunityStore(path) as opportunities:
                        if action == "state":
                            body = self._read_json_body()
                            if body.get("status") not in STATUSES:
                                raise ValueError("invalid opportunity status")
                            value = opportunities.set_state(key, body["status"], body.get("note", ""))
                        elif action == "review":
                            body = self._read_json_body(4096)
                            review_action = body.get("action")
                            draft = opportunities.drafts().get(key)
                            if not draft:
                                raise ValueError("prepare this opportunity before requesting approval")
                            current_profile = workspace.profile_for_matching()
                            profile_revision = getattr(current_profile, "revision_id", None)
                            if profile_revision != draft.get("profile_revision"):
                                raise ValueError("profile changed; regenerate the package before approval")
                            job_digest = pair[0].evidence.content_sha256
                            if review_action == "request" and set(body) == {"action"}:
                                value = opportunities.request_review(key, profile_revision, job_digest)
                            elif review_action in {"approve", "revoke"} and set(body) == {"action", "version"}:
                                review = opportunities.reviews().get(key)
                                if review is None or review["job_digest"] != job_digest:
                                    raise ValueError("listing changed; request a fresh review")
                                value = opportunities.decide_review(key, review_action,
                                                                   expected_version=body.get("version"))
                            else:
                                raise ValueError("review action must be request, approve or revoke")
                        elif action == "prepare":
                            profile = self._profile()
                            revision = getattr(profile, "revision_id", None)
                            with HumanTaskStore(path) as tasks:
                                operation = tasks.start_operation(
                                    "application_preparation", message="Preparando rascunho local para revisão.",
                                    checkpoint={"resume_action": "repeat-local-preparation", "stable_key": key,
                                                "job_digest": pair[0].evidence.content_sha256,
                                                "owner_approved": True},
                                    execution_id=uuid.uuid4().hex, source=pair[0].source, job_id=key,
                                    profile_revision=revision)
                            value = prepare_application_draft(pair[0], profile, profile_revision=revision)
                            workspace.save_preparation({"stable_key": key, "job_digest": pair[0].evidence.content_sha256,
                                                        **value})
                            opportunities.save_draft(key, {"state": "preparing", "stable_key": key,
                                                           "profile_revision": revision, "source": pair[0].source,
                                                           "source_job_id": pair[0].source_job_id,
                                                           "url": pair[0].url})
                            opportunities.set_state(key, "preparing")
                            with HumanTaskStore(path) as tasks:
                                tasks.finish_operation(operation["task_id"], result={
                                    "stable_key": key, "job_digest": pair[0].evidence.content_sha256,
                                    "profile_revision": revision, "draft_saved": True})
                        else:
                            body = self._read_json_body()
                            kind, file_format = body.get("kind"), body.get("format")
                            if kind not in {"resume", "letter"} or file_format not in {"pdf", "docx"}:
                                raise ValueError("kind/format must be resume or letter and PDF or DOCX")
                            preparations = workspace.preparations(key)
                            if not preparations:
                                raise ValueError("prepare this opportunity before exporting documents")
                            document_digest = body.get("document_digest")
                            if document_digest is not None:
                                if type(document_digest) is not str:
                                    raise ValueError("ATS export requires the document digest")
                                preparation = next((item for item in reversed(preparations)
                                    if item.get("ats_document_digest") == document_digest), None)
                                profile = workspace.profile_for_matching()
                                review = opportunities.ats_review(key)
                                if (preparation is None or review is None
                                        or review["document_digest"] != document_digest
                                        or preparation.get("profile_revision") != profile.revision_id
                                        or preparation.get("job_digest") != pair[0].evidence.content_sha256):
                                    raise ValueError("ATS version is stale or unavailable; generate it again")
                                artifact_name = f"{kind}_{file_format}"
                                artifact_digest = preparation.get("artifact_digests", {}).get(artifact_name)
                                if not artifact_digest:
                                    raise ValueError("ATS artifact is unavailable")
                                binary = workspace.generated_document(artifact_digest, file_format)
                                workspace.record_export(revision_id=profile.revision_id, kind=f"ats_{kind}",
                                    file_format=file_format, stable_key=key)
                                filename = f"EdgeBot_ATS_{kind}_{document_digest[:12]}.{file_format}"
                                media = ("application/pdf" if file_format == "pdf" else
                                         "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                                self.send_response(200)
                                self.send_header("Content-Type", media)
                                self.send_header("Content-Length", str(len(binary)))
                                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                                self.send_header("X-Content-Type-Options", "nosniff")
                                self.send_header("Cache-Control", "no-store")
                                self.end_headers()
                                self.wfile.write(binary)
                                return
                            preparation = preparations[-1]
                            profile = workspace.profile_for_matching(preparation.get("profile_revision"))
                            if kind == "resume":
                                lines = resume_sections(profile, job=pair[0])
                            else:
                                lines = [("title", f"Carta para {pair[0].title}"),
                                         ("body", preparation["cover_letter"])]
                            binary = render_pdf(lines) if file_format == "pdf" else render_docx(lines)
                            workspace.record_export(revision_id=profile.revision_id, kind=kind,
                                                    file_format=file_format, stable_key=key)
                            filename = f"EdgeBot-{kind}-{profile.revision_id}.{file_format}"
                            media = ("application/pdf" if file_format == "pdf" else
                                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                            self.send_response(200)
                            self.send_header("Content-Type", media)
                            self.send_header("Content-Length", str(len(binary)))
                            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                            self.send_header("X-Content-Type-Options", "nosniff")
                            self.send_header("Cache-Control", "no-store")
                            self.end_headers()
                            self.wfile.write(binary)
                            return
                    self._json(200, value)
                except Exception as exc:
                    if operation is not None:
                        try:
                            with HumanTaskStore(path) as tasks:
                                tasks.finish_operation(operation["task_id"], result={"stable_key": key},
                                                       error_type=type(exc).__name__)
                        except Exception:
                            pass
                    self._json(409, {"error": f"Operação local não concluída ({type(exc).__name__}): {str(exc)[:160]}"})
                return
            if route == "/api/search/cancel":
                with _RUN_LOCK:
                    if _RUN_STATUS["state"] != "running":
                        self._json(409, {"error": "no search is running"})
                        return
                    _CANCEL_EVENT.set()
                self._json(202, {"state": "cancelling", "message": "Cancelamento solicitado."})
                return
            if route != "/api/search":
                self._json(404, {"error": "not found"})
                return
            with _RUN_LOCK:
                if _RUN_STATUS["state"] == "running":
                    self._json(409, {"error": "a search is already running", "state": "running"})
                    return
                try:
                    with self._store() as store:
                        config = _clean_config(store.get_config(CONFIG_KEY) or DEFAULT_CONFIG)
                except Exception as exc:
                    self._json(500, {"error": type(exc).__name__})
                    return
                unavailable_sources = set(config["sources"]) & {"linkedin", "gupy"}
                if unavailable_sources:
                    self._json(409, {"error": "LinkedIn/Gupy ainda não têm provider externo habilitado. Desmarque essas fontes e selecione Remotive ou Ashby."})
                    return
                active_sources = set(config["sources"]) & {"remotive", "ashby"}
                if len(active_sources) != 1:
                    self._json(409, {"error": "Selecione uma fonte disponível por busca: Remotive ou Ashby."})
                    return
                selected_source = next(iter(active_sources))
                if selected_source == "remotive" and "remote" not in config["work_modes"]:
                    self._json(409, {"error": "Remotive oferece vagas remotas; marque a modalidade Remoto."})
                    return
                operation_config = {key: config[key] for key in
                                    ("role", "keywords", "sources", "location", "work_modes",
                                     "minimum_score", "ashby_board")}
                with HumanTaskStore(path) as tasks:
                    operation = tasks.start_operation(
                        "job_discovery", message="Busca pública de vagas em andamento.",
                        checkpoint={"resume_action": "repeat-public-discovery", "config": operation_config,
                                    "owner_approved": True},
                        execution_id=uuid.uuid4().hex, source=selected_source)
                _CANCEL_EVENT.clear()
                _RUN_STATUS.update(state="running", message="Consultando API pública Remotive…", error=None,
                                   source=selected_source, found_count=0, new_count=0, updated_at=None,
                                   operation_id=operation["task_id"])

                def worker():
                    global _RUN_THREAD
                    try:
                        from experimental.mvp.task_executor import ExecutionCancelled, ExecutionRoute, RouteFailure, TaskExecutionRouter

                        def api_route():
                            try:
                                if search_service is _run_configured_search:
                                    return search_service(path, config, _CANCEL_EVENT, workspace)
                                return search_service(path, config, _CANCEL_EVENT)
                            except Exception as exc:
                                if _CANCEL_EVENT.is_set():
                                    raise ExecutionCancelled() from None
                                from experimental.mvp.remotive_provider import RemotiveTimeoutError, RemotiveUnavailableError
                                from experimental.mvp.ashby_provider import AshbyUnavailableError
                                if isinstance(exc, (RemotiveTimeoutError, RemotiveUnavailableError,
                                                    AshbyUnavailableError)):
                                    raise RouteFailure("temporarily_unavailable", retryable=True) from None
                                raise

                        def navigation_route():
                            if navigation_search_service is None:
                                raise RouteFailure("unsupported_operation", retryable=True)
                            try:
                                return navigation_search_service(path, config, _CANCEL_EVENT)
                            except Exception:
                                if _CANCEL_EVENT.is_set():
                                    raise ExecutionCancelled() from None
                                raise

                        def gui_route(reason):
                            if gui_fallback_factory is None:
                                raise RouteFailure("unsupported_operation", retryable=False)
                            def register_session(task_id, session):
                                with _GUI_SESSION_LOCK:
                                    if session is None:
                                        _GUI_SESSIONS.pop(task_id, None)
                                    else:
                                        _GUI_SESSIONS[task_id] = session
                            try:
                                return gui_fallback_factory(path, operation, config, reason, register_session)
                            except Exception:
                                if _CANCEL_EVENT.is_set():
                                    raise ExecutionCancelled() from None
                                raise

                        def request_human(reason):
                            with HumanTaskStore(path) as tasks:
                                tasks.create("unexpected_question",
                                    message=f"Busca pausada para intervenção humana (motivo: {reason}).",
                                    checkpoint={"operation_ref": operation["task_id"],
                                                "resume_action": "manual_route_reconciliation",
                                                "reason_category": reason},
                                    execution_id=uuid.uuid4().hex, source=selected_source)
                                tasks.record_event(operation["task_id"], "human_intervention_requested",
                                                   {"reason_category": reason})
                            return {"intervention_required": True, "reason": reason}

                        try:
                            gui_compatible = bool(gui_fallback_factory is not None
                                and gui_compatibility is not None
                                and gui_compatibility(operation, config))
                        except Exception:
                            gui_compatible = False
                        try:
                            gui_prohibited = bool(gui_prohibition_check(operation, config)) \
                                if gui_prohibition_check is not None else False
                        except Exception:
                            gui_prohibited = True
                        route_result = TaskExecutionRouter().execute(api=api_route,
                            navigation=navigation_route if navigation_search_service is not None else None,
                            gui_fallback=gui_route if gui_fallback_factory is not None else None,
                            human_intervention=request_human, authorized=True,
                            gui_compatible=gui_compatible, prohibited=gui_prohibited)
                        if _CANCEL_EVENT.is_set():
                            raise ExecutionCancelled()
                        if route_result.route is ExecutionRoute.HUMAN:
                            with HumanTaskStore(path) as tasks:
                                tasks.finish_operation(operation["task_id"],
                                    result={"route": route_result.route.value,
                                            "reason_category": route_result.reason,
                                            "attempts": list(route_result.attempts)},
                                    error_type="intervention_required")
                            with _RUN_LOCK:
                                _RUN_STATUS.update(state="waiting_for_human",
                                    message=f"Busca pausada para intervenção humana ({route_result.reason}).",
                                    error="intervention_required", route=route_result.route.value,
                                    reason=route_result.reason, updated_at=datetime.now(timezone.utc).isoformat())
                            return
                        result = route_result.value
                        if type(result) is not dict or type(result.get("found_count")) is not int or type(result.get("new_count")) is not int:
                            raise RuntimeError("selected route returned an invalid discovery result")
                        already = max(0, result["found_count"] - result["new_count"])
                        with _RUN_LOCK:
                            _RUN_STATUS.update(state="completed",
                                message=(f"{selected_source}: {result['found_count']} encontradas, {result['new_count']} novas; "
                                         f"{already} repetidas/já no catálogo, deduplicadas por fonte e ID."),
                                error=None, route=route_result.route.value, reason=route_result.reason,
                                **{key: value for key, value in result.items()
                                   if key not in {"route", "reason", "state"}})
                        with HumanTaskStore(path) as tasks:
                            tasks.finish_operation(operation["task_id"], result={
                                "source": selected_source, "found_count": result["found_count"],
                                "new_count": result["new_count"], "route": route_result.route.value,
                                "fallback_reason": route_result.reason if route_result.route is ExecutionRoute.GUI_FALLBACK else None})
                    except Exception as exc:
                        cancelled = _CANCEL_EVENT.is_set()
                        state = "cancelled" if cancelled else "failed"
                        message = "Busca cancelada." if cancelled else f"Busca falhou ({type(exc).__name__}): {str(exc)[:220]}"
                        with _RUN_LOCK:
                            _RUN_STATUS.update(state=state, message=message, error=type(exc).__name__,
                                               updated_at=datetime.now(timezone.utc).isoformat())
                        with HumanTaskStore(path) as tasks:
                            tasks.finish_operation(operation["task_id"],
                                result={"source": selected_source, "retryable": not cancelled},
                                error_type=type(exc).__name__)
                    finally:
                        with _RUN_LOCK:
                            if _RUN_THREAD is threading.current_thread():
                                _RUN_THREAD = None

                _RUN_THREAD = threading.Thread(target=worker, name=f"edgebot-{selected_source}-search", daemon=True)
                _RUN_THREAD.start()
            self._json(202, {"state": "running", "source": selected_source,
                             "operation_id": operation["task_id"], "message": "Busca iniciada."})

        def log_message(self, _format, *_args):
            pass

    return Handler


def serve(host: str = "127.0.0.1", port: int = 8765, catalog_path: str | os.PathLike[str] = DEFAULT_CATALOG,
          *, no_auth: bool = False):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if host not in {"127.0.0.1", "::1", "localhost"} and not (address and address in ipaddress.ip_network("100.64.0.0/10")):
        raise ValueError("bind must be loopback or an explicit Tailscale CGNAT address (100.64.0.0/10)")
    if type(port) is not int or not 0 <= port <= 65_535:
        raise ValueError("porta deve estar entre 0 e 65535")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        try:
            configured = any(address == ipaddress.ip_address(local)
                             for local, _prefix in _local_interface_addresses())
        except Exception:
            configured = False
        if not configured:
            raise ValueError("Tailscale bind address is not configured on this computer")
    pairing_code = None
    Path(catalog_path).parent.mkdir(parents=True, exist_ok=True)
    if not no_auth:
        with closing(sqlite3.connect(Path(catalog_path))) as auth_db:
            auth = LocalOwnerAuth(auth_db)
            if not auth.initialized():
                pairing_code = secrets.token_urlsafe(9)
                auth.install_pairing(pairing_code)
    chrome_session = ChromeSessionManager()
    remote_browser = RemoteBrowserController(chrome_session)
    try:
        server = ThreadingHTTPServer((host, port), make_handler(
            catalog_path, chrome_session_factory=lambda: chrome_session,
            remote_browser_factory=lambda: remote_browser, pairing_code=pairing_code,
            no_auth=no_auth))
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise RuntimeError(f"Não foi possível iniciar o EdgeBot na porta {port}: {type(exc).__name__}. "
                           "Verifique se outra instância está aberta e se os arquivos locais estão acessíveis.") from exc
    print(f"EdgeBot local: http://{host}:{server.server_port}/")
    if no_auth:
        print("Atenção: painel aberto, sem senha nem token. "
              "Qualquer dispositivo com acesso a este endereço pode controlar o navegador. Use --auth para exigir senha.")
    if pairing_code:
        print(f"Código de pareamento inicial (uso único): {pairing_code}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Encerrando o EdgeBot…")
    finally:
        global _RUN_THREAD
        with _RUN_LOCK:
            if _RUN_STATUS["state"] == "running":
                _CANCEL_EVENT.set()
            active = _RUN_THREAD
        server.server_close()
        if active is not None:
            active.join(timeout=20)
            if active.is_alive():
                print("Busca ainda estava encerrando ao fechar a janela.", file=sys.stderr)
        remote_browser.close()
        try:
            chrome_session.close()
        except ChromeSessionError as exc:
            print(f"Chrome EdgeBot ainda não confirmou fechamento limpo: {exc}", file=sys.stderr)


def _reset_owner_password_locally(catalog_path: str | os.PathLike[str], password: str) -> None:
    """Reset only owner-auth rows in an existing catalog; preserve all app data."""
    catalog = Path(catalog_path)
    if not catalog.is_file():
        raise ValueError("catálogo existente não encontrado; recuperação cancelada")
    with closing(sqlite3.connect(catalog, timeout=5)) as db:
        with db:
            LocalOwnerAuth(db).reset_password_locally(password)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the EdgeBot authenticated local/private catalog UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--reset-owner-password", action="store_true",
                        help="redefinir a senha do proprietário localmente; invalida todas as sessões")
    parser.add_argument("--auth", action="store_true",
                        help="exigir a senha do proprietário no painel (padrão: sem senha em loopback)")
    parser.add_argument("--no-auth", action="store_true",
                        help="não pedir senha também fora do loopback (tailnet); use com atenção")
    args = parser.parse_args()
    if args.reset_owner_password:
        import getpass
        try:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise ValueError("abra o EdgeBot em um terminal interativo para redefinir a senha com segurança")
            if input("A redefinição invalida todas as sessões do painel. Para continuar, digite RESET: ").strip() != "RESET":
                raise ValueError("recuperação cancelada")
            password = getpass.getpass("Nova senha (mínimo 12 caracteres): ")
            confirmation = getpass.getpass("Repita a nova senha: ")
            if password != confirmation:
                raise ValueError("as senhas não coincidem; nenhuma alteração foi feita")
            _reset_owner_password_locally(args.catalog, password)
        except (EOFError, OSError, PermissionError, ValueError, sqlite3.Error) as exc:
            print(f"Redefinição não concluída: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        print("Senha redefinida. Todas as sessões anteriores foram invalidadas.")
        raise SystemExit(0)
    try:
        no_auth = not args.auth
        if no_auth and args.host not in {"127.0.0.1", "::1", "localhost"} and not args.no_auth:
            # Keep the owner password when the panel is reachable from the
            # tailnet, unless open access was explicitly requested.
            no_auth = False
        serve(args.host, args.port, args.catalog, no_auth=no_auth)
    except (RuntimeError, ValueError) as exc:
        print(f"EdgeBot não iniciou: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

# EdgeBot — Catálogo de Ferramentas e Funcionalidades (`functions.md`)

> **Fonte viva de capacidades do EdgeBot.**  
> Sempre que o EdgeBot receber novas funcionalidades, ferramentas MCP, rotas HTTP, comandos da extensão Chrome ou comandos CLI, atualize este arquivo. A skill `edgebot` consulta este documento para listar capacidades e operar a ferramenta sob demanda.

**Workspace:** `.` (raiz do repositório EdgeBot)  
**Interpretador Python:** `.venv\Scripts\python.exe`  
**Catálogo SQLite padrão:** `data\edgebot-jobs.sqlite3`

---

## 1. Interfaces e Pontos de Entrada (CLI)

| Funcionalidade | Comando | Descrição |
|---|---|---|
| Iniciar painel web local | `.venv\Scripts\python.exe edgebot_web.py` (ou `iniciar_edgebot.bat`) | Inicia a interface web e API REST em `http://127.0.0.1:8765`. Aceita `--host`, `--port` e `--catalog <caminho>`. |
| Acesso via rede privada (Tailscale) | `.venv\Scripts\python.exe edgebot_web.py --host <IP_TAILSCALE> --port 8765` | Expõe o painel apenas em IP local da faixa CGNAT `100.64.0.0/10` (exige senha já configurada via loopback). |
| Redefinir senha do proprietário | `.venv\Scripts\python.exe edgebot_web.py --reset-owner-password` | Redefine a senha do painel localmente pelo terminal (invalida sessões ativas, preserva catálogo e checkpoints). |
| Iniciar servidor MCP (stdio) | `.venv\Scripts\python.exe -m experimental.mvp.mcp_server --catalog "<CAMINHO_ABSOLUTO>\data\edgebot-jobs.sqlite3"` | Expõe as **55 ferramentas MCP** (`EdgeBot Employability`) via `stdio` para agentes como Codex CLI e Gemini CLI, incluindo as 20 ferramentas da extensão Chrome (`edgebot_ext_*`). Exige que `--catalog` seja caminho absoluto em um diretório existente (ou omita `--catalog` após o diretório `data/` existir). Variáveis opcionais da bridge: `EDGEBOT_EXTENSION_HOST`, `EDGEBOT_EXTENSION_PORT` (padrão `8766`), `EDGEBOT_EXTENSION_POLL_TIMEOUT` (padrão `20`) e `EDGEBOT_EXTENSION_WAIT_SECONDS` (padrão `10`). |
| Iniciar Extension Bridge (HTTP long-poll) | `.venv\Scripts\python.exe -m experimental.mvp.extension_bridge` | Sobe a ponte HTTP local em `http://127.0.0.1:8766` para comunicação com a extensão Chrome MV3 (`chrome_extension/`). A extensão inicia cada troca: consulta a ponte (`/poll`) e devolve o resultado (`/response`). |

---

## 2. Ferramentas MCP (`experimental/mvp/mcp_server.py`)

Servidor `FastMCP("EdgeBot Employability")` em `experimental/mvp/mcp_server.py`.

### 2.1 Perfil, Preferências e Respostas Confirmadas
| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_profile_get` | *(nenhum)* | Retorna o perfil profissional local e apenas os campos explicitamente confirmados (valores não confirmados são omitidos). |
| `edgebot_search_preferences` | *(nenhum)* | Consulta as preferências de busca salvas no catálogo (cargo, palavras-chave, fontes, localização, modalidades, board Ashby, score mínimo). |
| `edgebot_answers_list` | `context` | Lista somente respostas profissionais confirmadas e os contextos permitidos para reutilização. |
| `edgebot_answer_confirm` | `question, category, answer, evidence, contexts, profile_revision` | Propõe uma resposta para confirmação humana no painel (só vira reutilizável após aprovação explícita). |

### 2.2 Descoberta de Vagas, Pesquisa e Tarefas
| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_search_start` | `sources, role, keywords, location, work_modes, ashby_board, minimum_score, target_count` | Inicia busca persistente nas APIs públicas **Remotive** e/ou **Ashby** com checkpoint recuperável. |
| `edgebot_browser_discover` | `source, port, minimum_score, allowed_origins` | Lê vagas públicas abertas na aba Chrome gerenciada pelo proprietário (LinkedIn, Gupy, Catho), calcula compatibilidade e salva no catálogo. Não autentica nem envia candidaturas. |
| `edgebot_company_research` | `role, skills, batch_size, offset, location` | Pesquisa um lote de até 10 empresas distintas em mecanismo público como pistas para verificação. |
| `edgebot_task_get` | `task_id` | Consulta estado e resultado persistentes de uma tarefa EdgeBot. |
| `edgebot_task_list` | `include_terminal` | Lista tarefas recentes, incluindo buscas e checkpoints recuperáveis. |
| `edgebot_task_cancel` | `task_id` | Cancela uma busca ativa e registra o estado no checkpoint persistente. |
| `edgebot_task_resume` | `task_id` | Retoma uma busca interrompida usando o checkpoint existente (não repete tarefas terminais). |

### 2.3 Oportunidades, Compatibilidade e Documentos ATS
| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_opportunities_list` | `limit, eligible_only` | Lista oportunidades persistidas no catálogo com estado de compatibilidade, ATS e revisão. |
| `edgebot_opportunity_get` | `stable_key` | Retorna descrição completa e evidências registradas de uma oportunidade específica. |
| `edgebot_compatibility_analyze` | `stable_key` | Recalcula compatibilidade usando apenas fatos confirmados do perfil e explica requisitos atendidos, ausentes ou desconhecidos. |
| `edgebot_ats_analyze` | `stable_key` | Extrai sinais de requisitos e palavras-chave da vaga e classifica cada um frente ao perfil confirmado. |
| `edgebot_ats_prepare` | `stable_key, selected_fields` | Gera currículo ATS e carta para revisão (fica pendente até aprovação humana do digest exato). |
| `edgebot_ats_export` | `document_digest, file_format, kind` | Exporta PDF ou DOCX da versão ATS gerada para o diretório local protegido do workspace. |
| `edgebot_ats_review_request` | `stable_key, document_digest` | Solicita revisão humana no painel autenticado para o documento ATS exato (a LLM não aprova em nome do proprietário). |
| `edgebot_ats_review` | `stable_key` | Consulta o estado de revisão humana do digest ATS exato. |

### 2.4 Inspeção de Navegador e Login Assistido pelo Celular (`AUTH-REMOTE`)
| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_browser_inspect` | `port, capture_screenshot` | Inspeciona a página e campos visíveis da aba CDP escolhida (screenshot opcional em base64 em memória). Não lê valores de campos nem habilita submissão. |
| `edgebot_auth_remote_start` | `login_url, bind_address, task_id, resume_task_id, allowed_origins, port, ttl_seconds` | Inicia login assistido temporário pelo celular espelhando uma aba do Chrome existente (padrão 10 min, vinculada a IP LAN/Tailscale). |
| `edgebot_auth_remote_status` | `task_id` | Consulta checkpoint e estado do acesso temporário de login pelo celular. |
| `edgebot_auth_remote_cancel` | `task_id` | Encerra imediatamente a porta temporária e cancela o checkpoint de autenticação sem fechar o Chrome. |

### 2.5 Candidatura Assistida (Com Checkpoints e Autorização Explícita)
| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_application_prepare` | `stable_key, document_digest` | Cria rascunho e checkpoint persistente de candidatura após aprovação do currículo ATS exato (nenhum envio é feito). |
| `edgebot_application_inspect` | `run_id, port, capture_screenshot, auth_bind_address` | Abre/inspeciona a vaga na sessão Chrome existente, lista campos sem ler valores e cria checkpoint (aciona `AUTH-REMOTE` se detectar login). |
| `edgebot_application_fill` | `run_id, actions, port` | Preenche apenas dados confirmados do perfil ou respostas aprovadas (`text`, `select`, `checkbox`). Recusa valores sensíveis e respostas livres. |
| `edgebot_application_attach_resume` | `run_id, selector, file_format, port` | Anexa PDF/DOCX gerado para a vaga somente após aprovação do digest ATS exato. |
| `edgebot_application_advance` | `run_id, selector, port` | Avança uma etapa com botão não-submit, registra checkpoint e retorna a nova estrutura do formulário. |
| `edgebot_application_visual_action` | `run_id, actions, fallback_reason, port` | Aciona `GUI-FALLBACK-001` (cliques, rolagem, teclas e texto validado) quando HTML/CDP não consegue operar um controle; bloqueia botões de envio. |
| `edgebot_application_review` | `run_id, port, capture_screenshot` | Apresenta estado final, campos obrigatórios, documentos e digest imutável para revisão do proprietário. |
| `edgebot_application_authorize_send` | `run_id, review_digest` | Solicita aprovação única no painel vinculada à vaga, currículo e respostas do digest final. |
| `edgebot_application_submit` | `run_id, submit_selector, port` | Executa envio único mediante autorização explícita válida; resultado sem evidência permanece desconhecido e não é reenviado automaticamente. |
| `edgebot_application_status` | `run_id` | Consulta o checkpoint persistente de uma candidatura assistida sem repetir ações. |
| `edgebot_application_resume` | `run_id, port` | Retoma uma candidatura pelo checkpoint, reinspeciona o Chrome e evita repetir ações ambíguas. |
| `edgebot_submission_status` | `stable_key, run_id` | Consulta resultado registrado de envio (sem confirmação, permanece desconhecido). |

### 2.6 Controle Direto do Navegador via Extensão Chrome (`edgebot_ext_*`)
Inicia automaticamente a ponte HTTP local (`http://127.0.0.1:8766` por padrão) em segundo plano. A ferramenta enfileira o comando e a extensão Chrome MV3 o busca quando seu service worker acorda (`/poll`), sem precisar estar "preparada" antes da chamada e eliminando a necessidade de abrir uma instância separada com porta CDP.

| Ferramenta | Parâmetros | Descrição |
|---|---|---|
| `edgebot_ext_status` | `wait_seconds` | Inicia a ponte HTTP da extensão (se necessário) e retorna `running`, `host`, `port`, `is_connected` e `connected_clients` (aguarda conexão até `wait_seconds` se informado). |
| `edgebot_ext_stop` | *(nenhum)* | Encerra a ponte local da extensão Chrome. |
| `edgebot_ext_list_tabs` | *(nenhum)* | Lista todas as abas abertas no navegador conectado via extensão Chrome. |
| `edgebot_ext_get_active_tab` | *(nenhum)* | Retorna informações da aba ativa atual. |
| `edgebot_ext_open_tab` | `url, active` | Abre uma nova aba no navegador. |
| `edgebot_ext_close_tab` | `tab_id` | Fecha a aba especificada (ou a aba ativa). |
| `edgebot_ext_activate_tab` | `tab_id` | Ativa/foca uma aba específica pelo `tab_id`. |
| `edgebot_ext_navigate` | `url, tab_id` | Navega a aba especificada (ou ativa) para a URL informada. |
| `edgebot_ext_reload_tab` | `tab_id, bypass_cache` | Recarrega a aba especificada (ou ativa). |
| `edgebot_ext_go_back` | `tab_id` | Volta uma página no histórico da aba. |
| `edgebot_ext_go_forward` | `tab_id` | Avança uma página no histórico da aba. |
| `edgebot_ext_capture_screenshot` | `tab_id, fmt` | Captura screenshot da aba visível (`png` ou `jpeg`). |
| `edgebot_ext_get_page_info` | `tab_id` | Retorna metadados da página atual (URL, título, etc.). |
| `edgebot_ext_get_dom` | `selector, tab_id, all_elements, include_html, limit` | Lê elementos, texto ou HTML do DOM a partir de um seletor CSS. |
| `edgebot_ext_click` | `selector, tab_id` | Clica em um elemento da página pelo seletor CSS. |
| `edgebot_ext_fill` | `selector, value, tab_id` | Preenche um campo de entrada pelo seletor CSS. |
| `edgebot_ext_select_option` | `selector, value, tab_id` | Seleciona uma opção em um `<select>` pelo seletor CSS. |
| `edgebot_ext_scroll` | `x, y, selector, tab_id` | Rola a página ou um container específico. |
| `edgebot_ext_wait_for_selector` | `selector, timeout_ms, tab_id` | Aguarda um elemento aparecer no DOM até o timeout. |
| `edgebot_ext_evaluate` | `script, tab_id, world` | Executa JavaScript no contexto da página (`MAIN` ou `ISOLATED`). |

---

## 3. Painel Web e API HTTP Local (`edgebot_web.py`)

Servidor loopback-only por padrão (`http://127.0.0.1:8765`) com validação de Host/Origin. Desde o padrão atual, o painel abre **sem senha e sem token CSRF** em loopback; `--auth` reativa a sessão `HttpOnly` + header `X-CSRF-Token`, e binds na tailnet exigem `--no-auth` explícito para ficar abertos.

### Autenticação e Sessão
- `GET /api/auth/status` — Estado de inicialização/autenticação do proprietário.
- `POST /api/auth/setup` — Criação da senha inicial usando código de pareamento único (15 min).
- `POST /api/auth/login` / `POST /api/auth/logout` / `POST /api/auth/revoke-all` — Login, logout e revogação global de sessões.
- `GET /api/auth/callback` — Callback de fluxos OAuth simulados.

### Preferências, Busca e Catálogo
- `GET /api/config` / `PUT /api/config` — Consulta e salva preferências de busca.
- `POST /api/search` / `POST /api/search/cancel` — Inicia ou cancela busca pública (Remotive/Ashby).
- `GET /api/status` — Estado da busca em andamento.
- `GET /api/jobs` / `GET /api/jobs/<stable_key>` — Lista vagas ou retorna detalhes de uma vaga.
- `GET /api/history` — Histórico de buscas e eventos.
- `POST /api/matching/recalculate` — Recalcula compatibilidade com o perfil validado.

### Perfil Profissional e Documentos
- `GET /api/profile` — Retorna estado do perfil, campos confirmados/pendentes e histórico de revisões.
- `POST /api/profile/import` — Importa currículo em PDF textual (até 500 KB) como sugestão.
- `POST /api/profile/save` — Salva revisão confirmada no workspace criptografado (DPAPI no Windows).
- `POST /api/profile/preview` / `POST /api/profile/export` — Pré-visualiza ou exporta currículo (PDF/DOCX).
- `GET /api/preparations` — Lista preparações e exportações realizadas.
- `GET /api/opportunities/<stable_key>/preparation` — Consulta preparação de uma vaga.
- `POST /api/opportunities/<stable_key>/(state|prepare|export|review)` — Atualiza estado da oportunidade, prepara rascunho, exporta documento ou gerencia revisão.

### Sessão Chrome, Operações e Intervenções Humanas
- `GET /api/chrome/session` — Estado do Chrome persistente do EdgeBot.
- `POST /api/chrome/session/open` / `POST /api/chrome/session/close` — Abre ou fecha o Chrome com perfil dedicado (`%LOCALAPPDATA%\Edgebot\ChromeProfile`, CDP em `127.0.0.1`).
- `GET /api/chrome/remote/tabs` / `GET /api/chrome/remote/screen` — Lista abas abertas e captura imagem ao vivo da aba selecionada no Chrome do EdgeBot (acesso autenticado no painel, ideal via Tailscale).
- `POST /api/chrome/remote/open` / `POST /api/chrome/remote/tabs/(select|open|close)` / `POST /api/chrome/remote/navigate` / `POST /api/chrome/remote/action` — Abre o Chrome remoto (opcionalmente focando/abrindo uma URL), gerencia abas, navega e envia cliques, rolagem, digitação e teclas diretamente para o navegador do servidor.
- `GET /api/operations` — Lista tarefas de descoberta, preparação e operações GUI.
- `POST /api/operations/<id>/recover` / `POST /api/operations/<id>/cancel` — Retoma ou cancela operações persistentes.
- `GET /api/human/tasks` / `POST /api/human/tasks` — Lista ou cria checkpoints de intervenção humana.
- `POST /api/human/tasks/<id>/(approve|decision|cancel|authorization|remote-login-complete)` — Aprova, decide revisão ATS (`approve`/`reject`/`request_revision`), cancela, inicia fluxo OAuth/device simulado ou confirma a conclusão do login remoto feito pelo painel.
- `GET /api/auth/flows/<id>` / `GET /api/auth/flows/<id>/audit` / `POST /api/auth/flows/<id>/revoke` — Consulta, audita ou revoga fluxos de autorização simulados.

---

## 4. Extensão Chrome e Ponte HTTP (`chrome_extension/` + `experimental/mvp/extension_bridge.py`)

Permite controlar diretamente o navegador Chrome/Edge do usuário via extensão Manifest V3 (*EdgeBot Local Bridge*). A extensão é quem inicia cada troca: ela faz long-poll em `http://127.0.0.1:8766/poll`, executa o comando e devolve em `/response` (`ExtensionBridgeServer`). Não há token obrigatório por padrão.

### Métodos de Controle (`ExtensionBridgeServer`)
| Comando / Método | Parâmetros | Descrição |
|---|---|---|
| `list_tabs()` | *(nenhum)* | Lista todas as abas abertas no navegador. |
| `get_active_tab()` | *(nenhum)* | Retorna informações da aba ativa atual. |
| `open_tab(url, active)` | `url="about:blank", active=True` | Abre uma nova aba. |
| `close_tab(tab_id)` | `tab_id=None` | Fecha a aba especificada (ou ativa). |
| `activate_tab(tab_id)` | `tab_id` | Ativa/foca uma aba específica. |
| `navigate(url, tab_id)` | `url, tab_id=None` | Navega a aba para a URL informada. |
| `reload_tab(tab_id, bypass_cache)` | `tab_id=None, bypass_cache=False` | Recarrega a aba. |
| `go_back(tab_id)` / `go_forward(tab_id)` | `tab_id=None` | Volta ou avança no histórico da aba. |
| `capture_screenshot(tab_id, fmt)` | `tab_id=None, fmt="png"` | Captura screenshot da aba visível. |
| `get_page_info(tab_id)` | `tab_id=None` | Retorna metadados básicos da página atual (URL, título, etc.). |
| `get_dom(selector, tab_id, all_elements, include_html, limit)` | `selector="body", ...` | Lê texto/estrutura/HTML de elementos do DOM. |
| `click(selector, tab_id)` | `selector, tab_id=None` | Clica em um elemento pelo seletor CSS. |
| `fill(selector, value, tab_id)` | `selector, value, tab_id=None` | Preenche um campo de texto/input pelo seletor CSS. |
| `select_option(selector, value, tab_id)` | `selector, value, tab_id=None` | Seleciona uma opção em um `<select>`. |
| `scroll(x, y, selector, tab_id)` | `x=0, y=0, selector=None, tab_id=None` | Rola a página ou um container específico. |
| `wait_for_selector(selector, timeout_ms, tab_id)` | `selector, timeout_ms=10000, tab_id=None` | Aguarda um elemento aparecer no DOM até o timeout. |
| `evaluate(script, tab_id, world)` | `script, tab_id=None, world="MAIN"` | Executa JavaScript no contexto da página. |

---

## 5. Regras de Segurança e Limites Operacionais

1. **Sem envio automático não autorizado**: Nenhuma candidatura é submetida sem revisão humana e autorização explícita vinculada ao digest exato.
2. **Apenas fatos confirmados**: Matching, preenchimento de formulários e geração de PDF/DOCX usam exclusivamente dados confirmados do perfil ou respostas aprovadas.
3. **Sem contorno de proteções**: CAPTCHA, MFA, login e bloqueios de plataforma exigem intervenção humana (via Chrome persistente ou `AUTH-REMOTE`). O EdgeBot não coleta nem exporta senhas, cookies ou códigos MFA.
4. **Superfície suportada exclusiva**: Opere apenas pelas interfaces oficiais deste repositório (`edgebot_web.py`, servidor MCP `experimental.mvp.mcp_server` e ponte da extensão `chrome_extension/`). Não execute scripts experimentais antigos ou não integrados ao fluxo de checkpoints.

---

## 6. Como Atualizar Este Arquivo

Sempre que uma nova funcionalidade for adicionada ou alterada no EdgeBot:
1. Adicione/atualize a entrada correspondente na seção adequada deste arquivo (`functions.md`) com nome, parâmetros e breve descrição.
2. Mantenha os comandos CLI e caminhos de arquivos sincronizados com o código real.
3. Não remova as regras de segurança da Seção 5 sem revisão explícita do proprietário.

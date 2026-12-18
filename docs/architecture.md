# Arquitetura do EdgeBot

O **EdgeBot** é organizado como um pacote Python autônomo (`src/edgebot/`) com três interfaces principais — **Painel Web**, **Servidor MCP** e **Extensão Chrome MV3** — operando sobre um catálogo SQLite local e um workspace de perfil.

## Visão Geral dos Módulos

```mermaid
flowchart LR
    CLI["CLI Unificada (edgebot.cli)"] --> WEB["Painel Web & API REST (edgebot.web)"]
    CLI --> MCP["Servidor MCP stdio (edgebot.mcp_server)"]
    CLI --> BRG["Ponte HTTP MV3 (edgebot.extension_bridge)"]

    WEB --> CORE["Descoberta, Matching ATS & Tarefas"]
    MCP --> CORE
    MCP --> BRG

    CORE --> CAT["Catálogo SQLite (edgebot.job_discovery / opportunity_store)"]
    CORE --> PROF["Perfil & Documentos (edgebot.profile_workspace / profile_engine)"]
    CORE --> CDP["Chrome Persistente / CDP (edgebot.chrome_session / edgebot.browser)"]
    BRG <-->|"/poll e /response"| EXT["Extensão Chrome MV3 (chrome_extension/)"]
```

## Módulos Principais (`src/edgebot/`)

| Módulo | Responsabilidade |
|---|---|
| `cli.py` / `__main__.py` | Ponto de entrada unificado (`edgebot web`, `edgebot mcp`, `edgebot bridge`) |
| `web.py` | Servidor HTTP local, painel HTML, API REST, autenticação opcional (`--auth`) e controle remoto de navegador |
| `mcp_server.py` | Servidor `FastMCP("EdgeBot Employability")` via `stdio` com 55 ferramentas |
| `extension_bridge.py` | Servidor HTTP *long-poll* (`127.0.0.1:8766`) consumido pela extensão `chrome_extension/` |
| `profile_engine.py` / `profile_compat.py` / `profile_workspace.py` | Ingestão de currículo PDF textual, validação Pydantic v2, revisão confirmada e exportação PDF/DOCX |
| `job_discovery.py` / `remotive_provider.py` / `ashby_provider.py` | Coleta e normalização de vagas (Remotive, Ashby e leitura de abas Chrome) |
| `intelligent_matching.py` / `opportunity_store.py` | Cálculo explicável de compatibilidade por fatos confirmados e gestão de oportunidades |
| `human_tasks.py` / `human_authorization.py` | Checkpoints persistentes e aprovações por *digest* SHA-256 |
| `application_assist.py` / `application_flow.py` | Fluxo assistido de candidatura com revisão humana obrigatória antes de qualquer envio |
| `chrome_session.py` / `remote_browser.py` / `auth_remote.py` / `gui_interaction.py` / `task_executor.py` | Gerenciamento de perfil Chrome dedicado, espelhamento remoto via Tailscale e contingência GUI |
| `browser/` | Contratos e adaptador WebSocket para Chrome DevTools Protocol (CDP) em loopback |

## Regras Operacionais do Fluxo Assistido

1. **Aprovação explícita antes de envio:** Nenhuma submissão externa ocorre sem revisão humana vinculada ao *digest* SHA-256 exato dos documentos e respostas.
2. **Apenas fatos confirmados:** O matching e o preenchimento utilizam exclusivamente campos marcados como confirmados pelo usuário.
3. **Sem contorno de barreiras:** Login, CAPTCHA e MFA pausam o fluxo em checkpoint recuperável para intervenção humana no navegador.

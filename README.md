# EdgeBot — Ferramenta Local de Empregabilidade, Servidor MCP e Extensão Chrome

[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Tests CI](https://img.shields.io/github/actions/workflow/status/91wallace/edgebot/tests.yml?branch=main&style=for-the-badge&label=CI%20Tests)](https://github.com/91wallace/edgebot/actions/workflows/tests.yml)
[![MCP Server](https://img.shields.io/badge/MCP%20Server-55%20Tools-6E56CF?style=for-the-badge&logo=modelcontextprotocol&logoColor=white)](functions.md#2-ferramentas-mcp-edgebotmcp_server)
[![Chrome Extension](https://img.shields.io/badge/Chrome%20Extension-Manifest%20V3-4285F4?style=for-the-badge&logo=googlechrome&logoColor=white)](chrome_extension/manifest.json)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/91wallace/edgebot?style=for-the-badge)](https://github.com/91wallace/edgebot/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/91wallace/edgebot?style=for-the-badge)](https://github.com/91wallace/edgebot/commits/main)

**EdgeBot** é uma ferramenta Python local para **descoberta de vagas** (*job discovery*), **análise de compatibilidade explicável**, **otimização de currículo ATS** (*ATS resume builder*) e **automação supervisionada de navegador** (*human-in-the-loop*).

Com instalação padrão via `pyproject.toml` e CLI unificada (`edgebot`), o projeto reúne um **Painel Web Local**, um **Servidor MCP** (*Model Context Protocol*) com **55 ferramentas** para agentes de IA (Codex CLI, Gemini CLI, Claude Desktop e Cursor) e uma **Extensão Chrome Manifest V3** (*EdgeBot Local Bridge*), além de acesso remoto pelo celular via **Tailscale**.

---

## Sumário

- [Principais Recursos](#principais-recursos)
- [Arquitetura](#arquitetura)
- [Pré-requisitos](#pré-requisitos)
- [Instalação](#instalação)
- [Como Executar e Usar](#como-executar-e-usar)
  - [1. Painel Web Local (`edgebot web`)](#1-painel-web-local-edgebot-web)
  - [2. Acesso pelo Celular via Tailscale](#2-acesso-pelo-celular-via-tailscale)
  - [3. Servidor MCP (`edgebot mcp` — 55 Ferramentas)](#3-servidor-mcp-edgebot-mcp--55-ferramentas)
  - [4. Extensão Chrome MV3 (`edgebot bridge`)](#4-extensão-chrome-mv3-edgebot-bridge)
- [Estrutura do Projeto](#estrutura-do-projeto)
- [Testes e Validação](#testes-e-validação)
- [Regras Operacionais e Segurança](#regras-operacionais-e-segurança)
- [Perguntas Frequentes (FAQ)](#perguntas-frequentes-faq)
- [Documentação e Licença](#documentação-e-licença)

---

## Principais Recursos

- **Descoberta de Vagas em Fontes Públicas e Abas Abertas:** Consulta direta às APIs públicas da **Remotive** e quadros públicos **Ashby** (`jobs.ashbyhq.com/<slug>`), além de leitura assistida de vagas abertas no Chrome gerenciado pelo usuário (**LinkedIn**, **Gupy** e **Catho**) com deduplicação no SQLite.
- **Matching Explicável Baseado em Fatos Confirmados:** Extrai sugestões de um currículo PDF textual (até 500 KB), mas só calcula compatibilidade e preenche formulários usando campos explicitamente marcados com **Confirmo** — zero invenção de dados do candidato.
- **Currículo ATS e Carta de Apresentação (PDF e DOCX):** Analisa palavras-chave da vaga, gera currículo ATS e carta direcionados, exibe prévia e exporta em **PDF** e **DOCX** vinculados a um **digest SHA-256** imutável para revisão humana.
- **Servidor MCP com 55 Ferramentas (`FastMCP`):** Integra-se via `stdio` a clientes compatíveis com o **Model Context Protocol** para gerenciar perfil, buscar vagas, avaliar compatibilidade, gerar documentos ATS, inspecionar DOM e operar o navegador com checkpoints persistentes.
- **Extensão Chrome Manifest V3 (*EdgeBot Local Bridge*):** Ponte HTTP *long-poll* em `127.0.0.1:8766` para ler abas, navegar, capturar screenshots, consultar DOM, clicar, preencher campos e executar scripts no navegador já aberto — sem precisar iniciar um Chrome separado com porta CDP exposta.
- **Acesso Móvel via Tailscale e Login Assistido (`AUTH-REMOTE`):** Opere o painel pelo celular na sua rede privada Tailscale (`100.64.0.0/10`), com controle remoto visual de abas e retomada segura após autenticação manual ou MFA.
- **Checkpoints Recuperáveis (*Human-in-the-Loop*):** Buscas, preparações e etapas assistidas criam checkpoints persistentes em SQLite para retomada segura sem repetir ações ambíguas.

---

## Arquitetura

```mermaid
flowchart LR
    U["Usuário / Celular (Navegador ou Tailscale 100.64.0.0/10)"] -->|"HTTP Loopback / Auth"| W["Painel Web (edgebot web :8765)"]
    A["Agente de IA (Codex CLI / Gemini CLI / Claude / Cursor)"] -->|"MCP stdio (55 tools)"| M["Servidor MCP (edgebot mcp)"]

    W --> C["Núcleo EdgeBot (src/edgebot/)"]
    M --> C

    C --> DB["Catálogo SQLite (data/edgebot-jobs.sqlite3) + Workspace"]
    C -->|"HTTPS Feeds Públicos"| P["Remotive API & Ashby Public Boards"]
    C -->|"CDP Loopback (127.0.0.1)"| CH["Chrome Persistente Dedicado"]
    M -->|"HTTP Long-Poll (127.0.0.1:8766)"| B["Extension Bridge (edgebot bridge)"]
    B <-->|"/poll e /response"| EXT["Extensão Chrome MV3 (chrome_extension/)"]
```

---

## Pré-requisitos

| Componente | Requisito | Obrigatório? | Finalidade |
|---|---|---|---|
| **Python** | **3.13 ou superior** | Sim | Execução da CLI `edgebot`, painel web, servidor MCP, ponte HTTP e testes |
| **Git** | Qualquer versão recente | Sim | Clonagem e atualização do repositório |
| **Google Chrome / Chromium / Edge** | Versão moderna com suporte MV3 | Opcional | Necessário para Chrome Persistente (CDP), login assistido (`AUTH-REMOTE`) e extensão MV3 |
| **Cliente MCP** | Codex CLI, Gemini CLI, Claude Desktop ou Cursor | Opcional | Necessário apenas se você quiser operar o EdgeBot via agente de IA |
| **Tailscale** (+ extra `[tailscale]` no Linux/macOS) | Cliente conectado à sua tailnet | Opcional | Necessário apenas para acessar o painel ou concluir logins pelo celular |

---

## Instalação

### 1. Clonar o repositório

```bash
git clone https://github.com/91wallace/edgebot.git
cd edgebot
```

### 2. Início Rápido no Windows (Automático)

No Windows (com **Python 3.13+** via launcher `py` ou `python` no `PATH`), execute:

```cmd
iniciar_edgebot.bat
```

Na primeira execução, o `iniciar_edgebot.bat` cria `.venv`, instala o pacote (`pip install -e .`) e inicia o painel web em `http://127.0.0.1:8765`.

### 3. Instalação Manual (Windows PowerShell)

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e .
```

### 4. Instalação Manual (Linux / macOS)

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e .
```

> Para suporte a bind Tailscale no Linux/macOS (enumeração de interfaces via `psutil`), instale com o extra opcional:
> ```bash
> pip install -e ".[tailscale]"
> ```

---

## Como Executar e Usar

### 1. Painel Web Local (`edgebot web`)

Com o ambiente virtual ativado (ou usando `.venv\Scripts\edgebot.exe` / `.venv/bin/edgebot`):

```bash
edgebot web
```

*(Alternativas equivalentes: `edgebot-web` ou `python -m edgebot web`.)*

Acesse **`http://127.0.0.1:8765`** no navegador. Ao iniciar pela primeira vez, o painel cria automaticamente o diretório `data/` e o catálogo `data/edgebot-jobs.sqlite3`.

#### Opções da linha de comando (`edgebot web`)

| Flag | Padrão | Descrição |
|---|---|---|
| `--host` | `127.0.0.1` | Endereço de bind. Aceita loopback (`127.0.0.1`, `::1`, `localhost`) ou IP Tailscale (`100.64.0.0/10`) |
| `--port` | `8765` | Porta TCP do painel web local |
| `--catalog` | `data/edgebot-jobs.sqlite3` | Caminho para o banco SQLite do catálogo de vagas, preferências e checkpoints |
| `--auth` | Desativado em loopback | Exige senha do proprietário, sessão `HttpOnly` (8 horas) e proteção `X-CSRF-Token` |
| `--no-auth` | Desativado fora do loopback | Desativa autenticação mesmo em binds Tailscale (use somente em rede estritamente confiável) |
| `--reset-owner-password` | `False` | Redefine a senha do proprietário interativamente no terminal e invalida sessões ativas |

#### Fluxo diário recomendado no Painel Web

1. **Importe e valide seu perfil profissional:** Em **Perfil profissional**, envie um currículo em PDF textual (até **500 KB**). Revise os campos extraídos, marque **Confirmo** somente nos fatos verdadeiros e clique em **Salvar revisão confirmada**.
2. **Configure suas preferências de busca:** Informe cargo desejado, palavras-chave, localização, modalidade (Remoto / Híbrido / Presencial) e pontuação mínima.
3. **Busque vagas reais:** Selecione **Remotive (API pública)** e/ou **Ashby (quadro público)** informando o *slug* da empresa (trecho após `jobs.ashbyhq.com/`) e clique em **Buscar vagas**.
4. **Avalie compatibilidade com transparência:** Clique em **Avaliar com perfil validado** para calcular a pontuação e visualizar os critérios atendidos, ausentes ou desconhecidos.
5. **Prepare documentos ATS:** Abra uma vaga e clique em **Preparar candidatura** para gerar destaques, currículo direcionado e carta de apresentação localmente.
6. **Revise e exporte:** Pré-visualize ou baixe os arquivos em **PDF** ou **DOCX**. Nenhuma candidatura é enviada automaticamente sem autorização explícita do proprietário.

---

### 2. Acesso pelo Celular via Tailscale

O EdgeBot rejeita binds em endereços públicos ou `0.0.0.0`. Para operar o painel pelo celular na sua rede **Tailscale**:

1. **No Linux/macOS**, garanta a instalação com `pip install -e ".[tailscale]"`. No Windows, a API nativa já enumera os adaptadores locais sem dependências extras.
2. Se desejar configurar a senha do proprietário (ativada automaticamente fora do loopback, salvo se usar `--no-auth`), inicie primeiro localmente com `edgebot web --auth` e cadastre a senha em `127.0.0.1`.
3. Descubra o IP Tailscale do computador (faixa CGNAT `100.64.0.0/10`) e inicie o servidor apontando para ele:

```bash
edgebot web --host 100.x.y.z --port 8765
```

4. No celular conectado à mesma tailnet, acesse `http://100.x.y.z:8765`.
5. Você também pode abrir e operar abas do Chrome do servidor pelo modal **Navegador remoto** ou concluir checkpoints de `AUTH-REMOTE` (login/MFA) sem expor a porta CDP.

---

### 3. Servidor MCP (`edgebot mcp` — 55 Ferramentas)

O servidor `FastMCP("EdgeBot Employability")` expõe **55 ferramentas** via transporte `stdio`.

> **Importante sobre `--catalog`:** A flag `--catalog` no servidor MCP exige **caminho absoluto** apontando para um diretório já existente e arquivo chamado `edgebot-jobs.sqlite3`. Caso ainda não tenha iniciado o painel web, crie a pasta `data/` antes.

#### Executar manualmente

```powershell
# Windows (PowerShell, na raiz do workspace)
New-Item -ItemType Directory -Force data | Out-Null
edgebot mcp --catalog "$PWD\data\edgebot-jobs.sqlite3"
```

```bash
# Linux / macOS (na raiz do workspace)
mkdir -p data
edgebot mcp --catalog "$PWD/data/edgebot-jobs.sqlite3"
```

#### Exemplo de configuração em clientes MCP (Claude Desktop, Cursor, Codex CLI, Gemini CLI)

```json
{
  "mcpServers": {
    "edgebot": {
      "command": "C:\\caminho\\absoluto\\para\\edgebot\\.venv\\Scripts\\edgebot-mcp.exe",
      "args": [
        "--catalog",
        "C:\\caminho\\absoluto\\para\\edgebot\\data\\edgebot-jobs.sqlite3"
      ],
      "env": {
        "EDGEBOT_EXTENSION_HOST": "127.0.0.1",
        "EDGEBOT_EXTENSION_PORT": "8766",
        "EDGEBOT_EXTENSION_POLL_TIMEOUT": "20",
        "EDGEBOT_EXTENSION_WAIT_SECONDS": "10"
      }
    }
  }
}
```

*(No Linux/macOS, use `/caminho/absoluto/para/edgebot/.venv/bin/edgebot-mcp` e `/caminho/absoluto/para/edgebot/data/edgebot-jobs.sqlite3`.)*

#### Variáveis de ambiente opcionais

| Variável | Padrão | Descrição |
|---|---|---|
| `EDGEBOT_EXTENSION_HOST` | `127.0.0.1` | Host local da ponte HTTP da extensão Chrome |
| `EDGEBOT_EXTENSION_PORT` | `8766` | Porta da ponte HTTP da extensão Chrome |
| `EDGEBOT_EXTENSION_POLL_TIMEOUT` | `20` | Timeout (segundos) de cada ciclo `/poll` da extensão |
| `EDGEBOT_EXTENSION_WAIT_SECONDS` | `10` | Tempo de espera para conexão inicial em `edgebot_ext_status` |
| `EDGEBOT_CDP_PORT` | `9222` | Porta CDP loopback padrão para inspeção/navegação no Chrome persistente |
| `EDGEBOT_AUTH_REMOTE_BIND` | — | Endereço LAN/Tailscale padrão para sessões temporárias `AUTH-REMOTE` |

#### Categorias das 55 Ferramentas MCP

| Categoria | Qtd. | Exemplos de Ferramentas | Finalidade |
|---|---|---|---|
| **Perfil e Respostas** | 4 | `edgebot_profile_get`, `edgebot_search_preferences`, `edgebot_answers_list`, `edgebot_answer_confirm` | Ler fatos confirmados do perfil e propor respostas para aprovação humana |
| **Descoberta e Tarefas** | 7 | `edgebot_search_start`, `edgebot_browser_discover`, `edgebot_company_research`, `edgebot_task_resume` | Buscar vagas (Remotive/Ashby/abas abertas) e gerenciar checkpoints |
| **Oportunidades e ATS** | 8 | `edgebot_opportunities_list`, `edgebot_compatibility_analyze`, `edgebot_ats_prepare`, `edgebot_ats_export` | Analisar aderência, gerar currículo/carta ATS e exportar PDF/DOCX |
| **Navegador e `AUTH-REMOTE`** | 4 | `edgebot_browser_inspect`, `edgebot_auth_remote_start`, `edgebot_auth_remote_status`, `edgebot_auth_remote_cancel` | Inspecionar página CDP e espelhar login/MFA pelo celular |
| **Candidatura Assistida** | 12 | `edgebot_application_prepare`, `edgebot_application_fill`, `edgebot_application_authorize_send`, `edgebot_application_submit` | Preencher formulários com dados validados sob aprovação por digest |
| **Extensão Chrome (`edgebot_ext_*`)** | 20 | `edgebot_ext_status`, `edgebot_ext_list_tabs`, `edgebot_ext_get_dom`, `edgebot_ext_click`, `edgebot_ext_evaluate` | Controlar abas e DOM diretamente no Chrome aberto do usuário |

> Consulte o catálogo completo com todos os parâmetros em [`functions.md`](functions.md).

---

### 4. Extensão Chrome MV3 (`edgebot bridge`)

A extensão permite que o EdgeBot e agentes MCP interajam com o navegador Chrome/Edge sem abrir uma instância separada com `--remote-debugging-port`.

> [!WARNING]
> **Superfície de segurança da extensão:** A extensão solicita `host_permissions: ["<all_urls>"]` e escuta comandos em `http://127.0.0.1:8766/poll` sem token obrigatório por padrão (incluindo execução de JavaScript via `evaluate`). Instale-a preferencialmente em um perfil Chrome dedicado/isolado e mantenha a extensão **Pausada** pelo popup fora das sessões ativas. Veja [`SECURITY.md`](SECURITY.md).

1. Abra **`chrome://extensions`** (ou `edge://extensions`) no navegador.
2. Ative o **Modo do desenvolvedor** (*Developer mode*).
3. Clique em **Carregar sem compactação** (*Load unpacked*) e selecione a pasta [`chrome_extension/`](chrome_extension).
4. Ao chamar qualquer ferramenta `edgebot_ext_*` pelo servidor MCP, a ponte HTTP em `http://127.0.0.1:8766` sobe automaticamente em segundo plano e a extensão busca comandos via `/poll` e devolve respostas em `/response`.

Para iniciar apenas a ponte HTTP de forma isolada:

```bash
edgebot bridge
```

---

## Estrutura do Projeto

```text
edgebot/
├── .github/workflows/tests.yml # Pipeline de CI (Ubuntu & Windows, Python 3.13)
├── pyproject.toml              # Metadados do pacote e console scripts (edgebot, edgebot-web, edgebot-mcp, edgebot-bridge)
├── requirements.txt            # Dependências unificadas
├── iniciar_edgebot.bat         # Inicializador automático no Windows (.venv + pip install -e . + painel)
├── functions.md                # Catálogo das 55 ferramentas MCP, rotas HTTP e métodos da bridge
├── SECURITY.md                 # Política de segurança e limites conhecidos
├── src/
│   └── edgebot/                # Pacote principal da ferramenta
│       ├── cli.py              # CLI unificada (web, mcp, bridge)
│       ├── web.py              # Servidor web local, painel HTML e API REST
│       ├── mcp_server.py       # Servidor MCP stdio (55 ferramentas)
│       ├── extension_bridge.py # Ponte HTTP long-poll para extensão Chrome MV3
│       ├── profile_engine.py   # Ingestão de currículo PDF, validações Pydantic v2 e respostas
│       ├── profile_workspace.py# Workspace de revisões, prévia e exportação PDF/DOCX
│       ├── job_discovery.py    # Normalização e catálogo SQLite (Remotive, Ashby, Chrome)
│       ├── intelligent_matching.py # Score explicável por fatos confirmados
│       ├── application_flow.py / application_assist.py # Fluxo de candidatura assistida
│       ├── chrome_session.py / remote_browser.py / auth_remote.py # Sessão Chrome e acesso remoto
│       └── browser/            # Contratos e adaptador WebSocket Chrome/CDP
├── chrome_extension/           # Extensão Chrome Manifest V3 (EdgeBot Local Bridge)
├── tests/                      # Suíte de testes unitários, fixtures HTML e scripts de integração
├── docs/architecture.md        # Visão arquitetural e responsabilidades dos módulos
└── .agents/skills/edgebot/     # Definição de skill para agentes compatíveis
```

---

## Testes e Validação

Todas as suítes automatizadas utilizam *fixtures* sintéticas isoladas e diretórios temporários, sem modificar dados reais nem depender de credenciais externas.

### Executar a suíte completa (Windows, Linux e macOS)

Com o pacote instalado via `pip install -e .`:

```bash
python -B -m unittest discover -s tests -p "test_*.py"
```

*(Caso ainda não tenha instalado com `pip install -e .`, defina `PYTHONPATH=src` antes de rodar o comando.)*

Para executar apenas os testes determinísticos sem dependência de Chrome local (mesmo conjunto do CI em [`.github/workflows/tests.yml`](.github/workflows/tests.yml)):

```bash
python -B -m unittest \
  tests.test_auth_flow tests.test_application_flow tests.test_profile_registry \
  tests.test_reference_properties tests.test_durable_store tests.test_platform_pipeline \
  tests.test_mock_browser tests.test_chrome_cdp_protocol tests.test_gupy_provider \
  tests.test_job_discovery tests.test_human_authorization tests.test_intelligent_matching \
  tests.test_local_auth tests.test_human_tasks tests.test_ashby_provider \
  tests.test_remotive_provider tests.test_extension_bridge tests.test_remote_browser \
  tests.test_mcp_server tests.test_auth_auto_policy tests.test_gui_interaction \
  tests.test_task_executor tests.test_profile_compat
```

---

## Regras Operacionais e Segurança

- **Sem Envio Automático Não Autorizado:** O EdgeBot nunca envia candidaturas por conta própria. Qualquer submissão assistida exige revisão humana e aprovação explícita vinculada ao **digest SHA-256** exato dos documentos e respostas.
- **Somente Fatos Confirmados:** A análise de compatibilidade, o preenchimento de formulários e a geração de PDF/DOCX ignoram qualquer informação não confirmada pelo usuário.
- **Respeito a Barreiras de Autenticação e Anti-Bot:** O EdgeBot **não** contorna login, CAPTCHA, Cloudflare Turnstile ou MFA, e não coleta ou exporta senhas, cookies ou códigos OTP. Quando uma barreira aparece, a tarefa pausa em checkpoint recuperável para intervenção humana no Chrome persistente ou via `AUTH-REMOTE`.
- **Armazenamento e Rede:** No Windows, o workspace de perfil usa DPAPI por usuário; no Linux/macOS utiliza permissões `0600`. O painel web aceita apenas loopback (use `--auth` em máquinas compartilhadas) ou endereços Tailscale (`100.64.0.0/10`, autenticados por padrão). Consulte [`SECURITY.md`](SECURITY.md).

---

## Perguntas Frequentes (FAQ)

### O EdgeBot envia candidaturas automaticamente em massa?
**Não.** O foco do EdgeBot é descoberta de vagas, análise explicável de compatibilidade, preparação de currículo ATS e candidatura assistida passo a passo com revisão humana obrigatória por digest SHA-256 antes de qualquer envio.

### Quais plataformas de vagas funcionam sem login?
As APIs públicas da **Remotive** e os quadros públicos da **Ashby** funcionam diretamente pelo painel web e pelo servidor MCP sem credenciais. Para **LinkedIn**, **Gupy** e **Catho**, você pode navegar manualmente no navegador e usar a leitura de abas abertas (`edgebot_browser_discover`) ou o controle via extensão Chrome (`edgebot_ext_*`).

### Preciso abrir o Chrome com `--remote-debugging-port` para usar com IA?
Não necessariamente. A extensão **EdgeBot Local Bridge** (`chrome_extension/`) conecta o navegador via ponte HTTP local (`127.0.0.1:8766`) às 20 ferramentas `edgebot_ext_*` do servidor MCP.

### O EdgeBot funciona no Linux e no macOS?
Sim. Para fazer bind do painel web em um IP **Tailscale** no Linux/macOS, instale o extra opcional com `pip install -e ".[tailscale]"`.

### Como redefinir a senha do painel web se eu esquecer?
No computador onde o EdgeBot está hospedado, interrompa o servidor e execute `edgebot web --reset-owner-password` (informando `--catalog` se usar um banco diferente do padrão).

---

## Documentação e Licença

- [`functions.md`](functions.md) — Referência das 55 ferramentas MCP, rotas HTTP, subcomandos CLI e métodos da extensão Chrome
- [`docs/architecture.md`](docs/architecture.md) — Arquitetura dos módulos em `src/edgebot/`
- [`SECURITY.md`](SECURITY.md) — Limites conhecidos e recomendações operacionais
- [`LICENSE`](LICENSE) — Distribuído sob a licença **MIT**

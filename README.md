# EdgeBot — Plataforma Local-First de Empregabilidade com IA, Servidor MCP e Extensão Chrome

[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Tests CI](https://img.shields.io/github/actions/workflow/status/91wallace/edgebot/tests.yml?branch=main&style=for-the-badge&label=CI%20Tests)](https://github.com/91wallace/edgebot/actions/workflows/tests.yml)
[![MCP Server](https://img.shields.io/badge/MCP%20Server-55%20Tools-6E56CF?style=for-the-badge&logo=modelcontextprotocol&logoColor=white)](functions.md#2-ferramentas-mcp-experimentalmvpmcp_serverpy)
[![Chrome Extension](https://img.shields.io/badge/Chrome%20Extension-Manifest%20V3-4285F4?style=for-the-badge&logo=googlechrome&logoColor=white)](chrome_extension/manifest.json)
[![Storage](https://img.shields.io/badge/Storage-Local%20SQLite%20%C2%B7%20Windows%20DPAPI-16794C?style=for-the-badge&logo=sqlite&logoColor=white)](SECURITY.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/91wallace/edgebot?style=for-the-badge)](https://github.com/91wallace/edgebot/stargazers)
[![GitHub last commit](https://img.shields.io/github/last-commit/91wallace/edgebot?style=for-the-badge)](https://github.com/91wallace/edgebot/commits/main)

**EdgeBot** é uma plataforma **local-first** de empregabilidade assistida por inteligência artificial para **descoberta de vagas** (*job discovery*), **análise de compatibilidade explicável**, **otimização de currículo ATS** (*ATS resume builder*) e **automação supervisionada de navegador** (*human-in-the-loop*).

Projetado para rodar localmente com catálogo **SQLite** e proteção por usuário (**DPAPI** no Windows; permissões `0600` em Linux/macOS), o EdgeBot reúne um **Painel Web Local**, um **Servidor MCP** (*Model Context Protocol*) com **55 ferramentas** para agentes de IA (Codex CLI, Gemini CLI, Claude Desktop e Cursor) e uma **Extensão Chrome Manifest V3** (*EdgeBot Local Bridge*), além de acesso remoto privado via **Tailscale**.

---

## Sumário

- [Principais Recursos](#principais-recursos)
- [Arquitetura do Sistema](#arquitetura-do-sistema)
- [Pré-requisitos](#pré-requisitos)
- [Instalação](#instalação)
- [Como Executar e Usar](#como-executar-e-usar)
  - [1. Painel Web Local](#1-painel-web-local)
  - [2. Acesso pelo Celular via Tailscale](#2-acesso-pelo-celular-via-tailscale)
  - [3. Servidor MCP (55 Ferramentas para Agentes de IA)](#3-servidor-mcp-55-ferramentas-para-agentes-de-ia)
  - [4. Extensão Chrome MV3 (EdgeBot Local Bridge)](#4-extensão-chrome-mv3-edgebot-local-bridge)
- [Estrutura do Projeto](#estrutura-do-projeto)
- [Testes e Validação](#testes-e-validação)
- [Segurança, Privacidade e Limites Operacionais](#segurança-privacidade-e-limites-operacionais)
- [Perguntas Frequentes (FAQ)](#perguntas-frequentes-faq)
- [Documentação Técnica e Licença](#documentação-técnica-e-licença)

---

## Principais Recursos

- **Descoberta de Vagas em Fontes Públicas e Abas Abertas:** Consulta direta às APIs públicas da **Remotive** e quadros públicos **Ashby** (`jobs.ashbyhq.com/<slug>`), além de leitura assistida de vagas abertas no Chrome gerenciado pelo proprietário (**LinkedIn**, **Gupy** e **Catho**) com deduplicação automática no SQLite.
- **Matching Explicável Baseado em Fatos Confirmados:** Extrai sugestões de um currículo PDF textual (até 500 KB), mas só calcula compatibilidade e preenche formulários usando campos explicitamente marcados com **Confirmo** — zero alucinação ou invenção de dados do candidato.
- **Currículo ATS e Carta de Apresentação (PDF e DOCX):** Analisa palavras-chave da vaga, gera currículo ATS e carta direcionados, exibe prévia e exporta em **PDF** e **DOCX** vinculados a um **digest SHA-256** imutável para revisão humana.
- **Servidor MCP com 55 Ferramentas (`FastMCP`):** Integra-se via `stdio` a clientes compatíveis com o **Model Context Protocol** para gerenciar perfil, buscar vagas, avaliar compatibilidade, gerar documentos ATS, inspecionar DOM e operar o navegador com checkpoints persistentes.
- **Extensão Chrome Manifest V3 (*EdgeBot Local Bridge*):** Ponte HTTP *long-poll* em `127.0.0.1:8766` para ler abas, navegar, capturar screenshots, consultar DOM, clicar, preencher campos e executar scripts no navegador já aberto — sem precisar iniciar um Chrome separado com porta CDP exposta.
- **Acesso Móvel via Tailscale e Login Assistido (`AUTH-REMOTE`):** Opere o painel pelo celular na sua rede privada Tailscale (`100.64.0.0/10`), com controle remoto visual de abas e retomada segura após autenticação manual ou MFA.
- **Arquitetura *Human-in-the-Loop* com Checkpoints Recuperáveis:** Toda busca, preparação ou etapa assistida cria checkpoints persistentes sem segredos em SQLite. Se o processo fechar, a tarefa retoma de onde parou sem reenviar ações ambíguas.

---

## Arquitetura do Sistema

```mermaid
flowchart LR
    U["Usuário / Celular (Navegador ou Tailscale 100.64.0.0/10)"] -->|"HTTP Loopback / Auth"| W["Painel Web & API REST (edgebot_web.py :8765)"]
    A["Agente de IA (Codex CLI / Gemini CLI / Claude / Cursor)"] -->|"MCP stdio (55 tools)"| M["Servidor MCP (experimental.mvp.mcp_server)"]

    W --> C["Núcleo EdgeBot (experimental/mvp & experimental/m2)"]
    M --> C

    C --> DB["Catálogo Local SQLite (data/edgebot-jobs.sqlite3) + Workspace Local"]
    C -->|"HTTPS Feeds Públicos"| P["Remotive API & Ashby Public Boards"]
    C -->|"CDP Loopback (127.0.0.1)"| CH["Chrome Persistente Dedicado"]
    M -->|"HTTP Long-Poll (127.0.0.1:8766)"| B["Extension Bridge (experimental.mvp.extension_bridge)"]
    B <-->|"/poll e /response"| EXT["Extensão Chrome MV3 (chrome_extension/)"]
```

---

## Pré-requisitos

| Componente | Requisito | Obrigatório? | Finalidade |
|---|---|---|---|
| **Python** | **3.13 ou superior** | Sim | Execução do painel web, servidor MCP, ponte HTTP e suíte de testes |
| **Git** | Qualquer versão recente | Sim | Clonagem e atualização do repositório |
| **Google Chrome / Chromium / Edge** | Versão moderna com suporte MV3 | Opcional | Necessário para Chrome Persistente (CDP), login assistido (`AUTH-REMOTE`) e extensão MV3 |
| **Cliente MCP** | Codex CLI, Gemini CLI, Claude Desktop ou Cursor | Opcional | Necessário apenas se você quiser operar o EdgeBot via agente de IA |
| **Tailscale** (+ `psutil` no Linux/macOS) | Cliente conectado à sua tailnet | Opcional | Necessário apenas para acessar o painel ou concluir logins pelo celular |

---

## Instalação

### 1. Clonar o repositório

```bash
git clone https://github.com/91wallace/edgebot.git
cd edgebot
```

### 2. Início Rápido no Windows (Automático)

No Windows (com **Python 3.13+** via launcher `py` ou `python` no `PATH`), basta executar o script de inicialização:

```cmd
iniciar_edgebot.bat
```

Na primeira execução, o `iniciar_edgebot.bat` cria automaticamente o ambiente virtual `.venv`, instala todas as dependências de `requirements.txt` e inicia o painel web em `http://127.0.0.1:8765`.

### 3. Instalação Manual (Windows PowerShell)

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 4. Instalação Manual (Linux / macOS)

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

> **Instalação modular (opcional):** Caso queira instalar apenas um subsistema, o repositório também mantém os arquivos de pinagem separados:
> - `requirements-m1.txt` (`pydantic`, `pypdf` — núcleo de perfil e painel web)
> - `requirements-cdp.txt` (`websockets` — adaptador Chrome/CDP)
> - `requirements-mcp.txt` (`mcp` — servidor MCP `stdio`)

---

## Como Executar e Usar

### 1. Painel Web Local

Inicie o servidor web local (loopback) a partir da raiz do projeto:

```powershell
# Windows
.venv\Scripts\python.exe edgebot_web.py

# Linux / macOS
.venv/bin/python edgebot_web.py
```

Acesse **`http://127.0.0.1:8765`** no navegador. Ao iniciar pela primeira vez, o painel cria automaticamente o diretório `data/` e o catálogo `data/edgebot-jobs.sqlite3`.

#### Opções da linha de comando (`edgebot_web.py`)

| Flag | Padrão | Descrição |
|---|---|---|
| `--host` | `127.0.0.1` | Endereço de bind. Aceita loopback (`127.0.0.1`, `::1`, `localhost`) ou IP privado Tailscale (`100.64.0.0/10`) |
| `--port` | `8765` | Porta TCP do painel web local |
| `--catalog` | `data/edgebot-jobs.sqlite3` | Caminho para o banco SQLite do catálogo de vagas, preferências e checkpoints |
| `--auth` | Desativado em loopback | Exige senha do proprietário, sessão `HttpOnly` (8 horas) e proteção `X-CSRF-Token` |
| `--no-auth` | Desativado fora do loopback | Desativa autenticação mesmo em binds Tailscale (use somente em rede estritamente confiável) |
| `--reset-owner-password` | `False` | Redefine a senha do proprietário interativamente no terminal e invalida todas as sessões ativas |

> **Nota sobre autenticação:** Por padrão, o painel abre **sem senha e sem CSRF em loopback (`127.0.0.1`)** para agilidade local. Ao usar `--auth`, o terminal exibe um código de pareamento de uso único (válido por 15 minutos) na primeira inicialização para você cadastrar sua senha no navegador.

#### Fluxo diário recomendado no Painel Web

1. **Importe e valide seu perfil profissional:** Em **Perfil profissional**, envie um currículo em PDF textual (até **500 KB**). Revise os campos extraídos, marque **Confirmo** somente nos fatos verdadeiros e clique em **Salvar revisão confirmada**.
2. **Configure suas preferências de busca:** Informe cargo desejado, palavras-chave, localização, modalidade (Remoto / Híbrido / Presencial) e pontuação mínima.
3. **Busque vagas reais:** Selecione **Remotive (API pública)** e/ou **Ashby (quadro público)** informando o *slug* da empresa (trecho após `jobs.ashbyhq.com/`) e clique em **Buscar vagas**.
4. **Avalie compatibilidade com transparência:** Clique em **Avaliar com perfil validado** para calcular a pontuação e visualizar os critérios atendidos, ausentes ou desconhecidos.
5. **Prepare documentos ATS:** Abra uma vaga e clique em **Preparar candidatura** para gerar destaques, currículo direcionado e carta de apresentação localmente.
6. **Revise e exporte:** Pré-visualize ou baixe os arquivos em **PDF** ou **DOCX**. Nenhuma candidatura é enviada automaticamente sem revisão e autorização explícita do proprietário.

---

### 2. Acesso pelo Celular via Tailscale

O EdgeBot rejeita binds em endereços públicos ou `0.0.0.0`. Para operar o painel pelo celular na sua rede privada **Tailscale**:

1. **No Linux/macOS**, instale o pacote adicional `psutil` para enumeração das interfaces de rede locais (`pip install psutil`). No Windows, a API nativa `iphlpapi` já enumera os adaptadores sem dependências extras.
2. Se desejar configurar a senha do proprietário (exigida automaticamente fora do loopback, salvo se usar `--no-auth`), inicie primeiro localmente com `.venv\Scripts\python.exe edgebot_web.py --auth` e cadastre a senha pelo navegador em `127.0.0.1`.
3. Descubra o IP Tailscale do computador (faixa CGNAT `100.64.0.0/10`) e inicie o servidor apontando para ele:

```powershell
# Windows
.venv\Scripts\python.exe edgebot_web.py --host 100.x.y.z --port 8765

# Linux / macOS (requer psutil)
.venv/bin/python edgebot_web.py --host 100.x.y.z --port 8765
```

4. No celular conectado à mesma tailnet, acesse `http://100.x.y.z:8765`.
5. Você também pode abrir e operar abas do Chrome do servidor diretamente pelo modal **Navegador remoto** ou concluir checkpoints de `AUTH-REMOTE` (login/MFA) sem expor a porta CDP.

---

### 3. Servidor MCP (55 Ferramentas para Agentes de IA)

O servidor `FastMCP("EdgeBot Employability")` expõe **55 ferramentas** via transporte `stdio`.

> **Importante sobre `--catalog`:** A flag `--catalog` no servidor MCP exige **caminho absoluto** apontando para um diretório já existente e arquivo chamado `edgebot-jobs.sqlite3`. Caso ainda não tenha iniciado o painel web, crie a pasta `data/` antes (ou inicie `edgebot_web.py` uma vez).

#### Executar manualmente

```powershell
# Windows (PowerShell, na raiz do projeto)
New-Item -ItemType Directory -Force data | Out-Null
.venv\Scripts\python.exe -m experimental.mvp.mcp_server --catalog "$PWD\data\edgebot-jobs.sqlite3"
```

```bash
# Linux / macOS (na raiz do projeto)
mkdir -p data
.venv/bin/python -m experimental.mvp.mcp_server --catalog "$PWD/data/edgebot-jobs.sqlite3"
```

#### Exemplo de configuração em clientes MCP (Claude Desktop, Cursor, Codex CLI, Gemini CLI)

```json
{
  "mcpServers": {
    "edgebot": {
      "command": "C:\\caminho\\absoluto\\para\\edgebot\\.venv\\Scripts\\python.exe",
      "args": [
        "-m",
        "experimental.mvp.mcp_server",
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

*(No Linux/macOS, ajuste `command` para `/caminho/absoluto/para/edgebot/.venv/bin/python` e `--catalog` para `/caminho/absoluto/para/edgebot/data/edgebot-jobs.sqlite3`.)*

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

### 4. Extensão Chrome MV3 (*EdgeBot Local Bridge*)

A extensão permite que o EdgeBot e agentes MCP interajam com o navegador Chrome/Edge sem abrir uma instância separada com `--remote-debugging-port`.

> [!WARNING]
> **Superfície de segurança da extensão:** A extensão solicita `host_permissions: ["<all_urls>"]` e escuta comandos em `http://127.0.0.1:8766/poll` sem token obrigatório por padrão (incluindo execução de JavaScript via `evaluate`). Instale-a **preferencialmente em um perfil Chrome dedicado/isolado** e mantenha a extensão **Pausada** pelo popup fora das sessões ativas. Veja [`SECURITY.md`](SECURITY.md).

1. Abra **`chrome://extensions`** (ou `edge://extensions`) no navegador.
2. Ative o **Modo do desenvolvedor** (*Developer mode*).
3. Clique em **Carregar sem compactação** (*Load unpacked*) e selecione a pasta [`chrome_extension/`](chrome_extension).
4. Ao chamar qualquer ferramenta `edgebot_ext_*` pelo servidor MCP, a ponte HTTP em `http://127.0.0.1:8766` sobe automaticamente em segundo plano e a extensão passa a buscar comandos via `/poll` e devolver respostas em `/response`.

Para iniciar apenas a ponte HTTP de forma isolada:

```powershell
.venv\Scripts\python.exe -m experimental.mvp.extension_bridge
```

---

## Estrutura do Projeto

```text
edgebot/
├── .github/workflows/tests.yml # Pipeline de CI (Ubuntu & Windows, Python 3.13)
├── edgebot_web.py              # Servidor web local, painel HTML e API REST
├── candidate_profile.py        # Motor de ingestão de perfil, validações Pydantic v2 e respostas
├── functions.md                # Catálogo completo das 55 ferramentas MCP, rotas HTTP e bridge
├── SECURITY.md                 # Política de segurança, modelo de proteção e limites conhecidos
├── iniciar_edgebot.bat         # Inicializador automático no Windows (.venv + dependências + painel)
├── requirements.txt            # Agregador completo de dependências
├── requirements-m1.txt         # Dependências principais (pydantic, pypdf)
├── requirements-cdp.txt        # Dependência WebSocket para Chrome/CDP (websockets)
├── requirements-mcp.txt        # Dependência do servidor MCP stdio (mcp)
├── chrome_extension/           # Extensão Chrome Manifest V3 (EdgeBot Local Bridge)
│   ├── manifest.json
│   ├── background.js
│   ├── popup.html
│   ├── popup.css
│   └── popup.js
├── experimental/
│   ├── mvp/                    # Núcleo MVP: MCP server, matching ATS, Chrome session, bridge, auth
│   └── m2/f3/                  # Contratos JobProvider, coordenador e adaptador Chrome/CDP
├── tests/
│   ├── experimental_mvp/       # Suíte de testes unitários, integração local e runner Level E (36 casos)
│   └── experimental_m2/        # Testes de protocolo CDP e runner isolado F3 (14 casos)
├── docs/architecture/m2/       # Documentação arquitetural (arquitetura, requisitos, segurança, escopo e contratos)
└── .agents/skills/edgebot/     # Definição de skill para agentes compatíveis
```

---

## Testes e Validação

Todas as suítes de validação utilizam *fixtures* sintéticas isoladas e diretórios temporários, sem modificar dados reais do usuário nem depender de credenciais externas.

### Suíte isolada Level E (36 casos sintéticos)

> **Nota de ambiente:** O runner `run_mvp_mock_tests.py` é validado exclusivamente para **Windows + CPython 3.13** sem caminhos curtos 8.3 (em Linux, macOS ou runners de CI, execute os módulos diretamente com `python -B -m unittest`, como configurado em [`.github/workflows/tests.yml`](.github/workflows/tests.yml)).

```powershell
.venv\Scripts\python.exe -I -S -B tests\experimental_mvp\run_mvp_mock_tests.py
```

### Suíte isolada F3 Mock Browser (14 casos sintéticos)

> **Importante:** O runner `run_f3_mock_tests.py` recusa a execução se houver cache `__pycache__` pré-existente nos módulos monitorados; mantenha sempre a flag `-B` (`PYTHONDONTWRITEBYTECODE=1`).

```powershell
.venv\Scripts\python.exe -I -S -B tests\experimental_m2\run_f3_mock_tests.py
```

### Suíte completa de testes unitários (`unittest`)

```powershell
.venv\Scripts\python.exe -B -m unittest `
  tests.experimental_mvp.test_intelligent_matching `
  tests.experimental_mvp.test_local_auth `
  tests.experimental_mvp.test_human_tasks `
  tests.experimental_mvp.test_ashby_provider `
  tests.experimental_mvp.test_remotive_provider `
  tests.experimental_mvp.test_extension_bridge `
  tests.experimental_mvp.test_remote_browser `
  tests.experimental_mvp.test_mcp_server `
  tests.experimental_mvp.test_auth_auto_policy `
  tests.experimental_mvp.test_gui_interaction `
  tests.experimental_mvp.test_task_executor `
  tests.experimental_mvp.test_m1_profile_compat `
  tests.experimental_mvp.test_web_ui
```

---

## Segurança, Privacidade e Limites Operacionais

- **Armazenamento Local por Sistema Operacional:**
  - **Windows:** O workspace do perfil profissional e documentos importados são criptografados localmente por usuário via **Windows DPAPI** (`EDGEBOT-DPAPI-1`).
  - **Linux / macOS:** Os arquivos são salvos com permissão restritiva `0600` (`EDGEBOT-USERONLY-1`), **sem criptografia em repouso** pelo aplicativo — utilize criptografia de disco (FileVault/LUKS).
  - **Catálogo SQLite:** O banco `data/edgebot-jobs.sqlite3` não é criptografado em repouso e permanece fora do Git via `.gitignore`.
- **Sem Envio Automático Não Autorizado:** O EdgeBot nunca envia candidaturas por conta própria. Qualquer submissão assistida exige revisão humana e aprovação explícita vinculada ao **digest SHA-256** exato dos dados e documentos finais.
- **Somente Fatos Confirmados:** A análise de compatibilidade, o preenchimento de formulários e a geração de PDF/DOCX ignoram qualquer informação não confirmada pelo proprietário.
- **Respeito a Barreiras de Autenticação e Anti-Bot:** O EdgeBot **não** tenta contornar login, CAPTCHA, Cloudflare Turnstile ou MFA, e não coleta ou exporta senhas, cookies ou códigos OTP. Quando uma barreira aparece, a tarefa pausa e solicita intervenção humana pelo Chrome persistente ou via `AUTH-REMOTE`.
- **Proteção de Rede e Extensão:** O painel web aceita apenas loopback (sem senha por padrão; use `--auth` em máquinas compartilhadas) ou IPs da faixa Tailscale CGNAT (`100.64.0.0/10`, com autenticação ativa por padrão). A ponte da extensão (`127.0.0.1:8766`) não exige token por padrão; consulte [`SECURITY.md`](SECURITY.md) antes de habilitar a extensão em perfis com sessões sensíveis.

Mais detalhes em [`SECURITY.md`](SECURITY.md), [`docs/architecture/m2/M2-SECURITY-MODEL.md`](docs/architecture/m2/M2-SECURITY-MODEL.md) e [`docs/architecture/m2/M2-REQUIREMENTS.md`](docs/architecture/m2/M2-REQUIREMENTS.md).

---

## Perguntas Frequentes (FAQ)

### O EdgeBot envia candidaturas automaticamente em massa?
**Não.** O foco do EdgeBot é descoberta inteligente, análise explicável de compatibilidade, preparação de currículo ATS e candidatura assistida passo a passo com revisão humana obrigatória por digest SHA-256 antes de qualquer envio.

### Quais plataformas de vagas funcionam sem login?
As APIs públicas da **Remotive** e os quadros públicos da **Ashby** funcionam diretamente pelo painel web e pelo servidor MCP sem credenciais. Para **LinkedIn**, **Gupy** e **Catho**, você pode navegar manualmente no navegador e usar a leitura de abas abertas (`edgebot_browser_discover`) ou o controle via extensão Chrome (`edgebot_ext_*`).

### Preciso abrir o Chrome com `--remote-debugging-port` para usar com IA?
Não necessariamente. A extensão **EdgeBot Local Bridge** (`chrome_extension/`) conecta o navegador via ponte HTTP local (`127.0.0.1:8766`) às 20 ferramentas `edgebot_ext_*` do servidor MCP. Para segurança, recomenda-se usar a extensão em um perfil Chrome dedicado.

### O EdgeBot funciona no Linux e no macOS?
Sim, com duas ressalvas importantes:
1. Para fazer bind do painel web em um IP **Tailscale** no Linux/macOS, instale `psutil` (`pip install psutil`).
2. A criptografia DPAPI é exclusiva do Windows; no Linux/macOS, o EdgeBot usa permissões `0600` (`EDGEBOT-USERONLY-1`), portanto recomenda-se usar disco criptografado.

### Como redefinir a senha do painel web se eu esquecer?
No computador onde o EdgeBot está hospedado, interrompa o servidor e execute `.venv\Scripts\python.exe edgebot_web.py --reset-owner-password` (informando `--catalog` se usar um banco diferente do padrão).

---

## Documentação Técnica e Licença

- [`functions.md`](functions.md) — Referência das 55 ferramentas MCP, rotas HTTP e métodos da extensão Chrome
- [`SECURITY.md`](SECURITY.md) — Limites conhecidos, risco da extensão MV3 e armazenamento por SO
- [`docs/architecture/m2/M2-ARCHITECTURE.md`](docs/architecture/m2/M2-ARCHITECTURE.md) — Visão arquitetural e componentes
- [`docs/architecture/m2/M2-REQUIREMENTS.md`](docs/architecture/m2/M2-REQUIREMENTS.md) — Requisitos permanentes (`AUTH-AUTO-001`, `AUTH-AUTO-002`, `GUI-FALLBACK-001`)
- [`docs/architecture/m2/M2-SECURITY-MODEL.md`](docs/architecture/m2/M2-SECURITY-MODEL.md) — Modelo de ameaças, isolamento e proteção de dados
- [`LICENSE`](LICENSE) — Distribuído sob a licença **MIT**

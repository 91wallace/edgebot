---
name: edgebot
description: >-
  Use when the user wants to use EdgeBot, list EdgeBot's available tools or
  features, discover jobs (Remotive, Ashby, or open browser tabs), evaluate
  job compatibility, manage the local candidate profile or ATS resumes,
  operate the local web panel, run assisted applications, or control Chrome
  via CDP or the EdgeBot extension bridge.
---

# EdgeBot Skill

Esta skill disponibiliza o **EdgeBot** para consulta de funcionalidades e execução sob demanda.

**Fonte autoritativa de capacidades:** [functions.md](../../../functions.md) (`functions.md` na raiz do repositório).

## Passo Obrigatório Inicial

Antes de listar funcionalidades ou executar qualquer ação do EdgeBot:

1. **Leia `functions.md`** na raiz do repositório (`functions.md`).
2. Nunca responda de memória sobre o que o EdgeBot suporta — `functions.md` é atualizado continuamente a cada evolução da ferramenta e define todas as ferramentas, rotas, comandos CLI e métodos disponíveis.

## Modos de Operação

### 1. Listar Funcionalidades (quando o usuário perguntar o que o EdgeBot faz)
- Leia `functions.md` integralmente.
- Apresente as capacidades organizadas por categoria (CLI/Painel Web, Ferramentas MCP, API HTTP, Extensão Chrome/Bridge e Regras de Segurança), refletindo exatamente o que estiver registrado no arquivo.

### 2. Executar / Usar sob Demanda
Identifique em `functions.md` a interface adequada à solicitação do usuário:

- **Ferramentas MCP (`edgebot_*`)**: Use diretamente se o servidor MCP `edgebot` estiver ativo no ambiente; caso contrário, acione via Python usando `.venv\Scripts\python.exe` ou oriente/inicie o servidor MCP conforme Seção 1 de `functions.md`.
- **Painel Web Local**: Inicie com `.venv\Scripts\python.exe edgebot_web.py` (padrão `http://127.0.0.1:8765`, catálogo `data\edgebot-jobs.sqlite3`). Para acesso via celular na tailnet, use `--host <IP_TAILSCALE>`.
- **Extensão Chrome via MCP (`edgebot_ext_*`) / Ponte HTTP long-poll**: Para controle direto de abas, navegação, DOM, clique, preenchimento, screenshot ou execução de scripts no navegador já aberto do usuário (sem precisar de porta CDP), use preferencialmente as ferramentas MCP `edgebot_ext_*` (que iniciam automaticamente a ponte HTTP local em `http://127.0.0.1:8766`; a extensão puxa os comandos sob demanda) ou `experimental.mvp.extension_bridge.ExtensionBridgeServer` conforme Seções 2.6 e 4 de `functions.md`.
- **Login Assistido / Chrome Persistente**: Use o Chrome dedicado do EdgeBot (`%LOCALAPPDATA%\Edgebot\ChromeProfile`, CDP em `127.0.0.1`) ou a ponte `AUTH-REMOTE` (`edgebot_auth_remote_start`) para login/MFA pelo celular.

## Restrições Obrigatórias (Sempre Aplicar)

- **Use apenas as interfaces suportadas** (`edgebot_web.py`, servidor MCP `experimental.mvp.mcp_server` e ponte da extensão `chrome_extension/`), nunca scripts legados ou externos sem checkpoints.
- **Nunca envie candidaturas sem aprovação humana explícita** vinculada ao digest exato no painel autenticado.
- **Nunca invente dados do candidato**: use apenas campos confirmados do perfil ou respostas aprovadas.
- **Nunca tente contornar login, CAPTCHA ou MFA**: pause e solicite intervenção humana pelo Chrome persistente ou `AUTH-REMOTE`.

## Manutenção

Sempre que o EdgeBot receber novas ferramentas, rotas ou capacidades durante o desenvolvimento, atualize `functions.md` na raiz do projeto para que esta skill disponibilize imediatamente as novidades.

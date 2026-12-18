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

**Fonte autoritativa de capacidades:** [functions.md](../../../functions.md).

## Passo Obrigatório Inicial

Antes de listar funcionalidades ou executar qualquer ação do EdgeBot:

1. **Leia `functions.md`** na raiz do repositório (`functions.md`).
2. Nunca responda de memória sobre o que o EdgeBot suporta — `functions.md` define todas as ferramentas, rotas, subcomandos CLI e métodos disponíveis.

## Modos de Operação

### 1. Listar Funcionalidades (quando o usuário perguntar o que o EdgeBot faz)
- Leia `functions.md` integralmente.
- Apresente as capacidades organizadas por categoria (CLI/Painel Web, Ferramentas MCP, API HTTP, Extensão Chrome/Bridge e Regras Operacionais), refletindo exatamente o que estiver registrado no arquivo.

### 2. Executar / Usar sob Demanda
Identifique em `functions.md` a interface adequada à solicitação do usuário:

- **Ferramentas MCP (`edgebot_*`)**: Use diretamente se o servidor MCP `edgebot` estiver ativo no ambiente; caso contrário, acione via Python (`python -m edgebot mcp --catalog "<CAMINHO_ABSOLUTO>/data/edgebot-jobs.sqlite3"` ou `edgebot mcp`).
- **Painel Web Local**: Inicie com `edgebot web` ou `python -m edgebot web` (padrão `http://127.0.0.1:8765`, catálogo `data/edgebot-jobs.sqlite3`). Para acesso via celular na tailnet, use `--host <IP_TAILSCALE>`.
- **Extensão Chrome via MCP (`edgebot_ext_*`) / Ponte HTTP long-poll**: Para controle direto de abas, navegação, DOM, clique, preenchimento, screenshot ou execução de scripts no navegador já aberto do usuário (sem precisar de porta CDP), use as ferramentas MCP `edgebot_ext_*` ou `edgebot bridge` (`edgebot.extension_bridge.ExtensionBridgeServer`).
- **Login Assistido / Chrome Persistente**: Use o Chrome dedicado do EdgeBot (`%LOCALAPPDATA%\Edgebot\ChromeProfile`, CDP em `127.0.0.1`) ou a ponte `AUTH-REMOTE` (`edgebot_auth_remote_start`) para login/MFA pelo celular.

## Restrições Obrigatórias (Sempre Aplicar)

- **Use apenas as interfaces suportadas** (`edgebot web`, `edgebot mcp`, `edgebot bridge` e extensão `chrome_extension/`).
- **Nunca envie candidaturas sem aprovação humana explícita** vinculada ao digest exato no painel.
- **Nunca invente dados do candidato**: use apenas campos confirmados do perfil ou respostas aprovadas.
- **Nunca tente contornar login, CAPTCHA ou MFA**: pause e solicite intervenção humana pelo Chrome persistente ou `AUTH-REMOTE`.

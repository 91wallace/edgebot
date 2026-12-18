# Política de Segurança e Limites Operacionais (`SECURITY.md`)

## Reporte de Vulnerabilidades

Caso encontre alguma vulnerabilidade de segurança no EdgeBot, reporte usando **GitHub Security Advisories** (aba **Security > Advisories** no repositório `91wallace/edgebot`) ou abra uma Issue descrevendo o impacto sem publicar credenciais ou dados pessoais.

---

## Limites Operacionais da Arquitetura Atual

### 1. Extensão Chrome MV3 (`chrome_extension/`)
- **Permissões solicitadas:** O `manifest.json` solicita `host_permissions: ["<all_urls>"]` e `scripting`.
- **Ponte local sem token por padrão:** A extensão faz *long-poll* em `http://127.0.0.1:8766/poll` sem autenticação obrigatória e suporta a ação `evaluate` (execução de JavaScript no contexto `MAIN` da aba).
- **Recomendação:** Instale a extensão em um perfil Chrome dedicado/isolado e mantenha a extensão **Pausada** pelo popup (*EdgeBot Local Bridge*) quando não estiver utilizando o servidor MCP.

### 2. Armazenamento do Perfil e Catálogo
- **Windows:** O arquivo do workspace de perfil (`profile-workspace.dat`) usa DPAPI do usuário (`EDGEBOT-DPAPI-1`).
- **Linux e macOS:** O arquivo é salvo com prefixo `EDGEBOT-USERONLY-1` e permissão `0600` (sem criptografia adicional pelo aplicativo).
- **Catálogo SQLite:** O arquivo `data/edgebot-jobs.sqlite3` armazena vagas, preferências, estados e checkpoints em SQLite padrão, ignorado pelo `.gitignore`.

### 3. Painel Web Local (`edgebot web`)
- **Loopback (`127.0.0.1`):** Por padrão, o painel inicia sem senha e sem token CSRF em loopback para uso individual rápido. Em máquinas compartilhadas, inicie com `--auth`.
- **Tailscale (`100.64.0.0/10`):** Binds fora do loopback ativam autenticação automaticamente (a menos que `--no-auth` seja informado). No Linux e macOS, a detecção de interfaces locais Tailscale requer o extra opcional `pip install -e ".[tailscale]"`.

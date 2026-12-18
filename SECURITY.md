# Política de Segurança e Limites Conhecidos (`SECURITY.md`)

## Reporte de Vulnerabilidades

Caso encontre alguma vulnerabilidade de segurança no EdgeBot, reporte de forma responsável usando **GitHub Security Advisories** (aba **Security > Advisories** no repositório `91wallace/edgebot`) ou abra uma Issue marcando o impacto sem publicar credenciais ou dados pessoais.

---

## Limites Reais de Segurança da Arquitetura Atual

O EdgeBot adota uma postura *local-first*, mas possui limitações concretas que todo usuário deve conhecer antes de operar o projeto:

### 1. Extensão Chrome MV3 (`chrome_extension/`)
- **Permissões amplas:** O `manifest.json` solicita `host_permissions: ["<all_urls>"]` e `scripting`.
- **Ponte local sem token por padrão:** A extensão faz *long-poll* em `http://127.0.0.1:8766/poll` sem autenticação obrigatória e suporta a ação `evaluate` (execução de JavaScript no contexto `MAIN` da aba).
- **Risco:** Qualquer processo local executando na mesma máquina e sessão do usuário pode escutar na porta `127.0.0.1:8766` (caso a ponte do EdgeBot esteja parada) e enviar comandos para abas abertas desse perfil do navegador.
- **Mitigação recomendada:**
  1. Instale a extensão **apenas em um perfil Chrome dedicado/isolado** para trabalho/vagas — nunca no perfil principal onde ficam contas bancárias ou e-mails críticos.
  2. Mantenha a extensão **Pausada** pelo popup (*EdgeBot Local Bridge*) sempre que não estiver operando uma sessão ativa com o servidor MCP.

### 2. Armazenamento do Perfil Profissional (`EDGEBOT-DPAPI-1` vs `EDGEBOT-USERONLY-1`)
- **Windows:** Os dados do workspace de perfil e currículos importados são protegidos por usuário via **Windows DPAPI** (`CryptProtectData` / `CryptUnprotectData`).
- **Linux e macOS:** Não há criptografia em repouso aplicada pelo EdgeBot; o arquivo é gravado com prefixo `EDGEBOT-USERONLY-1` e permissão restritiva de sistema (`0600`). Em sistemas Unix-like, utilize criptografia de disco (LUKS, FileVault, etc.).

### 3. Painel Web Local (`edgebot_web.py`)
- **Loopback (`127.0.0.1`):** Por padrão, o painel inicia **sem senha e sem token CSRF** em loopback para conveniência em máquina pessoal. Se o computador for compartilhado, inicie sempre com `--auth`.
- **Tailscale (`100.64.0.0/10`):** Binds fora do loopback ativam autenticação automaticamente (a menos que `--no-auth` seja passado explicitamente). No Linux e macOS, a detecção de interfaces locais Tailscale exige o pacote opcional `psutil`.
- **Catálogo SQLite:** O arquivo `data/edgebot-jobs.sqlite3` armazena vagas, preferências, estados e checkpoints em SQLite padrão (sem criptografia de banco), excluído do controle de versão via `.gitignore`.

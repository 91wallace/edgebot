# M2 — Interfaces e contratos

## Contrato M1 preservado

`CandidateProfile` é o perfil final completo validado; perfil parcial/complementação continua propriedade de M1. O contrato público legado `load_candidate_profile() -> CandidateProfile` permanece inalterado. A API de intake multi-operação inclui `start_candidate_intake`, `load_candidate_intake(intake_id)` e `resume_candidate_profile(request_id, answers, intake_id=...)`; erros de complementação devem ser tratados antes de qualquer fluxo M2.

Persistência M1: `answers.dat` v3 é autoritativo para perfis, identidade, revisões, requests, histórico e tombstones. M2 não recebe `ProfileCompletionStore` e não chama rotas de escrita/limpeza. A triagem legal M1 é fallback conservador; M2 não transforma um fallback em autorização.

## Contrato aspiracional presente no PROJECT (não implementado)

| Função | Assinatura documentada | Risco/questão |
|---|---|---|
| `get_stealth_driver` | `get_stealth_driver(headless: bool = True) -> WebDriver` | Perfil, cleanup, permissões, headless e opção stealth precisam de política |
| `check_nerdin_authentication` | `check_nerdin_authentication(driver: WebDriver) -> bool` | `bool` não distingue sessão expirada, bloqueio, timeout ou estado desconhecido |
| `login_nerdin` | `login_nerdin(driver, email: str, password: str) -> bool` | Senha em string aumenta exposição e retorno bool é insuficiente |
| `register_nerdin` | `register_nerdin(driver, profile: CandidateProfile, password: str) -> Tuple[bool, str]` | `str` pode carregar mensagem/token/PII sem schema seguro |
| `fetch_activation_link_from_outlook` | `(..., keyword="nerdin", timeout_sec=60) -> Optional[str]` | Optional não distingue timeout, ausência, ambiguidade e link inseguro |
| `fetch_otp_code_from_outlook` | `(..., keyword="nerdin", timeout_sec=60) -> Optional[str]` | OTP deve ser efêmero e nunca logado/persistido |
| `verify_nerdin_email_activation` | `(driver, activation_url: str) -> bool` | URL deve ser validada; booleano não comunica motivo |

Essas assinaturas são evidência do escopo pretendido, não APIs disponíveis. Alterá-las requer decisão explícita de compatibilidade; não substituir silenciosamente os contratos.

## Tipos propostos para revisão

Sem código nesta etapa. Sugestão de domínio:

```text
AuthRequest:
  candidate_id: opaque UUID
  intake_id: optional opaque UUID (required for multi-intake flow)
  profile: complete CandidateProfile snapshot (read-only)
  credential_ref: opaque secret handle (no password field)
  execution_policy: mock | authorized_external (latter disabled by default)

AuthOutcome:
  status: already_authenticated | authenticated | registration_required |
          awaiting_verification | manual_intervention_required | timeout |
          rejected | failed | unknown_external_result | cancelled
  attempt_id: opaque random ID
  error_code: stable non-sensitive code (optional)
  verified_at: timestamp (optional)
```

Mailbox result deve usar union tipada `ActivationCode | ActivationLinkRef | NoMessage | AmbiguousMessage | Expired | Error`; valores secretos ficam em objeto efêmero e não em `AuthOutcome`. O desenho de `credential_ref`, result schema e estados necessita aprovação antes da implementação.

## Regras de fronteira

- Só perfil M1 completo. Nunca passar `CandidateProfilePartial` para cadastro.
- Identidade do intake é encaminhada opacamente; M2 não decide associação nem reutiliza respostas.
- O perfil enviado ao portal é um snapshot mínimo dos campos de cadastro, sem despejar todo o modelo em logs/telemetria.
- Segredo é resolvido pelo provedor somente na chamada necessária e descartado após o uso; política de memória/armazenamento precisa ADR.
- `WebDriver` é propriedade do lease de sessão; não vazar para M1 nem guardar em estado persistido.
- `activation_url` não pode ser aceita sem parse/allowlist de host/HTTPS conforme decisão futura.
- Resultados de M2 não são gravados no armazenamento M1 v3.

## Compatibilidade

M1 não sofre alteração para acomodar M2. Se as assinaturas aspiracionais forem incompatíveis com o desenho seguro (por exemplo, senha como `str` ou `bool` ambíguo), registrar uma proposta de ADR/API versionada antes de codificar. Um facade de compatibilidade só é permitido se não reintroduzir exposição de segredo.

## Chrome/CDP experimental (controle local)

`experimental.m2.f3.chrome_cdp.ChromeCdpAdapter` é um cliente CDP separado do provider simulado F3. `factory.create_browser()` continua exclusivamente mock-only; `chrome_factory.attach_local_chrome(ChromeCdpConfig(port=...))` é uma opção explícita para uma instância Chrome já configurada pelo usuário. O adaptador não inicia Chrome, não procura portas, não abre perfil e não lê cookies/sessões. O endpoint HTTP e WebSocket deve usar `127.0.0.1`, a porta exata configurada e o caminho DevTools esperado.

O padrão continua restrito a páginas HTTP em `127.0.0.1`. Destinos externos exigem uma tupla explícita de origens HTTPS exatas (`allowed_origins`); não há curingas ou descoberta de domínios. Requests e redirecionamentos fora dessas origens são bloqueados por interceptação Fetch. Abas externas preexistentes não são enumeradas/selecionáveis: somente targets criados pelo adaptador são elegíveis. Requests com cabeçalhos de cookies/autorização são bloqueados sem registrar seus valores. Isso é uma proteção em nível da aplicação/CDP, não isolamento de rede no sistema operacional; o Chrome dedicado/temporário continua preferível.

O cliente oferece navegação, seleção/abertura/fechamento de abas, resumo DOM sem valores de campos, extração limitada de cards DOM, preenchimento limitado a `input` textual/`textarea`, ação apenas em botão local com `data-edgebot-safe-action="true"` fora de forms, eventos de ciclo de vida, timeout, cancelamento, reconexão sem replay e evidência de metadados. A captura de evidência de controle não inclui screenshot, valores de campo, título ou caminho.

Esse controle não é um sandbox do Chrome. A fatia experimental atual adiciona `LinkedInJobProvider` sobre o mesmo CDP e um catálogo SQLite separado (`edgebot-jobs.sqlite3`), sem alterar `factory.create_browser()` nem `answers.dat` v3. O provider é somente leitor: aplica seletores versionados a páginas públicas, normaliza IDs/URLs de vagas, registra confiança por campo, calcula matching pelo scorer compartilhado e deduplica pelo ID LinkedIn. Persistência exige caminho absoluto explícito; testes usam diretório temporário. Localizações e modos ausentes/ambíguos, salário não observado quando exigido e vagas explicitamente expiradas não ficam elegíveis. Nenhuma candidatura é preparada ou enviada por esse pipeline.

A validação real anterior executou Chrome contra HTML local sintético. A decisão do proprietário de 2026-11-11 define a ordem oficial como LinkedIn, Gupy, outras plataformas viáveis e pesquisa web corporativa. A atualização subsequente registrou `LINKEDIN_EXTERNAL_BLOCKED` após timeout de carregamento na tentativa pública sem sessão, sem autenticação ou desvio de restrições. O provider Gupy usa o mesmo `JobProvider`, Chrome/CDP e catálogo, coberto por fixtures locais. Para validar a primeira busca real, Remotive foi adicionado como provider da API pública documentada, com limite de frequência, atribuição e link da vaga; isso não altera a ordem de prioridades. Não conectar sessão persistente; login, CAPTCHA, evasão e candidaturas reais permanecem fora desta fatia.

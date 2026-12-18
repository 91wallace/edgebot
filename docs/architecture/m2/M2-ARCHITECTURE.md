# M2 — Arquitetura proposta

**Status:** desenho para revisão, exceto pelos requisitos normativos permanentes AUTH-AUTO-001 e AUTH-AUTO-002 registrados em `M2-REQUIREMENTS.md`. Eles não habilitam integrações reais nem suspendem os gates de segurança. M1 permanece inalterado e FAIL.

## AUTH-AUTO-001 — requisito permanente do ciclo de autenticação

Toda integração autenticada deve implementar uma capacidade específica de plataforma para consultar o estado de autenticação e, se permitido oficialmente, renovar a autorização. O orquestrador consulta essa capacidade antes de iniciar trabalho autenticado; sessão válida é reutilizada no escopo autorizado. A disponibilidade do navegador/CDP indica somente que o transporte está ativo, nunca que o usuário está autenticado no portal.

```text
task requested
  → inspect persisted operation/checkpoint
  → check platform authorization through its approved adapter
      → valid: continue with the same operation reference
      → refresh supported and authorized: refresh, then verify
      → expired / human challenge: persist redacted checkpoint and pause
  → after handoff: verify platform state through the adapter
      → verified: resume the same operation idempotently
      → unknown / denied / blocked: remain paused; do not replay side effects
```

Only an authoritative platform result may mark a platform session authenticated. Manual approval, successful browser launch, CDP connectivity, or a simulated OAuth/device callback cannot do so. CAPTCHA, MFA, access blocks and unapproved consent challenges stop the flow. Persist operation identity, stage and redacted diagnostic state only; never passwords, cookies, OTPs or tokens. Never move cookies between devices. Application submission remains outside the authentication rule and requires separate authorization for the specific action.

Current implementation boundary: `AuthWorkflow` and `HumanAuthorizationStore` are synthetic test providers; they cannot authenticate external accounts. Remotive and Ashby public feeds need no account session. LinkedIn has no authorized automated login integration; Gupy has no live API token integration. Consequently, real platform preflight, refresh, technical post-handoff verification and real task recovery are not implemented yet. They are mandatory before any future authenticated task is enabled.

## AUTH-AUTO-002 — capacidade gráfica de contingência

`experimental.mvp.gui_interaction.GuiAdapter` é o contrato provider-neutral. `CdpGuiAdapter` liga esse contrato à sessão Chrome/CDP existente, preservando sua allowlist de origens. O chamador precisa criar uma `gui_interaction` no `HumanTaskStore` somente depois de autorizar a tarefa, e fornecer autorização por operação, alvo e ação. A sessão verifica foco/alvo, domínio exato, limites e cancelamento; grava apenas metadados/digests antes e após cada passo. Capturas ficam em memória. Verificação visual não prova sessão autenticada. Campos sensíveis exigem autorização separada; desafio de segurança cria handoff; clique com risco de submissão exige aprovação específica. Reinício com ação em voo exige reconciliação humana e nunca replay automático.

O adaptador concreto atual atua em abas do Chrome/CDP, não em aplicativos nativos ou no desktop inteiro. Um futuro adaptador nativo pode implementar `GuiAdapter`, mantendo o mesmo contrato de autorização e checkpoint. Operação suportada tecnicamente não significa operação autorizada em um site: proibições da plataforma ou do provedor sempre prevalecem.

## GUI-FALLBACK-001 — integração com o executor e painel

O worker de busca usa `TaskExecutionRouter`: API, navegação convencional injetável, planner GUI compatível, intervenção. Somente `RouteFailure` tipado e retryable permite avançar; erro desconhecido ou proibição não ativa GUI. O callback de compatibilidade e o guard de proibição são específicos da tarefa. O runner `execute_authorized_gui_fallback` exige pai ativo owner-approved, usa a sessão `ChromeSessionManager` já aberta e persiste a execução filha em `HumanTaskStore`. O painel móvel mostra estado/motivo/auditoria, permite cancelar e reutiliza `unexpected_question` para autorizar ou negar uma ação sensível individual.

Na reinicialização, `POST /api/operations/{id}/recover` classifica checkpoint como ambíguo ou prefixo verificado, guarda resultado redigido e nunca repete entrada/clique. Descoberta pública do pai pode ser retomada por seu endpoint idempotente. Um prefixo GUI não contém plano executável; exige replano do executor específico. Remotive/Ashby ainda não registram planner GUI e permanecem em intervenção humana quando a API falha.

## Visão lógica

```mermaid
flowchart LR
  Operator[Invocação aprovada / interface futura] --> Flow[AuthFlowCoordinator]
  M1[Contrato read-only M1\nCandidateProfile / intake completo] --> Adapter[M1ProfileAdapter]
  Adapter --> Flow
  Flow --> Secrets[SecretProvider\nreferências opacas]
  Flow --> Session[BrowserSessionProvider\nlease exclusiva]
  Session --> Driver[EdgeDriverFactory]
  Driver --> Nerdin[NerdinAuthAdapter]
  Nerdin --> Flow
  Flow --> Mail[MailboxResolver]
  Mail --> Verify[ActivationVerifier]
  Verify --> Flow
  Flow --> Result[AuthOutcome + redacted audit event]
```

Este diagrama descreve fronteiras recomendadas. A necessidade de perfil persistente e de autenticação real vem do PROJECT; detalhes de consentimento e segurança não estão resolvidos.

## Componentes

| Componente | Responsabilidade | Não deve fazer |
|---|---|---|
| `M1ProfileAdapter` | Obter perfil completo e IDs de intake por API pública; converter apenas para leitura | Ler/escrever `answers.dat`, resolver identidade por PII ou completar perfil |
| `AuthFlowCoordinator` | Controlar estados, timeout, tentativas, cancelamento e handoff | Navegar diretamente ou manipular segredos fora de interfaces |
| `BrowserSessionProvider` | Emitir lease de sessão explícita e exclusiva, aplicar política de perfil aprovada e garantir encerramento | Compartilhar perfil ativo entre processos ou testes |
| `EdgeDriverFactory` | Configurar e destruir WebDriver conforme perfil de execução aprovado | Ler cookies manualmente, exportar sessão ou habilitar bypass não aprovado |
| `NerdinAuthAdapter` | Implementar checagem, login e cadastro pelo contrato do portal definido | Fazer busca de vagas, candidatura ou retry ambíguo de cadastro |
| `SecretProvider` | Resolver uma referência de segredo durante a operação | Persistir ou logar senha/OTP/token; fontes de armazenamento exigem decisão |
| `MailboxResolver` | Aguardar mensagem sintética/real somente sob autorização separada; retornar código/link como valor efêmero | Registrar conteúdo da inbox ou abrir links arbitrários |
| `ActivationVerifier` | Validar destino/resultado do link segundo política de host aprovada | Navegar para host não permitido ou aceitar URL não validada |
| `RedactedAuditSink` | Emitir evento de estado sem PII/segredo | Salvar page source, screenshots autenticados, OTP, cookies ou URL tokenizada |

## Fluxo principal proposto

1. Receber invocação com perfil/intake explicitamente escolhido e política de execução.
2. Confirmar `CandidateProfile` completo via M1; se houver pendência, retornar `profile_incomplete` e parar antes de abrir browser.
3. Obter referência ao segredo somente quando a etapa exigir; nunca incluir segredo no objeto de resultado.
4. Solicitar lease exclusiva de sessão. Se perfil estiver ocupado, ausente ou política não resolvida, encerrar com resultado específico.
5. Criar driver via fábrica; sempre executar cleanup/release em `finally`/escopo equivalente.
6. Checar estado de autenticação. Se já autenticado, retornar `authenticated` sem re-cadastrar.
7. Executar uma única ação de login ou cadastro segundo a política aprovada. Em resultado ambíguo, não repetir ação com efeito externo automaticamente.
8. Quando confirmação for exigida, entrar em `awaiting_verification` com deadline finito; mailbox resolver retorna código/link efêmero ou `manual_intervention_required`/timeout.
9. Validar link antes de navegação e confirmar estado final via adapter.
10. Emitir resultado redigido e liberar driver/lease. Não persistir senha, OTP, cookie, token ou URL de ativação.

## Máquina de estados proposta

`created → profile_checked → session_acquired → auth_checked → login_submitted | registration_submitted → awaiting_verification → verification_submitted → authenticated`

Terminais: `already_authenticated`, `cancelled`, `timeout`, `manual_intervention_required`, `rejected`, `failed`, `unknown_external_result`.

Regras: estados externos ambíguos não retornam para uma ação de criação; retentativas devem ser limitadas e idempotentes, definidas por operação; falha de cleanup sempre registra evento redigido e não retorna sucesso. Essa máquina é proposta para revisão, não contrato aprovado.

## Falhas e recuperação

- Erro de dependência/driver: terminar antes de navegar e liberar lease.
- Perfil bloqueado: não matar processos nem apagar locks automaticamente; pedir resolução controlada.
- Login recusado: não registrar campo secreto; retornar falha classificada.
- Cadastro com resultado desconhecido (timeout após submit): bloquear retry automático para evitar conta duplicada.
- E-mail ausente/atrasado: timeout finito e handoff; sem espera indefinida.
- OTP expirado ou mensagem ambígua: pedir intervenção, não testar códigos em série.
- Link de ativação inválido/host inesperado: não navegar e retornar rejeição segura.
- Reinicialização: o estado da tentativa é transitório por padrão; retomar após crash requer ADR explícito e persistência estritamente sem segredo.

## Observabilidade

Eventos mínimos sugeridos: correlation ID aleatório, estado, etapa, código de erro, duração, versão do adaptador e redaction outcome. Não registrar nomes/e-mails, mensagens, screenshots, page source, segredo, OTP, cookie, URL completa de ativação ou dados da sessão. Retenção e destino do log permanecem decisões pendentes.

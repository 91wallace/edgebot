# M2 — Requisitos e rastreabilidade

**Estado:** proposta geral de M2; AUTH-AUTO-001 é requisito permanente orientado pelo proprietário e registrado em 2026-11-12.
**Gate M1:** FAIL. A regra AUTH-AUTO-001 não altera esse gate.

> Exceções normativas: `AUTH-AUTO-001`, `AUTH-AUTO-002` e `GUI-FALLBACK-001`, registradas por instrução do proprietário, são requisitos permanentes. Não aprovam acesso a contas reais, não substituem os gates existentes e não autorizam ações externas.

## Fontes e nível de autoridade

1. `ORIGINAL_REQUEST.md` (histórico de concepção): requisitos originais R2 (autenticação e confirmação por e-mail), R3 (dados de perfil), R4 (evidências/logs).
2. Inventário arquitetural M2: F3–F5, dependência M2→M1 e requisitos permanentes de automação assistida.
3. Decisões arquiteturais M1/M2 sobre consentimento, isolamento e limites de automação.

O README e scripts legados destacam LinkedIn, enquanto `ORIGINAL_REQUEST.md` e `PROJECT.md` especificam Nerdin-first. A documentação de decisões declara a direção de plataforma aprovada como desconhecida. Este plano não resolve essa divergência.

## Requisitos confirmados

### AUTH-AUTO-001 — ciclo de vida de autenticação automática

Para qualquer integração que venha a executar tarefas autenticadas, o EdgeBot deve verificar tecnicamente a sessão antes da tarefa, reutilizar sessão persistente válida, renovar credenciais somente por mecanismo oficial autorizado, classificar falhas, persistir checkpoints sem segredos, recuperar operações apenas quando o estado remoto permita, solicitar intervenção móvel somente quando a autenticação legítima exigir participação humana, verificar tecnicamente o resultado após a intervenção e retomar a mesma tarefa de forma idempotente. A intervenção ou aprovação manual isolada nunca comprova login. Não armazenar senhas em texto puro, transferir cookies entre dispositivos, contornar CAPTCHA/MFA/bloqueios ou enviar candidaturas sem autorização específica.

| ID | Critério verificável | Estado no runtime atual |
|---|---|---|
| AUTH-AUTO-001a | Pré-verificação, reutilização e resultado de autenticação vêm de um adaptador oficial autorizado; conexão CDP não equivale a sessão do site | Somente no workflow sintético F4/F5; sem integração autenticada real |
| AUTH-AUTO-001b | Renovação só ocorre por mecanismo oficial e consentido | Não implementada; nenhum token real integrado |
| AUTH-AUTO-001c | Desafio que exige usuário para em checkpoint persistente sem segredo | Checkpoints locais são persistentes; operações de plataforma reais não estão conectadas |
| AUTH-AUTO-001d | Após handoff, o adaptador verifica tecnicamente e retoma uma vez; estado remoto ambíguo não repete efeitos | Retomada idempotente demonstrada somente com provedor sintético |
| AUTH-AUTO-001e | Aprovação manual não marca checkpoint de login/MFA como autenticado | API recusa aprovação manual desses tipos; verificação de provedor simulador permanece explicitamente sintética |

### AUTH-AUTO-002 — interação gráfica delimitada e recuperável

O EdgeBot deve oferecer uma interface gráfica reutilizável independente de provedores, mas cada sessão precisa de tarefa persistida ativa, autorização por ação, alvo (janela/aba) e origem exatos, limites de ações/tempo e checkpoint redigido. Capturas e texto digitado permanecem em memória e não são auditados. O estado visual após uma ação é verificação de interface, nunca comprovação de autenticação. Desafios, credenciais sem autorização própria, submissão sem autorização específica, mudança de alvo e estado ambíguo exigem handoff; uma ação possivelmente despachada nunca é reproduzida automaticamente. A ferramenta não contorna CAPTCHA/MFA nem proibição explícita do provedor ou plataforma.

| ID | Critério verificável | Estado no runtime atual |
|---|---|---|
| AUTH-AUTO-002a | Adaptador provider-neutral com captura, alvo, entrada e cancelamento | Contrato reutilizável; adaptador Chrome/CDP conectado ao transporte existente; apps nativos ainda não suportados |
| AUTH-AUTO-002b | Alvo/origem e ações vinculados a operação autorizada e limites | Escopo exato, gate por ação e limites implementados |
| AUTH-AUTO-002c | Checkpoints antes/depois, handoff e recuperação sem replay ambíguo | Checkpoints redigidos no HumanTaskStore e reconciliação móvel implementados |
| AUTH-AUTO-002d | Desafios e campos sensíveis nunca são tratados como login comprovado | Bloqueio de desafio e autorização separada para campo sensível; estado visual não atesta autenticação |
| AUTH-AUTO-002e | Fixtures locais verificam entrada/captura e falhas de segurança | Testes unitários e fixture local CDP; evidência limitada ao ambiente e execução de teste |

### GUI-FALLBACK-001 — roteamento operacional por tarefa

Executor seleciona API oficial, navegação convencional, GUI delimitada e intervenção humana nessa ordem. Só tenta GUI após falha classificada e verificável, tarefa owner-approved ativa, compatibilidade afirmativa do planner da operação e ausência de proibição. Falhas desconhecidas, revogação, desafios e incompatibilidade param para intervenção humana. A autorização por ação existente permanece obrigatória. O painel móvel mostra motivo, etapa e auditoria redigida; autoriza/negar uma ação sensível por vez, cancelar e reconciliar estado após reinício. Ação possivelmente despachada não é repetida; um prefixo verificado permanece no checkpoint e exige replano idempotente. Uma aprovação visual ou manual não comprova autenticação.

| ID | Critério verificável | Estado no runtime atual |
|---|---|---|
| GUI-FALLBACK-001a | Roteamento API → navegação → GUI → humano, fail-closed | Integrado ao worker de busca; testes cobrem sucesso/falha classificada/proibição |
| GUI-FALLBACK-001b | GUI requer tarefa owner-approved, motivo elegível e planner compatível | Implementado; a compatibilidade é fornecida pelo planner por tarefa |
| GUI-FALLBACK-001c | Execução usa sessão CDP e GUI já existentes | ChromeSessionManager e CdpGuiAdapter existentes; sem implementação CDP paralela |
| GUI-FALLBACK-001d | Painel móvel aprova/nega ação sensível, acompanha, cancela e exibe auditoria | Rotas existentes de HumanTaskStore autenticadas com CSRF; uma aprovação vale só para uma ação |
| GUI-FALLBACK-001e | Reinício reconcilia estado incerto e não reexecuta ação | Reconciliador persiste ação ambígua/ prefixo verificado e nunca reproduz clique |
| GUI-FALLBACK-001f | Homologação Chrome real em localhost pelo worker | Teste ponta a ponta aprovado; não usa feeds ou serviços externos |

Limite atual de integração: Remotive e Ashby usam leitores de API/feed público. Não há planner de navegação/GUI registrado porque não foi identificada rota gráfica read-only oficialmente apropriada que justifique substituir ou contornar o endpoint público; erro transitório vai para intervenção humana. Cada provider faz uma chamada com timeout/cancelamento, sem retry automático ou backoff externo. A matriz de falhas e homologação consta em [`GUI-FALLBACK-HOMOLOGATION.md`](GUI-FALLBACK-HOMOLOGATION.md). A homologação local comprova a infraestrutura de roteamento e execução, não uma alternativa de UI para esses provedores nem autorização em qualquer outro site.

Limites por plataforma no runtime atual:

| Plataforma | Capacidade ativa | Estado AUTH-AUTO-001 |
|---|---|---|
| Remotive | API/feed público, sem conta de usuário | Não há sessão de usuário a consultar ou renovar |
| Ashby | Feed público listado, sem conta de usuário | Não há sessão de usuário a consultar ou renovar |
| LinkedIn | Leitor de páginas públicas no código; acesso externo no app permanece desabilitado salvo autorização | Sem login/token integrado, preflight, refresh ou recuperação autenticada |
| Gupy | Provider/leitor e fixtures locais; acesso externo pelo app desabilitado | Sem token oficial conectado, preflight, refresh ou recuperação autenticada |
| Plataformas futuras | Nenhuma integração antecipada | Devem satisfazer AUTH-AUTO-001 e declarar limites/capacidades antes de habilitar tarefas autenticadas |

Não há atualmente uma tarefa real de autenticação que possa continuar autenticada. Essa ausência é uma limitação declarada, não prova de sessão nem motivo para criar um login genérico.

| ID | Requisito confirmado | Fonte | Critério verificável futuro | Status |
|---|---|---|---|---|
| M2-F3 | Criar um WebDriver Edge para os fluxos de M2; o PROJECT cita perfil persistente `edge_user_profile`, driver “undetected” e patches CDP | PROJECT F3, R2 | Driver configurado pela interface aprovada, encerramento/liberação previsíveis e nenhum acesso a perfil sem política aprovada | Escopo documentado; desenho operacional pendente |
| M2-F4 | Verificar autenticação e executar login/cadastro nativo no Nerdin | PROJECT F4, R2 | Resultado tipado para autenticado, cadastro/login concluído, falha, ambiguidade ou handoff | Workflow somente sintético presente; nenhuma integração externa autenticada |
| M2-F5 | Acessar Outlook/Gmail pelo fluxo documentado para localizar link de ativação ou OTP, validá-lo e não bloquear indefinidamente | PROJECT F5, R2 | Encontrar código/link aplicável ou terminar com timeout, falha ou handoff; não expor segredo | Mailbox somente sintética; nenhum acesso real a mailbox |
| M2-DEP-1 | M2 depende de M1 | PROJECT milestone M2 | M1 com decisão formal APPROVE antes de iniciar implementação M2 | **Não atendido:** M1 permanece FAIL após H16 BLOCKED |
| M2-BOUND-1 | M2 recebe dados estruturados do perfil M1 | PROJECT interface contracts, M1 ADRs | Aceitar somente perfil completo validado ou estado explícito de complementação pendente | Confirmado; detalhes de intake serão definidos na interface |

## Requisitos não confirmados / hipóteses

| Tema | O que as fontes dizem | O que não está definido |
|---|---|---|
| Perfil de navegador | Usar perfil Edge persistente é citado | Perfil pessoal existente versus perfil dedicado, consentimento, lock, ciclo de vida e recuperação |
| Credenciais | Reusar conta conectada quando possível; criar credenciais dedicadas se não disponível | Provedor de segredos, criação/entrega/rotação, login email versus Google e retenção |
| Caixa postal | Outlook/Gmail e leitura de ativação/OTP são citados | Conta permitida, mecanismo de autorização, sender/host confiável, polling, limites e retenção |
| MFA/CAPTCHA | Não há regra | Parar e pedir intervenção versus qualquer alternativa; bypass não está autorizado por este plano |
| Rede e testes | Testes mock aparecem nos handoffs; H16 exige isolamento de rede/filesystem comprovável | Infraestrutura offline verificável ainda não está disponível |
| Resultados duráveis | Não há contrato M2 de persistência | Se uma tentativa M2 deve retomar após reinício; este plano recomenda não persistir segredos |
| Produto/plataforma | Nerdin-first no pedido/PROJECT; LinkedIn no README/scripts | Direção de produto aprovada e limites de uso externo |

## Requisitos propostos de segurança (não são decisão normativa já aprovada)

Os seguintes guardrails são recomendados para revisão: falhar fechado, nunca registrar senha/OTP/token/cookies/URL com token, usar destino e sender explicitamente permitidos, limitar tentativas, não repetir cadastro após resultado ambíguo e oferecer handoff humano. Sua adoção e detalhes precisam ser aprovados antes da implementação.

## Critérios de aceite arquiteturais

1. Cada requisito F3–F5 possui componente, interface, teste offline e evidência definidos.
2. M1 é consumido por contrato somente de leitura e nunca modificado por M2.
3. Fluxo de erro distingue não autenticado, cadastro requerido, verificação pendente, timeout, ambiguidade e falha técnica.
4. Não há persistência ou logging de material de autenticação.
5. Testes usam identidades/mensagens sintéticas, sem rede externa e com isolamento de processo e filesystem demonstrável.
6. Decisões de perfil de navegador, segredo, mailbox, MFA/CAPTCHA, autorização e escopo de plataforma são resolvidas formalmente.
7. Revisão de segurança e gate formal M1 precedem qualquer execução operacional.

## Fora do que está confirmado

Busca/triagem de vagas, submissão de candidatura, upload de currículo, screenshots de candidatura, ingestão de feeds e orquestração multi-plataforma pertencem a F6–F12 (M3/M4), não a M2. Nenhuma ação em portal, conta ou sessão foi autorizada nesta fase.

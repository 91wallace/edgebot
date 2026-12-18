# M2 — Escopo e fronteiras

## Escopo confirmado

M2 corresponde às funcionalidades F3–F5 do `PROJECT.md`:

- F3: fábrica WebDriver Edge, com perfil persistente mencionado no projeto.
- F4: checagem de estado de autenticação e login/cadastro nativo Nerdin.
- F5: resolução de mensagem de ativação/OTP em Outlook ou Gmail e validação correspondente.

O módulo `auth_email_manager.py` e os contratos no PROJECT são aspiracionais; o inventário local diz que não estão implementados. A presença de scripts Selenium antigos não prova que F3–F5 estejam entregues.

## Incluído no desenho

- Interface read-only para consumir perfil M1 validado.
- Orquestração explícita de fluxo de autenticação/verificação.
- Provedor abstrato de sessão de navegador e gestão de ciclo de vida do driver.
- Adaptadores Nerdin e mailbox, isolados do núcleo do fluxo.
- Resultados tipados, limites de tentativa, timeout, cancelamento e handoff para intervenção.
- Testes unitários e de integração com driver/mailbox simulados.

## Excluído

- Busca, triagem ou candidatura a vagas (F6–F8).
- Upload de currículo e captura de evidências de candidatura (F9–F10).
- Pipeline multi-plataforma, feeds e orquestração (F11–F12).
- Bot LinkedIn legado ou decisão sobre substituir Nerdin por LinkedIn.
- Operações reais de login, cadastro, leitura de inbox, uso de cookies/sessões ou acesso a portais durante este planejamento.
- Implementação, scaffolding, instalação de dependências ou execução de testes.

## Fronteira M1 → M2

M1 continua proprietário de extração, validação, identidade, revisão, intake, complementação, triagem legal, rating e persistência autoritativa `answers.dat` v3. M2 não abre nem modifica o store. M2 pode receber:

- `CandidateProfile` completo validado para o caminho de perfil único legado; ou
- identidade opaca de intake (`candidate_id`, `intake_id`, `resume_revision`) e `CandidateProfile` completo após retomada explícita.

Se M1 indicar complementação pendente (`ProfileCompletionRequired`/request aguardando usuário), M2 não inicia autenticação. M2 não deve assumir identidade por e-mail, nome, telefone, fingerprint, caminho ou conteúdo do currículo.

APIs documentadas na implementação atual incluem `load_candidate_profile()`, `start_candidate_intake()`, `load_candidate_intake(intake_id)`, `resume_candidate_profile(request_id, answers, intake_id=...)`, `get_screening_answer()` e `get_technology_rating()`. O uso multi-intake deve preservar `intake_id`; o retorno completo de `CandidateProfile` não autoriza M2 a escrever de volta em M1.

## Gates

| Gate | Situação | Efeito |
|---|---|---|
| M1 formal APPROVE | FAIL/BLOCKED na H16 | Bloqueia integração com M1 real, promoção e entrega operacional. O trabalho experimental mock-only fica limitado pela autorização explícita e ADR-M2-01; o teste unitário F3 tem a exceção LEVEL E restrita do ADR-M2-02. |
| Arquitetura M2 aprovada | Pendente | Bloqueia implementação M2 |
| Política de consentimento/portais/perfil/segredos aprovada | Pendente | Bloqueia todo uso real de conta, perfil ou mailbox |
| Ambiente de teste offline verificável | Não disponível nesta sessão | Bloqueia LEVEL H; somente os 14 unit tests F3 elegíveis podem usar LEVEL E conforme ADR-M2-02. |
| Plano de rollback e revisão de segurança | Proposto neste pacote | Deve ser aceito antes do início |

Planejamento arquitetural pode ser revisado enquanto M1 está FAIL; isso não aprova nem inicia M2.

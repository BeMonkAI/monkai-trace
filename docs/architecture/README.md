# Arquitetura do monkai-trace

Revisão de 2026-12-05 sobre o commit `3bcee10` (versão 0.13.1). Primeira revisão: não havia `docs/architecture/` anterior, então não há drift a medir. Fonte da verdade do modelo: [`workspace.dsl`](workspace.dsl) (Structurizr DSL, validado com `structurizr/structurizr validate`). Os diagramas abaixo são o render Mermaid para leitura.

## Resumo executivo

O monkai-trace é um SDK Python (cerca de 6 mil linhas em `monkai_trace/`) com três peças: a biblioteca (clientes sync e async, anonimizador, integrações de framework e tracers de transcript), a CLI `monkai-trace` (hooks de Claude Code, Codex e Grok) e um proxy Vercel Edge que publica a API do Hub em `api.monkai.com.br/trace`. Não há banco nem estado de servidor no repo; o único estado local é o offset do hook em `~/.monkai_trace` (`monkai_trace/integrations/claude_code.py:644`).

Pontos fortes medidos: anonimização ligada por padrão e fail-closed quando as regras do tenant não carregam (`monkai_trace/client.py:164`, `monkai_trace/anonymizer/rules_client.py:83-98`); hook que nunca derruba a sessão do usuário (`claude_code.py:793`); offsets gravados com `flock` e `os.replace` atômico (`claude_code.py:664-684`).

Pontos fracos: a cadeia de release (token de longa duração, publish sem testes), o flush do `MonkAIRunHooks` que bloqueia o event loop, gates de qualidade todos advisory e o default de URL dos clientes que contorna o proxy criado para desacoplar o backend. Nenhum gap P0 foi medido.

## Scorecard

| Pilar | Nota | Evidência |
|---|---|---|
| Segurança | parcial | Anonimização default e fail-closed (`client.py:164`, `rules_client.py:83-98`); TLS default (nenhum `verify=` no pacote). Release com `PYPI_API_TOKEN` (`.github/workflows/publish.yml:71`); token do hook em arquivo sem checagem de modo (`claude_code.py:695-708`); proxy sem auth própria nem CORS (`vercel-proxy/api/proxy.ts:41-68`, aceitável porque a API valida o Bearer). |
| Confiabilidade | parcial | Retry com backoff no cliente sync (`client.py:394-417`); falhas de chunk isoladas (`client.py:238-272`). Flush async bloqueante e com perda em falha parcial (`integrations/openai_agents.py:811`, `:831`); proxy sem timeout (`proxy.ts:57`). |
| Escala | parcial | Upload em chunks de 100 (`client.py:238`). Cliente sync dentro de hooks async (`openai_agents.py:811`); buffer sem lock. |
| Operação | parcial | CI com build e testes em 3.10, 3.12 e 3.13 (`.github/workflows/ci.yml:44`). Publish não depende dos testes (`publish.yml:48-62`); SDK não envia User-Agent com versão. |
| Custo | atende | Proxy Edge sem estado; publish de cerca de 1 minuto de runner (`publish.yml:6`). |
| Manutenibilidade (5S) | não atende | 20 métodos duplicados entre clientes sync e async; 6 variantes de agrupamento de turnos; black, isort, ruff, mypy e pip-audit com `continue-on-error` (`ci.yml:22-35`, `:85-90`); sem piso de cobertura. |

## C4: Contexto

```mermaid
C4Context
  title MonkAI Trace - Contexto
  Person(dev, "Desenvolvedor de agente", "Instrumenta agentes Python")
  Person(coder, "Usuário de coding assistant", "Claude Code, Codex, Grok, Cline, Copilot, OpenClaw")
  System(trace, "MonkAI Trace", "SDK, CLI e proxy de observabilidade de agentes")
  System_Ext(assist, "Coding assistants locais", "Transcripts em disco")
  System_Ext(hub, "MonkAI Hub", "API monkai-api no Supabase, painel de traces")
  System_Ext(gh, "GitHub API", "Uso de Copilot por organização")
  System_Ext(pypi, "PyPI", "Distribuição do pacote")
  Rel(dev, trace, "Importa e instrumenta", "Python")
  Rel(coder, trace, "Instala e dispara hooks", "CLI")
  Rel(trace, assist, "Lê transcripts", "Filesystem")
  Rel(trace, gh, "Lê uso de Copilot", "HTTPS/JSON")
  Rel(trace, hub, "Envia e consulta registros", "HTTPS/JSON, Bearer tk_")
```

## C4: Containers

```mermaid
C4Container
  title MonkAI Trace - Containers
  Person(dev, "Desenvolvedor de agente")
  Person(coder, "Usuário de coding assistant")
  System_Boundary(t, "MonkAI Trace") {
    Container(sdk, "monkai_trace (SDK)", "Python, requests, aiohttp, pydantic", "Clientes, anonimizador, integrações")
    Container(cli, "monkai-trace CLI", "Python argparse", "claude-hook, codex-hook, grok-hook, install-hook, watch, upload-*")
    Container(proxy, "vercel-proxy", "TypeScript, Vercel Edge", "api.monkai.com.br/trace/* para monkai-api")
  }
  System_Boundary(h, "MonkAI Hub (fora do repo)") {
    Container_Ext(api, "monkai-api", "Supabase Edge Function", "records, logs, sessions, anonymization-rules")
  }
  Rel(dev, sdk, "Importa")
  Rel(coder, cli, "Hooks Stop e SessionEnd")
  Rel(cli, sdk, "Usa os tracers")
  Rel(sdk, api, "Clientes: default direto no Supabase", "HTTPS/JSON")
  Rel(sdk, proxy, "Hook: default api.monkai.com.br/trace/v1", "HTTPS/JSON")
  Rel(proxy, api, "Repassa sem auth própria", "HTTPS")
```

Fronteira de confiança: tudo à direita do proxy é o Hub; o Bearer `tk_` é validado lá, não no proxy (`vercel-proxy/README.md:98`).

## C4: Componentes do SDK

```mermaid
C4Component
  title monkai_trace (SDK) - Componentes
  Container_Boundary(sdk, "monkai_trace") {
    Component(client, "MonkAIClient", "client.py", "Upload em chunks de 100, retry, dedup, query/export")
    Component(aclient, "AsyncMonkAIClient", "async_client.py", "Espelho async, retry diferente")
    Component(anon, "BaselineAnonymizer + RulesClient", "anonymizer/", "PII em msg; regras do tenant, fail-closed")
    Component(hooks, "MonkAIRunHooks", "integrations/openai_agents.py", "Hooks OpenAI Agents, batch de 10")
    Component(fw, "Integrações de framework", "integrations/", "LangChain, MonkAI Agent, logging, Bot Framework")
    Component(tr, "Tracers de transcript", "integrations/claude_code.py e irmãos", "Leem transcripts e agrupam turnos")
  }
  Rel(hooks, client, "Upload sync dentro de async")
  Rel(fw, client, "Upload")
  Rel(tr, client, "Upload de turnos")
  Rel(client, anon, "Anonimiza msg")
  Rel(aclient, anon, "Anonimiza msg")
```

## Deployment

| Ambiente | Host | Evidência |
|---|---|---|
| Pacote | PyPI, wheel `py3-none-any`, publish em push na `main` que altera `pyproject.toml` | `.github/workflows/publish.yml:1-17` |
| Proxy | Vercel Edge, rewrite de toda rota para `/api/proxy` | `vercel-proxy/vercel.json:3`, `vercel-proxy/api/proxy.ts:18-20` |
| API | Supabase Edge Function `monkai-api` (fora deste repo) | `vercel-proxy/api/proxy.ts:22-23` |

Não há ambiente dev/staging do proxy nem do pacote neste repo `[inferido: deploy do proxy é manual ou via integração Vercel, nenhum workflow cobre vercel-proxy/]`.

## Parâmetros e configuração

| Nome | Definido em | Default | Leitores |
|---|---|---|---|
| `MONKAI_TRACE_TOKEN` | `integrations/claude_code.py:695` | nenhum | 12 |
| `MONKAI_TRACE_TOKEN_FILE` | `claude_code.py:699` | `~/.monkai_trace_token` | 7 |
| `MONKAI_TRACE_BASE_URL` | `cli.py:146`, `claude_code.py:786` | `https://api.monkai.com.br/trace/v1` | 3 |
| `MONKAI_TRACE_NAMESPACE` | `cli.py:145`, `claude_code.py:785` | `claude-code` (cli) | 5 |
| `MONKAI_TRACE_STATE_DIR` | `claude_code.py:644` | `~/.monkai_trace` | 1 |
| `CODEX_HOME`, `GROK_HOME`, `OPENCLAW_STATE_DIR` | `codex.py:48`, `grok.py:47`, `openclaw.py:82` | `~/.codex`, `~/.grok`, `~/.openclaw` | 5, 5, 3 |
| `timeout` (s) | `client.py:124`, `async_client.py:47`, `rules_client.py:56` | 30, 30, 5 | público |
| `HOOK_TIMEOUT` (s) | `cli.py:47` | 30 | interno |
| `max_retries` | `client.py:394` | 3, backoff `2**n` s | público |
| `batch_size` | `openai_agents.py:70`, `integrations/logging.py:51` | 10, 50 | público |

Fonte única de dado de negócio: o SDK não decide nada com dado de domínio; o único conceito com duas fontes é a **URL base** (Supabase direto nos clientes, proxy no hook), tratado em #74.

## Auditoria 5S

| Senso | Achado | Evidência | Impacto |
|---|---|---|---|
| Seiri | `_group_turns` em 6 variantes | `claude_code.py:434`, `codex.py:132`, `grok.py:108`, `openclaw.py:279`, `cline.py:258`, `copilot.py:307` | Fix de parsing (ex.: #69/#70) não chega nos irmãos |
| Seiri | `_read_jsonl` e `_extract_text` duplicados | `claude_code.py:521` = `openclaw.py:350`; `cline.py:418` = `openclaw.py:319` | idem |
| Seiri | 20 métodos duplicados entre clientes, retry divergente | `client.py:394-417` x `async_client.py:128-144`; `_check_dedup_response` `client.py:457` = `async_client.py:223` | Async repete 4xx; sync não |
| Seiton | `openai_agents.py` (1013 linhas) mistura hooks, setters, parsing de tools, batch e helper `run_with_tracking` | `openai_agents.py:143-556`, `:595-910`, `:805-842`, `:913` | Leitura difícil, mudanças colidem |
| Seiton | `claude_code.py` (796 linhas) mistura parser, git, offset com lock, token e entrypoint | `claude_code.py:59-561`, `:562-600`, `:643-684`, `:687`, `:711-796` | idem |
| Seiso | Sem código morto medido; sem TODO/FIXME; sem xfail | `grep -rnE "TODO\|FIXME\|XXX\|HACK"` vazio | ok |
| Seiso | 2 arquivos de teste unitário fora do CI | `ci.yml:58-61` (`test_monkai_agent_integration.py`, `test_logging_integration.py`) | Regressão sem aviso |
| Seiso | Aliases redundantes `_card_pattern`, `_cpf_pattern` | `anonymizer/baseline.py:120-121` | mínimo, não vira issue |
| Seiketsu | `timeout`, `inactivity_timeout`, `HOOK_TIMEOUT` sem unidade, ao lado de `ttl_seconds` | `client.py:124`, `session_manager.py:23`, `cli.py:47` | Erro de unidade |
| Seiketsu | Docstrings em português em módulo inglês | `session_manager.py:1-30` | baixo, não vira issue |
| Seiketsu | `requires-python >=3.8` sem teste em 3.8/3.9 | `pyproject.toml:10`, `ci.yml:44` | Quebra só no usuário |
| Shitsuke | Todos os linters e pip-audit advisory; sem `--cov-fail-under` | `ci.yml:22-35`, `:85-90`; `pyproject.toml:66` | 5S regride sem gate |

### Mapa de renomeação

| Atual | Proposto | Motivo | Ocorrências | Contrato público? | Migração |
|---|---|---|---|---|---|
| `timeout` | `timeout_s` | unidade ausente; `ttl_seconds` já existe | 3 definições (`client.py:124`, `async_client.py:47`, `rules_client.py:56`) | sim | alias + `DeprecationWarning`, remoção na 1.0 (#79) |
| `inactivity_timeout` | `inactivity_timeout_s` | idem | 4 (`session_manager.py:23`, `openai_agents.py:72`, `client.py:713`, `langchain.py:79`) | sim | idem (#79) |
| `HOOK_TIMEOUT` | `HOOK_TIMEOUT_S` | idem | 1 (`cli.py:47`) | não | direto (#79) |

Convenção adotada: sufixo `_s` para segundos (ver [ADR 0002](adr/0002-sufixo-de-unidade-em-parametros.md)).

### Legado para remover

Nenhum item com leitor medido igual a zero. Mantidos com motivo: header legado `tracer_token` aceito no servidor (`client.py:158`, leitor externo no Hub); formatos de mensagem `str` legados (`models.py:12`, `baseline.py:155`, consumidores externos).

## Benchmark

| Prática | Fonte (acesso 2026-12-05) | O que a indústria faz | Aplica aqui? |
|---|---|---|---|
| Trusted Publishing (OIDC) | [PyPI](https://docs.pypi.org/trusted-publishers/), [GitHub](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-pypi) | Token curto via OIDC, sem secret de longa duração, environment dedicado | sim (#71) |
| Supply chain e testes automatizados | [NIST SSDF SP 800-218](https://csrc.nist.gov/pubs/sp/800/218/final) | Gates automatizados de revisão, teste e análise de vulnerabilidade | sim (#73) |
| Exportação com timeout e retry seletivo | [OTLP Exporter spec](https://opentelemetry.io/docs/specs/otel/protocol/exporter/) | Timeout por export, retry só em 429/502/503/504 com backoff | sim (#78, #81) |
| Batching em background com flush explícito | [Langfuse queuing/batching](https://langfuse.com/docs/observability/features/queuing-batching) | Worker em background, `flush()`/`shutdown()` antes de sair | sim (#72) |
| Convenções semânticas de agente | [OTel GenAI agent spans](https://opentelemetry.io/docs/specs/semconv/gen-ai/gen-ai-agent-spans/) | Atributos `gen_ai.*` padronizados (status Development) | não agora: spec instável; reavaliar quando estável |
| Dado sensível em LLM | [OWASP LLM02:2025](https://genai.owasp.org/llmrisk/llm02:2025-sensitive-information-disclosure/) | Sanitização na origem, menor privilégio sobre credenciais | sim; anonimizador já atende, token em arquivo não (#80) |
| Fachada estável na frente do backend | [Strangler Fig](https://martinfowler.com/bliki/StranglerFigApplication.html) | Clientes falam com a fachada, backend migra por trás | sim (#74) |
| Deprecação de API pública | [PEP 387](https://peps.python.org/pep-0387/) | Aviso por pelo menos uma release antes de remover | sim (#79) |
| Versões de Python suportadas | [Python devguide](https://devguide.python.org/versions/) | Suportar só versões vivas e testadas | sim (#75) |

## Gaps

| # | Lente | Risco | Evidência | Sev. | Esforço |
|---|---|---|---|---|---|
| #71 | segurança | Token PyPI vazado publica versão maliciosa; release sem testes | `publish.yml:48-71` | P1 | P |
| #72 | escala | Flush bloqueia o event loop do app async e perde registros | `openai_agents.py:811`, `:831` | P1 | M |
| #73 | código | Nenhum gate de qualidade bloqueante | `ci.yml:22-35`, `:58-61`, `:85-90` | P1 | P |
| #74 | arquitetura | Migração do backend quebra clientes com default Supabase | `client.py:118`, `async_client.py:41`, `proxy.ts:5-7` | P1 | P |
| #75 | código | Suporte declarado a 3.8/3.9 sem teste | `pyproject.toml:10`, `ci.yml:44` | P2 | P |
| #76 | código | Parsing de transcript em 6 variantes | ver 5S | P2 | M |
| #78 | código | Clientes sync/async divergentes | `client.py:394-417`, `async_client.py:128-144` | P2 | M |
| #79 | código | Timeout sem unidade | ver mapa | P2 | P |
| #80 | segurança | Token do hook legível por outros usuários | `claude_code.py:695-708` | P2 | P |
| #81 | escala | Proxy sem timeout nem erro estruturado | `proxy.ts:57-62` | P2 | P |

## Roadmap

Prioridades e prazos padrão da skill (usuário ausente na revisão mensal; ajustar no board se necessário).

| Etapa | Épico | Itens (ordem de dependência) | Prioridade | Prazo |
|---|---|---|---|---|
| 1. Contenção | sem épico | nenhum P0 medido | Alta | |
| 2. Fundação | #82 | #71, #72, #73, #74 | Media | 2027-01-31 |
| 3. Evolução | #83 | #75, #80, #81 (depende de #74), #76 (depende de #73), #78 (depende de #73), #79 (depende de #78) | Baixa | 2027-03-31 |

## O que ficou sem medição

- Volume real de registros por tenant, latência da API e taxa de erro: sem acesso read-only ao Hub nesta revisão.
- Como o proxy é deployado (nenhum workflow cobre `vercel-proxy/`) `[inferido]`.
- `examples/` (27 arquivos) não foi conferido contra as assinaturas atuais.
- Proteção de branch da `main` (se exige CI verde antes do merge) não foi consultada.

## ADRs

- [0001: Proxy Vercel Edge como fachada pública da API](adr/0001-proxy-vercel-como-fachada-publica.md)
- [0002: Sufixo de unidade em parâmetros de tempo](adr/0002-sufixo-de-unidade-em-parametros.md)

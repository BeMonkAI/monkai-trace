# 0002: Sufixo de unidade em parâmetros de tempo

Status: proposta (revisão de arquitetura de 2026-12-05).

## Contexto

Parâmetros de tempo não dizem a unidade (`timeout` em `monkai_trace/client.py:124`, `inactivity_timeout` em `monkai_trace/session_manager.py:23`, `HOOK_TIMEOUT` em `monkai_trace/cli.py:47`), enquanto outros já dizem (`ttl_seconds`). Todos são segundos.

## Decisão

Novo parâmetro ou constante de tempo leva o sufixo `_s` (segundos) ou `_ms` (milissegundos). Os existentes migram em #79: nomes públicos aceitam o antigo como alias com `DeprecationWarning` até a 1.0, conforme a [PEP 387](https://peps.python.org/pep-0387/); nomes internos renomeiam direto.

## Consequências

- Leitor sabe a unidade sem abrir a docstring.
- Durante a deprecação a assinatura aceita dois nomes; precisa de teste para ambos.

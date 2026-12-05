# 0001: Proxy Vercel Edge como fachada pública da API

Status: aceita (registrada na revisão de arquitetura de 2026-12-05; decisão anterior, descoberta no código).

## Contexto

A API do Trace roda como Edge Function no Supabase, com URL atrelada ao projeto (`vercel-proxy/api/proxy.ts:22-23`). Expor essa URL aos clientes prende todos ao Supabase.

## Decisão

Publicar a API em `https://api.monkai.com.br/trace/v1` por um proxy Vercel Edge que remove o prefixo `/trace` e repassa ao upstream, sem autenticação própria: o Bearer `tk_` segue intacto e é validado pela API (`vercel-proxy/api/proxy.ts:1-15`, `vercel-proxy/README.md:98`).

## Consequências

- O backend pode migrar sem quebrar clientes que usam o host público.
- O hook e a CLI já usam o host público (`monkai_trace/integrations/claude_code.py:636`, `monkai_trace/cli.py:146`); os clientes SDK ainda usam a URL direta do Supabase (`monkai_trace/client.py:118`, `monkai_trace/async_client.py:41`), o que anula o benefício para eles até #74.
- O proxy vira ponto de falha adicional: precisa de timeout e erro estruturado (#81).

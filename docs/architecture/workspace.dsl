workspace "MonkAI Trace" "Modelo C4 do SDK monkai-trace (revisao 2026-12-05, commit 3bcee10)." {

    !identifiers hierarchical

    model {
        dev = person "Desenvolvedor de agente" "Instrumenta agentes Python (OpenAI Agents, LangChain, MonkAI Agent, logging) com o SDK."
        codingUser = person "Usuario de coding assistant" "Usa Claude Code, Codex, Grok, Cline, Copilot ou OpenClaw; o hook envia as sessoes."

        assistants = softwareSystem "Coding assistants locais" "Gravam transcripts em disco: ~/.claude, $CODEX_HOME, $GROK_HOME, globalStorage do Cline, workspaceStorage do Copilot, ~/.openclaw." "External"
        github = softwareSystem "GitHub API" "Uso de Copilot por organizacao (orgs/{org}/copilot/usage)." "External"
        pypi = softwareSystem "PyPI" "Distribui o pacote monkai-trace (wheel py3-none-any)." "External"

        hub = softwareSystem "MonkAI Hub" "Ingestao, consulta e painel de traces; regras de anonimizacao por tenant." "External" {
            api = container "monkai-api" "Edge function Supabase: /v1/records, /v1/logs, /v1/sessions, /v1/anonymization-rules, topology." "Supabase Edge Functions" "External"
        }

        trace = softwareSystem "MonkAI Trace" "SDK e CLI de observabilidade de agentes de IA." {
            sdk = container "monkai_trace (SDK)" "Clientes sync/async, anonimizador baseline, integracoes de framework." "Python >=3.8, requests, aiohttp, pydantic" {
                client = component "MonkAIClient" "Cliente sync: upload em chunks de 100, retry 2^n, dedup, query/export, sessoes." "monkai_trace/client.py"
                asyncClient = component "AsyncMonkAIClient" "Espelho async do cliente (semantica de retry diferente)." "monkai_trace/async_client.py"
                anonymizer = component "BaselineAnonymizer + RulesClient" "Redige PII em msg (email, CPF, CNPJ, cartao, telefone, IP); regras do tenant com cache, fail-closed." "monkai_trace/anonymizer/"
                runHooks = component "MonkAIRunHooks" "Hooks do OpenAI Agents SDK: monta registros, batch de 10, flush async." "monkai_trace/integrations/openai_agents.py"
                frameworks = component "Integracoes de framework" "LangChain, MonkAI Agent, logging handler, Bot Framework." "monkai_trace/integrations/"
                tracers = component "Tracers de transcript" "ClaudeCode/Codex/Grok/Cline/Copilot/OpenClaw: leem transcripts, agrupam turnos, offset com flock." "monkai_trace/integrations/claude_code.py e irmaos"
            }
            cli = container "monkai-trace CLI" "Subcomandos claude-hook, codex-hook, grok-hook, install-hook, uninstall-hook, watch, upload-session, upload-project." "Python, argparse" "CLI"
            proxy = container "vercel-proxy" "Fachada publica api.monkai.com.br/trace/* que remove o prefixo e repassa ao monkai-api." "TypeScript, Vercel Edge"
        }

        dev -> trace.sdk "Importa e instrumenta o agente" "Python import"
        codingUser -> trace.cli "Instala e dispara hooks (Stop, SessionEnd)" "CLI"
        trace.cli -> trace.sdk "Usa os tracers" "Python"
        trace.sdk.tracers -> assistants "Le transcripts JSONL/JSON" "Filesystem"
        trace.sdk.tracers -> github "Le uso de Copilot" "HTTPS/JSON"
        trace.sdk.tracers -> trace.sdk.client "Envia turnos" "Python"
        trace.sdk.runHooks -> trace.sdk.client "Faz upload em batch (sync dentro de async)" "Python"
        trace.sdk.frameworks -> trace.sdk.client "Faz upload de registros e logs" "Python"
        trace.sdk.client -> trace.sdk.anonymizer "Anonimiza msg antes do envio" "Python"
        trace.sdk.asyncClient -> trace.sdk.anonymizer "Anonimiza msg antes do envio" "Python"
        trace.sdk.anonymizer -> trace.proxy "Busca regras do tenant (quando rules_url definido)" "HTTPS/JSON, Bearer tk_"
        trace.sdk.client -> hub.api "Envia e consulta registros por default (direto no Supabase)" "HTTPS/JSON, Bearer tk_"
        trace.sdk.asyncClient -> hub.api "Envia registros por default (direto no Supabase)" "HTTPS/JSON, Bearer tk_"
        trace.sdk.tracers -> trace.proxy "Hook envia sessoes (base default do hook)" "HTTPS/JSON, Bearer tk_"
        trace.proxy -> hub.api "Repassa /trace/* sem auth propria" "HTTPS"

        deploymentEnvironment "Producao" {
            deploymentNode "Maquina do usuario" "Dev local, servidor ou Azure Function do consumidor" "macOS/Linux" {
                containerInstance trace.sdk
                containerInstance trace.cli
            }
            deploymentNode "Vercel" "Edge network" "Vercel Edge" {
                containerInstance trace.proxy
            }
            deploymentNode "Supabase" "Projeto do Hub" "Supabase" {
                containerInstance hub.api
            }
        }
    }

    views {
        systemContext trace "Contexto" {
            include *
            autolayout lr
        }
        container trace "Containers" {
            include *
            autolayout lr
        }
        component trace.sdk "Componentes_SDK" {
            include *
            autolayout lr
        }
        deployment trace "Producao" "Deployment" {
            include *
            autolayout lr
        }
        styles {
            element "Person" {
                shape Person
            }
            element "External" {
                background #999999
                color #ffffff
            }
        }
    }
}

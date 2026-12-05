# monkai-trace

SDK Python e CLI de observabilidade de agentes (pacote PyPI `monkai-trace`), mais o proxy `vercel-proxy/`.

- Arquitetura, modelo C4, gaps e roadmap: `docs/architecture/` (`README.md` + `workspace.dsl`, ADRs em `docs/architecture/adr/`). Atualizar junto quando mudar container, rota, env ou default de URL.
- Base e branch de release: `main` (publish no PyPI em push que altera `pyproject.toml`, ver `.github/workflows/publish.yml`).

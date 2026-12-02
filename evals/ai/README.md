# Casos de "Investigar con IA"

Trazas reales de prod con lo que la investigación tiene que encontrar (`expected`). Viven acá porque prueban
sobre todo lo que arma trace-lens: la cadena, sus señales, `guide` y `/logs`. Cada falla que la IA no resolvió
bien deja su caso, y cada cambio de la cadena o del prompt se mide contra todos.

Tienen datos de prod (ids de trazas y de entidades, descripciones de código de los repos de Bitbucket): el repo
es privado y así tiene que quedar.

El runner está en front-infra (`scripts/trace-ai-eval.ts`), porque prueba el agente del panel con estos datos.
Se corre en monobuntu, en un contenedor `node:22-slim` en la red `monitoring-agent`, con credenciales de
Bedrock que carga el usuario:

    node --experimental-strip-types --no-warnings scripts/trace-ai-eval.ts \
      --cases <trace-lens>/evals/ai/cases.json --models sonnet-5-5 --trace-lens http://trace-lens:7500

La cadena de cada traza se guarda la primera vez (`.trace-ai-eval/chains/`); `--refresh` la vuelve a pedir
(hace falta después de cambiar trace-lens).

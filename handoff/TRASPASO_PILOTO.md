# Traspaso: piloto del registro de decisiones (estado al 14 de diciembre de 2026, tarde)

Protocolo y hoja de seguimiento: https://claude.ai/artifact/2s4RV79d62SH6EvoTkgzv7
(Codex no puede editar ese documento: las filas se llenan a mano.)

## Decisiones

| # | Decisión | Proyecto en v4 | Aceptada | ¿Sigues la recomendación? |
|---|---|---|---|---|
| 1 | Migrar a modelos 5.5 o quedarse | `9010f72b-8d92-45a8-b25b-7e562051009f` | No (0 predicciones) | Sin decidir |
| 2 | Juez nocturno con vista completa | `f4e39f47-5c7d-477b-bdf3-e75c11b18992` | No (0 predicciones) | Sin decidir |
| 3 | PR de la rúbrica de Gate A | `4cbd6228-9b21-44d8-a106-bb71c9d62840` | No (C6 no verificable) | Sí |
| 4 | Activar o no la caché de respuestas | `ea2fc3d5-fe2e-4ff0-b103-02aec7d1faf6` | No (C6 no verificable) | Sí |
| 5 | Hacer del juez por requisito una condición de Gate A | — | Pendiente | — |

El día 0 es la fecha en que se finaliza la decisión 5. Las mediciones son el día 30 y el día 90 (consultas SQL en el protocolo).

## Vencimientos: registrar el resultado en «Pending review» de cada proyecto

| Fecha | Decisión | Predicción |
|---|---|---|
| 15 dic 2026 | 4 | C2: prueba de que dos proyectos con el mismo prompt dan claves de caché distintas (PR 146) |
| 16 dic 2026 | 4 | C3: doble cobro de la caché corregido (PR 146) |
| 17 dic 2026 | 4 | C1: el registro sombra produce líneas en corridas reales (`mas/cache_shadow/cache_shadow.jsonl`) |
| 21 dic 2026 | 3 | C1: los 12 casos clasificados como fallo real o fallo falso |
| 22 dic 2026 | 3 | C2: archivo de sinónimos creado |
| 28 dic 2026 | 3 | C6: etiqueta de commit para revertir, si se hace el PR de la rúbrica |
| 10 ene 2027 | 4 | C5: tasa de aciertos ≥ 10 %; C6: mediana entre repeticiones < 300 s |
| 1 feb 2027 | 3 | C4: gasto ≤ 9 USD; C5: decisión sobre el PR de la rúbrica |

Para C5 y C6 de la decisión 4, desde `mas/`:
`docker compose exec app python tools/cache_shadow_report.py cache_shadow/cache_shadow.jsonl`

## Trabajo abierto

- **PR 146** fusionado el 14 de diciembre de 2026 (`main` = `96a0b4d`). Ya cumple C2 y C3 de la decisión 4 en cuanto el app corre con ese build.
- **Si `docker compose up` falla con `mkdir /run/desktop/mnt/host/c: file exists`**: es Docker Desktop, no el código. Cerrar Docker Desktop (Quit), `wsl --shutdown`, abrirlo de nuevo, volver a poner `$env:V4_GIT_SHA = git rev-parse HEAD` y repetir `docker compose up -d --force-recreate app`.
- **Decisión 5**: brief listo (`piloto_decision5_brief.md`; el dueño lo tiene). Fecha 15 de enero de 2027, presupuesto 2 USD. Reporte estándar, salida en inglés, build `96a0b4d`.
- **Analizar la decisión 5** (lo que Codex debe hacer cuando el dueño le pase los archivos):
  1. Leer `estado5.json`, `budget5.json` y `predicciones5.json` (vienen en UTF-16). Confirmar que el build del proyecto es `96a0b4d`.
  2. Listar las predicciones válidas (indicador, comparador, umbral, fecha, probabilidad, dueño) y las candidatas rechazadas con su motivo. Anotar si el límite de 5 (`over_prediction_limit`) dejó fuera algún pronóstico de resultado.
  3. Proponer, sin decidir, el valor de cada columna de la fila 5: predicciones, aceptadas, cambio menor, reescritas, no verificables, aceptada (sí/no), costo y notas. El dueño decide y llena la hoja.
  4. Preguntar al dueño si sigue la recomendación. Si la sigue y eso implica código, proponer el PR; no escribirlo sin su visto bueno.
  5. Ninguna corrida pagada (incluido `python -m evals.rejudge --spend`) sin el visto bueno explícito del dueño en ese momento. La estimación sin `--spend` es gratis: unos 0.76 USD por corrida sobre las 12 salidas del Gate A del PR 145.
- **Día 0** del piloto = la fecha de finalización de la decisión 5; anotarla en el protocolo. Mediciones el día 30 y el día 90.
- **Después de cada corrida**, desde `mas/`:
  - `$id="<id del proyecto>"`
  - `Invoke-RestMethod "http://localhost:8010/projects/$id/predictions" | ConvertTo-Json -Depth 20 | Out-File prediccionesN.json`
  - `Invoke-RestMethod "http://localhost:8010/projects/$id/budget" | ConvertTo-Json -Depth 20 | Out-File budgetN.json`
  - `Invoke-RestMethod "http://localhost:8010/projects/$id/state" | ConvertTo-Json -Depth 30 | Out-File estadoN.json`
  - Los archivos salen en UTF-16; el `â¥` en lugar de `≥` viene de PowerShell 5, no de lo guardado.
- **Veredicto (paso 5 del protocolo)**: por cada predicción, ¿se puede decir sí o no en su fecha sin interpretar? ¿mismo indicador, comparador y umbral? ¿fecha < 2 semanas y probabilidad < 0.15 de cambio? Una no verificable cuenta como reescrita y la decisión queda no aceptada.

## Observado y sin cambiar (decisión del dueño)

- El límite de 5 predicciones deja fuera los criterios que no son `hard_gate`; en las decisiones 3 y 4 cayó justo el pronóstico de resultado.
- Todas las predicciones salen con probabilidad 0.6 y dueño vacío.
- G01 y G09 fallan el dominio en Gate A desde antes del PR 144.
- El eval nocturno está desactivado y sin cuota desde el 22 de octubre de 2026.
- Borrar de `mas/` los JSON exportados (`estado*`, `predicciones*`, `budget*`); no subirlos.

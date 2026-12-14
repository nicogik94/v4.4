NOMBRE DEL PROYECTO
Piloto 5 — Juez por requisito como condición de Gate A

BRIEF
Decidir si hago del juez por requisito una condición de Gate A (en lugar del juez holístico de hoy, o además de él), o si Gate A se queda como está.

Cómo funciona hoy (verificado en el código, commit 96a0b4d):
- Gate A califica cada uno de los 12 casos golden con ocho chequeos deterministas y un juez (claude-sonnet-4-6). El juez da una sola nota holística de 0 a 100 y debe ser al menos 65. Un caso pasa si cumple los ocho; Gate A pasa con al menos el 75 % de los casos. Una corrida de Gate A cuesta unos 4.31 USD.
- El juez por requisito ya existe, pero solo fuera de Gate A: corre con evals/rejudge.py sobre salidas ya guardadas, sin volver a correr el flujo. Para cada requisito del caso (cada framework, cada término que la estrategia debe mencionar y cada término que no debe mencionar) responde "presente" o "ausente" y, si dice presente, copia de uno a tres pasajes de la salida. El código comprueba que cada pasaje exista en lo que el juez recibió; si no lo encuentra, el requisito no cuenta. Además califica de 1 a 5 cuatro aspectos de calidad.
- Su nota es provisional: 0.4 × calidad + 0.6 × cobertura, con tope de 60 si el dominio está mal y de 40 si recomienda un término prohibido. Ni los pesos, ni los topes, ni el mínimo de 65 están fijados para este juez.

Lo que ya sé:
- El juez holístico casi no distingue entre casos. En el Gate A del PR 145 (commit a4a3555) dio 91 a 9 de los 12 casos, 94 a uno, 89 a otro y 82 a G12. Dio 91 a G01 con el dominio equivocado. Ningún caso falló por el juez; los dos que fallaron (G01 y G09) fallaron por el dominio.
- En corridas anteriores, el juez holístico afirmó cosas que no estaban en la salida y dio 91 a un caso cuya propia justificación decía que faltaba un elemento requerido.
- El juez por requisito tiene fallas de forma conocidas, vistas en las salidas con las que se diseñó: copia nombres de claves JSON dentro de los pasajes, a veces rompe su propio JSON (lo que da 0 al caso) y copia pasajes casi textuales que el código no encuentra. Esas fallas reflejan cómo cita el juez, no la calidad de la salida.
- El código comprueba que el pasaje exista, no que pruebe el requisito: en un caso dio por presente un framework con un pasaje que solo nombraba otros.
- Ya está escrito el criterio para promoverlo a Gate A, a medir sobre salidas que no se usaron para ajustarlo: dos corridas con el mismo prompt coinciden en pasa/no pasa en todos los casos, y ningún caso falla solo por cómo citó el juez. Las salidas guardadas del Gate A del PR 145 no se usaron para ajustarlo.
- Correrlo sobre esas 12 salidas cuesta unos 0.76 USD por corrida (estimación de rejudge.py, sin llamar a ningún proveedor). El script exige un tope de seguridad de unos 15 USD por corrida, porque calcula el peor caso con todos los reintentos; el gasto esperado es el típico.

Qué sería éxito:
- Si lo adopto: Gate A falla cuando de verdad falta un requisito o la salida es mala, y no falla por cómo cita el juez. El criterio de promoción se cumple antes de cambiar Gate A.
- Si no lo adopto: la decisión queda escrita con el resultado de medir ese criterio, no con una suposición.
- Cualquier cambio a Gate A deja claro qué pesos, topes y mínimo se usan, y quién los fijó.
- Gasto para decidir: solo las corridas del juez sobre salidas ya guardadas. Ninguna corrida nueva de Gate A solo para esta decisión.

Lo que no quiero: ajustar el prompt o la fórmula del juez mirando las mismas salidas con las que se va a medir, ni un Gate A que se vuelva más estricto por fallas de formato del juez y no por la calidad de la salida.

DATOS (campo opcional)
Fecha en que espero saber el resultado: 15 de enero de 2027
Presupuesto máximo de evaluación para esta decisión: 2 USD

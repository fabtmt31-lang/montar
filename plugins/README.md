# Modules montar à installer

| Module | Version | Ce qu'il fait |
|---|---|---|
| Pluie | 1.4.2 | La vidéo semble filmée sous la pluie : gouttes sur l'objectif ou une vitre, image assombrie, pluie qui tombe, brume, éclairs. |
| Mix Flash | 1.4.0 | Découpe des vidéos en extraits mélangés au hasard, avec fondus au blanc ou au noir et éclats lumineux. |
| Super 8 | 1.1.0 | La vidéo semble tournée en Super 8 : pellicule, grain, poussières, fenêtre de projection, cadence 18 i/s, bruit de projecteur, son de pellicule et pleurage (montar 1.15 et plus). |

Chaque module est proposé sous deux formes, au contenu identique. Ils sont écrits pour
l'API 1.4 de montar.

## Installation directe (`.montar-module`)

`pluie-1.4.2.montar-module`, `mixflash-1.4.0.montar-module`, `super8-1.1.0.montar-module`

Dans montar : **Préférences → Extensions → Installer un module**, puis choisir le fichier.

## Archive `.tar.gz`

`pluie-1.4.2.tar.gz`, `mixflash-1.4.0.tar.gz`, `super8-1.1.0.tar.gz`

1. Extraire l'archive : on obtient un dossier (`pluie/`, `mixflash/` ou `super8/`).
2. Dans montar : **Préférences → Extensions → Installer un module**, puis choisir ce
   dossier.

## Sources

`examples/modules/pluie` et `examples/modules/super8` sur la branche
`claude/exciting-johnson-u9hw9h`, `examples/modules/mixflash` sur la branche
`claude/vigilant-ritchie-7h83oe`.

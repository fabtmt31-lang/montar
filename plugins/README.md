# Modules montar à installer

| Archive | Module | Version | Ce qu'il fait |
|---|---|---|---|
| `pluie-1.4.2.tar.gz` | Pluie | 1.4.2 | La vidéo semble filmée sous la pluie : gouttes sur l'objectif ou une vitre, image assombrie, pluie qui tombe, brume, éclairs. |
| `mixflash-1.4.0.tar.gz` | Mix Flash | 1.4.0 | Découpe des vidéos en extraits mélangés au hasard, avec fondus au blanc ou au noir et éclats lumineux. |
| `super8-1.0.0.tar.gz` | Super 8 | 1.0.0 | La vidéo semble tournée en Super 8 : pellicule, grain, poussières, fenêtre de projection, cadence 18 i/s, bruit de projecteur. |

Modules écrits pour l'API 1.4 de montar.

## Installation

1. Extraire l'archive : on obtient un dossier (`pluie/`, `mixflash/` ou `super8/`).
2. Dans montar : **Préférences → Extensions → Installer un module**, puis choisir ce
   dossier.

montar n'installe directement que les archives `.montar-module`. Pour en faire une à partir
du dossier extrait : `montar --pack-module pluie`.

Sources : `examples/modules/pluie` et `examples/modules/super8` sur cette branche,
`examples/modules/mixflash` sur la branche `claude/vigilant-ritchie-7h83oe`.

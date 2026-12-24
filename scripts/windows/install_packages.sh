#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installe les paquets MSYS2 aux versions d'une liste (« nom version » par ligne, le format de
# « pacman -Q »), repris dans l'archive de MSYS2. Un paquet introuvable n'arrête rien : il est
# signalé et l'étape suivante du workflow installe sa dernière version.
#   bash scripts/windows/install_packages.sh scripts/windows/msys2-versions.txt
set -uo pipefail

list=${1:?liste des versions}
base=https://repo.msys2.org/mingw/ucrt64
if ! grep -q '^mingw-' "$list" 2>/dev/null; then
    echo "::warning::aucune version figée ($list) : dernières versions installées"
    exit 0
fi
cache=$(mktemp -d)
sed 's/\r$//' "$list" | awk -v base="$base" -v dir="$cache" '/^mingw-/ {
    file = $1 "-" $2 "-any.pkg.tar.zst"; remote = file; gsub(/~/, "%7E", remote)
    print "url = \"" base "/" remote "\"\noutput = \"" dir "/" file "\"" }' > "$cache/urls"
curl --parallel --parallel-max 8 --fail --silent --show-error --location --retry 3 \
     --config "$cache/urls" || echo "::warning::des paquets figés manquent dans l'archive MSYS2"
if ! pacman -U --needed --noconfirm "$cache"/*.pkg.tar.zst; then
    echo "::warning::versions figées inutilisables : dernières versions installées"
fi
rm -rf "$cache"

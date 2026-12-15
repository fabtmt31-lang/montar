#!/bin/sh
# Dépose des fichiers dans la « release » GitHub d'une étiquette vX.Y.Z (créée au besoin,
# avec les nouveautés de debian/changelog). montar consulte la dernière release pour
# proposer la mise à jour (Préférences → Mises à jour). Appelé par la CI Linux et Windows.
#   GH_TOKEN=… scripts/publish-release.sh v1.17.0 fichier…
set -eu
cd "$(dirname "$0")/.."
tag="$1"
shift
version="${tag#v}"
code=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' src/montar/__init__.py)
if [ "$version" != "$code" ]; then
  echo "étiquette $tag différente de la version du code ($code)" >&2
  exit 1
fi
if ! gh release view "$tag" >/dev/null 2>&1; then
  notes=$(mktemp)
  "${PYTHON:-python3}" scripts/release_notes.py "$version" > "$notes"
  # les deux CI (Linux, Windows) peuvent la créer en même temps : l'une des deux échoue
  gh release create "$tag" --verify-tag --title "montar $version" --notes-file "$notes" \
    || gh release view "$tag" >/dev/null
  rm -f "$notes"
fi
gh release upload "$tag" "$@" --clobber

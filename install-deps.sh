#!/usr/bin/env bash
# Installe les dépendances Python des workflows.
#
#   bash install-deps.sh requirements.txt [requirements-tradingview.txt ...]
#
# Pour chaque fichier : PyPI d'abord ; en cas d'échec (PyPI injoignable,
# version retirée...), installation depuis la copie de secours vendor/, sans
# aucun accès réseau. Le basculement est signalé par un avertissement jaune
# dans le résumé du run GitHub Actions.
#
# vendor/ contient les paquets (.whl) pour le runner GitHub : Linux x86_64,
# Python 3.12. Après tout changement de version dans un requirements*.txt,
# le régénérer avec :
#
#   rm -f vendor/*.whl && pip download --only-binary=:all: \
#     --python-version 3.12 --implementation cp --abi cp312 --abi abi3 --abi none \
#     --platform manylinux_2_39_x86_64 --platform manylinux_2_34_x86_64 \
#     --platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 \
#     --platform manylinux2014_x86_64 --platform manylinux1_x86_64 --platform any \
#     -r requirements.txt -r requirements-tradingview.txt -d vendor/

set -uo pipefail
cd "$(dirname "$0")"

# Confort seulement : si PyPI est en panne, on garde le pip du runner.
python -m pip install --upgrade pip \
  || echo "::warning title=Dépendances::Mise à jour de pip impossible — on continue avec la version installée."

for req in "$@"; do
  echo "── $req : installation depuis PyPI"
  if python -m pip install -r "$req"; then
    continue
  fi

  echo "::warning title=Dépendances::PyPI a échoué pour $req — installation depuis la copie de secours vendor/"
  if ! python -m pip install --no-index --find-links vendor/ -r "$req"; then
    echo "::error title=Dépendances::Échec aussi depuis vendor/ pour $req"
    exit 1
  fi
done

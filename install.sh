#!/usr/bin/env sh
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"

WP_PORT="${WP_PORT:-8080}"
WP_BIND_HOST="${WP_BIND_HOST:-127.0.0.1}"

say() {
  printf '[Warranty] %s\n' "$1"
}

fail() {
  printf '[Warranty] Erreur : %s\n' "$1" >&2
  exit 1
}

generate_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  elif [ -r /dev/urandom ]; then
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n'
    printf '\n'
  else
    fail "Impossible de generer une cle aleatoire (installez openssl ou python3)."
  fi
}

install_docker() {
  OS="$(uname -s)"
  if [ "$OS" = "Linux" ]; then
    say "Docker n'est pas installe. Tentative d'installation automatique..."
    if ! command -v curl >/dev/null 2>&1; then
      fail "Installez Docker puis relancez ./install.sh : https://docs.docker.com/engine/install/"
    fi
    if [ "$(id -u)" -eq 0 ]; then
      curl -fsSL https://get.docker.com | sh
      if command -v systemctl >/dev/null 2>&1; then
        systemctl enable --now docker || true
      fi
    elif command -v sudo >/dev/null 2>&1; then
      curl -fsSL https://get.docker.com | sudo sh
      if command -v systemctl >/dev/null 2>&1; then
        sudo systemctl enable --now docker || true
      fi
      sudo usermod -aG docker "$USER" || true
    else
      fail "Droits administrateur requis pour installer Docker : https://docs.docker.com/engine/install/"
    fi
  elif [ "$OS" = "Darwin" ]; then
    if command -v brew >/dev/null 2>&1; then
      say "Installation de Docker Desktop via Homebrew..."
      brew install --cask docker
      open -a Docker || true
      say "Attendez que Docker Desktop soit pret, puis relancez ./install.sh si besoin."
    else
      fail "Installez Docker Desktop pour macOS : https://www.docker.com/products/docker-desktop/"
    fi
  else
    fail "Systeme non reconnu. Installez Docker : https://docs.docker.com/get-docker/"
  fi
}

if ! command -v docker >/dev/null 2>&1; then
  install_docker
fi

if ! docker info >/dev/null 2>&1; then
  if command -v systemctl >/dev/null 2>&1 && [ "$(uname -s)" = "Linux" ]; then
    if [ "$(id -u)" -eq 0 ]; then
      systemctl enable --now docker || true
    elif command -v sudo >/dev/null 2>&1; then
      sudo systemctl enable --now docker || true
    fi
  fi
  docker info >/dev/null 2>&1 || fail "Le service Docker n'est pas demarre. Lancez Docker puis relancez ./install.sh."
fi

if ! docker compose version >/dev/null 2>&1; then
  fail "Le plugin 'docker compose' est manquant. Mettez a jour Docker puis relancez ./install.sh."
fi

SETUP_KEY_CREATED=""
if [ ! -f .env ]; then
  say "Creation du fichier .env local avec des cles secretes uniques..."
  ANCHOR_KEY="$(generate_secret)"
  SECRET_KEY="$(generate_secret)"
  SETUP_KEY="$(generate_secret)"
  SETUP_KEY_CREATED="$SETUP_KEY"
  umask 077
  cat > .env <<EOF
WP_MODE=production
WP_ENV=production
WP_JOURNAL_ANCHOR_KEY=${ANCHOR_KEY}
WP_SECRET_KEY=${SECRET_KEY}
WP_SETUP_KEY=${SETUP_KEY}
WP_PORT=${WP_PORT}
WP_BIND_HOST=${WP_BIND_HOST}
WP_PUBLIC_URL=http://localhost:${WP_PORT}
WP_COOKIE_SECURE=true
WP_BACKUP_INTERVAL_SECONDS=86400
WP_BACKUP_RETENTION=14
EOF
  chmod 600 .env
  say "Fichier .env cree (garde uniquement sur cette machine, jamais envoye sur Git)."
else
  say "Fichier .env existant detecte : conservation des cles actuelles."
  SAVED_PORT="$(grep -E '^WP_PORT=' .env | tail -n 1 | cut -d= -f2- || true)"
  if [ -n "$SAVED_PORT" ]; then
    WP_PORT="$SAVED_PORT"
  fi
fi

say "Construction et demarrage de Warranty (demarrage automatique actif au redemarrage)..."
docker compose -f docker-compose.local.yml up -d --build

URL="http://localhost:${WP_PORT}"
say "Attente du demarrage sur ${URL}/health..."
READY=0
ATTEMPT=0
while [ "$ATTEMPT" -lt 60 ]; do
  if command -v curl >/dev/null 2>&1; then
    if curl --fail --silent "http://127.0.0.1:${WP_PORT}/health" >/dev/null 2>&1; then
      READY=1
      break
    fi
  elif command -v python3 >/dev/null 2>&1; then
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${WP_PORT}/health', timeout=2).read()" >/dev/null 2>&1; then
      READY=1
      break
    fi
  fi
  ATTEMPT=$((ATTEMPT + 1))
  sleep 2
done

if [ "$READY" -ne 1 ]; then
  fail "Warranty n'a pas repondu a temps. Verifiez les journaux : docker compose -f docker-compose.local.yml logs"
fi

say "Warranty est pret : ${URL}"
if [ -n "$SETUP_KEY_CREATED" ]; then
  say "Premier lancement : ouvrez ${URL} pour creer votre espace entreprise."
  say "Cle d'installation (WP_SETUP_KEY) enregistree dans .env : ${SETUP_KEY_CREATED}"
fi
if command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$URL" >/dev/null 2>&1 || true
elif command -v open >/dev/null 2>&1; then
  open "$URL" >/dev/null 2>&1 || true
fi

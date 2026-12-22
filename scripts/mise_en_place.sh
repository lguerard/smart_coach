#!/usr/bin/env bash
# Met Smart Coach a jour et relie le message du matin a Ollama.
#
#   bash scripts/mise_en_place.sh
#
# A lancer sur le serveur, depuis le dossier du projet. Peut etre relance
# sans risque : ce qui est deja en place n'est pas refait.
#
#   1. copie de la base (data/db/avant-maj-<date>.db)
#   2. git pull, puis construction et demarrage des conteneurs
#   3. le worker, qui ecrit le message du matin, joint-il Ollama ? Sinon :
#      cherche le bon reseau Docker, l'essaie, et l'enregistre
#   4. essai du message du jour : affiche seulement, ni garde ni envoye
#
# Le docker-compose.override.yml existant n'est jamais modifie : le reglage
# va dans docker-compose.ollama.yml, ajoute a COMPOSE_FILE dans .env.
set -euo pipefail

WEB=smart_coach-web
WORKER=smart_coach-worker
EXTRA=docker-compose.ollama.yml

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
stop() { printf '\n\033[31mArret :\033[0m %s\n' "$*" >&2; exit 1; }

main() {
    cd "$(dirname "${BASH_SOURCE[0]}")/.."

    command -v git >/dev/null || stop "git est introuvable."
    docker compose version >/dev/null 2>&1 || stop "docker compose est introuvable."
    docker info >/dev/null 2>&1 || stop "Docker ne repond pas (droits ? essaie avec sudo)."
    [ -f .env ] || stop ".env est introuvable dans $(pwd)."

    say "1. Copie de la base"
    if [ -f data/db/smart_coach.db ]; then
        copy="avant-maj-$(date +%Y%m%d-%H%M%S).db"
        # Par SQLite, pas cp : une base ouverte se copie mal.
        docker compose run --rm --no-deps -T "$WORKER" python -c "
import sqlite3
a = sqlite3.connect('data/db/smart_coach.db'); b = sqlite3.connect('data/db/$copy')
a.backup(b); b.close(); a.close()" </dev/null || stop "la base n'a pas pu etre copiee, rien n'a ete change."
        ok "data/db/$copy"
    else
        warn "pas encore de base ici, rien a copier"
    fi

    say "2. Mise a jour"
    branch=$(git rev-parse --abbrev-ref HEAD)
    [ "$branch" = main ] || stop "tu es sur la branche $branch : fais « git checkout main » d'abord."
    git pull --ff-only || stop "git pull a echoue (fichiers modifies ici ? « git status » le dira)."
    docker compose up -d --build
    # Le temps que le worker demarre.
    for _ in $(seq 15); do in_worker true 2>/dev/null && break; sleep 2; done
    in_worker true 2>/dev/null || stop "le conteneur $WORKER ne demarre pas : docker compose logs $WORKER"
    ok "conteneurs a jour ($(git log -1 --format='%h, %cd' --date=format:'%d/%m %H:%M'))"

    say "3. Ollama pour le message du matin"
    url=$(in_worker printenv ASSISTANT_OLLAMA_URL || true)
    if [ -z "$url" ]; then
        warn "ASSISTANT_OLLAMA_URL est vide dans .env : le message reste ecrit comme avant."
        warn "Ajoute par exemple ASSISTANT_OLLAMA_URL=http://ollama:11434 puis relance ce script."
        exit 0
    fi
    if ! joins; then
        connect
    fi
    ready
    case "$state" in
        ok) ok "le worker joint Ollama, modele $detail" ;;
        modele) warn "Ollama repond, mais : $detail"; exit 1 ;;
        *) stop "le worker ne joint toujours pas $url ($detail). En attendant : Reglages > Qui ecrit le message > Claude." ;;
    esac

    say "4. Essai du message (affiche seulement ; une a cinq minutes)"
    if [ -t 0 ]; then
        read -r -p "  Lancer l'essai ? [O/n] " answer
        case "$answer" in [nN]*) answer=n ;; esac
        [ "$answer" = n ] && { ok "pas d'essai"; done_; return; }
    fi
    in_worker python run_coach.py --essai || warn "l'essai n'a rien donne (voir ci-dessus)."
    done_
}

done_() {
    say "Termine."
    echo "  Le prochain message du matin partira tout seul. Pour ecrire celui"
    echo "  d'aujourd'hui avec Ollama : bouton ↻ du message, sur l'accueil."
    echo "  Choix du redacteur : Reglages > Qui ecrit le message du matin."
}

in_worker() { docker compose exec -T "$WORKER" "$@" </dev/null; }

# state = ok | modele (Ollama repond, modele absent) | non ; detail = pourquoi
ready() {
    out=$(in_worker python -c "
import local_coach
good, why = local_coach.reachable()
print('ok' if good else 'modele' if 'absent' in why else 'non', why, sep='|')" 2>&1 | tail -n 1 || true)
    case "$out" in
        ok\|*|modele\|*|non\|*) state=${out%%|*}; detail=${out#*|} ;;
        *) state=non; detail="erreur dans le worker : ${out:-pas de reponse}" ;;
    esac
}
joins() { ready; [ "$state" != non ]; }

# answers <service> <url> : dit "ok", ou pourquoi Ollama ne repond pas de la.
answers() {
    docker compose exec -T "$1" python -c "
import socket, sys, urllib.parse, urllib.request
url = sys.argv[1]
name = urllib.parse.urlparse(url).hostname
try:
    socket.gethostbyname(name)
except OSError:
    sys.exit(print(f'nom {name} inconnu d ici'))
try:
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url + '/api/tags', timeout=6).read()
    print('ok')
except Exception as error:
    print(f'{name} trouve, mais pas de reponse : {getattr(error, \"reason\", error)}')" "$2" </dev/null 2>&1 | tail -n 1 || true
}

restart() {
    docker compose up -d
    for _ in $(seq 15); do in_worker true 2>/dev/null && break; sleep 2; done
}

networks_of() { docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{println $name}}{{end}}' "$1" 2>/dev/null || true; }

connect() {
    host=$(printf '%s' "$url" | sed -E 's#^[a-z]+://##; s#[/:].*$##')
    case "$host" in
        localhost|127.*)
            stop "$url designe le conteneur lui-meme. Mets http://host.docker.internal:11434 dans .env, puis relance." ;;
        host.docker.internal)
            save "    extra_hosts: [\"host.docker.internal:host-gateway\"]" "" "$WORKER"
            restart
            return ;;
    esac
    warn "le worker ne joint pas $url ($detail)"
    # Celui de l'adresse tourne-t-il ? Sinon, un autre Ollama peut-etre.
    names=$(docker ps --format '{{.Names}}' | { grep -i ollama || true; })
    status=$(docker inspect -f '{{.State.Status}}' "$host" 2>/dev/null || true)
    if [ -n "$status" ] && [ "$status" != running ]; then
        [ -n "$names" ] || stop "le conteneur $host existe mais ne tourne pas ($status). Demarre-le : docker start $host ; puis relance ce script."
        warn "le conteneur $host ne tourne pas ($status)"
    fi
    if [ -n "$names" ]; then
        echo "  Conteneurs Ollama qui tournent : $(tr '\n' ' ' <<<"$names")"
    else
        warn "aucun conteneur dont le nom contient « ollama » ne tourne"
    fi
    port=$(sed -nE 's#^[a-z]+://[^/:]+:([0-9]+).*$#\1#p' <<<"$url"); port=${port:-11434}
    # L'adresse reglee d'abord, puis les autres Ollama.
    urls=$( { echo "$url"; while read -r name; do
        [ -n "$name" ] && [ "$name" != "$host" ] && echo "http://$name:$port"
    done <<<"$names"; true; } )
    # Les reseaux du conteneur web (le chat), puis ceux des Ollama.
    candidates=$( { networks_of "$WEB"; while read -r name; do
        [ -n "$name" ] && networks_of "$name"
    done <<<"$names"; true; } | awk 'NF && !seen[$0]++' )
    for net in $candidates; do
        case "$net" in bridge|host|none) continue ;; esac
        added=
        if ! grep -qxF "$net" <<<"$(networks_of "$WORKER")"; then
            if ! error=$(docker network connect "$net" "$WORKER" 2>&1); then
                echo "  - $net : connexion refusee ($error)"
                continue
            fi
            added=1
        fi
        for try in $urls; do
            why=$(answers "$WORKER" "$try")
            echo "  - $net, $try : $why"
            [ "$why" = ok ] || continue
            [ "$try" = "$url" ] || change_url "$try"
            services="$WORKER"
            if [ "$(answers "$WEB" "$try")" != ok ] && ! grep -qxF "$net" <<<"$(networks_of "$WEB")"; then
                services="$WORKER $WEB"  # le chat aussi en a besoin
            fi
            if [ -n "$added" ] || [ "$services" != "$WORKER" ]; then
                [ -n "$added" ] || services="$WEB"
                save "    networks: [default, ollama_message]" "$net" "$services"
            fi
            restart
            return
        done
        [ -z "$added" ] || docker network disconnect "$net" "$WORKER" 2>/dev/null || true
    done
    stop "aucun Ollama ne repond. Copie-moi les lignes ci-dessus, avec la sortie de : docker ps -a | grep -i ollama
En attendant, le message du matin partira en version simple ; pour l'eviter : Reglages > Qui ecrit le message > Claude."
}

# change_url <url> : un autre Ollama repond, l'adresse de .env est perimee.
change_url() {
    warn "$url ne repond pas, mais $1 oui"
    if [ -t 0 ]; then
        read -r -p "  Mettre $1 dans .env (chat et message) ? [O/n] " answer
        case "$answer" in [nN]*) stop "adresse laissee telle quelle." ;; esac
    else
        stop "mets ASSISTANT_OLLAMA_URL=$1 dans .env, puis relance ce script."
    fi
    new=$(sed "s#^ASSISTANT_OLLAMA_URL=.*#ASSISTANT_OLLAMA_URL=$1#" .env)
    printf '%s\n' "$new" > .env
    grep -qxF "ASSISTANT_OLLAMA_URL=$1" .env || stop "ASSISTANT_OLLAMA_URL n'est pas dans .env (ailleurs dans ta configuration ?) : change-la a la main."
    url=$1
    ok "ASSISTANT_OLLAMA_URL=$1"
}

# save <ligne du service> <reseau externe, ou rien> <services>
save() {
    {
        echo "# Ecrit par scripts/mise_en_place.sh : le worker joint Ollama."
        echo "services:"
        for service in $3; do
            echo "  $service:"
            echo "$1"
        done
        if [ -n "$2" ]; then
            echo "networks:"
            echo "  ollama_message:"
            echo "    external: true"
            echo "    name: $2"
        fi
    } > "$EXTRA"
    current=$(sed -n 's/^COMPOSE_FILE=//p' .env | tail -n 1 | tr -d "\"'")
    if [ -z "$current" ]; then
        files=docker-compose.yml
        [ -f docker-compose.override.yml ] && files="$files:docker-compose.override.yml"
        # Sans saut de ligne final dans .env, la ligne se collerait a la precedente.
        [ -z "$(tail -c 1 .env)" ] || echo >> .env
        printf '\n# Fichiers compose charges (scripts/mise_en_place.sh)\nCOMPOSE_FILE=%s\n' "$files:$EXTRA" >> .env
    elif [[ ":$current:" != *":$EXTRA:"* ]]; then
        # cat, pas mv : .env garde ses droits.
        new=$(sed "s#^COMPOSE_FILE=.*#COMPOSE_FILE=$current:$EXTRA#" .env)
        printf '%s\n' "$new" > .env
    fi
    # Un COMPOSE_FILE du shell passerait devant celui de .env.
    unset COMPOSE_FILE
    docker compose config --quiet || stop "configuration refusee : regarde $EXTRA et la ligne COMPOSE_FILE de .env."
    ok "enregistre dans $EXTRA (et COMPOSE_FILE dans .env)"
}

# Tout est lu avant de commencer : git pull peut remplacer ce fichier.
main "$@"; exit

#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WORK=$ROOT/.state/work

usage() {
    cat <<'EOF'
Usage: sh lab.sh up [SERVICE ...]        # default: stable canary
       sh lab.sh check FILE              # Envoy --mode validate
       sh lab.sh run FILE                # validate, then install and restart primary Envoy
       sh lab.sh proxy SERVICE FILE      # sidecar-a, sidecar-b, sidecar-c, or egress
       sh lab.sh fault SERVICE [SETTING ... | clear]
       sh lab.sh admin /PATH [SERVICE]   # GET against an Envoy's loopback admin socket
       sh lab.sh compose ARGS ...        # project-scoped Compose commands
       sh lab.sh down                    # stop/remove lab containers and networks

Fault settings: status=503 delay_ms=3000 healthy=false reset=true
Settings are independent. Omit settings to inspect faults and counters.
EOF
}

fail() { printf '%s\n' "$*" >&2; exit 1; }
compose() { docker compose --project-directory "$ROOT" -f "$ROOT/compose.yaml" "$@"; }

admin() {
    admin_path=$1
    service=$2
    shift 2
    case "$admin_path" in /*) ;; *) fail 'Admin paths must start with /.' ;; esac
    container=$(compose ps -q "$service")
    [ -n "$container" ] || fail "$service is not running. Inspect: sh lab.sh compose logs $service"
    docker run --rm --network "container:$container" curlimages/curl:8.17.0 \
        --globoff --noproxy '*' --fail --silent --show-error --max-time 5 "$@" "http://127.0.0.1:9901$admin_path"
}

validate() {
    [ -f "$1" ] || fail "Configuration not found: $1"
    staging=$(mktemp -d "$WORK/check.XXXXXX")
    candidate=$staging/envoy.yaml
    trap 'rm -f -- "$candidate"; rmdir -- "$staging"' 0
    trap 'exit 1' HUP INT TERM
    cp -- "$1" "$candidate"
    compose run --rm --no-deps -T envoy --mode validate -c "/etc/envoy/study/${candidate#"$WORK/"}"
}

command=${1:-help}
case "$command" in help|-h|--help) usage; exit 0 ;; esac
shift
command -v docker >/dev/null 2>&1 || fail 'Docker with the Compose v2 plugin is required.'
mkdir -p "$WORK" "$ROOT/.state/certs" "$ROOT/.state/xds" "$ROOT/.state/xds-server"

case "$command" in
    up)
        [ "$#" -gt 0 ] || set -- stable canary
        compose up -d --wait --wait-timeout 60 "$@"
        ;;
    check)
        [ "$#" -eq 1 ] || fail 'Usage: sh lab.sh check FILE'
        validate "$1"
        ;;
    run)
        [ "$#" -eq 1 ] || fail 'Usage: sh lab.sh run FILE'
        validate "$1"
        mv -- "$candidate" "$WORK/envoy.yaml"
        compose up -d --force-recreate envoy
        admin /ready envoy --retry 10 --retry-connrefused --retry-delay 1
        ;;
    proxy)
        [ "$#" -eq 2 ] || fail 'Usage: sh lab.sh proxy SERVICE FILE'
        proxy=$1
        case "$proxy" in sidecar-a|sidecar-b|sidecar-c|egress) ;; *) fail "Unknown auxiliary Envoy: $proxy" ;; esac
        validate "$2"
        mv -- "$candidate" "$WORK/$proxy.yaml"
        app=
        case "$proxy" in sidecar-*) app=app-${proxy#sidecar-} ;; esac
        running_app=
        if [ -n "$app" ]; then running_app=$(compose ps -q "$app"); fi
        if [ -n "$(compose ps -aq "$proxy")" ]; then
            compose restart "$proxy"
        else
            compose up -d "$proxy"
        fi
        if [ -n "$running_app" ]; then
            compose up -d --force-recreate --no-deps --wait --wait-timeout 60 "$app"
        fi
        admin /ready "$proxy" --retry 10 --retry-connrefused --retry-delay 1
        ;;
    fault)
        [ "$#" -gt 0 ] || fail 'Usage: sh lab.sh fault SERVICE [SETTING ... | clear]'
        service=$1
        shift
        case "$service" in stable|canary|app-a|app-b|app-c) ;; *) fail "No HTTP fault controller for: $service" ;; esac
        compose exec -T "$service" python /fixtures/httpctl.py "$@"
        ;;
    admin)
        [ "$#" -ge 1 ] && [ "$#" -le 2 ] || fail 'Usage: sh lab.sh admin /PATH [SERVICE]'
        admin "$1" "${2:-envoy}"
        ;;
    compose)
        compose "$@"
        ;;
    down)
        [ "$#" -eq 0 ] || fail 'Usage: sh lab.sh down'
        compose --profile '*' down --remove-orphans
        ;;
    *) usage >&2; exit 2 ;;
esac

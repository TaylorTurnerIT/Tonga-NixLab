#!/usr/bin/env bash
set -euo pipefail
umask 077

SKYRIM_PR_BOT_STATE_ROOT="${SKYRIM_PR_BOT_STATE_ROOT:-/var/lib/skyrim-pr-bot}"
export HOME="${SKYRIM_PR_BOT_HOME:-${SKYRIM_PR_BOT_STATE_ROOT}/home}"
export GH_CONFIG_DIR="${GH_CONFIG_DIR:-${SKYRIM_PR_BOT_STATE_ROOT}/gh-config}"
SKYRIM_PR_BOT_CONFIG="${SKYRIM_PR_BOT_CONFIG:-${SKYRIM_PR_BOT_STATE_ROOT}/config/service.toml}"
SKYRIM_PR_BOT_GH_TOKEN_FILE="${SKYRIM_PR_BOT_GH_TOKEN_FILE:-/run/secrets/skyrim-pr-bot-gh-token}"
SKYRIM_PR_BOT_GH_HOST="${SKYRIM_PR_BOT_GH_HOST:-github.com}"
SKYRIM_PR_BOT_PYTHON="${SKYRIM_PR_BOT_PYTHON:-python3.13}"
SKYRIM_PR_BOT_SERVICE_SCRIPT="${SKYRIM_PR_BOT_SERVICE_SCRIPT:-}"

mkdir -p "$HOME" "$GH_CONFIG_DIR"
chmod 0700 "$HOME" "$GH_CONFIG_DIR"

# Keep ambient tokens out of both `gh auth login` and the exec'd child so
# `gh auth login --with-token` writes hosts.yml and pr_bot_service.py reads it.
unset GH_TOKEN GITHUB_TOKEN

if [ -e "$SKYRIM_PR_BOT_GH_TOKEN_FILE" ] || [ -L "$SKYRIM_PR_BOT_GH_TOKEN_FILE" ]; then
    if [ ! -f "$SKYRIM_PR_BOT_GH_TOKEN_FILE" ] || [ ! -r "$SKYRIM_PR_BOT_GH_TOKEN_FILE" ] || [ ! -s "$SKYRIM_PR_BOT_GH_TOKEN_FILE" ]; then
        echo "skyrim-pr-bot: GitHub token file is missing, non-regular, unreadable, or empty: $SKYRIM_PR_BOT_GH_TOKEN_FILE" >&2
        exit 1
    fi
    if ! gh auth login --hostname "$SKYRIM_PR_BOT_GH_HOST" --with-token < "$SKYRIM_PR_BOT_GH_TOKEN_FILE" >/dev/null; then
        echo "skyrim-pr-bot: gh auth login failed for host $SKYRIM_PR_BOT_GH_HOST" >&2
        exit 1
    fi
    chmod 0700 "$GH_CONFIG_DIR"
    if [ -f "$GH_CONFIG_DIR/hosts.yml" ]; then
        chmod 0600 "$GH_CONFIG_DIR/hosts.yml"
    fi
fi

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

if [ -n "$SKYRIM_PR_BOT_SERVICE_SCRIPT" ]; then
    service_script="$SKYRIM_PR_BOT_SERVICE_SCRIPT"
elif [ -f "${SKYRIM_PR_BOT_STATE_ROOT}/bot-source/tools/pr_bot_service.py" ]; then
    service_script="${SKYRIM_PR_BOT_STATE_ROOT}/bot-source/tools/pr_bot_service.py"
elif [ -f "${SKYRIM_PR_BOT_STATE_ROOT}/checkout/tools/pr_bot_service.py" ]; then
    service_script="${SKYRIM_PR_BOT_STATE_ROOT}/checkout/tools/pr_bot_service.py"
else
    echo "skyrim-pr-bot: pr_bot_service.py not found under ${SKYRIM_PR_BOT_STATE_ROOT}/bot-source or checkout" >&2
    exit 1
fi

if [ ! -f "$service_script" ] || [ ! -r "$service_script" ]; then
    echo "skyrim-pr-bot: service script is missing or unreadable: $service_script" >&2
    exit 1
fi

if [ ! -f "$SKYRIM_PR_BOT_CONFIG" ] || [ ! -r "$SKYRIM_PR_BOT_CONFIG" ]; then
    echo "skyrim-pr-bot: config file is missing or unreadable: $SKYRIM_PR_BOT_CONFIG" >&2
    exit 1
fi

exec "$SKYRIM_PR_BOT_PYTHON" -u "$service_script" --config "$SKYRIM_PR_BOT_CONFIG" run

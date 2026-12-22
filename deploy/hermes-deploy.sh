#!/usr/bin/env bash
# Deploy new commits from git. Run by hermes-deploy.timer every 5 minutes when
# AUTO_DEPLOY=true in instance/.env; does nothing if there is nothing new.
# Two repositories are watched: this one, and instance/ if it is a git
# repository with a remote (settings and encrypted secrets).
#
#   new commit on a remote branch
#     -> fast-forward the checkout
#     -> validate, build the image if needed, update systemd units (install.sh)
#     -> restart the stack only if what runs in the containers changed
#     -> run check.sh; if it fails, go back to the previous commit and image
#     -> remove the builds that are no longer the running or the previous image
#     -> report the result (journal, and instance/notify.sh if there is one)
#
# A commit that failed is not tried again; push a new one.
# Pause the automation with:  touch deploy/PAUSE   (remove the file to resume)
#
# Whoever can push to the deployed branch runs code as root on this server.

set -uo pipefail

REPO_DIR="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
env_get() { [ -f "$REPO_DIR/.env" ] && sed -n "s/^$1=//p" "$REPO_DIR/.env" | tail -n1 || true; }
# shellcheck source=monitor/notify.sh
. "$REPO_DIR/monitor/notify.sh"
# shellcheck source=lib/deploy.sh
. "$REPO_DIR/lib/deploy.sh"

exec 9>/run/hobcrew-box-update.lock || exit 1
flock -n 9 || exit 0
STATE_DIR=/var/lib/hermes-deploy
FAILED="$STATE_DIR/failed-commit"   # do not retry this one
DEPLOYING=/run/hermes-deploying     # tells the monitor to stay quiet
# Changes under these paths alter what runs in the containers.
RESTART_PATHS='^(compose\.yaml|Dockerfile|docker/|plugins/|caddy/|instance/(\.env|compose\.yaml|secrets/))'
# The Dockerfile copies docker/ and plugins/ into the agent.
BUILD_PATHS='^(Dockerfile|docker/|plugins/)'

# The labels the Dockerfile gives every build of this image: the current one,
# and the ones builds had before the project was renamed to HobCrew Box.
IMAGE_LABELS='org.opencontainers.image.source=https://github.com/hobcrew-com/hobcrew-box
org.opencontainers.image.source=https://github.com/hobcrew-com/hermes-box
org.opencontainers.image.source=https://github.com/devrelcz/hermes-box
org.opencontainers.image.source=https://github.com/danielrataj/hermes-box'

host="$(hostname)"
log() { printf 'deploy: %s\n' "$*"; }

# Every build leaves the one before it without a name, several GB each, and
# check.sh fails a deploy once the disk is 85% full. Remove the builds of this
# image that have no name any more: not :latest, not :rollback. Docker keeps
# an image a container still runs, and images of anything else are not touched.
prune_old_builds() {
  local label
  while IFS= read -r label; do
    docker image prune -f --filter "label=$label" >/dev/null 2>&1 || true
  done <<< "$IMAGE_LABELS"
}

main() {
  cd "$REPO_DIR" || exit 1
  [ -f deploy/PAUSE ] && exit 0

  local branch old new ibranch iold="" inew="" has_instance=0
  local changed needs_restart=0 needs_build=0 subject short what
  branch="$(git rev-parse --abbrev-ref HEAD)"
  git fetch -q origin "$branch" || { log "git fetch failed"; exit 1; }
  old="$(git rev-parse HEAD)"
  new="$(git rev-parse "origin/$branch")"

  if [ -d instance/.git ] && git -C instance remote get-url origin >/dev/null 2>&1; then
    has_instance=1
    ibranch="$(git -C instance rev-parse --abbrev-ref HEAD)"
    git -C instance fetch -q origin "$ibranch" || { log "git fetch of instance/ failed"; exit 1; }
    iold="$(git -C instance rev-parse HEAD)"
    inew="$(git -C instance rev-parse "origin/$ibranch")"
  fi

  [ "$old" = "$new" ] && [ "$iold" = "$inew" ] && exit 0
  what="$new:$inew"
  [ "$(cat "$FAILED" 2>/dev/null)" = "$what" ] && exit 0

  mkdir -p "$STATE_DIR"
  if [ "$old" != "$new" ]; then
    short="$(git rev-parse --short "$new")"; subject="$(git log -1 --format=%s "$new")"
  else
    short="instance $(git -C instance rev-parse --short "$inew")"; subject="$(git -C instance log -1 --format=%s "$inew")"
  fi

  refuse() {  # nothing was changed yet
    echo "$what" > "$FAILED"
    notify "Hermes on $host: not deploying $short ($subject): $1"
    exit 1
  }
  if ! git diff --quiet || ! git diff --cached --quiet; then
    refuse "the checkout on the server has local changes"
  fi
  git merge-base --is-ancestor "$old" "$new" || refuse "it is not a fast-forward of what is deployed"
  if [ "$has_instance" -eq 1 ]; then
    [ -z "$(git -C instance status --porcelain)" ] || refuse "instance/ on the server has local changes"
    git -C instance merge-base --is-ancestor "$iold" "$inew" || refuse "instance/ is not a fast-forward of what is deployed"
  fi

  changed="$(git diff --name-only "$old" "$new")"
  if [ "$has_instance" -eq 1 ]; then
    changed="$changed
$(git -C instance diff --name-only "$iold" "$inew" | sed 's#^#instance/#')"
  fi
  echo "$changed" | grep -qE "$RESTART_PATHS" && needs_restart=1
  echo "$changed" | grep -qE "$BUILD_PATHS" && needs_build=1
  log "deploying $short ($subject); build=$needs_build restart=$needs_restart"

  touch "$DEPLOYING"
  trap 'rm -f "$DEPLOYING"' EXIT

  rollback() {  # <reason>: return to the previous commits, image and a restart if they changed
    log "rolling back: $1"
    git reset -q --hard "$old"
    [ "$has_instance" -eq 1 ] && git -C instance reset -q --hard "$iold"
    if [ "$needs_build" -eq 1 ] && docker image inspect hermes-agent-local:rollback >/dev/null 2>&1; then
      docker tag hermes-agent-local:rollback hermes-agent-local:latest
    fi
    ./install.sh --no-build >/dev/null 2>&1
    if [ "${restarted:-0}" -eq 1 ]; then
      restart_and_check >/dev/null 2>&1 ||
        { echo "$what" > "$FAILED"
          notify "Hermes on $host: deploying $short FAILED ($1) and the previous version did not come back healthy. Needs attention."
          exit 1; }
    fi
    echo "$what" > "$FAILED"
    [ "$needs_build" -eq 1 ] && prune_old_builds   # the build that failed
    notify "Hermes on $host: deploying $short ($subject) FAILED: $1. The previous version keeps running."
    exit 1
  }

  git merge -q --ff-only "$new" || refuse "git could not fast-forward"
  if [ "$has_instance" -eq 1 ]; then
    git -C instance merge -q --ff-only "$inew" || rollback "git could not fast-forward instance/"
  fi
  docker compose config -q 2>/dev/null || rollback "compose.yaml or instance/.env is invalid"

  local out
  if [ "$needs_build" -eq 1 ]; then
    docker tag hermes-agent-local:latest hermes-agent-local:rollback 2>/dev/null
    out="$(./install.sh 2>&1)" || rollback "install.sh: $(echo "$out" | tail -n1)"
    prune_old_builds   # what :rollback named until now; before check.sh looks at the disk
  else
    out="$(./install.sh --no-build 2>&1)" || rollback "install.sh: $(echo "$out" | tail -n1)"
  fi

  if [ "$needs_restart" -eq 0 ]; then
    notify "Hermes on $host: deployed $short ($subject). No restart was needed."
    exit 0
  fi

  wait_for_quiet_moment
  local started failures restarted=1
  started="$(date +%s)"
  failures="$(restart_and_check)" || rollback "after the restart: $(echo "${failures:-the Webapp did not come up}" | head -n3 | tr '\n' ' ')"
  notify "Hermes on $host: deployed $short ($subject). Restart took $(( $(date +%s) - started )) s, all checks pass."
}

# Everything runs from main so that bash has read the whole file before the
# pull replaces it.
main "$@"
exit

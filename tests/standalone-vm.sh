#!/usr/bin/env bash
# Only on a fresh, disposable GitHub-hosted VM. This installs system services.
set -euo pipefail
trap 'echo "Standalone installation failed at line $LINENO" >&2' ERR
[[ "$EUID" = 0 && "${RUNNER_ENVIRONMENT:-}" = github-hosted && "$PWD" = /opt/hobcrew-box ]]
[[ ! -e /home/hermes && ! -e /etc/hermes && ! -e instance && ! -e release.env ]]
[[ ! -e /etc/hobcrew/metrics.json && ! -e /etc/systemd/system/hermes-docker.service ]]

# Block the managed service and every subdomain, leaving public image
# registries and package mirrors available. Restore the runner's resolver.
work=$(mktemp -d)
cp -a /etc/resolv.conf "$work/original"
cp -L /etc/resolv.conf "$work/upstream"
chmod 711 "$work"
cleanup() {
  mv -Tf "$work/original" /etc/resolv.conf
  kill "$resolver" 2>/dev/null || true
  rm -rf "$work"
}
dnsmasq --keep-in-foreground --conf-file=/dev/null --bind-interfaces --listen-address=127.0.0.2 \
  --resolv-file="$work/upstream" --no-poll --local=/hobcrew.com/ --log-queries --log-facility=- \
  >"$work/dns" 2>&1 &
resolver=$!
trap cleanup EXIT
for attempt in {1..30}; do
  if grep -Fq 'using nameserver' "$work/dns"; then break; fi
  sleep 0.2
done
kill -0 "$resolver"
printf 'nameserver 127.0.0.2\n' > "$work/resolver"
mv -Tf "$work/resolver" /etc/resolv.conf
getent hosts github.com >/dev/null
if getent hosts api.hobcrew.com; then exit 1; fi
kill -0 "$resolver"
grep -Fq 'api.hobcrew.com' "$work/dns"
offset=$(wc -c < "$work/dns")

# The actual installer, local Docker build, first backup and systemd services.
domain=box.example.test
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=$domain" \
  -addext "subjectAltName=DNS:$domain" -keyout "$work/key" -out "$work/cert" 2>/dev/null
SETUP_TLS_CERT="$(cat "$work/cert")" SETUP_TLS_CA="$(cat "$work/cert")" SETUP_TLS_KEY="$(cat "$work/key")" \
  SETUP_DOMAIN="$domain" SETUP_SWAP=skip SETUP_WEBAPP_PASSWORD="$(openssl rand -hex 24)" \
  SETUP_HOST_UPDATES=no SETUP_AUTO_DEPLOY=no INSTALL_DIR="$PWD" bash installer/steps.sh setup </dev/null
./check.sh
test "$(docker inspect -f '{{.Image}}' hermes)" = "$(docker image inspect -f '{{.Id}}' hermes-agent-local)"
test -f /home/hermes/backups/last-success
test ! -e /etc/hobcrew/metrics.json
if systemctl is-enabled --quiet hobcrew-metrics.timer || systemctl is-active --quiet hobcrew-metrics.timer; then exit 1; fi
docker inspect hermes | jq -e '.[0].Config.Env | all(startswith("HOBCREW_PUSH_") | not)' >/dev/null

# Check the installer saves an owner's own model locally. Never send a prompt.
printf '%s\n' '{"provider":"openrouter","model":"test/standalone","api_key":"fixture-only"}' |
  INSTALL_DIR="$PWD" bash installer/steps.sh model
grep -Fq 'test/standalone' /home/hermes/.hermes/config.yaml
grep -Fq 'fixture-only' /home/hermes/.hermes/.env
# Ask for a document like a browser. Follow HTTPS redirects only on this
# local test server, including a redirect to the sign-in page.
for attempt in {1..60}; do
  response=$(curl -sS --noproxy '*' --cacert "$work/cert" --connect-to '::127.0.0.1:443' \
    -L --proto-redir '=https' --max-redirs 4 -H 'Accept: text/html' --max-time 5 \
    -w '%{http_code} %{content_type} %{size_download} bytes, %{num_redirects} redirects' \
    "https://$domain/" -o "$work/page" 2>"$work/error") || response="request failed"
  echo "Webapp after restart ($attempt) $response"
  if [[ "$response" = "200 text/html"* && -s "$work/page" ]]; then break; fi
  sleep 3
done
if [[ "$response" != "200 text/html"* || ! -s "$work/page" ]]; then
  cat "$work/error" >&2
  ./check.sh
  exit 1
fi
kill -0 "$resolver"
if tail -c "+$((offset + 1))" "$work/dns" | grep -Ei 'query\[[^]]+\] ([^. ]+\.)*hobcrew\.com ' >/dev/null; then
  echo "A standalone installation attempted to contact HobCrew" >&2
  exit 1
fi

# Deliberate negative probe after the no-contact assertion. Confirm the
# gateway sees the same DNS block as the host.
docker exec hermes /opt/hermes/.venv/bin/python -c '
import socket
try:
    socket.getaddrinfo("gateway-probe.hobcrew.com", 443)
except socket.gaierror as error:
    if error.errno != socket.EAI_NONAME:
        raise
else:
    raise SystemExit("HobCrew resolved inside the gateway")
'
grep -Fq 'gateway-probe.hobcrew.com' "$work/dns"

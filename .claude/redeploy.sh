#!/usr/bin/env bash
# Claude Code "Stop" hook: rebuild and restart the app container when something that goes into it has changed.
# Run by hand after editing yourself:  echo '{}' | .claude/redeploy.sh
cd "$(dirname "$0")/.." || exit 0
input=$(cat)
stamp=.claude/.deployed

now=$(find app requirements.txt Dockerfile .dockerignore docker-compose.yml docker-compose.override.yml .env \
        -type f ! -path '*/__pycache__/*' -print0 2>/dev/null | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
[ "$now" = "$(cat "$stamp" 2>/dev/null)" ] && exit 0          # nothing changed since the last successful deployment

say() { jq -n --arg m "$1" '{systemMessage: $m}'; }
fail() {
  # let Claude look into it once; the second time only tell the user, so it cannot loop
  if [ "$(jq -r '.stop_hook_active // false' <<<"$input" 2>/dev/null)" = "true" ]; then
    say "Container NOT updated: $1"
  else
    jq -n --arg r "Redeploying the container failed: $1"$'\n'"$2" '{decision: "block", reason: $r}'
  fi
  exit 0
}

out=$(docker compose up -d --build 2>&1) || fail "docker compose up --build failed." "$(tail -n 30 <<<"$out")"

port=$(docker compose port paperless-budget 8000 2>/dev/null); port=${port##*:}
for _ in $(seq 30); do
  # any HTTP answer counts (with a password set it is 401)
  if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:${port:-8088}/login.html"; then
    echo "$now" > "$stamp"
    say "Container rebuilt and restarted: http://localhost:${port:-8088}"
    exit 0
  fi
  sleep 1
done
fail "the app does not answer after the restart." "$(docker compose logs --tail 30 2>&1)"

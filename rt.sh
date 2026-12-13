#!/usr/bin/env bash
# Probe RouterAI reasoning/verbosity parameters for one chat model.
set -euo pipefail

BASE_URL="${ROUTERAI_BASE_URL:-https://routerai.ru/api/v1}"
MODEL="${1:-anthropic/claude-sonnet-5.5}"
KEY="${ROUTERAI_API_KEY:-}"

# Optionally read the key from a simple KEY=value or KEY="value" .env line.
if [[ -z "$KEY" && -f .env ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*ROUTERAI_API_KEY[[:space:]]*=[[:space:]]*(.*)[[:space:]]*$ ]] || continue
    KEY="${BASH_REMATCH[1]}"
    KEY="${KEY%\"}"; KEY="${KEY#\"}"
    KEY="${KEY%\'}"; KEY="${KEY#\'}"
    break
  done < .env
fi
[[ -n "$KEY" ]] || { echo 'Set ROUTERAI_API_KEY or add it to .env' >&2; exit 2; }
command -v curl >/dev/null || { echo 'curl is required' >&2; exit 2; }
command -v jq >/dev/null || { echo 'jq is required' >&2; exit 2; }

probe() {
  local label="$1" params="$2" response code
  echo "== $label"
  response=$(curl -sS --max-time 180 -w '\n%{http_code}' \
    "$BASE_URL/chat/completions" \
    -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
    --data "$(jq -nc --arg model "$MODEL" --argjson params "$params" \
      '{model:$model,max_tokens:512,messages:[{role:"user",content:"Answer briefly: what is 2+2?"}]} + $params')") || {
      echo 'Request failed (network/timeout)' >&2; return 1;
    }
  code="${response##*$'\n'}"
  response="${response%$'\n'*}"
  echo "HTTP $code"
  jq -c '{error:(.error // null),provider:(.provider // null),finish_reason:(.choices[0].finish_reason // null),answer:(.choices[0].message.content // null),reasoning_tokens:(.usage.completion_tokens_details.reasoning_tokens // null),usage:(.usage // null)}' <<<"$response" 2>/dev/null || echo 'Response was not JSON'
}

printf 'Model: %s\nEndpoint: %s/chat/completions\n' "$MODEL" "$BASE_URL"
probe 'baseline' '{}'
probe 'reasoning_effort=low' '{"reasoning_effort":"low"}'
probe 'reasoning_effort=high' '{"reasoning_effort":"high"}'
probe 'verbosity=low' '{"verbosity":"low"}'
probe 'verbosity=high' '{"verbosity":"high"}'
probe 'reasoning_effort=low + verbosity=high' '{"reasoning_effort":"low","verbosity":"high"}'

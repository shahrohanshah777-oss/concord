#!/bin/sh
# The terminal demo, run by `make demo`: a chaos scenario, the dashboard, the ops agent's diagnosis
# and a replay a person confirms, then a document read and its proposals approved.
#
# It starts what it needs: the stack with the AI layer (a local model in Ollama, or Groq if
# GROQ_API_KEY is set in .env), Prometheus and Grafana. Retries are shortened for the demo
# (4 attempts, at most 4 s apart), so that writes which keep failing reach the DLQ in a minute.
set -eu

compose="docker compose --env-file .env -f ops/docker-compose.yml"
step() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
show() { printf '\033[2m$ %s\033[0m\n' "$*"; }
# A concord command, shown as typed and run where it has what it needs.
concord() {
    show "concord $*"
    $compose exec -T worker concord "$@"
}
concord_ai() {
    show "concord $*"
    $compose exec -T intake concord "$@"
}

step "Starting the stack, the AI layer and the dashboard"
log=$(mktemp)
# The first start builds images and downloads a model; that output goes to a log, shown on failure.
quietly() {
    if ! "$@" >"$log" 2>&1; then
        cat "$log"
        exit 1
    fi
}
echo "(the first time, this builds the images and downloads a 2 GB model)"
quietly env RETRY_BASE_SECONDS=0.5 RETRY_LONGEST_SECONDS=4 RETRY_MAX_ATTEMPTS=4 make --no-print-directory up-ai
quietly make --no-print-directory obs
deals=$($compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from deals"')
if [ "$deals" -eq 0 ]; then
    quietly make -s --no-print-directory seed
    cat "$log"
    sleep 10
fi
echo "Dashboard: http://localhost:3000   Listings: http://localhost:8080/properties/"

step "1. The CRM sends every webhook five times"
concord chaos duplicates

step "2. Microsoft Lists fails 60% of requests for a minute"
concord chaos lists-flaky --seconds 60
concord dlq list

step "3. Ask the ops agent why; a replay or discard it proposes needs a yes"
# The answer to its question, typed by the person watching. `yes` stands in for them here.
# The agent sends about 16,000 tokens in a minute and Groq's free tier allows 8,000, so a person at
# the terminal waits up to 90 s for Groq instead of falling back to the much slower local model.
show 'concord ask "Why is the DLQ growing?" --by demo'
yes y | $compose exec -T -e LLM_PATIENCE_SECONDS=90 intake \
    concord ask "Why is the DLQ growing?" --by demo || true
sleep 5
concord dlq list

step "4. An offering memo arrives"
show "cp ops/demo/offering-memo-12-elm-st.txt inbox/"
mkdir -p inbox
cp ops/demo/offering-memo-12-elm-st.txt "inbox/offering-memo-$(date +%s).txt"
printf 'Reading it'
tries=0
while ! $compose exec -T intake concord proposals list | grep -q '^[0-9]'; do
    tries=$((tries + 1))
    if [ "$tries" -gt 120 ]; then
        echo " - no proposals after 10 minutes; see \`make logs\`"
        exit 1
    fi
    printf '.'
    sleep 5
done
echo
concord_ai proposals list

step "5. Approve what Concord may write; the rest goes to the CRM's owners"
for id in $($compose exec -T intake concord proposals list | awk '$4 == "approve_and_write" {print $1}'); do
    concord_ai proposals approve "$id" --by demo
done
concord_ai proposals list --suggestions
sleep 5
deal=$($compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select deal_id from deals where fields->'"'"'address'"'"'->>'"'"'street'"'"' = '"'"'12 Elm St'"'"' limit 1"')
concord status "$deal"

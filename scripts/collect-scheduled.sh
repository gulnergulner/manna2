#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export TZ=Asia/Seoul
log=logs/collector.log
stamp() { date '+%F %T %Z'; }

mkdir -p logs || true
# Without log access, keep going: DSM's own task result still captures the output.
if ( : >> "$log" ) 2>/dev/null; then
  if [ "$(wc -c < "$log")" -gt 5242880 ]; then
    for n in 4 3 2 1; do
      [ ! -f "$log.$n" ] || mv -f "$log.$n" "$log.$((n + 1))"
    done
    mv -f "$log" "$log.1"
  fi
  exec >> "$log" 2>&1
else
  echo "$(stamp) log_unwritable path=$log user=$(id -un)" >&2
fi

case "$(date +%u-%H)" in
  [1-5]-0[67]) service=dawn; service_date=$(date +%F) ;;
  [1-4]-2[23]) service=evening; service_date=$(date +%F) ;;
  7-1[34]) service=sunday; service_date=$(date +%F) ;;
  6-0[01])
    # At both Saturday checks (00:30 and 01:30 KST), UTC is still Friday.
    service=evening; service_date=$(date -u +%F) ;;
  *) echo "$(stamp) schedule_skipped reason=outside_schedule"; exit 0 ;;
esac

begun=$(date +%s)
echo "$(stamp) schedule_started service=$service date=$service_date"
code=0
# Passed as environment, not flags, so an image built before this script still runs.
${DOCKER_BIN:-/usr/local/bin/docker} compose -f compose.nas.yaml --profile collector \
  run --rm -e RUN_TRIGGER=schedule -e EXPECTED_SERVICE="$service" \
  collector --date "$service_date" --retry-pending || code=$?
echo "$(stamp) schedule_finished service=$service date=$service_date exit=$code elapsed=$(($(date +%s) - begun))s"
exit "$code"

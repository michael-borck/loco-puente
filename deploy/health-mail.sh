#!/usr/bin/env bash
# Email the health report (deploy/health-report.py) through Resend.
#
# WHY: the self-healing cron jobs hide problems by fixing them. This makes sure
# a human hears about it without having to log in. See docs/host-setup.md §6c.
#
# WHAT: daily from cron at 07:30, after the ~06:45 unattended upgrades. Sends
# only when the report has something to act on or look into (exit status > 0).
# On Mondays it also sends an "all quiet" report, so silence keeps meaning
# "fine" rather than "the mailer broke".
#
# CONFIG (not in git), in ~/.puente/:
#   resend.key        the Resend API key, nothing else in the file (chmod 600)
#   health-mail.env   HEALTH_MAIL_FROM="Puente <puente@your-verified-domain>"
#                     HEALTH_MAIL_TO="you@example.com"
# FORCE=1 sends whatever the report says (use it to test).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="${PUENTE_DATA_DIR:-$HOME/.puente}"
say() { echo "$(date '+%F %T') health-mail: $*"; }

[ -r "$CONF/resend.key" ] && [ -r "$CONF/health-mail.env" ] \
    || { say "not configured: need $CONF/resend.key and $CONF/health-mail.env"; exit 1; }
# shellcheck source=/dev/null
. "$CONF/health-mail.env"
: "${HEALTH_MAIL_FROM:?set in health-mail.env}" "${HEALTH_MAIL_TO:?set in health-mail.env}"

report=$("$HERE/health-report.py" --hours 24)
level=$?
case $level in
    2) subject="Puente: action needed" ;;
    1) subject="Puente: something to look into" ;;
    0) subject="Puente: all quiet this week" ;;
    *) subject="Puente: health report crashed (exit $level)" ;;
esac
if [ "$level" = 0 ] && [ "$(date +%u)" != 1 ] && [ "${FORCE:-0}" != 1 ]; then
    say "all clear, nothing sent"; exit 0
fi

body=$(jq -n --arg from "$HEALTH_MAIL_FROM" --arg to "$HEALTH_MAIL_TO" \
             --arg subject "$subject" --arg text "$report" \
             '{from: $from, to: [$to], subject: $subject, text: $text}')
resp=$(curl -sS --max-time 30 -w '\n%{http_code}' https://api.resend.com/emails \
        -H "Authorization: Bearer $(tr -d '[:space:]' < "$CONF/resend.key")" \
        -H 'Content-Type: application/json' --data-binary "$body")
code=${resp##*$'\n'}
if [ "$code" = 200 ]; then
    say "sent \"$subject\""
else
    say "send FAILED (HTTP $code): ${resp%$'\n'*}"; exit 1
fi

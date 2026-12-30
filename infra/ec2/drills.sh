#!/usr/bin/env bash
# drills.sh <app-image>
#
# Runs the real culprit-deploy and nginx.conf through the failures in the
# runbook (environments/ec2/README.md) without AWS. It overwrites /etc/nginx
# and /usr/local/bin: disposable machines (CI) only, as root.
set -euo pipefail
[ -n "${CI:-}" ] || { echo "refusing: overwrites this machine's Nginx. Set CI=1 on a disposable one." >&2; exit 1; }
base=${1:?app image}
here=$(cd "$(dirname "$0")" && pwd)
repo=drill.local/culprit-web
v1=111111111111 wrong=222222222222 crash=333333333333 badport=444444444444

say() { printf '\n== %s\n' "$*"; }
code() { curl -sk -o /dev/null -w '%{http_code}' --max-time 5 https://localhost:8443/incidents || true; }
expect() { [ "$2" = "$3" ] && echo "ok   $1: $2" || { echo "FAIL $1: got '$2', want '$3'"; exit 1; }; }
refuses() { # reason, version
  if out=$(culprit-deploy "$2" 2>&1); then echo "FAIL: '$2' should have been refused"; exit 1; fi
  grep -q "$1" <<<"$out" || { echo "FAIL: '$2' refused for the wrong reason: $out"; exit 1; }
  echo "ok   refused: $(tail -1 <<<"$out")"
}

# --- the server, minus AWS
id nginx >/dev/null 2>&1 || useradd -r nginx
install -m 755 "$here"/culprit-{deploy,backup,cert} /usr/local/bin/
# shellcheck disable=SC2016
printf '#!/bin/sh\necho "aws $*" >>/tmp/aws-calls\ncase $1 in s3) cat >/dev/null ;; ecr) exit 254 ;; esac\n' >/usr/local/bin/aws
chmod +x /usr/local/bin/aws
mkdir -p /var/lib/culprit /var/www/acme /etc/nginx/tls /var/log/nginx
rm -f /var/lib/culprit/* /tmp/aws-calls
cat >/etc/culprit.env <<EOF
AWS_REGION=ap-south-1
ECR_REPO=$repo
BACKUP_BUCKET=drill
DOMAIN=localhost
DOCKER_LOG_OPTS="--log-driver=json-file"
EOF
echo 'server 127.0.0.1:3000;' >/etc/nginx/culprit-upstream.conf
# High ports: something else can already hold 443 on a CI runner.
sed -E 's/__DOMAIN__/localhost/g; s/(listen .*)\b443\b/\18443/; s/(listen .*)\b80\b/\18080/' \
  "$here/nginx.conf" >/etc/nginx/nginx.conf
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
  -keyout /etc/nginx/tls/privkey.pem -out /etc/nginx/tls/fullchain.pem 2>/dev/null
nginx -s stop 2>/dev/null || true
sleep 1
nginx

docker tag "$base" $repo:$v1
# Built right before use: every deploy prunes images it doesn't need.
derive() { printf 'FROM %s\n%s\n' "$base" "$2" | docker build -q -t "$repo:$1" - >/dev/null; }
export HEALTH_TRIES=8 HTTPS_PORT=8443

say "first deploy"
expect "before any deploy" "$(code)" 502
culprit-deploy $v1
expect "site" "$(code)" 200
expect "HTTP redirects to HTTPS" "$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/)" 301

say "site down: Nginx stopped"
nginx -s stop; sleep 1
expect "curl exit code (7 = connection refused, not a timeout)" "$(curl -sk https://localhost:8443/ >/dev/null; echo $?)" 7
nginx
expect "fixed: nginx started" "$(code)" 200

say "502: container stopped"
live=$(docker ps --format '{{.Names}}' | grep '^culprit-')
docker stop -t 1 "$live" >/dev/null
expect "symptom" "$(code)" 502
tail -1 /var/log/nginx/error.log | grep -o 'connect() failed.*upstream,'
docker start "$live" >/dev/null; sleep 3
expect "fixed: container started" "$(code)" 200

say "502: Nginx points at the wrong port"
cp /etc/nginx/culprit-upstream.conf /tmp/upstream
echo 'server 127.0.0.1:3999;' >/etc/nginx/culprit-upstream.conf; nginx -s reload; sleep 1
expect "symptom" "$(code)" 502
tail -1 /var/log/nginx/error.log | grep -o 'upstream: "[^"]*"'
cp /tmp/upstream /etc/nginx/culprit-upstream.conf; nginx -s reload; sleep 1
expect "fixed: port corrected" "$(code)" 200

say "bad deploys that never get traffic"
derive $crash 'CMD ["node","-e","process.exit(1)"]'
refuses "never became healthy" $crash
derive $badport 'ENV PORT=4000'
refuses "never became healthy" $badport
refuses "ECR login" 555555555555 # not local, and the stub registry denies access
refuses "12-character" 'latest; id'
expect "site stayed up" "$(code)" 200
expect "current version" "$(cat /var/lib/culprit/current)" $v1

say "wrong release that passes the health check, then rollback"
derive $wrong 'CMD ["node","-e","require(\"http\").createServer((q,r)=>r.end(\"Incidents WRONG RELEASE\")).listen(3000)"]'
culprit-deploy $wrong
expect "wrong release is live" "$(curl -sk https://localhost:8443/incidents)" "Incidents WRONG RELEASE"
culprit-deploy rollback
expect "rolled back" "$(cat /var/lib/culprit/current)" $v1
expect "site" "$(code)" 200
if curl -sk https://localhost:8443/incidents | grep "WRONG RELEASE"; then exit 1; fi

say "disk: only the live version and its rollback target are kept"
expect "images" "$(docker images $repo --format '{{.Tag}}' | sort | xargs)" "$v1 $wrong"
expect "containers" "$(docker ps -aq --filter name=culprit- | wc -l)" 1
grep -q 'aws s3 cp - s3://drill/backups/' /tmp/aws-calls && echo "ok   each deploy wrote a backup"
grep -q 'metric-name BackupSuccess --value 1' /tmp/aws-calls && echo "ok   backup heartbeat sent"

say "certificate: what the expiry alarm sees"
cert_days() { culprit-cert >/dev/null 2>&1 || true; grep -o 'CertDaysLeft --value .*' /tmp/aws-calls | tail -1; }
mkdir -p /opt/certbot/bin && printf '#!/bin/sh\nexit 1\n' >/opt/certbot/bin/certbot && chmod +x /opt/certbot/bin/certbot
expect "issuing fails, self-signed served" "$(cert_days)" "CertDaysLeft --value 0"
openssl req -x509 -newkey rsa:2048 -nodes -days 9 -subj /CN=ca -keyout /tmp/ca.key -out /tmp/ca.pem 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj /CN=localhost -keyout /tmp/leaf.key -out /tmp/leaf.csr 2>/dev/null
mkdir -p /etc/letsencrypt/live/localhost
openssl x509 -req -in /tmp/leaf.csr -CA /tmp/ca.pem -CAkey /tmp/ca.key -CAcreateserial -days 10 \
  -out /etc/letsencrypt/live/localhost/fullchain.pem 2>/dev/null
sleep 1 # so that strictly less than 10 days are left
cp /tmp/leaf.key /etc/letsencrypt/live/localhost/privkey.pem
expect "renewal failing, 10-day certificate" "$(cert_days)" "CertDaysLeft --value 9"
expect "site on the new certificate" "$(code)" 200
printf '\nall drills passed\n'

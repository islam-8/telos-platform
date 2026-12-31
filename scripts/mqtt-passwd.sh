#!/usr/bin/env bash
# Add an MQTT user to the authenticated broker config. Usage: scripts/mqtt-passwd.sh <user> [password]
# Create the platform user "telos" first, then one user per embedded node (user name = node id, see deploy/mosquitto/acl).
set -euo pipefail
cd "$(dirname "$0")/.."
user=${1:?usage: mqtt-passwd.sh <user> [password]}
pass=${2:-$(head -c 18 /dev/urandom | base64 | tr -d '/+=\n')}
file=deploy/mosquitto/passwd
flag=-b
[[ -s "$file" ]] || { : > "$file"; flag=-bc; }
docker run --rm -v "$PWD/deploy/mosquitto:/mosquitto/config" eclipse-mosquitto:2.0.18 \
  mosquitto_passwd "$flag" /mosquitto/config/passwd "$user" "$pass"
chmod 0644 "$file"
echo "user: $user"
echo "password: $pass"
echo "Use MOSQUITTO_CONF=mosquitto.auth.conf and mqtt://$user:<password>@host:1883 in the platform URL."

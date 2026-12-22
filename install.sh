#!/bin/sh
# Chaos Box: one-time installation on the Protectli VP2420e (Ubuntu Server 22.04).
#
# Run it once, from the folder of the program, on the day the computer arrives:
#     sudo sh install.sh
# It installs what the program needs, sets up the web page as a service that starts with
# the computer, and ends by printing the address of the web page. After that everything is
# done from the web page.
#
# It changes nothing in the network settings of the control link (WiFi). The four wired
# ports are used like this, and can be changed on the web page (Hälsa, Ports) afterwards:
#     port 1 and 2: the inline bridge (1 towards the PLC, 2 towards the devices), no address
#     port 3:       net load, and sender of the bench loop
#     port 4:       receiver of the bench loop
# NOT YET RUN ON THE REAL COMPUTER (written 19 Dec 2026, before it arrived).
set -eu

[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo sh install.sh"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
CONF=/etc/chaosbox.conf
UNIT=/etc/systemd/system/chaosbox.service

echo "1/4 Installing what the program needs ..."
apt-get update -q
apt-get install -y -q python3 python3-tomli iproute2 ethtool avahi-daemon "linux-modules-extra-$(uname -r)" || {
    echo "The installation of packages failed. Is the WiFi connected to the internet?"; exit 1; }

echo "2/4 Settings ..."
if [ ! -f "$CONF" ]; then
    # the four wired ports in the order the system numbers them (enp1s0 ... on this computer)
    # (a USB network adapter is the service port and is left out)
    set -- $(for n in $(ls /sys/class/net | grep -E '^(en|eth)' | sort); do
                 grep -q '^usb:' "/sys/class/net/$n/device/modalias" 2>/dev/null || echo "$n"; done | head -4)
    if [ $# -lt 4 ]; then
        echo "Found only $# wired ports ($*). Write the port names in $CONF by hand and run the script again."
        printf 'PORT_PLC=\nPORT_DEVICES=\nPORT_LOAD=\nPORT_TEST_RECV=\nTOKEN=%s\nPORT=8470\n' \
            "$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))')" > "$CONF"
        chmod 600 "$CONF"
        exit 1
    fi
    cat > "$CONF" <<CONFEOF
# Chaos Box settings. Change a line, then: sudo systemctl restart chaosbox
PORT_PLC=$1
PORT_DEVICES=$2
PORT_LOAD=$3
PORT_TEST_RECV=$4
# the access token is part of the address of the web page
TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))')
PORT=8470
# the service port: a USB network adapter gets this fixed address (see below)
SERVICE_ADDR=192.168.77.1
CONFEOF
    chmod 600 "$CONF"
fi
. "$CONF"
SERVICE_ADDR=${SERVICE_ADDR:-192.168.77.1}
grep -q '^SERVICE_ADDR=' "$CONF" || echo "SERVICE_ADDR=$SERVICE_ADDR" >> "$CONF"
# Service port (Mattias 22 Dec 2026): any USB network adapter plugged into the box gets a fixed address
# and hands the laptop on its cable an address, so the page is always reachable there without WiFi.
# Nothing is routed between this port and any other.
cat > /etc/systemd/network/10-chaosbox-service.network <<NETEOF
[Match]
Type=ether
Property=ID_BUS=usb

[Network]
Address=$SERVICE_ADDR/24
DHCPServer=yes
LinkLocalAddressing=no
ConfigureWithoutCarrier=yes
IPForward=no

[DHCPServer]
PoolOffset=10
PoolSize=20
EmitDNS=no
EmitRouter=no
NETEOF
systemctl enable --now systemd-networkd >/dev/null 2>&1 || echo "Note: systemd-networkd could not be started, so the service port has no address yet."
networkctl reload 2>/dev/null || true
for p in "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV"; do
    [ -d "/sys/class/net/$p" ] || { echo "Port '$p' in $CONF does not exist."; exit 1; }
done

echo "3/4 The program and the service ..."
# The program is copied to $ROOT/versions/<name>, and the text file "current" names the one that runs.
# A new version put in from the web page lands beside it; the one before is kept (see pnlast/system.py).
ROOT=/opt/chaosbox
VER=$(sed -n 's/^VERSION *= *"\(.*\)"/\1/p' "$HERE/pnlast/__init__.py")
NAME="$VER-installed"
mkdir -p "$ROOT/versions" /var/lib/chaosbox/logs /var/lib/chaosbox/state
rm -rf "$ROOT/versions/$NAME"
mkdir "$ROOT/versions/$NAME"
cp -r "$HERE/pnlast" "$HERE/scenarios" "$HERE/pyproject.toml" "$HERE/README.md" "$ROOT/versions/$NAME/"
find "$ROOT/versions/$NAME" -name __pycache__ -prune -exec rm -rf {} +
if [ -f "$ROOT/current" ] && [ "$(cat "$ROOT/current")" != "$NAME" ]; then cp "$ROOT/current" "$ROOT/previous"; fi
echo "$NAME" > "$ROOT/current"
rm -f "$ROOT/pending" "$ROOT/failed"
cat > "$ROOT/start.sh" <<'STARTEOF'
#!/bin/sh
# Starts the current version. A new version that has failed to start twice is taken back
# to the one before it, so a bad update can never leave the box without its web page.
D=${CHAOSBOX_ROOT:-/opt/chaosbox}
cur=$(cat "$D/current")
if [ -f "$D/pending" ]; then
    n=$(( $(cat "$D/pending" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$D/pending"
    if [ "$n" -gt 2 ] && [ -f "$D/previous" ] && [ -d "$D/versions/$(cat "$D/previous")" ]; then
        echo "$cur" > "$D/failed"
        cur=$(cat "$D/previous")
        echo "$cur" > "$D/current"
        rm -f "$D/pending" "$D/previous"
    fi
fi
cd "$D/versions/$cur" || exit 1
exec /usr/bin/python3 -m pnlast serve --bridge "${PORT_PLC},${PORT_DEVICES}" --adapter "${PORT_LOAD}" \
    --test-ports "${PORT_LOAD},${PORT_TEST_RECV}" --token "${TOKEN}" --port "${PORT}" \
    --log-dir /var/lib/chaosbox/logs --state-dir /var/lib/chaosbox/state \
    --conf /etc/chaosbox.conf --install-dir "$D" --service-addr "${SERVICE_ADDR:-}"
STARTEOF
chmod 755 "$ROOT/start.sh"
cat > "$UNIT" <<UNITEOF
[Unit]
Description=Chaos Box web page, bridge and disturbances
After=network.target

[Service]
EnvironmentFile=$CONF
Environment=CHAOSBOX_MANAGED=1
# the test ports must be up and without address before the program starts
ExecStartPre=/bin/sh -c 'for p in \${PORT_LOAD} \${PORT_TEST_RECV}; do ip addr flush dev \$\$p; ip link set \$\$p up; done'
ExecStart=/bin/sh $ROOT/start.sh
# whatever happens to the program, no disturbance may stay on the link
ExecStopPost=/bin/sh -c 'for p in \${PORT_PLC} \${PORT_DEVICES}; do tc qdisc del dev \$\$p root 2>/dev/null; tc qdisc del dev \$\$p clsact 2>/dev/null; done; true'
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable chaosbox >/dev/null 2>&1
systemctl restart chaosbox

echo "4/4 Checking that the web page answers ..."
i=0
until python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/', timeout=2)" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 15 ]; then
        echo "The web page does not answer. This is what the program says:"
        journalctl -u chaosbox -n 20 --no-pager
        exit 1
    fi
    sleep 1
done

echo
echo "READY. Open one of these addresses on the laptop or the phone (same WiFi):"
echo "    http://$(hostname).local:$PORT/?token=$TOKEN"
for a in $(hostname -I); do echo "    http://$a:$PORT/?token=$TOKEN"; done
echo "Or without WiFi: plug a USB network adapter into the box and a cable from it to the laptop, then open"
echo "    http://$SERVICE_ADDR:$PORT/"
echo "Then go to the tab Hälsa. Ports: $PORT_PLC towards the PLC, $PORT_DEVICES towards the devices,"
echo "$PORT_LOAD net load and bench loop sender, $PORT_TEST_RECV bench loop receiver."

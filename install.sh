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
apt-get install -y -q python3 python3-tomli iproute2 ethtool avahi-daemon wpasupplicant "linux-modules-extra-$(uname -r)" || {
    echo "The installation of packages failed. Does the computer have internet? Put a cable from the home router"
    echo "into one of its network sockets, wait a minute and run this script again."; exit 1; }

# WiFi for the control link. Asked once, at the keyboard of the box. Without WiFi the box is reached through
# the service port (a USB network adapter, see below). WIFI_NAME / WIFI_PASSWORD can also be given beforehand.
WLAN=$(ls /sys/class/net | grep -E '^wl' | head -1 || true)
NETPLAN_WIFI=/etc/netplan/60-chaosbox-wifi.yaml
if [ -n "$WLAN" ] && [ ! -f "$NETPLAN_WIFI" ] && [ -z "${WIFI_NAME:-}" ] && [ -t 0 ]; then
    echo
    echo "WiFi: the laptop reaches the web page of the box over your WiFi."
    printf "Name of the WiFi network (just press Enter to skip WiFi): "
    read -r WIFI_NAME
    if [ -n "$WIFI_NAME" ]; then
        printf "Password of the WiFi network (not shown while you type): "
        stty -echo; read -r WIFI_PASSWORD; stty echo; echo
    fi
fi
if [ -n "$WLAN" ] && [ -n "${WIFI_NAME:-}" ]; then
    esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
    cat > "$NETPLAN_WIFI" <<WIFIEOF
network:
  version: 2
  wifis:
    $WLAN:
      dhcp4: true
      access-points:
        "$(esc "$WIFI_NAME")":
          password: "$(esc "${WIFI_PASSWORD:-}")"
WIFIEOF
    chmod 600 "$NETPLAN_WIFI"
    if netplan generate 2>/dev/null; then
        netplan apply 2>/dev/null || true
        i=0   # give the WiFi up to 30 s to connect, so its address can be printed at the end
        while [ "$i" -lt 30 ] && ! ip -4 -o addr show dev "$WLAN" 2>/dev/null | grep -q inet; do i=$((i + 1)); sleep 1; done
        if ip -4 -o addr show dev "$WLAN" 2>/dev/null | grep -q inet; then echo "WiFi $WIFI_NAME is connected on $WLAN."
        else echo "WiFi $WIFI_NAME is set up on $WLAN but has not connected yet. Check the name and the password if it stays so."; fi
    else
        rm -f "$NETPLAN_WIFI"
        echo "The WiFi settings were not accepted by the system, so WiFi is NOT set up. The installation goes on."
    fi
elif [ -z "$WLAN" ]; then
    echo "No WiFi card was found in this computer. The box is reached through the service port."
fi

echo "2/4 Settings ..."
if [ ! -f "$CONF" ]; then
    # the four wired ports in the order the system numbers them (enp1s0 ... on this computer)
    # (a USB network adapter is the service port and is left out)
    # and so is a port that is only a part of another one (seen on virtual machines)
    set -- $(for n in $(ls /sys/class/net | grep -E '^(en|eth)' | sort); do
                 grep -q '^usb:' "/sys/class/net/$n/device/modalias" 2>/dev/null && continue
                 [ -e "/sys/class/net/$n/master" ] && continue
                 echo "$n"; done | head -4)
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
# The four PROFINET ports belong to this program alone: the system must not ask for addresses on them
# (a factory setting with DHCP would otherwise send its questions into the PROFINET network).
N=${CHAOSBOX_NETDIR:-/etc/systemd/network}
if [ -d "$N" ]; then
    printf '[Match]\nName=%s %s %s %s\n\n[Link]\nUnmanaged=yes\n' "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV" \
        > "$N/05-chaosbox-ports.network.new"
    if ! cmp -s "$N/05-chaosbox-ports.network.new" "$N/05-chaosbox-ports.network"; then
        mv "$N/05-chaosbox-ports.network.new" "$N/05-chaosbox-ports.network"
        networkctl reload 2>/dev/null || true
    else
        rm -f "$N/05-chaosbox-ports.network.new"
    fi
fi
for p in "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV"; do
    ip addr flush dev "$p" 2>/dev/null || true
    ip link set "$p" up 2>/dev/null || true
done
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
echo "READY. The four network sockets now belong to the Chaos Box: a cable from the router in one of them"
echo "no longer gives internet. Open the web page from the laptop in one of these ways:"
echo "  1. Over WiFi (laptop on the same WiFi as the box):"
echo "         http://$(hostname).local:$PORT/?token=$TOKEN"
for a in $(hostname -I); do echo "         http://$a:$PORT/?token=$TOKEN"; done
echo "  2. Without WiFi: plug a USB network adapter into the box and a cable from it to the laptop, then open"
echo "         http://$SERVICE_ADDR:$PORT/"
echo "Then go to the tab Hälsa. Ports: $PORT_PLC towards the PLC, $PORT_DEVICES towards the devices,"
echo "$PORT_LOAD net load and bench loop sender, $PORT_TEST_RECV bench loop receiver."

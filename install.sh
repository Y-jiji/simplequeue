#!/bin/sh
# Install sq system-wide: the `sq` command for every user, and the sqd daemon run by systemd as root.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "install.sh: must run as root: sudo $0" >&2
    exit 1
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || {
    echo "install.sh: python3 >= 3.9 is required" >&2
    exit 1
}
here=$(cd "$(dirname "$0")" && pwd)

install -m 755 "$here/sq" /usr/local/bin/sq
install -m 644 "$here/sqd.service" /etc/systemd/system/sqd.service
[ -e /etc/sq.conf ] || install -m 644 "$here/sq.conf" /etc/sq.conf
systemctl daemon-reload

if systemctl is-active --quiet sqd; then
    echo "sq updated. sqd is still running the old version; to switch, run: systemctl restart sqd"
    echo "(a restart cancels running jobs; queued background jobs are kept)"
else
    systemctl enable --now sqd
    echo "sq installed; sqd is $(systemctl is-active sqd)."
fi

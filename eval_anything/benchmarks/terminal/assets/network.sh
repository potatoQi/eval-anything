set -eu
[ -d /etc/apt/apt.conf.d ] || exit 0
mirror=$1
retries=$2
timeout=$3
shift 3
{
    printf 'Acquire::Retries "%s";\n' "$retries"
    for proto in http https; do
        printf 'Acquire::%s::Timeout "%s";\n' "$proto" "$timeout"
        for host do
            printf 'Acquire::%s::Proxy::%s "DIRECT";\n' "$proto" "$host"
        done
    done
} > /etc/apt/apt.conf.d/99terminal-bench
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
archive=
for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
    [ -f "$f" ] || continue
    case "$f" in *.sources) deb822=1 ;; *) deb822=0 ;; esac
    awk -v mirror="$mirror" -v deb822="$deb822" @APT_SOURCES@ "$f" > "$tmp/sources"
    if grep -q 'https://archive\.debian\.org/' "$tmp/sources"; then
        archive=https://archive.debian.org
    fi
    cat "$tmp/sources" > "$f"
done

# APT can use a supplied trust bundle even before the system CA package exists.
if [ -s "${APT_CONFIG:-}" ] && [ -s "${SSL_CERT_FILE:-}" ] &&
    apt-config shell ca Acquire::https::CaInfo | grep -q '^ca='; then
    exit 0
fi

# Bootstrap missing CA roots using the distribution's signed APT repositories.
# Only the temporary copy uses HTTP; the task keeps the requested HTTPS URLs.
case "$mirror" in https://*) ;; *) [ -n "$archive" ] || exit 0 ;; esac
[ ! -s /etc/ssl/certs/ca-certificates.crt ] || exit 0
chmod 755 "$tmp"
mkdir "$tmp/parts"
touch "$tmp/sources.list"
[ ! -f /etc/apt/sources.list ] || cp /etc/apt/sources.list "$tmp/sources.list"
for f in /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
    [ ! -f "$f" ] || cp "$f" "$tmp/parts/"
done
for root in "$mirror" "$archive"; do
    case "$root" in https://*) ;; *) continue ;; esac
    pattern=$(printf '%s' "$root" | sed 's/\./\\./g')
    for f in "$tmp/sources.list" "$tmp"/parts/*; do
        [ ! -f "$f" ] || sed -i "s#$pattern/#http://${root#https://}/#g" "$f"
    done
done
bootstrap() {
    apt-get -o Dir::Etc::sourcelist="$tmp/sources.list" -o Dir::Etc::sourceparts="$tmp/parts" "$@"
}
bootstrap update
DEBIAN_FRONTEND=noninteractive bootstrap install -y --no-install-recommends ca-certificates

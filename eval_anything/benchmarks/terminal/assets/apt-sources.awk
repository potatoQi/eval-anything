# Archive status belongs to a repository and suite, not to an image or task.
# Only list suites for which the Debian archive has Release metadata.
BEGIN {
    archived["debian-security/bullseye-security"] = 1
    archived["debian/buster-updates"] = 1
    split("buster stretch jessie", releases, " ")
    for (i in releases) {
        archived["debian/" releases[i]] = 1
        archived["debian-security/" releases[i] "/updates"] = 1
    }
    if (deb822) RS = ""
}

function route(uri, suite,    path,repo) {
    if (uri !~ /^https?:\/\//) return uri
    path = uri
    sub(/^https?:\/\//, "", path)
    sub(/\/$/, "", path)
    if (path ~ /^(deb|ftp|security)\.debian\.org\/debian(-security)?$/) {
        repo = substr(path, index(path, "/") + 1)
        if ((repo "/" suite) in archived)
            return "https://archive.debian.org/" repo
    } else if (path ~ /^([a-zA-Z0-9.-]+\.)?(archive|security)\.ubuntu\.com\/ubuntu$/)
        repo = "ubuntu"
    else if (path == "ports.ubuntu.com/ubuntu-ports")
        repo = "ubuntu-ports"
    else return uri
    return mirror ? mirror "/" repo : uri
}

!deb822 {
    if (match($0, /^[ \t]*deb(-src)?[ \t]+(\[[^]]*\][ \t]+)?https?:\/\/[^ \t]+[ \t]+/)) {
        prefix = substr($0, 1, RLENGTH)
        rest = substr($0, RLENGTH + 1)
        split(rest, suite, /[ \t]+/)
        match(prefix, /https?:\/\/[^ \t]+[ \t]+$/)
        uri = substr(prefix, RSTART)
        sub(/[ \t]+$/, "", uri)
        $0 = substr(prefix, 1, RSTART - 1) route(uri, suite[1]) substr($0, RSTART + length(uri))
    }
    print
    next
}

# Keep options (including inline Signed-By keys) on every resulting stanza.
deb822 {
    n = split($0, lines, "\n")
    u = s = 0
    for (i = 1; i <= n; i++) {
        if (tolower(lines[i]) ~ /^uris:/) u = i
        else if (tolower(lines[i]) ~ /^suites:/) s = i
        else continue
        field = i
        while (i < n && lines[i+1] ~ /^[ \t]/) {
            i++
            lines[field] = lines[field] " " lines[i]
            delete lines[i]
        }
    }
    if (!u || !s || $0 ~ /(^|\n)[Ee]nabled:[ \t]*no([ \t]*\n|$)/) {
        print $0 "\n"
        next
    }
    sub(/^[^:]+:/, "", lines[u])
    sub(/^[^:]+:/, "", lines[s])
    nu = split(lines[u], uris, " ")
    ns = split(lines[s], suites, " ")
    changed = 0
    for (j = 1; j <= ns; j++)
        for (k = 1; k <= nu; k++)
            if (route(uris[k], suites[j]) != uris[k]) changed = 1
    if (!changed) { print $0 "\n"; next }
    for (j = 1; j <= ns; j++) {
        urls = ""
        for (k = 1; k <= nu; k++) urls = urls " " route(uris[k], suites[j])
        for (i = 1; i <= n; i++) {
            if (i == u) print "URIs:" urls
            else if (i == s) print "Suites: " suites[j]
            else if (i in lines) print lines[i]
        }
        print ""
    }
}

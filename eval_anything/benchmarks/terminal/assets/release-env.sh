mirror=$1
if [ -n "$mirror" ]; then
    if [ -z "${UV_DOWNLOAD_URL:-}${INSTALLER_DOWNLOAD_URL:-}${UV_INSTALLER_GHE_BASE_URL:-}${UV_INSTALLER_GITHUB_BASE_URL:-}${UV_GITHUB_TOKEN:-}" ]; then
        export UV_DOWNLOAD_URL="${mirror}uv"
    fi
    if [ -z "${UV_PYTHON_INSTALL_MIRROR:-}${UV_PYTHON_DOWNLOADS_JSON_URL:-}" ]; then
        export UV_PYTHON_INSTALL_MIRROR="${mirror}python"
    fi
    if [ -z "${UV_CONFIG_FILE:-}${UV_INDEX:-}${UV_EXTRA_INDEX_URL:-}${UV_DEFAULT_INDEX:-}${UV_INDEX_URL:-}${UV_OFFLINE:-}${UV_NO_INDEX:-}${UV_NO_CACHE:-}${UV_KEYRING_PROVIDER:-}${UV_SYSTEM_CONFIG_DIR:-}${NETRC:-}${XDG_CONFIG_DIRS:-}" ] &&
        [ ! -e /etc/uv/uv.toml ] && [ ! -e /etc/xdg/uv/uv.toml ] && [ ! -e "${XDG_CONFIG_HOME:-$HOME/.config}/uv/uv.toml" ] && [ ! -e "$HOME/.netrc" ]; then
        dir=$PWD
        while [ ! -e "$dir/uv.toml" ] && [ ! -e "$dir/pyproject.toml" ]; do
            if [ "$dir" = / ]; then export UV_DEFAULT_INDEX="${mirror}simple/"; break; fi
            dir=${dir%/*}
            dir=${dir:-/}
        done
    fi
    export no_proxy="${no_proxy:-${NO_PROXY:-}},$2"
    export NO_PROXY="$no_proxy"
fi

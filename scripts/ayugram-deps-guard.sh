hook() {
    [ "$pkgname" = ayugram-desktop ] || return 0
    local marker="$XBPS_SRCPKGDIR/ayugram-desktop/dep_versions"
    [ -r "$marker" ] || msg_error "Cannot read dep_versions ($marker); refusing to build.\n"

    local checked=0 line pkg expected actual pkg_escaped
    while IFS= read -r line || [ -n "$line" ]; do
        line=${line%$'\r'}
        case "$line" in
            ""|\#*) continue ;;
        esac
        [[ "$line" == *=* ]] || msg_error "Invalid line in dep_versions: $line\n"
        pkg=${line%%=*}
        expected=${line#*=}
        [[ "$pkg" =~ ^[A-Za-z0-9_+.-]+$ ]] ||
            msg_error "Invalid package name in dep_versions: $pkg\n"
        [[ "$expected" =~ ^[0-9]+([.][0-9]+)*$ ]] ||
            msg_error "Invalid version for $pkg in dep_versions: $expected\n"

        # With XBPS_CHROOT_CMD=ethereal, masterdir points to /; query installed pkg only (no -R).
        actual=$(xbps-query -r "$XBPS_MASTERDIR" -p pkgver "$pkg") ||
            msg_error "$pkg is not installed in build root ($XBPS_MASTERDIR); refusing to build.\n"
        pkg_escaped="$pkg"
        [[ "$actual" == "${pkg_escaped}-"* ]] ||
            msg_error "Unexpected pkgver for $pkg: $actual\n"
        actual=${actual#"${pkg_escaped}-"}
        [[ "$actual" =~ ^([0-9]+([.][0-9]+)*)_[0-9]+$ ]] ||
            msg_error "Invalid installed version format for $pkg: $actual\n"
        actual=${BASH_REMATCH[1]}

        [ "$actual" = "$expected" ] ||
            msg_error "ABI dep mismatch for $pkg: marker=$expected, installed=$actual (root=$XBPS_MASTERDIR). Run update check after mirrors sync; refusing to build.\n"
        msg_normal "ABI dep guard passed: $pkg=$actual\n"
        checked=$((checked + 1))
    done < "$marker"

    [ "$checked" -gt 0 ] || msg_error "dep_versions contains no package entries; refusing to build.\n"
}

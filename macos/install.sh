#!/bin/sh
set -eu

source_app=$1
applications_dir=$2
legacy_app="$(pwd -P)/macos/FreeHandSandbox.app"
destination="$applications_dir/FreeHandSandbox.app"
staging="$applications_dir/.FreeHandSandbox-install"
bundle_identifier=com.kazuhideoki.freehandsandbox

mkdir -p "$applications_dir"
if ! mkdir "$staging"; then
    printf 'Could not create the installation directory at %s\n' "$staging" >&2
    exit 1
fi

cleanup() {
    if [ -e "$staging/previous" ] || [ -L "$staging/previous" ]; then
        if [ ! -e "$destination" ] && [ ! -L "$destination" ]; then
            if ! mv "$staging/previous" "$destination"; then
                printf 'Previous app saved at %s/previous\n' "$staging" >&2
                return 1
            fi
        fi
    fi
    rm -rf "$staging"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if [ -L "$destination" ]; then
    if [ "$(readlink "$destination")" != "$legacy_app" ]; then
        printf 'Refusing to replace the existing link at %s\n' "$destination" >&2
        exit 1
    fi
elif [ -e "$destination" ]; then
    installed_identifier=$(/usr/bin/plutil -extract CFBundleIdentifier raw -o - \
        "$destination/Contents/Info.plist" 2>/dev/null || true)
    if [ "$installed_identifier" != "$bundle_identifier" ]; then
        printf 'Refusing to replace the existing item at %s\n' "$destination" >&2
        exit 1
    fi
fi

new_app="$staging/FreeHandSandbox.app"
/usr/bin/ditto "$source_app" "$new_app"
/usr/bin/codesign --verify --strict "$new_app"
if [ -e "$destination" ] || [ -L "$destination" ]; then
    mv "$destination" "$staging/previous"
fi
mv "$new_app" "$destination"
printf 'Installed %s\n' "$destination"

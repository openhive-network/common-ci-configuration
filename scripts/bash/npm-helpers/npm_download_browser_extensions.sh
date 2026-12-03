#!/bin/bash
# Installs the browser extensions browser tests load (unpacked) into a target
# directory, at the versions docker-bake.hcl declares:
#
#   HIVE_KEYCHAIN_EXTENSION_VERSION=... METAMASK_EXTENSION_VERSION=... \
#     npm_download_browser_extensions.sh <target directory>
#
# An extension already unpacked in the target directory at its declared version
# (copied from an earlier image) is kept. Any other is downloaded from the
# Chrome Web Store, which serves only the newest release. The script fails when
# an installed extension's manifest.json version is not the declared one, and
# records the installed versions in <target directory>/versions.txt.
set -euo pipefail

TARGET_DIR=${1:?"Missing arg #1 to specify target directory to save downloaded files"}
TARGET_DIR=$(realpath -m "$TARGET_DIR")

EXTENSION_NAMES=("Hive-Keychain" "Meta-mask")
declare -A EXTENSION_IDS=(
  ["Hive-Keychain"]="jcacnejopjdphbnjgfaaobbfafkihpep"
  ["Meta-mask"]="nkbihfbeogaeaoehlefnkodbefgpgknn"
)
declare -A VERSION_VARIABLES=(
  ["Hive-Keychain"]="HIVE_KEYCHAIN_EXTENSION_VERSION"
  ["Meta-mask"]="METAMASK_EXTENSION_VERSION"
)

manifest_version() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' "$1/manifest.json"
}

download_extension() {
  local name="$1" id="$2" unzip_dir="$3"
  local work_dir
  work_dir=$(mktemp -d)

  # we could try to use Chrome documented way to specify extensions to be automatically installed, but it is not honored in headless version of Chromium
  # https://developer.chrome.com/docs/extensions/how-to/distribute/install-extensions#preference-linux
  wget --no-verbose -O "${work_dir}/${name}.crx" \
    "https://clients2.google.com/service/update2/crx?response=redirect&os=win&arch=x86-64&os_arch=x86-64&nacl_arch=x86-64&prod=chromecrx&prodchannel=unknown&prodversion=9999.0.9999.0&acceptformat=crx2,crx3&x=id%3D${id}%26uc"

  # unzip often failed with random errors on the CRX, so its zip is fixed first
  zip -FFv "${work_dir}/${name}.crx" --out "${work_dir}/${name}.zip"
  rm -rf "${unzip_dir}"
  mkdir -p "${unzip_dir}"
  unzip -q "${work_dir}/${name}.zip" -d "${unzip_dir}"
  rm -rf "${work_dir}"
}

declare -A DECLARED_VERSIONS=()
for name in "${EXTENSION_NAMES[@]}"; do
  variable=${VERSION_VARIABLES[$name]}
  DECLARED_VERSIONS[$name]=${!variable:?"Missing ${variable}: the ${name} version declared in docker-bake.hcl"}
done

mkdir -p "${TARGET_DIR}"
versions=""

for name in "${EXTENSION_NAMES[@]}"; do
  declared=${DECLARED_VERSIONS[$name]}
  unzip_dir="${TARGET_DIR}/${name}"

  if [[ -f "${unzip_dir}/manifest.json" && "$(manifest_version "${unzip_dir}")" == "${declared}" ]]; then
    echo "${name} ${declared} is already installed in ${unzip_dir}, keeping it"
  else
    echo "Downloading ${name} from the Chrome Web Store into ${unzip_dir}"
    download_extension "${name}" "${EXTENSION_IDS[$name]}" "${unzip_dir}"
  fi

  installed=$(manifest_version "${unzip_dir}")
  if [[ "${installed}" != "${declared}" ]]; then
    echo "ERROR: ${name} extension version mismatch: docker-bake.hcl declares ${VERSION_VARIABLES[$name]}=${declared}," \
      "but the installed manifest.json has ${installed}. The Chrome Web Store serves only the newest release," \
      "so ${name} has released ${installed}: update ${VERSION_VARIABLES[$name]} on purpose and check consumers' browser tests." >&2
    exit 1
  fi
  echo "Verified ${name} extension version ${installed}"
  versions+="${name} ${installed}"$'\n'
done

printf '%s' "${versions}" > "${TARGET_DIR}/versions.txt"
echo "Browser extension versions (${TARGET_DIR}/versions.txt):"
cat "${TARGET_DIR}/versions.txt"

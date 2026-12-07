#!/bin/bash -e

# OpenVDM is available as open source under the MIT License at
#   https://github.com/oceandatatools/openvdm
#
# This script installs and configures OpenVDM.  It supports:
#   - Ubuntu 22.04 (Jammy), 24.04 (Noble), and 26.04 (Resolute)
#   - Debian 12 (Bookworm) and 13 (Trixie)
#   - AlmaLinux 8/9/10, Rocky Linux 8/9/10, RHEL 8/9/10
#
# It is designed to be run as root. It should take a (relatively) clean
# installation and install and configure all the components to run the
# full OpenVDM system.
#
# It should be re-run whenever the code has been refreshed. Preferably
# by first running 'git pull' to get the latest copy of the script,
# and then running 'sudo bash ./utils/install-openvdm.sh' to run that
# script (it isn't executable, so run it with bash).
#
# The script has been designed to be idempotent, that is, it can be
# run over again with no ill effects.
#
# This script is somewhat rudimentary and has not been extensively
# tested. If it fails on some part of the installation, there is no
# guarantee that fixing the specific issue and simply re-running will
# produce the desired result.  Bug reports, and even better, bug
# fixes, will be greatly appreciated.

# set -o nounset
# set -o errexit
# set -o pipefail
# set -o xtrace

PREFERENCES_FILE='.install_openvdm_preferences'

# Python versions the installer uses, newest first: those the pinned
# requirements (numpy, pandas) have wheels for. A newer or pre-release Python
# (e.g. deadsnakes' 3.15 release candidate) would have to build them (#352).
SUPPORTED_PYTHON_VERSIONS="3.14 3.13 3.12 3.11"

# xbt-edf-qc commit installed with the sample data, for the XBT plugin (#300)
XBT_EDF_QC_COMMIT='a784145a2dc9462d8071747b5dfcfcfd2c3fee70'

# Checksum of this copy of the installer, read before the install can replace
# it, and the directory it was run from (where its preferences file is), for
# check_installer_version (#650)
INSTALLER_SUM=$(sha256sum "$0" 2>/dev/null | cut -d' ' -f1)
INSTALLER_START_DIR=${PWD}


###########################################################################
###########################################################################
function exit_gracefully {
    echo Exiting.

    # Try deactivating virtual environment, if it's active
    if [ -n "$INSTALL_ROOT" ]; then
        deactivate 2>/dev/null || true
    fi
    # Stop the installer. ("return" here only left this function when it was
    # called from another function, so the install carried on, #334.)
    exit 1
}

#########################################################################
#########################################################################
# Return a normalized yes/no for a value
yes_no() {
    QUESTION=$1
    DEFAULT_ANSWER=$2

    while true; do
        read -p "$QUESTION ($DEFAULT_ANSWER) " yn
        case $yn in
            [Yy]* )
                YES_NO_RESULT=yes
                break;;
            [Nn]* )
                YES_NO_RESULT=no
                break;;
            "" )
                YES_NO_RESULT=$DEFAULT_ANSWER
                break;;
            * ) echo "Please answer yes or no.";;
        esac
    done
}

###########################################################################
###########################################################################
# Stop when a package install fails: the rest of the install needs the
# packages, and carrying on made it fail later, or not until OpenVDM ran (#650)
function packages_failed {
    echo "ERROR: Couldn't install the packages above (see $1's message)."
    echo "       Fix the problem and re-run the installer."
    exit_gracefully
}

###########################################################################
###########################################################################
# Stop unless this copy of the installer is the one in the code it has just
# cloned or updated. The packages come from this copy's lists, so an older
# copy installs the code without the packages it needs (#650)
function check_installer_version {
    local CHECKED_OUT="${INSTALL_ROOT}/openvdm/utils/install-openvdm.sh"
    if [ -z "${INSTALLER_SUM}" ]; then
        echo "WARNING: Couldn't read this copy of the installer ($0) to compare it with ${CHECKED_OUT}."
        return
    fi
    if [ "${INSTALLER_SUM}" != "$(sha256sum "${CHECKED_OUT}" | cut -d' ' -f1)" ]; then
        echo "ERROR: This copy of the installer isn't the one in '${OPENVDM_BRANCH}', which"
        echo "       it has just downloaded, so it would install the wrong packages for it."
        echo "       Run that copy instead. Your answers are its defaults:"
        echo "           cd ${INSTALLER_START_DIR} && sudo bash ${CHECKED_OUT}"
        exit_gracefully
    fi
}

###########################################################################
###########################################################################
# Run firewall-cmd with the given arguments and reload, but only if
# firewall-cmd is available on this system.
function firewall_cmd_if_available {
    if command -v firewall-cmd > /dev/null 2>&1; then
        firewall-cmd "$@"
        firewall-cmd --reload
    fi
}

###########################################################################
###########################################################################
# Detect the operating system and set distro-specific variables
function detect_os {

    if [ ! -f /etc/os-release ]; then
        echo "ERROR: Cannot detect OS (/etc/os-release not found)"
        exit_gracefully
    fi

    # Source /etc/os-release to get ID, VERSION_ID, VERSION_CODENAME, etc.
    . /etc/os-release
    OS_ID="${ID}"
    OS_ID_LIKE="${ID_LIKE:-}"
    OS_VERSION_ID="${VERSION_ID:-0}"
    OS_VERSION_MAJOR="${VERSION_ID%%.*}"
    OS_CODENAME="${VERSION_CODENAME:-}"

    # Determine OS family
    case "$OS_ID" in
        ubuntu|debian)
            OS_FAMILY="debian"
            ;;
        rhel|centos|rocky|almalinux|fedora)
            OS_FAMILY="rhel"
            ;;
        *)
            if echo "$OS_ID_LIKE" | grep -qE "(debian|ubuntu)"; then
                OS_FAMILY="debian"
            elif echo "$OS_ID_LIKE" | grep -qE "(rhel|fedora|centos)"; then
                OS_FAMILY="rhel"
            else
                echo "ERROR: Unsupported OS: $OS_ID"
                exit_gracefully
            fi
            ;;
    esac

    # Set distro-specific service names and paths
    if [ "$OS_FAMILY" = "debian" ]; then
        APACHE_SERVICE="apache2"
        APACHE_CONF_DIR="/etc/apache2/sites-available"
        # Use the literal Apache variable string (bash heredoc will expand this
        # shell variable to its value, which Apache then interprets at runtime)
        APACHE_LOG_DIR="\${APACHE_LOG_DIR}"
        APACHE_USER="www-data"
        SUPERVISOR_CONF="/etc/supervisor/supervisord.conf"
        SUPERVISOR_CONF_D="/etc/supervisor/conf.d"
        SUPERVISOR_PROG_EXT="conf"
        SUPERVISOR_SERVICE="supervisor"
        # Ubuntu repos ship mysql-server; Debian ships mariadb-server
        MYSQL_SERVICE=$([ "$OS_ID" = "ubuntu" ] && echo "mysql" || echo "mariadb")
        GEARMAN_SERVICE="gearman-job-server"
        SAMBA_SERVICES="smbd nmbd"
        RSYNC_SERVICE="rsync"
        SUDO_GROUP="sudo"
        HAS_SELINUX=false
    else
        APACHE_SERVICE="httpd"
        APACHE_CONF_DIR="/etc/httpd/conf.d"
        APACHE_LOG_DIR="/var/log/httpd"
        APACHE_USER="apache"
        SUPERVISOR_CONF="/etc/supervisord.conf"
        SUPERVISOR_CONF_D="/etc/supervisord.d"
        SUPERVISOR_PROG_EXT="ini"
        SUPERVISOR_SERVICE="supervisord"
        MYSQL_SERVICE=$([ "${OS_VERSION_MAJOR}" -ge 10 ] && echo "mariadb" || echo "mysqld")
        GEARMAN_SERVICE="gearmand"
        SAMBA_SERVICES="smb nmb"
        RSYNC_SERVICE="rsyncd"
        SUDO_GROUP="wheel"
        HAS_SELINUX=true
    fi

    echo "Detected OS: $OS_ID $OS_VERSION_ID ($OS_FAMILY family)"
}

###########################################################################
###########################################################################
# Read any pre-saved default variables from file
function set_default_variables {
    # Defaults that will be overwritten by the preferences file, if it
    # exists.
    DEFAULT_HOSTNAME=$HOSTNAME
    DEFAULT_INSTALL_ROOT=/opt

    DEFAULT_DATA_ROOT=/data

    DEFAULT_OPENVDM_REPO=https://github.com/oceandatatools/openvdm
    DEFAULT_OPENVDM_BRANCH=master
    DEFAULT_OPENVDM_SITEROOT=127.0.0.1

    DEFAULT_OPENVDM_USER=survey

    DEFAULT_INSTALL_MAPPROXY=no
    DEFAULT_MAPPROXY_CACHE=

    DEFAULT_INSTALL_PUBLICDATA=yes
    DEFAULT_INSTALL_VISITORINFORMATION=no

    DEFAULT_INSTALL_TITILER=no
    DEFAULT_TITILER_PORT=8000

    DEFAULT_INSTALL_SAMPLEDATA=no
    DEFAULT_SAMPLEDATA_ROOT=/data/sample_data
    DEFAULT_SAMPLEDATA_REPO=https://github.com/oceandatatools/openvdm_sample_data
    DEFAULT_SAMPLEDATA_BRANCH=master

    DEFAULT_SUPERVISORD_WEBINTERFACE=no
    DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH=no

    DEFAULT_VESSEL_NAME=
    DEFAULT_VESSEL_OPERATOR=
    DEFAULT_VESSEL_EMAIL=
    DEFAULT_VESSEL_R2R=no
    DEFAULT_R2R_VESSEL_ID=
    DEFAULT_R2R_OPERATOR_ID=
    DEFAULT_R2R_SCHEDULER_ID=

    DEFAULT_CRUISE_NAME=Cruise
    DEFAULT_CRUISE_NAME_PLURAL=
    DEFAULT_LOWERING_NAME=Lowering
    DEFAULT_LOWERING_NAME_PLURAL=

    DEFAULT_VEHICLE=no
    DEFAULT_VEHICLE_NAME=
    DEFAULT_VEHICLE_OPERATOR=
    DEFAULT_VEHICLE_EMAIL=

    # Read in the preferences file, if it exists, to overwrite the defaults.
    if [ -e "$PREFERENCES_FILE" ]; then
        echo Reading pre-saved defaults from "$PREFERENCES_FILE"
        source "$PREFERENCES_FILE"
        echo branch $DEFAULT_OPENVDM_BRANCH
        # Saved by an earlier 2.17 build, before the vessel's operator (#693)
        DEFAULT_VESSEL_OPERATOR=${DEFAULT_VESSEL_OPERATOR:-$DEFAULT_VESSEL_CONTACT_INSTITUTION}
        DEFAULT_VESSEL_EMAIL=${DEFAULT_VESSEL_EMAIL:-$DEFAULT_VESSEL_CONTACT_EMAIL}
    fi
}


###########################################################################
###########################################################################
# Save defaults in a preferences file for the next time we run.
function save_default_variables {
    cat > "$PREFERENCES_FILE" <<EOF
# Defaults written by/to be read by install-openvdm.sh

DEFAULT_HOSTNAME=$HOSTNAME
DEFAULT_INSTALL_ROOT=$INSTALL_ROOT

DEFAULT_OPENVDM_REPO=$OPENVDM_REPO
DEFAULT_OPENVDM_BRANCH=$OPENVDM_BRANCH

DEFAULT_DATA_ROOT=$DATA_ROOT
DEFAULT_OPENVDM_SITEROOT=$OPENVDM_SITEROOT

DEFAULT_OPENVDM_USER=$OPENVDM_USER

DEFAULT_INSTALL_MAPPROXY=$INSTALL_MAPPROXY
DEFAULT_MAPPROXY_CACHE=$MAPPROXY_CACHE

DEFAULT_INSTALL_PUBLICDATA=$INSTALL_PUBLICDATA
DEFAULT_INSTALL_VISITORINFORMATION=$INSTALL_VISITORINFORMATION

DEFAULT_INSTALL_TITILER=$INSTALL_TITILER
DEFAULT_TITILER_PORT=$TITILER_PORT

DEFAULT_INSTALL_SAMPLEDATA=$INSTALL_SAMPLEDATA
DEFAULT_SAMPLEDATA_ROOT=$SAMPLEDATA_ROOT
DEFAULT_SAMPLEDATA_REPO=$SAMPLEDATA_REPO
DEFAULT_SAMPLEDATA_BRANCH=$SAMPLEDATA_BRANCH

DEFAULT_SUPERVISORD_WEBINTERFACE=$SUPERVISORD_WEBINTERFACE
DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH=$SUPERVISORD_WEBINTERFACE_AUTH

DEFAULT_VESSEL_NAME=$(printf '%q' "$VESSEL_NAME")
DEFAULT_VESSEL_OPERATOR=$(printf '%q' "$VESSEL_OPERATOR")
DEFAULT_VESSEL_EMAIL=$(printf '%q' "$VESSEL_EMAIL")
DEFAULT_VESSEL_R2R=$VESSEL_R2R
DEFAULT_R2R_VESSEL_ID=$(printf '%q' "$R2R_VESSEL_ID")
DEFAULT_R2R_OPERATOR_ID=$(printf '%q' "$R2R_OPERATOR_ID")
DEFAULT_R2R_SCHEDULER_ID=$(printf '%q' "$R2R_SCHEDULER_ID")

DEFAULT_CRUISE_NAME=$(printf '%q' "$CRUISE_NAME")
DEFAULT_CRUISE_NAME_PLURAL=$(printf '%q' "$CRUISE_NAME_PLURAL")
DEFAULT_LOWERING_NAME=$(printf '%q' "$LOWERING_NAME")
DEFAULT_LOWERING_NAME_PLURAL=$(printf '%q' "$LOWERING_NAME_PLURAL")

DEFAULT_VEHICLE=$VEHICLE
DEFAULT_VEHICLE_NAME=$(printf '%q' "$VEHICLE_NAME")
DEFAULT_VEHICLE_OPERATOR=$(printf '%q' "$VEHICLE_OPERATOR")
DEFAULT_VEHICLE_EMAIL=$(printf '%q' "$VEHICLE_EMAIL")
EOF
    chmod 600 "$PREFERENCES_FILE"
}

###########################################################################
###########################################################################
# Set hostname
function set_hostname {
    HOSTNAME=$1

    hostnamectl set-hostname "$HOSTNAME"

    if [ "$OS_FAMILY" = "debian" ]; then
        echo "$HOSTNAME" > /etc/hostname
        ETC_HOSTS_LINE="127.0.1.1 $HOSTNAME"
    else
        ETC_HOSTS_LINE="127.0.1.1 $HOSTNAME $HOSTNAME"
    fi

    if grep -q "$ETC_HOSTS_LINE" /etc/hosts ; then
        echo Hostname already in /etc/hosts
    else
        echo "$ETC_HOSTS_LINE" >> /etc/hosts
    fi
}

###########################################################################
###########################################################################
# Create user
function create_user {

    OPENVDM_USER=$1

    echo "Checking if user $OPENVDM_USER exists yet"
    if id -u $OPENVDM_USER > /dev/null 2>&1; then
        echo User exists, skipping
        return
    fi

    echo "Creating $OPENVDM_USER"
    if [ "$OS_FAMILY" = "debian" ]; then
        adduser --gecos "" $OPENVDM_USER
        usermod -a -G $SUDO_GROUP $OPENVDM_USER
    else
        adduser $OPENVDM_USER
        passwd $OPENVDM_USER
        usermod -a -G tty $OPENVDM_USER
        usermod -a -G $SUDO_GROUP $OPENVDM_USER
    fi
}

###########################################################################
###########################################################################
# Install and configure required packages
function install_packages {

    startingDir=${PWD}

    if [ "$OS_FAMILY" = "debian" ]; then
        _install_packages_debian
    else
        _install_packages_rhel
    fi

    # Install Composer (both families)
    cd ~
    if ! curl -fsS https://getcomposer.org/installer -o composer-setup.php \
        || ! php composer-setup.php \
        || ! mv composer.phar /usr/local/bin/composer; then
        rm -f composer-setup.php
        echo "ERROR: Couldn't install Composer (see the message above)."
        exit_gracefully
    fi
    rm -f composer-setup.php

    cd "${startingDir}"
}

###########################################################################
###########################################################################
# Debian/Ubuntu: install Node.js LTS with nvm in the OpenVDM user's home and
# link npm/node into /usr/local/bin. install_openvdm builds the web app as
# that user. Earlier installers put nvm in root's home, where the OpenVDM
# user can't run it; that install is removed (unless root installed other
# global npm packages in it) and its lines in root's shell startup files are
# deleted. An npm in /usr/local/bin that isn't from nvm is left alone.
function _install_node_nvm {

    local user_home nvm_dir npm_target old_nvm_dir extra node_version rcfile
    user_home=$(getent passwd "${OPENVDM_USER}" | cut -d: -f6)
    nvm_dir="${user_home}/.nvm"
    npm_target=$(readlink /usr/local/bin/npm || true)

    if [ -e /usr/local/bin/npm ] && [[ "${npm_target}" != */.nvm/* ]]; then
        echo "Using the existing /usr/local/bin/npm"
        return
    fi
    if [ -e /usr/local/bin/npm ] && [[ "${npm_target}" == "${nvm_dir}/"* ]] && \
            [ "$(stat -c %U "${nvm_dir}")" = "${OPENVDM_USER}" ]; then
        echo "Node.js is already installed for ${OPENVDM_USER}"
        return
    fi

    if [[ "${npm_target}" == */.nvm/* ]]; then
        old_nvm_dir="${npm_target%%/.nvm/*}/.nvm"
        if [ -d "${old_nvm_dir}" ] && [ "$(stat -c %U "${old_nvm_dir}")" = "root" ]; then
            extra=$(find "${old_nvm_dir}"/versions/node/*/lib/node_modules -mindepth 1 -maxdepth 1 \
                ! -name npm ! -name corepack -printf '%f ' 2>/dev/null || true)
            if [ -n "${extra}" ]; then
                echo "Keeping ${old_nvm_dir}: it has other global npm packages (${extra})"
            else
                echo "Removing the root-owned nvm install in ${old_nvm_dir}"
                rm -rf "${old_nvm_dir}"
                for rcfile in .bashrc .bash_profile .profile .zshrc; do
                    rcfile="${old_nvm_dir%/.nvm}/${rcfile}"
                    [ -f "${rcfile}" ] && sed -i -e '/^export NVM_DIR=/d' \
                        -e '/\$NVM_DIR\/nvm\.sh/d' -e '/\$NVM_DIR\/bash_completion/d' "${rcfile}"
                done
            fi
        fi
    fi

    echo "Installing Node.js (nvm) for ${OPENVDM_USER}"
    sudo -H -u "${OPENVDM_USER}" bash -c '
        curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.7/install.sh | bash &&
        . "$HOME/.nvm/nvm.sh" && nvm install --lts'
    node_version=$(sudo -H -u "${OPENVDM_USER}" bash -c '. "$HOME/.nvm/nvm.sh" && nvm version "lts/*"')
    ln -sf "${nvm_dir}/versions/node/${node_version}/bin/npm" /usr/local/bin/npm
    ln -sf "${nvm_dir}/versions/node/${node_version}/bin/node" /usr/local/bin/node
}

###########################################################################
###########################################################################
# Debian/Ubuntu package installation
# True if apt has an installable package of exactly this name. ("apt-cache
# show <name>" treats the name as a pattern: "python3.15" matched
# postgresql-plpython3-15, #352.)
function _apt_has {
    apt-cache policy "$1" 2>/dev/null \
        | awk -v want="$1:" '$0 == want {found = 1; next} found && /^ *Candidate:/ {print $2; exit}' \
        | grep -qv '^(none)$'
}

# Make the PHP just installed (PHP_VER) the one Apache and the php command
# use. A server upgraded from an older OpenVDM keeps the PHP it ran before
# (e.g. php7.3 from 2.12) as Apache's module, which a2enmod won't enable a
# second one beside, and the web app then fails Composer's platform check
# (#699).
function _use_php_debian {
    local _load _mod
    for _load in /etc/apache2/mods-enabled/php*.load; do
        [ -e "$_load" ] || continue
        _mod=$(basename "$_load" .load)
        if [ "$_mod" != "php${PHP_VER}" ]; then
            echo "Disabling Apache's ${_mod} module, for PHP ${PHP_VER}"
            a2dismod -q "$_mod"
        fi
    done
    if ! a2enmod -q "php${PHP_VER}"; then
        echo "ERROR: Couldn't enable Apache's php${PHP_VER} module (see the message above)."
        exit_gracefully
    fi
    for _load in /etc/apache2/mods-enabled/php*.load; do
        [ -e "$_load" ] || continue
        if [ "$(basename "$_load" .load)" != "php${PHP_VER}" ]; then
            echo "ERROR: Apache still has ${_load} enabled; disable it with a2dismod."
            exit_gracefully
        fi
    done

    # The php command (and phar), which update-alternatives' auto mode
    # usually points at the newest PHP already, but not after a manual choice
    for _mod in php phar phar.phar; do
        if [ -x "/usr/bin/${_mod}${PHP_VER}" ]; then
            update-alternatives --quiet --set "$_mod" "/usr/bin/${_mod}${PHP_VER}"
        fi
    done
}

function _install_packages_debian {

    export NEEDRESTART_MODE=a

    apt-get update -qq
    apt-get install -q -y ca-certificates curl gnupg || packages_failed apt-get

    # Use the codename already parsed from /etc/os-release in detect_os()
    # rather than calling lsb_release, which is not installed on minimal Debian.
    CODENAME="${OS_CODENAME}"
    KEYRING_DIR="/etc/apt/keyrings"
    mkdir -p "$KEYRING_DIR"

    if [ "$OS_ID" = "ubuntu" ]; then
        # Ubuntu: software-properties-common provides add-apt-repository
        apt-get install -q -y software-properties-common || packages_failed apt-get

        # Ubuntu: use Ondrej's PPA from Launchpad via keyserver.ubuntu.com
        KEYRING_FILE="$KEYRING_DIR/ondrej-php.gpg"
        PHP_PPA_URL="http://ppa.launchpad.net/ondrej/php/ubuntu"
        APACHE_PPA_URL="http://ppa.launchpad.net/ondrej/apache2/ubuntu"
        PHP_PPA_LIST="/etc/apt/sources.list.d/ondrej-php.list"
        APACHE_PPA_LIST="/etc/apt/sources.list.d/ondrej-apache2.list"

        echo "Downloading and importing Ondrej PPA keys..."
        curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x4F4EA0AAE5267A6C" \
            | gpg --dearmor | tee "$KEYRING_FILE" > /dev/null
        curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x71DAEAAB4AD4CAB6" \
            | gpg --dearmor | tee -a "$KEYRING_FILE" > /dev/null

        # Only add the PPA if it actually has a suite for this Ubuntu release.
        # Newly-released codenames (e.g. resolute) may not yet be published.
        if curl -fsSL --output /dev/null --silent --head "${PHP_PPA_URL}/dists/${CODENAME}/"; then
            echo "Ondrej PHP/Apache2 PPA found for '${CODENAME}'; adding..."
            echo "deb [signed-by=$KEYRING_FILE] $PHP_PPA_URL $CODENAME main" | \
                tee "$PHP_PPA_LIST"
            echo "deb [signed-by=$KEYRING_FILE] $APACHE_PPA_URL $CODENAME main" | \
                tee "$APACHE_PPA_LIST"
        else
            echo "Ondrej PHP PPA does not yet support '${CODENAME}'; native PHP packages will be used"
            rm -f "$PHP_PPA_LIST" "$APACHE_PPA_LIST"
        fi

        # On Ubuntu 22.04 (jammy) the system Python is 3.10 — too old for
        # some required packages. Install Python 3.12 from the deadsnakes PPA.
        if [ "$CODENAME" = "jammy" ]; then
            add-apt-repository -y ppa:deadsnakes/ppa
        fi

    else
        # Debian: use packages.sury.org (no add-apt-repository needed)
        KEYRING_FILE="$KEYRING_DIR/sury-php.gpg"
        PHP_PPA_LIST="/etc/apt/sources.list.d/sury-php.list"
        APACHE_PPA_LIST="/etc/apt/sources.list.d/sury-apache2.list"

        echo "Downloading and importing Sury packages key..."
        curl -fsSL "https://packages.sury.org/php/apt.gpg" \
            | gpg --dearmor | tee "$KEYRING_FILE" > /dev/null

        echo "deb [signed-by=$KEYRING_FILE] https://packages.sury.org/php/ $CODENAME main" | \
            tee "$PHP_PPA_LIST"
        echo "deb [signed-by=$KEYRING_FILE] https://packages.sury.org/apache2/ $CODENAME main" | \
            tee "$APACHE_PPA_LIST"

        # Debian 12 (bookworm) ships Python 3.11 natively; no backports needed.
        # Debian 13+ (trixie and later) ship Python 3.12+ natively.
        if [ "$CODENAME" = "bookworm" ]; then
            BACKPORTS_LIST="/etc/apt/sources.list.d/bookworm-backports.list"
            if [ ! -f "$BACKPORTS_LIST" ]; then
                echo "Adding Debian bookworm-backports..."
                echo "deb http://deb.debian.org/debian bookworm-backports main" | \
                    tee "$BACKPORTS_LIST"
            fi
        fi
    fi

    _install_node_nvm

    # Run update without -qq so any repo errors (GPG, 404, etc.) are visible
    apt-get update

    # PHP version: 8.3, which OpenVDM 2.x runs on in production, where it's
    # packaged (Ondrej's PPA, Sury); otherwise the next newer one (e.g. Ubuntu
    # 26.04 ships only 8.5), then 8.2 (#352).
    # Must run after apt-get update so the package cache reflects any PPAs added above.
    PHP_VER=""
    for _phpver in 8.3 8.4 8.5 8.2; do
        if _apt_has "php${_phpver}"; then
            PHP_VER="${_phpver}"
            break
        fi
    done
    if [ -z "$PHP_VER" ]; then
        echo "ERROR: No supported PHP version (8.2+) is available in the configured repositories."
        exit_gracefully
    fi
    echo "Using PHP ${PHP_VER}"

    # Ubuntu ships mysql-server/mysql-client; Debian ships mariadb-server/mariadb-client.
    # On newer Ubuntu releases mysql-server may not be available — fall back to MariaDB.
    if [ "$OS_ID" = "ubuntu" ]; then
        if _apt_has mysql-server; then
            MYSQL_PKGS="mysql-client mysql-server"
        else
            echo "mysql-server not available for '${CODENAME}'; using MariaDB instead"
            MYSQL_PKGS="mariadb-client mariadb-server"
            MYSQL_SERVICE="mariadb"
        fi
    else
        MYSQL_PKGS="mariadb-client mariadb-server"
    fi

    NEEDRESTART_MODE=a apt-get install -q -y \
        openssh-server apache2 \
        cifs-utils fuse3 gdal-bin gearman-job-server git \
        libapache2-mod-php${PHP_VER} libapache2-mod-wsgi-py3 libgearman-dev \
        $MYSQL_PKGS \
        php${PHP_VER} php${PHP_VER}-cli php${PHP_VER}-curl php${PHP_VER}-mbstring \
        php${PHP_VER}-mysql php${PHP_VER}-yaml php${PHP_VER}-zip \
        python3 python3-dev python3-pip python3-venv \
        rclone rsync samba smbclient sshpass supervisor unzip \
        || packages_failed apt-get

    # Install php-gearman: use the native versioned package when available
    # (from Ondrej PPA on 22.04/24.04), otherwise build via PECL.
    if _apt_has "php${PHP_VER}-gearman"; then
        NEEDRESTART_MODE=a apt-get install -q -y "php${PHP_VER}-gearman" || packages_failed apt-get
    else
        echo "php${PHP_VER}-gearman not packaged; building via PECL (requires libgearman-dev)..."
        NEEDRESTART_MODE=a apt-get install -q -y "php${PHP_VER}-dev" php-pear || packages_failed apt-get
        if printf "\n" | pecl install gearman; then
            echo "extension=gearman.so" > "/etc/php/${PHP_VER}/mods-available/gearman.ini"
            phpenmod -v "${PHP_VER}" gearman 2>/dev/null || true
        else
            echo "WARNING: php-gearman PECL build failed; Gearman workers will not function"
        fi
    fi

    _use_php_debian

    # Install the newest supported Python (SUPPORTED_PYTHON_VERSIONS).
    # Try versioned packages from newest to oldest; fall back to system python3
    # if it is already >= 3.11 (e.g. trixie ships python3.13 as python3).
    _PYTHON_INSTALLED=false
    for _VER in ${SUPPORTED_PYTHON_VERSIONS}; do
        if _apt_has "python${_VER}" && _apt_has "python${_VER}-venv" && _apt_has "python${_VER}-dev"; then
            _PKGS="python${_VER} python${_VER}-dev python${_VER}-venv"
            NEEDRESTART_MODE=a apt-get install -y $_PKGS
            if command -v "python${_VER}" > /dev/null 2>&1; then
                _PYTHON_INSTALLED=true
                break
            fi
        fi
    done

    if [ "$_PYTHON_INSTALLED" = "false" ]; then
        if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
            echo "No versioned python3.11+ package found; system python3 is $(python3 --version)"
            NEEDRESTART_MODE=a apt-get install -q -y python3-dev python3-venv || packages_failed apt-get
        else
            echo "ERROR: Python >= 3.11 is required but no suitable version is available."
            exit_gracefully
            exit 1
        fi
    fi

    if [ "$INSTALL_MAPPROXY" = "yes" ]; then
        NEEDRESTART_MODE=a apt-get install -q -y \
            libgeos-dev libgdal-dev proj-bin \
            python3-pyproj gdal-bin libfreetype6-dev libjpeg-dev apache2-dev \
            || packages_failed apt-get
    fi
}

###########################################################################
###########################################################################
# Build gearmand + libgearman from source.
# Used on RHEL/Alma/Rocky 10+ where neither package is in EPEL yet.
function _build_gearmand_from_source {
    local GEARMAND_VERSION="1.1.21"
    local BUILD_DIR TARBALL SRC_DIR
    BUILD_DIR=$(mktemp -d)
    TARBALL="${BUILD_DIR}/gearmand-${GEARMAND_VERSION}.tar.gz"

    echo "Building gearmand ${GEARMAND_VERSION} from source (not in EPEL 10)..."
    # gearmand 1.1.21 uses autotools, not cmake; gperf required by configure
    if ! dnf install -y autoconf automake boost-devel gcc-c++ gperf libevent-devel libtool \
        libuuid-devel openssl-devel; then
        echo "ERROR: failed to install the packages to build gearmand" >&2
        rm -rf "${BUILD_DIR}"
        return 1
    fi

    # Download to file so curl errors are detectable
    if ! curl -fsSL \
            "https://github.com/gearman/gearmand/releases/download/${GEARMAND_VERSION}/gearmand-${GEARMAND_VERSION}.tar.gz" \
            -o "${TARBALL}"; then
        echo "ERROR: failed to download gearmand tarball" >&2
        rm -rf "${BUILD_DIR}"
        return 1
    fi

    tar -xzf "${TARBALL}" -C "${BUILD_DIR}"

    # Find the extracted source directory (handles any naming variation)
    SRC_DIR=$(find "${BUILD_DIR}" -maxdepth 1 -mindepth 1 -type d | head -1)
    if [ -z "${SRC_DIR}" ]; then
        echo "ERROR: could not find extracted gearmand source directory" >&2
        rm -rf "${BUILD_DIR}"
        return 1
    fi

    cd "${SRC_DIR}"

    # Run autoreconf if configure is absent (some release tarballs omit it)
    if [ ! -f configure ]; then
        autoreconf -fi
    fi

    # --libdir=/usr/lib64 ensures .so and .pc land where RHEL/Alma 64-bit tools expect them
    ./configure --prefix=/usr --libdir=/usr/lib64
    make -j"$(nproc)"
    make install
    ldconfig

    # Create a systemd unit if make install did not provide one
    if ! systemctl cat gearmand &>/dev/null; then
        cat > /etc/systemd/system/gearmand.service <<'GEARUNIT'
[Unit]
Description=Gearman Job Server
After=network.target

[Service]
Type=simple
User=nobody
ExecStart=/usr/sbin/gearmand
Restart=on-failure

[Install]
WantedBy=multi-user.target
GEARUNIT
        systemctl daemon-reload
    fi

    rm -rf "${BUILD_DIR}"
    cd /
}

###########################################################################
###########################################################################
# RHEL/Rocky/Alma package installation
function _install_packages_rhel {

    dnf install -y epel-release || packages_failed dnf

    # Enable powertools (v8) or crb (v9+)
    if [ "$OS_VERSION_MAJOR" -ge 9 ]; then
        dnf config-manager --set-enabled crb
    else
        dnf config-manager --set-enabled powertools
    fi

    dnf -y update --nobest

    # PHP installation varies by major version:
    #   v10+  — native PHP 8.3 AppStream; php-gearman built via PECL
    #   v8/9  — Remi repo for PHP 8.2 (includes a packaged php-gearman)
    if [ "$OS_VERSION_MAJOR" -ge 10 ]; then
        # AlmaLinux/Rocky/RHEL 10+ ships PHP 8.3 natively in AppStream.
        # php-gearman is not packaged, so build it via PECL.
        # Install PHP first (separate from libgearman-devel so a missing library
        # does not prevent PHP itself from being installed).
        dnf module reset php -y 2>/dev/null || true
        dnf module enable php:8.3 -y 2>/dev/null || true
        dnf install -y php php-cli php-common php-devel php-mbstring php-mysqlnd php-pear php-yaml php-zip \
            || packages_failed dnf
        # gearmand and libgearman are not in EPEL 10 — build from source so that
        # both the daemon and the headers needed for the PECL extension are available.
        if command -v gearmand &>/dev/null; then
            echo "gearmand already installed, skipping source build"
        elif ! _build_gearmand_from_source; then
            echo "ERROR: gearmand/libgearman build from source failed;" >&2
            echo "       php-gearman cannot be built without it. Common cause:" >&2
            echo "       a network proxy/firewall intercepting TLS to github.com" >&2
            echo "       or its release-assets CDN host with an untrusted cert." >&2
            exit_gracefully
        fi
        # On RHEL 10+, PHP runs via PHP-FPM (not mod_php). Start it now so the
        # PECL build environment matches the runtime environment, and so that
        # the extension is active as soon as Apache starts.
        systemctl enable php-fpm
        systemctl start php-fpm
        echo "Building php-gearman extension via PECL..."
        if php -m | grep -q gearman; then
            echo "php-gearman extension already installed, skipping PECL build"
        elif printf "\n" | pecl install gearman; then
            echo "extension=gearman.so" > /etc/php.d/gearman.ini
            # Restart PHP-FPM so the new extension is loaded
            systemctl restart php-fpm
        else
            echo "WARNING: php-gearman PECL build failed; Gearman workers will not function"
        fi
    elif [ "$OS_VERSION_MAJOR" -ge 9 ]; then
        dnf install -y "https://rpms.remirepo.net/enterprise/remi-release-9.rpm" || packages_failed dnf
        dnf module reset php -y
        dnf module enable php:remi-8.2 -y
        dnf install -y php php-cli php-common php-gearman php-mbstring php-mysqlnd php-yaml php-zip \
            || packages_failed dnf
    else
        dnf install -y "https://rpms.remirepo.net/enterprise/remi-release-8.rpm" || packages_failed dnf
        dnf module reset php -y
        dnf module enable php:remi-8.2 -y
        dnf install -y php php-cli php-common php-gearman php-mbstring php-mysqlnd php-yaml php-zip \
            || packages_failed dnf
    fi

    # On RHEL 9, enable the mysql:8.0 module stream if the system has one.
    # Current RHEL 9 releases ship MySQL 8.0 as a normal AppStream package and
    # only an 8.4 stream, so there's nothing to enable (#350).
    # On RHEL 10+, MySQL AppStream is removed — MariaDB is the default instead.
    if [ "$OS_VERSION_MAJOR" -ge 9 ] && [ "$OS_VERSION_MAJOR" -lt 10 ] \
        && dnf -q module list mysql 2>/dev/null | grep -qE '^mysql +8\.0( |$)'; then
        dnf module reset mysql -y
        dnf module enable mysql:8.0 -y
    fi

    # Install newest available Python >= 3.11.
    # Try versioned packages from newest to oldest.
    _PYTHON_INSTALLED=false
    for _VER in ${SUPPORTED_PYTHON_VERSIONS}; do
        if dnf info "python${_VER}" > /dev/null 2>&1; then
            dnf install -y "python${_VER}" "python${_VER}-devel" || packages_failed dnf
            _PYTHON_INSTALLED=true
            break
        fi
    done

    if [ "$_PYTHON_INSTALLED" = "false" ]; then
        if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
            echo "No versioned python3.11+ package found; system python3 is $(python3 --version)"
            python3 -m pip install --upgrade pip --quiet
        else
            echo "ERROR: Python >= 3.11 is required but no suitable version is available."
            exit_gracefully
        fi
    fi

    # Core packages (AlmaLinux/Rocky/RHEL 10+ differences noted inline)
    if [ "$OS_VERSION_MAJOR" -ge 10 ]; then
        # v10+: mariadb-server replaces mysql-server; gearmand/libgearman-devel/
        # python3-pyproj not available in base/EPEL 10 repos — handled separately.
        dnf -y install \
            cifs-utils curl fuse3 gcc gcc-c++ gdal git httpd httpd-devel \
            gdal-devel geos-devel libjpeg-devel make redhat-rpm-config \
            mariadb-server nodejs npm \
            openssh-server policycoreutils-python-utils proj proj-devel \
            rsync samba samba-client samba-common samba-common-tools \
            setroubleshoot sshpass supervisor unzip zlib-devel \
            || packages_failed dnf
        # gearmand was already built from source in the PHP section above
    else
        dnf -y install \
            cifs-utils curl fuse3 gcc gcc-c++ gdal gearmand git httpd httpd-devel \
            gdal-devel libgearman-devel geos-devel libjpeg-devel make redhat-rpm-config \
            mysql-server nodejs npm \
            openssh-server policycoreutils-python-utils proj proj-devel \
            python3-pyproj \
            rsync samba samba-client samba-common samba-common-tools \
            setroubleshoot sshpass supervisor unzip zlib-devel \
            || packages_failed dnf
    fi

    # rclone is not in RHEL/AlmaLinux repos — install from official script
    if ! command -v rclone > /dev/null 2>&1; then
        curl -fsSL https://rclone.org/install.sh | bash
    fi

}

###########################################################################
###########################################################################
# Create a Python virtual environment with ${PYTHON_CMD}, or reuse an existing
# one. An existing one made with another Python version (or whose python no
# longer runs) is rebuilt with --clear: running venv over it would leave
# bin/python on the old Python while pip installs for the new one, so the
# workers would run the old interpreter with the old packages (#328).
function make_venv {
    local VENV_DIR=$1
    local NEW_VER OLD_VER
    NEW_VER=$(${PYTHON_CMD} -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    if [ -d "${VENV_DIR}" ]; then
        OLD_VER=$("${VENV_DIR}/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
        if [ "${OLD_VER}" != "${NEW_VER}" ]; then
            echo "Rebuilding ${VENV_DIR} for Python ${NEW_VER} (it was made with ${OLD_VER:-a Python that no longer runs})"
            ${PYTHON_CMD} -m venv --clear "${VENV_DIR}"
            return
        fi
    fi
    ${PYTHON_CMD} -m venv "${VENV_DIR}"
}


###########################################################################
###########################################################################
# Set up Python packages
function install_python_packages {
    # Expect the following shell variables to be appropriately set:
    # INSTALL_ROOT - path where openvdm is

    startingDir=${PWD}

    cd $INSTALL_ROOT/openvdm

    make_venv ./venv
    source ./venv/bin/activate  # activate virtual environment

    pip install --trusted-host pypi.org \
        --trusted-host files.pythonhosted.org --upgrade pip --quiet
    pip install wheel --quiet

    pip install -r requirements.txt --quiet

    if [ "$INSTALL_MAPPROXY" = "yes" ]; then
        pip install geographiclib==1.52 geopy==2.2.0 --quiet
        _GDAL_VER=$(gdal-config --version)
        _GDAL_MAJOR=$(echo "$_GDAL_VER" | cut -d. -f1)
        _GDAL_MINOR=$(echo "$_GDAL_VER" | cut -d. -f2)
        if [ "$_GDAL_MAJOR" -gt 3 ] || { [ "$_GDAL_MAJOR" -eq 3 ] && [ "$_GDAL_MINOR" -ge 3 ]; }; then
            pip install --config-settings="--global-option=build_ext" \
                        --config-settings="--global-option=-I/usr/include/gdal" \
                        GDAL=="${_GDAL_VER}" \
                        --quiet
        else
            echo "WARNING: System GDAL ${_GDAL_VER} < 3.3; Python GDAL bindings skipped (incompatible with modern setuptools). The geotiff_parser plugin will not be functional."
        fi
    fi

    deactivate

    chown -R ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/venv

    cd $startingDir
}

###########################################################################
###########################################################################
# Detect the best installed Python >= 3.11 and set PYTHON_CMD / PYTHON_VERSION.
# Must be called after install_packages so the packages are already present.
function detect_python {

    for _ver in ${SUPPORTED_PYTHON_VERSIONS}; do
        if command -v "python${_ver}" > /dev/null 2>&1; then
            PYTHON_CMD="python${_ver}"
            PYTHON_VERSION="${_ver}"
            echo "Using Python ${_ver} (${PYTHON_CMD})"
            return 0
        fi
    done

    # Fall back to the system python3 if it is already >= 3.11
    if command -v python3 > /dev/null 2>&1 && \
       python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>/dev/null; then
        PYTHON_CMD="python3"
        PYTHON_VERSION=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
        echo "Using system Python ${PYTHON_VERSION} (python3)"
        return 0
    fi

    echo "ERROR: Python >= 3.11 is required but no suitable version was found."
    exit_gracefully
    exit 1
}

###########################################################################
###########################################################################
# Install and configure supervisor
function configure_supervisor {

    VENV_BIN=${INSTALL_ROOT}/openvdm/venv/bin

    # Backup and strip any previous OpenVDM supervisor config
    if [ -e "${SUPERVISOR_CONF}" ]; then
        cp "${SUPERVISOR_CONF}" "${SUPERVISOR_CONF}.orig"
        sed -e '/### Added by OpenVDM install script ###/,/### Added by OpenVDM install script ###/d' \
            "${SUPERVISOR_CONF}.orig" |
        sed -e :a -e '/^\n*$/{$d;N;};/\n$/ba' > "${SUPERVISOR_CONF}"
    fi

    if [ "$SUPERVISORD_WEBINTERFACE" = "yes" ]; then
        cat >> "${SUPERVISOR_CONF}" <<EOF

### Added by OpenVDM install script ###
[inet_http_server]
port=9001
EOF
        if [ "$SUPERVISORD_WEBINTERFACE_AUTH" = "yes" ]; then
            SUPERVISORD_WEBINTERFACE_HASH=$(echo -n "${SUPERVISORD_WEBINTERFACE_PASS}" | sha1sum | awk '{printf("{SHA}%s",$1)}')
            cat >> "${SUPERVISOR_CONF}" <<EOF
username=${SUPERVISORD_WEBINTERFACE_USER}
password=${SUPERVISORD_WEBINTERFACE_HASH} ; echo -n "<password>" | sha1sum | awk '{printf("{SHA}%s",\$1)}'
EOF
        fi

        cat >> "${SUPERVISOR_CONF}" <<EOF
### Added by OpenVDM install script ###
EOF
    fi

    cat > "${SUPERVISOR_CONF_D}/openvdm.${SUPERVISOR_PROG_EXT}" << EOF
[program:cruise]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/cruise.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/cruise.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:cruise_directory]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/cruise_directory.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/cruiseDirectory.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:data_dashboard]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/data_dashboard.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/dataDashboard.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:lowering]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/lowering.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/lowering.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:lowering_directory]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/lowering_directory.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/lowering_directory.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:md5_summary]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/md5_summary.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/md5_summary.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:post_hooks]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/post_hooks.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/post_hooks.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:reboot_reset]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/reboot_reset.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/reboot_reset.log
user=root
autostart=true
autorestart=false
stopsignal=INT

[program:run_collection_system_transfer]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/run_collection_system_transfer.py
directory=${INSTALL_ROOT}/openvdm
process_name=%(program_name)s_%(process_num)s
numprocs=2
redirect_stderr=true
stdout_logfile=/var/log/openvdm/run_collection_system_transfer.log
user=root
autostart=true
autorestart=true
stopsignal=INT
killasgroup=true

[program:run_cruise_data_transfer]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/run_cruise_data_transfer.py
directory=${INSTALL_ROOT}/openvdm
process_name=%(program_name)s_%(process_num)s
numprocs=2
redirect_stderr=true
stdout_logfile=/var/log/openvdm/run_cruise_data_transfer.log
user=root
autostart=true
autorestart=true
stopsignal=INT
killasgroup=true

[program:run_ship_to_shore_transfer]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/run_ship_to_shore_transfer.py
directory=${INSTALL_ROOT}/openvdm
process_name=%(program_name)s_%(process_num)s
numprocs=2
redirect_stderr=true
stdout_logfile=/var/log/openvdm/run_ship_to_shore_transfer.log
user=root
autostart=true
autorestart=true
stopsignal=INT
killasgroup=true

[program:scheduler]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/scheduler.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/scheduler.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:size_cacher]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/size_cacher.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/size_cacher.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:stop_job]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/stop_job.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/stop_job.log
user=root
autostart=true
autorestart=true
stopsignal=INT

[program:test_collection_system_transfer]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/test_collection_system_transfer.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/test_collection_system_transfer.log
user=root
autostart=true
autorestart=true
stopsignal=INT
killasgroup=true

[program:test_cruise_data_transfer]
command=${VENV_BIN}/python -m server.lib.worker_launcher server/workers/test_cruise_data_transfer.py
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/test_cruise_data_transfer.log
user=root
autostart=true
autorestart=true
stopsignal=INT
killasgroup=true

[group:openvdm]
programs=cruise,cruise_directory,data_dashboard,lowering,lowering_directory,md5_summary,post_hooks,reboot_reset,run_collection_system_transfer,run_cruise_data_transfer,run_ship_to_shore_transfer,scheduler,size_cacher,stop_job,test_collection_system_transfer,test_cruise_data_transfer

EOF

    # On RHEL, open firewall port for supervisor web interface if enabled
    if [ "$OS_FAMILY" = "rhel" ] && [ "$SUPERVISORD_WEBINTERFACE" = "yes" ]; then
        echo "Updating Firewall rules for Supervisor Web Server"
        firewall_cmd_if_available --zone=public --add-port=9001/tcp --permanent
    fi

    echo "Starting new supervisor processes"
    systemctl restart "${SUPERVISOR_SERVICE}"
    systemctl enable "${SUPERVISOR_SERVICE}"
    supervisorctl reread
    supervisorctl update
}

###########################################################################
###########################################################################
# Install and configure gearman
function configure_gearman {
    echo "Starting Gearman Job Server"
    if ! systemctl cat "${GEARMAN_SERVICE}" &>/dev/null; then
        echo "WARNING: ${GEARMAN_SERVICE} service not found; skipping (gearmand may not be packaged for this OS version)"
        return
    fi
    systemctl start "${GEARMAN_SERVICE}"
    systemctl enable "${GEARMAN_SERVICE}"
}

###########################################################################
###########################################################################
# Install and configure samba
function configure_samba {

    echo "Creating SMB user: ${OPENVDM_USER}, password set to same as OpenVDM DB user"
    if command -v smbpasswd &>/dev/null; then
        (echo "${OPENVDM_DATABASE_PASSWORD}"; echo "${OPENVDM_DATABASE_PASSWORD}") | smbpasswd -s -a "${OPENVDM_USER}"
    else
        echo "WARNING: smbpasswd not found; Samba user setup skipped"
    fi

    # Ensure the Samba config directory and base config file exist.
    # On some distros the samba package does not create smb.conf automatically.
    mkdir -p /etc/samba
    if [ -e /etc/samba/smb.conf ]; then
        mv /etc/samba/smb.conf /etc/samba/smb.conf.orig

        sed -e 's/obey pam restrictions = yes/obey pam restrictions = no/' /etc/samba/smb.conf.orig |
        sed -e '/### Added by OpenVDM install script ###/,/### Added by OpenVDM install script ###/d' |
        sed -e :a -e '/^\n*$/{$d;N;};/\n$/ba' > /etc/samba/smb.conf
    else
        # Create a minimal default config so subsequent appends succeed
        cat > /etc/samba/smb.conf <<'SMBDEFAULT'
[global]
   workgroup = WORKGROUP
   security = user
   passdb backend = tdbsam
SMBDEFAULT
    fi

    cat >> /etc/samba/smb.conf <<EOF

### Added by OpenVDM install script ###
include = /etc/samba/openvdm.conf
### Added by OpenVDM install script ###
EOF

    cat > /etc/samba/openvdm.conf <<EOF
# SMB Shares for OpenVDM

[${CRUISEDATA_DIRNAME}]
  comment=${CRUISE_NAME} Data, read-only access to guest
  path=${DATA_ROOT}/${CRUISEDATA_DIRNAME}
  browsable = yes
  public = yes
  hide unreadable = yes
  guest ok = yes
  writable = yes
  write list = ${OPENVDM_USER}
  create mask = 0644
  directory mask = 0755
  veto files = /._*/.DS_Store/.Trashes*/
  delete veto files = yes
EOF

    if [ "$INSTALL_VISITORINFORMATION" = "yes" ]; then
        cat >> /etc/samba/openvdm.conf <<EOF

[VisitorInformation]
  comment=Visitor Information, read-only access to guest
  path=${DATA_ROOT}/VisitorInformation
  browsable = yes
  public = yes
  guest ok = yes
  writable = yes
  write list = ${OPENVDM_USER}
  create mask = 0644
  directory mask = 0755
  veto files = /._*/.DS_Store/.Trashes*/
  delete veto files = yes
EOF
    fi

    if [ "$INSTALL_PUBLICDATA" = "yes" ]; then
        cat >> /etc/samba/openvdm.conf <<EOF

[PublicData]
  comment=Public Data, read/write access to all
  path=${DATA_ROOT}/PublicData
  browseable = yes
  public = yes
  guest ok = yes
  writable = yes
  create mask = 0000
  directory mask = 0000
  veto files = /._*/.DS_Store/.Trashes*/
  delete veto files = yes
  force create mode = 666
  force directory mode = 777
EOF
    fi

    if [ "$OS_FAMILY" = "rhel" ]; then
        echo "Updating firewall rules for samba"
        firewall_cmd_if_available --add-service=samba --zone=public --permanent

        # Allow Samba to serve directories with any SELinux type (e.g. httpd_sys_content_t
        # which configure_apache sets on DATA_ROOT after configure_samba runs).
        setsebool -P samba_export_all_ro=1 2>/dev/null || true
        setsebool -P samba_export_all_rw=1 2>/dev/null || true
    fi

    echo "Starting Samba Service"
    for svc in $SAMBA_SERVICES; do
        if ! systemctl cat "${svc}" &>/dev/null; then
            echo "WARNING: ${svc} service not found; skipping"
            continue
        fi
        systemctl start "${svc}"
        systemctl enable "${svc}"
    done
}

###########################################################################
###########################################################################
# Setup Apache
function configure_apache {

    echo "Building new vhost file"
    VHOST_FILE="${APACHE_CONF_DIR}/openvdm.conf"

    cat > "${VHOST_FILE}" <<EOF
<VirtualHost *:80>
    ServerName $HOSTNAME

    ServerAdmin webmaster@localhost
    DocumentRoot /var/www/openvdm

    ErrorLog ${APACHE_LOG_DIR}/openvdm_error.log
    CustomLog ${APACHE_LOG_DIR}/openvdm_requests.log combined

    <Directory "/var/www/openvdm">
      AllowOverride all
    </Directory>
EOF

    if [ "$INSTALL_MAPPROXY" = "yes" ]; then
        # On RHEL, venv site-packages may be in lib64/ rather than lib/.
        # Compute the path now using PYTHON_CMD so it can be written directly
        # into the WSGIDaemonProcess directive without a post-hoc sed fixup.
        _WSGI_PYTHON_HOME="python-home=/opt/mapproxy"
        if [ "$OS_FAMILY" = "rhel" ]; then
            _MP_PYTHON_VER=$("${PYTHON_CMD}" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
            if "${PYTHON_CMD}" -c "import sysconfig; print(sysconfig.get_path('purelib'))" | grep -q lib64; then
                _MP_VENV_SITE="/opt/mapproxy/lib64/python${_MP_PYTHON_VER}/site-packages"
            else
                _MP_VENV_SITE="/opt/mapproxy/lib/python${_MP_PYTHON_VER}/site-packages"
            fi
            _WSGI_PYTHON_HOME="python-home=/opt/mapproxy python-path=${_MP_VENV_SITE}"
        fi
        cat >> "${VHOST_FILE}" <<EOF

    WSGIDaemonProcess mapproxy user=${APACHE_USER} group=${APACHE_USER} ${_WSGI_PYTHON_HOME} threads=5
    WSGIProcessGroup mapproxy
    WSGIApplicationGroup %{GLOBAL}
    WSGIScriptAlias /mapproxy /opt/mapproxy/config/mapproxy.wsgi

    <Directory /opt/mapproxy/config>
      Require all granted
    </Directory>
EOF
    fi

    cat >> "${VHOST_FILE}" <<EOF

    Alias /${CRUISEDATA_DIRNAME}/ $DATA_ROOT/${CRUISEDATA_DIRNAME}/
    <Directory "$DATA_ROOT/${CRUISEDATA_DIRNAME}">
      AllowOverride None
      Options +Indexes -FollowSymLinks +MultiViews
      AddCharset UTF-8 .md
      Order allow,deny
      Allow from all
      Require all granted
    </Directory>
EOF

    if [ "$INSTALL_PUBLICDATA" = "yes" ]; then
        cat >> "${VHOST_FILE}" <<EOF

    Alias /PublicData/ $DATA_ROOT/PublicData/
    <Directory "$DATA_ROOT/PublicData">
      AllowOverride None
      Options +Indexes -FollowSymLinks +MultiViews
      AddCharset UTF-8 .md
      Order allow,deny
      Allow from all
      Require all granted
    </Directory>
EOF
    fi

    if [ "$INSTALL_VISITORINFORMATION" = "yes" ]; then
        cat >> "${VHOST_FILE}" <<EOF

    Alias /VisitorInformation/ $DATA_ROOT/VisitorInformation/
    <Directory "$DATA_ROOT/VisitorInformation">
      AllowOverride None
      Options +Indexes -FollowSymLinks +MultiViews
      AddCharset UTF-8 .md
      Order allow,deny
      Allow from all
      Require all granted
    </Directory>
EOF
    fi

    if [ "$INSTALL_TITILER" = "yes" ]; then
        cat >> "${VHOST_FILE}" <<EOF

    ProxyPreserveHost On
    ProxyPass /titiler/ http://127.0.0.1:${TITILER_PORT}/
    ProxyPassReverse /titiler/ http://127.0.0.1:${TITILER_PORT}/
EOF
    fi

    cat >> "${VHOST_FILE}" <<EOF

</VirtualHost>
EOF

    if [ "$OS_FAMILY" = "debian" ]; then
        # Ubuntu 26.04's apache2.service sets MemoryDenyWriteExecute, which
        # stops PCRE's JIT compiler: the first preg_match() in each Apache
        # child process then raises a warning, which fails the request.
        # Turn the JIT off for Apache's PHP where the unit sets it (#662).
        if [ "$(systemctl show -p MemoryDenyWriteExecute --value apache2 2>/dev/null)" = "yes" ]; then
            for _php_conf_d in /etc/php/*/apache2/conf.d; do
                [ -d "${_php_conf_d}" ] || continue
                echo "Turning off PCRE JIT for Apache's PHP in ${_php_conf_d}"
                cat > "${_php_conf_d}/99-openvdm.ini" <<'EOF'
; Added by the OpenVDM installer: apache2.service sets MemoryDenyWriteExecute,
; which PCRE's JIT compiler needs (#662)
pcre.jit=0
EOF
            done
        else
            rm -f /etc/php/*/apache2/conf.d/99-openvdm.ini
        fi

        echo "Enabling rewrite Module"
        a2enmod -q rewrite

        if [ "$INSTALL_TITILER" = "yes" ]; then
            echo "Enabling proxy modules for TiTiler"
            a2enmod -q proxy proxy_http
        fi

        echo "Disabling default vhost"
        a2dissite -q 000-default

        echo "Enabling new vhost"
        a2ensite -q openvdm
    else
        # RHEL: open firewall ports and configure SELinux
        echo "Updating Firewall rules for Apache Web Server"
        firewall_cmd_if_available --permanent --add-service={http,https}

        echo "Setting SELinux exception rules"
        chcon -R -t httpd_sys_content_t ${DATA_ROOT} 2>/dev/null || true
        chcon -R -t httpd_sys_content_t /var/log/openvdm 2>/dev/null || true
        chcon -R -t httpd_sys_rw_content_t /var/www/openvdm/errorlog.html 2>/dev/null || true

        setsebool httpd_tmp_exec on
        setsebool -P httpd_can_network_connect=1
        setsebool -P httpd_use_cifs=1
    fi

    # Enable Apache so it starts on boot. Only start/restart it now if MapProxy
    # is not being installed — if it is, mod_wsgi and /opt/mapproxy won't exist
    # yet and Apache would fail to parse the WSGIDaemonProcess directive.
    # configure_mapproxy will do the final restart once everything is in place.
    systemctl enable "${APACHE_SERVICE}"
    if [ "$INSTALL_MAPPROXY" != "yes" ]; then
        # On RHEL 10+, PHP runs via PHP-FPM; restart it alongside Apache so any
        # extensions installed earlier in this script are active.
        if [ "$OS_FAMILY" = "rhel" ] && [ "$OS_VERSION_MAJOR" -ge 10 ]; then
            echo "Starting PHP-FPM"
            systemctl enable php-fpm
            systemctl restart php-fpm
        fi
        echo "Starting Apache Web Server"
        systemctl restart "${APACHE_SERVICE}"
    fi
}

###########################################################################
###########################################################################
# Install and configure MapProxy
function configure_mapproxy {

    if [ "$INSTALL_MAPPROXY" != "yes" ]; then
        return
    fi

    if [ -e "${INSTALL_ROOT}/mapproxy/config/mapproxy.yaml" ]; then
        echo "MapProxy already installed, skipping"
        return
    fi

    echo "Installing/Configuring MapProxy"
    startingDir=${PWD}

    # On Debian, use system python3 so the venv matches libapache2-mod-wsgi-py3.
    # On RHEL, system python3 may be too old for MapProxy 6.x (requires 3.9+),
    # so use ${PYTHON_CMD} (3.11+) and pip-compile mod_wsgi to match.
    if [ "$OS_FAMILY" = "debian" ]; then
        python3 -m venv --clear /opt/mapproxy
    else
        ${PYTHON_CMD} -m venv --clear /opt/mapproxy
    fi
    source /opt/mapproxy/bin/activate
    pip install --upgrade pip --quiet
    _GDAL_VER=$(gdal-config --version)
    _GDAL_MAJOR=$(echo "$_GDAL_VER" | cut -d. -f1)
    _GDAL_MINOR=$(echo "$_GDAL_VER" | cut -d. -f2)
    if [ "$_GDAL_MAJOR" -gt 3 ] || { [ "$_GDAL_MAJOR" -eq 3 ] && [ "$_GDAL_MINOR" -ge 3 ]; }; then
        pip install gdal==${_GDAL_VER}
    else
        echo "WARNING: System GDAL ${_GDAL_VER} < 3.3; Python GDAL bindings skipped for MapProxy venv."
    fi
    pip install MapProxy

    # Create a starter config
    mapproxy-util create -t base-config /opt/mapproxy/config

    cat > /opt/mapproxy/config/mapproxy.yaml <<EOF
# -------------------------------
# MapProxy configuration.
# -------------------------------

# Start the following services:
services:
  demo:
  tms:
    use_grid_names: false
    # origin for /tiles service
    origin: 'nw'
  kml:
    #use_grid_names: true
  wmts:
  wms:
    srs: ['EPSG:900913']
    image_formats: ['image/png']
    md:
      title: MapProxy WMS Proxy
      abstract: This is a minimal MapProxy installation.

#Make the following layers available
layers:
  - name: WorldOceanBase
    title: ESRI World Ocean Base
    sources: [esri_worldOceanBase_cache]

  - name: WorldOceanReference
    title: ESRI World Ocean Reference
    sources: [esri_worldOceanReference_cache]

caches:
  esri_worldOceanBase_cache:
    grids: [esri_online]
    sources: [esri_worldOceanBase]

  esri_worldOceanReference_cache:
    grids: [esri_online]
    sources: [esri_worldOceanReference]

sources:
  esri_worldOceanBase:
    type: tile
    url: https://server.arcgisonline.com/arcgis/rest/services/Ocean/World_Ocean_Base/MapServer/tile/%(z)s/%(y)s/%(x)s.png
    grid: esri_online

  esri_worldOceanReference:
    type: tile
    transparent: true
    url: https://server.arcgisonline.com/arcgis/rest/services/Ocean/World_Ocean_Reference/MapServer/tile/%(z)s/%(y)s/%(x)s.png
    grid: esri_online

grids:
  webmercator:
    base: GLOBAL_WEBMERCATOR

  esri_online:
     tile_size: [256, 256]
     srs: EPSG:900913
     origin: 'nw'
     num_levels: 11

globals:
  cache:
    base_dir: ${MAPPROXY_CACHE}
    lock_dir: ${MAPPROXY_CACHE}/locks
EOF

    mkdir -p "${MAPPROXY_CACHE}/locks"
    chown -R "${APACHE_USER}:${APACHE_USER}" "${MAPPROXY_CACHE}"
    chmod -R 755 /opt/mapproxy/config

    mkdir -p /var/log/mapproxy
    chown "${APACHE_USER}:${APACHE_USER}" /var/log/mapproxy

    mapproxy-util create -t wsgi-app -f /opt/mapproxy/config/mapproxy.yaml /opt/mapproxy/config/mapproxy.wsgi
    mapproxy-util create -t log-ini /opt/mapproxy/config/log.ini
    sed -i -e "s|# from logging.config import fileConfig|from logging.config import fileConfig|" /opt/mapproxy/config/mapproxy.wsgi
    sed -i -e "s|# import os.path|import os.path|" /opt/mapproxy/config/mapproxy.wsgi
    sed -i -e "s|# fileConfig(r'/opt/mapproxy/config/log.ini', {'here': os.path.dirname(__file__)})|fileConfig(r'/opt/mapproxy/config/log.ini', {'here': '/var/log/mapproxy'})|" /opt/mapproxy/config/mapproxy.wsgi

    if [ "$OS_FAMILY" = "debian" ]; then
        # Use the system mod_wsgi package (libapache2-mod-wsgi-py3), which is
        # compiled for the same system python3 used by the venv above.
        a2enmod wsgi-py3
    else
        # RHEL: pip-compile mod_wsgi for the same Python used by the venv,
        # then load it as an Apache module.
        pip install mod_wsgi --quiet
        _MODWSGI_SO=$(/opt/mapproxy/bin/mod_wsgi-express module-location)
        echo "LoadModule wsgi_module ${_MODWSGI_SO}" > /etc/httpd/conf.modules.d/10-wsgi-openvdm.conf
    fi

    if [ "$OS_FAMILY" = "rhel" ]; then
        chcon -R system_u:object_r:httpd_sys_script_exec_t:s0 /opt/mapproxy
        chcon -R -t httpd_sys_rw_content_t "${MAPPROXY_CACHE}" 2>/dev/null || true
    fi

    systemctl restart "${APACHE_SERVICE}"
    deactivate

    cd "${startingDir}"
}

###########################################################################
###########################################################################
# Install and configure TiTiler
function configure_titiler {

    if [ "$INSTALL_TITILER" != "yes" ]; then
        return
    fi

    echo "Installing/Configuring TiTiler"

    make_venv /opt/titiler
    source /opt/titiler/bin/activate
    pip install --upgrade pip --quiet
    pip install "titiler.application" "uvicorn[standard]" --quiet
    deactivate

    # Middleware wrapper that sets root_path and app_root_path on every
    # request so all URL generation inside TiTiler (url_for, base_url,
    # OpenAPI servers) includes the /titiler prefix. Apache strips the
    # /titiler prefix before forwarding, so TiTiler sees plain paths.
    cat > /opt/titiler/wrapper.py << 'PYEOF'
from titiler.application.main import app as titiler_app


class RootPathMiddleware:
    def __init__(self, app, root_path):
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope["root_path"] = self.root_path
            scope["app_root_path"] = self.root_path
        await self.app(scope, receive, send)


app = RootPathMiddleware(titiler_app, "/titiler")
PYEOF

    mkdir -p /var/log/titiler

    cat > "${SUPERVISOR_CONF_D}/titiler.${SUPERVISOR_PROG_EXT}" << EOF
[program:titiler]
command=/opt/titiler/bin/uvicorn wrapper:app --host 127.0.0.1 --port ${TITILER_PORT}
directory=/opt/titiler
redirect_stderr=true
stdout_logfile=/var/log/titiler/titiler.log
user=${OPENVDM_USER}
autostart=true
autorestart=true
stopsignal=INT
EOF

    if [ "$OS_FAMILY" = "rhel" ]; then
        echo "Setting SELinux exception for TiTiler"
        chcon -R -t httpd_sys_content_t /opt/titiler 2>/dev/null || true
        setsebool -P httpd_can_network_connect=1
    fi

    supervisorctl reread
    supervisorctl update

    echo "TiTiler installed and running on port ${TITILER_PORT}"
    echo "Accessible via Apache at http://${OPENVDM_SITEROOT}/titiler/"
}

###########################################################################
###########################################################################
# Install and configure database
function configure_mysql {
    # Expect the following shell variables to be appropriately set:
    # OPENVDM_USER - valid userid
    # OPENVDM_DATABASE_PASSWORD - current OpenVDM user MySQL database password
    # NEW_ROOT_DATABASE_PASSWORD - new root password to use for MySQL
    # CURRENT_ROOT_DATABASE_PASSWORD - current root password for MySQL

    echo "Enabling MySQL Database Server"

    systemctl enable "${MYSQL_SERVICE}"
    systemctl start "${MYSQL_SERVICE}"

    # MySQL 8.4+ removed mysql_native_password as a default auth plugin.
    # Re-enable it so PHP drivers and existing SQL statements work on 8.4+.
    # MariaDB (Debian) already uses native password by default — skip this block.
    if [ "$MYSQL_SERVICE" = "mysql" ] || [ "$MYSQL_SERVICE" = "mysqld" ]; then
        MYSQL_MAJOR_MINOR=$(mysql --version | grep -oP '\d+\.\d+' | head -1)
        MYSQL_MAJOR=$(echo $MYSQL_MAJOR_MINOR | cut -d. -f1)
        MYSQL_MINOR=$(echo $MYSQL_MAJOR_MINOR | cut -d. -f2)
        if [ "$MYSQL_MAJOR" -gt 8 ] || { [ "$MYSQL_MAJOR" -eq 8 ] && [ "$MYSQL_MINOR" -ge 4 ]; }; then
            echo "MySQL 8.4+ detected: enabling mysql_native_password plugin"
            if [ "$OS_FAMILY" = "debian" ]; then
                MYSQLD_CONF="/etc/mysql/mysql.conf.d/mysqld.cnf"
            else
                MYSQLD_CONF="/etc/my.cnf"
            fi
            if ! grep -q "^mysql_native_password" "$MYSQLD_CONF"; then
                echo "mysql_native_password=ON" >> "$MYSQLD_CONF"
            fi
            systemctl restart "${MYSQL_SERVICE}"
        fi
    fi

    # MariaDB uses simpler IDENTIFIED BY syntax; MySQL needs explicit plugin name
    if [ "$MYSQL_SERVICE" = "mariadb" ]; then
        MYSQL_AUTH_CLAUSE="IDENTIFIED BY"
    else
        MYSQL_AUTH_CLAUSE="IDENTIFIED WITH mysql_native_password BY"
    fi

    echo "Setting up database root user and permissions"
    # Verify current root password for mysql
    while true; do
        # Check whether they're right about the current password; need
        # a special case if the password is empty.
        PASS=TRUE
        [ ! -z $CURRENT_ROOT_DATABASE_PASSWORD ] || (mysql -u root  < /dev/null) || PASS=FALSE
        [ -z $CURRENT_ROOT_DATABASE_PASSWORD ] || (mysql -u root -p$CURRENT_ROOT_DATABASE_PASSWORD 2> /dev/null < /dev/null) || PASS=FALSE
        case $PASS in
            TRUE ) break;;
            * ) echo "Database root password failed";read -p "Current database password for root? (if one exists - hit return if not) " CURRENT_ROOT_DATABASE_PASSWORD;;
        esac
    done

    # Set the new root password
    if [ -z "$CURRENT_ROOT_DATABASE_PASSWORD" ]; then
        mysql -u root <<EOF
ALTER USER 'root'@'localhost' $MYSQL_AUTH_CLAUSE '$NEW_ROOT_DATABASE_PASSWORD';
FLUSH PRIVILEGES;
EOF
    else
        mysql -u root -p"$CURRENT_ROOT_DATABASE_PASSWORD" 2>/dev/null <<EOF
ALTER USER 'root'@'localhost' $MYSQL_AUTH_CLAUSE '$NEW_ROOT_DATABASE_PASSWORD';
FLUSH PRIVILEGES;
EOF
    fi

    if [ "$OS_FAMILY" = "debian" ]; then
        # Ensure mysql starts on boot via update-rc.d
        update-rc.d ${MYSQL_SERVICE} defaults
    fi

    echo "Setting up OpenVDM database user: ${OPENVDM_USER}"
    mysql -u root -p$NEW_ROOT_DATABASE_PASSWORD 2> /dev/null <<EOF
drop user if exists '$OPENVDM_USER'@'localhost';
create user '$OPENVDM_USER'@'localhost' $MYSQL_AUTH_CLAUSE '$OPENVDM_DATABASE_PASSWORD';
flush privileges;
\q
EOF
    echo "Done setting up MySQL"
}

###########################################################################
###########################################################################
# Create the various directories needed for the install
function configure_directories {

    if [ ! -d $DATA_ROOT ]; then
        echo "Creating initial data directory structure starting at: $DATA_ROOT"

        if [ "$INSTALL_PUBLICDATA" = "yes" ]; then
            mkdir -p ${DATA_ROOT}/PublicData
            chmod -R 777 ${DATA_ROOT}/PublicData
        fi

        if [ "$INSTALL_VISITORINFORMATION" = "yes" ]; then
            mkdir -p ${DATA_ROOT}/VisitorInformation
        fi

        chown -R ${OPENVDM_USER}:${OPENVDM_USER} $DATA_ROOT/*
    fi

    # The cruise data directory, named after the cruises (#684), also when
    # the data root already existed
    if [ ! -d "${DATA_ROOT}/${CRUISEDATA_DIRNAME}" ]; then
        echo "Creating the ${CRUISE_NAME} data directory: ${DATA_ROOT}/${CRUISEDATA_DIRNAME}"
        mkdir -p "${DATA_ROOT}/${CRUISEDATA_DIRNAME}"
        chown ${OPENVDM_USER}:${OPENVDM_USER} "${DATA_ROOT}/${CRUISEDATA_DIRNAME}"
    fi

    if [ ! -d  /var/log/openvdm ]; then
        echo "Creating logfile directory"
        mkdir -p /var/log/openvdm
    fi

}

###########################################################################
###########################################################################
# Set system timezone
function setup_timezone {
    if [ "$OS_FAMILY" = "debian" ]; then
        echo "Etc/UTC" > /etc/timezone
        dpkg-reconfigure --frontend noninteractive tzdata
    else
        timedatectl set-timezone UTC
    fi
}

###########################################################################
###########################################################################
# Generate an SSH key for root, of ssh-keygen's default type on this system
# (RSA before OpenSSH 9.5, Ed25519 since), falling back to RSA if that fails
# (e.g. Ed25519 in FIPS mode). The key is named after its type, as ssh-keygen
# would name it: ~/.ssh/id_rsa, id_ecdsa or id_ed25519 (#340).
function _generate_root_ssh_key {
    local _TMP _TYPE _NAME
    _TMP=$(mktemp -u ~/.ssh/openvdm_key.XXXXXX)
    if ! ssh-keygen -q -N "" -f "${_TMP}" < /dev/null; then
        echo "Couldn't generate an SSH key of the default type; generating RSA"
        ssh-keygen -q -N "" -t rsa -f "${_TMP}" < /dev/null || return 1
    fi
    # "3072 SHA256:... root@host (RSA)" -> rsa
    _TYPE=$(ssh-keygen -l -f "${_TMP}.pub" | sed -n 's/.*(\([A-Za-z0-9-]*\))$/\1/p' | tr '[:upper:]-' '[:lower:]_')
    _NAME="id_${_TYPE:-rsa}"
    mv "${_TMP}" ~/.ssh/${_NAME}
    mv "${_TMP}.pub" ~/.ssh/${_NAME}.pub
    chmod 600 ~/.ssh/${_NAME} ~/.ssh/${_NAME}.pub
    echo "Generated SSH key ~/.ssh/${_NAME}"
}

###########################################################################
###########################################################################
# Make sure the kernel can load the filesystem drivers OpenVDM mounts with:
# cifs (SMB transfers) and fuse (FTP sources, through rclone mount). Minimal
# and cloud installs can lack the package that ships them: Rocky/Alma/RHEL keep
# cifs.ko in kernel-modules, not kernel-modules-core (#356). Installs the
# package for the running kernel; if that version isn't available, installs
# the latest one and says a reboot is needed.
function _install_kernel_module_pkg {
    if [ "$OS_FAMILY" = "rhel" ]; then
        dnf install -y "$1" > /dev/null 2>&1
    else
        NEEDRESTART_MODE=a apt-get install -q -y "$1" > /dev/null 2>&1
    fi
}

function ensure_kernel_modules {
    local _MOD _PKG _KVER
    _KVER=$(uname -r)
    for _MOD in cifs fuse; do
        modinfo "${_MOD}" > /dev/null 2>&1 && continue
        echo "The running kernel (${_KVER}) has no ${_MOD} module; installing it"
        if [ "$OS_FAMILY" = "rhel" ]; then
            _install_kernel_module_pkg "kernel-modules-${_KVER}"
        else
            # Ubuntu splits modules between these; Debian ships them in linux-image
            for _PKG in "linux-modules-${_KVER}" "linux-modules-extra-${_KVER}"; do
                modinfo "${_MOD}" > /dev/null 2>&1 && break
                _install_kernel_module_pkg "${_PKG}"
            done
        fi
        if modinfo "${_MOD}" > /dev/null 2>&1; then
            modprobe "${_MOD}" && echo "Loaded the ${_MOD} module"
        else
            # The running kernel's package isn't available (an older kernel):
            # install the latest one, which needs a reboot into the new kernel
            if [ "$OS_FAMILY" = "rhel" ]; then
                _install_kernel_module_pkg kernel-modules
            fi
            echo "WARNING: The ${_MOD} module isn't available for the running kernel (${_KVER})."
            echo "         Reboot into the latest kernel; until then ${_MOD} mounts fail"
            echo "         (\"mount error(19): No such device\")."
        fi
    done
}

###########################################################################
###########################################################################
# Set system ssh
function setup_ssh {

    # Root's SSH keys (the workers run as root and use them for SSH transfers):
    # the ones it already has under OpenSSH's default names, whatever their
    # type, or a new one of this system's default type if it has none (#340)
    local _NAME _PUB
    local _PUBS=()
    mkdir -p ~/.ssh
    chmod 700 ~/.ssh
    for _NAME in id_rsa id_ecdsa id_ecdsa_sk id_ed25519 id_ed25519_sk id_xmss id_dsa; do
        if [ -e ~/.ssh/${_NAME} ] && [ ! -e ~/.ssh/${_NAME}.pub ]; then
            # A key without its .pub: recreate the .pub rather than replace the key
            ssh-keygen -y -f ~/.ssh/${_NAME} > ~/.ssh/${_NAME}.pub 2>/dev/null || rm -f ~/.ssh/${_NAME}.pub
        fi
        if [ -e ~/.ssh/${_NAME} ] && [ -s ~/.ssh/${_NAME}.pub ]; then
            _PUBS+=("${HOME}/.ssh/${_NAME}.pub")
        fi
    done
    if [ ${#_PUBS[@]} -eq 0 ]; then
        _generate_root_ssh_key || { echo "ERROR: Couldn't generate an SSH key for root"; exit_gracefully; }
        for _NAME in id_rsa id_ecdsa id_ed25519; do
            [ -s ~/.ssh/${_NAME}.pub ] && _PUBS+=("${HOME}/.ssh/${_NAME}.pub")
        done
    fi

    # Authorize root's keys for passwordless login as root and as OPENVDM_USER
    mkdir -p "/home/${OPENVDM_USER}/.ssh"
    chmod 700 "/home/${OPENVDM_USER}/.ssh"
    for _PUB in "${_PUBS[@]}"; do
        if ! grep -qF "$(cat "${_PUB}")" ~/.ssh/authorized_keys 2>/dev/null; then
            cat "${_PUB}" >> ~/.ssh/authorized_keys
        fi
        if ! grep -qF "$(cat "${_PUB}")" "/home/${OPENVDM_USER}/.ssh/authorized_keys" 2>/dev/null; then
            cat "${_PUB}" >> "/home/${OPENVDM_USER}/.ssh/authorized_keys"
        fi
    done
    chmod 600 ~/.ssh/authorized_keys "/home/${OPENVDM_USER}/.ssh/authorized_keys"
    chown -R "${OPENVDM_USER}:${OPENVDM_USER}" "/home/${OPENVDM_USER}/.ssh"
    # SELinux: sshd only reads authorized_keys labelled ssh_home_t; make sure
    # both .ssh directories are, as ssh-copy-id does
    if command -v restorecon > /dev/null && command -v selinuxenabled > /dev/null && selinuxenabled; then
        restorecon -R ~/.ssh "/home/${OPENVDM_USER}/.ssh"
    fi

    # Pre-accept host key to allow passwordless SSH to OPENVDM_USER@HOSTNAME
    ssh -o StrictHostKeyChecking=accept-new "${OPENVDM_USER}@${HOSTNAME}" ls > /dev/null
}

###########################################################################
###########################################################################
# Install OpenVDM
function _config_php_get {
    # Print the value of define('$2', '...') in the Config.php file $1.
    # Prints nothing if the file or the define is missing.
    sed -n "s/^[[:space:]]*define('$2',[[:space:]]*'\(.*\)');.*/\1/p" "$1" 2>/dev/null | head -n 1
}

function _ask_name {
    # Ask $1 with the default $2 until the answer is a name OpenVDM can use
    # in Config.php and directory names: letters, digits, spaces and hyphens,
    # starting with a letter or digit (#684). Sets NAME_RESULT
    local answer
    while true; do
        read -r -p "$1 ($2) " answer
        answer=${answer:-$2}
        if [[ "$answer" =~ ^[A-Za-z0-9][A-Za-z0-9\ -]*$ ]]; then
            NAME_RESULT=$answer
            return
        fi
        echo "Use letters, digits, spaces and hyphens only, e.g. Voyage or Research Expedition."
    done
}

function _yaml_block_get {
    # Print the value of $3 in the top-level "$2:" block (e.g. vessel) of the
    # openvdm.yaml file $1, unquoted. Prints nothing if the file, block or
    # key is missing, or the key is commented out.
    awk -v block="$2" -v key="$3" -v q="'" '
        $0 ~ "^" block ":" { in_block = 1; next }
        in_block && /^[^[:space:]#]/ { exit }
        in_block && $0 ~ "^[[:space:]]+" key ":" {
            value = $0
            sub("^[[:space:]]+" key ":[[:space:]]*", "", value)
            if (value ~ /^"/) {
                sub(/^"/, "", value); sub(/"[[:space:]]*(#.*)?$/, "", value)
                gsub(/\\"/, "\"", value); gsub(/\\\\/, "\\", value)
            } else if (substr(value, 1, 1) == q) {
                value = substr(value, 2); sub(q "[[:space:]]*(#.*)?$", "", value)
                gsub(q q, q, value)
            } else {
                sub(/[[:space:]]+#.*$/, "", value); sub(/[[:space:]]+$/, "", value)
            }
            print value
            exit
        }' "$1" 2>/dev/null
}

# R2R's list of vessels, offered by the Vessel questions (#462)
R2R_VESSEL_API=https://service.rvdata.us/api/vessel/

# Print one line per vessel in R2R's vessel list file $1, sorted by name,
# with these fields separated by \x1f: active (1 or 0), name, ICES code,
# operator ID, operator name and UNOLS ID.
_R2R_PARSE_VESSELS='
import json, sys
FIELDS = ("name", "ices_code", "operator_id", "operator_name", "unols_id")
def clean(value):
    return "" if value is None else " ".join(str(value).split())
with open(sys.argv[1], encoding="utf-8") as f:
    vessels = [v for v in json.load(f)["data"] if isinstance(v, dict) and clean(v.get("name"))]
for v in sorted(vessels, key=lambda v: clean(v["name"]).lower()):
    print("\x1f".join(["1" if v.get("is_active") else "0"] + [clean(v.get(f)) for f in FIELDS]))
'

function _r2r_fetch_vessels {
    # Fill R2R_VESSELS with R2R's vessel list, one _R2R_PARSE_VESSELS line
    # per vessel. Returns 1, saying why, if it can't be fetched or read
    # (e.g. no network on the ship).
    R2R_VESSELS=()
    if ! command -v curl > /dev/null 2>&1 || ! command -v python3 > /dev/null 2>&1; then
        echo "Can't fetch R2R's vessel list: it needs curl and python3."
        return 1
    fi
    local tmp_dir lines=
    tmp_dir=$(mktemp -d)
    echo "Fetching R2R's vessel list from ${R2R_VESSEL_API}"
    if curl -fsS --connect-timeout 10 --max-time 30 -o "${tmp_dir}/vessels.json" "$R2R_VESSEL_API"; then
        lines=$(python3 -I -c "$_R2R_PARSE_VESSELS" "${tmp_dir}/vessels.json" 2>/dev/null)
    fi
    rm -rf "$tmp_dir"
    if [ -z "$lines" ]; then
        echo "Couldn't fetch R2R's vessel list."
        return 1
    fi
    local line
    while IFS= read -r line; do
        R2R_VESSELS+=("$line")
    done <<< "$lines"
}

function _r2r_choose_vessel {
    # Ask which vessel in R2R_VESSELS this is, offering the one whose ICES
    # code is $1 as the default. Sets R2R_RECORD to its fields, or to ()
    # when it's not listed.
    local show_all=no default choice n i detail
    local -a shown fields
    R2R_RECORD=()

    # Start with the inactive vessels shown if the default is one of them
    for i in "${!R2R_VESSELS[@]}"; do
        IFS=$'\x1f' read -r -a fields <<< "${R2R_VESSELS[$i]}"
        [ -n "$1" ] && [ "${fields[2]}" = "$1" ] && [ "${fields[0]}" != 1 ] && show_all=yes
    done

    while true; do
        shown=()
        default=m
        echo
        for i in "${!R2R_VESSELS[@]}"; do
            IFS=$'\x1f' read -r -a fields <<< "${R2R_VESSELS[$i]}"
            [ "$show_all" = yes ] || [ "${fields[0]}" = 1 ] || continue
            shown+=("$i")
            n=${#shown[@]}
            [ -n "$1" ] && [ "${fields[2]}" = "$1" ] && default=$n
            detail=${fields[2]}
            [ -n "${fields[4]}" ] && detail="${detail:+$detail, }${fields[4]}"
            printf '%4s) %s%s\n' "$n" "${fields[1]}" "${detail:+ ($detail)}"
        done
        [ "$show_all" = yes ] || echo "   a) Show all vessels, including ones no longer active"
        echo "   m) Not listed: enter the vessel's details by hand"
        read -r -p "Which vessel? ($default) " choice
        choice=${choice:-$default}
        case $choice in
            [Aa] )
                show_all=yes;;
            [Mm] )
                return;;
            * )
                if [[ $choice =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "${#shown[@]}" ]; then
                    IFS=$'\x1f' read -r -a R2R_RECORD <<< "${R2R_VESSELS[${shown[$((choice - 1))]}]}"
                    return
                fi
                echo "Please enter a number from the list, a or m.";;
        esac
    done
}

function _yaml_quote {
    # Print $1 as a double-quoted YAML string
    local value=${1//\\/\\\\}
    printf '"%s"' "${value//\"/\\\"}"
}

function _set_yaml_block {
    # Put the top-level block in file $3 (starting with its "$2:" line) into
    # the openvdm.yaml file $1, in place of its "$2:" block, or at the end of
    # the file after the comment lines in file $4 if it has none (files from
    # before 2.17). The rest of the file is left as it is.
    local yaml_file=$1 block=$2 block_file=$3 comment_file=$4

    if grep -q "^${block}:" "$yaml_file"; then
        # Replace the block: the "$2:" line and the indented, blank or
        # commented-out lines after it, up to the next top-level line
        awk -v block="$block" -v block_file="$block_file" '
            $0 ~ "^" block ":" {
                while ((getline line < block_file) > 0) print line
                skipping = 1; blank = 0; next
            }
            skipping && /^([[:space:]]|$)/ { if ($0 ~ /^[[:space:]]*$/) blank = 1; next }
            skipping { skipping = 0; if (blank) print "" }
            { print }' "$yaml_file" > "${yaml_file}.new"
    else
        {
            cat "$yaml_file"
            [ -n "$(tail -c1 "$yaml_file")" ] && echo
            echo
            cat "$comment_file" "$block_file"
        } > "${yaml_file}.new"
    fi

    # Keep the file's owner and permissions
    cat "${yaml_file}.new" > "$yaml_file"
    rm -f "${yaml_file}.new"

    local venv_python=${INSTALL_ROOT}/openvdm/venv/bin/python
    if [ -x "$venv_python" ] && ! "$venv_python" -c 'import sys, yaml; yaml.safe_load(open(sys.argv[1]))' "$yaml_file" 2>/dev/null; then
        echo "WARNING: ${yaml_file} isn't valid YAML after setting the ${block}; please check it."
    fi
}

function write_vessel_config {
    # Write the "vessel:" block of the openvdm.yaml file $1 from the VESSEL_*
    # and R2R_* answers
    local yaml_file=$1
    local block_file comment_file
    block_file=$(mktemp)
    comment_file=$(mktemp)

    {
        echo "vessel:"
        echo "    name: $(_yaml_quote "$VESSEL_NAME")"
        echo "    operator: $(_yaml_quote "$VESSEL_OPERATOR")  # the organization that operates it"
        echo "    email: $(_yaml_quote "$VESSEL_EMAIL")     # the operator's contact email"
        echo "    # Only for vessels that submit data to R2R (Rolling Deck to Repository)"
        if [ "$VESSEL_R2R" = "yes" ]; then
            echo "    r2r:"
            echo "        vesselID: $(_yaml_quote "$R2R_VESSEL_ID")     # R2R vessel ID (ICES code), e.g. 33RR"
            echo "        operatorID: $(_yaml_quote "$R2R_OPERATOR_ID")   # e.g. edu.ucsd.sio"
            echo "        schedulerID: $(_yaml_quote "$R2R_SCHEDULER_ID")  # e.g. org.unols"
        else
            echo "    #r2r:"
            echo "    #    vesselID: \"\"     # R2R vessel ID (ICES code), e.g. 33RR"
            echo "    #    operatorID: \"\"   # e.g. edu.ucsd.sio"
            echo "    #    schedulerID: \"\"  # e.g. org.unols"
        fi
    } > "$block_file"
    {
        echo "# The vessel this OpenVDM install is on. Saved in each cruise's config file"
        echo "# and README, and read by QA tools (e.g. sbe-qa-processing). The installer"
        echo "# asks for it; all fields are optional."
    } > "$comment_file"

    _set_yaml_block "$yaml_file" vessel "$block_file" "$comment_file"
    rm -f "$block_file" "$comment_file"
}

function write_vehicle_config {
    # Write the "vehicle:" block of the openvdm.yaml file $1 from the
    # VEHICLE_* answers (#674); its fields are empty without a vehicle
    local yaml_file=$1
    local block_file comment_file
    block_file=$(mktemp)
    comment_file=$(mktemp)

    {
        echo "vehicle:"
        echo "    name: $(_yaml_quote "$VEHICLE_NAME")"
        echo "    operator: $(_yaml_quote "$VEHICLE_OPERATOR")  # the organization that operates it"
        echo "    email: $(_yaml_quote "$VEHICLE_EMAIL")     # the operator's contact email"
    } > "$block_file"
    {
        echo "# The vehicle (ROV, HOV, AUV) whose dives OpenVDM manages as lowerings."
        echo "# Saved in each lowering's config file and README. The installer asks for"
        echo "# it; all fields are optional, and left empty without a vehicle."
    } > "$comment_file"

    _set_yaml_block "$yaml_file" vehicle "$block_file" "$comment_file"
    rm -f "$block_file" "$comment_file"
}

function install_openvdm {
    # Expect the following shell variables to be appropriately set:
    # DATA_ROOT - path where data will be stored is
    # OPENVDM_USER - valid userid
    # OPENVDM_REPO - path to OpenVDM repo
    # OPENVDM_BRANCH - branch of rep to install

    startingDir=${PWD}

    if [ ! -d ${INSTALL_ROOT}/openvdm ]; then  # New install
        echo "Downloading OpenVDM repository"
        cd $INSTALL_ROOT
        git clone -q -b $OPENVDM_BRANCH $OPENVDM_REPO ./openvdm
        chown -R ${OPENVDM_USER}:${OPENVDM_USER} ./openvdm

    else
        cd ${INSTALL_ROOT}/openvdm

        if [ -e .git ] ; then   # If we've already got an installation
            echo "Updating existing OpenVDM repository"
            # The OpenVDM user updates the checkout, so it must own all of it:
            # earlier installers left parts of it owned by root (2.14 set www/
            # to root:root), and a git pull that can't replace those files
            # fails partway, leaving the old code in place (#334)
            chown -R ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm
            # npm rewrites www/package-lock.json during the build; that isn't a
            # site change, and it would block the update
            sudo -u ${OPENVDM_USER} git checkout -- www/package-lock.json 2>/dev/null
            # www/composer.lock is tracked from 2.17 (#643); one the build
            # replaced (below) would block the update too. An install from
            # before 2.17 has its own, which .gitignore listed, so git
            # replaces it with the tracked one
            sudo -u ${OPENVDM_USER} git checkout -- www/composer.lock 2>/dev/null
            # Update to the branch (or tag) asked for, and stop if that fails.
            # A tag is checked out as is; a branch is then fast-forwarded.
            if ! sudo -u ${OPENVDM_USER} git fetch --tags origin \
                || ! sudo -u ${OPENVDM_USER} git checkout $OPENVDM_BRANCH \
                || { sudo -u ${OPENVDM_USER} git symbolic-ref -q HEAD > /dev/null \
                     && ! sudo -u ${OPENVDM_USER} git pull --ff-only; }; then
                echo "ERROR: Couldn't update ${INSTALL_ROOT}/openvdm to '${OPENVDM_BRANCH}' (see git's message above)."
                echo "       If local changes to tracked files are blocking it, 'git -C ${INSTALL_ROOT}/openvdm status' lists them."
                exit_gracefully
            fi

        else
            echo "Reinstalling OpenVDM from repository"  # Bad install, re-doing
            cd ..
            rm -rf openvdm
            git clone -q -b $OPENVDM_BRANCH $OPENVDM_REPO ./openvdm
            chown -R ${OPENVDM_USER}:${OPENVDM_USER} ./openvdm
        fi
    fi

    check_installer_version

    cd ${INSTALL_ROOT}/openvdm

    if mysql --user=root --password=${NEW_ROOT_DATABASE_PASSWORD} -e 'use openvdm' 2> /dev/null; then
        echo "OpenVDM database found, skipping database setup"
        mysql -u root -p$NEW_ROOT_DATABASE_PASSWORD 2> /dev/null <<EOF
GRANT ALL PRIVILEGES ON openvdm.* TO '$OPENVDM_USER'@'localhost';
flush privileges;
\q
EOF

    else
        echo "Creating OpenVDM database"
        sed -e "s/survey/${OPENVDM_USER}/" ${INSTALL_ROOT}/openvdm/database/openvdm_db.sql | \
        sed -e "s/127\.0\.0\.1/${OPENVDM_SITEROOT}/" \
        > ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql

        if [ "$INSTALL_PUBLICDATA" = "no" ]; then
            sed -i -e "/Public Data/d" ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql
            cat >> ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql <<'EOSQL'
DELETE FROM `OVDM_ExtraDirectories` WHERE `name` = 'From_PublicData';
DELETE FROM `OVDM_Tasks` WHERE `name` = 'rsyncPublicDataToCruiseData';
EOSQL
        fi

        if [ "$INSTALL_VISITORINFORMATION" = "no" ]; then
            sed -i -e "/Visitor Information/d" ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql
        fi

        # The default cruise starts on the install day (UTC) and lasts 30
        # days, with the year in its ID (ODT<YY>01), and the default lowering
        # starts with it, so a new install is within its cruise (#647). The
        # sample data keeps ODT2601: its file names and filters use it
        _CRUISE_ID="ODT$(date -u +%y)01"
        [ "$INSTALL_SAMPLEDATA" = "yes" ] && _CRUISE_ID=ODT2601
        _CRUISE_START="$(date -u +%Y/%m/%d) 00:00"
        _CRUISE_END="$(date -u -d '+30 days' +%Y/%m/%d) 00:00"
        cat >> ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql <<EOF

UPDATE OVDM_CoreVars SET value = '${_CRUISE_ID}' WHERE name = 'cruiseID';
UPDATE OVDM_CoreVars SET value = '${_CRUISE_START}' WHERE name IN ('cruiseStartDate', 'loweringStartDate');
UPDATE OVDM_CoreVars SET value = '${_CRUISE_END}' WHERE name = 'cruiseEndDate';
EOF

        # A vehicle's dives are lowerings, so turn on lowering components (#674)
        if [ "$VEHICLE" = "yes" ]; then
            cat >> ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql <<EOF

UPDATE OVDM_CoreVars SET value = 'Yes' WHERE name = 'showLoweringComponents';
EOF
        fi

        hashed_password=$(php -r "echo password_hash('${OPENVDM_DATABASE_PASSWORD}', PASSWORD_DEFAULT);")
        cat >> ${INSTALL_ROOT}/openvdm/database/openvdm_db_custom.sql <<EOF

INSERT INTO OVDM_Users (username, password)
VALUES ('${OPENVDM_USER}', '${hashed_password}');
EOF

        mysql -u root -p$NEW_ROOT_DATABASE_PASSWORD 2> /dev/null <<EOF
create database if not exists openvdm character set utf8;
GRANT ALL PRIVILEGES ON openvdm.* TO '$OPENVDM_USER'@'localhost';
USE openvdm;
source ./database/openvdm_db_custom.sql;
flush privileges;
\q
EOF
    fi

    # Build as the OpenVDM user so Composer and npm (run by post_composer.sh)
    # and any package install scripts don't run as root. Earlier installs
    # built as root; the chown gives their vendor/ and node_modules/ to the
    # OpenVDM user first.
    echo "Building web-app"
    cd ${INSTALL_ROOT}/openvdm/www
    chown -R ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/www
    # composer.lock is tracked (#643), so it matches composer.json after the
    # update. One that doesn't (e.g. composer.json changed by hand) would make
    # Composer warn and install from the old lock, leaving out new packages,
    # so let Composer write a current one instead (#346)
    if [ -e composer.lock ] && ! sudo -H -u ${OPENVDM_USER} /usr/local/bin/composer validate -q --no-check-publish --no-check-all > /dev/null 2>&1; then
        echo "Replacing the out-of-date www/composer.lock"
        rm -f composer.lock
    fi
    # Not quiet, and stop if it fails: a missing PHP extension stops Composer
    # (and post_composer.sh's npm install), which otherwise only showed when
    # the web app broke (#650)
    if ! sudo -H -u ${OPENVDM_USER} /usr/local/bin/composer install --no-dev; then
        echo "ERROR: composer install failed (see its message above). Fix the problem"
        echo "       (e.g. install the PHP extension it names) and re-run the installer."
        exit_gracefully
    fi

    if [ ! -e ${INSTALL_ROOT}/openvdm/www/.htaccess ] ; then
        cp ${INSTALL_ROOT}/openvdm/www/.htaccess.dist ${INSTALL_ROOT}/openvdm/www/.htaccess
    fi

    if [ ! -e ${INSTALL_ROOT}/openvdm/www/etc/datadashboard.yaml ] ; then
        cp ${INSTALL_ROOT}/openvdm/www/etc/datadashboard.yaml.dist ${INSTALL_ROOT}/openvdm/www/etc/datadashboard.yaml
    fi

    # Resolve WORKER_API_KEY: prefer the live value already deployed so
    # re-runs never rotate a key that 3rd-party tools depend on.
    # Priority: openvdm.yaml > existing Config.php > generate new.
    _PLACEHOLDER="change-me-to-a-strong-random-value"
    _YAML="${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml"
    _PHP="${INSTALL_ROOT}/openvdm/www/app/Core/Config.php"
    WORKER_API_KEY=""

    if [ -e "${_YAML}" ]; then
        _extracted=$(grep 'workerApiKey:' "${_YAML}" | sed 's/.*"\(.*\)".*/\1/')
        if [ -n "${_extracted}" ] && [ "${_extracted}" != "${_PLACEHOLDER}" ]; then
            WORKER_API_KEY="${_extracted}"
        fi
    fi

    if [ -z "${WORKER_API_KEY}" ] && [ -e "${_PHP}" ]; then
        _extracted=$(grep "define('WORKER_API_KEY'" "${_PHP}" | sed "s/.*define('WORKER_API_KEY', '\(.*\)');.*/\1/")
        if [ -n "${_extracted}" ] && [ "${_extracted}" != "${_PLACEHOLDER}" ]; then
            WORKER_API_KEY="${_extracted}"
        fi
    fi

    if [ -z "${WORKER_API_KEY}" ]; then
        WORKER_API_KEY=$(openssl rand -hex 32)
    fi

    _SHOW_PUBLICDATA='true'
    [ "$INSTALL_PUBLICDATA" = "no" ] && _SHOW_PUBLICDATA='false'

    sed -s "s/define('DB_USER', 'openvdmDBUser');/define('DB_USER', '${OPENVDM_USER}');/" ${INSTALL_ROOT}/openvdm/www/app/Core/Config.php.dist | \
    sed -e "s/define('DB_PASS', 'oxhzbeY8WzgBL3');/define('DB_PASS', '${OPENVDM_DATABASE_PASSWORD}');/" | \
    sed -e "s|define('CRUISEDATA_BASEDIR', '/data/CruiseData');|define('CRUISEDATA_BASEDIR', '${DATA_ROOT}/${CRUISEDATA_DIRNAME}');|" | \
    sed -e "s|define('CRUISEDATA_APACHEDIR', '/CruiseData');|define('CRUISEDATA_APACHEDIR', '/${CRUISEDATA_DIRNAME}');|" | \
    sed -e "s|define('CRUISE_NAME', 'Cruise');|define('CRUISE_NAME', '${CRUISE_NAME}');|" | \
    sed -e "s|define('CRUISE_NAME_PLURAL', 'Cruises');|define('CRUISE_NAME_PLURAL', '${CRUISE_NAME_PLURAL}');|" | \
    sed -e "s|define('LOWERING_NAME', 'Lowering');|define('LOWERING_NAME', '${LOWERING_NAME}');|" | \
    sed -e "s|define('LOWERING_NAME_PLURAL', 'Lowerings');|define('LOWERING_NAME_PLURAL', '${LOWERING_NAME_PLURAL}');|" | \
    sed -e "s|define('PUBLICDATA_DIR', '/data/PublicData');|define('PUBLICDATA_DIR', '${DATA_ROOT}/PublicData');|" | \
    sed -e "s/define('SHOW_PUBLICDATA', true);/define('SHOW_PUBLICDATA', ${_SHOW_PUBLICDATA});/" | \
    sed -e "s/define('WORKER_API_KEY', 'change-me-to-a-strong-random-value');/define('WORKER_API_KEY', '${WORKER_API_KEY}');/" \
    > ${INSTALL_ROOT}/openvdm/www/app/Core/Config.php

    if [ -e ${INSTALL_ROOT}/openvdm/www/errorlog.html ] ; then
        rm ${INSTALL_ROOT}/openvdm/www/errorlog.html
    fi

    touch ${INSTALL_ROOT}/openvdm/www/errorlog.html
    chown -R ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/www
    chown ${OPENVDM_USER}:${APACHE_USER} ${INSTALL_ROOT}/openvdm/www/errorlog.html
    chmod 664 ${INSTALL_ROOT}/openvdm/www/errorlog.html

    echo "Installing web-app"

    if [ ! -e /var/www/openvdm ]; then
        ln -s ${INSTALL_ROOT}/openvdm/www /var/www/openvdm
    fi

    if [ ! -e ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml ] ; then
        echo "Building server configuration file"
        sed -e "s/127.0.0.1/${HOSTNAME}/" ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml.dist | \
        sed -e "s/workerApiKey: \"${_PLACEHOLDER}\"/workerApiKey: \"${WORKER_API_KEY}\"/" \
        > ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml

        if [ "$INSTALL_PUBLICDATA" = "no" ]; then
            sed -i -e "s/transferPublicData: True/transferPublicData: False/" ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml
        fi

        chown -R ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml
    else
        # On re-runs, update the key in-place if it is still the placeholder
        sed -i -e "s/workerApiKey: \"${_PLACEHOLDER}\"/workerApiKey: \"${WORKER_API_KEY}\"/" \
            ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml

        # openvdm.yaml files from before 2.15.5 lack these keys. Without
        # workerApiKey the workers get no transfer passwords from the API.
        if [ -n "$(tail -c1 "${_YAML}")" ]; then
            echo >> "${_YAML}"
        fi
        if ! grep -q '^workerApiKey:' "${_YAML}"; then
            echo "Adding workerApiKey to ${_YAML}"
            echo "workerApiKey: \"${WORKER_API_KEY}\"" >> "${_YAML}"
        fi
        if ! grep -q '^transferPublicData:' "${_YAML}"; then
            echo "Adding transferPublicData to ${_YAML}"
            _TRANSFER_PUBLICDATA='True'
            [ "$INSTALL_PUBLICDATA" = "no" ] && _TRANSFER_PUBLICDATA='False'
            echo "transferPublicData: ${_TRANSFER_PUBLICDATA}" >> "${_YAML}"
        fi
    fi

    # The cruise and lowering README templates (#431, #445). A copy that's
    # already there is the site's own, so it's kept
    for _README_TEMPLATE in cruise_readme.md.j2 lowering_readme.md.j2; do
        if [ ! -e ${INSTALL_ROOT}/openvdm/server/etc/${_README_TEMPLATE} ] ; then
            echo "Building ${_README_TEMPLATE%%_*} README template"
            cp ${INSTALL_ROOT}/openvdm/server/etc/${_README_TEMPLATE}.dist ${INSTALL_ROOT}/openvdm/server/etc/${_README_TEMPLATE}
            chown ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/server/etc/${_README_TEMPLATE}
        fi
    done

    # The trackline hooks' position sources (#639). A copy that's already
    # there is the site's own, so it's kept
    for _POSITION_SOURCES in cruise_position_sources.yaml lowering_position_sources.yaml; do
        if [ ! -e ${INSTALL_ROOT}/openvdm/server/etc/${_POSITION_SOURCES} ] ; then
            echo "Building ${_POSITION_SOURCES%%_*} position sources"
            cp ${INSTALL_ROOT}/openvdm/server/etc/${_POSITION_SOURCES}.dist ${INSTALL_ROOT}/openvdm/server/etc/${_POSITION_SOURCES}
            chown ${OPENVDM_USER}:${OPENVDM_USER} ${INSTALL_ROOT}/openvdm/server/etc/${_POSITION_SOURCES}
        fi
    done

    echo "Setting the vessel in ${_YAML}"
    write_vessel_config "${_YAML}"
    echo "Setting the vehicle in ${_YAML}"
    write_vehicle_config "${_YAML}"

    cd ${startingDir}
}


###########################################################################
###########################################################################
# Install sample data from the openvdm_sample_data repository
function install_sample_data {
    # Expect the following shell variables to be appropriately set:
    # INSTALL_ROOT          - root directory where openvdm is installed
    # OPENVDM_USER          - valid userid
    # OPENVDM_DATABASE_PASSWORD - OpenVDM DB/SMB password (reused for sample SMB shares and FTP)
    # NEW_ROOT_DATABASE_PASSWORD - MySQL root password
    # SAMPLEDATA_ROOT       - where sample data files will be extracted
    # SAMPLEDATA_REPO       - git repository URL for openvdm_sample_data
    # SAMPLEDATA_BRANCH     - branch to clone/checkout

    local startingDir="${PWD}"
    local SAMPLEDATA_INSTALL_DIR="${INSTALL_ROOT}/openvdm_sample_data"

    echo "Installing OpenVDM Sample Data"

    # Clone or update the openvdm_sample_data repository
    if [ ! -d "${SAMPLEDATA_INSTALL_DIR}" ]; then
        echo "Cloning OpenVDM Sample Data repository"
        cd "${INSTALL_ROOT}"
        git clone -q -b "${SAMPLEDATA_BRANCH}" "${SAMPLEDATA_REPO}" ./openvdm_sample_data
        chown -R "${OPENVDM_USER}:${OPENVDM_USER}" ./openvdm_sample_data
    else
        cd "${SAMPLEDATA_INSTALL_DIR}"
        if [ -e .git ]; then
            echo "Updating existing OpenVDM Sample Data repository"
            sudo -u "${OPENVDM_USER}" git pull
            sudo -u "${OPENVDM_USER}" git checkout "${SAMPLEDATA_BRANCH}"
            sudo -u "${OPENVDM_USER}" git pull
        else
            echo "Reinstalling OpenVDM Sample Data from repository"
            cd "${INSTALL_ROOT}"
            rm -rf openvdm_sample_data
            git clone -q -b "${SAMPLEDATA_BRANCH}" "${SAMPLEDATA_REPO}" ./openvdm_sample_data
            chown -R "${OPENVDM_USER}:${OPENVDM_USER}" ./openvdm_sample_data
        fi
    fi

    # Extract sample data files. The archive was made on a Mac: without
    # --no-same-owner, root's tar keeps its owner (501:staff) (#649)
    echo "Extracting sample data to ${SAMPLEDATA_ROOT}"
    mkdir -p "${SAMPLEDATA_ROOT}"
    tar xzf "${SAMPLEDATA_INSTALL_DIR}/sample_data.tgz" -C "${SAMPLEDATA_ROOT}" \
        --no-same-owner --warning=no-unknown-keyword
    # Older sample_data.tgz archives don't include the FTP directories
    mkdir -p "${SAMPLEDATA_ROOT}/ftp_source" "${SAMPLEDATA_ROOT}/ftp_destination"

    # Only the archive's directories are chowned recursively, in case
    # SAMPLEDATA_ROOT holds anything else. The archive's top directory is
    # mode 700, which would keep the guest shares' users out
    chown "${OPENVDM_USER}:${OPENVDM_USER}" "${SAMPLEDATA_ROOT}"
    chmod 755 "${SAMPLEDATA_ROOT}"
    for _d in anon_source anon_destination auth_source auth_destination \
              ftp_source ftp_destination local_source local_destination \
              rsync_source rsync_destination ssdw ssh_source ssh_destination; do
        [ -d "${SAMPLEDATA_ROOT}/${_d}" ] && \
            chown -R "${OPENVDM_USER}:${OPENVDM_USER}" "${SAMPLEDATA_ROOT}/${_d}"
    done
    chmod -R 777 "${SAMPLEDATA_ROOT}/anon_destination"
    chmod -R 777 "${SAMPLEDATA_ROOT}/anon_source"

    if [ "$HAS_SELINUX" = true ]; then
        # Samba shares need samba_share_t; rsync daemon (rsync_t) needs
        # public_content_t (read) / public_content_rw_t (write) — setting
        # samba_share_t on rsync dirs would silently block the daemon.
        for _d in auth_source auth_destination anon_source anon_destination \
                  local_source local_destination ssdw ssh_source ssh_destination; do
            [ -d "${SAMPLEDATA_ROOT}/${_d}" ] && \
                chcon -R -t samba_share_t "${SAMPLEDATA_ROOT}/${_d}" 2>/dev/null || true
        done
        chcon -R -t public_content_t    "${SAMPLEDATA_ROOT}/rsync_source"      2>/dev/null || true
        chcon -R -t public_content_rw_t "${SAMPLEDATA_ROOT}/rsync_destination"  2>/dev/null || true
        setsebool -P allow_rsync_anon_write=1 2>/dev/null || true
    fi

    # Build customized SQL: substitute default paths/user/password with local values.
    # Strip DROP TABLE and CREATE TABLE blocks from the sample data SQL so that the
    # table schema installed by openvdm_db.sql is preserved; use TRUNCATE instead to
    # clear existing rows before inserting sample data.
    echo "Importing sample data database configuration"
    sed -e "s|/data/sample_data|${SAMPLEDATA_ROOT}|g" \
        "${SAMPLEDATA_INSTALL_DIR}/openvdm_sample_data.sql" | \
    sed -e "s/survey/${OPENVDM_USER}/g" | \
    sed -e "s/sample_smb_passwd/${OPENVDM_DATABASE_PASSWORD}/g" | \
    sed -e '/^DROP TABLE/d' \
        -e '/^CREATE TABLE/,/^) ENGINE=/d' \
        -e '/^\/\*!40101 SET @saved_cs_client/d' \
        -e '/^\/\*!5[0-9][0-9][0-9][0-9] SET character_set_client/d' \
        -e '/^\/\*!40101 SET character_set_client = @saved_cs_client/d' | \
    sed -e 's/^LOCK TABLES `\(.*\)` WRITE;/TRUNCATE TABLE `\1`;\nLOCK TABLES `\1` WRITE;/' \
    > /tmp/openvdm_sample_data_custom.sql

    mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" 2>/dev/null <<EOF
USE openvdm;
source /tmp/openvdm_sample_data_custom.sql;
flush privileges;
\q
EOF
    rm -f /tmp/openvdm_sample_data_custom.sql

    # The sample data includes lowering-level transfers (e.g. ROV_OpenRVDAS),
    # which only run with lowering components on. With a vehicle, turn them
    # on; the post-install step sets up the sample lowering. Without one, the
    # sample is cruise-only: its lowering-level transfers are disabled (the
    # rows stay, to turn on later), so no lowering is set up (#681)
    if [ "$VEHICLE" = "yes" ]; then
        echo "Turning on lowering components for the sample data"
        mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm 2>/dev/null <<EOF
UPDATE OVDM_CoreVars SET value = 'Yes' WHERE name = 'showLoweringComponents';
EOF
    else
        echo "No vehicle: disabling the sample data's lowering-level transfers"
        mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm 2>/dev/null <<EOF
UPDATE OVDM_CollectionSystemTransfers SET enable = 0 WHERE cruiseOrLowering = 1;
EOF
    fi

    # Enable sample data plugins and the parsers they import (copy .dist files
    # only if active copy does not exist). The parsers are read from each
    # plugin's "from server.plugins.parsers.<name> import" lines, so the list
    # can't fall behind the plugins (#270).
    echo "Enabling sample data plugins"
    local PLUGIN_DIR="${INSTALL_ROOT}/openvdm/server/plugins"
    local plugin parser
    for plugin in \
        ctd_plugin.py \
        em302_plugin.py \
        openrvdas_plugin.py \
        rov_openrvdas_plugin.py \
        xbt_plugin.py; do
        if [ ! -e "${PLUGIN_DIR}/${plugin}.dist" ]; then
            echo "WARNING: ${plugin}.dist not found; plugin not enabled"
            continue
        fi
        if [ ! -e "${PLUGIN_DIR}/${plugin}" ]; then
            cp "${PLUGIN_DIR}/${plugin}.dist" "${PLUGIN_DIR}/${plugin}"
        fi
        for parser in $(grep -oE '^from server\.plugins\.parsers\.[A-Za-z0-9_]+' "${PLUGIN_DIR}/${plugin}" | sed 's/.*\.//' | sort -u); do
            if [ -e "${PLUGIN_DIR}/parsers/${parser}.py" ]; then
                continue
            elif [ -e "${PLUGIN_DIR}/parsers/${parser}.py.dist" ]; then
                cp "${PLUGIN_DIR}/parsers/${parser}.py.dist" "${PLUGIN_DIR}/parsers/${parser}.py"
            else
                echo "WARNING: ${plugin} imports ${parser}, but parsers/${parser}.py.dist was not found"
            fi
        done
    done
    chown -R "${OPENVDM_USER}:${OPENVDM_USER}" "${PLUGIN_DIR}"

    # The XBT plugin's parser uses xbt-edf-qc, which requirements.txt doesn't
    # install. Pinned to a tested commit; --no-deps because requirements.txt
    # already has its numpy and pandas, and it doesn't use xarray or netCDF4
    # for parsing and QC (#300)
    echo "Installing xbt-edf-qc for the XBT plugin"
    "${INSTALL_ROOT}/openvdm/venv/bin/pip" install --no-deps --quiet \
        "xbt-edf-qc @ git+https://github.com/botheredbybees/xbt-edf-qc.git@${XBT_EDF_QC_COMMIT}" \
        global-land-mask \
        || echo "WARNING: xbt-edf-qc not installed; the XBT plugin won't parse casts"

    # Show the sample lowering's data: uncomment the example Lowering tab at
    # the end of the data dashboard config, unless it already has one (#272).
    # Only with a vehicle, since there's no sample lowering without one (#681)
    local DASHBOARD_YAML="${INSTALL_ROOT}/openvdm/www/etc/datadashboard.yaml"
    if [ "$VEHICLE" = "yes" ] && [ -e "${DASHBOARD_YAML}" ] && grep -q '^#- title: Lowering$' "${DASHBOARD_YAML}" \
        && ! grep -qE '^ +page: lowering *$' "${DASHBOARD_YAML}"; then
        echo "Enabling the data dashboard's Lowering tab"
        sed -i -e '/^#- title: Lowering$/,/^$/s/^#//' "${DASHBOARD_YAML}"
    fi

    # Add Samba shares for sample data
    echo "Configuring Samba shares for sample data"
    sed -i '/### Added by openvdm_sample_data install script ###/,/### Added by openvdm_sample_data install script ###/d' \
        /etc/samba/openvdm.conf 2>/dev/null || true

    cat >> /etc/samba/openvdm.conf <<EOF

### Added by openvdm_sample_data install script ###
[SampleAuthSource]
  comment=Sample Data, read-only authenticated access
  path=${SAMPLEDATA_ROOT}/auth_source
  browsable = yes
  public = yes
  hide unreadable = yes
  guest ok = no
  writable = no

[SampleAnonSource]
  comment=Sample Data, read-only guest access
  path=${SAMPLEDATA_ROOT}/anon_source
  browsable = yes
  public = yes
  hide unreadable = yes
  guest ok = yes
  writable = no

[SampleAuthDestination]
  comment=Sample Destination, authenticated write access
  path=${SAMPLEDATA_ROOT}/auth_destination
  browsable = yes
  public = yes
  hide unreadable = yes
  guest ok = no
  writable = yes
  write list = ${OPENVDM_USER}
  create mask = 0644
  directory mask = 0755
  veto files = /._*/.DS_Store/.Trashes*/
  delete veto files = yes

[SampleAnonDestination]
  comment=Sample Destination, guest write access
  path=${SAMPLEDATA_ROOT}/anon_destination
  browseable = yes
  public = yes
  guest ok = yes
  writable = yes
  create mask = 0000
  directory mask = 0000
  veto files = /._*/.DS_Store/.Trashes*/
  delete veto files = yes
  force create mode = 666
  force directory mode = 777
### Added by openvdm_sample_data install script ###
EOF

    for svc in $SAMBA_SERVICES; do
        if ! systemctl cat "${svc}" &>/dev/null; then
            echo "WARNING: ${svc} service not found; skipping"
            continue
        fi
        systemctl restart "${svc}"
    done

    # Configure rsync daemon for sample data
    echo "Configuring rsync daemon for sample data"
    sed -i '/### Added by openvdm_sample_data install script ###/,/### Added by openvdm_sample_data install script ###/d' \
        /etc/rsyncd.conf 2>/dev/null || true
    sed -i '/### Added by openvdm_sample_data install script ###/,/### Added by openvdm_sample_data install script ###/d' \
        /etc/rsyncd.passwd 2>/dev/null || true

    cat >> /etc/rsyncd.conf <<EOF

### Added by openvdm_sample_data install script ###
lock file = /var/run/rsync.lock
log file = /var/log/rsyncd.log
pid file = /var/run/rsyncd.pid

[sample_data]
    path = ${SAMPLEDATA_ROOT}/rsync_source
    uid = ${OPENVDM_USER}
    gid = ${OPENVDM_USER}
    read only = yes
    list = yes
    auth users = ${OPENVDM_USER}
    secrets file = /etc/rsyncd.passwd
    hosts allow = 127.0.0.1/255.255.255.0, ::1, localhost

[sample_dest]
    path = ${SAMPLEDATA_ROOT}/rsync_destination
    uid = ${OPENVDM_USER}
    gid = ${OPENVDM_USER}
    read only = no
    list = yes
    auth users = ${OPENVDM_USER}
    secrets file = /etc/rsyncd.passwd
    hosts allow = 127.0.0.1/255.255.255.0, ::1, localhost
### Added by openvdm_sample_data install script ###
EOF

    printf '### Added by openvdm_sample_data install script ###\n%s:b4dPassword!\n### Added by openvdm_sample_data install script ###\n' \
        "${OPENVDM_USER}" >> /etc/rsyncd.passwd
    chmod 600 /etc/rsyncd.passwd

    # On RHEL 10+, rsyncd.service is not shipped by the rsync package.
    # Create a minimal unit so the daemon can be managed by systemd.
    if ! systemctl cat "${RSYNC_SERVICE}" &>/dev/null; then
        echo "Creating ${RSYNC_SERVICE}.service unit (not provided by rsync package on this OS)..."
        cat > "/etc/systemd/system/${RSYNC_SERVICE}.service" <<'RSYNCUNIT'
[Unit]
Description=fast remote file copy program daemon
After=network.target
ConditionPathExists=/etc/rsyncd.conf

[Service]
ExecStart=/usr/bin/rsync --no-detach --daemon --config /etc/rsyncd.conf
StandardOutput=syslog
Restart=on-failure

[Install]
WantedBy=multi-user.target
RSYNCUNIT
        systemctl daemon-reload
    fi

    systemctl enable "${RSYNC_SERVICE}"
    systemctl restart "${RSYNC_SERVICE}"

    # Local FTP server for testing FTP transfers (pyftpdlib, run by Supervisor).
    # Listens on localhost only: port 2121 supports MLSD, port 2122 doesn't.
    echo "Configuring FTP server for sample data"
    "${INSTALL_ROOT}/openvdm/venv/bin/pip" install pyftpdlib --quiet

    printf '%s\n' "${OPENVDM_DATABASE_PASSWORD}" > /etc/openvdm_sample_ftp.passwd
    chown "${OPENVDM_USER}:${OPENVDM_USER}" /etc/openvdm_sample_ftp.passwd
    chmod 600 /etc/openvdm_sample_ftp.passwd

    cat > "${SUPERVISOR_CONF_D}/openvdm_sample_ftp.${SUPERVISOR_PROG_EXT}" << EOF
[program:openvdm_sample_ftp]
command=${INSTALL_ROOT}/openvdm/venv/bin/python utils/sample_ftp_server.py --root ${SAMPLEDATA_ROOT} --user ${OPENVDM_USER} --password-file /etc/openvdm_sample_ftp.passwd --port 2121
directory=${INSTALL_ROOT}/openvdm
redirect_stderr=true
stdout_logfile=/var/log/openvdm/sample_ftp.log
user=${OPENVDM_USER}
autostart=true
autorestart=true
stopsignal=INT
EOF

    supervisorctl reread
    supervisorctl update
    # Pick up a changed password or script on re-install
    supervisorctl restart openvdm_sample_ftp

    echo "Sample data installation complete"

    cd "${startingDir}"
}

###########################################################################
###########################################################################
# Start of actual script
###########################################################################

# Detect OS and set distro-specific variables
detect_os

# Read from the preferences file in $PREFERENCES_FILE, if it exists
set_default_variables

if [ "$(whoami)" != "root" ]; then
    echo "ERROR: installation script must be run as root."
    exit_gracefully
fi

echo "#####################################################################"
echo "OpenVDM configuration script"
echo "#####################################################################"
read -p "Name to assign to host ($DEFAULT_HOSTNAME)? " HOSTNAME
HOSTNAME=${HOSTNAME:-$DEFAULT_HOSTNAME}
echo "Hostname will be '$HOSTNAME'"

###########################################################################
# Set hostname
set_hostname $HOSTNAME
echo

read -p "OpenVDM install root directory? ($DEFAULT_INSTALL_ROOT) " INSTALL_ROOT
INSTALL_ROOT=${INSTALL_ROOT:-$DEFAULT_INSTALL_ROOT}

read -p "Repository to install from? ($DEFAULT_OPENVDM_REPO) " OPENVDM_REPO
OPENVDM_REPO=${OPENVDM_REPO:-$DEFAULT_OPENVDM_REPO}

read -p "Repository branch to install? ($DEFAULT_OPENVDM_BRANCH) " OPENVDM_BRANCH
OPENVDM_BRANCH=${OPENVDM_BRANCH:-$DEFAULT_OPENVDM_BRANCH}
echo

echo "Will install from github.com"
echo "Repository: '$OPENVDM_REPO'"
echo "Branch: '$OPENVDM_BRANCH'"
echo "Installation Directory: ${INSTALL_ROOT}"
echo

echo "#####################################################################"
read -p "IP Address or URL users will access OpenVDM from? ($DEFAULT_OPENVDM_SITEROOT) " OPENVDM_SITEROOT
OPENVDM_SITEROOT=${OPENVDM_SITEROOT:-$DEFAULT_OPENVDM_SITEROOT}
echo
echo "Access URL: 'http://$OPENVDM_SITEROOT'"
echo

###########################################################################
# Create user if they don't exist yet
echo "#####################################################################"
read -p "OpenVDM user to create? ($DEFAULT_OPENVDM_USER) " OPENVDM_USER
OPENVDM_USER=${OPENVDM_USER:-$DEFAULT_OPENVDM_USER}
create_user $OPENVDM_USER
echo

echo "#####################################################################"
echo "Gathering information for MySQL installation/configuration"
echo "Root database password will be empty on initial installation. If this"
echo "is the initial installation, hit \"return\" when prompted for root"
echo "database password, otherwise enter the password you used during the"
echo "initial installation."
echo
echo "Current root user password for MySQL (hit return if this is the"
read -p "initial installation)? " CURRENT_ROOT_DATABASE_PASSWORD
read -p "New/updated root user password for MySQL? ($CURRENT_ROOT_DATABASE_PASSWORD) " NEW_ROOT_DATABASE_PASSWORD
NEW_ROOT_DATABASE_PASSWORD=${NEW_ROOT_DATABASE_PASSWORD:-$CURRENT_ROOT_DATABASE_PASSWORD}
echo

# The OpenVDM user's password (also its web login and Samba password)
# defaults to the root database password, or else the user's name (#344)
DEFAULT_OPENVDM_DATABASE_PASSWORD=${NEW_ROOT_DATABASE_PASSWORD:-$OPENVDM_USER}
read -p "New password for MySQL user: $OPENVDM_USER? ($DEFAULT_OPENVDM_DATABASE_PASSWORD) " OPENVDM_DATABASE_PASSWORD
OPENVDM_DATABASE_PASSWORD=${OPENVDM_DATABASE_PASSWORD:-$DEFAULT_OPENVDM_DATABASE_PASSWORD}
echo

echo "#####################################################################"
echo "Gathering information on where OpenVDM should store cruise data files"
echo "The root data directory needs to be large enough to store at least a"
echo "single cruise worth of data but ideally should be large enough to"
echo "hold several cruises worth of data."
echo
echo "It is recommended that the root data directory be located on a"
echo "mounted volume that is independent of the volume used for the"
echo "operating system. This simplifies disaster recovery and system"
echo "updates"
echo
read -p "Root data directory for OpenVDM? ($DEFAULT_DATA_ROOT) " DATA_ROOT
DATA_ROOT=${DATA_ROOT:-$DEFAULT_DATA_ROOT}

if [ ! -d "$DATA_ROOT" ]; then
    yes_no "Root data directory ${DATA_ROOT} does not exist... create it? " "yes"

    if [ "$YES_NO_RESULT" = "no" ]; then
        exit_gracefully
    fi
fi
echo

#########################################################################
# Enable Supervisor web-interface?
echo "#####################################################################"
echo "The supervisord service provides an optional web-interface that enables"
echo "operators to start/stop/restart the OpenVDM main processes from a web-"
echo "browser."
echo
yes_no "Enable Supervisor Web-interface? " $DEFAULT_SUPERVISORD_WEBINTERFACE
SUPERVISORD_WEBINTERFACE=$YES_NO_RESULT

if [ "$SUPERVISORD_WEBINTERFACE" = "yes" ]; then

    yes_no "Enable user/pass on Supervisor Web-interface? " $DEFAULT_SUPERVISORD_WEBINTERFACE_AUTH
    SUPERVISORD_WEBINTERFACE_AUTH=$YES_NO_RESULT

    if [ "$SUPERVISORD_WEBINTERFACE_AUTH" = "yes" ]; then

        read -p "Username? ($OPENVDM_USER) " SUPERVISORD_WEBINTERFACE_USER
        SUPERVISORD_WEBINTERFACE_USER=${SUPERVISORD_WEBINTERFACE_USER:-$OPENVDM_USER}

        # Defaults to the OpenVDM user's password (which defaults to the root
        # database password), as the username defaults to that user (#344)
        read -p "Password? ($OPENVDM_DATABASE_PASSWORD) " SUPERVISORD_WEBINTERFACE_PASS
        SUPERVISORD_WEBINTERFACE_PASS=${SUPERVISORD_WEBINTERFACE_PASS:-$OPENVDM_DATABASE_PASSWORD}
    fi
else
  SUPERVISORD_WEBINTERFACE_AUTH=no
fi

echo

#########################################################################
# Install MapProxy?
echo "#####################################################################"
echo "Optionally install: MapProxy"
echo "MapProxy is used for caching map tiles from ESRI and Google. This can"
echo "reduce ship-to-shore network traffic for GIS-enabled webpages."
echo
yes_no "Install MapProxy? " $DEFAULT_INSTALL_MAPPROXY
INSTALL_MAPPROXY=$YES_NO_RESULT

MAPPROXY_CACHE=${DEFAULT_MAPPROXY_CACHE:-}
if [ "$INSTALL_MAPPROXY" = "yes" ]; then

    echo "Where should the cached tiles be stored? It is recommended that the"
    echo "tile cache directory be located on a mounted volume that is"
    echo "independent of the volume used for the operating system."
    echo
    read -p "Cache data directory for MapProxy? ($DATA_ROOT/cache_data) " MAPPROXY_CACHE
    MAPPROXY_CACHE=${MAPPROXY_CACHE:-$DATA_ROOT/cache_data}

    if [ ! -d "$MAPPROXY_CACHE" ]; then
        yes_no "Cache data directory ${MAPPROXY_CACHE} does not exist... create it? " "yes"

        if [ "$YES_NO_RESULT" = "no" ]; then
            exit_gracefully
        fi
    fi
fi
echo

#########################################################################
# Install TiTiler?
echo "#####################################################################"
echo "Optionally install TiTiler, a dynamic tile server for Cloud Optimized"
echo "GeoTIFFs (COGs). TiTiler is required for the geotiff_titiler_parser"
echo "plugin used by the sample data configuration."
echo
yes_no "Install TiTiler? " $DEFAULT_INSTALL_TITILER
INSTALL_TITILER=$YES_NO_RESULT

if [ "$INSTALL_TITILER" = "yes" ]; then
    read -p "Port for TiTiler service? ($DEFAULT_TITILER_PORT) " TITILER_PORT
    TITILER_PORT=${TITILER_PORT:-$DEFAULT_TITILER_PORT}
else
    TITILER_PORT=${DEFAULT_TITILER_PORT}
fi
echo

#########################################################################
# Install PublicData?
echo "#####################################################################"
echo "Setup a PublicData SMB Share for scientists and crew to share files,"
echo "pictures, etc. These files will be copied to the cruise data "
echo "directory at the end of the cruise. This behavior can be disabled in"
echo "the ${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml file."
echo
yes_no "Setup PublicData Share? " $DEFAULT_INSTALL_PUBLICDATA
INSTALL_PUBLICDATA=$YES_NO_RESULT
echo

#########################################################################
# Install VisitorInformation?
echo "#####################################################################"
echo "Setup a VisitorInformation SMB Share for sharing documentation, print"
echo "drivers, etc with crew and scientists."
echo
yes_no "Setup VisitorInformation Share? " $DEFAULT_INSTALL_VISITORINFORMATION
INSTALL_VISITORINFORMATION=$YES_NO_RESULT
echo

#########################################################################
# Install sample data?
echo "#####################################################################"
echo "Optionally install sample data from the openvdm_sample_data repository."
echo "This configures demonstration collection systems, cruise data transfers,"
echo "and ship-to-shore transfers using local sample instrument data."
echo "WARNING: This will replace any existing transfer configuration in the"
echo "OpenVDM database."
echo
yes_no "Install sample data? " $DEFAULT_INSTALL_SAMPLEDATA
INSTALL_SAMPLEDATA=$YES_NO_RESULT

if [ "$INSTALL_SAMPLEDATA" = "yes" ]; then
    read -p "Root directory for sample data? ($DEFAULT_SAMPLEDATA_ROOT) " SAMPLEDATA_ROOT
    SAMPLEDATA_ROOT=${SAMPLEDATA_ROOT:-$DEFAULT_SAMPLEDATA_ROOT}

    read -p "Sample data repository? ($DEFAULT_SAMPLEDATA_REPO) " SAMPLEDATA_REPO
    SAMPLEDATA_REPO=${SAMPLEDATA_REPO:-$DEFAULT_SAMPLEDATA_REPO}

    read -p "Sample data branch? ($DEFAULT_SAMPLEDATA_BRANCH) " SAMPLEDATA_BRANCH
    SAMPLEDATA_BRANCH=${SAMPLEDATA_BRANCH:-$DEFAULT_SAMPLEDATA_BRANCH}
else
    SAMPLEDATA_ROOT=${DEFAULT_SAMPLEDATA_ROOT}
    SAMPLEDATA_REPO=${DEFAULT_SAMPLEDATA_REPO}
    SAMPLEDATA_BRANCH=${DEFAULT_SAMPLEDATA_BRANCH}
fi

if [ "$INSTALL_SAMPLEDATA" = "yes" ] && [ "$INSTALL_TITILER" != "yes" ]; then
    echo "Sample data requires TiTiler — enabling TiTiler install."
    INSTALL_TITILER=yes
fi
echo

#########################################################################
# Names for cruises and lowerings (#684)
echo "#####################################################################"
echo "What your organization calls a cruise, e.g. Cruise, Expedition or"
echo "Voyage. OpenVDM's web pages and READMEs use it, and on a new install"
echo "the data directory, Samba share and web address are named after it"
echo "(e.g. VoyageData)."
echo

# An existing Config.php's names win over the saved defaults, and its data
# directory keeps its name, so an existing install's data and links don't move
_EXISTING_CONFIG_PHP=${INSTALL_ROOT}/openvdm/www/app/Core/Config.php
_EXISTING_BASEDIR=
if [ -e "$_EXISTING_CONFIG_PHP" ]; then
    _value=$(_config_php_get "$_EXISTING_CONFIG_PHP" CRUISE_NAME)
    DEFAULT_CRUISE_NAME=${_value:-$DEFAULT_CRUISE_NAME}
    _value=$(_config_php_get "$_EXISTING_CONFIG_PHP" CRUISE_NAME_PLURAL)
    DEFAULT_CRUISE_NAME_PLURAL=${_value:-$DEFAULT_CRUISE_NAME_PLURAL}
    _value=$(_config_php_get "$_EXISTING_CONFIG_PHP" LOWERING_NAME)
    DEFAULT_LOWERING_NAME=${_value:-$DEFAULT_LOWERING_NAME}
    _value=$(_config_php_get "$_EXISTING_CONFIG_PHP" LOWERING_NAME_PLURAL)
    DEFAULT_LOWERING_NAME_PLURAL=${_value:-$DEFAULT_LOWERING_NAME_PLURAL}
    _EXISTING_BASEDIR=$(_config_php_get "$_EXISTING_CONFIG_PHP" CRUISEDATA_BASEDIR)
fi

_ask_name "What is a cruise called?" "$DEFAULT_CRUISE_NAME"
CRUISE_NAME=$NAME_RESULT
# The plural's default is the saved one only if it's for the same name
if [ "$CRUISE_NAME" != "$DEFAULT_CRUISE_NAME" ] || [ -z "$DEFAULT_CRUISE_NAME_PLURAL" ]; then
    DEFAULT_CRUISE_NAME_PLURAL="${CRUISE_NAME}s"
fi
_ask_name "And more than one?" "$DEFAULT_CRUISE_NAME_PLURAL"
CRUISE_NAME_PLURAL=$NAME_RESULT

# Lowerings are named with the vehicle's questions; until then, the saved names
LOWERING_NAME=$DEFAULT_LOWERING_NAME
LOWERING_NAME_PLURAL=${DEFAULT_LOWERING_NAME_PLURAL:-${LOWERING_NAME}s}

if [ -n "$_EXISTING_BASEDIR" ]; then
    CRUISEDATA_DIRNAME=$(basename "$_EXISTING_BASEDIR")
    if [ "$CRUISEDATA_DIRNAME" != "$(printf '%s' "$CRUISE_NAME" | tr -cd 'A-Za-z0-9')Data" ]; then
        echo "The data directory keeps its name: ${DATA_ROOT}/${CRUISEDATA_DIRNAME}"
    fi
else
    CRUISEDATA_DIRNAME="$(printf '%s' "$CRUISE_NAME" | tr -cd 'A-Za-z0-9')Data"
fi
echo

#########################################################################
# Vessel
echo "#####################################################################"
echo "The vessel this OpenVDM install is on. It's saved with each cruise and"
echo "used by QA tools. All of these are optional: press Enter to leave one"
echo "blank and add it later in the vessel section of"
echo "${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml. On a re-run, a blank"
echo "answer keeps the value already in that file."
echo

# An existing openvdm.yaml's vessel settings win over the saved defaults,
# so changes made there by hand are kept
_EXISTING_YAML=${INSTALL_ROOT}/openvdm/server/etc/openvdm.yaml
if [ -e "$_EXISTING_YAML" ] && grep -q '^vessel:' "$_EXISTING_YAML"; then
    DEFAULT_VESSEL_NAME=$(_yaml_block_get "$_EXISTING_YAML" vessel name)
    DEFAULT_VESSEL_OPERATOR=$(_yaml_block_get "$_EXISTING_YAML" vessel operator)
    # contact.institution in an openvdm.yaml from an earlier 2.17 build (#693)
    DEFAULT_VESSEL_OPERATOR=${DEFAULT_VESSEL_OPERATOR:-$(_yaml_block_get "$_EXISTING_YAML" vessel institution)}
    DEFAULT_VESSEL_EMAIL=$(_yaml_block_get "$_EXISTING_YAML" vessel email)
    DEFAULT_R2R_VESSEL_ID=$(_yaml_block_get "$_EXISTING_YAML" vessel vesselID)
    DEFAULT_R2R_OPERATOR_ID=$(_yaml_block_get "$_EXISTING_YAML" vessel operatorID)
    DEFAULT_R2R_SCHEDULER_ID=$(_yaml_block_get "$_EXISTING_YAML" vessel schedulerID)
    DEFAULT_VESSEL_R2R=no
    if [ -n "$DEFAULT_R2R_VESSEL_ID$DEFAULT_R2R_OPERATOR_ID$DEFAULT_R2R_SCHEDULER_ID" ]; then
        DEFAULT_VESSEL_R2R=yes
    fi
fi

yes_no "Does this vessel submit data to R2R (Rolling Deck to Repository)? " $DEFAULT_VESSEL_R2R
VESSEL_R2R=$YES_NO_RESULT

# An R2R vessel can be picked from R2R's vessel list, whose record gives the
# defaults for the questions below (#462)
R2R_RECORD=()
if [ "$VESSEL_R2R" = "yes" ]; then
    if _r2r_fetch_vessels; then
        _r2r_choose_vessel "$DEFAULT_R2R_VESSEL_ID"
    else
        echo "Enter the vessel's details by hand instead."
    fi
fi

if [ ${#R2R_RECORD[@]} -gt 0 ]; then
    # A different vessel from the one in openvdm.yaml: its record replaces
    # the defaults. The same one: the record only fills in blanks, so edits
    # made to openvdm.yaml are kept.
    if [ "${R2R_RECORD[2]}" != "$DEFAULT_R2R_VESSEL_ID" ]; then
        DEFAULT_VESSEL_NAME=
        DEFAULT_VESSEL_OPERATOR=
        DEFAULT_R2R_VESSEL_ID=
        DEFAULT_R2R_OPERATOR_ID=
        DEFAULT_R2R_SCHEDULER_ID=
    fi
    DEFAULT_VESSEL_NAME=${DEFAULT_VESSEL_NAME:-${R2R_RECORD[1]}}
    DEFAULT_VESSEL_OPERATOR=${DEFAULT_VESSEL_OPERATOR:-${R2R_RECORD[4]}}
    DEFAULT_R2R_VESSEL_ID=${DEFAULT_R2R_VESSEL_ID:-${R2R_RECORD[2]}}
    DEFAULT_R2R_OPERATOR_ID=${DEFAULT_R2R_OPERATOR_ID:-${R2R_RECORD[3]}}
    # R2R's record has no scheduler ID; UNOLS vessels are scheduled by UNOLS
    if [ -z "$DEFAULT_R2R_SCHEDULER_ID" ] && [ -n "${R2R_RECORD[5]}" ]; then
        DEFAULT_R2R_SCHEDULER_ID=org.unols
    fi
    echo
    echo "Press Enter to keep R2R's value for each of these, or type a new one."
fi

echo
read -r -p "Vessel name? ($DEFAULT_VESSEL_NAME) " VESSEL_NAME
VESSEL_NAME=${VESSEL_NAME:-$DEFAULT_VESSEL_NAME}

read -r -p "Vessel operator (the organization that operates it)? ($DEFAULT_VESSEL_OPERATOR) " VESSEL_OPERATOR
VESSEL_OPERATOR=${VESSEL_OPERATOR:-$DEFAULT_VESSEL_OPERATOR}

read -r -p "Vessel operator's contact email? ($DEFAULT_VESSEL_EMAIL) " VESSEL_EMAIL
VESSEL_EMAIL=${VESSEL_EMAIL:-$DEFAULT_VESSEL_EMAIL}

if [ "$VESSEL_R2R" = "yes" ]; then
    echo
    echo "Leave any of the R2R IDs blank to add them later in openvdm.yaml."
    read -r -p "R2R vessel ID (ICES code, e.g. 33RR)? ($DEFAULT_R2R_VESSEL_ID) " R2R_VESSEL_ID
    R2R_VESSEL_ID=${R2R_VESSEL_ID:-$DEFAULT_R2R_VESSEL_ID}

    read -r -p "R2R operator ID (e.g. edu.ucsd.sio)? ($DEFAULT_R2R_OPERATOR_ID) " R2R_OPERATOR_ID
    R2R_OPERATOR_ID=${R2R_OPERATOR_ID:-$DEFAULT_R2R_OPERATOR_ID}

    read -r -p "R2R scheduler ID (e.g. org.unols)? ($DEFAULT_R2R_SCHEDULER_ID) " R2R_SCHEDULER_ID
    R2R_SCHEDULER_ID=${R2R_SCHEDULER_ID:-$DEFAULT_R2R_SCHEDULER_ID}
else
    R2R_VESSEL_ID=${DEFAULT_R2R_VESSEL_ID}
    R2R_OPERATOR_ID=${DEFAULT_R2R_OPERATOR_ID}
    R2R_SCHEDULER_ID=${DEFAULT_R2R_SCHEDULER_ID}
fi
echo

#########################################################################
# Vehicle (#674)
echo "#####################################################################"
echo "A vehicle (ROV, HOV or AUV) whose dives OpenVDM manages as lowerings."
echo "Its name, operator and contact email are saved with each lowering. On a"
echo "new install, answering yes also turns on lowering components. With the"
echo "sample data, yes also sets up its sample lowering; no installs it cruise-only."
echo

# An existing openvdm.yaml's vehicle settings win over the saved defaults,
# so changes made there by hand are kept
if [ -e "$_EXISTING_YAML" ] && grep -q '^vehicle:' "$_EXISTING_YAML"; then
    DEFAULT_VEHICLE_NAME=$(_yaml_block_get "$_EXISTING_YAML" vehicle name)
    DEFAULT_VEHICLE_OPERATOR=$(_yaml_block_get "$_EXISTING_YAML" vehicle operator)
    DEFAULT_VEHICLE_EMAIL=$(_yaml_block_get "$_EXISTING_YAML" vehicle email)
    DEFAULT_VEHICLE=no
    if [ -n "$DEFAULT_VEHICLE_NAME$DEFAULT_VEHICLE_OPERATOR$DEFAULT_VEHICLE_EMAIL" ]; then
        DEFAULT_VEHICLE=yes
    fi
fi

yes_no "Will OpenVDM be used with a vehicle (ROV, HOV, AUV)? " $DEFAULT_VEHICLE
VEHICLE=$YES_NO_RESULT

if [ "$VEHICLE" = "yes" ]; then
    read -r -p "Vehicle name? ($DEFAULT_VEHICLE_NAME) " VEHICLE_NAME
    VEHICLE_NAME=${VEHICLE_NAME:-$DEFAULT_VEHICLE_NAME}

    # Usually the vessel's operator, so offer its details until they're set
    DEFAULT_VEHICLE_OPERATOR=${DEFAULT_VEHICLE_OPERATOR:-$VESSEL_OPERATOR}
    DEFAULT_VEHICLE_EMAIL=${DEFAULT_VEHICLE_EMAIL:-$VESSEL_EMAIL}
    read -r -p "Vehicle operator (the organization that operates it)? ($DEFAULT_VEHICLE_OPERATOR) " VEHICLE_OPERATOR
    VEHICLE_OPERATOR=${VEHICLE_OPERATOR:-$DEFAULT_VEHICLE_OPERATOR}

    read -r -p "Vehicle operator's contact email? ($DEFAULT_VEHICLE_EMAIL) " VEHICLE_EMAIL
    VEHICLE_EMAIL=${VEHICLE_EMAIL:-$DEFAULT_VEHICLE_EMAIL}

    # What its dives are called, e.g. Lowering, Dive or Deployment (#684)
    _ask_name "What is one of the vehicle's dives called (e.g. Lowering, Dive or Deployment)?" "$DEFAULT_LOWERING_NAME"
    LOWERING_NAME=$NAME_RESULT
    if [ "$LOWERING_NAME" != "$DEFAULT_LOWERING_NAME" ] || [ -z "$DEFAULT_LOWERING_NAME_PLURAL" ]; then
        DEFAULT_LOWERING_NAME_PLURAL="${LOWERING_NAME}s"
    fi
    _ask_name "And more than one?" "$DEFAULT_LOWERING_NAME_PLURAL"
    LOWERING_NAME_PLURAL=$NAME_RESULT
else
    VEHICLE_NAME=
    VEHICLE_OPERATOR=
    VEHICLE_EMAIL=
fi
echo

#########################################################################
# Save defaults in a preferences file for the next time we run.
save_default_variables

#########################################################################
#########################################################################

echo "#####################################################################"
echo "Installing required software packages and libraries"
install_packages
ensure_kernel_modules

echo "#####################################################################"
echo "Detecting Python version"
detect_python
echo

echo "#####################################################################"
echo "Setting system timezone to UTC"
setup_timezone
echo

echo "#####################################################################"
echo "Setting ssh public/private keys"
setup_ssh
echo

echo "#####################################################################"
echo "Creating required directories"
configure_directories
echo

echo "#####################################################################"
echo "Configuring Samba"
configure_samba
echo

echo "#####################################################################"
echo "Configuring Gearman Job Server"
configure_gearman
echo

echo "#####################################################################"
echo "Configuring MySQL"
configure_mysql
echo

echo "#####################################################################"
echo "Installing/Configuring OpenVDM"
install_openvdm
echo

echo "#####################################################################"
echo "Installing additional python libraries"
install_python_packages
echo

echo "#####################################################################"
echo "Configuring Apache"
configure_apache
echo

echo "#####################################################################"
configure_mapproxy
echo

echo "#####################################################################"
echo "Configuring Supervisor"
configure_supervisor
echo

echo "#####################################################################"
configure_titiler
echo

if [ "$INSTALL_SAMPLEDATA" = "yes" ]; then
    echo "#####################################################################"
    echo "Installing Sample Data"
    install_sample_data
    echo
fi

echo "#####################################################################"
echo "Running post-install OpenVDM tasks"
sleep 3

OVDM_CRUISE_ID=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT value FROM OVDM_CoreVars WHERE name='cruiseID';" 2>/dev/null)
OVDM_CRUISE_START_DATE=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT value FROM OVDM_CoreVars WHERE name='cruiseStartDate';" 2>/dev/null)
OVDM_CST_IDS=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT collectionSystemTransferID FROM OVDM_CollectionSystemTransfers WHERE enable=1 AND cruiseOrLowering=0;" \
    2>/dev/null | tr '\n' ',')
OVDM_LOWERING_CST_IDS=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT collectionSystemTransferID FROM OVDM_CollectionSystemTransfers WHERE enable=1 AND cruiseOrLowering=1;" \
    2>/dev/null | tr '\n' ',')
OVDM_LOWERING_ID=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT value FROM OVDM_CoreVars WHERE name='loweringID';" 2>/dev/null)
OVDM_SHOW_LOWERING=$(mysql -u root -p"${NEW_ROOT_DATABASE_PASSWORD}" openvdm -sNe \
    "SELECT value FROM OVDM_CoreVars WHERE name='showLoweringComponents';" 2>/dev/null)
OVDM_CRUISE_DIR="${DATA_ROOT}/${CRUISEDATA_DIRNAME}/${OVDM_CRUISE_ID}"
OVDM_ROOT="${INSTALL_ROOT}/openvdm"

export OVDM_CRUISE_ID OVDM_CRUISE_START_DATE OVDM_CST_IDS OVDM_CRUISE_DIR INSTALL_SAMPLEDATA
export OVDM_LOWERING_CST_IDS OVDM_LOWERING_ID OVDM_SHOW_LOWERING OVDM_ROOT
"${INSTALL_ROOT}/openvdm/venv/bin/python3" - <<'PYEOF'
import os, sys, json

try:
    import python3_gearman
except ImportError as e:
    print(f'Warning: python3_gearman not available: {e}', file=sys.stderr)
    sys.exit(0)

cruise_id = os.environ.get('OVDM_CRUISE_ID', '')
cruise_start_date = os.environ.get('OVDM_CRUISE_START_DATE', '')
cst_ids = [x for x in os.environ.get('OVDM_CST_IDS', '').split(',') if x]
cruise_dir = os.environ.get('OVDM_CRUISE_DIR', '')
install_sampledata = os.environ.get('INSTALL_SAMPLEDATA', 'no') == 'yes'
lowering_cst_ids = [x for x in os.environ.get('OVDM_LOWERING_CST_IDS', '').split(',') if x]
lowering_id = os.environ.get('OVDM_LOWERING_ID', '')
show_lowering = os.environ.get('OVDM_SHOW_LOWERING', 'No') == 'Yes'

gm = python3_gearman.GearmanClient(['localhost:4730'])

def job_failed(request, timeout):
    """Return why a job didn't succeed, or None if it completed and passed.

    A job that timed out, didn't complete, or returned no readable result
    counts as failed (#212), as well as one with a failed part.
    """
    if getattr(request, 'timed_out', False):
        return f'timed out after {timeout} s'
    state = getattr(request, 'state', None)
    if state != python3_gearman.constants.JOB_COMPLETE:
        return f'job ended in state {state}'
    try:
        parts = json.loads(request.result).get('parts', [])
    except (TypeError, ValueError, AttributeError):
        return 'job returned no readable result'
    failed = [p for p in parts if p.get('result') == 'Fail']
    return f"{failed[0]['partName']}: {failed[0].get('reason', '')}" if failed else None

if not os.path.exists(cruise_dir):
    # Fresh install: setupNewCruise creates the directory, MD5 files,
    # cruise_config.json, and data dashboard manifest in one shot.
    cruise_steps = [('Setup new cruise', 'setupNewCruise', 120)]
else:
    # Re-install: cruise directory already exists; just re-export config
    # and rebuild the directory structure.
    cruise_steps = [
        ('Re-export cruise configuration', 'exportOVDMConfig',      30),
        ('Rebuild cruise directory',        'rebuildCruiseDirectory', 120),
    ]
for label, task, timeout in cruise_steps:
    print(f'  {label}...')
    try:
        request = gm.submit_job(task, '{}', wait_until_complete=True, poll_timeout=timeout)
        reason = job_failed(request, timeout)
        if reason:
            print(f'  Warning: {label} failed: {reason}', file=sys.stderr)
        else:
            print(f'  {label}: done')
    except Exception as e:
        print(f'  Warning: {label} failed: {e}', file=sys.stderr)


# With a vehicle, the sample data turns on lowering components (#201, #681); set up its lowering
# the same way as the cruise, so the lowering-level sample transfers can run.
lowering_ready = False
# Not without enabled lowering-level transfers, as with no vehicle (#681)
if install_sampledata and show_lowering and lowering_id and lowering_cst_ids:
    try:
        sys.path.insert(0, os.environ['OVDM_ROOT'])
        from server.lib.openvdm import OpenVDM
        warehouse = OpenVDM().get_shipboard_data_warehouse_config()
        lowering_dir = os.path.join(warehouse['shipboardDataWarehouseBaseDir'], cruise_id,
                                    warehouse['loweringDataBaseDir'], lowering_id)
        if not os.path.exists(lowering_dir):
            steps = [('Set up new lowering', 'setupNewLowering', 120)]
        else:
            steps = [('Re-export lowering configuration', 'exportLoweringConfig',     30),
                     ('Rebuild lowering directory',       'rebuildLoweringDirectory', 120)]
        lowering_ready = True
        for label, task, timeout in steps:
            print(f'  {label}...')
            request = gm.submit_job(task, '{}', wait_until_complete=True, poll_timeout=timeout)
            reason = job_failed(request, timeout)
            if reason:
                lowering_ready = False
                print(f'  Warning: {label} failed: {reason}', file=sys.stderr)
            else:
                print(f'  {label}: done')
    except Exception as e:
        lowering_ready = False
        print(f'  Warning: lowering setup failed: {e}', file=sys.stderr)

if install_sampledata:
    jobs = []
    for cst_id in cst_ids:
        jobs.append({'cruiseID': cruise_id, 'cruiseStartDate': cruise_start_date,
                     'collectionSystemTransfer': {'collectionSystemTransferID': cst_id}})
    if lowering_ready:
        for cst_id in lowering_cst_ids:
            jobs.append({'cruiseID': cruise_id, 'loweringID': lowering_id,
                         'collectionSystemTransfer': {'collectionSystemTransferID': cst_id}})
    elif lowering_cst_ids:
        print(f'  Skipping {len(lowering_cst_ids)} lowering-level transfer(s): no lowering set up')

    if jobs:
        print(f'  Running {len(jobs)} collection system transfer(s)...')
        try:
            gm.submit_multiple_jobs(
                [{'task': 'runCollectionSystemTransfer',
                  'data': json.dumps(dict(job, systemStatus='On'))} for job in jobs],
                background=False, wait_until_complete=True, poll_timeout=600)
            print('  Collection system transfers: done')
        except Exception as e:
            print(f'  Warning: collection system transfers failed: {e}', file=sys.stderr)
PYEOF
echo

echo "#####################################################################"
echo "OpenVDM Installation: Complete"
echo "OpenVDM WebUI available at: http://${OPENVDM_SITEROOT}"
echo "Login with user: ${OPENVDM_USER}, pass: ${OPENVDM_DATABASE_PASSWORD}"
echo "${CRUISE_NAME} data will be stored at: ${DATA_ROOT}/${CRUISEDATA_DIRNAME}"
echo

#########################################################################
#########################################################################

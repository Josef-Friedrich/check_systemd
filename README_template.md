[![This package on the Python Package Index](https://img.shields.io/pypi/v/check-systemd.svg)](https://pypi.org/project/check-systemd)

[![Tests](https://github.com/Josef-Friedrich/check_systemd/actions/workflows/tests.yml/badge.svg)](https://github.com/Josef-Friedrich/check_systemd/actions/workflows/tests.yml)

[![Documentation Status](https://readthedocs.org/projects/check-systemd/badge/?version=latest)](https://check-systemd.readthedocs.io/en/latest/?badge=latest)

# check_systemd

`check_systemd` is a [Nagios](https://www.nagios.org) /
[Icinga](https://icinga.com) monitoring plugin to check
[systemd](https://systemd.io). This Python script will report a degraded
system to your monitoring solution. It can also be used to monitor
individual systemd services (with the `-u, --unit` parameter) and timers
units (with the `-t, --dead-timers` parameter). The plugin requires
Python 3.10 or later and no external Python runtime packages. The
optional D-Bus backend uses the Python `gi` bindings; otherwise the CLI
backend uses systemd command-line tools.

## Installation

    pip install check_systemd

## Updating embedded mplugin

The required code from
[mplugin](https://github.com/Josef-Friedrich/mplugin) is embedded in the
main module. To update it from the current main branch, run
`python3 scripts/update_mplugin.py`. To use a specific branch, tag or
commit, pass `--ref REVISION`. The script records the resolved commit,
extracts required definitions and their dependencies, and replaces only
the marked section. It reports unsupported upstream changes rather than
silently producing incomplete code. Review the changes and run the tests
after updating.

## Packages

`check_systemd` on
[repology.org](https://repology.org/project/check-systemd/related).

- archlinux
  ([package](https://aur.archlinux.org/packages/check_systemd), [source
  code](https://aur.archlinux.org/check_systemd.git)):
  `yaourt -S check_systemd`
- Ubuntu
  ([package](https://packages.ubuntu.com/search?keywords=monitoring-plugins-systemd&searchon=names),
  [source
  code](https://git.launchpad.net/ubuntu/+source/monitoring-plugins-systemd)):
  `apt install monitoring-plugins-systemd`
- Debian
  ([package](https://packages.debian.org/search?keywords=monitoring-plugins-systemd),
  [source
  code](https://salsa.debian.org/python-team/packages/monitoring-plugins-systemd/-/tree/debian/master/debian)):
  `apt install monitoring-plugins-systemd`
- NixOS
  ([package](https://search.nixos.org/packages?channel=unstable&query=check_systemd),
  [source
  code](https://github.com/NixOS/nixpkgs/blob/nixos-unstable/pkgs/servers/monitoring/nagios/plugins/check_systemd.nix)):
  `nix-env -iA nixos.check_systemd`
- Fedora
  ([package](https://packages.fedoraproject.org/pkgs/nagios-plugins-systemd/nagios-plugins-systemd/),
  [source
  code](https://src.fedoraproject.org/rpms/nagios-plugins-systemd)):
  `dnf install nagios-plugins-systemd`
- Oracle Linux / RHEL 9 and 10 ([source
  code](https://gitlab.com/msfgitlab/check_systemd_build_rpm)):
  Experimental RPM containing a single binary built with Nuitka.
  Download it from the project page, then
  `dnf install ./check_systemd-*.rpm`

## Command line interface

```text
{{ cli('check_systemd --help') }}
```

## Project pages

- on [github.com](https://github.com/Josef-Friedrich/check_systemd)
- on
  [icinga.com](https://exchange.icinga.com/joseffriedrich/check_systemd)
- on
  [nagios.org](https://exchange.nagios.org/directory/Plugins/System-Metrics/Processes/check_systemd/details)

## Behind the scenes

### dbus

- `gi`: Python 3 bindings for gobject-introspection libraries  
  GObject is an abstraction layer that allows programming with an object
  paradigm that is compatible with many languages. It is a part of Glib,
  the core library used to build GTK+ and GNOME.
  [Website](https://gnome.pages.gitlab.gnome.org/pygobject/index.html)
  [Repo](https://gitlab.gnome.org/GNOME/pygobject) [PyPI
  (PyGObject)](https://pypi.org/project/PyGObject/)
  [Stubs](https://pypi.org/project/PyGObject-stubs/) [Ubuntu
  (python3-gi)](https://packages.ubuntu.com/search?keywords=python3-gi)
  [Debian
  (python3-gi)](https://packages.debian.org/search?keywords=python3-gi)

- `dbus`: simple interprocess messaging system (Python 3 interface)  
  D-Bus is a message bus, used for sending messages between
  applications. Conceptually, it fits somewhere in between raw sockets
  and CORBA in terms of complexity.
  [Website](https://www.freedesktop.org/wiki/Software/dbus/)
  [Repo](https://gitlab.freedesktop.org/dbus/dbus-python) [PyPI
  (dbus-python)](https://pypi.org/project/dbus-python/) [Ubuntu
  (python3-dbus)](https://packages.ubuntu.com/search?keywords=python3-dbus)
  [Debian
  (python3-dbus)](https://packages.debian.org/search?keywords=python3-dbus)

### Command line interface (cli) parsing:

To detect failed units this monitoring script runs:

``` sh
systemctl list-units --all
```

To get the startup time it executes:

``` sh
systemd-analyze
```

To find dead timers this plugin launches:

``` sh
systemctl list-timers --all --output=json
```

systemd 245 and older ignore `--output` and print a text table instead.

To learn how `systemd` produces the text output on the command line, it
is worthwhile to take a look at `systemd`’s source code. Files relevant
for text output are:
[basic/time-util.c](https://github.com/systemd/systemd/blob/main/src/basic/time-util.c),
[analyze/analyze.c](https://github.com/systemd/systemd/blob/main/src/analyze/analyze.c).

## Deploying

The project README is generated from `README_template.md` with
`just docs_readme_patcher`. The pytest suite checks its PyPI rendering and
the descriptions in both built distributions.

Update the version number (without `v`) in both `pyproject.toml` and
`src/check_systemd/__init__.py`. The tests check that they match. Use
the `-s` option to sign the tag (required for the Debian package).

    git tag -s v2.0.11
    git push --tags

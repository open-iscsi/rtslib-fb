### Service file for rtslib-fb use with systemd

The systemd developers encourage upstream projects to ship and install
a service file, saving each systemd-based distribution from having to
create one.

In this directory is the systemd service file for rtslib-fb. However,
it is not currently installed by default.

`target-tmpfiles.conf` is a tmpfiles.d(5) configuration that creates
`/var/target`, `/var/target/pr` and `/var/target/alua` at boot.
Packagers shipping `target.service` should install it as
`/usr/lib/tmpfiles.d/target.conf`. On image-based systems (bootc,
ostree), `/var` is preserved across upgrades and switches rather than
updated from the image, so without it those directories are missing when
deploying an image that adds `target-restore`.

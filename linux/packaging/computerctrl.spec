# RPM spec for the ComputerCTRL binary release. The payload is a prebuilt,
# self-contained bundle staged by build-release.sh; rpmbuild only packages it.
%global debug_package %{nil}
%global _build_id_links none
%global __os_install_post %{nil}
%global __brp_strip %{nil}
%global __brp_strip_static_archive %{nil}
%global __brp_strip_comment_note %{nil}
%global __brp_python_bytecompile %{nil}
%global __brp_check_rpaths %{nil}
%global __brp_mangle_shebangs %{nil}
%global _missing_build_ids_terminate_build 0

Name:           computerctrl
Version:        %{release_version}
Release:        1
Summary:        AI agent desktop observation and input runtime
License:        Apache-2.0
URL:            https://teckmedia.us
BuildArch:      x86_64
# The bundle carries its own runtime closure; never scan it for host deps.
AutoReqProv:    no

%description
ComputerCTRL lets AI agents observe the screen and control the keyboard and
mouse through a local MCP server. Self-contained bundle installed under
/opt/computerctrl. Licensed under Apache-2.0; see LICENSE in
/usr/share/doc/computerctrl.

%install
cp -a %{payload}/. %{buildroot}/

%post
/usr/share/computerctrl/apparmor/apparmor-install.sh

%preun
if [ $1 -eq 0 ]; then /usr/share/computerctrl/apparmor/apparmor-remove.sh; fi

%files
%defattr(-,root,root,-)
/opt/computerctrl
/usr/share/doc/computerctrl
/usr/share/computerctrl
/usr/bin/computerctrl
/usr/bin/computerctrl-mcp
/usr/bin/computerctrl-wayland
/usr/bin/computerctrl-tray
/usr/bin/computerctrl-app
/usr/bin/computerctrl-glow
/usr/bin/computerctrl-hud
/usr/bin/computerctrl-worker
/usr/bin/computerctrl-python
/usr/share/applications/org.teck.ComputerCtrl.desktop
/usr/lib/systemd/user/computerctrl-tray.service
/usr/lib/systemd/user/computerctrl-wayland.service

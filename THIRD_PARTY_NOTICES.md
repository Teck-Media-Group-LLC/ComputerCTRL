# Third-party notices for ComputerCTRL 0.6.1

ComputerCTRL is licensed by Teck Media Group LLC under the Apache License 2.0 (see LICENSE).
This license does not replace licenses of bundled third-party software.
The generated `licenses.json` inventories every runtime Nix store path,
available `meta.license` information, and exact build input revisions.
Upstream license texts and component-specific copyright notices control.
Review entries with missing metadata before release.

`upstream-text-exceptions.json` records exact SHA256 hashes for unchanged CPython
files containing public copyright attribution, Unicode terminology, an English
verb, or example user paths that resemble internal audit keywords. These are
justified upstream text, retained to preserve third-party notices and sources.
Application text and unknown upstream matches receive no exemption.

| Bundled component | License family |
| --- | --- |
| Python and standard library | Python Software Foundation License; historical Python licenses and stdlib component notices |
| PyGObject, pyatspi | LGPL-2.1-or-later |
| Pillow | HPND (Pillow/PIL license) |
| python-xlib | LGPL-2.1-or-later |
| GTK 3, GLib/GObject/GIO, Pango, GdkPixbuf | LGPL-2.1-or-later; component notices |
| libayatana-appindicator | LGPL-2.1-or-later; GPL-3.0-or-later for applicable tools |
| at-spi2-core | LGPL-2.1-or-later |
| GStreamer core, base and good plugins | LGPL-2.1-or-later; plugin dependency licenses |
| PipeWire (built without Bluetooth audio codecs) | MIT; individual component notices |
| Node.js | MIT; V8 (BSD-3-Clause), OpenSSL (Apache-2.0), ICU (Unicode License), libuv (MIT), and other dependency notices |
| ImageMagick (built without HEIF support) | ImageMagick License; codec dependency licenses |
| Tesseract and English traineddata | Apache-2.0 |
| xdotool | BSD-3-Clause |
| wmctrl | GPL-2.0-or-later |
| FFmpeg libraries (headless, non-GPL build used by PipeWire; no x264, x265 or Xvid) | LGPL-2.1-or-later; enabled codec licenses |
| systemd tools (bundled) | LGPL-2.1-or-later; GPL-2.0-only and other component licenses |
| xdg-utils | MIT |
| wl-clipboard | GPL-3.0-or-later |
| DejaVu fonts | Bitstream Vera License; public-domain DejaVu changes |
| glibc | LGPL-2.1-or-later; component notices |
| libgcc, libstdc++ | GPL-3.0-or-later with GCC Runtime Library Exception |
| Bash | GPL-3.0-or-later |
| Cairo, Pixman, Fontconfig, FreeType, HarfBuzz | LGPL-2.1/MPL-1.1 (Cairo), MIT (Pixman/Fontconfig/HarfBuzz), FreeType License/GPL-2.0-or-later |
| X11/Wayland client libraries, libxkbcommon | MIT/X11; component notices |
| libffi, zlib, libpng, libjpeg-turbo, libtiff, expat | MIT, Zlib, libpng License, BSD/IJG/Zlib, libtiff License, MIT respectively |
| D-Bus | AFL-2.1 or GPL-2.0-or-later |
| util-linux libraries | LGPL-2.1-or-later/BSD; component notices |
| nix-appimage launcher | MIT |
| GNU gawk, grep, sed | GPL-3.0-or-later |
| hostname, procps, kbd, xdg-user-dirs, shared-mime-info, hwdata | GPL-2.0-or-later (procps libraries LGPL-2.0-or-later) |
| dconf, GObject Introspection | LGPL-2.1-or-later (GObject Introspection tools GPL-2.0-or-later) |
| ICU (icu4c) | Unicode License v3 (ICU) |
| jq; Oniguruma | MIT; BSD-2-Clause |
| npm; Corepack | Artistic-2.0; MIT |
| Perl modules (File-BaseDir, File-DesktopEntry, File-MimeInfo, IPC-System-Simple, Net-DBus, X11-Protocol, XML-Twig) | Artistic-1.0 or GPL-1.0-or-later (Perl terms) |
| ALSA topology and UCM configuration | BSD-3-Clause |
| mailcap; DNS root hints | Public domain / permissive; IANA root hints (public domain) |
| Tesseract English traineddata | Apache-2.0 |

Release builds deliberately exclude patent-encumbered and non-free codecs:
no libdvdcss, OpenH264, x264, x265, Xvid, FDK-AAC or FAAD2. The bundled FFmpeg
libraries are a non-GPL build used only internally by PipeWire.
| AppImage type-2 runtime | MIT; static dependency notices apply separately |
| musl, libfuse, squashfuse, zstd, zlib (static runtime dependencies) | MIT, LGPL-2.1, BSD-2-Clause, BSD-3-Clause/GPL-2.0, Zlib respectively; upstream component notices |
| Other closure libraries and generated store objects | See `licenses.json` and preserved upstream notices |

## GPL/LGPL source availability and written offer

GPL and LGPL components are supplied under their own licenses with all rights
those licenses grant. Unmodified upstream sources, build recipes, patches, and
configuration are available through the exact nixpkgs revision recorded in
`build-info.json`, `flake.lock`, and `licenses.json`. Locate each component's
`src` and patches in that revision. Packaging patches are part of corresponding
source; a link to nixpkgs alone does not fulfill every source obligation.

Teck Media Group LLC offers to provide complete corresponding source for bundled
GPL/LGPL components, including applicable build scripts, patches, and installation
information, to anyone requesting it at licensing@teckmedia.us. This offer remains valid for at least three
years after the last distribution of this release and, where GPLv3 requires,
for as long as spare parts or customer support are offered for the product.
Any charge will not exceed the reasonable cost of physically providing source;
electronic delivery will be offered without charge. This offer concerns
third-party components, not proprietary ComputerCTRL source.

Preserve upstream license/copyright files in the bundle. Before public release,
archive corresponding source and ensure the source-request mailbox works.

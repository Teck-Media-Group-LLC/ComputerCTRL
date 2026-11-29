#!/usr/bin/env python3
# Real OS screenshot on GNOME/Wayland via the XDG Desktop Portal — the
# sanctioned path (the Shell D-Bus method is access-denied; uinput is root-only).
# Pops a GNOME consent dialog the first time; the URI of the saved PNG comes
# back on the Request's Response signal (async D-Bus Request/Response pattern).
import sys, os, uuid

# Portal handle_token charset is [A-Za-z0-9_]; uuid4 hex is legal. Prefix keeps
# paths recognizable in debug logs. Unique per call so concurrent screenshots
# each subscribe to their own Request object path.
def make_request_token():
    return 'wc' + uuid.uuid4().hex

def main(timeout_s=60):
    from gi.repository import Gio, GLib

    BUS = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    result = {}

    def on_response(conn, sender, path, iface, signal, params):
        code, results = params.unpack()
        result['code'] = code
        result['uri'] = results.get('uri')
        loop.quit()

    token = make_request_token()
    sender = BUS.get_unique_name().lstrip(':').replace('.', '_')
    req_path = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'
    sub = BUS.signal_subscribe(
        'org.freedesktop.portal.Desktop', 'org.freedesktop.portal.Request',
        'Response', req_path, None, Gio.DBusSignalFlags.NONE, on_response)

    # Default to a SILENT capture (interactive:false): once the screenshot permission
    # is stored, GNOME returns a full-screen shot with no Capture click — essential
    # for an automated loop. Set COMPUTERCTRL_PORTAL_INTERACTIVE=1 to force the
    # consent UI (needed the very first time, before any grant exists).
    _interactive = os.environ.get('COMPUTERCTRL_PORTAL_INTERACTIVE', '0') == '1'
    try:
        BUS.call_sync(
            'org.freedesktop.portal.Desktop', '/org/freedesktop/portal/desktop',
            'org.freedesktop.portal.Screenshot', 'Screenshot',
            GLib.Variant('(sa{sv})', ('', {
                'interactive': GLib.Variant('b', _interactive),
                'handle_token': GLib.Variant('s', token)})),
            None, Gio.DBusCallFlags.NONE, -1, None)

        # Timeout so we don't hang forever waiting on the consent dialog.
        GLib.timeout_add_seconds(int(timeout_s), loop.quit)
        loop.run()
    finally:
        try:
            BUS.signal_unsubscribe(sub)
        except Exception:
            pass

    if result.get('code') == 0 and result.get('uri'):
        print('OK ' + result['uri'])
        return 0
    print(f'FAILED code={result.get("code")} (no consent / dialog dismissed / timeout)')
    return 1


def main_entry():
    """Console-script entry for `pip install -e .`."""
    return main(sys.argv[1] if len(sys.argv) > 1 else 60)


if __name__ == '__main__':
    sys.exit(main_entry())

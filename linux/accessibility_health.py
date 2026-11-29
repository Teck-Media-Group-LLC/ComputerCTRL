"""Explicit accessibility-bridge setup and passive diagnostics."""
def status(enable=False):
    from gi.repository import Gio, GLib
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if enable:
            bus.call_sync('org.a11y.Bus', '/org/a11y/bus',
                'org.freedesktop.DBus.Properties', 'Set',
                GLib.Variant('(ssv)', ('org.a11y.Status', 'IsEnabled', GLib.Variant('b', True))),
                None, Gio.DBusCallFlags.NONE, 1500, None)
        values = bus.call_sync('org.a11y.Bus', '/org/a11y/bus',
            'org.freedesktop.DBus.Properties', 'GetAll',
            GLib.Variant('(s)', ('org.a11y.Status',)),
            None, Gio.DBusCallFlags.NONE, 1500, None).unpack()[0]
        return {'available': True, 'enabled': bool(values.get('IsEnabled')),
                'screenReaderEnabled': bool(values.get('ScreenReaderEnabled')),
                'recovery': 'If Chrome exposes no controls, reopen it with --force-renderer-accessibility when convenient; ComputerCtrl never restarts your browser automatically.'}
    except Exception as exc:
        return {'available': False, 'enabled': False, 'error': type(exc).__name__,
                'recovery': 'Check the desktop session accessibility bus; use screenshots until it is available.'}

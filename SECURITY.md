# Security

Report vulnerabilities privately to **security@teckmedia.us**. Include the version, desktop/session type,
reproduction steps, and impact. Omit passwords, tokens, private screenshots,
and personal data. Coordinate disclosure before publishing exploitation details.

The Linux desktop daemon uses a local Unix socket, mode 0600, inside a private
0700 runtime directory under `$XDG_RUNTIME_DIR/computerctrl` (or the private
state directory when no runtime directory is available). Requests require a
random per-daemon token stored in a 0600 file. Authentication fails closed.
The application has no network listener and sends no telemetry. MCP communicates
over standard input/output. Your MCP client or AI provider may transmit screen
contents and tool results under its own settings and policies.

Processes running as your user, and root, can generally read the token and use
your desktop privileges. This boundary protects against other Unix users;
it does not isolate a compromised same-user agent.

Wayland screen/input access requires consent through GNOME/KDE portals and can
be revoked in desktop settings. Consent is separate from agent ownership and
does not approve individual actions. X11 has no consent prompt. Treat an
authorized agent as a person operating your logged-in desktop. Review sensitive
actions, use limited accounts, and keep private windows closed.

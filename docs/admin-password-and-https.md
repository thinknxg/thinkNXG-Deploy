# Administrator password and HTTPS (Let's Encrypt)

Both are available from the **Applications** page (open an application, then the **Maintenance** and **Domain** tabs) and from buttons on the site form in the desk. Neither needs SSH.

## Change the Administrator password

**Maintenance → Administrator password → Change admin password.** Only System Managers with write access to the site can use it.

- Enter and confirm a new password, or press **Generate a secure password** (created in your browser, 20 characters, shown once in the form so you can copy it).
- Rules: 12 to 128 characters, with lower case, upper case and digits; no leading or trailing space.
- The change is made on the running site, signs out its other sessions, and then the password stored for the site is updated. If the change fails on the server, the stored password is left as it was.

How the password is protected:

- It is sent over HTTPS in the request body, never in a URL, and is blanked from the request before anything can log it.
- It is handed to Ansible in a private variables file, delivered to the container on standard input, and never appears in a command line, environment variable, Ansible log, application log, API response or comment. The Ansible task that carries it runs with `no_log`.
- Error messages are passed through the redaction that removes the old and new passwords.
- The request is rate limited (10 per 10 minutes per user).
- The site's activity log records who changed it and when, not the password.

Requirements: the site is deployed and its containers are running.

## HTTPS with Let's Encrypt

**Domain tab → HTTPS certificate.**

| Button | What it does |
| --- | --- |
| Check requirements | Looks for an A record that points to the server (and only that server), and that ports 80 and 443 accept connections. Checks connect to the server's own IP, never to an address taken from DNS. |
| Enable HTTPS | Runs the requirement checks, then adds the HTTPS routing to the site's compose file, validates it, and recreates only the web service (a few seconds). Rolls the file back if validation fails. |
| Disable HTTPS | Removes that routing. |
| Check certificate | Reads the certificate the server presents and shows issuer, expiry, days left and whether browsers trust it. Statuses: Issued, Pending, Default Certificate, Expiring, Expired, Not Trusted, Unreachable, Not Enabled. |
| Troubleshoot | Shows whether Traefik is installed and running, whether its Let's Encrypt resolver uses the TLS challenge, the certificate email, and plain-language findings from Traefik's recent log (rate limits, port 443 blocked, DNS missing, rejected email). |

The **Update email** field in Troubleshoot changes the Let's Encrypt contact email in Traefik on that server (existing certificates are kept) and in the server record.

Notes:

- The certificate is requested by Traefik the first time the site is opened over HTTPS, usually within a minute once DNS is correct. Traefik renews it automatically about 30 days before it expires.
- Wildcard certificates, IP addresses and private names (`.local`, `.test`, `.internal` and similar) cannot get a Let's Encrypt certificate and are rejected up front.
- Traefik must already be installed on the server (it is when a server is prepared with Traefik). The pages tell you when it is not.
- Sites that were deployed with HTTPS on (the default) are recognised and are not changed.
- The **Domains** page shows each site's last certificate status and expiry.

## Limits

A real certificate can only be issued on a public server with a public domain, so issuance itself was not exercised against Let's Encrypt in the automated tests. The checks, the compose edit (enable, disable, repeat, round trip), the Traefik resolver edit, the certificate reader (against a local TLS server) and the password change (against a running container) were tested.

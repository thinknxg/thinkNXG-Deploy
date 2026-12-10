# End-to-end test on a test server

The unit tests cover URL/ref validation, metadata detection, compatibility
planning, the compose template, the build scripts and Git over SSH (against a
local `sshd`). Building images, deploying, upgrading and rolling back need a
real server with Docker and access to Docker Hub and your Git hosts. Run this
checklist on a **test server** before using a release in production.

## Prerequisites

- A disposable Ubuntu 22.04/24.04 VM (4 vCPU, 8 GB RAM, 40 GB disk) with a
  sudo user reachable over SSH, and a DNS name pointing at it (or use the
  server IP with SSL off).
- thinkNXG Deploy installed on a Frappe v16 bench (the controller), with
  `openssh-client` installed on the controller.
- For the SSH part: a private test repository containing a small Frappe app
  (for example one made with `bench new-app`).

## 1. Server

1. Create a **Server** record, then run **Verify Server** and **Prepare Server**
   (installs Docker and Traefik). Confirm `docker info` works on the VM.

## 2. Build (HTTPS sources)

1. Create a **Custom Image** for Frappe version 16 with the Frappe framework
   and ERPNext `version-16`. Run **Check Compatibility**: it must pass and list
   resolved commits.
2. **Build Image**. Expect status *Built*, a unique image tag and a build manifest
   listing frappe and erpnext with commits.
3. On the VM: `docker image ls` shows the tag;
   `docker run --rm --entrypoint cat <tag> /home/frappe/frappe-bench/thinknxg-build.json`
   matches the manifest.
4. Check the build log on the controller contains no token.

## 3. Build with an SSH deploy key

1. In the installer, **Add Custom App** with `git@github.com:<you>/<test-app>.git`,
   **Generate deploy key**, add the public key as a read-only deploy key on the
   repository, compare and confirm the host fingerprints, **Check Repository**,
   then add it.
2. Add a second private repository the same way (its own key), to prove that
   per-repository keys work in one build.
3. Build an image with both apps. Expect *Built*, and the manifest shows the
   real `ssh://git@github.com/...` URLs (not `thinknxg-…` aliases).
4. Prove no key is in the image:
   `docker history --no-trunc <tag> | grep -i "PRIVATE KEY"` → no output;
   `docker run --rm --entrypoint sh <tag> -c 'ls /tmp; ls -a ~/.ssh 2>/dev/null'` → no key files.
5. Negative checks: remove the deploy key on GitHub and run **Check Repository**
   → "deploy key was rejected"; replace the pinned host key with another host's
   key → "does not match the pinned key". No key text appears in either message.

## 4. Deploy

1. Create a **thinkNXG Site** using the image from step 3 and submit it.
   Expect the site to come up behind Traefik and the apps to be installed
   (`bench --site <site> list-apps` in the backend container).
2. **Back Up Now**; confirm the backup directory on the VM.

## 5. Upgrade

1. Push a commit to the test app (bump `__version__`).
2. **Check for Updates** shows the new commit. Start an **Upgrade** for that app
   with *Take Backup Before Upgrade* and *Roll Back Automatically On Failure* on.
3. Expect Checking → Backing Up → Building Image → Migrating → Completed, a new
   image tag, the site on the new commit and `bench migrate` in the log.

## 6. Rollback

1. Manual: on the completed **Site Upgrade**, run **Roll Back**. The site
   returns to the previous image and the backup is restored.
2. Automatic: push a commit with a broken patch (for example a patch that
   raises), upgrade again, and confirm the upgrade ends in *Rolled Back* with
   the site serving the previous version.

Record the results (pass/fail, image tags, timings) and keep the build logs;
report any failure together with the redacted log tail.

# Deployment lifecycle: errors, resume, redeploy and timeline

Every deployment is recorded as a **Deployment Run** with one row per stage. The stages are the steps the deploy workflow really performs:

| Stage | What runs |
| --- | --- |
| Configuration validation | server prepared, image built, apps selected; the image is scanned for module name clashes |
| Server preparation | `prepare_repo.yml` |
| Compose configuration | `render_pwd.yml` |
| Start services | `compose_up.yml` |
| Site creation and app installation | waits for the create-site container, then `install_missing_apps.yml` confirms every app |
| Final health checks | the services are running and every app is installed |
| Deployment completed | site marked Deployed, installed versions read |

A stage is marked Completed only after its step reported success.

## When something fails

The run pauses at that stage. Finished stages are kept. The timeline shows the step, the app, the cause, a suggested action and the log; a notification goes to the owner and the System Managers. Causes that retrying cannot fix (module name clash, dependency conflict, a missing module) end the run as Failed and offer no Retry.

Actions: **Retry**, **Resume**, **Pause** (takes effect after the current step), **Cancel** (steps done are kept; containers are not removed), **Fresh redeploy**.

* Retry and Resume continue the same run from the checkpoint. Before skipping a completed stage the manager asks the server what exists (`deploy_verify.yml`) and runs the stage again if its result is gone (compose file missing, services stopped, site folder missing).
* A retry of the install stage never repeats the whole install: `install_missing_apps.yml` reads the installed apps and installs only the missing ones, one by one, and names the app that fails. If the site was never created, only the create-site container is run again.
* Fresh redeploy starts a new attempt from the first step with the same configuration. It never deletes data.
* If the configuration changed since the run started, resume re-validates and regenerates the compose file.

## Interrupted runs

A run keeps a heartbeat. If its job is gone and it has been silent for 45 minutes (worker or server restart), a scheduled check (every 5 minutes) marks it Interrupted and it can be resumed. State is stored in the database, so nothing is lost on restart.

## Concurrency

Starting, resuming and redeploying lock the site row. One active run per site; a second request is refused.

## Where to see it

Applications > the site > **Deployment timeline** (attempt list, coloured stages, expandable logs, actions). The site form has Deployment buttons. The API: `deployment_history`, `deployment_timeline`, `deployment_action`.

## Module name clashes

Frappe lets one app own a module name. If two apps declare the same module (for example both `erpnext` and another app list `Subcontracting` in `modules.txt`), installing one looks for its DocTypes in the other and fails with "Module import failed". The check reads `modules.txt` of every app in the image before anything starts and names the clash. The fix is in the app that does not own the module: rename the module (modules.txt, the folder, and each DocType's module), then rebuild the image.

## Limits

* Pause and Cancel act between stages; a running playbook is not killed.
* The module scan needs the image on the server (`docker run --pull never`). If it cannot be read the scan is skipped and the deployment continues.
* The run records the stages above only. Image builds, upgrades, backups and rollbacks keep their own records.

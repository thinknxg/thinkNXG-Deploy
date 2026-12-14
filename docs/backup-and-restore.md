# Automated backup and restore

thinkNXG Deploy backs up every deployed site on a schedule, keeps the copies onsite (on the hosting server), offsite (S3-compatible object storage), or both, and restores a site from any of them. Onsite and offsite are independent: each has its own switch, interval and history, and a failure in one never stops the other.

All settings live in **Backup Settings** (System Manager). There are no environment variables; the storage secret is kept encrypted in the database (a `Password` field).

## Architecture

```
 Scheduler (every 15 min)            Manager (this app)                 Hosting server (SSH, Ansible)
 ────────────────────────            ──────────────────                 ─────────────────────────────
 service.tick ──► Site Backup  ──►   run_backup (background job) ──►   backup_ops.yml
                  (Queued)           per-site, per-type file lock        bench backup --with-files --compress
                                                                         /home/<bench>/backups/onsite/<id>/
                                     offsite only:
                                     boto3: create multipart upload ──►  host PUTs parts to presigned URLs
                                     boto3: complete, head_object        (no storage keys on the host)
                                     check size, store sha256
```

- **Records.** `Site Backup` (one per run and type), `Restore Run`, `Backup Audit Log`, and the single `Backup Settings`. None of them contains credentials or signed URLs.
- **Components.** Database, public files and private files are separate artifacts with their own status, size and SHA-256. A backup without a database counts as failed.
- **Execution.** Everything runs as a background job. The API returns a job record immediately and the UI polls it.
- **Credentials never reach the hosting server.** The manager creates the multipart upload and presigns each part URL; the server only PUTs bytes to those URLs, streaming from disk in parts (`part_size_mb`, default 16 MB). Archives are never loaded into memory.
- **Locking.** A per-site, per-type file lock (`timeout=0`) plus a refusal to create a second open record means two scheduler ticks, a manual click during a scheduled run, or a restarted worker cannot run the same backup twice. Different sites, and onsite versus offsite of one site, run independently.
- **Interrupted runs.** A run still "Running" after `stale_after_hours` (default 6) is marked **Interrupted** and retried. Half-written onsite folders have the suffix `.partial` and are removed; incomplete multipart uploads are aborted (right after a failure, and daily for any left over).

## Onsite workflow

1. Check free disk space (`min_free_space_mb`, default 2048 MB). Too little space fails the run before it starts.
2. `bench backup --with-files --compress` into `/home/<bench>/backups/onsite/<YYYY-MM-DD_HHMMSS>.partial/`.
3. Move the artifacts into the dated folder as `database.sql.gz`, `public-files.tar.gz`, `private-files.tar.gz` (plus `site_config_backup.json` and a `manifest.json` with sizes and SHA-256), set mode 0700 on folders and 0600 on files, then rename the folder (the rename is what makes it a finished backup). Each site has its own bench folder, so a site's backups sit under `/home/<bench>/backups/onsite/<timestamp>/`; downloads are named `<site>_<timestamp>_<component>.<ext>`.
4. Verify (gzip integrity, tar listing, checksums) when *Verify after backup* is on.
5. Record sizes, paths and times, then apply retention.

The `site_config` backup that `bench backup` also writes contains the site's encryption key. It stays in the onsite folder and is **not uploaded** offsite.

### Retention (onsite)

*Maximum number of onsite backups to retain per site* (default 7) deletes only the oldest completed backups of that site beyond the limit. It never deletes the newest successful backup, a backup that a restore is using (`in_use`), another site's backups, failed or running backups, or a backup whose files could not be removed (the record is kept and retried next time).

Offsite copies have their own limit, *Offsite backups to keep per site* (default 7). After every successful offsite backup the oldest ones beyond it are deleted from the bucket (all three objects of a backup), by the same rules: never the newest, never one a restore is using, and a failed delete keeps the record and retries next time. Both limits count only completed backups of that type, per site.

### Older-style backups (Back Up Now, before upgrades and migrations)

The **Back Up Now** button and the automatic backups before upgrades and migrations write folders named `/home/<bench>/backups/<14 digits>` on the server, and a second copy in the site's container volume (`sites/thinknxg-backups/`). These are separate from the scheduled backups above and used to grow without limit.

*Older-style backups to keep per site* (default 3) controls them. Once a day the oldest are deleted from both places. Always kept: the newest ones up to the limit, the site's last Back Up Now backup, and the backup of the latest or any unfinished upgrade (so a rollback still works). Only folders with a 14-digit name are touched; scheduled backups, staging and restore folders are never affected. **Clean up old backups** in the Backups tab runs the same clean-up immediately, and each run is written to the audit log with the space freed.

## Offsite workflow

DB dump → public files → private files → gzip → upload → verify → record → clean up.

1. The same archive creation as onsite, into a staging folder `/home/<bench>/backups/offsite-staging/<id>`.
2. For each component the manager starts a multipart upload and hands the server presigned part URLs (valid `presign_expiry_minutes`, default 360). The host retries each part four times.
3. The manager completes the upload, then `head_object` must report exactly the expected size. The SHA-256 is stored as object metadata.
4. Only now is the backup recorded as **Completed**. If any component fails, nothing is registered, the open multipart uploads are aborted and the staging folder is deleted.
5. The staging folder is deleted in every case (success or failure).

Object keys: `<key_prefix>/<site>/<yyyy>/<mm>/<timestamp>/{database.sql.gz,public-files.tar.gz,private-files.tar.gz}`, with `key_prefix` defaulting to `backups`.

Transient storage errors (timeouts, 5xx, connection resets) are retried inside the run; the whole run is retried again later (below).

## Scheduling, retries and missed runs

| Setting | Default |
| --- | --- |
| Automatic backups enabled | on |
| Onsite enabled / interval | on / 24 h |
| Offsite enabled / interval | **off** / 24 h |
| Onsite retention per site | 7 |
| Offsite backups to keep per site | 7 |
| Older-style backups to keep per site | 3 |
| Retry attempts / backoff | 3 / 15 min (grows each attempt) |
| Compression | gzip |
| Verify after backup | on |

- The scheduler runs `thinknxg_deploy.backup.service.tick` every 15 minutes. A site is due when its last completed backup of that type is older than the interval. A site that was missed for days gets **one** catch-up backup, not many.
- A failed scheduled run is retried with growing delay up to *Retry attempts*; once they are used up the next try waits for the next interval. Manual runs are not retried automatically.
- One site failing never stops the others.
- Only **Deployed** sites are backed up.

Offsite stays disabled until you enable it; it can only be enabled with a valid bucket and keys, and refuses plain `http` endpoints (except `localhost`, for tests).

## Setting up AWS S3

1. Create a private bucket in your region. Keep *Block all public access* on. Enable **versioning** if you want protection against overwrites and deletes (see Lifecycle).
2. Create an IAM user for the manager with this policy (replace the bucket name):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"],
      "Resource": "arn:aws:s3:::my-backups" },
    { "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:DeleteObjectVersion",
                 "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
      "Resource": "arn:aws:s3:::my-backups/backups/*" }
  ]
}
```

3. In **Backup Settings**: provider *AWS S3*, region (for example `eu-central-1`), bucket, access key and secret key. Leave the endpoint empty. Optionally set *Server-side encryption* to `AES256` or `aws:kms` (and a KMS key id).
4. Press **Test Connection**. It checks that the bucket is reachable and listable with these keys, and reports whether versioning is enabled, without printing any key.
5. Tick **Offsite enabled**.

## Setting up Hetzner Object Storage

1. Create a bucket and an S3 credential pair in the Hetzner console. Pick a bucket name of at least 3 characters.
2. In **Backup Settings**: provider *Hetzner Object Storage*, endpoint `https://<location>.your-objectstorage.com` (for example `https://fsn1.your-objectstorage.com`), region equal to the location (`fsn1`, `nbg1`, `hel1`), bucket, access and secret key. Virtual-host addressing is used; tick *Path style* only if your endpoint needs it.
3. **Test Connection**, then tick **Offsite enabled**.

Other S3-compatible services (MinIO, Wasabi, Backblaze B2 S3, Cloudflare R2, ...) work through *Other S3-compatible* with their endpoint and region; addressing is chosen automatically, or force it with *Path style*.

### Provider limitations

- Server-side encryption choices differ: `aws:kms` only exists on AWS. Hetzner and most others take no SSE header; leave it at *none* there (data is encrypted at rest by the provider, if it offers that).
- Multipart parts must be at least 5 MB (the app enforces this) and an object has at most 10,000 parts; the app raises the part size automatically for very large archives.
- Presigned URL signature types vary slightly between providers; the app uses the standard AWS signature, which all the providers above accept.
- Bucket lifecycle and versioning support is up to the provider; check it before relying on the rules below.
- This feature was verified with an S3 emulator (moto) and a local Docker site, **not against a live AWS or Hetzner account**. Press **Test Connection** and run one manual offsite backup and restore on a non-production site before you rely on it.

## Lifecycle and versioning

Application retention and bucket version retention are two separate things:

- The app's *onsite* retention controls how many copies exist on the server.
- If you enable bucket **versioning**, an overwrite or delete in the bucket keeps the old version as a "noncurrent version" until a lifecycle rule removes it. *Noncurrent version retention (days)* in Backup Settings (default 30) is only used to generate the rule below; the app does not apply it itself.

**Show Lifecycle Policy** in Backup Settings prints this JSON (prefix and days follow your settings). It removes noncurrent versions and abandoned multipart uploads only; current backup objects are never expired by it.

```json
{
  "Rules": [
    {
      "ID": "thinknxg-expire-noncurrent-backup-versions",
      "Status": "Enabled",
      "Filter": { "Prefix": "backups/" },
      "NoncurrentVersionExpiration": { "NoncurrentDays": 30 },
      "AbortIncompleteMultipartUpload": { "DaysAfterInitiation": 7 }
    }
  ]
}
```

Apply it on AWS with:

```
aws s3api put-bucket-versioning --bucket my-backups --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket my-backups --lifecycle-configuration file://lifecycle.json
```

On Hetzner Object Storage, enable versioning and add the same rule with any S3 client that can set lifecycle configuration (`aws s3api ... --endpoint-url https://fsn1.your-objectstorage.com`), after checking in the Hetzner documentation that the features are available for your bucket.

The app deletes old offsite backups itself (*Offsite backups to keep per site*), so a bucket `Expiration` rule is optional. If you add one as a second safety net, make its age longer than interval × the number you keep, or it may remove backups the app still lists.

## Manual backups

Applications → Details → **Backups** → *Back up now* (onsite, offsite, or both). Via API: `POST /api/method/thinknxg_deploy.backup.api.start_backup` with `site` and `backup_type` (`Onsite`, `Offsite`, `Both`). It returns job records at once; poll `backup_status`. If a backup of that site and type is already queued or running, the request is refused.

## Listing, verifying, deleting and downloading

| Method (`thinknxg_deploy.backup.api.`) | Purpose |
| --- | --- |
| `list_backups(site)` | id, site, type, time, per-component status, sizes, location, verification |
| `backup_status(backup)` | one backup with its log |
| `verify_backup(backup)` | re-check checksums on the server or in the bucket |
| `delete_backup(backup)` | remove the files (and remote objects), audited; refused while a restore uses it |
| `request_download(backup, component)` | `database`, `public` or `private` |
| `download_status(token)` / `download_file(token)` | onsite downloads |
| `restore_backup`, `restore_status`, `list_restores` | restore (below) |
| `site_overview`, `overview` | last success, next run, failures, durations, sizes |
| `storage_status`, `disk_space` | storage connectivity and server disk space |

Access: every call checks the caller's permission on the **site** first. A user sees and downloads only backups of sites they may access; System Managers see all. Settings and storage status are System Manager only.

- **Offsite** downloads return a presigned GET URL valid for *download_link_minutes* (default 15). The browser downloads straight from the bucket.
- **Onsite** downloads are first copied to a private temporary folder on the manager, then streamed through an authenticated request bound to the requesting user's token, and removed after 30 minutes. Plan for the file size in the manager's disk space.

Every download link, download, deletion, restore request and settings change is written to **Backup Audit Log**.

## Restore

Applications → Details → **Backups** → *Restore*. Choose database, public files, private files, or all three, and type the site URL to confirm.

Sequence for a restore:

1. Validate the request (backup completed, requested components exist, no other backup or restore running for the site, confirmation matches). The backup is marked in use so retention cannot remove it.
2. Offsite backups: download the chosen components to a restore staging folder on the server and verify size and SHA-256.
3. Verify the archives and scan them for unsafe members (absolute paths, `..`, links leaving the site folder, devices). Nothing is extracted unless all checks pass.
4. Take a **safety backup** (onsite, trigger *Safety (before restore)*). If it fails, the restore does not start.
5. Switch the site to maintenance mode.
6. Restore the database with `bench restore`, then extract public and/or private files, run `bench migrate`, clear the cache and ping the site.
7. Leave maintenance mode (also on failure) and record the result.

Results:

| Status | Meaning |
| --- | --- |
| Completed | all requested components restored and the site answered |
| Failed | failed before anything changed; the site is untouched |
| Failed (rolled back) | a step failed after changes began; the safety backup was restored |
| Failed (partial) | a step failed and the rollback also failed; the log says what was changed. Restore the safety backup manually |

A partial failure is never reported as success. The safety backup remains in the list and counts toward retention like any other.

## Monitoring

Applications → Details → **Backups** shows, per site, the last successful onsite and offsite backup, next scheduled time, failures in the last 7 days, and sizes and durations of the last run. The desk lists give the same data across sites (`Site Backup`, `Restore Run`), and `storage_status` / `disk_space` report object-store connectivity and free space on the server.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| "Offsite backups are not enabled" | Backup Settings: bucket and keys set, **Offsite enabled** ticked; **Test Connection** |
| Test Connection fails with AccessDenied | The IAM or storage policy must allow Put/Get/Delete and multipart actions on the prefix |
| Offsite fails at "verify" | The object size did not match; check bucket proxies/compression and retry; the run left nothing registered |
| "already running" | A backup of that site and type is in progress; wait, or see **Interrupted** after `stale_after_hours` |
| "Not enough free space" | Free disk space on the hosting server or lower `min_free_space_mb` knowingly |
| Backups missing for a site | The site must be **Deployed**; check *Automatic backups enabled* and the interval |
| Download link expired | Request a new one; offsite links last `download_link_minutes` |
| Restore failed (rolled back) | Open the restore log; the site is back on its pre-restore state |
| Restore failed (partial) | Restore the safety backup listed in the run, with the same dialog |

Logs: the `Site Backup` log and error fields, `Restore Run` log, `Backup Audit Log`, Ansible Log, and the Error Log. Storage keys and signed URLs are removed from all of them.

## Disaster recovery

1. Deploy a fresh site with the same apps and versions (or import it).
2. Install the same Backup Settings and storage credentials.
3. Download or let the restore fetch the offsite backup and restore database, public and private files together.
4. The site's encryption key is in the `site_config` backup, which is kept **only onsite**. Store the key (`encryption_key` in `site_config.json`) somewhere safe separately, or encrypted values (passwords, API secrets) will not decrypt after restoring to a new server.
5. Run `bench migrate` if the new bench has newer apps (the restore already does), then check the site.

## Limits

- Offsite retention counts backups, not days; with a 24 h interval and a limit of 3 you keep about three days.
- Onsite copies live on the same server as the site; they do not protect against losing the server. Use offsite for that.
- Not tested against live AWS or Hetzner accounts (see Provider limitations).
